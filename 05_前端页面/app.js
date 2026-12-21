/* =========================================================================
 * AI 电商平台 · 前端演示脚本（原生 JS，无构建、无第三方库）
 * 对接后端 FastAPI 接口：
 *   GET  /health
 *   GET  /api/products            列表（category / min_price / max_price / keyword / page / page_size）
 *   GET  /api/cart?user_id=       购物车
 *   POST /api/cart/add            加购
 *   DEL  /api/cart/{pid}?user_id= 移除
 *   POST /api/orders              下单（user_id / product_id / quantity / request_id 幂等键）
 *   POST /api/orders/{no}/pay     支付
 *   POST /api/orders/{no}/cancel  取消
 *   GET  /api/orders?user_id=     订单列表
 *   GET  /api/scan/status         扫描任务（超时取消订单）运行状态
 *   POST /api/agent/chat          智能导购
 *   GET  /api/auth/session        鉴权是否开启 / 我是否已登录
 *   POST /api/auth/demo-login     换取 HttpOnly 会话 Cookie（身份由服务端签名）
 * ========================================================================= */

const state = {
  userId: 1,
  page: 1,
  pageSize: 24,
  total: 0,
  keyword: '',
  category: '',
  minPrice: '',
  maxPrice: '',
  categories: [],
  lastOrderNo: null,
  // 弹层正在展示的那张订单（含 expire_time）：页面切回前台时据此恢复弹层倒计时
  lastOrder: null,
  // 本页面内被用户主动取消过的订单号：仅用来区分「人工取消 / 超时自动取消」
};

const $ = (id) => document.getElementById(id);

/* ---------------- 服务器时间基准 ----------------
 * 倒计时的截止时刻只认后端返回的 expire_time，本地时钟只用来算「现在还剩多少」。
 * 因此必须先把本地时钟对齐到服务器：优先用 /api/scan/status 的 generated_at
 * （epoch 秒，毫秒级），其次用响应头 Date（秒级），都拿不到才退回本地时钟，
 * 并在界面上如实标注「未校准」。
 */
const clock = {
  offsetMs: 0,
  priority: 0,          // 0=本地未校准 1=HTTP Date 2=接口时间戳
  source: 'local',
  apply(serverMs, clientMs, source, priority) {
    if (!isFinite(serverMs) || !isFinite(clientMs)) return;
    if (priority < this.priority) return;
    this.offsetMs = serverMs - clientMs;
    this.priority = priority;
    this.source = source;
  },
  now() { return Date.now() + this.offsetMs; },
  calibrated() { return this.priority > 0; },
};

/* 后端 datetime 无时区，序列化后形如 2026-12-10T12:34:56（毫秒可有可无）。
 * 无时区 ISO 使用响应头中的服务端偏移。
 * 带 Z / ±hh:mm 的也一并支持。解析失败返回 null，不伪造时间。 */
let serverTimezone = '';
let userEpoch = 0;
let switching = false;
let cartVersion = 0, ordersVersion = 0;

function parseServerTime(value) {
  if (!value) return null;
  let s = String(value).trim();
  if (s.includes(' ') && !s.includes('T')) s = s.replace(' ', 'T');
  if (serverTimezone && /T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(s)) s += serverTimezone;
  const ms = Date.parse(s);
  return isNaN(ms) ? null : ms;
}

function pad2(n) { return n < 10 ? '0' + n : String(n); }

/* 毫秒 → 倒计时文本：28:31；超过 1 小时用 1:02:03 */
function fmtRemain(ms) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return h > 0 ? `${h}:${pad2(m)}:${pad2(s)}` : `${pad2(m)}:${pad2(s)}`;
}

/* 绝对时间展示（用服务器时间换算保持一致，不受本机时区偏移干扰）*/
function fmtServerClock(value) {
  const ms = parseServerTime(value);
  if (ms == null) return '—';
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} `
    + `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

/* 取消原因以服务端记录为准。 */
function orderStatusInfo(order) {
  const raw = String((order && order.status) || '').toLowerCase();

  if (raw === 'pending') {
    return { key: 'pending', text: '待支付', cls: 'PENDING', reason: '' };
  }
  if (raw === 'paid') {
    return { key: 'paid', text: '已支付', cls: 'PAID', reason: '' };
  }
  if (raw === 'completed') {
    return { key: 'completed', text: '已完成', cls: 'PAID', reason: '' };
  }
  if (raw === 'cancelled') {
    const reason = order.cancel_reason;
    const who = { user_cancelled: '本人', timeout_unpaid: '超时', manual_by_admin: '后台' }[reason];
    return { key: 'cancelled', text: who ? '已取消（' + who + '）' : '已取消',
      cls: reason === 'timeout_unpaid' ? 'CANCELLED timeout' : 'CANCELLED manual',
      reason: who ? '订单已取消，库存已回补' : '' };
  }
  if (raw === 'timeout') {
    return {
      key: 'timeout', text: '已超时', cls: 'TIMEOUT',
      reason: '超过支付截止时间未支付',
    };
  }
  return {
    key: 'unknown', cls: 'UNKNOWN',
    text: raw ? raw.toUpperCase() : '未知',
    reason: raw ? '后端返回了本页面未识别的状态枚举，原值见左侧' : '后端未返回状态字段',
  };
}

/* ---------------- 鉴权会话（BFF-lite 的浏览器侧） ----------------
 * 后端开启鉴权后，浏览器**不持有**任何密钥：JS 里放 AUTH_SECRET 等于公开它。
 * 身份由服务端下发的 HttpOnly Cookie 承载，JS 读不到也改不了；
 * 前端只负责「告诉服务端我想以哪个 user_id 身份进入」，由 /api/auth/demo-login 发牌。
 *
 * 之所以还要切换登录：页面顶部的用户选择器允许演示多个身份，
 * 而 Cookie 里只能有一个身份——切人就等于换登录态，必须先换牌再发请求。
 */
const auth = {
  enabled: false,        // 服务端是否开启鉴权（由 /api/auth/session 告知）
  demoLoginEnabled: false,
  cookieUserId: null,    // 当前 Cookie 里实际的身份
  inflight: null,        // 同一个身份的并发登录请求合并成一次
};

async function authReadSession() {
  const resp = await fetch('/api/auth/session', { credentials: 'include' });
  if (!resp.ok) throw new Error('HTTP ' + resp.status);
  return (await resp.json()).data;
}

async function authDemoLogin(userId) {
  const resp = await fetch('/api/auth/demo-login', {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ user_id: Number(userId) }),
  });
  let body = null;
  try { body = await resp.json(); } catch (e) { body = null; }
  if (!resp.ok) {
    const detail = (body && (body.detail || body.message)) || ('HTTP ' + resp.status);
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return body && body.data;
}

/* 确保「当前 Cookie 身份」等于想用的 userId。
 * 已经一致就直接返回，不发请求——首屏与切页会反复调它，不能每次都打服务端。 */
async function authEnsure(userId) {
  if (!auth.enabled) return;
  const uid = Number(userId);
  if (auth.cookieUserId === uid) return;
  if (auth.inflight && auth.inflight.uid === uid) return auth.inflight.promise;

  const promise = (async () => {
    // 先看是不是已经登录成这个身份了（刷新页面后 Cookie 还在，不必重复发牌）
    const s = await authReadSession();
    if (s.logged_in && Number(s.user_id) === uid) {
      auth.cookieUserId = uid;
      return;
    }
    if (!s.demo_login_enabled) throw new Error('服务端未开启演示登录，无法建立会话');
    await authDemoLogin(uid);
    auth.cookieUserId = uid;
  })();

  auth.inflight = { uid, promise };
  try {
    await promise;
  } finally {
    if (auth.inflight && auth.inflight.promise === promise) auth.inflight = null;
  }
}

/* 首屏探测：服务端开没开鉴权、我是不是已经有身份。
 * 探测失败一律当作「未开启」——不能让一个鉴权探测把整个页面卡死。 */
async function authBootstrap() {
  let session = null;
  try {
    session = await authReadSession();
  } catch (e) {
    auth.enabled = false;
    return;
  }
  auth.enabled = !!session.auth_enabled;
  auth.demoLoginEnabled = !!session.demo_login_enabled;
  auth.cookieUserId = session.logged_in ? Number(session.user_id) : null;

  if (!auth.enabled) return;

  const select = $('userSelect');
  if (Array.from(select.options).some(opt => Number(opt.value) === auth.cookieUserId)) {
    select.value = String(auth.cookieUserId);
  }
  const wanted = Number(select.value) || state.userId;
  state.userId = wanted;
  try {
    await authEnsure(wanted);
  } catch (e) {
    // 如实提示，不假装登录成功——之后每个接口都会 401，界面上必须说清楚原因
    toast('登录失败：' + e.message);
  }
}

/* ---------------- 通用请求封装 ---------------- */
async function api(path, options = {}, retried = false) {
  const requestEpoch = userEpoch;
  const t0 = performance.now();
  const resp = await fetch(path, {
    // 身份靠 HttpOnly Cookie 带过去；没有这行，开启鉴权后所有接口都是 401
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const ms = Math.round(performance.now() - t0);
  // 响应头 Date 是服务器出响应的时间：秒级精度，仅作为时间基准的兜底来源
  try {
    serverTimezone = resp.headers.get('X-Server-Utc-Offset') || serverTimezone;
    const dateHeader = resp.headers.get('date');
    const serverMs = dateHeader ? Date.parse(dateHeader) : NaN;
    if (isFinite(serverMs)) clock.apply(serverMs, Date.now() - ms / 2, 'http-date', 1);
  } catch (e) { /* 跨域未暴露该响应头时读不到，忽略 */ }
  const pill = $('pill-latency');
  if (pill) pill.textContent = `上次请求 ${ms} ms`;

  let body = null;
  const text = await resp.text();
  try { body = text ? JSON.parse(text) : null; } catch (e) { body = text; }

  if (!resp.ok) {
    // 401 只重试一次：多半是 Cookie 过期或身份被切走了，补一次登录即可恢复。
    // 重试再失败就如实报错，绝不无限重试掩盖问题。
    if (requestEpoch === userEpoch && !switching && resp.status === 401 && !retried && auth.enabled && !path.startsWith('/api/auth/')) {
      try {
        auth.cookieUserId = null;          // 强制走一次真实登录，不信任本地缓存
        await authEnsure(state.userId);
        return api(path, options, true);
      } catch (e) { /* 登录也失败，落到下面统一抛错 */ }
    }
    const detail = (body && (body.detail || body.message)) || `HTTP ${resp.status}`;
    const err = new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
    err.status = resp.status;
    throw err;
  }
  return body;
}

/* ---------------- 提示 ---------------- */
function toast(msg, type = '') {
  const wrap = $('toastWrap');
  const el = document.createElement('div');
  el.className = 'toast ' + type;
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity .25s';
    setTimeout(() => el.remove(), 260);
  }, 2600);
}

function money(v) {
  const n = Number(v);
  return '￥' + (isNaN(n) ? '0.00' : n.toFixed(2));
}

function uuid() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/* ---------------- 健康状态 ---------------- */
async function loadHealth() {
  if (document.hidden) return;   // 后台标签页不发请求，回到前台由 visibilitychange 补一次
  try {
    const res = await api('/health');
    const d = (res && res.data) || {};
    const db = $('pill-db');
    const cache = $('pill-cache');
    const llm = $('pill-llm');

    db.textContent = `数据库：${d.database === 'ok' ? '正常' : d.database || '未知'}`;
    db.className = 'pill ' + (d.database === 'ok' ? 'ok' : 'err');

    const degraded = String(d.cache_mode || '').includes('降级');
    cache.textContent = `缓存：${d.cache_mode || '未知'}`;
    cache.className = 'pill ' + (degraded ? 'warn' : 'ok');

    llm.textContent = d.llm_key_configured ? '大模型：已配置' : '大模型：未配置（离线规则模式）';
    llm.className = 'pill ' + (d.llm_key_configured ? 'ok' : 'warn');
  } catch (e) {
    $('pill-db').textContent = '健康检查失败：' + e.message;
    $('pill-db').className = 'pill err';
  }
}

/* ---------------- 异步任务（超时取消订单）可观测 ----------------
 * 数据源：GET /api/scan/status —— tasks/scan_status.collect_scan_status 的原样输出，
 * 后端已把「读不到」与「没在跑」分开表述（degraded / state=unknown），前端不替它改写。
 *
 * 展示原则：一行摘要给结论，详情折叠给证据。
 * 结论分六档，互斥且按可信度降序判定：疑似卡死 > 降级不可信 > 运行中 > 上一轮异常 > 正常 > 无记录；
 * 接口本身不可达时单独一档（红），不会静默隐藏，也不会拿旧数据冒充当前状态。
 *
 * 轮询用 setTimeout 链而不是 setInterval：运行中 4 秒一次便于盯进度，静止时 30 秒，
 * 不可达退避到 15 秒；页面隐藏或卸载时整条链清空，回到前台重新拉起。
 */
const SCAN_STATE_TEXT = {
  unknown: '未知',
  running: '运行中',
  stalled: '疑似卡死',
  finished: '已收工',
};

/* 后端 degraded_reasons 是「代码:参数」形式，这里逐条译成人话，避免界面上只剩一个红点 */
const SCAN_REASON_TEXT = {
  state_file_missing: '状态文件不存在，读不到任何运行记录',
  state_file_corrupted: '状态文件损坏，内容不是合法 JSON',
  state_file_unreadable: '状态文件无权限读取',
  state_file_without_state: '状态文件缺少 state 字段，无法判断是否在跑',
  marker_lock_degraded: '上一轮在 Redis 不可用时运行，当时只有进程内锁，跨进程互斥不成立',
  heartbeat_stale_while_lock_held: '运行标记说在跑、心跳已停滞，锁却仍被持有，疑似卡在数据库调用里',
  lock_free_but_marker_running: '锁已空闲，运行标记仍是 running，两者必有一方过时',
  marker_lock_inconsistent: '锁状态与运行标记互相矛盾',
  lock_not_shared: '互斥锁只在单进程内有效，跨进程互斥此刻不成立',
  lock_error: '读取锁状态失败',
  status_collection_failed: '后端读取状态本身失败',
};

function scanReasonText(code) {
  const raw = String(code == null ? '' : code);
  const idx = raw.indexOf(':');
  const key = idx >= 0 ? raw.slice(0, idx) : raw;
  const arg = idx >= 0 ? raw.slice(idx + 1) : '';
  const base = SCAN_REASON_TEXT[key];
  if (!base) return raw || '未知原因';
  if (!arg) return base;
  if (key === 'lock_not_shared') return `${base}（当前后端 ${arg}）`;
  return `${base}：${arg}`;
}

function fmtAgo(ms) {
  const s = Math.max(0, Math.round(Number(ms) / 1000));
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} 分钟`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} 小时`;
  return `${Math.floor(h / 24)} 天`;
}

function scanKv(label, value, bad) {
  const v = (value === null || value === undefined || value === '') ? '—' : value;
  return `<div class="kv${bad ? ' bad' : ''}"><span>${esc(label)}</span><span>${esc(v)}</span></div>`;
}

function classifyScan(d) {
  const reasons = Array.isArray(d.degraded_reasons) ? d.degraded_reasons : [];
  const onlyMissing = reasons.length === 1 && reasons[0] === 'state_file_missing';

  const runLine = d.running === true
    ? `正在取消超时订单${d.current_order_no ? '：' + d.current_order_no : ''}，`
      + `已处理 ${Number(d.processed || 0)} / 跳过 ${Number(d.skipped || 0)} / 失败 ${Number(d.error_count || 0)}`
    : '';

  // 1) 卡死：标记还在跑、心跳没了，且锁还被人续着——这是最该被看见的一种状态
  if (d.stalled) {
    const age = d.heartbeat_age_seconds == null ? '未知' : fmtAgo(d.heartbeat_age_seconds * 1000);
    const limit = d.stale_after_seconds == null ? '未知' : `${d.stale_after_seconds} 秒`;
    return {
      level: 'warn', label: '疑似卡死',
      summary: `运行标记停在 running，心跳已停滞 ${age}（阈值 ${limit}）`
        + `${d.lock && d.lock.held === true ? '，锁却仍被持有' : ''}：上一轮大概率卡在数据库调用里，`
        + '超时订单不会继续被取消，需要人工确认。',
    };
  }

  // 2) 降级：数据本身不可信，先说原因再说现象
  if (reasons.length && !onlyMissing) {
    const why = reasons.slice(0, 3).map(scanReasonText).join('；');
    const more = reasons.length > 3 ? ` 等 ${reasons.length} 项` : '';
    return {
      level: 'warn', label: '降级 · 不可信',
      summary: `${runLine ? runLine + '；但' : ''}状态不可信：${why}${more}。`,
    };
  }

  // 3) 正在跑
  if (d.running === true) {
    return {
      level: 'running', label: '运行中',
      summary: runLine
        + (d.heartbeat_age_seconds == null ? '' : `，心跳 ${fmtAgo(d.heartbeat_age_seconds * 1000)}前`)
        + '。',
    };
  }

  // 4) 上一轮跑完了，但结果不干净
  const errCount = Number(d.error_count || 0);
  if (errCount > 0 || d.abort_reason || d.last_error || d.inconsistent) {
    const bits = [];
    if (d.abort_reason) bits.push(`中止原因 ${d.abort_reason}`);
    if (errCount > 0) bits.push(`失败 ${errCount} 单`);
    if (d.last_error) bits.push(`最近错误 ${String(d.last_error).slice(0, 80)}`);
    if (d.inconsistent) bits.push('锁与运行标记不一致');
    return {
      level: 'warn', label: '上一轮异常',
      summary: `上一轮${d.finished_at_iso ? ' ' + d.finished_at_iso + ' ' : ''}结束：${bits.join('；')}。`,
    };
  }

  // 5) 一切正常
  if (d.state === 'finished') {
    return {
      level: 'ok', label: '正常',
      summary: `上一轮${d.finished_at_iso ? ' ' + d.finished_at_iso + ' ' : ''}结束`
        + (d.duration_seconds == null ? '' : `，用时 ${Number(d.duration_seconds).toFixed(1)} 秒`)
        + `：处理 ${Number(d.processed || 0)} / 跳过 ${Number(d.skipped || 0)} / 失败 0。`,
    };
  }

  // 6) 从没读到过运行记录
  return {
    level: 'idle', label: '无记录',
    summary: onlyMissing
      ? '状态文件不存在，尚未读到任何运行记录：任务可能还没跑过，或状态目录被清理过。此刻无法确认它是否在按时执行。'
      : `状态为「${SCAN_STATE_TEXT[d.state] || '未知'}」，没有可用的运行记录，无法判断上一轮是否执行。`,
  };
}

const scanView = {
  timerId: null,
  lastOkAt: null,
  lastLabel: '',
  failCount: 0,

  stop() {
    if (this.timerId) { clearTimeout(this.timerId); this.timerId = null; }
  },

  schedule(delay) {
    this.stop();
    if (document.hidden) return;
    this.timerId = setTimeout(() => { this.timerId = null; loadScanStatus(); }, delay);
  },

  badge(level, text) {
    const el = $('scanBadge');
    if (!el) return;
    el.className = 'scan-badge ' + level;
    el.textContent = text;
  },

  summary(html, cls) {
    const el = $('scanSummary');
    if (!el) return;
    el.className = 'scansum' + (cls ? ' ' + cls : '');
    el.innerHTML = html;
  },

  detail(rows, reasons) {
    const box = $('scanDetail');
    if (!box) return;
    const list = (reasons || []).length
      ? `<ul class="reasons">${reasons.map((r) => `<li>${esc(r)}</li>`).join('')}</ul>`
      : '';
    box.innerHTML = rows.join('') + list;
  },
};

async function loadScanStatus(manual) {
  const btn = $('btnScanRefresh');
  if (manual && btn) btn.disabled = true;
  let delay = 30000;
  try {
    const res = await api('/api/scan/status');
    const d = (res && res.data) || null;
    if (!d) throw new Error('接口未返回 data');

    scanView.failCount = 0;
    scanView.lastOkAt = Date.now();

    // generated_at 是服务器采集状态的 epoch 秒：比 HTTP Date 精确，作为校准的最高优先级
    const genMs = Number(d.generated_at) * 1000;
    if (isFinite(genMs) && genMs > 0) clock.apply(genMs, Date.now(), 'scan-status', 2);

    const cls = classifyScan(d);
    scanView.lastLabel = cls.label;
    scanView.badge(cls.level, cls.label);
    scanView.summary(esc(cls.summary), '');
    renderScanDetail(d, cls);

    delay = cls.level === 'running' ? 4000 : 30000;
  } catch (e) {
    scanView.failCount += 1;
    scanView.badge('err', '接口不可达');
    const tail = scanView.lastOkAt
      ? `上次成功读取在 ${fmtAgo(Date.now() - scanView.lastOkAt)}前，当时为「${scanView.lastLabel}」`
      : '本次会话尚未成功读取过状态';
    scanView.summary(
      `状态接口不可达：${esc(e.message)}。${esc(tail)}，此刻无法确认超时取消任务是否在跑。`,
      'errline'
    );
    scanView.detail([
      scanKv('接口', '/api/scan/status'),
      scanKv('错误', e.message, true),
      scanKv('连续失败', `${scanView.failCount} 次`, scanView.failCount >= 3),
    ], []);
    delay = 15000;
  } finally {
    if (btn) btn.disabled = false;
    scanView.schedule(delay);
  }
}

function renderScanDetail(d, cls) {
  const lock = d.lock || {};
  const sf = d.state_file || {};
  const ev = d.evidence || {};
  const rows = [];

  rows.push(scanKv('任务', d.task));
  rows.push(scanKv('状态判定', `${SCAN_STATE_TEXT[d.state] || '未知'}（${d.state || '—'}）`));
  rows.push(scanKv('读取时间', d.generated_at_iso));
  if (d.run_id) rows.push(scanKv('最近一轮', d.run_id));
  if (d.pid != null || d.hostname) {
    rows.push(scanKv('执行进程', `${d.pid == null ? '—' : d.pid} @ ${d.hostname || '—'}`));
  }
  if (d.stage) rows.push(scanKv('阶段', d.stage));
  if (d.current_order_no) rows.push(scanKv('当前订单', d.current_order_no));
  rows.push(scanKv(
    '心跳',
    d.heartbeat_at_iso && d.heartbeat_age_seconds != null
      ? `${d.heartbeat_at_iso}（${fmtAgo(d.heartbeat_age_seconds * 1000)}前）`
      : d.heartbeat_at_iso,
    !!d.stalled
  ));
  rows.push(scanKv('本轮开始', d.started_at_iso));
  rows.push(scanKv(
    '上一轮结束',
    d.finished_at_iso && d.duration_seconds != null
      ? `${d.finished_at_iso} · 用时 ${Number(d.duration_seconds).toFixed(1)} 秒`
      : d.finished_at_iso
  ));
  rows.push(scanKv(
    '处理 / 跳过 / 失败',
    `${Number(d.processed || 0)} / ${Number(d.skipped || 0)} / ${Number(d.error_count || 0)}`,
    Number(d.error_count || 0) > 0
  ));
  if (d.budget_seconds != null) {
    rows.push(scanKv(
      '时间预算',
      `${d.budget_seconds} 秒${d.last_budget_exceeded_at ? ' · 上次超预算 ' + d.last_budget_exceeded_at : ''}`,
      !!d.last_budget_exceeded_at
    ));
  }
  if (d.abort_reason) rows.push(scanKv('中止原因', d.abort_reason, true));
  if (d.last_error) rows.push(scanKv('最近错误', d.last_error, true));
  if (d.last_stalled_at) rows.push(scanKv('上次判卡死', d.last_stalled_at, true));
  if (d.last_lock_lost_at) rows.push(scanKv('上次锁丢失', d.last_lock_lost_at, true));

  rows.push(scanKv(
    '互斥锁',
    `${d.lock_name || '—'} · ${lock.backend || '未知后端'} · ${lock.scope || '未知范围'} · `
      + `${lock.held === true ? '持有中' : lock.held === false ? '空闲' : '未知'}`
      + `${lock.ttl_seconds == null ? '' : ' · TTL ' + lock.ttl_seconds + ' 秒'}`,
    lock.degraded === true || d.lock_degraded === true
  ));
  rows.push(scanKv(
    '状态文件',
    sf.path ? `${sf.path}（${sf.status || '未知'}${sf.error ? ' · ' + sf.error : ''}）` : (sf.error || null),
    !!sf.error || (sf.status && sf.status !== 'ok')
  ));
  if (ev.path) {
    const last = ev.last_event && ev.last_event.event
      ? ` · 最近事件 ${ev.last_event.event}${ev.last_event_at_iso ? ' @ ' + ev.last_event_at_iso : ''}`
      : '';
    rows.push(scanKv('证据文件', `${ev.path}（读 ${Number(ev.events_read || 0)} 条${last}）`, !!ev.error));
  }

  const reasons = (Array.isArray(d.degraded_reasons) ? d.degraded_reasons : []).map(scanReasonText);
  scanView.detail(rows, reasons);
}

/* ---------------- 商品列表 ---------------- */
async function loadCategories() {
  try {
    const res = await api('/api/products?page=1&page_size=100');
    const set = new Set((res.items || []).map((p) => p.category).filter(Boolean));
    state.categories = Array.from(set);
    renderChips();
  } catch (e) { /* 类目拉不到不影响主流程 */ }
}

function renderChips() {
  const box = $('categoryChips');
  const all = ['全部', ...state.categories];
  box.innerHTML = all
    .map((c) => {
      const val = c === '全部' ? '' : c;
      const active = state.category === val ? ' active' : '';
      return `<button class="chip${active}" data-cat="${esc(val)}">${esc(c)}</button>`;
    })
    .join('');
  box.querySelectorAll('.chip').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.category = btn.dataset.cat;
      state.page = 1;
      renderChips();
      loadProducts();
    });
  });
}

async function loadProducts() {
  const grid = $('goodsGrid');
  grid.innerHTML = '<p class="muted">加载中…</p>';
  const p = new URLSearchParams();
  p.set('page', state.page);
  p.set('page_size', state.pageSize);
  if (state.keyword) p.set('keyword', state.keyword);
  if (state.category) p.set('category', state.category);
  if (state.minPrice !== '') p.set('min_price', state.minPrice);
  if (state.maxPrice !== '') p.set('max_price', state.maxPrice);

  try {
    const res = await api('/api/products?' + p.toString());
    state.total = res.total || 0;
    $('goodsTotal').textContent = `共 ${state.total} 件商品`;
    const items = res.items || [];
    if (!items.length) {
      grid.innerHTML = '<p class="muted">没有符合条件的商品</p>';
    } else {
      grid.innerHTML = items.map(renderCard).join('');
      updateOrderButtons();
      grid.querySelectorAll('[data-act]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const id = Number(btn.dataset.id);
          if (btn.dataset.act === 'cart') addToCart(id);
          else createOrder(id, 1);
        });
      });
    }
    const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
    $('pageInfo').textContent = `第 ${state.page} / ${totalPages} 页`;
    $('btnPrev').disabled = state.page <= 1;
    $('btnNext').disabled = state.page >= totalPages;
  } catch (e) {
    grid.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`;
  }
}

/* 商品图：后端不返回图片字段，按商品 id 映射到 assets/products 下的本地商品插画（PNG）；
   未命中映射或图片加载失败时自动回退为品牌/类目首字占位，不出现破图。 */
const PRODUCT_MEDIA_BASE = './assets/products/';
const PRODUCT_MEDIA = {
  1: 'tws', 2: 'tws', 3: 'game', 4: 'wired', 5: 'sport',
  6: 'headphone', 7: 'tws', 8: 'headphone', 9: 'sleep', 10: 'tws',
  11: 'flag', 12: 'flag', 13: 'flag', 14: 'flag', 15: 'compact',
  16: 'flag', 17: 'fold', 18: 'flag', 19: 'flag', 20: 'phone-game',
  21: 'mech', 22: 'quiet', 23: 'custom', 24: 'film', 25: 'mech',
  26: 'ergo', 27: 'film', 28: 'num', 29: 'mech', 30: 'retro',
  31: 'office', 32: 'office', 33: 'ultrawide', 34: 'office', 35: 'mon-game',
  36: 'portable', 37: 'ink', 38: 'ultrawide',
  39: 'mouse-light', 40: 'mouse-ergo', 41: 'mouse-office', 42: 'mouse-office',
  43: 'mouse-office', 44: 'mouse-light',
  45: 'spk-smart', 46: 'spk-portable', 47: 'spk-shelf', 48: 'spk-smart', 49: 'spk-bar',
  50: 'pad', 51: 'pad', 52: 'pad', 53: 'pad',
  54: 'watch', 55: 'band', 56: 'watch',
};

function renderCard(p) {
  const low = p.stock <= 20 ? 'stock-low' : '';
  const brand = p.brand || p.category || '—';
  const initial = String(brand).trim().slice(0, 1).toUpperCase() || '—';
  // 首字占位常驻底层，商品插画加载成功后覆盖其上；加载失败则移除 img 露出首字
  const shape = PRODUCT_MEDIA[p.id];
  const thumb = shape
    ? `<span>${esc(initial)}</span><img class="thumb-img" src="${PRODUCT_MEDIA_BASE}${shape}.png" alt="" loading="lazy" decoding="async" onerror="this.remove()">`
    : `<span>${esc(initial)}</span>`;
  return `
    <article class="card">
      <div class="thumb" aria-hidden="true">${thumb}</div>
      <h3>${esc(p.title)}</h3>
      <div class="meta">
        <span class="brandtag">${esc(brand)}</span>
        <span class="${low}">库存 ${p.stock}</span>
      </div>
      <div class="price">${money(p.price)}</div>
      <div class="ops">
        <button class="ghost" data-act="cart" data-id="${p.id}">加购物车</button>
        <button class="primary" data-act="order" data-id="${p.id}">立即下单</button>
      </div>
    </article>`;
}

/* ---------------- 购物车 ---------------- */
async function loadCart() {
  if (switching) return;
  const epoch = userEpoch;
  const seq = ++cartVersion;
  const box = $('cartList');
  try {
    const res = await api(`/api/cart?user_id=${state.userId}`);
    if (epoch !== userEpoch || seq !== cartVersion) return;
    const details = res.details || [];
    $('cartBadge').textContent = details.length;
    $('cartTotal').textContent = money(res.total_amount);
    if (!details.length) {
      box.innerHTML = '<p class="muted">购物车是空的</p>';
      return;
    }
    box.innerHTML = details
      .map(
        (d) => `
      <div class="cartrow">
        <div class="info">
          <div class="title">${esc(d.title)}</div>
          <div class="sub">${money(d.unit_price)} × ${d.quantity} = ${money(d.subtotal)}</div>
        </div>
        <button class="ghost del" data-pid="${d.product_id}">移除</button>
      </div>`
      )
      .join('');
    box.querySelectorAll('.del').forEach((btn) => {
      btn.addEventListener('click', () => removeFromCart(Number(btn.dataset.pid)));
    });
  } catch (e) {
    if (epoch !== userEpoch || seq !== cartVersion) return;
    box.innerHTML = `<p class="muted">购物车加载失败：${esc(e.message)}</p>`;
  }
}

async function addToCart(productId) {
  if (switching) return;
  try {
    await api('/api/cart/add', {
      method: 'POST',
      body: JSON.stringify({ user_id: state.userId, product_id: productId, quantity: 1 }),
    });
    toast('已加入购物车', 'ok');
    loadCart();
  } catch (e) {
    toast('加购失败：' + e.message, 'err');
  }
}

async function removeFromCart(productId) {
  if (switching) return;
  try {
    await api(`/api/cart/${productId}?user_id=${state.userId}`, { method: 'DELETE' });
    toast('已移除', 'ok');
    loadCart();
  } catch (e) {
    toast('移除失败：' + e.message, 'err');
  }
}

/* ---------------- 下单 / 支付 / 取消 ---------------- */
const pendingOrders = new Map();
const sendingOrders = new Set();

function orderKey(productId, quantity) {
  return ['shop.pending', state.userId, productId, quantity].join('.');
}

function pendingId(key) {
  try { return sessionStorage.getItem(key) || pendingOrders.get(key); }
  catch (_) { return pendingOrders.get(key); }
}

function rememberOrder(key, id) {
  if (id) pendingOrders.set(key, id);
  else pendingOrders.delete(key);
  try {
    if (id) sessionStorage.setItem(key, id);
    else sessionStorage.removeItem(key);
  } catch (_) { /* 禁用存储时仍保留当前页面内的重试能力。 */ }
}

function updateOrderButtons() {
  document.querySelectorAll('[data-act="order"]').forEach((btn) => {
    const key = orderKey(btn.dataset.id, 1);
    const busy = sendingOrders.has(key);
    btn.disabled = busy || switching;
    btn.textContent = busy ? '提交中…' : pendingId(key) ? '重试确认' : '立即下单';
  });
}

async function createOrder(productId, quantity) {
  const key = orderKey(productId, quantity);
  if (sendingOrders.has(key) || switching) return;
  const epoch = userEpoch;
  const id = pendingId(key) || uuid();
  sendingOrders.add(key);
  rememberOrder(key, id);
  updateOrderButtons();
  try {
    const res = await api('/api/orders', {
      method: 'POST',
      body: JSON.stringify({ user_id: state.userId, product_id: productId, quantity, request_id: id }),
    });
    if (!res || !res.order_no) throw new Error('响应不完整');
    rememberOrder(key, null);
    if (epoch !== userEpoch) return;
    state.lastOrderNo = res.order_no;
    state.lastOrder = res;
    showOrderModal(res);
    loadProducts();
    loadOrders();
  } catch (e) {
    if ([400, 404, 422].includes(e.status)) rememberOrder(key, null);
    if (epoch === userEpoch) {
      const reason = pendingId(key) ? '结果待确认，请点「重试确认」查询原订单。' : '下单失败。';
      toast(reason + e.message, 'err');
    }
  } finally {
    sendingOrders.delete(key);
    updateOrderButtons();
  }
}

function showOrderModal(order) {
  const info = orderStatusInfo(order);
  $('modalTitle').textContent = order.is_duplicate_request ? '命中幂等 · 返回历史订单' : '下单成功';
  $('modalBody').innerHTML = `
    <div class="kv"><span>订单号</span><span>${esc(order.order_no)}</span></div>
    <div class="kv"><span>金额</span><span class="price">${money(order.total_amount)}</span></div>
    <div class="kv"><span>状态</span><span class="st ${info.cls}">${esc(info.text)}</span></div>
    <div class="kv"><span>支付截止</span><span>${esc(fmtServerClock(order.expire_time))}</span></div>
    <div class="cdline">
      <span class="cdlabel">剩余支付时间</span>
      <span class="cd" id="modalCd">--:--</span>
    </div>
    <p class="muted small" style="margin:6px 0 0">支付以服务端状态为准。未启动定时任务时，请手动取消未支付订单。</p>`;
  $('modal').classList.add('show');
  $('modalPay').disabled = info.key !== 'pending';
  if (info.key === 'pending') modalCountdown.start(order);
  else $('modalCd').textContent = info.text;
}

/* 弹层内的倒计时：只服务当前这一单，弹层关闭 / 支付完成 / 再次下单时都要停掉，
 * 否则每开一次弹层就会多留一个每秒空转的定时器。 */
const modalCountdown = {
  id: null,
  expireMs: null,
  el: null,
  stop() {
    if (this.id) { clearInterval(this.id); this.id = null; }
    this.expireMs = null;
    this.el = null;
  },
  start(order) {
    this.stop();
    this.expireMs = parseServerTime(order && order.expire_time);
    this.el = $('modalCd');
    if (!this.el) return;
    if (this.expireMs == null) {
      this.el.textContent = '后端未返回截止时间';
      return;
    }
    this.paint();
    this.id = setInterval(() => this.paint(), 1000);
  },
  paint() {
    if (!this.el || this.expireMs == null) return;
    const left = this.expireMs - clock.now();
    if (left > 0) {
      this.el.textContent = '剩余 ' + fmtRemain(left);
      this.el.classList.toggle('urgent', left <= 120000);
      this.el.classList.remove('expired');
      return;
    }
    // 到点即停表：剩下的事按分钟粒度的异步任务来做，这里只负责如实提示，不空转
    clearInterval(this.id);
    this.id = null;
    this.el.textContent = '已超时 · 等待异步任务取消';
    this.el.classList.remove('urgent');
    this.el.classList.add('expired');
  },
};

async function payOrder(orderNo) {
  if (switching) return;
  try {
    const res = await api(`/api/orders/${orderNo}/pay`, { method: 'POST' });
    toast((res && res.message) || '支付成功', 'ok');
    $('modal').classList.remove('show');
    modalCountdown.stop();
    loadOrders();
    loadProducts();
  } catch (e) {
    toast('支付失败：' + e.message, 'err');
  }
}

async function cancelOrder(orderNo) {
  if (switching) return;
  try {
    const res = await api(`/api/orders/${orderNo}/cancel`, { method: 'POST' });
    toast((res && res.message) || '已取消', 'ok');
    loadOrders();
    loadProducts();
  } catch (e) {
    toast('取消失败：' + e.message, 'err');
  }
}

/* ---------------- 待支付订单倒计时 ----------------
 * 三条硬约束：
 * 1) 只有一个 ticker（每秒一次），所有待支付订单共用；每单各自持有自己的
 *    expire_time 与 DOM 节点，互不覆盖。列表重渲染 / 切换面板 / 页面隐藏时
 *    整表重建或停表，绝不复用旧节点，也不会重复创建定时器。
 * 2) 截止时刻只取后端返回的 expire_time，本机时间仅用于算「现在」，且「现在」由
 *    clock 校准到服务器时间。
 * 3) 没有任何待支付订单时 ticker 立即停掉；到点后停表并触发一次自动刷新，
 *    若刷新后订单仍未被取消，最多再复查 3 次，不无限轮询。
 */
const countdown = {
  reg: new Map(),        // orderNo -> { expireMs, el }
  tickerId: null,
  fired: new Set(),      // 已提示过支付超时的订单，避免重复 toast / 重复刷新
  refreshId: null,
  recheckId: null,
  recheckTries: 0,

  bind(rows) {
    this.reg.clear();
    const box = $('orderList');
    const byNo = new Map();
    (rows || []).forEach((o) => byNo.set(String(o.order_no), o));
    if (box) {
      box.querySelectorAll('[data-cd]').forEach((el) => {
        const order = byNo.get(el.dataset.cd);
        if (!order) return;
        const expireMs = parseServerTime(order.expire_time);
        if (expireMs == null) return;
        this.reg.set(el.dataset.cd, { expireMs, el });
      });
    }
    this.paint();

    const now = clock.now();
    let overdue = 0;
    this.reg.forEach((item) => { if (item.expireMs <= now) overdue += 1; });
    if (overdue) this.scheduleRecheck();
    else {
      this.recheckTries = 0;
      if (this.recheckId) { clearTimeout(this.recheckId); this.recheckId = null; }
    }
    this.syncTicker();
  },

  paint() {
    if (!this.reg.size) { this.syncTicker(); return; }
    const now = clock.now();
    this.reg.forEach((item, orderNo) => {
      const left = item.expireMs - now;
      if (left > 0) {
        item.el.textContent = '剩余 ' + fmtRemain(left);
        item.el.classList.toggle('urgent', left <= 120000);
        item.el.classList.remove('expired');
        return;
      }
      item.el.textContent = '已超时 · 等待自动取消';
      item.el.classList.remove('urgent');
      item.el.classList.add('expired');
      if (!this.fired.has(orderNo)) {
        this.fired.add(orderNo);
        toast(`订单 ${orderNo} 已到支付截止时间，异步任务将自动取消并回补库存`, 'warn');
        this.scheduleRefresh(2500);
      }
    });
    this.syncTicker();
  },

  hasAlive() {
    const now = clock.now();
    let alive = false;
    this.reg.forEach((item) => { if (item.expireMs > now) alive = true; });
    return alive;
  },

  syncTicker() {
    const need = this.reg.size > 0 && this.hasAlive() && !document.hidden;
    if (need && !this.tickerId) {
      this.tickerId = setInterval(() => this.paint(), 1000);
    } else if (!need && this.tickerId) {
      clearInterval(this.tickerId);
      this.tickerId = null;
    }
  },

  scheduleRefresh(delay) {
    if (this.refreshId) return;
    this.refreshId = setTimeout(() => {
      this.refreshId = null;
      loadOrders();
      loadProducts();     // 超时取消会回补库存，商品库存也要跟着变
    }, delay);
  },

  scheduleRecheck() {
    if (this.recheckId || this.recheckTries >= 3) return;
    this.recheckId = setTimeout(() => {
      this.recheckId = null;
      this.recheckTries += 1;
      loadOrders();
    }, 30000);
  },

  /* 离开订单面板 / 页面不可见 / 页面卸载：把表、ticker、待执行刷新全部清干净 */
  stop() {
    if (this.tickerId) { clearInterval(this.tickerId); this.tickerId = null; }
    if (this.refreshId) { clearTimeout(this.refreshId); this.refreshId = null; }
    if (this.recheckId) { clearTimeout(this.recheckId); this.recheckId = null; }
    this.reg.clear();
    this.recheckTries = 0;
  },
};

function renderOrderRow(o) {
  const info = orderStatusInfo(o);
  const isPending = info.key === 'pending';
  const ops = isPending
    ? `<button class="primary" data-pay="${esc(o.order_no)}">支付</button>
       <button class="ghost" data-cancel="${esc(o.order_no)}">取消</button>`
    : '';
  const cdLine = isPending
    ? `<div class="cdline">
         <span class="cd" data-cd="${esc(o.order_no)}">剩余 --:--</span>
         <span class="cdlabel">${parseServerTime(o.expire_time) == null
           ? '后端未返回截止时间'
           : '截止 ' + esc(fmtServerClock(o.expire_time))}</span>
       </div>`
    : '';
  const reasonLine = info.reason
    ? `<div class="cdline"><span class="cdlabel">${esc(info.reason)}</span></div>`
    : '';
  return `
    <div class="orderrow">
      <div class="line1">
        <span class="no">${esc(o.order_no)}</span>
        <span class="st ${info.cls}">${esc(info.text)}</span>
      </div>
      <div class="t">${esc(o.product_title)} × ${o.quantity}</div>
      <div class="line2">
        <span class="price">${money(o.total_amount)}</span>
        <span class="ops">${ops}</span>
      </div>
      ${cdLine}${reasonLine}
    </div>`;
}

/* ---------------- 订单列表 ---------------- */
async function loadOrders() {
  if (switching) return;
  const epoch = userEpoch;
  const seq = ++ordersVersion;
  const box = $('orderList');
  try {
    const rows = await api(`/api/orders?user_id=${state.userId}&page=1&page_size=20`);
    if (epoch !== userEpoch || seq !== ordersVersion) return;
    if (!rows || !rows.length) {
      box.innerHTML = '<p class="muted">还没有订单</p>';
      countdown.bind([]);
      return;
    }
    box.innerHTML = rows.map(renderOrderRow).join('');
    box.querySelectorAll('[data-pay]').forEach((b) =>
      b.addEventListener('click', () => payOrder(b.dataset.pay))
    );
    box.querySelectorAll('[data-cancel]').forEach((b) =>
      b.addEventListener('click', () => cancelOrder(b.dataset.cancel))
    );
    countdown.bind(rows);
  } catch (e) {
    if (epoch !== userEpoch || seq !== ordersVersion) return;
    box.innerHTML = `<p class="muted">订单加载失败：${esc(e.message)}</p>`;
    countdown.bind([]);
  }
}

/* ---------------- 智能导购 ---------------- */
function appendMsg(text, who, trace) {
  const box = $('chatLog');
  const el = document.createElement('div');
  el.className = 'msg ' + who;
  el.textContent = text;
  if (trace) {
    const t = document.createElement('span');
    t.className = 'trace';
    t.textContent = trace;
    el.appendChild(t);
  }
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
}

async function sendChat(text) {
  if (switching) return;
  const epoch = userEpoch;
  const msg = (text || '').trim();
  if (!msg) return;
  appendMsg(msg, 'me');
  $('chatInput').value = '';
  const btn = $('btnSend');
  btn.disabled = true;
  btn.textContent = '思考中…';
  try {
    const res = await api('/api/agent/chat', {
      method: 'POST',
      body: JSON.stringify({ user_id: state.userId, message: msg }),
    });
    if (epoch !== userEpoch) return;
    const trace = [
      res.intent ? `意图：${res.intent}` : '',
      res.call_tool && res.call_tool.length ? `工具：${res.call_tool.join(' / ')}` : '',
      `${res.step_count || 0} 步 · ${res.elapsed_ms || 0} ms`,
    ].filter(Boolean).join(' · ');
    appendMsg(res.reply || '（无回复）', 'bot', trace);
    // Agent 可能改了购物车/订单，顺手刷新
    if (String(res.intent || '').match(/下单|购物车|退|取消/)) {
      loadCart(); loadOrders(); loadProducts();
    }
  } catch (e) {
    if (epoch !== userEpoch) return;
    appendMsg('出错了：' + e.message, 'bot');
  } finally {
    btn.disabled = false;
    btn.textContent = '发送';
  }
}

/* ---------------- 事件绑定 ---------------- */
function bindEvents() {
  $('btnSearch').addEventListener('click', () => {
    state.keyword = $('keyword').value.trim();
    state.minPrice = $('minPrice').value;
    state.maxPrice = $('maxPrice').value;
    state.pageSize = Number($('pageSize').value);
    state.page = 1;
    loadProducts();
  });

  $('keyword').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') $('btnSearch').click();
  });

  $('btnReset').addEventListener('click', () => {
    $('keyword').value = '';
    $('minPrice').value = '';
    $('maxPrice').value = '';
    state.keyword = ''; state.minPrice = ''; state.maxPrice = '';
    state.category = ''; state.page = 1;
    renderChips();
    loadProducts();
  });

  $('pageSize').addEventListener('change', () => {
    state.pageSize = Number($('pageSize').value);
    state.page = 1;
    loadProducts();
  });

  $('btnPrev').addEventListener('click', () => {
    if (state.page > 1) { state.page--; loadProducts(); }
  });
  $('btnNext').addEventListener('click', () => {
    const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
    if (state.page < totalPages) { state.page++; loadProducts(); }
  });

  $('userSelect').addEventListener('change', async () => {
    const select = $('userSelect');
    const wanted = Number(select.value);
    const previous = state.userId;
    switching = true;
    select.disabled = true;
    ++userEpoch;
    updateOrderButtons();
    countdown.stop();
    modalCountdown.stop();
    $('modal').classList.remove('show');
    state.lastOrder = null;
    state.lastOrderNo = null;
    for (const name of ['chatInput', 'chatLog', 'orderList', 'cartList']) {
      const el = $(name);
      el.replaceChildren();
      if (name === 'chatInput') el.value = '';
    }
    $('cartBadge').textContent = '0';
    $('cartTotal').textContent = money(0);
    try {
      await authEnsure(wanted);
      state.userId = wanted;
    } catch (e) {
      select.value = String(previous);
      toast('切换身份失败：' + e.message);
    } finally {
      switching = false;
      select.disabled = false;
      updateOrderButtons();
    }
    loadCart();
    loadOrders();
  });

  $('btnRefreshCart').addEventListener('click', loadCart);
  $('btnRefreshOrders').addEventListener('click', () => {
    // 手动刷新会让整张订单表重建：先停表，避免旧 ticker 指着已被替换的 DOM 空转
    countdown.stop();
    loadOrders();
  });

  /* 异步任务面板：详情折叠 / 立即重读 */
  $('btnScanDetail').addEventListener('click', () => {
    const box = $('scanDetail');
    const open = box.classList.toggle('show');
    $('btnScanDetail').textContent = open ? '收起' : '详情';
  });
  $('btnScanRefresh').addEventListener('click', () => loadScanStatus(true));

  $('tabs').addEventListener('click', (e) => {
    const btn = e.target.closest('.tab');
    if (!btn) return;
    document.querySelectorAll('.tab').forEach((t) => t.classList.remove('active'));
    document.querySelectorAll('.tabbody').forEach((t) => t.classList.remove('active'));
    btn.classList.add('active');
    $('tab-' + btn.dataset.tab).classList.add('active');
    const tab = btn.dataset.tab;
    // 离开订单面板就把倒计时整表停掉；回到订单面板由 loadOrders 重建，绝不复用旧节点
    if (tab !== 'orders') countdown.stop();
    if (tab === 'cart') loadCart();
    if (tab === 'orders') loadOrders();
  });

  $('btnSend').addEventListener('click', () => sendChat($('chatInput').value));
  $('chatInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') sendChat($('chatInput').value);
  });
  $('quickAsk').addEventListener('click', (e) => {
    const btn = e.target.closest('.chip');
    if (btn) sendChat(btn.dataset.q);
  });

  $('btnDocs').addEventListener('click', () => window.open('/docs', '_blank'));

  $('modalClose').addEventListener('click', () => {
    $('modal').classList.remove('show');
    modalCountdown.stop();           // 关掉弹层就停表，否则每秒都在给已隐藏的节点算时间
  });
  $('modalPay').addEventListener('click', () => {
    if (state.lastOrderNo) payOrder(state.lastOrderNo);
  });
}

/* ---------------- 启动与页面级定时器 ----------------
 * 页面里的定时器一共四类，全部收口在这里，隐藏即停、显示再起、卸载清空：
 *   1) 订单倒计时 ticker（countdown）       —— 只在订单面板可见且确有未到期订单时存在
 *   2) 到点后的自动刷新 / 复查（countdown）  —— 一次性 setTimeout，触发即自清
 *   3) 异步任务状态轮询（scanView）          —— setTimeout 链，运行中 4s / 静止 30s / 不可达 15s
 *   4) 健康探针（每 30s）                    —— setInterval，隐藏时直接 return 不发请求
 */
let healthTimerId = null;

function startHealthPolling() {
  if (healthTimerId) clearInterval(healthTimerId);
  healthTimerId = setInterval(loadHealth, 30000);
}

function stopBackgroundWork() {
  countdown.stop();
  scanView.stop();
  modalCountdown.stop();
  if (healthTimerId) { clearInterval(healthTimerId); healthTimerId = null; }
}

function resumeForegroundWork() {
  loadHealth();
  loadScanStatus();
  const active = document.querySelector('.tab.active');
  if (active && active.dataset.tab === 'orders') loadOrders();
  // 弹层还开着就按原 expire_time 继续算，不重新向后端要一次
  if ($('modal').classList.contains('show') && state.lastOrder) modalCountdown.start(state.lastOrder);
  startHealthPolling();
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) stopBackgroundWork();
  else resumeForegroundWork();
});
window.addEventListener('pagehide', stopBackgroundWork);

(async function init() {
  bindEvents();
  // 先拿到身份再加载数据：鉴权开启时，任何业务请求都必须带着已建立的会话
  $('userSelect').disabled = true;
  await authBootstrap();
  $('userSelect').disabled = false;
  loadHealth();
  loadCategories();
  loadProducts();
  loadCart();
  loadOrders();
  loadScanStatus();
  startHealthPolling();
})();
