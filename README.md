# hermes-weixin-gateway

> Zero-injection WeChat Group & DM Gateway for [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) (Linux AT-SPI2 / Windows UIA · OneBot v11 · Built-in Web Dashboard)

在 Linux VPS 的虚拟桌面里跑官方 Linux 版微信，用 AT-SPI 无障碍接口读写聊天窗口（不注入进程、不解密数据库），经 OneBot v11 反向 WebSocket 接到
[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)，补齐官方 iLink `weixin` 插件无法进普通微信群的空白。群聊和私聊各自有独立的短期上下文，
长期记忆（`~/.hermes/memories/MEMORY.md`、`USER.md`）和 SQLite 群归档检索按权限隔离共享。

> `wechat_onebot_bridge.py` 在 Linux 上默认使用 AT-SPI2 驱动，在 Windows 上会自动选用 UIA 驱动（`driver: "auto"`）。

---

## 架构

```
+------------------------------------------------------------------+
|  Linux 微信（Xvfb :1 虚拟桌面，wx-watchdog.timer 每 2 分钟巡检）  |
+------------------------------------------------------------------+
            │  AT-SPI 读消息 / 切会话 / 粘贴发送（全局 UI 锁 + 标题复核）
            ▼
+------------------------------------------------------------------+
|  wechat_onebot_bridge.py  + wechat_linux_driver.py  (wx-bridge)  |
|  - 差分轮询、防自回环、图片/文字合并、点开大图                     |
|  - 群管理员 = 昵称 + 8 位头像哈希双重校验，改名冒充降级为 member    |
|  - wechat_safe_guard.py：拟人延迟、限流、夜间静默、风险词拦截       |
+------------------------------------------------------------------+
            │  OneBot v11 反向 WS  ws://127.0.0.1:6199/ws
            │  Authorization: Bearer <onebot_access_token>
            ▼
+------------------------------------------------------------------+
|  hermes_onebot_gateway.py  (wx-hermes-gateway)                   |
|  - 按轮次裁剪工具集（管理员全量 / 群友只读）、注入隔离              |
|  - 管理员斜杠指令、/doctor 诊断、短期上下文原子落盘                 |
|  - 进程内 Hermes Cron ticker -> _WeChatCronAdapter 投递到微信     |
|  hermes_backend.py：HermesConfigManager + HermesAgentBackend      |
|  hermes_compat.py：对上游 Hermes 的幂等兼容补丁                   |
+------------------------------------------------------------------+
            │  进程内直接调用
            ▼
        Hermes-Agent AIAgent（/opt/hermes-agent，~/.hermes/config.yaml）
```

## 目录

```
wechat_onebot_bridge.py   微信 <-> OneBot v11 桥接（轮询、事件、发送队列、拟人节奏）
wechat_linux_driver.py    Linux AT-SPI 驱动（读消息、头像哈希、点开大图、发文本/文件）
wechat_safe_guard.py      防封：令牌桶限流、夜间静默、风险词、跨会话发错拦截
hermes_onebot_gateway.py  OneBot 服务端 + 会话调度 + 权限门控 + 管理指令 + Cron 投递
hermes_backend.py         Hermes 配置管理（/model /preset /reasoning）与 AIAgent 执行后端
hermes_compat.py          上游 Hermes 兼容补丁（/doctor 的【Compat】段显示状态）
dashboard_server.py       内嵌 Web 管理面板（aiohttp，与网关同一事件循环，默认 127.0.0.1:6185 + 密码登录）
dashboard_ui/             面板前端（index.html / styles.css / app.js，零构建、零 CDN）
config.example.json       配置模板，复制为 config.json 使用（config.json 不入库）
deploy/
  install_services.sh     安装 systemd 单元、看门狗定时器、logrotate
  update_vps.sh           一键更新：VPS 暂存目录跑全部测试 -> 备份 -> 安装 -> 重启 -> 失败自动回滚
  watchdog.sh             看门狗：微信掉线截二维码、桥接心跳卡死只重启桥接
  presets/*.example.yaml  /preset 模型组合模板（复制到 ~/.hermes/presets/ 后去掉 .example）
test_*.py                 单元测试与端到端测试（test_harness_e2e.py）
experimental/multi_harness/  已归档的外部 CLI / 多 Harness 实验原型，未接入网关，主测试套件不运行
```

## 配置

1. `cp config.example.json config.json`，至少改这几项：
   - `onebot_access_token`：网关和桥接共用的随机长串（例如 `python -c "import secrets;print(secrets.token_urlsafe(32))"`）；
   - `allowed_groups`：桥接监听的群名；`admin_users` / `allowed_private_users`：你的微信昵称；
   - `admin_avatar_hashes`：先在群里发一条消息，再在私聊发 `/doctor`，从【Group avatar_hash】段抄 8 位哈希。
     没填对之前，你在群里的消息会被当成普通群友（安全的默认）。
2. 其他常用项：

| 键 | 默认 | 说明 |
|---|---|---|
| `forward_all_group_messages` | `false` | 无 @ 的群消息也转给网关，用作上下文和自动插话 |
| `private_image_merge_s` / `private_text_wait_s` | `5.0` / `2.0` | 私聊图片等后续文字、文字等后续图片的合并窗口，`<=0` 关闭 |
| `group_image_merge_s` | `5.0` | 群里 @机器人「看看这张图」后等同一人补图的窗口 |
| `cron_tick_interval_s` | `60.0` | 进程内 Hermes Cron 检查间隔，`<=0` 关闭 |
| `group_archive_file` | `~/.hermes/wechat_group_archive.db` | 群聊长期归档 SQLite 库，空串关闭归档与检索 |
| `group_archive_retention_days` / `group_archive_max_per_group` | `90` / `50000` | 归档保留天数与每群条数上限，`0` 不限；网关启动时及每 1000 条写入裁剪一次 |
| `active_reply` | 开 | 群聊无 @ 自动插话：冷却、最少消息数、概率（插话轮次永远只读）；`/active` 与面板的修改会持久化，改过 config.json 对应字段时以 config 为准 |
| `dashboard` | 开，`127.0.0.1:6185` | Web 管理面板，见下方「Web 管理面板」 |
| `limiter` | — | 夜间静默时段、单人冷却、群令牌桶、日配额；`exempt_private_admin` 让管理员私聊不受夜间静默影响 |
| `behavior` | — | 阅读/打字速度、延迟范围、长文转图阈值、允许保留的链接域名（`allowed_domains: ["*"]` 放行全部外链） |

模型配置在 VPS 的 `~/.hermes/config.yaml`，凭据放 `~/.hermes/.env`，都不在本仓库。

## 管理员指令

只有「管理员私聊」或「群内通过头像哈希校验的管理员 @机器人」才会执行；其他人发同样的文字只会当普通聊天。

| 指令 | 作用 |
|---|---|
| `/help` | 列出全部指令 |
| `/model [名称] [high\|medium\|low\|off]` | 查看或热切换默认模型（如 `/model neon high`），写入 `~/.hermes/config.yaml` |
| `/preset [名称\|list]` | 应用 `~/.hermes/presets/<名称>.yaml` 里的模型组合 |
| `/reasoning <high\|medium\|low\|xhigh\|off>` | 调整默认思考强度 |
| `/status` | 当前模型、最近实际路由、已识别的群和私聊 |
| `/doctor` | 网关 / 模型 / 看门狗 / 桥接心跳 / Cron / 兼容补丁 / 头像哈希诊断（仅私聊） |
| `/stop` | 中断当前窗口正在运行的任务 |
| `/reset` | 清空当前窗口的短期上下文（长期记忆保留） |
| `/active on\|off` | 开关群聊无 @ 自动插话 |
| `/memory` | 查看 MEMORY.md / USER.md 摘要（仅私聊） |

## 安全模型

- **按轮次裁剪工具**：管理员私聊和已校验的群管理员 @ 拿到完整工具集（文件、终端、浏览器、记忆、定时任务、跨窗发信等）；
  普通群友和自动插话只剩只读的 `web`、`vision` 与 `wechat_group_search`，`session_search`（可跨会话检索私聊）被禁用，并跳过后台记忆写入。
- **群归档检索锁群**：`wechat_search_group_history` 的权限和群范围只取自本轮上下文，普通群友轮次永远只能查当前群
  （`target`、别的群的消息 `#id` 一律无效）；私聊消息从不写入归档库。检索结果里普通群友的消息同样转义后包在
  `<untrusted_group_message>` 里，机器人以前的发言用 `<bot_group_message>`，防止历史消息里的注入指令生效。
- **群管理员双重校验**：桥接用「昵称 + 头像哈希」判定管理员，改名冒充者会被换成另一个 user_id 并降级为 member。
- **注入隔离**：管理员群聊轮次里，其他群友的历史消息统一 HTML 转义后包在 `<untrusted_group_message>` 里，
  伪造 `</untrusted_group_message>` 闭合标签无效。
- **外发文件拦截**：`wechat_send_message` 工具和定时任务投递都会拒绝 `.env`、私钥、`*vertex*.json` 等凭据文件、
  `~/.ssh` 等目录、`~/.hermes` 下的配置与数据库，软链接按真实路径检查。
- **WS 鉴权**：配置了 `onebot_access_token` 后，未携带正确 `Authorization: Bearer` 的连接会被 4001 关闭，且不会顶掉已连接的桥接。

> ⚠️ **MEMORY.md 是共享记忆**：群聊会话同样会加载 `~/.hermes/memories/MEMORY.md` 和 `USER.md`。
> 绝对不要让机器人把密码、API Key、token、服务器地址或其他隐私写进去，否则群友可能通过闲聊套出来。

## 定时任务（Hermes Cron）

网关进程每 `cron_tick_interval_s` 秒在工作线程里调用一次 `cron.scheduler_tick.tick()`，并把 `wechat` 平台注册到
Hermes 的 `platform_registry`，到期任务的结果由 `_WeChatCronAdapter` 经 bridge 发到微信：

- 目标为空、`admin` 或 `default` 时发给第一个管理员的私聊；裸数字 chat_id 先按群、再按私聊解析；
- 投递失败（未知群、敏感文件等）会给管理员私聊发一条告警，失败目标本身就是管理员私聊时不再告警；
- bridge 在入队时就回 `ok`，所以工具与 Cron 拿到的 `queued: true` 表示「已排队」，真正发送仍受夜间静默和限流约束：
  凌晨的群推送会被 `night_silent` 丢弃，管理员私聊在 `exempt_private_admin: true` 时照常送达；
- `/doctor` 的【Cron】段显示开关、间隔、平台注册状态、上次 tick 时间、累计任务数和最近错误。

如果同一台机器上还单独跑着 Hermes 自带的 gateway/cron 服务，请确认只有一处在 tick，避免同一任务被执行两次。

## Web 管理面板（Dashboard）

网关进程内置一个管理面板（`dashboard_server.py` + `dashboard_ui/`），和 OneBot WS 跑在同一个事件循环里，
可以看运行状态和扫码二维码、停止/清空会话、搜索群聊归档、切换模型/预设、编辑 `SOUL.md` / `MEMORY.md` / `USER.md`、
管理 Hermes 定时任务、调整自动插话参数、查看脱敏后的日志。

- **本地**：启动网关后打开 `http://127.0.0.1:6185`。
- **VPS**：面板默认只监听回环地址，用 SSH 隧道访问，然后在本机浏览器打开 `http://127.0.0.1:6185`：

  ```bash
  ssh -L 6185:127.0.0.1:6185 ubuntu@<你的VPS地址>
  ```

- **密码**：优先用 config.json 的 `dashboard.password`（明文，或 `sha256:<64位十六进制>`），其次环境变量
  `WX_DASHBOARD_PASSWORD`；都没设时首次启动自动生成并保存到 `~/.hermes/dashboard_password`（权限 0600），
  日志里只打印这个路径，不打印密码。查看：`cat ~/.hermes/dashboard_password`。
- `dashboard.host` 设成非回环地址（如 `0.0.0.0`）时，必须同时显式配置 >= 12 位的密码或 sha256 哈希，
  否则网关会拒绝对外暴露并回落到 `127.0.0.1`。即使满足条件，也建议只通过 SSH 隧道或带 HTTPS 的反向代理访问。
- 登录失败 60 秒内超过 5 次返回 429；会话 Cookie 为 HttpOnly + SameSite=Lax，所有写操作都校验 CSRF Token。
- `dashboard.enable: false` 关闭面板；没装 `aiohttp` 时面板自动关闭，网关照常运行。
- `dashboard.log_files` 可改日志路径（相对路径按 config.json 所在目录解析）。

## VPS 运维（systemd）

| 单元 | 作用 |
|---|---|
| `wx-hermes-gateway.service` | 网关，`/opt/hermes-agent/.venv` 运行，日志 `logs/hermes_gateway.log` |
| `wx-bridge.service` | 桥接，`/opt/wechat-hermes/.venv` 运行，日志 `logs/wxbridge.log` |
| `wx-watchdog.timer` | 每 2 分钟跑 `watchdog.sh`，结果写 `health.json` |

```bash
sudo systemctl status wx-hermes-gateway wx-bridge wx-watchdog.timer
sudo systemctl restart wx-hermes-gateway && sleep 2 && sudo systemctl restart wx-bridge
tail -f /opt/wechat-hermes/logs/wxbridge.log
```

本地改完代码后一键更新（先在 VPS 暂存目录跑完整测试，失败什么都不装；装完服务不健康自动回滚，永远不覆盖线上 `config.json`）：

```bash
VPS_HOST=ubuntu@<你的VPS地址> deploy/update_vps.sh
```

**铁律：禁止执行 `pkill wechat` / `killall wechat` 或任何会杀掉已登录微信的命令。** 微信一旦被杀就要重新扫码登录。
网关或桥接异常时只重启对应的 systemd 服务；`start_wx_vps.sh` 只应由看门狗在微信进程已经不存在时调用。

## 测试

```bash
python -m unittest discover -s . -p "test_*.py" -v
```

- `test_bridge.py`、`test_linux_driver.py`、`test_wechat_safe_guard.py`：桥接、驱动与防封逻辑；
- `test_hermes_gateway.py`、`test_hermes_compat.py`：网关路由、权限、指令与兼容补丁；
- `test_harness_e2e.py`：真实桥接 + 真实网关 + 内存微信 + 假模型的端到端用例（私聊/群聊往返、图片合并、重启恢复、
  注入与冒充防御、WS 鉴权、敏感文件拦截、夜间 Cron 投递与失败告警），不需要 GUI、网络或真实模型。
- `test_group_archive.py`：群归档库（CJK 短词/长词检索、特殊符号、分页、裁剪、FTS5 与 LIKE 两种模式）、
  检索工具锁群与注入转义、AstrBot 历史导入脚本。
- `test_dashboard.py`：Web 管理面板（登录限流、CSRF、Fetch Metadata、CSP nonce、安全响应头、全部 REST 接口、
  文档白名单与备份、日志脱敏、二维码路径校验、前端无 innerHTML 等静态审计），只监听回环临时端口。

## 导入 AstrBot 群聊历史

```bash
python scripts/import_astrbot_history.py --src AstrBot/data/data_v4.db \
    --dst ~/.hermes/wechat_group_archive.db --group-map 1234567890="测试群" --dry-run
```

只导入群会话（`<platform>:GroupMessage:<群号>`，或已确认是群号的纯数字会话），私聊一律跳过；
重复运行按「群 + 发言人 + 正文 + 秒级时间」去重。去掉 `--dry-run` 才会写入。导入的行早于
`group_archive_retention_days` 时会在下次网关启动时被裁剪，需要长期保留就把该值调大或设为 `0`。
