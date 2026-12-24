# HNFNU EAMS 直连 HTTP 选课监控工作台

面向湖南第一师范学院（HNFNU）EAMS 教务选课系统的 **Electron 桌面工作台**、**本地 Web 工作台** 与 **终端监控工具**。余量轮询与选课提交均采用直连 HTTPS 请求，严格限制在 `https://jwgl.hnfnu.edu.cn:9080/eams/` 范围内，不使用 Playwright。

> [!IMPORTANT]
> **合规与署名提示**：本项目仅供个人学习与合理辅助使用，请严格遵守相关法律法规及学校教务系统规则，严禁恶意高频请求或商业牟利。本项目采用 [MIT License](LICENSE) 开源，**允许自由修改与二次创作，但必须保留原协议与作者署名及仓库出处**。详见文末 [免责声明与合规使用说明](#免责声明与合规使用说明) 与 [开源协议与二次创作说明](#开源协议与二次创作说明)。

## 获取与运行

### 方式一：下载预编译发行版（推荐）

可从 GitHub Releases 下载对应平台的安装包或便携包（支持 Windows / macOS / Linux 的 `amd64` 与 `arm64`）：

- **Electron 桌面版（内置教务浏览器，零外部浏览器）**：
  - Windows：`hnfnu-monitor-electron-windows-amd64-Setup-<version>.exe` / 便携 `.zip`
  - macOS：`hnfnu-monitor-electron-macos-<arch>-<version>.dmg` / 便携 `.zip`（首次打开如遇未公证提示，可在终端执行一次 `xattr -cr /Applications/hnfnu-monitor-electron.app`）
  - Linux：`hnfnu-monitor-electron-linux-<arch>-<version>.deb` / 便携 `.tar.gz`
- **轻量核心版（仅本地 Web 工作台与终端 CLI）**：
  - Windows：`hnfnu-monitor-windows-amd64-Setup-<version>.exe` / `hnfnu-monitor-windows-<arch>-dynamic.zip`
  - macOS / Linux：`hnfnu-monitor-<os>-<arch>-dynamic.tar.gz`

打包版程序默认以 `web` 模式启动，自动选择可用端口（从 `8765` 开始）并在默认数据目录中初始化 `courses.json` 与 SQLite 数据库：

- Windows：`%LOCALAPPDATA%\hnfnu-monitor`
- macOS：`~/Library/Application Support/hnfnu-monitor`
- Linux：`$XDG_DATA_HOME/hnfnu-monitor`（默认 `~/.local/share/hnfnu-monitor`）

### 方式二：从源码运行

```powershell
python -m pip install -r requirements.txt
python main.py init
python main.py web
```

如需在源码环境启动 **Electron 桌面工作台**（会自动拉起本地 Python 后端）：

```powershell
cd electron
npm install
npm start
```

> 仓库同时提供 `courses.example.json`（常规配置示例，供 `python main.py init` 复制）与 `courses.strategy.example.json`（含突发加速轮询与 `hybrid` 额度策略的进阶示例）。

## 登录与 HTTP 会话连接

在本地 Web 工作台（默认 `http://127.0.0.1:8765`）或 Electron 桌面版中，提供四种会话接入方式，所有凭证与 Cookie 均仅保存在进程内存中，绝不写入 `courses.json`：

1. **网页内直接登录（免开外部浏览器）**（在 **会话** 页）：
   - **账号密码**：支持教务系统与校园统一身份认证（`*.hnfnu.edu.cn`）表单、图形验证码及 SHA1 盐值登录；登录成功后自动识别当前开放选课轮次（`stdElectCourse!data.action` 与 `stdElectCourse!queryStdCount.action`）并加载课程表。如检测到统一认证前端加密脚本或滑块/人机验证，会引导切换至桌面版「教务内嵌」页或专用浏览器。
   - **扫码登录**：支持 **微信扫码**（仅允许官方微信/企业微信扫码域名 `open.weixin.qq.com` / `lp.open.weixin.qq.com` / `open.work.weixin.qq.com` / `login.work.weixin.qq.com`）与 **第一师范 APP 扫码**（校园 CAS 二维码接口），手机确认后自动接管会话并识别轮次。
2. **Electron 桌面版「教务内嵌」标签页**：
   - 在应用内置视图（独立持久分区 `persist:hnfnu-eams`）中直接打开 EAMS 完成账号密码、统一认证、滑块或扫码登录；进入选课页时会自动拦截捕获 `stdElectCourse!data.action` 与 `stdElectCourse!queryStdCount.action`，点击 **一键同步会话与课程表** 即可连接。
3. **专用浏览器登录同步（Edge / Chrome / Chromium）**：
   - 点击 **打开 EAMS** 启动独立用户配置目录（默认 `.hnfnu-edge-profile`，本地调试端口 `127.0.0.1:9223`）的浏览器窗口（优先 Microsoft Edge，macOS/Linux 未安装 Edge 时自动回退查找 Chrome/Chromium）。
   - 完成人工登录后，可点击 **同步登录状态** 或 **自动识别轮次 URL** 自动发现并填入 `course_list_url` 与 `course_count_url`。
4. **手动配置 URL 与粘贴 Cookie（兜底方式）**：
   - 在浏览器开发者工具 Network 面板复制 `stdElectCourse!data.action`（或 `stdElectCourse!defaultPage.action`）填入「课程列表地址（`course_list_url`）」。
   - 若存在独立的 `stdElectCourse!queryStdCount.action`（包含 `lessonId2Counts`），将其完整 URL 填入「人数查询地址（`course_count_url`）」；若课程表响应已内含人数信息，则留空即可。
   - 「Cookie」留空将自动同步专用浏览器登录态，也可手动粘贴 `Cookie` 请求头后点击 **连接会话**。

### 会话恢复与安全边界

- 服务端会解析每一行课程的真实教学班 ID（`lesson_id`）、选课动作、学分、上课时间段（`arrangeInfo`）以及已知的 EAMS 已选状态（`takedLessonsStr`）。
- `courses.json` 中的 `selection_url` 为可选项。省略时，监控程序会根据 `course_list_url` 自动推导 `stdElectCourse!batchOperator.action` 及当前的 `profileId`；如果当前 EAMS 页面暴露了其他选课接口，可显式配置该项。
- 验证码、滑块验证及其他交互式人工校验保持人工操作。基于专用 Edge 同步的会话在登录失效后会按 `session_recovery_attempts`（默认 1 次）自动尝试同步恢复；网页直登、扫码、内嵌同步或手动粘贴的会话失效后需重新登录或同步。
- 所有轮询、选课与预检请求在跟随重定向前都会校验目标地址，绝不向 `https://jwgl.hnfnu.edu.cn:9080/eams/` 之外发送 EAMS 请求；登录流程仅限 `*.hnfnu.edu.cn`（扫码登录额外允许上述官方微信/企业微信扫码域名）。

## 工作台功能概览

Web / Electron 工作台包含以下功能视图（支持浅色 / 深色主题切换）：

- **总览**：实时展示主机与当前进程的 CPU、内存占用，以及 EAMS 累计请求数与收发数据量（每 2 秒采样，支持 15 分钟 / 1 小时趋势图），提供运行状态摘要与常用快捷操作。
- **会话** / **教务内嵌（仅桌面版）**：完成登录、轮次自动识别与 HTTP 会话连接。
- **课程**：浏览并搜索已加载的 EAMS 教学班目录，批量勾选加入监控并单独勾选是否授权「允许自动选课（`auto_click`）」。
- **监控**：查看目标教学班优先级、实时余量与选课状态，支持立即检查、开始监控、开始蹲课、停止运行，以及单行 **打开 / 核实 / 核实后重试 / 释放占用 / 删除** 操作。
- **任务**：配置定时蹲课与 **正点直打模式**（`scheduled_direct_submit`），执行 **立即只读预检**，查看各阶段请求/核实耗时（P50/P95/P99）及首次核实结果分布。
- **通知**：查看桌面通知、Webhook、声音提醒通道状态与待确认关键告警，浏览并按课程序号筛选本地 SQLite 历史事件（支持分页加载）。
- **时间**（同时提供独立页 `/clock`）：服务端 HTTP `Date` 高精度时钟校准与整点触发模拟预览。
- **设置**：查看关键运行参数摘要，直接格式化、校验并保存 `courses.json`（原子写入并自动保留 `.bak` 备份）。

## 自适应轮询与请求节奏

监控程序默认每秒检查一次课程余量。该过程为只读监控：**开始监控**（或 **开始只读监控**）以及终端命令 `run` / `check` 绝不会提交选课请求。如需对明确配置了 `auto_click: true` 的课程自动提交选课，请使用 **开始蹲课**（或 **立即开始蹲课**）以及 **设置定时蹲课** 功能。

```json
{
  "poll_interval_seconds": 1,
  "fast_poll_interval_seconds": 1,
  "fast_poll_windows": [
    {
      "start_at": "2026-09-01T09:50:00+08:00",
      "end_at": "2026-09-01T10:30:00+08:00"
    }
  ]
}
```

- 加速时间窗口（`fast_poll_windows`）必须包含带时区信息的 ISO 8601 时间值，且各窗口之间不能重叠，`fast_poll_interval_seconds` 不得大于 `poll_interval_seconds`。
- 主监控循环使用 `poll_interval_seconds`（最小 1 秒），并在连续请求失败后应用指数退避（最高 300 秒）。
- 可选配置 `camping_poll_interval_seconds`（0.2–60 秒）单独控制蹲课期间的轮询与调度间隔；可选开启突发加速（`burst_enabled`，默认关闭，见 `courses.strategy.example.json`），在临近定时开抢（`hot_lead_seconds`）或目标余量逼近阈值（`hot_seat_margin`）时按 `burst_poll_interval_seconds`（默认 0.2 秒）短暂加速（`burst_duration_seconds` 默认 20 秒），并受 `max_burst_requests`（默认 40）、每分钟请求上限（`max_requests_per_minute`，默认 180）及连续错误熔断（`error_circuit_threshold` / `circuit_open_seconds`）约束。
- 请求调度最小间隔由 `monitor_request_interval_seconds`（默认 1.5 秒；维持默认值时沿用 `request_interval_seconds`）控制，与监控轮询周期相互独立。高频轮询会增加教务系统负载，请仅在服务规则允许的情况下使用。

## 选课策略、优先级队列与蹲课操作

- **额度与并发控制**：当目标开启 `auto_click` 且出现空位时，系统会在提交选课前以原子方式预留一个选课额度（受 `max_successful_selections` 上限控制，默认 2）。`conservative` 策略会同时计入已确认成功与待核实（未决）的尝试；可选的 `hybrid`（超过 `unverified_quota_grace_seconds` 后放宽）与 `optimistic` 模式会放宽未决结果对本地额度的占用，但进行中的请求始终占用额度。
- **本地约束检查**：默认开启本地课表时间冲突检查（`conflict_check_enabled: true`），可选配置学分上限（`max_credits`，默认 `0` 表示不限制）；未核实的请求仍参与课表冲突、学分与额度检查。
- **队列与执行顺序**：开启 `queue_mode` 后，普通蹲课每轮按 `priority` 升序最多向一个目标发起选课操作；关闭时，同一轮可依次向多个目标提交。定时直打按优先级依次处理通过预检的目标，随后恢复普通蹲课。Web 工作台收到提交响应后将核实放到后台；无额度时会在后续轮询中重新评估仍有余量的目标。
- **成功判定与后台对账**：默认通过只读方式读取 EAMS 已选列表（`takedLessonsStr`）核实成功；`trust_selection_response` 为可选的基于响应文本判定模式。未决尝试会由后台任务按 `reconcile_interval_seconds` / `unverified_reconcile_delay_seconds` 自动对账（最多 `unverified_max_reconcile_attempts` 次）；配置 `reverify_after_seconds` 后，已成功的选课还会延迟复核以防教务回滚。
- **可选乐观双发**：`optimistic_dual_shot` 默认关闭，仅在显式开启端点幂等性确认（`idempotency_verified: true`）且 `submission_max_attempts >= 2`、`max_concurrent_submissions = 2` 时允许启用。

### 有余量时如何恢复

- 每次操作的发送上限由 `submission_max_attempts` 和旧字段 `submission_attempts` 的较大值决定，最多 5 次。明确的“尚未开放”按 `submission_retry_backoff_seconds` 在本轮退避重试；明确的“操作过快”直接进入冷却。
- 如果本次操作最终因尚未开放、业务限流或已核实失败的系统繁忙而失败，同一空位周期允许额外恢复一次，恢复操作只发送 1 次。冷却至少为 `submission_interval_seconds`，并遵守服务端的 `Retry-After`。必须重新观测到实时余量，重启不会重置次数。例如正常操作上限为 3 次，符合上述条件时同一周期最多再发送 1 次。
- 课程满员后等待下次放位。确认的时间冲突、学分限制、选课已结束和资格限制不会自动重发。验证码仍须人工处理。网络中断、HTTP 429 或 5xx 等结果不明确时保留核实流程，默认不会重发；只有显式开启端点幂等确认（`idempotency_verified: true`）且符合对应重试条件（`submission_retry_on_transport_error` / `submission_retry_on_5xx` / `throttle_retry_cap_seconds` / `submission_retry_on_unparsed_response`）并先只读核实确认未选中后，才允许重放（普通蹲课还会先刷新余量）。
- 配置独立人数接口后，缺失的实时人数显示为“人数未知”，不使用目录旧值触发普通选课。下一轮继续查询人数，持续缺失约 30 秒后重新读取目录。定时直打仍按用户勾选的设置跳过首次余量检查。
- **核实**、**核实后重试**、**释放占用** 用于人工处理未决请求。停止蹲课后不会发起新的自动提交，已发送请求的只读核实仍可完成。

## 服务端时钟校准

在工作台的 **时间** 页或独立页面 `http://127.0.0.1:8765/clock` 中，可执行免登录的服务端时钟校准：

- 默认向 EAMS 首页（或已配置的人数/课程接口）发送轻量 `HEAD` 请求（不支持时自动降级为 `GET`，不跟随重定向），错峰采样（默认 8 次、间隔 220ms，支持 1–15 次、100–2000ms），通过对多组 HTTP `Date` 整秒截断区间求交集，将时钟偏差（服务端 − 本机）收敛至百毫秒级以内，并绘制偏移收敛区间图与采样明细。
- 自动基于实测网络往返耗时计算单程耗时推荐值（`RTT / 2`），可一键填入 `scheduled_lead_ms`（0–5000ms）并开启 `server_clock_enabled`，同时提供整点触发模拟预览（生效公式：`目标时间 − 偏差 − 提前量`）。
- 若教务网暂不可达，可切换探测目标为内置的 **标准北京时间（公网参考）**；公网时间源始终使用独立的无 Cookie HTTP 客户端。

## 定时预检、保活与性能统计

- 在工作台的 **任务** 页点击 **立即只读预检**，可查看每门课程的教学班 ID、提交动作、已选状态、余量、学分、课表信息和直打资格。预检不会提交选课，缺失的课表与学分信息显示为未知，最终以教务系统判定为准。
- 设置定时蹲课后，在漫长等待期间会按 `session_keepalive_interval_seconds`（默认 300 秒，设为 0 关闭）周期性执行会话保活；在开抢前 `scheduled_preflight_seconds`（默认 60 秒，范围 30–300 秒）自动执行有界、只读的会话与目录预检（最多 `preflight_max_attempts` 次，默认 3 次），并在开抢前完成历史未决核实。直打仅处理通过检查的课程；预检失败或超时会取消自动提交，`degrade_mode` 设为 `monitor_only`（默认）时自动转为只读监控。
- 临近开抢（约提前 10 秒）会执行一次连接与状态预热：启用 `server_clock_enabled` 时复用同一教务连接池执行 5 次快速校时，未启用时刷新课程目录与预检目标，均受 `preflight_final_grace_seconds`（默认 2 秒）预留时间约束。定时任务到点后先执行首次触发，完成后再清除 `courses.json` 中的 `scheduled_start_at` 计划状态，避免热路径写盘阻塞。
- 任务页按阶段（`定时触发偏差`、`余量请求`、`数据解析`、`触发至首次发送`、`提交排队`、`提交响应`、`核实总耗时`）显示最近 256 条样本的最近值和 P50、P95、P99（单位：毫秒）。正触发偏差代表晚于补偿后的计划时间；`触发至首次发送` 从发现空位或直打批次开始计时，截止到通过信号量与请求调度、即将调用 HTTP 客户端的时刻；网络传输和服务端处理计入 `提交响应`；`核实总耗时` 包含等待与读取，受 `verification_deadline_seconds` 限制。结果分布统计首次处理结果，后续人工核实与后台对账以监控记录为准。统计仅保存在进程内，不记录请求正文或 Cookie。

## 通知提醒

- **桌面通知**（`notifications.desktop`，默认 `true`）：支持 Windows（`winotify`）、macOS（`osascript`）与 Linux（`notify-send`），无桌面通知工具时退回终端响铃。
- **声音提醒**（`notifications.sound`，默认 `false`）：在关键告警（选课成功、需要人工验证、核实超时、选课回滚、预检失败）时播放系统提示音（Windows `winsound` / macOS `afplay` / Linux `paplay` 或 `canberra-gtk-play`），并按 `critical_repeat_seconds`（默认 15 秒）周期重复提醒直至在界面确认；普通事件按 `event_dedup_window_seconds`（默认 300 秒）去重。
- **Webhook 通知**（`notifications.webhook`，默认 `false`）：将配置中的 `notifications.webhook` 改为 `true` 并设置环境变量：

```powershell
$env:HNFNU_MONITOR_WEBHOOK_URL = "https://example.com/course-events"
$env:HNFNU_MONITOR_WEBHOOK_TOKEN = "optional-bearer-token"
$env:HNFNU_MONITOR_WEBHOOK_SIGNING_KEY = "optional-hmac-sha256-secret"
python main.py web
```

Token 与签名密钥不会写入 `courses.json`。配置 `HNFNU_MONITOR_WEBHOOK_SIGNING_KEY` 时会在请求头附加 `X-HNFNU-Signature`（请求体 HMAC-SHA256 十六进制摘要）。除本地回环地址（loopback）用于开发调试外，Webhook 地址必须使用 HTTPS。发送失败会自动指数退避重试最多 3 次，且不会中断监控运行。

## 终端模式与命令行选项

### 终端只读监控

在 `courses.json` 中配置好 `course_list_url` 后，运行：

```powershell
python main.py run     # 持续只读轮询
python main.py check   # 执行单次只读检查后退出
```

终端模式会打开专用浏览器供用户登录，随后自动同步其 Cookie；也可以在启动前为当前进程设置 `HNFNU_EAMS_COOKIE` 环境变量直接连接。

### Web 工作台常用参数与安全机制

```powershell
python main.py web --host 127.0.0.1 --port 8765 --open-browser
```

- 常用参数：`--config`、`--profile-dir`、`--database`、`--host`、`--port`、`--open-browser`、`--no-browser`。
- **远程监听保护**：Web UI 默认仅监听本机回环地址，内置 `Origin` 同源校验（防 CSRF）与严格 CSP 安全头。如需监听非本机地址，必须显式传入 `--allow-remote-web`，系统将强制校验 `X-HNFNU-Monitor-Token` 请求头（可通过 `--web-token` 指定，省略时自动生成并通过 URL `#token=...` 片段注入前端 `sessionStorage`）。

## 本地打包与自动化发布

- **Windows 本地一键打包**（PyInstaller + Electron + Inno Setup + `SHA256SUMS.txt`）：
  ```powershell
  .\packaging\build_installer.ps1 -AppVersion 1.0.0
  ```
- **macOS / Linux 打包脚本**：分别由 `packaging/package_macos.sh`（生成 `.dmg` / `.zip` / 核心 `.tar.gz` 并执行 ad-hoc 签名）与 `packaging/package_linux.sh`（生成 `.deb` / Electron `.tar.gz` / 核心 `.tar.gz`）完成。
- **GitHub Actions 多平台发布**（`.github/workflows/release.yml`）：推送 `v*` 标签或通过 `workflow_dispatch` 手动触发时，自动执行单元测试并构建 Windows / macOS / Linux（`amd64` + `arm64`）全平台产物与 `SHA256SUMS.txt` 并发布至 GitHub Release。

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## 免责声明与合规使用说明

- **遵守法律法规与校规**：使用本项目时，请严格遵守中华人民共和国相关法律法规、学校规章制度及教务系统的服务条款。
- **合理使用范围**：本项目仅供个人学习交流、技术研究与正常选课辅助使用。严禁将本项目用于恶意高频请求、接口压测、干扰或破坏教务系统正常运行，严禁用于任何违法违规用途或有偿代抢等商业牟利行为。
- **尊重安全边界**：请合理设置轮询间隔与请求频率，遵守教务系统的访问限制；登录认证、验证码、滑块等人机校验步骤均应由本人人工完成。
- **责任自负**：本项目按“现状（AS IS）”提供，不提供任何明示或暗示的担保。因使用、误用或无法使用本项目而产生的任何直接或间接后果（包括但不限于账号风控、选课结果异常或学业影响），均由使用者本人自行承担，原作者不承担任何法律或连带责任。

## 开源协议与二次创作说明

本项目基于 [MIT License](LICENSE) 开源：

- **允许二次创作与分发**：欢迎自由使用、学习、修改源码、二次开发、重新打包或整合至其他项目中。
- **必须保留署名与出处**：在进行二次创作、修改发布、转载或重新分发（含源码与二进制安装包）时，请务必保留原有的 [LICENSE](LICENSE) 版权及许可声明，并在显著位置（如项目 `README`、软件“关于”页或发布说明）注明原作者署名 **`ye244431-eng`** 及原项目地址：<https://github.com/ye244431-eng/Getclass>。
- **明确标注修改**：衍生或二创版本请清楚说明所作改动，不得冒用原作者官方名义对外发布，且同样须遵守上述法律法规与合规要求。

