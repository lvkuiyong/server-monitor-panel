#!/usr/bin/env python3
"""轻量服务器监控采集器。

每隔几秒采样一次本机状态，写入一个或多个 stats.json，供同目录的
index.html（单文件监控页）定时拉取展示。

只读本机状态，不改任何系统配置。Top 进程只取进程名 + CPU%/内存%，
不读命令行，不泄露启动参数。

依赖：Python 3.8+，仅标准库，无第三方包。仅支持 Linux（读 /proc）。

配置：
    python3 monitor-agent.py --config config.json

不传 --config 时使用内置默认配置；也可以用环境变量
MONITOR_CONFIG 指定配置文件路径。配置示例见 config.example.json，
把配置里的 output_paths、interface、services 按自己的机器改一下即可。
"""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime

DEFAULT_CONFIG = {
    "interval_seconds": 5,
    "interface": "",
    "output_paths": ["./stats.json"],
    "server_name": "我的服务器",
    "server_flag": "",
    "server_subtitle": "",
    "services": [
        {"label": "Nginx", "unit": "nginx"},
        {"label": "Docker", "unit": "docker"},
        {"label": "SSH", "unit": "sshd"},
    ],
    "fail2ban_jail": None,
    "top_processes_limit": 5,
    "service_check_every": 6,
}


def load_config(path):
    """读 JSON 配置文件；文件不存在或不传路径时用内置默认配置。"""
    cfg = dict(DEFAULT_CONFIG)
    if not path:
        env_path = os.environ.get("MONITOR_CONFIG", "")
        path = env_path or ""
    if path:
        with open(path, encoding="utf-8") as f:
            user_cfg = json.load(f)
        if not isinstance(user_cfg, dict):
            raise ValueError("配置文件顶层必须是一个 JSON 对象")
        cfg.update(user_cfg)
    # 兼容旧写法：services 里允许 ["nginx", "sshd"] 这种纯 unit 列表
    services = []
    for item in cfg.get("services") or []:
        if isinstance(item, str):
            services.append({"label": item, "unit": item})
        elif isinstance(item, dict) and item.get("unit"):
            services.append(
                {"label": item.get("label") or item["unit"], "unit": item["unit"]}
            )
    cfg["services"] = services
    cfg["interval_seconds"] = max(1, int(cfg.get("interval_seconds") or 5))
    cfg["service_check_every"] = max(
        1, int(cfg.get("service_check_every") or 6)
    )
    outputs = cfg.get("output_paths") or [cfg.get("output_path") or "./stats.json"]
    if isinstance(outputs, str):
        outputs = [outputs]
    cfg["output_paths"] = [p for p in outputs if p]
    return cfg


def detect_interface(configured):
    """网卡：配置里填了就用填的；没填或不存在时自动找一张有流量的网卡。"""
    if configured:
        try:
            with open("/proc/net/dev") as f:
                for line in f:
                    if line.strip().startswith(configured + ":"):
                        return configured
        except OSError:
            pass
    try:
        with open("/proc/net/dev") as f:
            for line in f:
                if ":" not in line:
                    continue  # 跳过表头两行
                name = line.split(":")[0].strip()
                if name and name != "lo":
                    return name
    except OSError:
        pass
    return configured or "eth0"


def detect_root_disk():
    """从 /proc/mounts 找到根分区所在的磁盘（如 vda、nvme0n1、sda），
    找不到时返回 None，磁盘读写速率那一项就显示 0。"""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "/":
                    dev = os.path.basename(parts[0])
                    # 去掉末尾分区号：sda1 -> sda，nvme0n1p2 -> nvme0n1，vda1 -> vda
                    dev = re.sub(r"p?\d+$", "", dev)
                    return dev or None
    except OSError:
        pass
    return None


def read_sysinfo():
    info = {"cpu_model": "", "kernel": platform.uname().release, "os": "", "boot_time": ""}
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    info["cpu_model"] = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    info["os"] = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime"):
                    info["boot_time"] = datetime.fromtimestamp(
                        int(line.split()[1])
                    ).astimezone().isoformat(timespec="seconds")
                    break
    except OSError:
        pass
    return info


def read_cpu():
    with open("/proc/stat") as f:
        parts = f.readline().split()
    # cpu user nice system idle iowait irq softirq steal guest guest_nice
    vals = [int(x) for x in parts[1:]]
    total = sum(vals)
    idle = vals[3] + vals[4]
    return total, idle


def read_net(iface):
    with open("/proc/net/dev") as f:
        for line in f:
            if line.strip().startswith(iface + ":"):
                fields = line.split(":")[1].split()
                return int(fields[0]), int(fields[8])
    return 0, 0


def read_mem():
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            m = re.match(r"(\w+):\s+(\d+)", line)
            if m:
                mem[m.group(1)] = int(m.group(2))  # kB
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable", 0)
    swap_total = mem.get("SwapTotal", 0)
    swap_free = mem.get("SwapFree", 0)
    return {
        "total": total * 1024,
        "used": (total - avail) * 1024,
        "available": avail * 1024,
        "cached": mem.get("Cached", 0) * 1024,
        "buffers": mem.get("Buffers", 0) * 1024,
        "swap_total": swap_total * 1024,
        "swap_used": (swap_total - swap_free) * 1024,
    }


def read_load():
    with open("/proc/loadavg") as f:
        p = f.read().split()
    return float(p[0]), float(p[1]), float(p[2])


def read_disk_io(prev, disk):
    """读 /proc/diskstats：返回 (读 KB/s, 写 KB/s, 新 prev)。"""
    if not disk:
        return 0.0, 0.0, prev
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 9 and parts[2] == disk:
                    read_sectors, write_sectors = int(parts[5]), int(parts[9])
                    interval = max(1, INTERVAL)
                    if prev is None:
                        return 0.0, 0.0, (read_sectors, write_sectors)
                    return (
                        max(0.0, (read_sectors - prev[0]) * 512 / 1024 / interval),
                        max(0.0, (write_sectors - prev[1]) * 512 / 1024 / interval),
                        (read_sectors, write_sectors),
                    )
    except OSError:
        pass
    return 0.0, 0.0, prev


def read_disk_inodes():
    try:
        st = os.statvfs("/")
        return st.f_files - st.f_ffree, st.f_files
    except OSError:
        return 0, 0


def count_tcp_established():
    n = 0
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                next(f)
                for line in f:
                    if line.split()[3] == "01":  # ESTABLISHED
                        n += 1
        except OSError:
            pass
    return n


def _proc_full_name(pid, comm):
    """ps 的 comm 只取 15 字符，改从 /proc/<pid>/exe 取完整程序名；
    只取可执行文件名，不读命令行，不泄露参数。"""
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe"))[:32]
    except OSError:
        return comm[:32]


def top_processes(sort_key, limit=5):
    """ps 只取进程名 + CPU%/内存%，不取命令行，不泄露参数。"""
    try:
        r = subprocess.run(
            ["ps", "-eo", "pid,comm,%cpu,%mem", "--sort=" + sort_key],
            capture_output=True, text=True, timeout=5,
        )
        out = []
        for line in r.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4:
                # 排除采样工具自身：ps 扫 /proc 时瞬时 CPU 很高，会冲到榜首
                if parts[1] == "ps":
                    continue
                out.append({
                    "name": _proc_full_name(parts[0], parts[1]),
                    "cpu": float(parts[2]),
                    "mem": float(parts[3]),
                })
            if len(out) >= limit:
                break
        return out
    except Exception:
        return []


def check_services(services, fail2ban_jail):
    states = {}
    for item in services:
        try:
            r = subprocess.run(
                ["systemctl", "is-active", item["unit"]],
                capture_output=True, text=True, timeout=5,
            )
            states[item["label"]] = r.stdout.strip() or "unknown"
        except Exception:
            states[item["label"]] = "unknown"
    banned = None
    banned_total = None
    if fail2ban_jail:
        try:
            r = subprocess.run(
                ["fail2ban-client", "status", fail2ban_jail],
                capture_output=True, text=True, timeout=5,
            )
            m = re.search(r"Currently banned:\s*(\d+)", r.stdout)
            if m:
                banned = int(m.group(1))
            m2 = re.search(r"Total banned:\s*(\d+)", r.stdout)
            if m2:
                banned_total = int(m2.group(1))
        except Exception:
            pass
    return states, banned, banned_total


INTERVAL = 5


def main():
    global INTERVAL
    ap = argparse.ArgumentParser(description="轻量服务器监控采集器")
    ap.add_argument("--config", default="", help="JSON 配置文件路径（默认用内置配置，也可用环境变量 MONITOR_CONFIG）")
    args = ap.parse_args()

    cfg = load_config(args.config)
    INTERVAL = cfg["interval_seconds"]
    iface = detect_interface(cfg.get("interface") or "")
    disk = detect_root_disk()
    outputs = cfg["output_paths"]
    for out in outputs:
        parent = os.path.dirname(os.path.abspath(out))
        os.makedirs(parent, exist_ok=True)

    sysinfo = read_sysinfo()
    prev_cpu = read_cpu()
    prev_rx, prev_tx = read_net(iface)
    prev_disk = None
    services, banned, banned_total = {}, None, None
    top_cpu, top_mem, tcp_established = [], [], 0
    n = 0
    print(
        f"monitor-agent: interval={INTERVAL}s iface={iface} "
        f"outputs={', '.join(outputs)}",
        flush=True,
    )
    while True:
        start = time.time()
        try:
            if n % cfg["service_check_every"] == 0:
                services, banned, banned_total = check_services(
                    cfg["services"], cfg.get("fail2ban_jail")
                )
                top_cpu = top_processes("-%cpu", cfg.get("top_processes_limit", 5))
                top_mem = top_processes("-%mem", cfg.get("top_processes_limit", 5))
                tcp_established = count_tcp_established()
            total, idle = read_cpu()
            rx, tx = read_net(iface)
            dt = INTERVAL
            cpu_pct = 0.0
            if total > prev_cpu[0]:
                cpu_pct = 100.0 * (1 - (idle - prev_cpu[1]) / (total - prev_cpu[0]))
            prev_cpu = (total, idle)
            down_bps = max(0, (rx - prev_rx) / dt)
            up_bps = max(0, (tx - prev_tx) / dt)
            prev_rx, prev_tx = rx, tx
            load1, load5, load15 = read_load()
            mem = read_mem()
            disk_usage = shutil.disk_usage("/")
            inode_used, inode_total = read_disk_inodes()
            disk_read_kbps, disk_write_kbps, prev_disk = read_disk_io(prev_disk, disk)
            with open("/proc/uptime") as f:
                uptime_s = float(f.read().split()[0])
            data = {
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "servers": [
                    {
                        "name": cfg.get("server_name") or "我的服务器",
                        "flag": cfg.get("server_flag") or "",
                        "subtitle": cfg.get("server_subtitle") or "",
                        "cores": os.cpu_count() or 2,
                        "cpu_pct": round(max(0.0, min(100.0, cpu_pct)), 1),
                        "load1": load1,
                        "load5": load5,
                        "load15": load15,
                        "cpu_model": sysinfo["cpu_model"],
                        "kernel": sysinfo["kernel"],
                        "os": sysinfo["os"],
                        "boot_time": sysinfo["boot_time"],
                        "mem_used": mem["used"],
                        "mem_total": mem["total"],
                        "mem_available": mem["available"],
                        "mem_cached": mem["cached"],
                        "mem_buffers": mem["buffers"],
                        "swap_used": mem["swap_used"],
                        "swap_total": mem["swap_total"],
                        "disk_used": disk_usage.used,
                        "disk_total": disk_usage.total,
                        "disk_read_kbps": round(disk_read_kbps, 1),
                        "disk_write_kbps": round(disk_write_kbps, 1),
                        "inode_used": inode_used,
                        "inode_total": inode_total,
                        "net_down_bps": round(down_bps, 1),
                        "net_up_bps": round(up_bps, 1),
                        "net_down_total": rx,
                        "net_up_total": tx,
                        "tcp_established": tcp_established,
                        "uptime_s": int(uptime_s),
                        "services": services,
                        "fail2ban_banned": banned,
                        "fail2ban_total": banned_total,
                        "top_cpu": top_cpu,
                        "top_mem": top_mem,
                    }
                ],
            }
            payload = json.dumps(data, ensure_ascii=False)
            for out in outputs:
                tmp = out + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.chmod(tmp, 0o644)
                os.replace(tmp, out)
        except Exception as e:
            print(f"monitor-agent error: {e}", flush=True)
        n += 1
        time.sleep(max(0.1, INTERVAL - (time.time() - start)))


if __name__ == "__main__":
    main()
