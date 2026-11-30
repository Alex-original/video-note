/* ============ 视频转笔记 前端逻辑 ============ */

const API = '/api';
const TOKEN_KEY = 'vn_token';
const PHONE_KEY = 'vn_phone';
const PENDING_ORDER_KEY = 'vn_pending_order';
const CAN_RECHARGE_KEY = 'vn_can_recharge';

let token = localStorage.getItem(TOKEN_KEY) || '';
let phone = localStorage.getItem(PHONE_KEY) || '';
let presets = [];
let currentPreset = '';
let balance = 0;
let freeQuota = 0;             // 登录用户剩余免费次数（>0 时后端本次不扣余额）
let parsedVideo = null;       // 当前解析的视频 {bvid,title,owner,pages}
let selectedPages = new Set(); // 选中的分P
let rechargeAmount = 30;       // 充值金额
let rechargeOrderId = null;    // 当前充值订单
let rechargePollTimer = null;  // 支付到账轮询
let pollTimer = null;
let lastTasks = [];            // 最近一次任务列表
let rechargeNudged = false;    // 确认弹窗里被提示过「余额不足」→ 顶栏充值入口开始显示
let pageViewTracked = false;   // page_view 每次页面加载只报一次（刷新算一次）
let guestLoginPrompted = false; // 游客额度用尽：同一会话只自动弹一次登录
let guestTipShown = false;     // 游客「任务只保存在本浏览器」提示每次页面加载只出一次
let inlineTipTimer = null;     // 页面内提示条的自动消失定时器
let confirmingTaskId = null;   // 当前待确认的付费视频任务
let expandedPreview = {};      // taskId -> 预览内容
let biliQrTimer = null;        // B站扫码轮询定时器
let biliQrKey = '';            // 当前二维码 key
let biliQrUrl = '';            // 二维码内容 URL（用于移动端调起 App）
let biliContinuePending = false; // 从转换检测进入登录弹窗时的"继续转换"标记
let biliStatus = null;         // 缓存的 B站 登录态 {logged_in, uname, source}
let guestRemaining = null;     // 游客剩余体验次数（/api/me 的 remaining；null=未知，不拦流程）
let expandedMarkdown = {};     // taskId -> 笔记 markdown 原文（「复制全文」用，避免重复请求）
let completedNoticeActive = false;  // 标题栏是否正在显示「笔记好了」提醒
const PAGE_TITLE = document.title || '视频转笔记';
// 终态任务：这些状态不会再变化，可以删除（进行中的要先停止）
const TERMINAL_STATUSES = ['completed', 'cancelled', 'failed', 'interrupted'];

const STATUS = {
  running: { label: '转换中', color: '#D97706', bg: '#FEF3C7' },
  completed: { label: '已完成', color: '#16A34A', bg: '#DCFCE7' },
  failed: { label: '失败', color: '#DC2626', bg: '#FEE2E2' },
  cancelled: { label: '已停止', color: '#6B7280', bg: '#F3F4F6' },
  interrupted: { label: '已中断', color: '#9CA3AF', bg: '#F3F4F6' },
  waiting_confirm: { label: '待确认', color: '#7C3AED', bg: '#EDE9FE' },
};

const TAG_COLORS = ['#4F46E5', '#10B981', '#F59E0B', '#EC4899', '#3B82F6', '#8B5CF6', '#14B8A6', '#F97316'];

let canRecharge = localStorage.getItem(CAN_RECHARGE_KEY) === '1'; // 是否可充值（登录响应决定，白名单内为 true）

// mermaid 初始化（渲染流程图/逻辑图/脑图）
if (typeof mermaid !== 'undefined') {
  mermaid.initialize({ startOnLoad: false, theme: 'neutral' });
}

/* ---------- 工具 ---------- */
function $(id) { return document.getElementById(id); }

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function sanitizeFilename(name) {
  return String(name || 'note').replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').trim().slice(0, 100) || 'note';
}

function tasksEqual(a, b) {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const x = a[i], y = b[i];
    if (x.id !== y.id || x.status !== y.status || x.message !== y.message ||
        x.cost !== y.cost || x.has_file !== y.has_file || x.updated_at !== y.updated_at ||
        // 进度变了也要重渲染，否则进度条要等到下一次 updated_at 变化才动
        (Number(x.progress) || 0) !== (Number(y.progress) || 0)) return false;
  }
  return true;
}

function fmtTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtMoney(n) { return '¥' + (Number(n) || 0).toFixed(2); }

function calcAmount(durationSeconds) {
  if (durationSeconds <= 0) return 0.6;
  return Math.ceil(durationSeconds / 900) * 0.6;
}

function sleep(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }

/* ---------- API 封装 ---------- */
const GUEST_KEY = 'vn_guest_key';

function readCookie(name) {
  try {
    const m = document.cookie.match(new RegExp('(?:^|;\\s*)' + name + '=([^;]*)'));
    return m ? decodeURIComponent(m[1]) : '';
  } catch (e) { return ''; }   // cookie 被别的程序写坏时不要让所有 API 挂掉
}

/* 游客身份写入 localStorage + cookie 两处：部分内置浏览器会清 localStorage 却保留
   cookie，只存一处的话换个浏览器壳回来就是新游客，体验任务全丢。cookie 只放游客
   key，登录态仍然只走 localStorage + Authorization，绝不放 token。 */
function getGuestKey() {
  let k = '';
  try { k = localStorage.getItem(GUEST_KEY) || ''; } catch (e) { /* 隐私模式可能禁用 */ }
  if (!k) k = readCookie(GUEST_KEY);
  if (!k) {
    k = (crypto.randomUUID ? crypto.randomUUID()
       : 'g-' + Date.now() + '-' + Math.random().toString(36).slice(2));
  }
  try { localStorage.setItem(GUEST_KEY, k); } catch (e) { /* 忽略，cookie 仍可用 */ }
  // 两边值不一致时才写，避免每 5 秒轮询都刷一次 cookie；有效期 1 年。
  if (readCookie(GUEST_KEY) !== k) {
    document.cookie = `${GUEST_KEY}=${encodeURIComponent(k)}; path=/; Max-Age=31536000; SameSite=Lax`;
  }
  return k;
}

async function api(path, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  if (token) headers['Authorization'] = 'Bearer ' + token;
  else headers['X-Guest-Key'] = getGuestKey();   // 未登录：按体验账户走
  const resp = await fetch(API + path, { ...opts, headers });
  if (resp.status === 401) {
    if (token) { doLogout(false); throw new Error('登录已过期，请重新登录'); }
    throw new Error('请求失败，请稍后重试');
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || '请求失败');
  return data;
}

/* ---------- 登录 ---------- */
async function login() {
  const ph = $('phone-input').value.trim();
  const code = $('code-input').value.trim();
  if (!/^1\d{10}$/.test(ph)) { setLoginMsg('请输入正确的手机号'); return; }
  if (!/^\d{6}$/.test(code)) { setLoginMsg('请输入 6 位验证码'); return; }
  try {
    const r = await api('/auth/login', {
      method: 'POST',
      // 带上游客标识：后端会把体验期间转的笔记合并到这个账号
      body: JSON.stringify({ phone: ph, code, guest_key: getGuestKey() }),
    });
    token = r.token;
    phone = r.phone;
    canRecharge = !!r.can_recharge;
    localStorage.setItem(TOKEN_KEY, token);
    localStorage.setItem(PHONE_KEY, phone);
    localStorage.setItem(CAN_RECHARGE_KEY, canRecharge ? '1' : '0');
    closeModal('login-view');
    enterMain();
    // 登录时后端会把这个浏览器的体验任务合并到账号上。只有真的合并了才提示；
    // 老后端响应里没有 merged_tasks，按 0 处理，不报错也不提示。
    const merged = r.merged_tasks || 0;
    if (merged > 0) showInlineTip(`已合并 ${merged} 条体验任务`, 3000);
  } catch (e) {
    setLoginMsg(e.message);
  }
}

async function sendCode() {
  const ph = $('phone-input').value.trim();
  if (!/^1\d{10}$/.test(ph)) { setLoginMsg('请输入正确的手机号'); return; }
  const btn = $('send-code-btn');
  btn.disabled = true;
  try {
    const r = await api('/auth/send-code', { method: 'POST', body: JSON.stringify({ phone: ph }) });
    setLoginMsg(r.message || '验证码已发送');
    let s = 60;
    btn.textContent = s + 's 后重发';
    const timer = setInterval(() => {
      s--;
      if (s <= 0) { clearInterval(timer); btn.disabled = false; btn.textContent = '发送验证码'; }
      else { btn.textContent = s + 's 后重发'; }
    }, 1000);
  } catch (e) {
    btn.disabled = false;
    setLoginMsg(e.message);
  }
}

async function doLogout(callApi = true) {
  if (callApi && token) { try { await api('/auth/logout', { method: 'POST' }); } catch (e) {} }
  token = '';
  phone = '';
  canRecharge = false;
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(PHONE_KEY);
  localStorage.removeItem(CAN_RECHARGE_KEY);
  stopPolling();
  // 退出后回到体验账户态（不再跳整页登录）
  enterMain();
}

function setLoginMsg(m) { $('login-msg').textContent = m; }

/* ---------- 进入主界面 ---------- */
function enterMain() {
  closeModal('login-view');   // 登录弹窗（体验账户模式下不再是整页）
  $('main-view').classList.remove('hidden');
  const loggedIn = !!token;
  if (loggedIn) {
    $('avatar').textContent = phone.slice(-2);
    $('topbar-phone').textContent = phone.slice(0, 3) + '****' + phone.slice(-4);
  } else {
    // 体验账户态：头像位置直接变成登录入口
    $('avatar').textContent = '登录';
    $('topbar-phone').textContent = '体验账户';
  }
  // 未登录时「退出」没有意义，隐藏掉；「充值」按新规则（见 updateRechargeVisibility）决定
  $('logout-btn').classList.toggle('hidden', !loggedIn);
  updateRechargeVisibility();
  // autofocus 属性在 #main-view 还是 display:none 时会被浏览器忽略，这里补一次；
  // 移动端不抢焦点——一进页面就弹起键盘会把首屏的输入框和按钮顶上去。
  if (!isMobile()) $('url-input').focus();
  loadBiliStatus();
  loadPresets().then(() => refreshTasks());
  startPolling();
  resumePendingOrder();
  refreshQuota();
  // 每次页面加载记一次 page_view（enterMain 在登录/退出后还会再调，用标志防重）
  if (!pageViewTracked) { pageViewTracked = true; trackEvent('page_view'); }
}

/* 顶部显示剩余次数 / 余额 */
async function refreshQuota() {
  try {
    const q = await api('/me');
    if (!q) return;
    freeQuota = q.free_quota || 0;
    // 游客剩余次数：老后端/异常响应里没有 remaining 时就记 null（未知），
    // 不能当成 0 去拦用户——那样谁都点不了「开始转换」。
    guestRemaining = q.is_guest
      ? (typeof q.remaining === 'number' ? q.remaining : null)
      : null;
    updateGuestTip(!!q.is_guest);
    if (q.is_guest) {
      $('topbar-phone').textContent = `体验账户 · 剩 ${q.remaining}/${q.total} 次`;
    } else if ((q.free_quota || 0) > 0) {
      $('topbar-phone').textContent = `${phone.slice(0, 3)}****${phone.slice(-4)} · 免费 ${q.free_quota} 次`;
    }
  } catch (e) { /* 静默 */ }
}

/* 游客提示：任务只保存在当前浏览器，换浏览器/清缓存会看不到；登录可合并找回。
   同一页面加载只显示一次，登录后隐藏。不用弹窗，不挡「开始转换」。 */
function updateGuestTip(isGuest) {
  const el = $('guest-tip');
  if (!el) return;
  if (!isGuest) { el.classList.add('hidden'); return; }
  if (guestTipShown) return;   // 本次页面加载已经提示过（或用户手动关掉了）
  guestTipShown = true;
  el.classList.remove('hidden');
}

/* ---------- 标签（pills + 管理）---------- */
async function loadPresets() {
  presets = await api('/presets');
  if (!presets.length) presets = [{ name: '金融分析', prompt: '' }];
  if (!presets.some(p => p.name === currentPreset)) currentPreset = presets[0].name;
  renderPresetSelector();
}

function renderPresetSelector() {
  const container = $('preset-selector');
  container.innerHTML = presets.map((p, i) => {
    const color = TAG_COLORS[i % TAG_COLORS.length];
    const active = p.name === currentPreset ? 'active' : '';
    const def = i === 0 ? '<span class="t-default">默认</span>' : '';
    return `<span class="tag-pill ${active}" data-name="${escapeHtml(p.name)}">
      <span class="t-dot" style="background:${color}"></span>${escapeHtml(p.name)}${def}
    </span>`;
  }).join('');
  container.querySelectorAll('.tag-pill').forEach(el => el.addEventListener('click', () => {
    currentPreset = el.dataset.name;
    renderPresetSelector();
    updateEstimate();  // 换标签会改变是否命中缓存，费用提示要跟着变
  }));
}

/* 预览当前选中标签最终输出的格式样例（固定示例要点 + 该标签提示词，按提示词缓存） */
async function previewPreset(refresh) {
  const body = $('preview-body');
  $('preview-title').textContent = currentPreset;
  body.innerHTML = `<div class="preview-loading">正在生成样例…${refresh ? '' : '（首次约 10 秒，之后有缓存）'}</div>`;
  openModal('preset-preview-modal');
  const btn = $('preview-preset-btn');
  btn.disabled = true;
  try {
    const url = '/presets/preview?name=' + encodeURIComponent(currentPreset) + (refresh ? '&refresh=1' : '');
    const r = await api(url);
    body.innerHTML = await renderNoteHtml(r.markdown || '');
  } catch (e) {
    body.innerHTML = `<div class="preview-error">${escapeHtml(e.message)}</div>`;
  } finally {
    btn.disabled = false;
  }
}

async function openTagsModal() {
  renderTagManager();
  $('new-tag-form').classList.add('hidden');
  openModal('tags-modal');
}

function renderTagManager() {
  const list = $('mgr-list');
  list.innerHTML = presets.map((p, i) => `
    <div class="card mgr-card" data-idx="${i}">
      <div class="mgr-head">
        <span class="t-dot" style="width:8px;height:8px;border-radius:50%;background:${TAG_COLORS[i % TAG_COLORS.length]}"></span>
        <span class="name">${escapeHtml(p.name)}</span>
        ${i === 0 ? '<span class="def-badge">默认</span>' : ''}
        <span class="spacer"></span>
        ${p.can_restore ? `<button class="restore-btn" data-restore="${i}">恢复默认</button>` : ''}
        <button class="icon-btn" data-del="${i}" title="删除">🗑</button>
      </div>
      <textarea class="input" rows="3" data-prompt="${i}">${escapeHtml(p.prompt)}</textarea>
    </div>`).join('');
  list.querySelectorAll('[data-del]').forEach(btn => btn.addEventListener('click', () => deletePreset(Number(btn.dataset.del))));
  list.querySelectorAll('[data-restore]').forEach(btn => btn.addEventListener('click', () => restorePreset(Number(btn.dataset.restore))));
  list.querySelectorAll('[data-prompt]').forEach(ta => ta.addEventListener('change', () => savePreset(Number(ta.dataset.prompt), ta.value)));
}

async function savePreset(idx, prompt) {
  const p = presets[idx];
  if (!p) return;
  try {
    presets = await api('/presets/save', { method: 'POST', body: JSON.stringify({ selected: p.name, name: p.name, prompt }) });
    renderTagManager();
  } catch (e) { alert(e.message); }
}

async function createNewTag() {
  const name = $('new-tag-name').value.trim();
  const prompt = $('new-tag-prompt').value.trim();
  if (!name || !prompt) { alert('请填写标签名称和提示词'); return; }
  try {
    presets = await api('/presets/save', { method: 'POST', body: JSON.stringify({ selected: '', name, prompt }) });
    $('new-tag-name').value = '';
    $('new-tag-prompt').value = '';
    $('new-tag-form').classList.add('hidden');
    renderTagManager();
    renderPresetSelector();
  } catch (e) { alert(e.message); }
}

/* 把标签内容恢复成内置默认版（改乱了、或内置版更新过之后用）。标签名和位置不变。 */
async function restorePreset(idx) {
  const p = presets[idx];
  if (!p) return;
  if (!confirm(`把「${p.name}」的内容恢复成内置默认版？\n当前提示词会被覆盖，恢复后不好撤销。`)) return;
  try {
    presets = await api('/presets/restore', { method: 'POST', body: JSON.stringify({ name: p.name }) });
    renderTagManager();
    renderPresetSelector();
    updateEstimate();
  } catch (e) { alert(e.message); }
}

async function deletePreset(idx) {
  const p = presets[idx];
  if (!p) return;
  try {
    presets = await api('/presets/delete', { method: 'POST', body: JSON.stringify({ name: p.name }) });
    if (!presets.some(x => x.name === currentPreset)) currentPreset = presets[0].name;
    renderTagManager();
    renderPresetSelector();
  } catch (e) { alert(e.message); }
}

/* ---------- 转换流程 ---------- */
async function startConvert() {
  const url = $('url-input').value.trim();
  if (!url) { alert('请先粘贴视频链接'); return; }
  trackEvent('submit_click');   // 通过前端校验才记：用来区分「没点」和「点了没解析成功」

  // P0-2：体验账户先查额度。0 次时直接引导登录，不再走一遍解析 + 确认弹窗，
  // 免得用户白等解析、选完选集，点「确认转换」才被告知要登录。
  // guestRemaining 为 null（老后端没返回该字段 / 查询失败）时照旧走原流程。
  if (!token) {
    await refreshQuota();
    if (guestRemaining !== null && guestRemaining <= 0) {
      guestLoginPrompted = true;
      setLoginMsg('体验次数已用完，登录再送 1 次');
      openModal('login-view');
      return;
    }
  }

  try {
    parsedVideo = await api('/convert/parse', { method: 'POST', body: JSON.stringify({ url }) });
    trackEvent('parse_success');  // 解析成功才记：解析失败时这行不会执行
    selectedPages = new Set(parsedVideo.pages.map(p => p.page));
    $('confirm-title').textContent = parsedVideo.title;
    renderEpList();
    updateEstimate();
    openModal('confirm-modal');
  } catch (e) {
    alert(e.message);
  }
}

function renderEpList() {
  const list = $('ep-list');
  // 抖音是单条视频，没有分P可选：隐掉分P列表，换成一行作者/时长
  const isDouyin = parsedVideo.platform === 'douyin';
  $('ep-sec-head').classList.toggle('hidden', isDouyin);
  list.classList.toggle('hidden', isDouyin);
  $('single-video-info').classList.toggle('hidden', !isDouyin);
  if (isDouyin) {
    const p = parsedVideo.pages[0] || {};
    const dur = p.duration || 0;
    $('single-video-info').textContent =
      `${parsedVideo.owner || '抖音'} · 时长 ${Math.floor(dur / 60)}:${String(dur % 60).padStart(2, '0')}`;
  }
  list.innerHTML = parsedVideo.pages.map(p => `
    <div class="ep-item ${selectedPages.has(p.page) ? 'checked' : ''}" data-page="${p.page}">
      <span class="num">P${p.page}</span>
      <span class="t">${escapeHtml(p.title)}</span>
      <span class="time">${Math.floor(p.duration / 60)}:${String(p.duration % 60).padStart(2, '0')}</span>
    </div>`).join('');
  list.querySelectorAll('.ep-item').forEach(el => el.addEventListener('click', () => {
    const page = Number(el.dataset.page);
    if (selectedPages.has(page)) selectedPages.delete(page); else selectedPages.add(page);
    el.classList.toggle('checked', selectedPages.has(page));
    updateEstimate();
  }));
}

function updateEstimate() {
  if (!parsedVideo) return;
  const sel = parsedVideo.pages.filter(p => selectedPages.has(p.page));
  const dur = sel.reduce((s, p) => s + p.duration, 0);
  const key = [...selectedPages].sort((a, b) => a - b).join(',');
  const hist = parsedVideo.history || [];
  // 缓存键是 (分P, 标签) 两个维度。同分P + 同标签才复用不扣费；
  // 同分P 换个标签就是重新生成一份新笔记，费用照收。
  const samePages = hist.filter(h => h.page_key === key);
  const hit = samePages.some(h => h.preset === currentPreset);
  const otherPresets = [...new Set(samePages.map(h => h.preset).filter(n => n && n !== currentPreset))];
  const amount = hit ? 0 : calcAmount(dur);
  // 体验账户按次数、登录用户体验期先扣免费次数：这两种情况余额根本不动，
  // 不能拿「余额 − 费用」去算，否则会显示 −¥0.60 / ¥-0.60 这种假账。
  const isGuest = !token;
  const useFree = !isGuest && freeQuota > 0;

  $('selected-count').textContent = `已选 ${sel.length} / ${parsedVideo.pages.length}`;
  $('est-balance').textContent = fmtMoney(balance);
  if (isGuest) {
    $('est-amount').textContent = hit ? '已转过，直接复用（不消耗体验额度）' : '1 次体验额度（免费）';
    $('est-after').textContent = fmtMoney(balance);
  } else if (useFree) {
    $('est-amount').textContent = hit ? '已转过，直接复用（不扣免费额度）' : '1 次免费额度（不扣余额）';
    $('est-after').textContent = fmtMoney(balance);
  } else {
    $('est-amount').textContent = (hit ? '' : '−') + fmtMoney(amount);
    $('est-after').textContent = fmtMoney(balance - amount);
  }

  const otherPages = hist.some(h => h.page_key && h.page_key !== key &&
    h.page_key.split(',').some(p => selectedPages.has(Number(p))));
  const el = $('reuse-hint');
  if (hit) {
    el.className = 'warn reuse-ok';
    el.textContent = `这个选集已经用「${currentPreset}」转过，直接复用已有笔记，本次不再扣费。`;
  } else if (otherPresets.length) {
    el.className = 'warn reuse-warn';
    el.textContent = `该选集已经用「${otherPresets.join('」「')}」转过。换个标签＝重新生成一份新笔记，` +
      `不是复用，本次要按 ¥${amount.toFixed(2)} 重新计费。`;
  } else if (otherPages) {
    el.className = 'warn reuse-warn';
    el.textContent = `这个视频的部分选集已经转过，但本次选的选集组合是新的，会重新计费 ¥${amount.toFixed(2)}。`;
  } else {
    el.className = 'warn hidden';
    el.textContent = '';
  }

  // 余额不足本次费用：除了提示，在弹窗里给一个「去充值」出口。
  // 游客不能充值；有体验/免费次数的用户后端本次不扣余额，都不算余额不足。
  const notEnough = !isGuest && !useFree && amount > balance;
  let warnText;
  if (isGuest) {
    warnText = hit
      ? '这条视频（这组选集 + 当前标签）已经转过，直接复用已有笔记，不消耗体验额度。'
      : '本次使用 1 次体验额度（免费）：体验额度用完前不扣费，用完登录再送 1 次。';
  } else if (useFree) {
    warnText = hit
      ? '已复用之前转过的笔记，不扣免费次数，也不扣余额。'
      : '本次使用 1 次免费额度（不扣余额），失败/取消不扣费。';
  } else if (notEnough) {
    warnText = `余额不足：本次需 ${fmtMoney(amount)}，当前余额 ${fmtMoney(balance)}，充值后可继续转换。`;
  } else {
    warnText = '余额充足，本次转换将从余额中扣除，失败/取消不扣费。';
  }
  $('balance-warn').textContent = warnText;
  $('balance-warn').classList.toggle('insufficient', notEnough);
  $('confirm-recharge-btn').classList.toggle('hidden', !notEnough);
  if (notEnough) {
    rechargeNudged = true;   // 被提示过余额不足 → 顶栏充值入口开始出现
    updateRechargeVisibility();
  }
}

async function confirmConvert() {
  if (!parsedVideo || selectedPages.size === 0) { alert('请至少选择一个选集'); return; }
  // B站 才检查 B站 cookie（明确失效才提示登录，超时/检查失败不拦截）。
  // 抖音的凭证是另一套，不该被 B站 cookie 失效挡住。
  if (parsedVideo.platform !== 'douyin') {
    const st = await loadBiliStatus();
    if (st && st.state === 'invalid') {
      openBiliLogin(true);
      return;
    }
  }
  doStartConvert();
}

async function doStartConvert() {
  try {
    const r = await api('/convert/start', {
      method: 'POST',
      body: JSON.stringify({ url: parsedVideo.video_id || parsedVideo.bvid,
                             pages: [...selectedPages], preset: currentPreset }),
    });
    closeModal('confirm-modal');
    parsedVideo = null;
    if (r.cached) {
      alert('已复用之前的笔记，不重复扣费');
    }
    refreshTasks();
    refreshQuota();
  } catch (e) {
    // 体验次数用完 / 超时长：直接引导登录，这是转化点
    if (/试用次数已用完|体验模式单次限/.test(e.message)) {
      closeModal('confirm-modal');
      // 同一会话只自动弹一次登录窗；之后再遇到就用页面内提示条，
      // 否则用户每点一次「开始转换」都被弹窗糊一脸。
      if (!guestLoginPrompted) {
        guestLoginPrompted = true;
        openModal('login-view');
      } else {
        showInlineTip(e.message + '（点右上角「登录」继续）');
      }
      return;
    }
    alert(e.message);
  }
}

async function stopTask(id) {
  const t = lastTasks.find(x => x.id == id);
  const wasPending = !!t && t.status === 'waiting_confirm';
  try { await api('/task/' + id + '/stop', { method: 'POST' }); }
  catch (e) { alert(e.message); return; }
  // 待确认任务被取消＝用户放弃这次转换，不该以「已停止」赖在列表里删不掉。
  if (wasPending) await deleteTaskAfterStop(id);
  refreshTasks();
}

/* 停止信号是异步落库的（worker 下一轮循环才把状态写成 cancelled），紧接着
   DELETE 可能撞 409「任务还在进行中」。这种情况短重试几次；接口不存在（老后端
   404/405）或最终仍失败就静默保留任务——列表里终态任务还有删除按钮兜底。 */
async function deleteTaskAfterStop(id) {
  for (let i = 0; i < 5; i++) {
    try {
      await api('/task/' + id, { method: 'DELETE' });
      delete expandedPreview[id];
      delete expandedMarkdown[id];
      return;
    } catch (e) {
      if (!/进行中/.test(e.message || '') || i === 4) return;
      await sleep(500);
    }
  }
}

/* 任务卡上的「删除」：只对终态任务出现。失败要 alert，否则用户以为删掉了，
   下次刷新又冒出来。 */
async function deleteTask(id) {
  if (!confirm('删除这条任务记录？删除后无法恢复。')) return;
  try {
    await api('/task/' + id, { method: 'DELETE' });
    delete expandedPreview[id];
    delete expandedMarkdown[id];
    refreshTasks();
  } catch (e) {
    alert('删除失败：' + (e.message || '请稍后重试'));
  }
}

// marked 默认放行原始 HTML。笔记正文来自「视频标题 + 模型输出」，标题不可信，
// 原始 HTML 混进来后下载成 .html 打开就会执行，这里清掉危险标签和事件属性。
function sanitizeNoteHtml(root) {
  root.querySelectorAll('script, iframe, object, embed, form, link, meta, base').forEach(el => el.remove());
  root.querySelectorAll('*').forEach(el => {
    for (const attr of [...el.attributes]) {
      const n = attr.name.toLowerCase();
      if (n.startsWith('on')) el.removeAttribute(attr.name);
      else if ((n === 'href' || n === 'src' || n === 'xlink:href') && /^\s*(javascript|data:text\/html)/i.test(attr.value)) {
        el.removeAttribute(attr.name);
      }
    }
  });
  return root;
}

/* 把笔记里引用的相对路径图片取回来。
   为什么要取：图片存在 /data（没对外暴露），<img src="图表/..."> 直接访问是 404。
   asBase64=true 用于下载（离线打开也能看），false 用于预览（blob URL）。 */
async function inlineImagesInDom(root, taskId, asBase64) {
  const imgs = [...root.querySelectorAll('img')];
  await Promise.all(imgs.map(async img => {
    const src = img.getAttribute('src') || '';
    if (!src || /^(https?:|data:|blob:|\/)/i.test(src)) return;
    try {
      // marked 渲染时已经对中文路径做过一次编码（%E5%9B%BE...），
      // 这里再 encodeURI 会变成 %25E5（二次编码）→ 后端 404。
      // 用 new URL() 走浏览器自己的规范化：已编码的保持不变，未编码的补上编码。
      const rel = new URL(src, location.href).pathname.replace(/^\/+/, '');
      const r = await fetch('/api/task/' + taskId + '/asset/' + rel,
                            { headers: { Authorization: 'Bearer ' + token } });
      if (!r.ok) return;
      const blob = await r.blob();
      img.src = asBase64 ? await blobToDataUrl(blob) : URL.createObjectURL(blob);
      img.classList.add('chart-thumb');   // 缩略图样式 + 可点击看大图
    } catch (e) { /* 单张失败不影响其它 */ }
  }));
}

function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const fr = new FileReader();
    fr.onload = () => resolve(fr.result);
    fr.onerror = reject;
    fr.readAsDataURL(blob);
  });
}

async function renderNoteHtml(content, taskId) {
  // 渲染 markdown + mermaid 到 HTML 字符串（下载用）
  const tmp = document.createElement('div');
  tmp.innerHTML = marked.parse(content || '');
  sanitizeNoteHtml(tmp);
  // 图表类笔记的图片是相对路径，下载前转成 data URI 内嵌，否则离线打开全是裂图
  if (taskId) await inlineImagesInDom(tmp, taskId, true);
  const codes = tmp.querySelectorAll('pre code.language-mermaid');
  for (const code of codes) {
    try {
      const { svg } = await mermaid.render('dl-' + Math.random().toString(36).slice(2, 10), code.textContent.trim());
      const wrap = document.createElement('div');
      wrap.className = 'mermaid-diagram';
      wrap.innerHTML = svg;
      code.parentElement.replaceWith(wrap);
    } catch (e) { /* 渲染失败保留原始代码 */ }
  }
  return tmp.innerHTML;
}

async function downloadTask(id, title) {
  try {
    const r = await api('/task/' + id + '/preview');
    const body = await renderNoteHtml(r.content || '', id);
    const fullHtml = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>${escapeHtml(title)}</title>
<style>
body { max-width: 800px; margin: 0 auto; padding: 32px 20px; font-family: -apple-system, 'PingFang SC', 'Microsoft YaHei', sans-serif; line-height: 1.8; color: #1A1A2E; }
h1 { font-size: 26px; border-bottom: 2px solid #eee; padding-bottom: 10px; }
h2 { font-size: 20px; margin-top: 28px; }
h3 { font-size: 17px; margin-top: 20px; }
strong { font-weight: 700; }
ul, ol { padding-left: 24px; }
li { margin: 4px 0; }
code { background: #f5f5f5; padding: 2px 6px; border-radius: 4px; font-size: 0.9em; }
pre { background: #f8f8f8; padding: 14px; border-radius: 8px; overflow-x: auto; }
img.chart-thumb { max-width: 49%; max-height: 240px; object-fit: cover; border-radius: 6px; display: inline-block; margin: 3px 1% 3px 0; vertical-align: top; }
.mermaid-diagram { text-align: center; margin: 20px 0; }
.mermaid-diagram svg { max-width: 100%; height: auto; }
blockquote { border-left: 3px solid #ccc; margin: 12px 0; padding: 6px 14px; color: #555; background: #fafafa; }
hr { border: none; border-top: 1px solid #eee; margin: 20px 0; }
table { border-collapse: collapse; width: 100%; }
th, td { border: 1px solid #ddd; padding: 8px 12px; text-align: left; }
th { background: #f5f5f5; }
</style>
</head>
<body>${body}</body>
</html>`;
    const blob = new Blob([fullHtml], { type: 'text/html;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = sanitizeFilename(title) + '.html';
    a.click();
    URL.revokeObjectURL(a.href);
  } catch (e) { alert(e.message); }
}

async function togglePreview(id) {
  if (id in expandedPreview) {
    delete expandedPreview[id];
  } else {
    try {
      const r = await api('/task/' + id + '/preview');
      const tmp = document.createElement('div');
      tmp.innerHTML = marked.parse(r.content || '');
      await inlineImagesInDom(tmp, id, false);   // 预览用 blob URL（图片在 /data，直接访问会 404）
      expandedPreview[id] = tmp.innerHTML;
      expandedMarkdown[id] = r.content || '';    // 顺手缓存原文，「复制全文」不用再请求
    } catch (e) { alert(e.message); return; }
  }
  renderTasks(lastTasks);
}

/* 复制纯文本：优先 Clipboard API（https / localhost 可用），
   非安全上下文或权限被拒时降级到 execCommand，覆盖内网 http 和旧版内置浏览器。 */
async function copyToClipboard(text) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) { /* 落到下面的兜底 */ }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1000px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, ta.value.length);
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return !!ok;
  } catch (e) { return false; }
}

/* 复制全文：复制的是 markdown 原文（/preview 返回的 content），不是渲染后的 HTML。 */
async function copyTaskMarkdown(id, btn) {
  try {
    let text = expandedMarkdown[id];
    if (!text) {
      const r = await api('/task/' + id + '/preview');
      text = r.content || '';
      expandedMarkdown[id] = text;
    }
    if (!text) throw new Error('笔记内容为空');
    const ok = await copyToClipboard(text);
    if (!ok) throw new Error('浏览器不支持自动复制，请在预览里手动选择文本');
    if (btn) {
      btn.textContent = '已复制';
      setTimeout(() => { btn.textContent = '复制全文'; }, 2000);
    }
  } catch (e) { alert(e.message); }
}

/* ---------- 任务列表 ---------- */
/* 完成提醒：标题栏先变（用户切到别的标签页也能看见），页内再给一条可点掉的提示。 */
function notifyTaskCompleted(t) {
  completedNoticeActive = true;
  document.title = '✅ 笔记好了 · 视频转笔记';
  showInlineTip(`✅ 笔记好了：${t.title || '你的视频'}（点这条提示可关闭）`, 0);
}

function restorePageTitle() {
  if (!completedNoticeActive) return;
  completedNoticeActive = false;
  document.title = PAGE_TITLE;
}

/* 只认「上一轮 running → 这一轮 completed」这一种变化：
   首次加载（prev 为空）和历史任务（本来就是 completed）都不提醒。 */
function detectCompletedTasks(prevTasks, nextTasks) {
  if (!prevTasks || !prevTasks.length) return;
  const prevStatus = new Map(prevTasks.map(t => [String(t.id), t.status]));
  nextTasks.forEach(t => {
    if (t.status === 'completed' && prevStatus.get(String(t.id)) === 'running') {
      notifyTaskCompleted(t);
    }
  });
}

/* 上一轮 → 这一轮是否有任务状态变化（running→completed、waiting_confirm→completed 都算）。
   体验次数/免费次数是任务完成时才落库的，状态一变就得回头拉一次 /me，
   否则顶栏会停在旧数字（游客用掉 1 次后仍显示「剩 1/1 次」）。首次加载不算变化。 */
function taskStatusChanged(prevTasks, nextTasks) {
  if (!prevTasks || !prevTasks.length) return false;
  const prevStatus = new Map(prevTasks.map(t => [String(t.id), t.status]));
  return (nextTasks || []).some(t => {
    const before = prevStatus.get(String(t.id));
    return before !== undefined && before !== t.status;
  });
}

async function refreshTasks() {
  try {
    const r = await api('/tasks');
    balance = Number(r.balance) || 0;
    $('topbar-balance').textContent = balance.toFixed(2);
    $('balance-amt').textContent = fmtMoney(balance);
    const nextTasks = r.tasks || [];
    const statusChanged = taskStatusChanged(lastTasks, nextTasks);
    detectCompletedTasks(lastTasks, nextTasks);   // 必须在 renderTasks 更新 lastTasks 之前比
    if (!tasksEqual(nextTasks, lastTasks)) {
      renderTasks(nextTasks);
    }
    // 状态刚变：额度可能刚落库，顺手刷顶栏。不 await，/me 慢也不能拖住任务渲染。
    if (statusChanged) refreshQuota().catch(() => {});
    updateRechargeVisibility();          // 余额和任务都刷新了，充值入口是否出现跟着变
    if (parsedVideo) updateEstimate();   // 充值后余额变了，确认弹窗里的费用提示要跟着更新
    checkConfirmTasks(nextTasks);
  } catch (e) { /* 轮询静默失败 */ }
}

/* 付费/充电视频待确认：检测到 waiting_confirm 任务时弹窗提示 */
let handledConfirmTasks = new Set();

function checkConfirmTasks(tasks) {
  if (confirmingTaskId) return;
  const t = tasks.find(x => x.status === 'waiting_confirm' && !handledConfirmTasks.has(x.id));
  if (!t) return;
  confirmingTaskId = t.id;
  handledConfirmTasks.add(t.id);
  $('paid-video-msg').textContent = (t.message || '') + '。是否仍要转换试看片段？';
  openModal('paid-video-modal');
}

/* 从任务卡片直接确认待处理的付费视频任务（弹窗被关掉后的兜底入口） */
async function confirmTaskFromCard(id) {
  try {
    await api('/task/' + id + '/confirm', { method: 'POST' });
  } catch (e) {
    alert(e.message);
  }
  refreshTasks();
}

async function confirmPaidVideo() {
  if (!confirmingTaskId) return;
  const id = confirmingTaskId;
  confirmingTaskId = null;
  closeModal('paid-video-modal');
  try { await api('/task/' + id + '/confirm', { method: 'POST' }); } catch (e) {}
  refreshTasks();
}

async function cancelPaidVideo() {
  if (!confirmingTaskId) return;
  const id = confirmingTaskId;
  confirmingTaskId = null;
  closeModal('paid-video-modal');
  try { await api('/task/' + id + '/stop', { method: 'POST' }); } catch (e) {}
  // 取消付费视频提示＝放弃这次转换：停止后顺手删掉，别留一条「已停止」在列表里
  await deleteTaskAfterStop(id);
  refreshTasks();
}

/* 真实进度（0~1）→ 百分比整数。老后端没有该字段 / 值为空 / 非法时返回 null，
   由调用方回退到原来的 60% 宽度，不能因此报错或闪成 0%。 */
function progressPercent(t) {
  if (!t || t.progress === undefined || t.progress === null || t.progress === '') return null;
  const p = Number(t.progress);
  if (!isFinite(p)) return null;
  return Math.max(0, Math.min(100, Math.round(p * 100)));
}

function renderTasks(tasks) {
  lastTasks = tasks;
  const list = $('task-list');
  if (!tasks.length) { list.innerHTML = '<div class="empty">暂无转换任务</div>'; return; }
  list.innerHTML = tasks.map(t => {
    const s = STATUS[t.status] || STATUS.interrupted;
    const badge = `<span class="badge" style="background:${s.bg};color:${s.color};">${s.label}</span>`;
    const meta = [];
    if (t.message) meta.push(`<span>${escapeHtml(t.message)}</span>`);
    let body = `
      <div class="task-top">${badge}<span class="task-time">${fmtTime(t.created_at)}</span></div>
      <div class="task-title">${escapeHtml(t.title)}</div>`;
    if (t.status === 'running' || t.status === 'interrupted') {
      const pct = progressPercent(t);
      // 0% 时也留一条细线，否则进度条看起来像没渲染；没有 progress 字段沿用旧的 60%。
      body += `<div class="progress"><i style="width:${pct === null ? 60 : Math.max(pct, 2)}%"></i></div>`;
      if (t.status === 'running') {
        body += `<div class="progress-label">${pct === null ? '转换中…' : '转换中 ' + pct + '%'}</div>`;
      }
    }
    if (meta.length) body += `<div class="task-meta">${meta.join(' · ')}</div>`;
    if (t.status === 'failed') body += `<div class="reason"><span>${escapeHtml(t.message)}</span></div>`;
    const actions = [];
    if (t.status === 'waiting_confirm') {
      // 待确认任务必须能在卡片上直接处理：弹窗被关掉后如果只剩弹窗一条路，
      // 任务会一直卡在 waiting_confirm，用户既确认不了也停不掉。
      actions.push(`<button class="btn btn-primary btn-sm" data-confirm="${t.id}">仍要转换</button>`);
      actions.push(`<button class="btn btn-ghost btn-sm" data-stop="${t.id}">取消</button>`);
    } else if (t.status === 'running') {
      actions.push(`<button class="btn btn-danger btn-sm" data-stop="${t.id}">停止</button>`);
    }
    if (t.has_file) {
      actions.push(`<button class="btn btn-ghost btn-sm" data-preview="${t.id}">${t.id in expandedPreview ? '收起预览' : '预览'}</button>`);
      actions.push(`<button class="btn btn-ghost btn-sm" data-copy="${t.id}">复制全文</button>`);
      actions.push(`<button class="btn btn-primary btn-sm" data-download="${t.id}">下载文档</button>`);
    }
    // 终态任务给删除入口：否则「已停止 / 失败」的记录会一直堆在列表里删不掉。
    // 用纯图标按钮（而不是带「删除」文字的普通按钮）：删除是低频破坏性操作，
    // 不该和「预览 / 复制 / 下载」抢同样的宽度和视觉权重；靠行尾单独放，减少误触。
    if (TERMINAL_STATUSES.includes(t.status)) {
      actions.push(`<button class="task-del" type="button" data-delete="${t.id}" title="删除任务" aria-label="删除任务"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M3 6h18"/><path d="M8 6V4.5A1.5 1.5 0 0 1 9.5 3h5A1.5 1.5 0 0 1 16 4.5V6"/><path d="M6 6l1 14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-14"/><path d="M10 11v6"/><path d="M14 11v6"/></svg></button>`);
    }
    if (actions.length) body += `<div class="task-actions">${actions.join('')}</div>`;
    if (t.id in expandedPreview) body += `<div class="preview-box markdown-body">${expandedPreview[t.id]}</div>`;
    return `<div class="card task-card" data-id="${t.id}">${body}</div>`;
  }).join('');
  list.querySelectorAll('[data-stop]').forEach(b => b.addEventListener('click', () => stopTask(b.dataset.stop)));
  list.querySelectorAll('[data-confirm]').forEach(b => b.addEventListener('click', () => confirmTaskFromCard(b.dataset.confirm)));
  list.querySelectorAll('[data-download]').forEach(b => b.addEventListener('click', () => {
    const t = tasks.find(x => x.id == b.dataset.download);
    downloadTask(b.dataset.download, t ? t.title : '');
  }));
  list.querySelectorAll('[data-preview]').forEach(b => b.addEventListener('click', () => togglePreview(b.dataset.preview)));
  list.querySelectorAll('[data-copy]').forEach(b => b.addEventListener('click', () => copyTaskMarkdown(b.dataset.copy, b)));
  list.querySelectorAll('[data-delete]').forEach(b => b.addEventListener('click', () => deleteTask(b.dataset.delete)));
  renderMermaidBlocks(list);
}

/* ---------- 图表大图查看 ---------- */
// 附录里每张图的结构：<h3>标题</h3> <p>描述</p> <ul><li>图上标注…</li>…</ul> <p><img></p>
// 点图时从它往前收集同一组内容，直到遇到上一张图或下一个二级标题。
function chartInfoFromImg(img) {
  const info = { title: '', desc: '', items: [] };
  const stop = new Set(['IMG', 'H2']);
  let el = (img.closest('p') || img).previousElementSibling;
  while (el && !stop.has(el.tagName)) {
    if (el.tagName === 'H3') info.title = el.textContent.trim();
    else if (el.tagName === 'P' && !el.querySelector('img')) info.desc = el.textContent.trim();
    else if (el.tagName === 'UL' || el.tagName === 'OL') {
      info.items = [...el.querySelectorAll('li')].map(li => li.textContent.trim());
    }
    el = el.previousElementSibling;
  }
  return info;
}

function openChartLightbox(img) {
  const info = chartInfoFromImg(img);
  $('chart-lightbox-img').src = img.src;
  $('chart-lightbox-img').alt = info.title || '';
  const parts = [];
  if (info.title) parts.push(`<h4>${escapeHtml(info.title)}</h4>`);
  if (info.desc) parts.push(`<p>${escapeHtml(info.desc)}</p>`);
  if (info.items.length) {
    parts.push(`<ul>${info.items.map(i => `<li>${escapeHtml(i)}</li>`).join('')}</ul>`);
  }
  $('chart-lightbox-info').innerHTML = parts.join('');
  $('chart-lightbox').classList.remove('hidden');
}

function closeChartLightbox() {
  $('chart-lightbox').classList.add('hidden');
  $('chart-lightbox-img').src = '';
}

// 事件委托：预览区每次重新渲染都会重建 DOM，绑在 document 上最省事
document.addEventListener('click', e => {
  const img = e.target.closest('.preview-box img.chart-thumb');
  if (img) { openChartLightbox(img); return; }
  if (e.target.id === 'chart-lightbox' || e.target.id === 'chart-lightbox-close') closeChartLightbox();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') closeChartLightbox();
});

// 任务完成会改 document.title：切回标签页 / 窗口重新聚焦 / 点一下页面就恢复原标题
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) restorePageTitle();
});
window.addEventListener('focus', restorePageTitle);
document.addEventListener('click', restorePageTitle, true);   // 捕获阶段：先恢复标题再执行按钮逻辑

async function renderMermaidBlocks(container) {
  if (typeof mermaid === 'undefined') return;
  const codes = container.querySelectorAll('pre code.language-mermaid');
  for (const code of codes) {
    const src = code.textContent.trim();
    if (!src) continue;
    try {
      const id = 'mmd-' + Math.random().toString(36).slice(2, 10);
      const { svg } = await mermaid.render(id, src);
      const wrap = document.createElement('div');
      wrap.className = 'mermaid-diagram';
      wrap.innerHTML = svg;
      code.parentElement.replaceWith(wrap);
    } catch (e) {
      // 渲染失败，保留原始代码块
    }
  }
}

/* ---------- B站 cookie 状态 + 扫码登录 ---------- */
async function loadBiliStatus() {
  try {
    biliStatus = await api('/bili/cookie-status');
  } catch (e) { biliStatus = null; }
  updateBiliButton();
  return biliStatus;
}

function updateBiliButton() {
  const dot = $('bili-cookie-dot'), text = $('bili-cookie-text'), btn = $('bili-cookie-btn');
  if (!dot || !btn) return;
  // 游客用的是官方共享 cookie，这个状态和入口都没意义：不显示，避免一进首页就
  // 看到一个「B站失效」的红点，误以为自己的账号出了问题。
  btn.classList.toggle('hidden', !token);
  if (!token) return;
  const label = 'B站登录正常', labelBad = 'B站登录失效';
  if (biliStatus && biliStatus.logged_in) {
    dot.className = 'cookie-dot ok';
    text.textContent = label;
    btn.title = biliStatus.source === 'user'
      ? ('已登录你的 B站：' + (biliStatus.uname || '')) : '官方共享账号可用';
  } else {
    dot.className = 'cookie-dot bad';
    text.textContent = labelBad;
    btn.title = 'B站 cookie 已失效，点击登录';
  }
}

function openBiliLogin(withContinue) {
  biliContinuePending = !!withContinue;
  $('bili-modal-title').textContent = withContinue ? 'B站 cookie 已失效' : '登录 B站 账号';
  $('bili-modal-desc').textContent = withContinue
    ? '充电/付费视频可能无法完整转换。扫码登录你自己的 B站 账号后即可继续，或点「仍然继续」直接转换。'
    : '默认使用官方共享账号。登录你自己的 B站 账号后，可完整转换你已购买的付费/充电视频。';
  $('bili-continue-btn').classList.toggle('hidden', !withContinue);
  $('bili-clear-btn').classList.toggle('hidden', !(biliStatus && biliStatus.source === 'user'));
  openModal('bili-login-modal');
  startBiliQr();
}

async function startBiliQr() {
  stopBiliQr();
  const img = $('bili-qr-img'), msg = $('bili-qr-msg');
  img.src = '';
  biliQrUrl = '';
  msg.textContent = '生成二维码中...';
  $('bili-mobile-actions').classList.toggle('hidden', !isMobile());
  try {
    const r = await api('/bili/qrcode/generate', { method: 'POST', body: JSON.stringify({}) });
    biliQrKey = r.qrcode_key;
    biliQrUrl = r.url || '';
    img.src = r.qr_data_url;
    msg.textContent = isMobile() ? '点下方按钮一键登录，或用其他设备扫码' : '请用手机 B站 App 扫码';
    img.style.cursor = biliQrUrl ? 'pointer' : 'default';
    img.onclick = () => { if (biliQrUrl) openBiliApp(); };
    biliQrTimer = setInterval(pollBiliQr, 2000);
  } catch (e) {
    msg.textContent = '生成失败：' + e.message;
  }
}

function isMobile() {
  return /Android|iPhone|iPad|iPod/i.test(navigator.userAgent) || window.innerWidth < 600;
}

function openBiliApp() {
  if (!biliQrUrl) return;
  // 用 window.open 保留当前页（轮询继续），尝试调起 B站 App
  const w = window.open(biliQrUrl, '_blank');
  if (!w) {
    // 被拦截时退化为当前页跳转（会离开页面；App 确认后轮询会中断，需返回后重新打开）
    window.location.href = biliQrUrl;
  }
}

function saveQr() {
  const img = $('bili-qr-img');
  if (!img.src || !img.src.startsWith('data:image')) { $('bili-qr-msg').textContent = '二维码尚未生成'; return; }
  const a = document.createElement('a');
  a.href = img.src;
  a.download = 'bili-login-qr.png';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
}

async function pollBiliQr() {
  const msg = $('bili-qr-msg');
  try {
    const r = await api('/bili/qrcode/poll?qrcode_key=' + encodeURIComponent(biliQrKey));
    if (r.status === 'pending') { msg.textContent = '请用手机 B站 App 扫码'; }
    else if (r.status === 'scanned') { msg.textContent = '已扫码，请在手机上确认'; }
    else if (r.status === 'expired') { msg.textContent = '二维码已过期，重新生成中...'; startBiliQr(); }
    else if (r.status === 'confirmed') {
      msg.textContent = '✅ ' + r.message;
      stopBiliQr();
      await loadBiliStatus();
      const wasContinue = biliContinuePending;
      biliContinuePending = false;
      closeModal('bili-login-modal');
      if (wasContinue) doStartConvert();
    } else { msg.textContent = r.message || '登录失败'; }
  } catch (e) { msg.textContent = '轮询失败，请重试'; }
}

function stopBiliQr() {
  if (biliQrTimer) { clearInterval(biliQrTimer); biliQrTimer = null; }
}

async function clearBiliLogin() {
  try {
    await api('/bili/cookie/clear', { method: 'POST' });
    stopBiliQr();
    $('bili-qr-img').src = '';
    $('bili-qr-msg').textContent = '已退出 B站 登录，回退到官方共享账号';
    await loadBiliStatus();
    $('bili-clear-btn').classList.add('hidden');
  } catch (e) { alert(e.message); }
}

function continueConvertAnyway() {
  stopBiliQr();
  biliContinuePending = false;
  closeModal('bili-login-modal');
  doStartConvert();
}

/* ---------- 埋点 / 充值 ---------- */
/* 静默上报：失败绝不影响主流程。这里不再按 `if (!token) return` 提前返回——游客（体验账户）
   在 users 表里也是一行，api() 会带 X-Guest-Key。原来直接返回会把游客的 page_view /
   submit_click 全部丢掉，漏斗第一步就断了。这里只报前端行为；任务完成、付费到账这类
   结果由后端权威记录，前端不要上报。 */
async function trackEvent(type) {
  try { await api('/event', { method: 'POST', body: JSON.stringify({ type }) }); } catch (e) { /* 静默 */ }
}

/* 充值入口默认不在顶栏常驻：用户还没体验到价值就被推充值，26 个点过充值的人里有 14 个
   从没建过任务。只在「用过至少一个任务、余额还见底」或「确认弹窗里刚被提示余额不足」时
   出现；游客不能充值，永不显示。 */
const RECHARGE_MIN_BALANCE = 1.2;   // 一单 15 分钟的费用，余额低于它就算见底

function updateRechargeVisibility() {
  const btn = $('recharge-btn');
  if (!btn) return;
  const hasCompleted = lastTasks.some(t => t.status === 'completed');
  const show = !!token && (rechargeNudged || (balance < RECHARGE_MIN_BALANCE && hasCompleted));
  btn.classList.toggle('hidden', !show);
}

function openRecharge() {
  trackEvent('recharge_click');
  rechargeAmount = 30;
  rechargeOrderId = null;
  stopRechargePoll();
  $('recharge-msg').textContent = '';
  hideRechargeQr();
  updateRechargeUI();
  openModal('recharge-modal');
}

function updateRechargeUI() {
  document.querySelectorAll('#recharge-modal .amt').forEach(el => {
    const a = Number(el.dataset.amount);
    el.classList.toggle('active', a === rechargeAmount);
  });
  if (canRecharge) {
    $('pay-btn').textContent = `去支付 ${fmtMoney(rechargeAmount)}`;
    $('pay-btn').disabled = false;
  } else {
    $('pay-btn').textContent = '测试期间暂不开放充值';
    $('pay-btn').disabled = true;
  }
}

function showRechargeQr(dataUrl) {
  $('recharge-qr-img').src = dataUrl;
  $('recharge-qr').classList.remove('hidden');
}

function hideRechargeQr() {
  $('recharge-qr').classList.add('hidden');
  $('recharge-qr-img').src = '';
}

function stopRechargePoll() {
  if (rechargePollTimer) { clearInterval(rechargePollTimer); rechargePollTimer = null; }
}

function pollOrderStatus() {
  stopRechargePoll();
  rechargePollTimer = setInterval(async () => {
    try {
      const r = await api('/recharge/order/' + rechargeOrderId);
      if (r.status === 'paid') {
        stopRechargePoll();
        hideRechargeQr();
        $('recharge-msg').textContent = `充值成功，当前余额 ${fmtMoney(r.balance)}`;
        rechargeOrderId = null;
        refreshTasks();
      } else if (r.status === 'expired') {
        // 二维码过期：停止轮询、收起二维码、清掉订单号，让「去支付」能重新下单
        stopRechargePoll();
        hideRechargeQr();
        rechargeOrderId = null;
        $('recharge-msg').textContent = '二维码已过期，请重新生成';
        updateRechargeUI();
      }
    } catch (e) { /* 轮询静默失败 */ }
  }, 2000);
}

async function pay() {
  if (!rechargeOrderId) {
    try {
      const r = await api('/recharge/order', { method: 'POST', body: JSON.stringify({ amount: rechargeAmount }) });
      rechargeOrderId = r.order_id;
      // 建单成功即记（漏斗：充值点击 → 建单）。不 await：下面可能立刻跳转支付宝，
      // 埋点不能卡住主流程；请求已经发出去了，服务端会收到。
      trackEvent('recharge_order_created');
      // 已配置支付宝 → 跳转到手机网站支付收银台；未配置 → 走模拟支付兜底
      if (r.pay_url) {
        localStorage.setItem(PENDING_ORDER_KEY, String(rechargeOrderId));
        window.location.href = r.pay_url;
        return;
      }
      $('recharge-msg').textContent = `订单已创建：${r.out_trade_no}`;
    } catch (e) { $('recharge-msg').textContent = e.message; return; }
  }
  try {
    const r = await api('/recharge/simulate', { method: 'POST', body: JSON.stringify({ order_id: rechargeOrderId }) });
    $('recharge-msg').textContent = `充值成功，当前余额 ${fmtMoney(r.balance)}`;
    rechargeOrderId = null;
    refreshTasks();
  } catch (e) { $('recharge-msg').textContent = e.message; }
}

/* 支付宝支付回跳后：检查待支付订单并轮询到账 */
async function resumePendingOrder() {
  const orderId = localStorage.getItem(PENDING_ORDER_KEY);
  if (!orderId) return;
  localStorage.removeItem(PENDING_ORDER_KEY);
  const timer = setInterval(async () => {
    try {
      const r = await api('/recharge/order/' + orderId);
      if (r.status === 'paid') {
        clearInterval(timer);
        alert(`充值成功，当前余额 ${fmtMoney(r.balance)}`);
        refreshTasks();
      } else if (r.status === 'expired') {
        clearInterval(timer);   // 回跳时订单已过期：不用再轮询，也别再弹「等待到账」
      }
    } catch (e) { /* 轮询静默失败 */ }
  }, 2000);
  setTimeout(() => clearInterval(timer), 60000);
}

/* ---------- 弹窗 ---------- */
/* 页面内提示条：同一件事已经弹过一次窗，就只在页面上提醒，不再反复打断。
   ms 可指定停留时长（登录合并反馈用 3 秒），默认沿用 8 秒；ms=0 表示不自动消失，
   留给用户点掉（任务完成提醒用，用户回来时提示还在）。 */
function showInlineTip(text, ms = 8000) {
  const el = $('inline-tip');
  if (!el) return;
  el.textContent = text;
  el.classList.remove('hidden');
  if (inlineTipTimer) { clearTimeout(inlineTipTimer); inlineTipTimer = null; }
  if (ms > 0) inlineTipTimer = setTimeout(() => el.classList.add('hidden'), ms);
}

function openModal(id) { $(id).classList.add('show'); }
function closeModal(id) {
  $(id).classList.remove('show');
  // 付费确认弹窗用 ✕ 或点遮罩关掉时，必须清掉「当前待确认任务」。
  // 否则 checkConfirmTasks 会一直卡在开头的 if (confirmingTaskId) return，
  // 之后新转换的任务即使进入 waiting_confirm 也不会再弹窗（表现为「待确认」永远没反应）。
  if (id === 'paid-video-modal') confirmingTaskId = null;
}

async function openLegal(type) {
  const titles = { terms: '用户协议', privacy: '隐私政策' };
  $('legal-title').textContent = titles[type] || '文档';
  $('legal-content').innerHTML = '<p>加载中...</p>';
  openModal('legal-modal');
  try {
    const r = await api('/docs/' + type);
    $('legal-content').innerHTML = marked.parse(r.content || '');
  } catch (e) {
    $('legal-content').innerHTML = '<p>加载失败</p>';
  }
}

function openFeedback() {
  $('fb-content').value = '';
  $('fb-category').value = '问题反馈';
  openModal('feedback-modal');
}

async function submitFeedback() {
  const content = $('fb-content').value.trim();
  const category = $('fb-category').value;
  if (!content) { alert('请填写反馈内容'); return; }
  try {
    await api('/feedback', { method: 'POST', body: JSON.stringify({ content, category }) });
    closeModal('feedback-modal');
    alert('反馈已提交，感谢你的建议！');
  } catch (e) {
    alert(e.message);
  }
}

/* ---------- 轮询 ---------- */
function startPolling() { stopPolling(); pollTimer = setInterval(refreshTasks, 5000); }
function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }

/* ---------- 事件绑定 ---------- */
document.addEventListener('DOMContentLoaded', () => {
  $('login-btn').addEventListener('click', login);
  $('send-code-btn').addEventListener('click', sendCode);
  $('logout-btn').addEventListener('click', () => doLogout(true));
  // 手动关掉游客提示也算「本次已提示」，后续轮询不再弹回来
  const guestTipClose = $('guest-tip-close');
  if (guestTipClose) guestTipClose.addEventListener('click', () => {
    guestTipShown = true;
    $('guest-tip').classList.add('hidden');
  });
  $('bili-cookie-btn').addEventListener('click', () => {
    // 体验账户用的是共享 cookie，不能扫码覆盖；引导先登录
    if (!token) { openModal('login-view'); return; }
    openBiliLogin(false);
  });
  $('bili-continue-btn').addEventListener('click', continueConvertAnyway);
  $('bili-clear-btn').addEventListener('click', clearBiliLogin);
  $('bili-open-app-btn').addEventListener('click', openBiliApp);
  $('bili-save-qr-btn').addEventListener('click', saveQr);
  // 页面内提示条：点一下关掉（任务完成提醒是不自动消失的，靠这个收起）
  const inlineTipEl = $('inline-tip');
  if (inlineTipEl) inlineTipEl.addEventListener('click', () => inlineTipEl.classList.add('hidden'));
  $('start-btn').addEventListener('click', startConvert);
  $('confirm-convert-btn').addEventListener('click', confirmConvert);
  $('paid-video-confirm').addEventListener('click', confirmPaidVideo);
  $('paid-video-cancel').addEventListener('click', cancelPaidVideo);
  $('recharge-btn').addEventListener('click', openRecharge);
  // 确认弹窗里的「去充值」＝原充值弹窗 + recharge_click（openRecharge 里已经上报）
  $('confirm-recharge-btn').addEventListener('click', openRecharge);
  $('pay-btn').addEventListener('click', pay);
  $('manage-tags-btn').addEventListener('click', openTagsModal);
  $('preview-preset-btn').addEventListener('click', () => previewPreset(false));
  $('preview-refresh-btn').addEventListener('click', () => previewPreset(true));
  $('new-tag-btn').addEventListener('click', () => $('new-tag-form').classList.toggle('hidden'));
  $('cancel-new-tag').addEventListener('click', () => $('new-tag-form').classList.add('hidden'));
  $('save-new-tag').addEventListener('click', createNewTag);
  $('terms-link').addEventListener('click', e => { e.preventDefault(); openLegal('terms'); });
  $('privacy-link').addEventListener('click', e => { e.preventDefault(); openLegal('privacy'); });
  $('footer-terms-link').addEventListener('click', e => { e.preventDefault(); openLegal('terms'); });
  $('footer-privacy-link').addEventListener('click', e => { e.preventDefault(); openLegal('privacy'); });
  $('feedback-link').addEventListener('click', e => { e.preventDefault(); openFeedback(); });
  $('fb-submit').addEventListener('click', submitFeedback);

  // 充值金额选择
  document.querySelectorAll('#recharge-modal .amt').forEach(el => el.addEventListener('click', () => {
    rechargeAmount = Number(el.dataset.amount);
    rechargeOrderId = null;
    stopRechargePoll();
    hideRechargeQr();
    $('recharge-msg').textContent = '';
    $('custom-amount-input').value = '';
    updateRechargeUI();
  }));

  // 自定义金额输入
  $('custom-amount-input').addEventListener('input', () => {
    const v = parseFloat($('custom-amount-input').value);
    if (!isNaN(v) && v > 0) {
      rechargeAmount = v;
      rechargeOrderId = null;
      stopRechargePoll();
      hideRechargeQr();
      $('recharge-msg').textContent = '';
      updateRechargeUI();
    }
  });

  // 关闭弹窗
  document.querySelectorAll('[data-close]').forEach(btn => btn.addEventListener('click', () => closeModal(btn.dataset.close)));
  document.querySelectorAll('.modal-overlay').forEach(ov => ov.addEventListener('click', e => {
    if (e.target === ov) ov.classList.remove('show');
  }));

  // 回车触发登录/转换
  $('phone-input').addEventListener('keydown', e => { if (e.key === 'Enter') login(); });
  $('url-input').addEventListener('keydown', e => { if (e.key === 'Enter') startConvert(); });

  // 不论是否登录都直接进主界面：未登录 = 体验账户（1 次）
  enterMain();

  // 点头像：游客打开登录弹窗；已登录保持原行为
  $('avatar').addEventListener('click', () => {
    if (!token) openModal('login-view');
  });
});
