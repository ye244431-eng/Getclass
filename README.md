# HNFNU EAMS 直连 HTTP 选课监控工具

面向湖南第一师范学院（HNFNU）EAMS 教务选课系统的本地 Web 工作台与终端监控工具。余量轮询与选课提交均采用直连 HTTPS 请求，并严格限制在 `jwgl.hnfnu.edu.cn:9080/eams/` 范围内。Microsoft Edge 仅用于正常人工登录并获取会话 Cookie，不使用 Playwright。

## 安装与初始化

```powershell
python -m pip install -r requirements.txt
python main.py init
```

## HTTP 会话连接

1. 运行 `python main.py web`，并在浏览器中打开 `http://127.0.0.1:8765`。
2. 点击 **打开 EAMS**，完成正常登录并进入当前选课页面。
3. 在 Edge 开发者工具的 Network（网络）面板中，复制包含课程表数据的响应 URL。通常为带有当前 `profileId` 的 `stdElectCourse!data.action` 或 `stdElectCourse!defaultPage.action` 地址。
4. 将该地址粘贴到 Web 界面的「课程列表地址（`course_list_url`）」输入框中。
5. 如果 Network 面板中存在单独的 `stdElectCourse!queryStdCount.action` 响应（内容包含 `lessonId2Counts`），请将其完整 URL 复制到「人数查询地址（`course_count_url`）」输入框中；如果课程表响应中已包含人数信息，则留空即可。
6. 「Cookie」输入框留空即可自动同步专用 Edge 配置文件中的登录状态，也可以手动粘贴请求的 `Cookie` 请求头。手动粘贴的 Cookie 仅保存在进程内存中，不会写入 `courses.json`。
7. 点击 **连接会话**，加载课程目录，选择目标教学班并开始监控。

服务端会解析每一行课程的真实教学班 ID（lesson ID）、选课动作以及已知的 EAMS 已选状态标记。当目标开启 `auto_click` 且出现空位时，系统会在提交选课前以原子方式预留一个选课额度。`conservative` 额度策略会同时计入已确认成功与待核实（未决）的尝试；可选的 `hybrid` 和 `optimistic` 模式则会放宽未决结果对本地额度的限制。进行中的选课操作始终会占用额度。重试次数有上限。明确的“尚未开放”可在本轮退避重试。其他可重试请求先只读核实，普通蹲课还会刷新余量。对传输错误或结果不明确的重试，还必须先显式开启端点幂等性确认（`idempotency_verified`）。默认通过只读方式核实已选状态来判定成功；`trust_selection_response` 为可选的基于响应结果的判定模式。

`courses.json` 中的 `selection_url` 为可选项。省略时，监控程序会根据 `course_list_url` 自动推导常见的 EAMS 选课接口 `stdElectCourse!batchOperator.action` 及当前的 `profileId`。如果当前 EAMS 页面暴露了其他选课接口，请手动显式配置该项。

登录、验证码、滑块验证及其他人工校验步骤均保持人工操作。基于 Edge 同步的会话在登录失效后会自动尝试同步一次；手动粘贴的 Cookie 则需要手动重新连接。监控程序在跟随重定向前会校验目标地址，绝不会向已配置的 HNFNU 教务主机与路径之外发送 EAMS 请求。

## 自适应轮询

监控程序默认每秒检查一次课程余量。该过程为只读监控：**开始监控** 以及终端命令 `run` / `check` 绝不会提交选课请求。如需对明确配置了 `auto_click: true` 的课程自动提交选课，请使用 **开始蹲课**（或 **立即开始蹲课**）以及 **设置定时蹲课** 功能。定时蹲课在到达开始时间前会执行一次有界、只读的会话与页面预检；如果预检失败，则不会启动自动提交。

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

加速时间窗口（`fast_poll_windows`）必须包含带时区信息的 ISO 8601 时间值，且各窗口之间不能重叠。主监控循环使用 `poll_interval_seconds`（最小为 1 秒），并在请求失败后应用指数退避策略。`request_interval_seconds` 与监控轮询周期相互独立。1 秒高频轮询会增加 EAMS 教务系统负载，请仅在服务规则允许的情况下使用。

## 通知提醒

Windows 平台默认启用桌面通知。如需启用通用 Webhook 通知，请设置环境变量并将配置文件中的 `notifications.webhook` 改为 `true`：

```powershell
$env:HNFNU_MONITOR_WEBHOOK_URL = "https://example.com/course-events"
$env:HNFNU_MONITOR_WEBHOOK_TOKEN = "optional-bearer-token"
python main.py web
```

Webhook 密钥（Token）不会写入 `courses.json`。除本地回环地址（loopback）用于开发调试外，Webhook 地址必须使用 HTTPS。通知发送失败不会中断监控运行。

## 终端模式

在 `courses.json` 中配置好 `course_list_url` 后，运行：

```powershell
python main.py run
```

终端模式会打开专用 Edge 配置文件供用户登录，随后自动导入其 Cookie。或者，也可以在启动命令前为当前进程设置 `HNFNU_EAMS_COOKIE` 环境变量。

## 优先级队列与蹲课操作

开启 `queue_mode` 后，普通蹲课每轮按 `priority` 升序最多向一个目标发起选课操作。关闭时，同一轮可以依次向多个目标提交。定时直打按优先级依次处理通过预检的目标，随后恢复普通蹲课。Web 工作台会在收到提交响应后把核实放到后台。未核实的请求仍参与课表冲突、学分和额度检查。没有额度时，系统会在后续轮询中重新评估仍有余量的目标。

### 有余量时如何恢复

- 每次操作的发送上限由 `submission_max_attempts` 和旧字段 `submission_attempts` 的较大值决定，最多 5 次。明确的“尚未开放”按 `submission_retry_backoff_seconds` 退避。明确的“操作过快”直接进入冷却。
- 如果本次操作最终因尚未开放、业务限流或已核实失败的系统繁忙而失败，同一空位周期允许额外恢复一次，恢复操作只发送 1 次。冷却至少为 `submission_interval_seconds`，并遵守服务端的 `Retry-After`。必须重新观测到实时余量，重启不会重置次数。比如正常操作上限为 3 次，符合上述条件时同一周期最多再发送 1 次。
- 课程满员后等待下次放位。确认的时间冲突、学分限制、选课已结束和资格限制不会自动重发。验证码仍须人工处理。网络中断、HTTP 429 或 5xx 等结果不明确时保留核实流程，默认不会重发。只有已确认端点幂等且符合原有重试条件时才允许重放。
- 配置独立人数接口后，缺失的实时人数显示为“人数未知”，不使用目录旧值触发普通选课。下一轮继续查询人数，持续缺失时约 30 秒后重新读取目录。定时直打仍按用户勾选的设置跳过首次余量检查。
- “核实”“核实后重试”“释放占用”用于人工处理未决请求。停止蹲课后不会发起新的自动提交，已发送请求的只读核实仍可完成。

## 定时预检与性能统计

在工作台的 **任务** 页点击 **立即只读预检**，查看每门课程的教学班 ID、提交动作、已选状态、余量、学分、课表信息和直打资格。预检不会提交选课。缺失的课表和学分信息显示为未知，最终以教务系统判定为准。设置定时任务后会自动再次预检，直打仅处理通过检查的课程。预检失败或超时会取消自动提交，`degrade_mode` 设为 `monitor_only` 时转为只读监控。

开课前完成历史未决核实及连接预热。启用 `server_clock_enabled` 时，临近开始的校时使用同一教务连接池，受 `preflight_final_grace_seconds` 预留时间约束。公共时间源使用单独的无 Cookie 客户端。定时任务首次执行后再保存计划状态。

任务页按阶段显示最近 256 条样本的最近值和 P50、P95、P99，单位为毫秒。正触发偏差代表晚于补偿后的计划时间。触发至首次发送从发现空位或直打批次开始计时，截止到通过信号量和请求调度、即将调用 HTTP 客户端的时刻。网络传输和服务端处理计入提交响应耗时。核实耗时包含等待和读取，受 `verification_deadline_seconds` 限制。结果分布统计首次处理结果，后续人工核实和后台对账以监控记录为准。统计保存在进程内，不保存请求正文或 Cookie。

## 运行测试

```powershell
python -m unittest discover -s tests -v
```
