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
 *   POST /api/agent/chat          智能导购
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
};

const $ = (id) => document.getElementById(id);

/* ---------------- 通用请求封装 ---------------- */
async function api(path, options = {}) {
  const t0 = performance.now();
  const resp = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const ms = Math.round(performance.now() - t0);
  const pill = $('pill-latency');
  if (pill) pill.textContent = `上次请求 ${ms} ms`;

  let body = null;
  const text = await resp.text();
  try { body = text ? JSON.parse(text) : null; } catch (e) { body = text; }

  if (!resp.ok) {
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

function renderCard(p) {
  const low = p.stock <= 20 ? 'stock-low' : '';
  return `
    <article class="card">
      <h3>${esc(p.title)}</h3>
      <div class="meta">
        <span class="brandtag">${esc(p.brand || p.category || '—')}</span>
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
  const box = $('cartList');
  try {
    const res = await api(`/api/cart?user_id=${state.userId}`);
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
    box.innerHTML = `<p class="muted">购物车加载失败：${esc(e.message)}</p>`;
  }
}

async function addToCart(productId) {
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
  try {
    await api(`/api/cart/${productId}?user_id=${state.userId}`, { method: 'DELETE' });
    toast('已移除', 'ok');
    loadCart();
  } catch (e) {
    toast('移除失败：' + e.message, 'err');
  }
}

/* ---------------- 下单 / 支付 / 取消 ---------------- */
async function createOrder(productId, quantity) {
  try {
    const res = await api('/api/orders', {
      method: 'POST',
      body: JSON.stringify({
        user_id: state.userId,
        product_id: productId,
        quantity: quantity,
        request_id: uuid(),
      }),
    });
    state.lastOrderNo = res.order_no;
    showOrderModal(res);
    loadProducts();
    loadOrders();
  } catch (e) {
    toast('下单失败：' + e.message, 'err');
  }
}

function showOrderModal(order) {
  $('modalTitle').textContent = order.is_duplicate_request ? '命中幂等 · 返回历史订单' : '下单成功';
  $('modalBody').innerHTML = `
    <div class="kv"><span>订单号</span><span>${esc(order.order_no)}</span></div>
    <div class="kv"><span>金额</span><span class="price">${money(order.total_amount)}</span></div>
    <div class="kv"><span>状态</span><span>${esc(String(order.status || '').toUpperCase())}</span></div>
    <div class="kv"><span>支付截止</span><span>${esc(order.expire_time || '—')}</span></div>
    <p class="muted" style="margin:4px 0 0">订单 30 分钟未支付会被异步任务自动取消并回补库存。</p>`;
  $('modal').classList.add('show');
}

async function payOrder(orderNo) {
  try {
    const res = await api(`/api/orders/${orderNo}/pay`, { method: 'POST' });
    toast((res && res.message) || '支付成功', 'ok');
    $('modal').classList.remove('show');
    loadOrders();
    loadProducts();
  } catch (e) {
    toast('支付失败：' + e.message, 'err');
  }
}

async function cancelOrder(orderNo) {
  try {
    const res = await api(`/api/orders/${orderNo}/cancel`, { method: 'POST' });
    toast((res && res.message) || '已取消', 'ok');
    loadOrders();
    loadProducts();
  } catch (e) {
    toast('取消失败：' + e.message, 'err');
  }
}

/* ---------------- 订单列表 ---------------- */
async function loadOrders() {
  const box = $('orderList');
  try {
    const rows = await api(`/api/orders?user_id=${state.userId}&page=1&page_size=20`);
    if (!rows || !rows.length) {
      box.innerHTML = '<p class="muted">还没有订单</p>';
      return;
    }
    box.innerHTML = rows
      .map((o) => {
        const st = String(o.status || '').toUpperCase();   // 后端枚举值是小写，统一转大写便于判断与样式匹配
        const ops =
          st === 'PENDING'
            ? `<button class="primary" data-pay="${esc(o.order_no)}">支付</button>
               <button class="ghost" data-cancel="${esc(o.order_no)}">取消</button>`
            : '';
        return `
        <div class="orderrow">
          <div class="line1">
            <span class="no">${esc(o.order_no)}</span>
            <span class="st ${esc(st)}">${esc(st)}</span>
          </div>
          <div class="t">${esc(o.product_title)} × ${o.quantity}</div>
          <div class="line2">
            <span class="price">${money(o.total_amount)}</span>
            <span class="ops">${ops}</span>
          </div>
        </div>`;
      })
      .join('');
    box.querySelectorAll('[data-pay]').forEach((b) =>
      b.addEventListener('click', () => payOrder(b.dataset.pay))
    );
    box.querySelectorAll('[data-cancel]').forEach((b) =>
      b.addEventListener('click', () => cancelOrder(b.dataset.cancel))
    );
  } catch (e) {
    box.innerHTML = `<p class="muted">订单加载失败：${esc(e.message)}</p>`;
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

  $('userSelect').addEventListener('change', () => {
    state.userId = Number($('userSelect').value);
    loadCart();
    loadOrders();
  });

  $('btnRefreshCart').addEventListener('click', loadCart);
  $('btnRefreshOrders').addEventListener('click', loadOrders);

  $('tabs').addEventListener('click', (e) => {
    const btn = e.target.closest('.tab');
    if (!btn) return;
    document.querySelectorAll('.tab').forEach((t) => t.classList.remove('active'));
    document.querySelectorAll('.tabbody').forEach((t) => t.classList.remove('active'));
    btn.classList.add('active');
    $('tab-' + btn.dataset.tab).classList.add('active');
    if (btn.dataset.tab === 'cart') loadCart();
    if (btn.dataset.tab === 'orders') loadOrders();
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

  $('modalClose').addEventListener('click', () => $('modal').classList.remove('show'));
  $('modalPay').addEventListener('click', () => {
    if (state.lastOrderNo) payOrder(state.lastOrderNo);
  });
}

/* ---------------- 启动 ---------------- */
(function init() {
  bindEvents();
  loadHealth();
  loadCategories();
  loadProducts();
  loadCart();
  loadOrders();
  setInterval(loadHealth, 30000);
})();
