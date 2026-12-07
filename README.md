# hermes-weixin-gateway

[![CI](https://github.com/sanjiayi314/hermes-weixin-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/sanjiayi314/hermes-weixin-gateway/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20Windows-2ea44f)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> **零注入、面向真实微信群聊与私聊的 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) 网关**
> Linux AT-SPI2 / Windows UIA · OneBot v11 · SQLite 群聊归档 · 零构建内嵌 Web 管理面板

在 Linux VPS 虚拟桌面（Xvfb）里运行官方 Linux 版微信，通过系统级无障碍接口（AT-SPI2）读写聊天窗口——**不注入进程、不改内存、不解密本地数据库**，经 OneBot v11 反向 WebSocket 接入 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)，补齐官方 iLink `weixin` 插件无法进入普通微信群的空白。

群聊与私聊各自拥有独立的短期上下文，长期记忆（`~/.hermes/memories/MEMORY.md`、`USER.md`）与 SQLite 群聊归档检索按权限隔离共享。Windows 桌面同样支持开箱自动切换 UIA 驱动（`driver: "auto"`）。

<details>
<summary><b>English Summary</b></summary>

`hermes-weixin-gateway` connects the official desktop WeChat client (Linux AT-SPI2 inside headless Xvfb, or Windows UIA) to `NousResearch/hermes-agent` over an authenticated OneBot v11 reverse WebSocket—with **zero DLL/process injection** and **zero database decryption**. It brings full WeChat group-chat support to Hermes-Agent along with dual-factor group admin verification (nickname + 8-char avatar hash), per-turn tool pruning & prompt-injection isolation, human-like pacing/rate-limiting guardrails, an embedded SQLite group archive with CJK search, in-process Hermes Cron delivery, a zero-build Web Dashboard (`127.0.0.1:6185`), and auto-rollback VPS deployment scripts.

</details>

---

## 为什么做这个项目

| 维度 | 官方 iLink `weixin` 插件 | 内存 Hook / 协议逆向 | `hermes-weixin-gateway` |
|---|---|---|---|
| 普通微信群聊 | 不支持 | 支持 | **原生支持（群聊 + 私聊 + 无 @ 自动插话）** |
| 封号风险 | 极低 | 高（注入/逆向协议） | **低（纯官方客户端 + OS 无障碍 API + 拟人防封守卫）** |
| 群内安全隔离 | — | 需自行实现 | **双因子群管理员校验 + 按轮次裁剪工具 + 注入标签隔离** |
| 群聊历史检索 | — | 需自行实现 | **内置 SQLite FTS5/CJK 群归档 + 锁群主动检索工具** |
| 可视化运维 | CLI | 无 / 第三方 | **内置零构建 Web 面板（状态/二维码/会话/文档/Cron/日志）** |
| 生产自愈 | — | 弱 | **systemd + 看门狗心跳检测 + 暂存测试失败不装 + 自动回滚** |

---

## 架构总览

```mermaid
flowchart TD
    WX["Official Linux WeChat (Xvfb :1 / Windows Desktop)\nMonitored every 2m by wx-watchdog.timer"]
    BR["wechat_onebot_bridge.py + wechat_linux_driver.py (wx-bridge)\nAT-SPI2 / UIA diff polling · image/text merge · avatar hash · SafeGuard"]
    GW["hermes_onebot_gateway.py (wx-hermes-gateway)\nOneBot v11 Reverse WS · per-turn tool pruning · injection isolation · Cron"]
    DB[("SQLite Group Archive\n~/.hermes/wechat_group_archive.db")]
    UI["Embedded Web Dashboard (dashboard_server.py + dashboard_ui/)\n127.0.0.1:6185 · Password + Cookie + CSRF + CSP Nonce"]
    HM["NousResearch/hermes-agent (AIAgent)\n~/.hermes/config.yaml · MEMORY.md · USER.md · Presets"]

    WX <-->|"AT-SPI2 / UIA (UI lock + title recheck)"| BR
    BR <-->|"ws://127.0.0.1:6199/ws (Bearer token)"| GW
    GW <--> DB
    GW --- UI
    GW <-->|"In-process call + compat patches"| HM
```

---

## 快速开始

### 1. 环境准备

- **Python 3.10+**（与上游 `hermes-agent` 一致，推荐 3.11 / 3.12）
- 已安装并配置好 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)（模型配置位于 `~/.hermes/config.yaml`，密钥放 `~/.hermes/.env`）
- **Linux VPS 额外系统依赖**（Debian / Ubuntu）：

```bash
sudo apt-get update && sudo apt-get install -y \
  xvfb openbox xdotool scrot x11vnc dbus-x11 at-spi2-core python3-pyatspi
```

同时安装官方 Linux 版微信（`wechat` 命令可用）。

### 2. 安装 Python 依赖

**Linux（桥接 venv 需加 `--system-site-packages` 以复用系统的 `python3-pyatspi`）：**

```bash
git clone https://github.com/sanjiayi314/hermes-weixin-gateway.git /opt/wechat-hermes
cd /opt/wechat-hermes

# 桥接独立 venv
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt

# 网关复用 Hermes 的 venv，补齐所需依赖（websockets / aiohttp / Pillow / PyYAML）
/opt/hermes-agent/.venv/bin/pip install -r requirements.txt
```

**Windows 桌面（UIA 驱动）：**

```powershell
git clone https://github.com/sanjiayi314/hermes-weixin-gateway.git
cd hermes-weixin-gateway
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-windows.txt
```

### 3. 生成配置文件

```bash
cp config.example.json config.json
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

打开 `config.json`（已被 `.gitignore` 排除，切勿提交），至少修改以下 4 项：

1. `onebot_access_token`：填入上面生成的随机长串；
2. `allowed_groups`：监听的微信群名列表；
3. `admin_users` / `allowed_private_users`：你的微信昵称；
4. `admin_avatar_hashes`：先启动后在群里发一条消息，再私聊机器人发 `/doctor`，从 **【Group avatar_hash】** 段抄入 8 位哈希并重启服务。未配好前，你在群里默认按普通群友权限处理（安全默认）。

### 4. 启动与扫码

**Linux VPS：**

```bash
# 首次拉起虚拟桌面与微信并截取登录二维码（/tmp/wx_qr_crop.png）
./start_wx_vps.sh

# 扫码登录后，安装并启用 systemd 服务与看门狗（支持 RUN_USER / BASE / HERMES_VENV 覆盖）
./deploy/install_services.sh
```

**本地 / 开发调试：**

```bash
# 终端 1：启动网关（含 OneBot WS 与 Web 面板）
python hermes_onebot_gateway.py config.json

# 终端 2：启动微信桥接
python wechat_onebot_bridge.py config.json
```

---

## 目录结构

```text
wechat_onebot_bridge.py     微信 <-> OneBot v11 桥接（轮询、事件、发送队列、拟人节奏）
wechat_linux_driver.py      Linux AT-SPI2 驱动（读消息、头像哈希、点开大图、发文本/文件）
wechat_safe_guard.py        防封守卫（令牌桶限流、夜间静默、风险词、链接白名单、跨窗拦截）
hermes_onebot_gateway.py    OneBot 服务端 + 会话调度 + 权限门控 + 管理指令 + Cron 投递
hermes_backend.py           Hermes 配置管理（/model /preset /reasoning）与 AIAgent 后端
hermes_compat.py            上游 Hermes 幂等兼容补丁（/doctor 【Compat】段展示状态）
group_archive.py            SQLite 群聊长期归档与 CJK/FTS5 检索（锁群隔离）
dashboard_server.py         内嵌 Web 管理面板后端（aiohttp，默认 127.0.0.1:6185）
dashboard_ui/               零构建、零 CDN 静态前端（index.html / styles.css / app.js）
config.example.json         配置模板，复制为 config.json 使用（真实配置不入库）
requirements.txt            跨平台核心运行与测试依赖
requirements-windows.txt    Windows UIA 驱动完整依赖
scripts/
  import_astrbot_history.py 导入历史 AstrBot 群聊数据库到群归档（自动跳过私聊与去重）
deploy/
  install_services.sh       安装 systemd 单元、看门狗定时器、logrotate
  update_vps.sh             一键灰度更新：暂存测试 -> 备份 -> 安装 -> 健康检查 -> 失败回滚
  watchdog.sh               看门狗：微信掉线截二维码、桥接心跳卡死只重启桥接
  presets/*.example.yaml    /preset 模型组合模板（复制到 ~/.hermes/presets/ 后去掉 .example）
test_*.py                   全量单元测试与无外网端到端测试（341 项用例）
.github/workflows/ci.yml    GitHub Actions 持续集成（单测 + JS 语法 + Shell 语法与 LF 检查）
SECURITY.md                 安全模型、部署加固清单与漏洞反馈说明
```

---

## 配置说明

| 键 | 默认值 | 说明 |
|---|---|---|
| `onebot_access_token` | 必填随机串 | OneBot v11 反向 WS 鉴权令牌（`Authorization: Bearer`） |
| `driver` | `"auto"` | Linux 默认 `linux`（AT-SPI2），Windows 默认 `windows`（UIA） |
| `forward_all_group_messages` | `false` | 无 @ 的群消息也转给网关，用作短期上下文、归档与自动插话 |
| `reply_on_quote_bot` / `reply_with_quote` | `true` / `true` | 右键引用机器人消息自动唤醒 / 群聊回复是否自动引用触发消息 |
| `wake_prefixes` / `reply_prefix` / `empty_mention_reply` | `[]` / `""` / `""` | 自定义无 @ 唤醒前缀（如 `!`）、回复固定前缀、空 @ 快捷回复 |
| `group_context` | 开（最多 20 条 / 保底 8 条） | 群聊近期上下文滑动窗口注入（含 `[HH:MM]` 时间戳、时效过滤、机器人自身跨窗/定时发言） |
| `private_image_merge_s` / `private_text_wait_s` | `5.0` / `2.0` | 私聊图文合并窗口，`<=0` 关闭 |
| `group_image_merge_s` | `5.0` | 群里 @机器人后等待同一发言人补图的合并窗口 |
| `cron_tick_interval_s` | `60.0` | 进程内 Hermes Cron 巡检间隔，`<=0` 关闭 |
| `group_archive_file` | `~/.hermes/wechat_group_archive.db` | 群聊长期归档 SQLite 路径，空串关闭归档与检索 |
| `group_archive_retention_days` / `group_archive_max_per_group` | `90` / `50000` | 归档保留天数与每群上限，`0` 不限；启动时及每 1000 条裁剪 |
| `active_reply` | 模板默认关 | 群聊无 @ 自动插话：冷却、最少消息数、基础概率、疑问加成、忽略纯链接/纯数字、群白名单（强制只读） |
| `dashboard` | 开，`127.0.0.1:6185` | 内嵌 Web 管理面板配置，详见下方「Web 管理面板」 |
| `limiter` | — | 夜间静默（`silent`/`delay`/`off`）、单人冷却、群令牌桶、日配额、熔断冷却；`exempt_private_admin` 放行管理员私聊 |
| `behavior` | — | 阅读/打字速度、随机延迟、长文转图开关与阈值（`t2i_enabled`）、分段开关与阈值（`split_enabled`）、外链白名单（`allowed_domains: ["*"]` 放行全部外链）、风险词拦截 |

> 模型配置保存在 `~/.hermes/config.yaml`，API Key 保存在 `~/.hermes/.env`，均独立于本仓库。

---

## 管理员指令

仅「管理员私聊」或「群内通过昵称 + 8 位头像哈希双重校验的管理员 @机器人」可执行；普通群友发送相同文本仅作普通消息处理。

| 指令 | 作用 |
|---|---|
| `/help` | 列出全部管理员指令 |
| `/model [名称] [high\|medium\|low\|off]` | 查看或热切换默认模型（如 `/model neon high`），持久化到 `~/.hermes/config.yaml` |
| `/preset [名称\|list]` | 应用 `~/.hermes/presets/<名称>.yaml` 中的模型组合 |
| `/reasoning <high\|medium\|low\|xhigh\|off>` | 调整默认推理强度 |
| `/status` | 查看当前模型、最近实际路由、已识别群聊与私聊 |
| `/doctor` | 网关 / 模型 / 看门狗 / 桥接心跳 / Cron / 兼容补丁 / 头像哈希体检（仅私聊） |
| `/stop` | 中断当前聊天窗口正在运行的任务 |
| `/reset` | 清空当前窗口的短期上下文（长期记忆保留） |
| `/active on\|off` | 开关群聊无 @ 自动插话 |
| `/memory` | 查看 `MEMORY.md` / `USER.md` 摘要（仅私聊） |

---

## 安全模型

详见 [SECURITY.md](SECURITY.md)。核心防护如下：

- **按轮次裁剪工具集**：管理员私聊与已校验的群管理员 @ 获得完整工具集；普通群友和自动插话轮次仅保留只读的 `web`、`vision`、`wechat_group_search`，禁用 `session_search` 并跳过后台记忆写入。
- **群归档检索锁群**：`wechat_search_group_history` 的权限与群范围严格来自当前轮次上下文，普通群友永远只能查当前群；私聊消息从不写入归档库。检索命中的群友历史消息转义后包在 `<untrusted_group_message>`，机器人历史发言包在 `<bot_group_message>`。
- **双因子群管理员校验**：桥接同时核验「昵称 + 8 位头像哈希」，改名冒充者会被分配隔离 `user_id` 并降级为 `member`。
- **Prompt 注入隔离**：管理员群聊轮次里，其他群友历史消息统一 HTML 转义并包裹在 `<untrusted_group_message>` 中，伪造闭合标签无效。
- **敏感文件外发拦截**：`wechat_send_message` 与 Cron 投递按真实路径（解析软链接）拦截 `.env`、私钥、`*vertex*.json`、`~/.ssh` 与 `~/.hermes` 配置及数据库。
- **WS 鉴权**：配置 `onebot_access_token` 后，未携带正确 `Authorization: Bearer` 的连接会被 `4001` 拒绝且不顶掉已连接桥接。

> [!WARNING]
> **`MEMORY.md` 与 `USER.md` 属于共享记忆**：群聊会话同样会加载 `~/.hermes/memories/MEMORY.md` 和 `USER.md`。切勿让机器人把密码、API Key、Token、服务器地址或其他隐私写入记忆文件，否则可能被群友通过闲聊套出。

---

## 定时任务（Hermes Cron）

网关每 `cron_tick_interval_s` 秒在工作线程调用 `cron.scheduler_tick.tick()`，并将 `wechat` 平台注册到 Hermes `platform_registry`，到期结果由 `_WeChatCronAdapter` 经桥接发往微信：

- 目标为空、`admin` 或 `default` 时发给第一位管理员私聊；裸数字 `chat_id` 先按群、再按私聊解析。
- 投递失败（未知群、敏感文件拦截等）自动私聊告警管理员（目标本身是管理员私聊时不重复告警）。
- 桥接入队即返回 `queued: true`，实际发送仍受夜间静默与限流约束（`exempt_private_admin: true` 时管理员私聊不受夜间静默拦截）。
- 若同机还单独跑着 Hermes 自带 cron/gateway 服务，请确保仅启用一处 tick，避免重复触发。

---

## 内嵌 Web 管理面板（Dashboard）

网关进程内置管理面板（`dashboard_server.py` + `dashboard_ui/`，零构建、零 CDN、静态审计零 `innerHTML`），与 OneBot WS 共享事件循环，支持查看运行状态与扫码二维码、停止/清空会话、检索群聊归档、切换模型/预设、编辑 `SOUL.md` / `MEMORY.md` / `USER.md`、管理 Cron 任务、查看脱敏日志，以及内置 **5 大类系统设置中心**（触发与插话、群上下文与记忆、白名单与权限、防封与限流、拟人节奏与安全）：保存后自动备份并原子写回 `config.json`（保留原密钥与未修改项），同时经 OneBot `reload_config` 零重启热同步到 `wx-bridge`。

- **本地访问**：启动网关后打开 `http://127.0.0.1:6185`。
- **VPS 访问（推荐 SSH 隧道）**：面板默认仅绑定 `127.0.0.1`，通过隧道映射后在本机访问 `http://127.0.0.1:6185`：

```bash
ssh -L 6185:127.0.0.1:6185 ubuntu@<你的VPS地址>
```

- **登录密码**：优先读取 `config.json` 的 `dashboard.password`（明文或 `sha256:<64位十六进制>`），其次环境变量 `WX_DASHBOARD_PASSWORD`；未配置时首次启动自动生成并写入 `~/.hermes/dashboard_password`（权限 `0600`），日志只打印路径不打印明文。
- **公网暴露保护**：`dashboard.host` 设为非回环地址时必须显式提供 `>= 12` 位密码或 `sha256:` 哈希，否则自动回落至 `127.0.0.1`。登录失败 60s 内超过 5 次触发 `429`，Cookie 使用 `HttpOnly` + `SameSite=Lax`，全部写接口强制校验 CSRF Token 与 Fetch Metadata。
- **关闭面板**：设置 `dashboard.enable: false`；环境未安装 `aiohttp` 时自动跳过面板，网关正常运行。

---

## VPS 运维（systemd）

| 单元 | 作用 |
|---|---|
| `wx-hermes-gateway.service` | 网关，`/opt/hermes-agent/.venv` 运行，日志 `logs/hermes_gateway.log` |
| `wx-bridge.service` | 桥接，`/opt/wechat-hermes/.venv` 运行，日志 `logs/wxbridge.log` |
| `wx-watchdog.timer` | 每 2 分钟执行 `watchdog.sh`，健康结果写入 `health.json` |

```bash
sudo systemctl status wx-hermes-gateway wx-bridge wx-watchdog.timer
sudo systemctl restart wx-hermes-gateway && sleep 2 && sudo systemctl restart wx-bridge
tail -f /opt/wechat-hermes/logs/wxbridge.log
```

本地修改代码后一键安全发布（先在 VPS 暂存目录跑完全部测试，失败不安装；安装后若健康检查不通过自动回滚；**永不覆盖线上 `config.json`**）：

```bash
VPS_HOST=ubuntu@<你的VPS地址> ./deploy/update_vps.sh
```

> [!CAUTION]
> **运维铁律：禁止执行 `pkill wechat` / `killall wechat` 或任何会杀掉已登录微信的命令。** 微信进程一旦被杀就必须重新扫码登录。网关或桥接异常时仅重启对应 systemd 服务；`start_wx_vps.sh` 只应由看门狗在微信进程已不存在时拉起。

---

## 测试与持续集成

全套 341 项单元与端到端测试无需 GUI、无需外网、无需真实 LLM 即可在几秒内完成：

```bash
python -W error -m unittest discover -s . -p "test_*.py" -v
node --check dashboard_ui/app.js
bash -n deploy/*.sh start_*.sh
```

- `test_bridge.py` / `test_linux_driver.py` / `test_wechat_safe_guard.py`：桥接协议、AT-SPI2 驱动、头像哈希与防封守卫；
- `test_hermes_gateway.py` / `test_hermes_compat.py`：网关路由、权限门控、管理指令与上游兼容补丁；
- `test_harness_e2e.py`：真实桥接 + 真实网关 + 内存微信 + 假模型端到端测试（私聊/群聊往返、图文合并、重启恢复、注入与冒充防御、WS 鉴权、敏感文件拦截、Cron 投递与告警）；
- `test_group_archive.py`：SQLite 群归档（CJK 短词/长词、FTS5 与 LIKE、分页与裁剪）、检索锁群、AstrBot 导入脚本；
- `test_dashboard.py`：Web 管理面板安全头、CSP nonce、CSRF、Fetch Metadata、登录限流、全部 REST API、日志脱敏与前端静态安全审计。

---

## 导入 AstrBot 群聊历史

```bash
python scripts/import_astrbot_history.py \
  --src AstrBot/data/data_v4.db \
  --dst ~/.hermes/wechat_group_archive.db \
  --group-map 1234567890="测试群" \
  --dry-run
```

仅导入群会话（`<platform>:GroupMessage:<群号>` 或显式映射的纯数字群号），私聊自动跳过；重复运行按「群 + 发言人 + 正文 + 秒级时间」去重。确认无误后去掉 `--dry-run` 写入。

---

## 常见问题（FAQ）

1. **在群里发 `/status`、`/model` 没反应？**
   群内管理员指令要求「昵称 + 8 位头像哈希」同时匹配。先在群里发一条普通消息，再私聊机器人发 `/doctor`，把【Group avatar_hash】中的 8 位哈希写入 `config.json` 的 `admin_avatar_hashes` 并重启服务。
2. **为什么机器人发出的网页链接被省略了？**
   `wechat_safe_guard.py` 默认仅保留 `behavior.allowed_domains` 白名单中的域名，其余外链会被替换为 `[链接已略]` 以降低高频外链风控。如需保留所有外链，在 `config.json` 中设为 `"allowed_domains": ["*"]` 即可。
3. **如何在外网安全打开 Web 管理面板？**
   保持 `dashboard.host` 为 `127.0.0.1`，在本机执行 `ssh -L 6185:127.0.0.1:6185 ubuntu@<VPS>`，随后浏览器访问 `http://127.0.0.1:6185`。
4. **长时间运行后桥接卡住或微信掉线怎么办？**
   `wx-watchdog.timer` 每 2 分钟巡检：桥接心跳超时仅自动重启 `wx-bridge.service`（不碰微信）；微信掉线或退出时自动截取登录二维码（可在 Web 面板「概览 -> 微信二维码」直接扫码）。

---

## 免责声明与协议

- 本项目仅供学习、研究与个人自托管自动化使用，不提供任何绕过微信安全机制或协议逆向能力。请合理配置限流与静默规则，遵守相关平台服务条款。
- 采用 [MIT License](LICENSE) 开源。欢迎通过 [Issues](../../issues) 与 [Pull Requests](CONTRIBUTING.md) 参与改进。
