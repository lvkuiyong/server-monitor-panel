# 服务器实时监控面板

一个轻量的单机监控面板：采集器每 5 秒采样一次本机状态，写成 `stats.json`，
浏览器打开一个单文件页面就能看。不发告警，只负责随时看。

## 功能清单

- CPU：使用率、核数、负载 1 / 5 / 15 分钟、CPU 型号、系统、内核、启动时间
- 内存：使用率、已用 / 总量、可用 / 缓存 / 缓冲、Swap（已用 / 总量）
- 磁盘：使用率、已用 / 总量、读写速率、inode 已用 / 总量
- 网络：实时上下行速率、累计上下行流量、TCP 已建立连接数
- 在线时长、服务状态（systemd 服务是否 active）
- CPU 与网速最近 6 分钟曲线图
- 占用 CPU / 内存前 5 的进程（只取进程名，不取命令行）
- 延迟与丢包：页面每次拉 `stats.json` 的实测往返耗时和最近 24 次成功率
- 每项指标一条 24 格分段条，手机单列、电脑两栏仪表盘，深色 / 浅色自适应
- 可选 fail2ban 封禁数（当前封禁 / 累计封禁）

## 界面效果

打开页面后顶部是两张曲线图（CPU 使用率、实时网速），下面是一张服务器卡片：

- CPU / 内存 / 磁盘 / 负载四个指标格，每格一个大数字加一条分段条
- 上下行两行：左边实时速率，右边累计流量
- 延迟、丢包两格，下面是最近 24 次历史分段条
- 内存明细、Swap、inode、磁盘读写、TCP 连接数
- 占用前 5 的进程表，条长按占总量的百分比算
- 服务状态是一排小圆点标签：绿是运行中，红是停了，黄是未知

数据每 5 秒自动刷新，连接中断会显示提示并自动重试。

## 快速开始（本地试跑）

依赖只有 Python 3.8+，无第三方包，仅支持 Linux（采集器读 `/proc`）。

```bash
# 1. 不用配置文件，先用内置默认配置跑起来（默认写 ./stats.json）
python3 monitor-agent.py

# 2. 另开一个终端，在同一目录起一个静态文件服务
python3 -m http.server 8000

# 3. 浏览器打开 http://localhost:8000/index.html
```

注意：直接双击打开 `index.html` 看不到数据，因为浏览器不允许 `file://` 页面用
`fetch` 读本地文件，必须走 HTTP 服务。上面用 Python 自带 `http.server` 就够了。

想用配置文件跑：

```bash
cp config.example.json config.json
# 按自己的机器改 config.json（见下文“配置说明”）
python3 monitor-agent.py --config config.json
```

也可以用环境变量指定配置：`MONITOR_CONFIG=/etc/server-monitor/config.json python3 monitor-agent.py`。

## 生产部署

### 1. 放文件

```bash
sudo mkdir -p /opt/server-monitor /etc/server-monitor /var/lib/server-monitor
sudo cp monitor-agent.py index.html /opt/server-monitor/
sudo cp config.example.json /etc/server-monitor/config.json
# 把 index.html 也拷一份到 stats.json 所在的目录，页面用相对路径拉 stats.json
sudo cp index.html /var/lib/server-monitor/
sudo nano /etc/server-monitor/config.json   # 改服务列表、服务器名、输出路径
```

### 2. systemd 常驻

```bash
sudo cp monitor-agent.service /etc/systemd/system/
# 先按实际路径检查 service 文件里的 ExecStart 和 --config 路径
sudo systemctl daemon-reload
sudo systemctl enable --now monitor-agent
sudo systemctl status monitor-agent
sudo journalctl -u monitor-agent -f   # 看日志，确认开始写 stats.json
```

### 3. 用 Caddy 或 Nginx 托管页面

只托管静态文件即可，采集器和页面之间没有后端接口。

Caddy（`Caddyfile`）：

```caddy
monitor.example.com {
    root * /var/lib/server-monitor
    file_server
}
```

Nginx：

```nginx
server {
    listen 80;
    server_name monitor.example.com;
    root /var/lib/server-monitor;
    location / {
        try_files $uri $uri/ =404;
    }
}
```

上面两个例子都假设 `index.html` 和 `stats.json` 都在 `/var/lib/server-monitor/`。
如果你的 `output_paths` 指向别的目录，就把 `index.html` 拷到那个目录，或把
`root` 改成那个目录。建议给监控页加访问控制（例如 Caddy / Nginx 的 basic_auth
或只在内网放行），不要直接公开到互联网。

## 配置说明

配置文件是 JSON，见 `config.example.json`。不写配置文件时用内置默认值。

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `interval_seconds` | `5` | 采样间隔（秒），页面也是每 5 秒拉一次，改这里建议同步改页面里的 `setInterval` |
| `interface` | `""`（自动） | 网卡名，如 `eth0`、`ens3`。留空时自动找第一张非 lo 网卡 |
| `output_paths` | `["./stats.json"]` | `stats.json` 的输出路径列表，可写多个，采集器会同时写这几份 |
| `server_name` | `"我的服务器"` | 卡片上显示的服务器名 |
| `server_flag` | `""` | 服务器名前的小标识，如国旗 emoji，可留空 |
| `server_subtitle` | `""` | 卡片名下的一行小字说明，可留空 |
| `services` | Nginx、Docker、SSH | 要显示的服务列表，每项是 `{"label": "页面显示名", "unit": "systemd 服务名"}`。不需要的删掉，想加的照这个格式加，例如 `{"label": "Caddy", "unit": "caddy"}` |
| `fail2ban_jail` | `null`（关闭） | 填 fail2ban 的 jail 名（如 `"sshd"`）后显示封禁数；不用的保持 `null`。本机没装 fail2ban 时这一项不显示 |
| `top_processes_limit` | `5` | 占用前 N 的进程，CPU 和内存各取 N 个 |
| `service_check_every` | `6` | 每隔多少次采样查一次服务状态和 Top 进程。默认 6 次 × 5 秒 = 每 30 秒查一次，平时只读 `/proc`，省开销 |

服务列表是通用的：不要把只有你自己机器上才有的服务写死进去，换机器时只改
`config.json` 里的 `services` 即可，不用改代码。

## 数据格式

`stats.json` 的结构（页面按这个结构渲染）：

```json
{
  "updated_at": "2026-12-01T12:00:00+08:00",
  "servers": [
    {
      "name": "我的服务器",
      "cores": 2,
      "cpu_pct": 12.3,
      "load1": 0.2,
      "load5": 0.3,
      "load15": 0.25,
      "mem_used": 123456789,
      "mem_total": 1234567890,
      "disk_used": 1234567890,
      "disk_total": 12345678901,
      "net_down_bps": 12345.6,
      "net_up_bps": 1234.5,
      "net_down_total": 123456789,
      "net_up_total": 12345678,
      "uptime_s": 86400,
      "services": {"Nginx": "active", "SSH": "active"},
      "top_cpu": [{"name": "nginx", "cpu": 1.2, "mem": 0.5}]
    }
  ]
}
```

`servers` 是数组：一个采集器只写自己这一项，页面会自动渲染多张卡。
以后想看多台机器，把各台的 `stats.json` 合并成一个 `servers` 数组即可。

## 目录结构

```text
server-monitor-panel/
├── monitor-agent.py         # 采集器：Python 3 标准库，无第三方依赖
├── index.html               # 监控页：单文件，无外部依赖，每 5 秒拉 stats.json
├── config.example.json      # 配置示例，复制为 config.json 再改
├── monitor-agent.service    # systemd 服务模板，部署时按实际路径改 ExecStart
├── README.md
├── LICENSE                  # MIT
└── .gitignore               # 忽略 stats.json、config.json、日志、__pycache__
```

`config.json` 和生成的 `stats.json` 不进仓库：前者是你的本地配置，后者是运行时数据。

## 隐私说明

- 采集器只读本机 `/proc`、`/sys`、`ps`、`systemctl`，不改任何系统配置。
- Top 进程只取进程名（从可执行文件名取），不读命令行，不泄露启动参数。
- 页面展示的只是本机运行状态，不含任何账号、密码、密钥信息。
- 不要把监控页直接公开到互联网，建议加 basic_auth 或只在内网访问。

## 适用范围与限制

- 仅支持 Linux；Windows / macOS 上采集器读不到 `/proc`，跑不起来。
- 只做展示，不发告警。需要出问题时通知，配合你自己的监控告警另外做。
- 服务状态依赖 `systemctl`，没用 systemd 的系统上服务状态会显示 unknown。

## 许可证

MIT，见 `LICENSE`。
