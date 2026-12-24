# 前端修改方案（Web UI）

> 创建：2026-10-17 · 状态：待确认
> 范围：`hnfnu_monitor/static/index_utf8.html`（现行页面）、`hnfnu_monitor/static/index.html`（旧版）、`hnfnu_monitor/web.py`（服务层，仅涉及安全响应头与静态路由）
> 依据：2026-10-17 前端代码审查结论

---

## 0. 目标与总原则

1. **先修坏的**：删除损坏旧文件、修掉时区 Bug，不留地雷。
2. **蹲课体验优先**：蹲课是按秒级发生的操作，前端状态反馈不能滞后 15 秒。
3. **小步可验证**：每个阶段独立可交付、可回滚；不一次性重写页面结构，降低回归风险。
4. **安全按需加固**：本机自用阶段做低成本兜底；开放 `--allow-remote-web` 前必须完成 P1 全部项。

## 问题清单总览

| # | 问题 | 位置 | 严重度 | 修复阶段 |
|---|---|---|---|---|
| F1 | `index.html` 旧版乱码损坏，且调用不存在的 `/api/courses/{serial}/select` | `static/index.html` | 高 | P0 |
| F2 | 定时蹲课回显差 8 小时（`toISOString()` 填 `datetime-local`） | `index_utf8.html` render() | 高 | P0 |
| F3 | `eams-count-url` 刷新后不从 state 回填 | `index_utf8.html` render() | 中 | P0 |
| F4 | 蹲课期间前端仍 15s 全量轮询，状态严重滞后 | `index_utf8.html` + `web.py /api/state` | 高 | P1 |
| F5 | 每轮重建 catalog `innerHTML`，滚动位置/焦点丢失 | `index_utf8.html` catalogView() | 中 | P1 |
| F6 | 本机无 token 模式无 Origin/CSRF 防护；无安全响应头；token 走 URL query 进日志 | `web.py` | 中（远程时高） | P1 |
| F7 | render 被 monkey-patch 包装 + 表格双事件委托（onclick 与 capture 并存） | `index_utf8.html` 尾部补丁块 | 中 | P2 |
| F8 | busy 状态用 `document.activeElement` 判断，键盘/连点时漏标 | `index_utf8.html` request() | 低 | P2 |
| F9 | `next_check_at` 已在 state 中但 UI 无倒计时展示 | `index_utf8.html` | 低 | P2 |
| F10 | 25KB 单文件内联压缩代码，无法维护 | `index_utf8.html` | 低 | P3 |

---

## P0 · 修坏止损（约 30 分钟，零风险）

| # | 任务 | 要点 |
|---|---|---|
| 0.1 | 删除 `static/index.html` | 文件已损坏且其依赖的 `/select` 端点不存在；`/index.html` 路由本就重定向到 `/`，删除无影响 |
| 0.2 | 修时区 Bug（F2） | 将 `new Date(s.scheduled_start_at).toISOString().slice(0,16)` 改为本地时间换算：<br>`const d=new Date(s.scheduled_start_at);$('schedule-at').value=new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16)` |
| 0.3 | 回填 `eams-count-url`（F3） | render 中补：`if(!httpDirty) $('eams-count-url').value = s.config.course_count_url || '';`（web.py 的 `config_to_dict` 已含该字段，需确认序列化键名） |
| 0.4 | `datetime-local` 加 `min` 属性 | 客户端先挡掉过去时间，减少一轮服务端报错 |

**完成条件**：定时时间回显与实际一致；旧乱码文件不存在；两个 URL 输入框行为一致。

## P1 · 蹲课反馈提速 + 安全兜底（约半天）

| # | 任务 | 要点 |
|---|---|---|
| 1.1 | 动态刷新间隔（F4 短期方案） | `refresh()` 后按状态调度下次：`snatching \|\| scheduled_start_at` → 2s；`monitoring` → 5s；空闲 → 15s。用 `setTimeout` 链替代固定 `setInterval`（现有 `refreshing` 防重入保留） |
| 1.2 | state 传输瘦身 | 蹲课刷新走 `GET /api/state?lite=1`：只返回 metrics/latest/attempts/alerts/next_check_at 等变动字段，不带完整 catalog 与 config（catalog 仅在有版本号变化时随全量响应下发） |
| 1.3 | 滚动位置保留（F5） | `catalogView()` 重建前记录 `catalog.scrollTop`，重建后恢复；监控表格重建前记录焦点按钮的 `data-a`/`data-s`，重建后还原焦点 |
| 1.4 | 安全响应头（F6 一部分） | `web.py` 加 middleware：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Content-Security-Policy: default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'`（内联脚本期间只能放宽 script-src，P3 拆分后收紧） |
| 1.5 | Origin 校验（F6 一部分） | 对 `POST/PUT/DELETE` 校验 `Origin`/`Host`：仅允许 loopback 来源；无 token 模式也生效，堵住"任意网页驱动本机选课"的口子 |
| 1.6 | token 改 fragment 传递 | 启动时打印 `http://host:port/#token=...`；前端从 `location.hash` 读取后 `replaceState` 清除；保留 `?token=` 兼容一个版本 |

**完成条件**：蹲课中 UI 状态 2s 内更新；拖滚动条不跳顶；`curl` 跨源 POST 被拒；响应头齐全。

**远程开放门禁**：使用 `--allow-remote-web` 前，1.4/1.5/1.6 必须全部完成。

## P2 · 代码结构整治（约半天，纯重构不改行为）

| # | 任务 | 要点 |
|---|---|---|
| 2.1 | 合并 render（F7） | 把尾部补丁块（strategyStatus/alertBox/重试与释放按钮注入）合并进主 `render()`，删除 `originalRender` 包装；labels 合并为一处定义 |
| 2.2 | 统一事件委托（F7） | 表格只保留一套 `click` 委托，按 `data-a` 分发 open/verify/retry/abandon/delete；删除 capture + `stopImmediatePropagation` 的压栈写法 |
| 2.3 | busy 状态改造（F8） | 点击委托里直接对 `event.target.closest('button')` 加 `busy` class 与 `aria-busy`，不再依赖 `document.activeElement` |
| 2.4 | 下次检查倒计时（F9） | 监控状态卡下方加一行小字："下次检查 xx:xx:xx（还有 n 秒）"，用 `next_check_at` 每秒本地倒数，不增加请求 |
| 2.5 | 历史记录增强 | 按课程序号筛选 + "加载更多"（后端 `recent_history` 加分页参数，默认 12 条不变） |

**完成条件**：`grep -c "originalRender"` 为 0；行为与 P1 结束时逐项人工对照一致。

## P3 · 工程化（可选，约一天）

| # | 任务 | 要点 |
|---|---|---|
| 3.1 | 拆分静态资源 | `index_utf8.html` → `index.html` + `app.js` + `style.css`，源码保留格式化版本；`web.py` CSP 随之收紧（去掉 `script-src 'unsafe-inline'`） |
| 3.2 | SSE 实时推送 | `GET /api/events`（Server-Sent Events）推送状态变更，轮询降级为 30s 心跳兜底；蹲课反馈进入亚秒级 |
| 3.3 | UI 冒烟测试 | 用 Playwright 对核心链路（连接→刷新目录→加入监控→开始/停止蹲课）做一条 e2e，纳入 `tests/` |

**说明**：P3 是收益递减区，单用户本地工具不强求；若计划多人使用或长期维护再做。

---

## 阶段依赖与建议顺序

```
P0（修坏）→ P1（提速+安全）→ P2（重构）→ P3（可选工程化）
   30min       半天            半天         一天
```

- P0 无依赖，今天即可做。
- P1 的 1.1/1.3 是纯前端改动，1.2/1.4/1.5/1.6 动 `web.py`，互不影响可并行。
- P2 必须在 P1 之后（P1 还会动 render 相关代码，避免冲突）。
- 每阶段结束跑一次手工冒烟：连接会话 → 读课程表 → 加入监控 → 蹲课 → 停止，五步全通即合入。

## 明确不做的事

- **不换框架**：不引入 Vue/React， vanilla JS 对这个单页工具足够，换框架的成本远超收益。
- **不动后端业务逻辑**：本方案只碰 `web.py` 的响应头/路由/state 序列化，不改 `monitor.py`/`http_client.py` 的抢课策略。
- **不做暗色主题、不做移动端深度适配**：现有 media query 已覆盖基本可用。
