const $ = (id) => document.getElementById(id);
const TOKEN_KEY = 'hnfnu-monitor-token';

/* ---------- 鉴权令牌引导（与主监控台共享 sessionStorage） ---------- */
const queryParams = new URLSearchParams(location.search);
const hashParams = new URLSearchParams(location.hash.replace(/^#/, ''));
const suppliedToken = hashParams.get('token') || queryParams.get('token') || '';
if (suppliedToken) {
  try { sessionStorage.setItem(TOKEN_KEY, suppliedToken); } catch (_) {}
  history.replaceState(null, '', location.pathname);
}
const token = (() => {
  try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch (_) { return ''; }
})();
const authHeaders = () => (token ? { 'X-HNFNU-Monitor-Token': token } : {});

const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

let state = null;
let settingsDirty = false;
let simTouched = false;

function notice(text, error = false) {
  $('notice').textContent = text || '操作完成';
  $('notice').classList.toggle('error', error);
}

function pad2(n) { return String(n).padStart(2, '0'); }
function pad3(n) { return String(n).padStart(3, '0'); }

function formatClockParts(ms) {
  const d = new Date(ms);
  return {
    hms: `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`,
    ms: `.${pad3(d.getMilliseconds())}`,
    date: `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`,
    full: `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}.${pad3(d.getMilliseconds())}`,
  };
}

function toLocalDateTimeInput(ms) {
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return '';
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
}

function formatOffset(ms) {
  const num = Number(ms || 0);
  const sign = num >= 0 ? '+' : '';
  return `${sign}${num.toFixed(1)} ms`;
}

function describeOffset(ms) {
  const num = Number(ms || 0);
  if (Math.abs(num) < 5) return '服务端与本机基本一致（差值 < 5 ms）';
  return num > 0
    ? `服务端比本机快 ${num.toFixed(1)} ms`
    : `服务端比本机慢 ${Math.abs(num).toFixed(1)} ms`;
}

const ALGO_LABELS = {
  interval_intersection: '区间交集收敛',
  interval_intersection_trimmed: '区间交集（已剔除高延迟样本）',
  median_midpoint: '中位数估算（样本区间未重叠）',
  none: '等待采样',
};

async function fetchJson(path, options = {}) {
  const response = await fetch(path, {
    cache: 'no-store',
    ...options,
    headers: { ...authHeaders(), ...(options.headers || {}) },
  });
  let payload = null;
  try { payload = await response.json(); } catch (_) {}
  if (!response.ok) throw Error(payload?.error || `请求失败（${response.status}）`);
  return payload;
}

async function runAction(path, method, body, trigger) {
  const button = trigger instanceof Element ? trigger.closest('button') : null;
  if (button) {
    button.classList.add('busy');
    button.setAttribute('aria-busy', 'true');
  }
  try {
    const payload = await fetchJson(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    render(payload);
    notice(payload.message || '操作完成');
    return payload;
  } catch (error) {
    notice(error.message, true);
    return null;
  } finally {
    if (button) {
      button.classList.remove('busy');
      button.removeAttribute('aria-busy');
    }
  }
}

function renderIntervalChart(clock) {
  const samples = clock.samples || [];
  if (!samples.length) {
    $('chart-summary').textContent = '尚未采集样本';
    $('interval-chart').innerHTML = '<div class="empty">点击上方「高精度校准（8次）」后，此处将可视化展示各次 HTTP Date 采样区间如何收敛。</div>';
    return;
  }

  const lows = samples.map((s) => s.offset_low_ms);
  const highs = samples.map((s) => s.offset_high_ms);
  let minX = Math.min(...lows);
  let maxX = Math.max(...highs);
  const span = Math.max(100, maxX - minX);
  minX -= span * 0.08;
  maxX += span * 0.08;

  const width = 680;
  const padL = 44;
  const padR = 24;
  const padT = 22;
  const rowH = 26;
  const padB = 34;
  const plotW = width - padL - padR;
  const height = padT + samples.length * rowH + padB;
  const scaleX = (val) => padL + ((val - minX) / (maxX - minX)) * plotW;

  const parts = [];
  for (let i = 0; i <= 4; i++) {
    const v = minX + ((maxX - minX) * i) / 4;
    const x = scaleX(v);
    parts.push(`<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${height - padB}" stroke="#e7eeea" stroke-width="1"/>`);
    parts.push(`<text x="${x.toFixed(1)}" y="${height - 12}" text-anchor="middle" fill="#64736d" font-size="11" font-family="Consolas,monospace">${v >= 0 ? '+' : ''}${Math.round(v)}ms</text>`);
  }

  if (minX <= 0 && maxX >= 0) {
    const zeroX = scaleX(0);
    parts.push(`<line x1="${zeroX.toFixed(1)}" y1="${padT}" x2="${zeroX.toFixed(1)}" y2="${height - padB}" stroke="#c8d4ce" stroke-width="1.2" stroke-dasharray="3 3"/>`);
  }

  if (clock.interval_low_ms != null && clock.interval_high_ms != null) {
    const x1 = scaleX(clock.interval_low_ms);
    const x2 = scaleX(clock.interval_high_ms);
    parts.push(`<rect x="${x1.toFixed(1)}" y="${padT}" width="${Math.max(2, x2 - x1).toFixed(1)}" height="${samples.length * rowH}" fill="rgba(22,91,69,0.16)" stroke="#165b45" stroke-width="1"/>`);
  }

  samples.forEach((s, idx) => {
    const y = padT + idx * rowH + rowH / 2;
    const x1 = scaleX(s.offset_low_ms);
    const x2 = scaleX(s.offset_high_ms);
    const xm = scaleX(s.midpoint_offset_ms);
    const fill = s.used ? '#9ec7b6' : '#d9e0dc';
    const stroke = s.used ? '#165b45' : '#9aa6a0';
    parts.push(`<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#64736d" font-size="11" font-family="Consolas,monospace">#${s.index}</text>`);
    parts.push(`<rect x="${x1.toFixed(1)}" y="${(y - 6).toFixed(1)}" width="${Math.max(3, x2 - x1).toFixed(1)}" height="12" rx="4" fill="${fill}" stroke="${stroke}" stroke-width="1"/>`);
    parts.push(`<circle cx="${xm.toFixed(1)}" cy="${y.toFixed(1)}" r="2.8" fill="${stroke}"/>`);
  });

  const estX = scaleX(clock.offset_ms);
  parts.push(`<line x1="${estX.toFixed(1)}" y1="${padT - 6}" x2="${estX.toFixed(1)}" y2="${height - padB + 4}" stroke="#d9a441" stroke-width="2.2" stroke-dasharray="5 3"/>`);
  parts.push(`<text x="${estX.toFixed(1)}" y="${padT - 9}" text-anchor="middle" fill="#a45c17" font-size="11" font-weight="700" font-family="Consolas,monospace">${formatOffset(clock.offset_ms)}</text>`);

  $('interval-chart').innerHTML = `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="偏移收敛区间图">${parts.join('')}</svg>`;
  $('chart-summary').textContent = clock.interval_low_ms != null
    ? `收敛交集：[${formatOffset(clock.interval_low_ms)}, ${formatOffset(clock.interval_high_ms)}]${clock.second_boundary_crossed ? ' · 已跨秒跳变' : ' · 未跨秒，建议增加采样或间隔'}`
    : `中位数估算：${formatOffset(clock.offset_ms)}`;
}

function renderSamples(clock) {
  const samples = clock.samples || [];
  $('sample-summary').textContent = `${samples.length} 条记录（采纳 ${clock.used_count || 0} 条）`;
  if (!samples.length) {
    $('samples-body').innerHTML = '<tr><td colspan="7" class="empty">暂无采样数据</td></tr>';
    return;
  }
  $('samples-body').innerHTML = samples.map((s) => `
    <tr>
      <td><strong>#${esc(s.index)}</strong></td>
      <td>${esc(s.method)} <span class="pill muted">${esc(s.status_code)}</span></td>
      <td>${esc(s.server_date_header)}</td>
      <td>${Number(s.rtt_ms).toFixed(1)} ms</td>
      <td>[${formatOffset(s.offset_low_ms)}, ${formatOffset(s.offset_high_ms)}]</td>
      <td>${formatOffset(s.midpoint_offset_ms)}</td>
      <td><span class="pill ${s.used ? 'ok' : 'drop'}">${s.used ? '已采纳' : '高延迟剔除'}</span></td>
    </tr>
  `).join('');
}

function renderTargets(targets, selectedUrl) {
  const select = $('probe-target');
  const current = select.value;
  const sig = targets.map((t) => `${t.id}:${t.url}`).join('|');
  if (select.dataset.sig !== sig) {
    select.dataset.sig = sig;
    select.innerHTML = targets.map((t) => `<option value="${esc(t.url)}">${esc(t.label)}</option>`).join('');
    if (selectedUrl && targets.some((t) => t.url === selectedUrl)) {
      select.value = selectedUrl;
    } else if (current && targets.some((t) => t.url === current)) {
      select.value = current;
    }
  }
}

function render(s) {
  state = s;
  const clock = s.clock || {};

  $('connection').textContent = s.session_ready ? '本地服务已连接 · EAMS 会话就绪' : '本地服务已连接（免登录可校准）';
  $('connection').classList.add('online');

  const calibrated = Boolean(clock.calibrated);
  const activeMs = Number(clock.active_offset_ms || 0);

  $('server-tag').textContent = calibrated
    ? (clock.second_boundary_crossed ? `已校准 · ±${Number(clock.uncertainty_ms).toFixed(1)} ms` : '已采样 · 建议跨秒复测')
    : (clock.passive_sample_count ? `被动采样 (${clock.passive_sample_count}次)` : '未校准');
  $('offset-badge').textContent = `偏差 ${formatOffset(activeMs)}`;
  $('updated-at').textContent = clock.updated_at
    ? `上次校准：${new Date(clock.updated_at).toLocaleString('zh-CN', { hour12: false })}`
    : '上次校准：尚未执行';

  $('m-offset').textContent = calibrated || clock.passive_sample_count ? formatOffset(activeMs) : '未校准';
  $('m-offset-desc').textContent = calibrated || clock.passive_sample_count ? describeOffset(activeMs) : '点击上方按钮探测 EAMS 时间';
  $('m-uncertainty').textContent = clock.uncertainty_ms != null ? `±${Number(clock.uncertainty_ms).toFixed(1)} ms` : '-';
  $('m-algo').textContent = ALGO_LABELS[clock.algorithm] || clock.algorithm || '等待采样';
  $('m-rtt').textContent = clock.rtt_median_ms != null ? `${Number(clock.rtt_median_ms).toFixed(1)} ms` : '-';
  $('m-rtt-range').textContent = clock.rtt_min_ms != null
    ? `最小 ${Number(clock.rtt_min_ms).toFixed(1)} ms · 最大 ${Number(clock.rtt_max_ms).toFixed(1)} ms`
    : '最小 / 最大：-';

  $('m-enabled').textContent = s.server_clock_enabled ? '已启用' : '未启用';
  $('m-lead').textContent = `提前触发量：${Number(s.scheduled_lead_ms || 0).toFixed(1)} ms`;

  const recLead = Number(clock.recommended_lead_ms || 0);
  $('btn-apply-rec').disabled = !calibrated;
  $('rec-hint').textContent = calibrated
    ? `实测推荐值：${recLead.toFixed(1)} ms（基于最低/中位 RTT 的一半估算单程传输延迟）`
    : '完成校准后将自动按 RTT/2 计算单程网络耗时推荐值';

  if (!settingsDirty) {
    $('cfg-enabled').checked = Boolean(s.server_clock_enabled);
    $('cfg-lead').value = Number(s.scheduled_lead_ms || 0);
  }

  renderTargets(s.targets || [], clock.target_url);
  renderIntervalChart(clock);
  renderSamples(clock);

  if (!simTouched) {
    if (s.scheduled_start_at) {
      $('sim-target').value = toLocalDateTimeInput(new Date(s.scheduled_start_at).getTime());
      $('sim-source').textContent = '已同步当前定时蹲课';
    } else if (!$('sim-target').value) {
      const now = Date.now();
      const next = Math.ceil((now + 60000) / 300000) * 300000;
      $('sim-target').value = toLocalDateTimeInput(next);
      $('sim-source').textContent = '试算模式';
    }
  }
  updateClocks();
}

function updateClocks() {
  if (document.hidden) return;
  const now = Date.now();
  const offsetMs = Number(state?.clock?.active_offset_ms || 0);
  const localParts = formatClockParts(now);
  const serverParts = formatClockParts(now + offsetMs);

  $('local-clock-hms').textContent = localParts.hms;
  $('local-clock-ms').textContent = localParts.ms;
  $('local-date').textContent = localParts.date;
  $('server-clock-hms').textContent = serverParts.hms;
  $('server-clock-ms').textContent = serverParts.ms;
  $('server-date').textContent = serverParts.date;

  const simVal = $('sim-target').value;
  if (!simVal) return;
  const targetMs = new Date(simVal).getTime();
  if (Number.isNaN(targetMs)) return;

  const useClock = $('cfg-enabled').checked;
  const leadMs = Math.max(0, Number($('cfg-lead').value) || 0);
  const appliedOffsetMs = useClock ? offsetMs : 0;
  const fireLocalMs = targetMs - appliedOffsetMs - leadMs;
  const serverRemainingMs = targetMs - (now + offsetMs);

  if (serverRemainingMs > 0) {
    const totalSec = Math.floor(serverRemainingMs / 1000);
    const hrs = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    const tenths = Math.floor((serverRemainingMs % 1000) / 100);
    $('sim-countdown').textContent = hrs > 0
      ? `${pad2(hrs)}:${pad2(mins)}:${pad2(secs)}.${tenths}`
      : `${pad2(mins)}:${pad2(secs)}.${tenths}`;
  } else {
    $('sim-countdown').textContent = '已过目标时间';
  }

  $('sim-fire-at').textContent = formatClockParts(fireLocalMs).full;
  const totalShift = fireLocalMs - targetMs;
  $('sim-delta').textContent = `${totalShift >= 0 ? '+' : ''}${totalShift.toFixed(1)} ms`;
  $('sim-formula').textContent = useClock
    ? `目标时间 − (${formatOffset(offsetMs)}) − ${leadMs.toFixed(1)}ms`
    : `未启用偏差校准（仅提前 ${leadMs.toFixed(1)}ms）`;
}

/* ---------- 事件绑定 ---------- */
$('btn-quick').onclick = (e) => runAction('/api/clock/calibrate', 'POST', {
  url: $('probe-target').value,
  samples: 1,
  spacing_ms: 200,
}, e.currentTarget);

$('btn-calibrate').onclick = (e) => runAction('/api/clock/calibrate', 'POST', {
  url: $('probe-target').value,
  samples: 8,
  spacing_ms: 220,
}, e.currentTarget);

$('btn-run-custom').onclick = (e) => runAction('/api/clock/calibrate', 'POST', {
  url: $('probe-target').value,
  samples: Number($('probe-samples').value) || 8,
  spacing_ms: Number($('probe-spacing').value) || 220,
}, e.currentTarget);

$('btn-clear').onclick = (e) => runAction('/api/clock/clear', 'POST', null, e.currentTarget);

$('cfg-enabled').onchange = () => { settingsDirty = true; updateClocks(); };
$('cfg-lead').oninput = () => { settingsDirty = true; updateClocks(); };
$('sim-target').oninput = () => { simTouched = true; $('sim-source').textContent = '自定义试算'; updateClocks(); };

$('btn-apply-rec').onclick = () => {
  const rec = Number(state?.clock?.recommended_lead_ms || 0);
  $('cfg-lead').value = rec;
  $('cfg-enabled').checked = true;
  settingsDirty = true;
  updateClocks();
  notice(`已填入推荐提前量 ${rec.toFixed(1)} ms 并勾选启用，点击「保存校准设置」生效。`);
};

$('btn-save-settings').onclick = async (e) => {
  const payload = await runAction('/api/clock/settings', 'PUT', {
    server_clock_enabled: $('cfg-enabled').checked,
    scheduled_lead_ms: Number($('cfg-lead').value) || 0,
  }, e.currentTarget);
  if (payload) settingsDirty = false;
};

/* ---------- 启动 ---------- */
try {
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (tz) $('local-tz').textContent = tz;
} catch (_) {}

async function init() {
  try {
    const payload = await fetchJson('/api/clock/state');
    render(payload);
    notice(payload.clock?.calibrated ? '已加载当前服务端时钟校准结果。' : '就绪：可直接点击「高精度校准（8次）」探测 EAMS 服务器时间。');
  } catch (error) {
    $('connection').textContent = '无法连接本地服务';
    $('connection').classList.remove('online');
    notice(error.message, true);
  }
}

setInterval(updateClocks, 50);
init();
