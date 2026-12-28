/* HNFNU EAMS Workbench Script
 * Architecture: Auth & Helpers -> Navigation & Theme -> Telemetry Charts ->
 *               Core State Render -> Clock Calibration -> Polling & Event Binding
 */

const $ = (id) => document.getElementById(id);
const SNAP_KEY = 'eams-monitor-snapshot-v2';
const DRAFT_KEY = 'eams-monitor-draft-v1';
const TOKEN_KEY = 'hnfnu-monitor-token';
const THEME_KEY = 'hnfnu-monitor-theme';
const SIDEBAR_KEY = 'hnfnu-monitor-sidebar-collapsed';
const PAGE_SIZE = 12;
const GAUGE_CIRC = 2 * Math.PI * 44;
const UNRESOLVED = new Set(['SELECTION_UNVERIFIED', 'VERIFICATION_REQUIRED', 'SELECTION_OUTCOME_UNKNOWN']);
const ACTIVE_ATTEMPT_STATUSES = new Set([
  'SELECTION_SUCCESS',
  'SELECTION_PENDING',
  'SELECTION_SUBMITTING',
  'SELECTION_SUBMITTED',
  'SELECTION_OUTCOME_UNKNOWN',
  'SELECTION_UNVERIFIED',
  'VERIFICATION_REQUIRED',
]);
const VALID_VIEWS = new Set(['overview', 'session', 'eams', 'catalog', 'monitor', 'schedule', 'history', 'clock', 'settings']);
const desktopBridge = window.hnfnuDesktop && window.hnfnuDesktop.isDesktop ? window.hnfnuDesktop : null;

/* ---------- Token Bootstrap (fragment first, legacy ?token= fallback) ---------- */

const queryParams = new URLSearchParams(location.search);
const rawHash = location.hash.replace(/^#/, '');
const hashParams = new URLSearchParams(rawHash.includes('=') ? rawHash : '');
const suppliedToken = hashParams.get('token') || queryParams.get('token') || '';
if (suppliedToken) {
  try { sessionStorage.setItem(TOKEN_KEY, suppliedToken); } catch (_) {}
  history.replaceState(null, '', location.pathname);
}
const token = (() => {
  try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch (_) { return ''; }
})();
const authHeaders = () => (token ? { 'X-HNFNU-Monitor-Token': token } : {});

/* ---------- Formatting & Labels ---------- */

const LABELS = {
  OPEN: '有余量',
  FULL: '已满',
  NOT_FOUND: '未找到',
  LOGIN_REQUIRED: '需要登录',
  PAGE_CHANGED: '页面已变化',
  ERROR: '检查失败',
  SELECTION_PENDING: '准备提交',
  SELECTION_SUBMITTING: '正在提交',
  SELECTION_SUBMITTED: '已提交',
  SELECTION_OUTCOME_UNKNOWN: '结果未知',
  SELECTION_SUCCESS: '选课成功',
  SELECTION_FAILED: '选课失败',
  SELECTION_UNVERIFIED: '结果待核实',
  VERIFICATION_REQUIRED: '需要人工验证',
  SELECTION_STOPPED: '提交已停止',
  SELECTION_ABANDONED: '已放弃占用',
  SELECTION_LIMIT_REACHED: '额度不足',
  TIME_CONFLICT_LOCAL: '时间冲突',
  CREDIT_LIMIT: '学分超限',
  TIME_CONFLICT: '时间冲突',
  NO_ACTION: '等待有效选课动作',
  ALREADY_ELECTED: '已选过',
  SEAT_FULL: '已满',
  NOT_OPEN_YET: '尚未开放',
  WINDOW_CLOSED: '选课已结束',
  WAITING_TURN: '等待下一轮',
  RATE_LIMITED: '请求受限',
  NOT_ELIGIBLE: '不符合条件',
  TRANSIENT: '系统繁忙',
  OUTCOME_UNKNOWN: '结果未知',
  TRANSPORT: '网络异常',
  ROW_OPENED: '已打开',
  UNKNOWN: '等待检查',
};

const ALGO_LABELS = {
  interval_intersection: '区间交集收敛',
  interval_intersection_trimmed: '区间交集（已剔除高延迟）',
  median_midpoint: '中位数估算（样本未重叠）',
  none: '等待采样',
};

const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const statusClass = (s) => (Object.hasOwn(LABELS, s) ? s : 'UNKNOWN');
const statusLabel = (s) => LABELS[s] || s || LABELS.UNKNOWN;
const pad2 = (n) => String(n).padStart(2, '0');
const pad3 = (n) => String(n).padStart(3, '0');
const cssEscape = (v) => (window.CSS && CSS.escape ? CSS.escape(v) : String(v).replace(/["\\]/g, '\\$&'));

function fmtDateTime(value) {
  if (!value) return '-';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '-';
  return `${d.getFullYear()}/${pad2(d.getMonth() + 1)}/${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function fmtShortDateTime(value) {
  if (!value) return '-';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '-';
  return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function fmtClock(value) {
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '-' : `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function fmtChartTime(epochSec, showSeconds) {
  const d = new Date(epochSec * 1000);
  if (Number.isNaN(d.getTime())) return '--:--';
  return showSeconds
    ? `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`
    : `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

function fmtBytes(bytes) {
  const n = Math.max(0, Number(bytes) || 0);
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KiB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MiB`;
  return `${(n / 1024 ** 3).toFixed(1)} GiB`;
}

function fmtOffset(ms) {
  const num = Number(ms || 0);
  return `${num >= 0 ? '+' : ''}${num.toFixed(1)} ms`;
}

function describeOffset(ms) {
  const num = Number(ms || 0);
  if (Math.abs(num) < 5) return '服务端与本机基本一致（< 5 ms）';
  return num > 0 ? `服务端比本机快 ${num.toFixed(1)} ms` : `服务端比本机慢 ${Math.abs(num).toFixed(1)} ms`;
}

function toLocalInput(value, includeSeconds = false) {
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '';
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, includeSeconds ? 19 : 16);
}

function formatClockParts(ms) {
  const d = new Date(ms);
  return {
    hms: `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`,
    ms: `.${pad3(d.getMilliseconds())}`,
    date: `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`,
    full: `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}.${pad3(d.getMilliseconds())}`,
  };
}

/* ---------- Page State ---------- */

let activeView = 'overview';
let state = null;
let metricsData = null;
let clockState = null;
let resChartMode = 'cpu';    // 'cpu' | 'mem'
let netChartMode = 'req';    // 'req' | 'bytes'
let metricsWindow = 15;      // 15 | 60
let configDirty = false;
let httpDirty = false;
let clockSettingsDirty = false;
let clockSimTouched = false;
let refreshingState = false;
let refreshingMetrics = false;
let stateTimer = null;
let metricsTimer = null;
let historyItems = [];
let historyTouched = false;
let historyLoading = false;
const selected = new Set();
const renderedHtml = new Map();

/* ---------- Toast / Notice ---------- */

function showNotice(text, isError = false) {
  const bar = $('notice');
  if (!text) {
    bar.hidden = true;
    return;
  }
  $('notice-text').textContent = text;
  bar.classList.toggle('error', Boolean(isError));
  bar.hidden = false;
}

/* ---------- Theme & Sidebar Navigation ---------- */

function applyTheme(theme) {
  const dark = theme === 'dark';
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  $('theme-icon').innerHTML = dark
    ? '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32 1.41-1.41"/>'
    : '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>';
  try { localStorage.setItem(THEME_KEY, dark ? 'dark' : 'light'); } catch (_) {}
}

function closeMobileSidebar() {
  $('sidebar').classList.remove('mobile-open');
  $('sidebar-backdrop').classList.remove('open');
}

function getEamsStageBounds() {
  const stage = $('eams-embed-stage');
  if (!stage) return null;
  const rect = stage.getBoundingClientRect();
  return {
    x: Math.round(rect.left),
    y: Math.round(rect.top),
    width: Math.round(rect.width),
    height: Math.round(rect.height),
  };
}

function syncDesktopEamsBounds() {
  if (!desktopBridge || activeView !== 'eams') return;
  const bounds = getEamsStageBounds();
  if (bounds && bounds.width >= 40 && bounds.height >= 40) {
    desktopBridge.setEamsBounds(bounds).catch(() => {});
  }
}

async function openEmbeddedEamsView(targetUrl = '') {
  switchView('eams');
  if (!desktopBridge) return;
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  const bounds = getEamsStageBounds();
  if (bounds) {
    await desktopBridge.showEamsView(bounds, targetUrl || '');
  }
}

function switchView(viewName, updateHash = true) {
  const next = VALID_VIEWS.has(viewName) ? viewName : 'overview';
  activeView = next;
  document.querySelectorAll('.view-section').forEach((sec) => {
    sec.hidden = sec.id !== `view-${next}`;
  });
  document.querySelectorAll('.nav-item[data-view]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.view === next);
  });
  $('banner-primary').hidden = next === 'session';
  closeMobileSidebar();

  if (desktopBridge) {
    if (next === 'eams') {
      requestAnimationFrame(() => {
        const bounds = getEamsStageBounds();
        if (bounds) desktopBridge.showEamsView(bounds, '').catch(() => {});
      });
    } else {
      desktopBridge.hideEamsView().catch(() => {});
    }
  }

  if (updateHash && location.hash !== `#${next}`) {
    history.replaceState(null, '', `#${next}`);
  }
  if (next === 'overview') {
    fetchMetrics();
  } else if (next === 'clock') {
    fetchClockState();
  } else if (next === 'history') {
    loadHistory(true);
  }
}

/* ---------- Safe DOM Replace Preserving Scroll & Focus ---------- */

function replaceHtml(id, html) {
  const container = $(id);
  if (!container || renderedHtml.get(id) === html) return;
  const active = document.activeElement;
  const inside = active && active !== container && container.contains(active) ? active : null;
  const mark = inside ? { key: inside.dataset.key || '', action: inside.dataset.a || '' } : null;
  const scrollTop = container.scrollTop;
  container.innerHTML = html;
  renderedHtml.set(id, html);
  if (scrollTop) container.scrollTop = scrollTop;
  if (!mark || !mark.key) return;
  const selector = mark.action
    ? `[data-key="${cssEscape(mark.key)}"][data-a="${cssEscape(mark.action)}"]`
    : `[data-key="${cssEscape(mark.key)}"]`;
  const target = container.querySelector(selector);
  if (target && typeof target.focus === 'function') target.focus({ preventScroll: true });
}

/* ---------- HTTP Client ---------- */

async function fetchJson(path, options = {}) {
  const { timeoutMs = 25000, signal: externalSignal, ...fetchOptions } = options;
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  let timedOut = false;
  let timer = null;
  const onExternalAbort = () => controller?.abort();
  if (controller && externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else externalSignal.addEventListener('abort', onExternalAbort, { once: true });
  }
  if (controller && timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
  }
  try {
    const response = await fetch(path, {
      cache: 'no-store',
      ...fetchOptions,
      signal: controller ? controller.signal : externalSignal,
      headers: { ...authHeaders(), ...(fetchOptions.headers || {}) },
    });
    let payload = null;
    try { payload = await response.json(); } catch (_) {}
    if (!response.ok) throw Error(payload?.error || `请求失败（${response.status}）`);
    return payload;
  } catch (error) {
    if (timedOut || error?.name === 'AbortError') {
      throw Error('请求超时，请检查本地服务或 EAMS 网络连接后重试');
    }
    if (error instanceof TypeError || /failed to fetch|networkerror|load failed/i.test(String(error?.message || ''))) {
      const conn = $('connection');
      if (conn) {
        conn.textContent = '服务离线';
        conn.className = 'status-chip offline';
      }
      throw Error('无法连接本地后端服务（服务未启动或已退出），请先启动 python main.py web 后重试');
    }
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
    if (externalSignal) externalSignal.removeEventListener('abort', onExternalAbort);
  }
}

function mergeState(previous, incoming) {
  if (!previous) return incoming;
  const merged = { ...previous, ...incoming };
  if (!Object.hasOwn(incoming, 'catalog')) merged.catalog = previous.catalog;
  if (!Object.hasOwn(incoming, 'history')) merged.history = previous.history;
  merged.config = { ...(previous.config || {}), ...(incoming.config || {}) };
  return merged;
}

async function runRequest(path, method = 'POST', body = null, trigger = null, options = {}) {
  const btn = trigger instanceof Element ? trigger.closest('button') : null;
  if (btn && btn.classList.contains('busy')) return null;
  if (btn) {
    btn.classList.add('busy');
    btn.setAttribute('aria-busy', 'true');
  }
  try {
    const payload = await fetchJson(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
      timeoutMs: options.timeoutMs ?? 25000,
    });
    if (payload.state) renderState(mergeState(state, payload.state));
    else await refreshState();
    if (activeView === 'overview') fetchMetrics();
    showNotice(payload.message || '操作完成', false);
    return payload;
  } catch (error) {
    showNotice(error.message, true);
    return null;
  } finally {
    if (btn) {
      btn.classList.remove('busy');
      btn.removeAttribute('aria-busy');
    }
  }
}

/* ---------- SVG Gauges & Line Charts (Overview Telemetry) ---------- */

function setGauge(barId, pct) {
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
  const offset = GAUGE_CIRC * (1 - clamped / 100);
  const el = $(barId);
  if (el) {
    el.setAttribute('stroke-dasharray', GAUGE_CIRC.toFixed(2));
    el.setAttribute('stroke-dashoffset', offset.toFixed(2));
  }
}

function buildLineChartSvg(series, config) {
  const width = 560;
  const height = 162;
  const padL = 42;
  const padR = 14;
  const padT = 12;
  const padB = 24;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const points = series && series.length ? series : [{ ts: Date.now() / 1000, [config.primaryKey]: 0 }];
  let maxVal = config.fixedMax != null ? config.fixedMax : 0;
  if (config.fixedMax == null) {
    for (const p of points) {
      maxVal = Math.max(maxVal, Number(p[config.primaryKey] || 0));
      if (config.secondaryKey) maxVal = Math.max(maxVal, Number(p[config.secondaryKey] || 0));
    }
    maxVal = maxVal <= 0 ? config.defaultMax : maxVal * 1.25;
  }

  const ticks = config.yTicks || [0, maxVal * 0.25, maxVal * 0.5, maxVal * 0.75, maxVal];
  const yScale = (v) => padT + plotH - (Math.max(0, Math.min(maxVal, v)) / (maxVal || 1)) * plotH;
  const xScale = (idx, total) => (total <= 1 ? padL + plotW : padL + (idx / (total - 1)) * plotW);

  const parts = [];
  for (const tick of ticks) {
    const y = yScale(tick);
    const label = config.formatY ? config.formatY(tick) : String(tick);
    parts.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${width - padR}" y2="${y.toFixed(1)}" stroke="var(--chart-grid)" stroke-width="1"/>`);
    parts.push(`<text x="${padL - 7}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="var(--muted)" font-size="10.5">${esc(label)}</text>`);
  }

  // X-axis time ticks (up to 5 evenly spaced labels; show seconds for short spans)
  const spanSeconds = points.length > 1 ? Math.abs(points[points.length - 1].ts - points[0].ts) : 0;
  const showSeconds = spanSeconds < 300;
  const labelCount = Math.min(5, points.length);
  for (let i = 0; i < labelCount; i++) {
    const idx = labelCount === 1 ? 0 : Math.round((i * (points.length - 1)) / (labelCount - 1));
    const x = xScale(idx, points.length);
    const anchor = i === 0 ? 'start' : i === labelCount - 1 ? 'end' : 'middle';
    parts.push(`<text x="${x.toFixed(1)}" y="${height - 6}" text-anchor="${anchor}" fill="var(--muted)" font-size="10.5">${esc(fmtChartTime(points[idx].ts, showSeconds))}</text>`);
  }

  const toPolyline = (key) => {
    if (points.length === 1) {
      const y = yScale(Number(points[0][key] || 0)).toFixed(1);
      return `${padL},${y} ${width - padR},${y}`;
    }
    return points
      .map((p, idx) => `${xScale(idx, points.length).toFixed(1)},${yScale(Number(p[key] || 0)).toFixed(1)}`)
      .join(' ');
  };

  // Subtle area fill under primary curve
  const primaryPts = toPolyline(config.primaryKey);
  const baseLineY = (padT + plotH).toFixed(1);
  const firstX = points.length === 1 ? padL : xScale(0, points.length).toFixed(1);
  const lastX = points.length === 1 ? width - padR : xScale(points.length - 1, points.length).toFixed(1);
  parts.push(`<polygon points="${firstX},${baseLineY} ${primaryPts} ${lastX},${baseLineY}" fill="var(--brand)" opacity="0.06"/>`);
  parts.push(`<polyline fill="none" stroke="var(--brand)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" points="${primaryPts}"/>`);

  if (config.secondaryKey) {
    const secondaryPts = toPolyline(config.secondaryKey);
    parts.push(`<polyline fill="none" stroke="var(--chart-secondary)" stroke-width="1.6" stroke-dasharray="4 3" stroke-linejoin="round" points="${secondaryPts}"/>`);
  }

  return `<svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" role="img" aria-label="${esc(config.ariaLabel)}">${parts.join('')}</svg>`;
}

function renderMetrics(data) {
  if (!data) return;
  metricsData = data;
  const host = data.host || {};
  const cpu = data.cpu || {};
  const mem = data.memory || {};
  const eams = data.eams || {};
  const series = data.series || [];

  $('host-spec').textContent = `${host.os || 'OS'} / ${host.arch || '-'} · ${host.cpu_cores || '-'} 核 · ${host.cpu_model || '-'}`;
  $('metrics-origin').textContent = `累计起点 ${fmtDateTime(data.started_at)} · 每 ${Number(data.sample_interval_seconds || 2)} 秒采样`;
  if (data.started_at) $('status-started-at').textContent = fmtShortDateTime(data.started_at);

  // CPU Gauge
  const sysCpu = Number(cpu.system_percent || 0);
  const procCpu = Number(cpu.process_percent || 0);
  setGauge('gauge-cpu-bar', sysCpu);
  $('gauge-cpu-val').textContent = `${sysCpu.toFixed(1)}%`;
  $('kpi-proc-cpu').innerHTML = `程序 CPU (整机占比)：<strong>${procCpu.toFixed(1)}%</strong>`;

  // Memory Gauge
  const memPct = Number(mem.system_percent || 0);
  setGauge('gauge-mem-bar', memPct);
  $('gauge-mem-val').textContent = `${memPct.toFixed(1)}%`;
  $('gauge-mem-used').textContent = fmtBytes(mem.used_bytes || 0);
  $('kpi-proc-mem').innerHTML = `程序常驻内存 <strong>${fmtBytes(mem.process_rss_bytes || 0)}</strong>`;
  $('kpi-mem-detail').textContent = `共 ${fmtBytes(mem.total_bytes || 0)} · 可用 ${fmtBytes(mem.available_bytes || 0)}`;

  // EAMS Traffic KPIs
  $('kpi-req-total').textContent = String(eams.total_requests || 0);
  $('kpi-req-rate').textContent = `${Number(eams.request_rate || 0).toFixed(1)} 次/s`;
  $('kpi-bytes-total').textContent = fmtBytes(eams.total_bytes || 0);
  $('kpi-bytes-split').textContent = `↑ ${fmtBytes(eams.bytes_sent || 0)} · ↓ ${fmtBytes(eams.bytes_received || 0)}`;
  $('kpi-bytes-foot').textContent = `当前速率 ${fmtBytes(eams.bytes_rate || 0)}/s`;

  renderTrendCharts(series);
}

function renderTrendCharts(series) {
  if (resChartMode === 'cpu') {
    $('res-chart-legend').innerHTML = '<span class="legend-swatch"><span class="legend-line"></span>整机 CPU</span><span class="legend-swatch"><span class="legend-line dashed"></span>程序 CPU (整机占比)</span>';
    $('res-chart-unit').textContent = '%';
    $('chart-resource').innerHTML = buildLineChartSvg(series, {
      primaryKey: 'sys_cpu',
      secondaryKey: 'proc_cpu',
      fixedMax: 100,
      yTicks: [0, 25, 50, 75, 100],
      formatY: (v) => `${Math.round(v)}%`,
      ariaLabel: 'CPU 资源趋势图',
    });
  } else {
    $('res-chart-legend').innerHTML = '<span class="legend-swatch"><span class="legend-line"></span>整机内存</span><span class="legend-swatch"><span class="legend-line dashed"></span>程序内存 (整机占比)</span>';
    $('res-chart-unit').textContent = '%';
    $('chart-resource').innerHTML = buildLineChartSvg(series, {
      primaryKey: 'sys_mem_pct',
      secondaryKey: 'proc_mem_pct',
      fixedMax: 100,
      yTicks: [0, 25, 50, 75, 100],
      formatY: (v) => `${Math.round(v)}%`,
      ariaLabel: '内存资源趋势图',
    });
  }

  if (netChartMode === 'req') {
    $('net-chart-legend').innerHTML = '<span class="legend-swatch"><span class="legend-line"></span>请求速率</span>';
    $('net-chart-unit').textContent = '次/s';
    $('chart-traffic').innerHTML = buildLineChartSvg(series, {
      primaryKey: 'req_rate',
      defaultMax: 1.2,
      formatY: (v) => (v === 0 ? '0' : v.toFixed(1)),
      ariaLabel: 'EAMS 请求速率趋势图',
    });
  } else {
    const kibSeries = (series || []).map((p) => ({
      ...p,
      down_kib: (p.bytes_down_rate || 0) / 1024,
      up_kib: (p.bytes_up_rate || 0) / 1024,
    }));
    $('net-chart-legend').innerHTML = '<span class="legend-swatch"><span class="legend-line"></span>下行速率</span><span class="legend-swatch"><span class="legend-line dashed"></span>上行速率</span>';
    $('net-chart-unit').textContent = 'KiB/s';
    $('chart-traffic').innerHTML = buildLineChartSvg(kibSeries, {
      primaryKey: 'down_kib',
      secondaryKey: 'up_kib',
      defaultMax: 4,
      formatY: (v) => (v === 0 ? '0' : v.toFixed(1)),
      ariaLabel: 'EAMS 数据量趋势图',
    });
  }
}

/* ---------- Core Monitor State Rendering ---------- */

function saveSnapshot() {
  if (!state) return;
  try {
    const { performance, waiting, scheduled_preflight, catalog, history, ...snapshot } = state;
    localStorage.setItem(SNAP_KEY, JSON.stringify(snapshot));
  } catch (_) {}
}

function saveDraft() {
  try {
    localStorage.setItem(DRAFT_KEY, JSON.stringify({
      url: $('eams-url').value,
      countUrl: $('eams-count-url').value,
      search: $('catalog-search').value,
      auto: $('catalog-auto').checked,
    }));
  } catch (_) {}
}

function renderCatalog() {
  const list = state?.catalog || [];
  const keyword = $('catalog-search').value.trim().toLowerCase();
  const rows = list.filter((row) => `${row.course_serial} ${row.course_code} ${row.course_name}`.toLowerCase().includes(keyword));

  $('catalog-summary').textContent = `${list.length} 个教学班`;
  $('catalog-count').textContent = `${selected.size} 已选择`;
  $('add-targets').disabled = !selected.size;

  const badge = $('nav-catalog-badge');
  badge.textContent = String(list.length);
  badge.hidden = list.length === 0;

  if (!list.length) {
    replaceHtml('catalog', '<div class="empty-state">先前往「会话」页连接 EAMS 会话，再读取课程表。</div>');
    return;
  }
  if (!rows.length) {
    replaceHtml('catalog', '<div class="empty-state">没有匹配的课程或教学班</div>');
    return;
  }
  replaceHtml('catalog', rows.map((row) => {
    const serial = esc(row.course_serial);
    const openCls = row.counts_known === false ? 'UNKNOWN' : row.available ? 'OPEN' : 'FULL';
    return `<label class="catalog-row">
      <input type="checkbox" data-serial="${serial}" data-key="${serial}" ${selected.has(row.course_serial) ? 'checked' : ''}>
      <span>
        <span class="catalog-name">${esc(row.course_name || row.course_serial)}</span>
        <span class="catalog-meta">${esc(row.course_code)} · ${serial}${row.credits ? ` · ${esc(row.credits)} 学分` : ''}${row.elected ? ' · 已选' : ''}</span>
      </span>
      <span class="pill ${openCls}">${openCls === 'UNKNOWN' ? '人数未知' : esc(row.selected) + '/' + esc(row.capacity)}</span>
    </label>`;
  }).join(''));
}

function renderCourses(s) {
  const attempts = new Map();
  for (const item of s.selection_attempts || []) {
    if (!attempts.has(item.course_serial)) attempts.set(item.course_serial, item);
  }
  const nowMs = Date.now();
  const rows = (s.config?.courses || []).map((course) => {
    const serial = esc(course.course_serial);
    const record = s.latest?.[course.course_serial];
    const attempt = attempts.get(course.course_serial);
    const useAttemptStatus = attempt && (ACTIVE_ATTEMPT_STATUSES.has(attempt.status) || !record);
    const enabled = course.enabled !== false;
    const status = !enabled
      ? 'DISABLED'
      : (s.waiting?.[course.course_serial] || (useAttemptStatus ? attempt.status : record?.status) || 'UNKNOWN');
    const seat = record?.status === 'UNKNOWN' ? '人数未知' : record && record.selected != null ? `${record.selected}/${record.capacity}` : '-';
    const cooldownActive = attempt?.cooldown_until && new Date(attempt.cooldown_until).getTime() > nowMs;
    const histStatus = attempt && !useAttemptStatus ? `${statusLabel(attempt.status)} · ` : '';
    const detail = attempt
      ? `<span class="subtle">${esc(histStatus)}发送 ${attempt.attempt_count || 1} 次${attempt.failure_code ? ' · ' + esc(attempt.failure_code) : ''}${cooldownActive ? ' · 冷却至 ' + esc(fmtClock(attempt.cooldown_until)) : ''}</span>`
      : '';
    const btns = [`<button class="btn btn-sm" data-a="open" data-key="${serial}" data-s="${serial}" type="button">打开</button>`];
    if (attempt && enabled) {
      btns.push(`<button class="btn btn-sm" data-a="verify" data-key="${serial}" data-s="${serial}" type="button">核实</button>`);
    }
    if (attempt && enabled && course.auto_click && attempt.status !== 'SELECTION_SUCCESS') {
      btns.push(`<button class="btn btn-sm" data-a="retry" data-key="${serial}" data-s="${serial}" type="button">核实后重试</button>`);
    }
    if (attempt && UNRESOLVED.has(attempt.status)) {
      btns.push(`<button class="btn btn-danger btn-sm" data-a="abandon" data-key="${serial}" data-s="${serial}" type="button">释放占用</button>`);
    }
    btns.push(`<button class="btn btn-danger btn-sm" data-a="delete" data-key="${serial}" data-s="${serial}" type="button">删除</button>`);
    const modeDesc = !enabled ? '已停用监控' : course.auto_click ? '蹲课自动提交已授权' : '仅监控通知';
    return `<tr>
      <td><strong>#${esc(course.priority)}</strong></td>
      <td><strong>${serial}</strong></td>
      <td class="cell-note" title="${esc(course.note)}">${esc(course.note || '-')}<br><span class="subtle">${modeDesc}</span></td>
      <td><span class="pill ${statusClass(status)}" title="${esc(status)}">${esc(status === 'DISABLED' ? '已停用' : statusLabel(status))}</span></td>
      <td>${seat}${detail ? '<br>' + detail : ''}</td>
      <td><div class="actions-cell">${btns.join('')}</div></td>
    </tr>`;
  });
  replaceHtml('courses', rows.join('') || '<tr><td colspan="6" class="empty-state">暂无监控项目，请前往「课程」页添加教学班。</td></tr>');
}

function renderHistoryList(items) {
  return items.map((item) => `<li>
    <span class="timeline-time">${esc(fmtDateTime(item.observed_at))}</span>
    <strong>${esc(statusLabel(item.status))}</strong> ${esc(item.course_serial)}
    <div class="subtle">${esc(item.detail)}</div>
  </li>`).join('') || '<li class="empty-state">暂无历史记录</li>';
}

function renderHistoryFilter(s) {
  const select = $('history-filter');
  const courses = s.config?.courses || [];
  const signature = courses.map((c) => c.course_serial).join('|');
  if (select.dataset.signature === signature) return;
  select.dataset.signature = signature;
  const current = select.value;
  select.innerHTML = '<option value="">全部课程</option>' + courses
    .map((c) => `<option value="${esc(c.course_serial)}">${esc(c.course_serial)} · ${esc((c.note || '').slice(0, 18))}</option>`)
    .join('');
  select.value = current;
}

function renderSettingsSummary(cfg) {
  if (!cfg || cfg.poll_interval_seconds === undefined) return;
  $('set-poll-interval').textContent = `${cfg.poll_interval_seconds} s`;
  $('set-req-interval').textContent = `${cfg.monitor_request_interval_seconds ?? cfg.request_interval_seconds ?? '-'} s`;
  $('set-rpm').textContent = `${cfg.max_requests_per_minute ?? '-'} 次/分`;
  $('set-max-sel').textContent = `${cfg.max_successful_selections ?? '-'} 门`;
  $('set-quota-policy').textContent = cfg.quota_policy || 'conservative';
  $('set-max-attempts').textContent = `${Math.max(cfg.submission_max_attempts ?? 1, cfg.submission_attempts ?? 1)} 次`;
  $('task-selection-mode').textContent = cfg.queue_mode ? '按优先级每轮一门，后台核实' : '按优先级依次提交，后台核实';
  $('set-burst').textContent = cfg.burst_enabled ? `已启用（${cfg.burst_poll_interval_seconds}s）` : '未启用';
  $('set-retention').textContent = `${cfg.history_retention_days ?? 30} 天`;

  const notif = cfg.notifications || {};
  $('notif-desktop').textContent = notif.desktop !== false ? '已开启' : '已关闭';
  $('notif-sound').textContent = notif.sound ? '已开启' : '已关闭';
  $('task-clock-mode').textContent = cfg.server_clock_enabled
    ? `已启用（提前 ${Number(cfg.scheduled_lead_ms || 0).toFixed(1)} ms）`
    : '未启用';
  const directBox = $('schedule-direct-submit');
  if (directBox && !directBox.dataset.dirty && cfg.scheduled_direct_submit !== undefined) {
    directBox.checked = Boolean(cfg.scheduled_direct_submit);
  }
}

function updateCountdown() {
  let text = '-';
  if (state?.scheduled_start_at && !state.snatching) {
    const left = Math.round((new Date(state.scheduled_start_at).getTime() - Date.now()) / 1000);
    text = left > 0
      ? `定时 ${fmtClock(state.scheduled_start_at)}（还有 ${left} 秒）`
      : `定时 ${fmtClock(state.scheduled_start_at)} 即将开始`;
  } else if (state?.monitoring && state.next_check_at) {
    const left = Math.round((new Date(state.next_check_at).getTime() - Date.now()) / 1000);
    text = `${fmtClock(state.next_check_at)}（${left >= 0 ? `还有 ${left} 秒` : '即将检查'}）`;
  }
  $('next-check').textContent = text;
  $('task-countdown').textContent = text;
}

function renderDiagnostics(s) {
  const pre = s.scheduled_preflight || {};
  $('preflight-now').disabled = !s.session_ready || Boolean(s.scheduled_start_at) || s.snatching;
  $('preflight-summary').textContent = pre.checked_at
    ? fmtClock(pre.checked_at) + ' · ' + pre.detail + ' 未知项需在教务系统确认。'
    : '连接会话后可检查课程，预检不会提交选课。';
  replaceHtml('preflight-rows', (pre.targets || []).map(t => {
    const chosen = t.elected == null ? '未知' : t.elected ? '是' : '否';
    const reason = t.ready ? '就绪' : t.reasons.map(statusLabel).join(' · ');
    return `<tr><td><strong>${esc(t.course_serial)}</strong></td><td>${esc(t.lesson_id || '—')}</td>
      <td>${t.action ? '有效' : '缺失'}</td><td>${chosen}</td><td>${esc(t.seats ?? '未知')}</td>
      <td>${esc(t.credits ?? '未知')}</td><td>${t.slots_known ? '已读取' : '未知'}</td>
      <td><span class="pill ${t.ready ? 'ok' : t.authorized ? 'drop' : 'muted'}">${esc(reason)}</span></td></tr>`;
  }).join('') || '<tr><td colspan="8" class="empty-state">暂无课程预检结果</td></tr>');

  const perf = s.performance || {};
  const phases = {trigger: '定时触发偏差', poll: '余量请求', parse: '数据解析', dispatch: '触发至首次发送',
    queue: '提交排队', submit: '提交响应', verify: '核实总耗时'};
  $('timing-window').textContent = '本次会话 · 各取最近 ' + (perf.limit || 256) + ' 次 · 毫秒';
  replaceHtml('timing-rows', Object.entries(phases).map(([key, title]) => {
    const sample = perf.timings?.[key];
    const cells = ['last', 'p50', 'p95', 'p99'].map(k =>
      '<td>' + (sample ? Number(sample[k]).toFixed(2) : '—') + '</td>').join('');
    return `<tr><td>${title}</td><td>${Number(sample?.count || 0)}</td>${cells}</tr>`;
  }).join(''));
  const outcomes = Object.entries(perf.outcomes || {}).sort((a, b) => b[1] - a[1]);
  const total = outcomes.reduce((sum, [, count]) => sum + count, 0);
  $('outcome-count').textContent = '最近 ' + total + ' 次操作';
  replaceHtml('outcome-rows', outcomes.map(([key, count]) =>
    `<span>${esc(key === 'UNKNOWN' ? '其他失败' : statusLabel(key))}<strong>${count} 次 · ${(100 * count / total).toFixed(1)}%</strong></span>`
  ).join('') || '<span class="subtle">暂无提交记录</span>');
}

function renderState(s, isLive = true) {
  renderDiagnostics(s);
  state = s;
  if (isLive) saveSnapshot();

  const reservations = s.selection_reservations || {};
  const preflight = s.scheduled_preflight || {};
  const reqMetrics = s.request_metrics || {};
  const alerts = s.critical_alerts || [];
  const enabledCount = s.target_count ?? (s.config?.courses || []).filter((c) => c.enabled).length;

  // Header status chip & session pill
  const conn = $('connection');
  if (isLive) {
    conn.textContent = '接口在线';
    conn.className = 'status-chip';
  } else {
    conn.textContent = '正在连接';
    conn.className = 'status-chip';
  }

  const sessText = s.session_ready ? 'EAMS 已连接' : s.browser_started ? '等待完成登录' : '未连接 EAMS';
  $('header-session-text').textContent = sessText;
  $('header-session-dot').className = `dot ${s.session_ready ? 'ok' : s.browser_started ? 'warn' : 'err'}`;

  // Top yellow warning banner (matches reference screenshot when session not ready)
  const topBanner = $('top-banner');
  if (!s.session_ready) {
    topBanner.hidden = false;
    $('banner-title').textContent = s.browser_started
      ? 'Edge 已打开但 EAMS HTTP 会话尚未就绪'
      : '当前 EAMS 会话未连接，请前往会话页完成登录并连接';
    $('banner-detail').textContent = s.config?.course_list_url
      ? '已配置课程列表地址，可直接同步登录状态或重新连接'
      : '尚未配置 course_list_url，请先打开 EAMS 并粘贴课程列表地址';
    $('banner-secondary').disabled = desktopBridge ? false : (!s.browser_started || !s.config?.course_list_url);
  } else {
    topBanner.hidden = true;
  }

  // Critical alerts banner & nav badge
  $('alert-box').hidden = !alerts.length;
  $('alert-text').textContent = alerts.map((a) => `${a.course_serial}: ${a.detail}`).join('；');
  $('nav-alert-badge').textContent = String(alerts.length);
  $('nav-alert-badge').hidden = alerts.length === 0;
  $('notif-critical-count').textContent = String(alerts.length);
  $('notif-webhook').textContent = s.webhook_configured ? '已配置' : '未配置';
  $('notif-webhook-sub').textContent = s.last_notification_error || (s.webhook_configured ? '环境变量就绪' : '未设置 HNFNU_MONITOR_WEBHOOK_URL');
  $('notif-error-sub').textContent = s.last_notification_error || (alerts.length ? '存在待确认告警' : '通道正常');

  // Nav target badge
  $('nav-target-badge').textContent = String(enabledCount);

  // Overview Summary 4-cards
  const modeText = s.snatching ? '蹲课中' : s.monitoring ? '仅监控空位' : s.scheduled_start_at ? '等待定时蹲课' : '已停止';
  const modeCls = s.snatching ? 'OPEN' : s.monitoring ? 'SELECTION_PENDING' : s.scheduled_start_at ? 'FULL' : 'UNKNOWN';
  $('browser-state').textContent = s.session_ready ? '已连接' : s.browser_started ? '等待登录' : '未启动';
  $('browser-sub').textContent = s.session_ready
    ? (s.cookie_source === 'pasted'
        ? '手动 Cookie 会话'
        : s.cookie_source === 'direct_login'
          ? '网页直登会话'
          : s.cookie_source === 'qr_wechat'
            ? '微信扫码会话'
            : s.cookie_source === 'qr_app'
              ? '第一师范 APP 扫码会话'
              : s.cookie_source === 'electron_embedded'
                ? '内置教务会话'
                : 'Edge 同步会话')
    : '点击前往会话页连接';
  $('target-count').textContent = String(enabledCount);
  $('monitor-state').textContent = modeText;
  $('schedule-count').textContent = s.scheduled_start_at ? '1' : '0';
  $('schedule-sub').textContent = s.scheduled_start_at ? fmtShortDateTime(s.scheduled_start_at) : '未设置定时蹲课';
  const avail = reservations.available ?? '-';
  $('quota-summary').textContent = avail === 0 ? '已用完' : `可用 ${avail}`;
  $('quota-sub').textContent = `已成功 ${reservations.successful || 0} · 待核实 ${reservations.reserved || 0}`;

  // Overview Runtime Status Card
  $('overview-mode-pill').textContent = modeText;
  $('overview-mode-pill').className = `pill ${modeCls}`;
  $('task-state-pill').textContent = modeText;
  $('task-state-pill').className = `pill ${modeCls}`;
  if (s.started_at) $('status-started-at').textContent = fmtShortDateTime(s.started_at);
  $('checked-at').textContent = fmtShortDateTime(s.last_checked_at);
  $('status-interval').textContent = `${Number(s.effective_poll_interval_seconds || 1).toFixed(2)} 秒${s.burst_active ? '（突发）' : ''}`;
  const offsetSec = reqMetrics.server_offset_seconds;
  const hasClockOffset = Boolean(reqMetrics.clock_calibrated) || (typeof offsetSec === 'number' && offsetSec !== 0);
  $('status-clock-offset').textContent = hasClockOffset ? fmtOffset((offsetSec || 0) * 1000) : '未校准';
  $('status-budget').textContent = `剩余 ${reqMetrics.budget_remaining ?? '-'} · 限流 ${reqMetrics['429_count'] || 0} 次`;
  $('kpi-req-foot').textContent = `最近 1 分钟 ${reqMetrics.requests_last_minute || 0} 次 · 限流 ${reqMetrics['429_count'] || 0} 次`;

  // Session page status card
  $('session-status-pill').textContent = s.session_ready ? '已连接' : '未连接';
  $('session-status-pill').className = `pill ${s.session_ready ? 'OPEN' : 'FULL'}`;
  $('sess-browser').textContent = s.browser_started ? '已启动' : '未启动';
  $('sess-ready').textContent = s.session_ready ? '已就绪' : '未就绪';
  $('sess-source').textContent = s.cookie_source || '-';
  $('sess-preflight').textContent = preflight.ready ? '已就绪' : preflight.checked_at ? '未通过' : '未执行';
  $('sess-preflight-detail').textContent = preflight.detail === 'No scheduled preflight has run.'
    ? '尚未执行定时预检'
    : (preflight.detail || '-');

  // Monitor & Schedule bars
  $('course-summary').textContent = `计划检查间隔 ${Number(s.effective_poll_interval_seconds || 1).toFixed(2)} 秒`;
  $('selection-safety').textContent = `已成功 ${reservations.successful || 0} · 待核实 ${reservations.reserved || 0} · 可用 ${avail} · 预检 ${preflight.ready ? '就绪' : preflight.checked_at ? '未通过' : '未执行'}`;
  $('selection-safety').title = preflight.detail || '';
  $('strategy-status').textContent = `额度策略：${s.quota_policy || 'conservative'} · 最近一分钟请求 ${reqMetrics.requests_last_minute || 0} · 剩余预算 ${reqMetrics.budget_remaining ?? '-'} · 限流 ${reqMetrics['429_count'] || 0} 次 · 等待 ${Number(reqMetrics.cooldown_seconds || 0).toFixed(1)} 秒 · ${s.burst_active ? '突发查询中' : '常规查询'}`;

  // Button disabled states across views
  const canCheck = Boolean(s.session_ready);
  const canStartMonitor = Boolean(s.session_ready && !(s.monitoring && !s.snatching));
  const canStartSnatch = Boolean(s.session_ready && !s.snatching);
  const canStop = Boolean(s.monitoring);
  $('capture-page').disabled = desktopBridge ? false : (!s.browser_started || !s.config?.course_list_url);
  $('refresh-catalog').disabled = !canCheck;
  $('check').disabled = !canCheck;
  $('ov-check').disabled = !canCheck;
  $('start-monitor').disabled = !canStartMonitor;
  $('ov-start-monitor').disabled = !canStartMonitor;
  $('task-start-monitor').disabled = !canStartMonitor;
  $('start-snatch').disabled = !canStartSnatch;
  $('ov-start-snatch').disabled = !canStartSnatch;
  $('task-start-snatch').disabled = !canStartSnatch;
  $('stop-monitor').disabled = !canStop;
  $('ov-stop-monitor').disabled = !canStop;
  $('task-stop-monitor').disabled = !canStop;
  $('schedule-monitor').disabled = !s.session_ready || s.snatching;
  $('cancel-schedule').disabled = !s.scheduled_start_at;

  // Courses, history filter, history list, forms
  renderCourses(s);
  renderHistoryFilter(s);
  if (!historyTouched && Array.isArray(s.history)) {
    historyItems = s.history.slice(0, PAGE_SIZE);
    $('history').innerHTML = renderHistoryList(historyItems);
    const total = typeof s.history_total === 'number' ? s.history_total : null;
    if (total != null) {
      $('history-count').textContent = `共 ${total} 条`;
      $('history-more').disabled = historyItems.length >= total;
    } else {
      $('history-more').disabled = historyItems.length < PAGE_SIZE;
    }
  }
  if (!configDirty && s.config?.poll_interval_seconds !== undefined) {
    $('config').value = JSON.stringify(s.config, null, 2);
    $('config-dirty-tag').textContent = '已与服务端同步';
  }
  renderSettingsSummary(s.config);

  if (!httpDirty) {
    $('eams-url').value = s.config?.course_list_url || '';
    $('eams-count-url').value = s.config?.course_count_url || '';
  }
  if (s.scheduled_start_at && !$('schedule-at').value) {
    $('schedule-at').value = toLocalInput(s.scheduled_start_at, true);
  }

  renderCatalog();
  updateCountdown();
}

/* ---------- Clock Calibration Integrated Tab ---------- */

function renderClockIntervalChart(clock) {
  const samples = clock.samples || [];
  if (!samples.length) {
    $('clock-chart-summary').textContent = '尚未采集样本';
    $('clock-interval-chart').innerHTML = '<div class="empty-state">点击上方「高精度校准（8次）」后，将在此可视化各次 HTTP Date 采样区间收敛过程。</div>';
    return;
  }
  const lows = samples.map((s) => s.offset_low_ms);
  const highs = samples.map((s) => s.offset_high_ms);
  let minX = Math.min(...lows);
  let maxX = Math.max(...highs);
  const span = Math.max(100, maxX - minX);
  minX -= span * 0.08;
  maxX += span * 0.08;

  const width = 660;
  const padL = 42;
  const padR = 22;
  const padT = 22;
  const rowH = 25;
  const padB = 32;
  const plotW = width - padL - padR;
  const height = padT + samples.length * rowH + padB;
  const scaleX = (v) => padL + ((v - minX) / (maxX - minX)) * plotW;

  const parts = [];
  for (let i = 0; i <= 4; i++) {
    const v = minX + ((maxX - minX) * i) / 4;
    const x = scaleX(v);
    parts.push(`<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${height - padB}" stroke="var(--chart-grid)" stroke-width="1"/>`);
    parts.push(`<text x="${x.toFixed(1)}" y="${height - 10}" text-anchor="middle" fill="var(--muted)" font-size="10.5" font-family="Consolas,monospace">${v >= 0 ? '+' : ''}${Math.round(v)}ms</text>`);
  }
  if (minX <= 0 && maxX >= 0) {
    const zx = scaleX(0);
    parts.push(`<line x1="${zx.toFixed(1)}" y1="${padT}" x2="${zx.toFixed(1)}" y2="${height - padB}" stroke="var(--border-strong)" stroke-width="1.2" stroke-dasharray="3 3"/>`);
  }
  if (clock.interval_low_ms != null && clock.interval_high_ms != null) {
    const x1 = scaleX(clock.interval_low_ms);
    const x2 = scaleX(clock.interval_high_ms);
    parts.push(`<rect x="${x1.toFixed(1)}" y="${padT}" width="${Math.max(2, x2 - x1).toFixed(1)}" height="${samples.length * rowH}" fill="rgba(21,108,84,0.16)" stroke="var(--brand)" stroke-width="1"/>`);
  }
  samples.forEach((s, idx) => {
    const y = padT + idx * rowH + rowH / 2;
    const x1 = scaleX(s.offset_low_ms);
    const x2 = scaleX(s.offset_high_ms);
    const xm = scaleX(s.midpoint_offset_ms);
    parts.push(`<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="var(--muted)" font-size="10.5" font-family="Consolas,monospace">#${s.index}</text>`);
    parts.push(`<rect x="${x1.toFixed(1)}" y="${(y - 5.5).toFixed(1)}" width="${Math.max(3, x2 - x1).toFixed(1)}" height="11" rx="4" fill="${s.used ? '#9ec7b6' : '#d9e0dc'}" stroke="${s.used ? '#156c54' : '#9aa6a0'}" stroke-width="1"/>`);
    parts.push(`<circle cx="${xm.toFixed(1)}" cy="${y.toFixed(1)}" r="2.6" fill="${s.used ? '#156c54' : '#9aa6a0'}"/>`);
  });
  const estX = scaleX(clock.offset_ms);
  parts.push(`<line x1="${estX.toFixed(1)}" y1="${padT - 5}" x2="${estX.toFixed(1)}" y2="${height - padB + 4}" stroke="#d9a441" stroke-width="2" stroke-dasharray="5 3"/>`);
  parts.push(`<text x="${estX.toFixed(1)}" y="${padT - 8}" text-anchor="middle" fill="#a45c17" font-size="10.5" font-weight="700" font-family="Consolas,monospace">${fmtOffset(clock.offset_ms)}</text>`);

  $('clock-interval-chart').innerHTML = `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="偏移收敛区间图">${parts.join('')}</svg>`;
  $('clock-chart-summary').textContent = clock.interval_low_ms != null
    ? `收敛交集：[${fmtOffset(clock.interval_low_ms)}, ${fmtOffset(clock.interval_high_ms)}]${clock.second_boundary_crossed ? ' · 已跨秒跳变' : ' · 建议跨秒复测'}`
    : `中位数估算：${fmtOffset(clock.offset_ms)}`;
}

function renderClockState(payload) {
  clockState = payload;
  const clock = payload.clock || {};
  const calibrated = Boolean(clock.calibrated);
  const activeMs = Number(clock.active_offset_ms || 0);

  $('clock-server-tag').textContent = calibrated
    ? (clock.second_boundary_crossed ? `已校准 · ±${Number(clock.uncertainty_ms).toFixed(1)} ms` : '已采样 · 建议跨秒复测')
    : (clock.passive_sample_count ? `被动采样 (${clock.passive_sample_count}次)` : '未校准');
  $('clock-offset-badge').textContent = `偏差 ${fmtOffset(activeMs)}`;
  $('clock-updated-at').textContent = clock.updated_at ? `上次校准：${fmtDateTime(clock.updated_at)}` : '上次校准：尚未执行';

  $('cm-offset').textContent = calibrated || clock.passive_sample_count ? fmtOffset(activeMs) : '未校准';
  $('cm-offset-desc').textContent = calibrated || clock.passive_sample_count ? describeOffset(activeMs) : '点击上方按钮探测 EAMS 时间';
  $('cm-uncertainty').textContent = clock.uncertainty_ms != null ? `±${Number(clock.uncertainty_ms).toFixed(1)} ms` : '-';
  $('cm-algo').textContent = ALGO_LABELS[clock.algorithm] || clock.algorithm || '等待采样';
  $('cm-rtt').textContent = clock.rtt_median_ms != null ? `${Number(clock.rtt_median_ms).toFixed(1)} ms` : '-';
  $('cm-rtt-range').textContent = clock.rtt_min_ms != null
    ? `最小 ${Number(clock.rtt_min_ms).toFixed(1)} ms · 最大 ${Number(clock.rtt_max_ms).toFixed(1)} ms`
    : '最小 / 最大：-';
  $('cm-enabled').textContent = payload.server_clock_enabled ? '已启用' : '未启用';
  $('cm-lead').textContent = `提前触发量：${Number(payload.scheduled_lead_ms || 0).toFixed(1)} ms`;
  $('status-clock-offset').textContent = calibrated || clock.passive_sample_count ? fmtOffset(activeMs) : '未校准';

  const recLead = Number(clock.recommended_lead_ms || 0);
  $('btn-clock-rec').disabled = !calibrated;
  $('clock-rec-hint').textContent = calibrated
    ? `实测推荐值：${recLead.toFixed(1)} ms（按单程网络延迟 RTT/2 估算）`
    : '完成校准后按 RTT/2 计算单程网络耗时推荐值';

  if (!clockSettingsDirty) {
    $('cfg-clock-enabled').checked = Boolean(payload.server_clock_enabled);
    $('cfg-clock-lead').value = Number(payload.scheduled_lead_ms || 0);
  }

  // Probe target options
  const targets = payload.targets || [];
  const select = $('probe-target');
  const sig = targets.map((t) => `${t.id}:${t.url}`).join('|');
  if (select.dataset.sig !== sig) {
    const prev = select.value;
    select.dataset.sig = sig;
    select.innerHTML = targets.map((t) => `<option value="${esc(t.url)}">${esc(t.label)}</option>`).join('');
    if (clock.target_url && targets.some((t) => t.url === clock.target_url)) select.value = clock.target_url;
    else if (prev && targets.some((t) => t.url === prev)) select.value = prev;
  }

  // Samples table
  const samples = clock.samples || [];
  $('clock-sample-summary').textContent = `${samples.length} 条记录（采纳 ${clock.used_count || 0} 条）`;
  $('clock-samples-body').innerHTML = samples.length
    ? samples.map((s) => `<tr>
        <td><strong>#${esc(s.index)}</strong></td>
        <td>${esc(s.method)} <span class="pill muted">${esc(s.status_code)}</span></td>
        <td>${esc(s.server_date_header)}</td>
        <td>${Number(s.rtt_ms).toFixed(1)} ms</td>
        <td>[${fmtOffset(s.offset_low_ms)}, ${fmtOffset(s.offset_high_ms)}]</td>
        <td>${fmtOffset(s.midpoint_offset_ms)}</td>
        <td><span class="pill ${s.used ? 'ok' : 'drop'}">${s.used ? '已采纳' : '高延迟剔除'}</span></td>
      </tr>`).join('')
    : '<tr><td colspan="7" class="empty-state">暂无采样数据</td></tr>';

  renderClockIntervalChart(clock);

  if (!clockSimTouched) {
    if (payload.scheduled_start_at) {
      $('clock-sim-target').value = toLocalInput(payload.scheduled_start_at, true);
      $('clock-sim-source').textContent = '已同步当前定时蹲课';
    } else if (!$('clock-sim-target').value) {
      const next = Math.ceil((Date.now() + 60000) / 300000) * 300000;
      $('clock-sim-target').value = toLocalInput(next, true);
      $('clock-sim-source').textContent = '试算模式';
    }
  }
  updateLiveClocks();
}

function updateLiveClocks() {
  if (activeView !== 'clock' || document.hidden) return;
  const now = Date.now();
  const offsetMs = Number(clockState?.clock?.active_offset_ms || 0);
  const local = formatClockParts(now);
  const server = formatClockParts(now + offsetMs);

  $('clock-local-hms').textContent = local.hms;
  $('clock-local-ms').textContent = local.ms;
  $('clock-local-date').textContent = local.date;
  $('clock-server-hms').textContent = server.hms;
  $('clock-server-ms').textContent = server.ms;
  $('clock-server-date').textContent = server.date;

  const simVal = $('clock-sim-target').value;
  if (!simVal) return;
  const targetMs = new Date(simVal).getTime();
  if (Number.isNaN(targetMs)) return;

  const useClock = $('cfg-clock-enabled').checked;
  const leadMs = Math.max(0, Number($('cfg-clock-lead').value) || 0);
  const applied = useClock ? offsetMs : 0;
  const fireLocalMs = targetMs - applied - leadMs;
  const remain = targetMs - (now + offsetMs);

  if (remain > 0) {
    const totalSec = Math.floor(remain / 1000);
    const hrs = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    const tenths = Math.floor((remain % 1000) / 100);
    $('clock-sim-countdown').textContent = hrs > 0
      ? `${pad2(hrs)}:${pad2(mins)}:${pad2(secs)}.${tenths}`
      : `${pad2(mins)}:${pad2(secs)}.${tenths}`;
  } else {
    $('clock-sim-countdown').textContent = '已过目标时间';
  }
  $('clock-sim-fire').textContent = formatClockParts(fireLocalMs).full;
  const delta = fireLocalMs - targetMs;
  $('clock-sim-delta').textContent = `${delta >= 0 ? '+' : ''}${delta.toFixed(1)} ms`;
  $('clock-sim-formula').textContent = useClock
    ? `目标时间 − (${fmtOffset(offsetMs)}) − ${leadMs.toFixed(1)}ms`
    : `未启用偏差校准（仅提前 ${leadMs.toFixed(1)}ms）`;
}

async function fetchClockState() {
  try {
    renderClockState(await fetchJson('/api/clock/state'));
  } catch (error) {
    showNotice(error.message, true);
  }
}

async function runClockAction(path, method, body, trigger) {
  const btn = trigger instanceof Element ? trigger.closest('button') : null;
  if (btn && btn.classList.contains('busy')) return null;
  if (btn) {
    btn.classList.add('busy');
    btn.setAttribute('aria-busy', 'true');
  }
  try {
    const payload = await fetchJson(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
      timeoutMs: 45000,
    });
    renderClockState(payload);
    showNotice(payload.message || '时钟校准操作完成', false);
    return payload;
  } catch (error) {
    showNotice(error.message, true);
    return null;
  } finally {
    if (btn) {
      btn.classList.remove('busy');
      btn.removeAttribute('aria-busy');
    }
  }
}

/* ---------- Polling Loops ---------- */

async function refreshState() {
  if (refreshingState) return;
  refreshingState = true;
  try {
    const params = new URLSearchParams({ lite: '1' });
    if (state?.catalog_version != null) params.set('catalog_version', String(state.catalog_version));
    renderState(mergeState(state, await fetchJson(`/api/state?${params}`, { timeoutMs: 12000 })));
  } catch (error) {
    const conn = $('connection');
    conn.textContent = '服务离线';
    conn.className = 'status-chip offline';
    showNotice(error.message, true);
  } finally {
    refreshingState = false;
  }
}

function nextStateInterval() {
  if (!state) return 15000;
  if (state.snatching || state.scheduled_start_at) return 2000;
  if (state.monitoring) return 5000;
  return 15000;
}

async function stateTick() {
  await refreshState();
  stateTimer = setTimeout(stateTick, nextStateInterval());
}

async function fetchMetrics() {
  if (refreshingMetrics) return;
  refreshingMetrics = true;
  try {
    const data = await fetchJson(`/api/system/metrics?window=${metricsWindow}`, { timeoutMs: 10000 });
    renderMetrics(data);
  } catch (_) {
    /* keep last rendered telemetry */
  } finally {
    refreshingMetrics = false;
  }
}

function startMetricsLoop() {
  clearInterval(metricsTimer);
  metricsTimer = setInterval(() => {
    if (activeView === 'overview' && !document.hidden) fetchMetrics();
  }, 2000);
}

async function loadHistory(reset) {
  if (historyLoading) return;
  historyLoading = true;
  const filter = $('history-filter').value;
  const offset = reset ? 0 : historyItems.length;
  const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
  if (filter) params.set('course_serial', filter);
  try {
    const payload = await fetchJson(`/api/history?${params}`);
    historyItems = reset ? payload.items : historyItems.concat(payload.items);
    $('history').innerHTML = renderHistoryList(historyItems);
    $('history-count').textContent = `共 ${payload.total} 条`;
    $('history-more').disabled = !payload.has_more;
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    historyLoading = false;
  }
}

/* ---------- Event Bindings ---------- */

// Navigation
document.querySelectorAll('.nav-item[data-view]').forEach((btn) => {
  btn.addEventListener('click', () => switchView(btn.dataset.view));
});
document.querySelectorAll('[data-jump]').forEach((el) => {
  el.addEventListener('click', () => switchView(el.dataset.jump));
});
$('header-session-pill').addEventListener('click', () => switchView('session'));
$('banner-primary').addEventListener('click', () => switchView('session'));
const handleSyncSession = (e) => {
  if (desktopBridge) {
    syncDesktopEmbeddedSession(e.currentTarget);
    return;
  }
  runRequest('/api/course-page/capture', 'POST', null, e.currentTarget);
};
$('banner-secondary').addEventListener('click', handleSyncSession);

$('sidebar-toggle').addEventListener('click', () => {
  const collapsed = $('sidebar').classList.toggle('collapsed');
  try { localStorage.setItem(SIDEBAR_KEY, collapsed ? '1' : '0'); } catch (_) {}
  setTimeout(syncDesktopEamsBounds, 220);
});
$('mobile-menu-btn').addEventListener('click', () => {
  $('sidebar').classList.toggle('mobile-open');
  $('sidebar-backdrop').classList.toggle('open');
});
$('sidebar-backdrop').addEventListener('click', closeMobileSidebar);

$('theme-toggle').addEventListener('click', () => {
  const cur = document.documentElement.getAttribute('data-theme');
  applyTheme(cur === 'dark' ? 'light' : 'dark');
});

$('notice-close').addEventListener('click', () => { $('notice').hidden = true; });

// Header & Overview refresh
async function refreshAll(trigger) {
  const btn = trigger instanceof Element ? trigger.closest('button') : null;
  if (btn) btn.classList.add('busy');
  try {
    await Promise.all([refreshState(), fetchMetrics(), activeView === 'clock' ? fetchClockState() : Promise.resolve()]);
  } finally {
    if (btn) btn.classList.remove('busy');
  }
}
$('header-refresh').addEventListener('click', (e) => refreshAll(e.currentTarget));
$('overview-refresh').addEventListener('click', (e) => refreshAll(e.currentTarget));
$('metrics-refresh').addEventListener('click', (e) => {
  const btn = e.currentTarget;
  btn.classList.add('busy');
  fetchMetrics().finally(() => btn.classList.remove('busy'));
});

// Trend chart segmented controls
document.querySelectorAll('[data-res-mode]').forEach((btn) => {
  btn.addEventListener('click', () => {
    resChartMode = btn.dataset.resMode;
    document.querySelectorAll('[data-res-mode]').forEach((b) => b.classList.toggle('active', b === btn));
    if (metricsData) renderTrendCharts(metricsData.series || []);
  });
});
document.querySelectorAll('[data-net-mode]').forEach((btn) => {
  btn.addEventListener('click', () => {
    netChartMode = btn.dataset.netMode;
    document.querySelectorAll('[data-net-mode]').forEach((b) => b.classList.toggle('active', b === btn));
    if (metricsData) renderTrendCharts(metricsData.series || []);
  });
});
document.querySelectorAll('[data-window]').forEach((btn) => {
  btn.addEventListener('click', () => {
    metricsWindow = Number(btn.dataset.window) || 15;
    document.querySelectorAll('[data-window]').forEach((b) => b.classList.toggle('active', b === btn));
    fetchMetrics();
  });
});

// Core monitor & session controls
const handleOpenEams = (e) => {
  if (desktopBridge) {
    openEmbeddedEamsView();
    return;
  }
  runRequest('/api/browser/start', 'POST', null, e.currentTarget);
};
const handleCheck = (e) => runRequest('/api/check', 'POST', null, e.currentTarget);
const handleStartMonitor = (e) => runRequest('/api/monitor/start', 'POST', null, e.currentTarget);
const handleStopMonitor = (e) => runRequest('/api/monitor/stop', 'POST', null, e.currentTarget);
const handleStartSnatch = (e) => {
  if (!confirm('开始蹲课？系统会持续检查，并在发现空位时按当前配置为已授权课程提交，并核实结果。')) return;
  runRequest('/api/camping/start', 'POST', null, e.currentTarget);
};

$('header-open-eams').addEventListener('click', handleOpenEams);
$('start-browser').addEventListener('click', handleOpenEams);
$('ov-open-eams').addEventListener('click', handleOpenEams);
$('capture-page').addEventListener('click', handleSyncSession);
$('check').addEventListener('click', handleCheck);
$('ov-check').addEventListener('click', handleCheck);
$('start-monitor').addEventListener('click', handleStartMonitor);
$('ov-start-monitor').addEventListener('click', handleStartMonitor);
$('task-start-monitor').addEventListener('click', handleStartMonitor);
$('start-snatch').addEventListener('click', handleStartSnatch);
$('ov-start-snatch').addEventListener('click', handleStartSnatch);
$('task-start-snatch').addEventListener('click', handleStartSnatch);
$('stop-monitor').addEventListener('click', handleStopMonitor);
$('ov-stop-monitor').addEventListener('click', handleStopMonitor);
$('task-stop-monitor').addEventListener('click', handleStopMonitor);
$('refresh-catalog').addEventListener('click', (e) => runRequest('/api/catalog/refresh', 'POST', null, e.currentTarget));
$('ack-alerts').addEventListener('click', (e) => runRequest('/api/alerts/acknowledge', 'POST', null, e.currentTarget));

// Direct in-WebUI EAMS/CAS login controls
function renderDirectLoginInfo(info) {
  if (!info) return;
  const badge = $('direct-login-badge');
  const hint = $('direct-login-hint');
  const capWrap = $('direct-captcha-wrap');
  const capImg = $('direct-captcha-img');
  if (info.authenticated) {
    badge.textContent = '已登录';
    badge.className = 'pill OPEN';
    hint.textContent = info.message || '当前会话已处于登录状态，可直接自动识别轮次并加载课程表。';
    capWrap.hidden = true;
    return;
  }
  badge.textContent = info.auth_kind === 'cas' ? '统一身份认证 (CAS)' : 'EAMS 登录就绪';
  badge.className = 'pill SELECTION_PENDING';
  if (info.unsupported_reason) {
    hint.textContent = info.unsupported_reason;
  } else if (info.message) {
    hint.textContent = info.message;
  } else {
    hint.textContent = info.captcha_required
      ? '请输入学号、密码与图形验证码，然后点击「登录并自动连接」。'
      : '请输入学号与密码，然后点击「登录并自动连接」（免开外部浏览器）。';
  }
  if (info.captcha_required && info.captcha_data_url) {
    capImg.src = info.captcha_data_url;
    capWrap.hidden = false;
  } else if (info.captcha_required) {
    capWrap.hidden = false;
  } else {
    capWrap.hidden = true;
  }
}

async function initDirectLogin(trigger = null) {
  const payload = await runRequest('/api/auth/login/init', 'POST', {}, trigger);
  if (payload?.login) renderDirectLoginInfo(payload.login);
}

async function refreshDirectCaptcha(trigger = null) {
  const btn = trigger instanceof Element ? trigger.closest('button') : null;
  if (btn) btn.classList.add('busy');
  try {
    const payload = await fetchJson('/api/auth/login/captcha', { method: 'POST', timeoutMs: 15000 });
    if (payload?.login) renderDirectLoginInfo(payload.login);
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    if (btn) btn.classList.remove('busy');
  }
}

async function submitDirectLogin(trigger = null) {
  const username = $('direct-username').value.trim();
  const password = $('direct-password').value;
  const captcha = $('direct-captcha').value.trim();
  if (!username || !password) {
    showNotice('请填写学号和密码', true);
    return;
  }
  const btn = trigger instanceof Element ? trigger.closest('button') : null;
  if (btn && btn.classList.contains('busy')) return;
  if (btn) {
    btn.classList.add('busy');
    btn.setAttribute('aria-busy', 'true');
  }
  try {
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    let timedOut = false;
    const timer = controller ? setTimeout(() => { timedOut = true; controller.abort(); }, 30000) : null;
    let response;
    try {
      response = await fetch('/api/auth/login/submit', {
        method: 'POST',
        cache: 'no-store',
        signal: controller ? controller.signal : undefined,
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ username, password, captcha, auto_discover: true }),
      });
    } catch (netErr) {
      if (timedOut || netErr?.name === 'AbortError') {
        throw Error('登录请求超时，请检查校园网 / VPN 连接后重试');
      }
      const conn = $('connection');
      if (conn) {
        conn.textContent = '服务离线';
        conn.className = 'status-chip offline';
      }
      throw Error('无法连接本地后端服务（服务未启动或已退出），请先启动 python main.py web 后重试');
    } finally {
      if (timer) clearTimeout(timer);
    }
    const payload = await response.json().catch(() => ({}));
    $('direct-password').value = '';
    $('direct-captcha').value = '';
    if (payload?.login) renderDirectLoginInfo(payload.login);
    if (!response.ok) {
      showNotice(payload?.error || `登录失败（${response.status}）`, true);
      return;
    }
    if (payload.state) renderState(mergeState(state, payload.state));
    else await refreshState();
    applyDiscovered(payload.discovered, true);
    showNotice(payload.message || '网页直登成功', false);
  } catch (error) {
    $('direct-password').value = '';
    showNotice(error.message || '登录请求失败', true);
  } finally {
    if (btn) {
      btn.classList.remove('busy');
      btn.removeAttribute('aria-busy');
    }
  }
}

// QR Code Login (WeChat & HNFNU App)
let activeLoginTab = 'password';
let qrPollTimer = null;
let qrPollingBusy = false;
let qrPollErrors = 0;
let qrGeneration = 0;

function stopQrPolling() {
  qrGeneration += 1;
  if (qrPollTimer) {
    clearInterval(qrPollTimer);
    qrPollTimer = null;
  }
  qrPollingBusy = false;
  qrPollErrors = 0;
}

function renderQrState(qr) {
  if (!qr) return;
  const img = $('qr-login-img');
  const placeholder = $('qr-img-placeholder');
  const pill = $('qr-status-pill');
  const text = $('qr-status-text');
  const cancelBtn = $('qr-cancel-btn');
  const status = qr.status || 'idle';

  if (qr.qr_data_url) {
    img.src = qr.qr_data_url;
    img.hidden = false;
    placeholder.hidden = true;
  } else if (status === 'loading' || status === 'idle' || status === 'unsupported' || status === 'expired' || status === 'failed') {
    img.hidden = true;
    img.removeAttribute('src');
    placeholder.hidden = false;
    placeholder.textContent = status === 'loading'
      ? '正在拉取扫码二维码...'
      : status === 'expired'
        ? '二维码已过期，点击右侧刷新'
        : status === 'unsupported'
          ? '当前入口不支持静默拉取二维码'
          : status === 'failed'
            ? '二维码获取或登录失败，点击右侧刷新'
            : '点击右侧按钮获取扫码登录二维码';
  }

  const map = {
    loading: ['获取中', 'SELECTION_PENDING'],
    waiting: ['等待扫码', 'SELECTION_PENDING'],
    scanned: ['已扫码 · 待确认', 'FULL'],
    confirmed: ['登录成功', 'OPEN'],
    expired: ['已过期', 'ERROR'],
    failed: ['登录失败', 'ERROR'],
    unsupported: ['需使用内置页', 'UNKNOWN'],
    idle: ['待获取', 'UNKNOWN'],
  };
  const [label, cls] = map[status] || ['待获取', 'UNKNOWN'];
  pill.textContent = label;
  pill.className = `pill ${cls}`;
  if (qr.message) text.textContent = qr.message;
  cancelBtn.disabled = !(status === 'waiting' || status === 'scanned');
  if ($('qr-embedded-btn')) {
    $('qr-embedded-btn').hidden = !desktopBridge;
  }
}

function switchLoginTab(tab) {
  activeLoginTab = tab;
  document.querySelectorAll('[data-login-tab]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.loginTab === tab);
  });
  const isPassword = tab === 'password';
  if ($('login-panel-password')) $('login-panel-password').hidden = !isPassword;
  if ($('login-panel-qr')) $('login-panel-qr').hidden = isPassword;
  stopQrPolling();
  if (!isPassword) {
    const isWechat = tab === 'wechat';
    $('qr-provider-title').textContent = isWechat ? '微信扫码登录' : '第一师范 APP 扫码登录';
    renderQrState({
      status: 'idle',
      message: isWechat
        ? '点击「获取 / 刷新二维码」，用微信扫一扫确认后自动接管 EAMS 会话。'
        : '点击「获取 / 刷新二维码」，用「第一师范」APP 扫一扫确认后自动接管 EAMS 会话。',
    });
  }
}

async function pollQrOnce() {
  if (qrPollingBusy || activeLoginTab === 'password') return;
  const gen = qrGeneration;
  qrPollingBusy = true;
  try {
    const payload = await fetchJson('/api/auth/qr/status', { method: 'POST', timeoutMs: 22000 });
    if (gen !== qrGeneration) return;
    qrPollErrors = 0;
    const qr = payload?.qr;
    renderQrState(qr);
    if (qr?.status === 'confirmed' && qr.authenticated) {
      stopQrPolling();
      if (payload.state) renderState(mergeState(state, payload.state));
      else await refreshState();
      applyDiscovered(payload.discovered, true);
      showNotice(payload.message || '扫码登录成功', false);
    } else if (qr?.status === 'expired' || qr?.status === 'failed' || qr?.status === 'idle') {
      stopQrPolling();
      if (qr?.message) showNotice(qr.message, qr.status !== 'idle');
    }
  } catch (error) {
    if (gen !== qrGeneration) return;
    qrPollErrors += 1;
    if (qrPollErrors >= 3) {
      stopQrPolling();
      renderQrState({ status: 'failed', message: error.message || '扫码状态轮询失败，请重新获取二维码。' });
      showNotice(error.message, true);
    }
  } finally {
    if (gen === qrGeneration) {
      qrPollingBusy = false;
    }
  }
}

async function startQrLogin(trigger = null) {
  const provider = activeLoginTab === 'app' ? 'app' : 'wechat';
  stopQrPolling();
  const gen = qrGeneration;
  renderQrState({
    status: 'loading',
    message: provider === 'wechat'
      ? '正在向统一身份认证平台申请微信扫码二维码，请稍候...'
      : '正在向统一身份认证平台申请第一师范 APP 扫码二维码，请稍候...',
  });
  const payload = await runRequest('/api/auth/qr/start', 'POST', { provider }, trigger, { timeoutMs: 45000 });
  if (gen !== qrGeneration) return;
  if (!payload?.qr) {
    renderQrState({
      status: 'failed',
      message: '未能获取扫码二维码，请确认网络畅通后点击「获取 / 刷新二维码」重试。',
    });
    return;
  }
  renderQrState(payload.qr);
  if (payload.qr.authenticated) {
    applyDiscovered(payload.discovered, true);
    return;
  }
  if (payload.qr.status === 'waiting' || payload.qr.status === 'scanned') {
    qrPollTimer = setInterval(pollQrOnce, 1500);
  }
}

async function cancelQrLogin(trigger = null) {
  stopQrPolling();
  const payload = await runRequest('/api/auth/qr/cancel', 'POST', {}, trigger);
  renderQrState(payload?.qr || { status: 'idle', message: '已取消扫码登录。' });
}

document.querySelectorAll('[data-login-tab]').forEach((btn) => {
  btn.addEventListener('click', () => switchLoginTab(btn.dataset.loginTab));
});
if ($('qr-start-btn')) {
  $('qr-start-btn').addEventListener('click', (e) => startQrLogin(e.currentTarget));
}
if ($('qr-cancel-btn')) {
  $('qr-cancel-btn').addEventListener('click', (e) => cancelQrLogin(e.currentTarget));
}
if ($('qr-embedded-btn')) {
  $('qr-embedded-btn').addEventListener('click', () => openEmbeddedEamsView());
}

if ($('direct-login-init')) {
  $('direct-login-init').addEventListener('click', (e) => initDirectLogin(e.currentTarget));
}
if ($('direct-captcha-refresh')) {
  $('direct-captcha-refresh').addEventListener('click', (e) => refreshDirectCaptcha(e.currentTarget));
}
if ($('direct-login-submit')) {
  $('direct-login-submit').addEventListener('click', (e) => submitDirectLogin(e.currentTarget));
}
if ($('direct-password')) {
  $('direct-password').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') submitDirectLogin($('direct-login-submit'));
  });
}
if ($('direct-captcha')) {
  $('direct-captcha').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') submitDirectLogin($('direct-login-submit'));
  });
}

// Electron desktop embedded EAMS controls
async function syncDesktopEmbeddedSession(trigger = null) {
  if (!desktopBridge) return;
  const data = await desktopBridge.getEmbeddedSession();
  if (!data?.cookieHeader && !(Array.isArray(data?.cookies) && data.cookies.length)) {
    showNotice('内置教务页尚未检测到登录 Cookie，请先完成登录。', true);
    return;
  }
  const payload = await runRequest('/api/auth/embedded/sync', 'POST', {
    cookies: data.cookies || [],
    cookie_header: data.cookieHeader || '',
    course_list_url: data.capturedUrls?.course_list_url || '',
    course_count_url: data.capturedUrls?.course_count_url || '',
    auto_discover: true,
  }, trigger);
  if (payload) {
    applyDiscovered(payload.discovered, true);
    httpDirty = false;
    saveDraft();
  }
}

if (desktopBridge) {
  $('nav-eams-embed').hidden = false;
  if ($('start-browser-label')) $('start-browser-label').textContent = '在内置页打开 EAMS';
  if ($('session-quick-title')) $('session-quick-title').textContent = '推荐方式：内置教务浏览与一键同步';
  if ($('session-quick-desc')) $('session-quick-desc').textContent = '直接在应用内嵌的「教务内嵌」页完成登录或人工验证，自动捕获选课地址，无需打开外部 Edge。';

  $('eams-embed-back').addEventListener('click', () => desktopBridge.eamsBack());
  $('eams-embed-reload').addEventListener('click', () => desktopBridge.reloadEams());
  $('eams-embed-home').addEventListener('click', () => desktopBridge.navigateEams('https://jwgl.hnfnu.edu.cn:9080/eams/home.action'));
  $('eams-embed-sync').addEventListener('click', (e) => syncDesktopEmbeddedSession(e.currentTarget));

  desktopBridge.onEamsState((info) => {
    if (info.url) $('eams-embed-url').textContent = info.url;
    const badge = $('nav-eams-badge');
    if (badge) badge.hidden = !info.loggedIn;
    const capPill = $('eams-embed-capture');
    const hasList = Boolean(info.capturedUrls?.course_list_url);
    const hasCount = Boolean(info.capturedUrls?.course_count_url);
    if (capPill) {
      if (hasList && hasCount) {
        capPill.textContent = '已自动捕获课程表 + 人数接口';
        capPill.className = 'pill OPEN';
      } else if (hasList) {
        capPill.textContent = '已自动捕获课程表接口';
        capPill.className = 'pill OPEN';
      } else if (info.loggedIn) {
        capPill.textContent = '已登录 · 可直接一键同步';
        capPill.className = 'pill SELECTION_PENDING';
      }
    }
    if (info.urlCaptured && hasList) {
      $('eams-url').value = info.capturedUrls.course_list_url;
      if (hasCount) $('eams-count-url').value = info.capturedUrls.course_count_url;
      httpDirty = true;
      saveDraft();
    }
  });

  if (typeof ResizeObserver === 'function' && $('eams-embed-stage')) {
    const observer = new ResizeObserver(() => syncDesktopEamsBounds());
    observer.observe($('eams-embed-stage'));
  }
  window.addEventListener('resize', syncDesktopEamsBounds);
}

if ($('open-clock-standalone')) {
  $('open-clock-standalone').addEventListener('click', (e) => {
    if (!token) return;
    e.preventDefault();
    window.open(`/clock#token=${encodeURIComponent(token)}`, '_blank', 'noopener');
  });
}

// HTTP connection form
$('eams-url').addEventListener('input', () => { httpDirty = true; saveDraft(); });
$('eams-count-url').addEventListener('input', () => { httpDirty = true; saveDraft(); });
function applyDiscovered(disc, synced = false) {
  if (!disc) return;
  if (disc.course_list_url) {
    $('eams-url').value = disc.course_list_url;
    $('eams-count-url').value = disc.course_count_url || '';
    httpDirty = !synced;
    saveDraft();
  }
  const wrap = $('discover-profile-wrap');
  const select = $('discover-profile');
  const profiles = Array.isArray(disc.profiles) ? disc.profiles : [];
  if (wrap && select && profiles.length > 1) {
    select.innerHTML = profiles
      .map((p) => `<option value="${esc(p.profile_id)}">${esc(p.title || '轮次 ' + p.profile_id)} (profileId=${esc(p.profile_id)})</option>`)
      .join('');
    if (disc.profile_id) select.value = disc.profile_id;
    wrap.hidden = false;
  }
}
if ($('discover-http')) {
  $('discover-http').addEventListener('click', async (e) => {
    const payload = await runRequest('/api/http/discover', 'POST', {
      cookie_header: $('eams-cookie').value,
    }, e.currentTarget);
    applyDiscovered(payload?.discovered);
  });
}
if ($('discover-profile')) {
  $('discover-profile').addEventListener('change', async (e) => {
    const pid = e.currentTarget.value;
    if (!pid) return;
    const payload = await runRequest('/api/http/discover', 'POST', {
      profile_id: pid,
      cookie_header: $('eams-cookie').value,
    });
    if (payload?.discovered?.course_list_url) {
      $('eams-url').value = payload.discovered.course_list_url;
      $('eams-count-url').value = payload.discovered.course_count_url || '';
      httpDirty = true;
      saveDraft();
    }
  });
}
$('connect-http').addEventListener('click', async (e) => {
  const payload = await runRequest('/api/http/connect', 'POST', {
    course_list_url: $('eams-url').value,
    course_count_url: $('eams-count-url').value,
    cookie_header: $('eams-cookie').value,
  }, e.currentTarget);
  if (payload) {
    $('eams-cookie').value = '';
    httpDirty = false;
    saveDraft();
  }
});

// Schedule controls
$('preflight-now').addEventListener('click', (e) => runRequest('/api/monitor/preflight', 'POST', null, e.currentTarget));
$('schedule-at').min = toLocalInput(new Date());
$('schedule-at').addEventListener('focus', () => { $('schedule-at').min = toLocalInput(new Date()); });
if ($('schedule-direct-submit')) {
  $('schedule-direct-submit').addEventListener('change', (e) => { e.currentTarget.dataset.dirty = '1'; });
}
$('schedule-monitor').addEventListener('click', async (e) => {
  const value = $('schedule-at').value;
  if (!value) {
    showNotice('请选择定时蹲课时间', true);
    return;
  }
  const directBox = $('schedule-direct-submit');
  const payload = await runRequest('/api/monitor/schedule', 'POST', {
    start_at: new Date(value).toISOString(),
    direct_submit: directBox ? directBox.checked : undefined,
  }, e.currentTarget);
  if (payload && directBox) delete directBox.dataset.dirty;
});
$('cancel-schedule').addEventListener('click', async (e) => {
  const payload = await runRequest('/api/monitor/schedule/cancel', 'POST', null, e.currentTarget);
  if (payload) $('schedule-at').value = '';
});

// Catalog interactions
$('catalog-search').addEventListener('input', () => { saveDraft(); renderCatalog(); });
$('catalog-auto').addEventListener('change', saveDraft);
$('catalog').addEventListener('change', (e) => {
  const box = e.target.closest('[data-serial]');
  if (!box) return;
  if (box.checked) selected.add(box.dataset.serial);
  else selected.delete(box.dataset.serial);
  renderCatalog();
});
$('add-targets').addEventListener('click', async (e) => {
  const payload = await runRequest('/api/targets/add', 'POST', {
    course_serials: [...selected],
    auto_click: $('catalog-auto').checked,
  }, e.currentTarget);
  if (payload) {
    selected.clear();
    renderCatalog();
  }
});

// Monitored courses table action delegation
$('courses').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-a]');
  if (!btn) return;
  const action = btn.dataset.a;
  const serial = btn.dataset.s;
  const path = `/api/courses/${encodeURIComponent(serial)}/${action}`;
  if (action === 'open' && desktopBridge) {
    let targetUrl = state?.config?.course_list_url || 'https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse.action';
    try {
      const parsed = new URL(targetUrl);
      if (/!(?:data|queryStdCount)\.action$/i.test(parsed.pathname)) {
        const pid = parsed.searchParams.get('profileId') || parsed.searchParams.get('electionProfile.id') || '';
        targetUrl = pid
          ? `${parsed.origin}/eams/stdElectCourse!defaultPage.action?electionProfile.id=${encodeURIComponent(pid)}`
          : `${parsed.origin}/eams/stdElectCourse.action`;
      }
    } catch (_) {}
    openEmbeddedEamsView(targetUrl);
    return;
  }
  if (action === 'delete') {
    if (!confirm(`从监控列表删除 ${serial}？`)) return;
    runRequest(`/api/targets/${encodeURIComponent(serial)}`, 'DELETE', null, btn);
    return;
  }
  if (action === 'retry') {
    if (!confirm(`核实 ${serial} 后按配置重试？`)) return;
    runRequest(path, 'POST', null, btn);
    return;
  }
  if (action === 'abandon') {
    if (!confirm(`已在 EAMS 核实 ${serial} 的结果？释放本地占用后可能继续选其他课程。`)) return;
    runRequest(path, 'POST', { confirmed: true }, btn);
    return;
  }
  runRequest(path, 'POST', null, btn);
});

// History controls
$('history-filter').addEventListener('change', () => {
  historyTouched = Boolean($('history-filter').value);
  historyItems = [];
  loadHistory(true);
});
$('history-reload').addEventListener('click', () => loadHistory(true));
$('history-more').addEventListener('click', () => { historyTouched = true; loadHistory(false); });

// Clock controls
$('btn-clock-quick').addEventListener('click', (e) => runClockAction('/api/clock/calibrate', 'POST', {
  url: $('probe-target').value,
  samples: 1,
  spacing_ms: 200,
}, e.currentTarget));
$('btn-clock-calibrate').addEventListener('click', (e) => runClockAction('/api/clock/calibrate', 'POST', {
  url: $('probe-target').value,
  samples: 8,
  spacing_ms: 220,
}, e.currentTarget));
$('btn-clock-custom').addEventListener('click', (e) => runClockAction('/api/clock/calibrate', 'POST', {
  url: $('probe-target').value,
  samples: Number($('probe-samples').value) || 8,
  spacing_ms: Number($('probe-spacing').value) || 220,
}, e.currentTarget));
$('btn-clock-clear').addEventListener('click', (e) => runClockAction('/api/clock/clear', 'POST', null, e.currentTarget));
$('cfg-clock-enabled').addEventListener('change', () => { clockSettingsDirty = true; updateLiveClocks(); });
$('cfg-clock-lead').addEventListener('input', () => { clockSettingsDirty = true; updateLiveClocks(); });
$('clock-sim-target').addEventListener('input', () => { clockSimTouched = true; $('clock-sim-source').textContent = '自定义试算'; updateLiveClocks(); });
$('btn-clock-rec').addEventListener('click', () => {
  const rec = Number(clockState?.clock?.recommended_lead_ms || 0);
  $('cfg-clock-lead').value = rec;
  $('cfg-clock-enabled').checked = true;
  clockSettingsDirty = true;
  updateLiveClocks();
  showNotice(`已填入推荐提前量 ${rec.toFixed(1)} ms 并勾选启用，点击「保存校准设置」生效。`);
});
$('btn-clock-save').addEventListener('click', async (e) => {
  const payload = await runClockAction('/api/clock/settings', 'PUT', {
    server_clock_enabled: $('cfg-clock-enabled').checked,
    scheduled_lead_ms: Number($('cfg-clock-lead').value) || 0,
  }, e.currentTarget);
  if (payload) {
    clockSettingsDirty = false;
    await refreshState();
  }
});

// Settings JSON config
$('config').addEventListener('input', () => {
  configDirty = true;
  $('config-dirty-tag').textContent = '有未保存修改';
});
$('format-config').addEventListener('click', () => {
  try {
    const parsed = JSON.parse($('config').value);
    $('config').value = JSON.stringify(parsed, null, 2);
    showNotice('JSON 格式化完成');
  } catch (_) {
    showNotice('配置 JSON 格式错误，无法格式化', true);
  }
});
$('save-config').addEventListener('click', async (e) => {
  let parsed;
  try {
    parsed = JSON.parse($('config').value);
  } catch (_) {
    showNotice('配置 JSON 格式错误', true);
    return;
  }
  const payload = await runRequest('/api/config', 'PUT', parsed, e.currentTarget);
  if (payload) {
    configDirty = false;
    $('config-dirty-tag').textContent = '已与服务端同步';
  }
});

/* ---------- Bootstrap ---------- */

try {
  const savedTheme = localStorage.getItem(THEME_KEY);
  applyTheme(savedTheme === 'dark' ? 'dark' : 'light');
  if (localStorage.getItem(SIDEBAR_KEY) === '1') $('sidebar').classList.add('collapsed');
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (tz) $('clock-local-tz').textContent = tz;

  const draft = JSON.parse(localStorage.getItem(DRAFT_KEY) || '{}');
  if (draft.url) $('eams-url').value = draft.url;
  if (draft.countUrl) $('eams-count-url').value = draft.countUrl;
  if (draft.search) $('catalog-search').value = draft.search;
  if (draft.auto) $('catalog-auto').checked = true;

  const snap = JSON.parse(localStorage.getItem(SNAP_KEY) || 'null');
  if (snap) renderState(snap, false);
} catch (_) {}

const initialHash = location.hash.replace(/^#/, '');
switchView(VALID_VIEWS.has(initialHash) ? initialHash : 'overview', false);
window.addEventListener('hashchange', () => {
  const next = location.hash.replace(/^#/, '');
  if (VALID_VIEWS.has(next)) switchView(next, false);
});

setInterval(updateCountdown, 1000);
setInterval(updateLiveClocks, 50);
startMetricsLoop();
fetchMetrics();
stateTick();
