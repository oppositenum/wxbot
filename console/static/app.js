/* wxbot 控制台前端:无构建步骤的单页应用(hash 路由)。
 * 每个微信的接口都经控制台代理:/a/<账号id>/api/...  控制台自己的接口:/api/console/... */
'use strict';
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------- 请求 ----------------
async function api(url, opt = {}) {
  const o = Object.assign({credentials: 'same-origin', cache: 'no-store'}, opt);
  if (o.json !== undefined) { o.body = JSON.stringify(o.json); o.headers = Object.assign({'content-type': 'application/json'}, o.headers || {}); delete o.json; }
  const r = await fetch(url, o);
  if (r.status === 401 && url.startsWith('/api/console')) { location.replace('/ui/login.html'); throw new Error('需要登录'); }
  let d = null; try { d = await r.json(); } catch (e) { d = null; }
  if (!r.ok || (d && d.ok === false)) throw new Error((d && (d.error || d.message)) || `请求失败(${r.status})`);
  return d;
}
const A = (id, path, opt) => api(`/a/${id}${path}`, opt);

// ---------------- 提示 / 弹窗 ----------------
function toast(msg, kind = '') {
  const t = document.createElement('div'); t.className = 'toast ' + kind; t.textContent = msg;
  $('#toasts').appendChild(t); setTimeout(() => t.remove(), kind === 'err' ? 6000 : 3200);
}
function modal({title, body = '', ok = '确定', cancel = '取消', danger = false, extra = ''}) {
  return new Promise((resolve) => {
    const bg = document.createElement('div'); bg.className = 'modal-bg';
    bg.innerHTML = `<div class="modal"><div class="mh"><h2>${esc(title)}</h2></div><div class="mb">${body}${extra}</div>
      <div class="mf">${cancel ? `<button class="btn" data-r="0">${esc(cancel)}</button>` : ''}<button class="btn ${danger ? 'danger' : 'primary'}" data-r="1">${esc(ok)}</button></div></div>`;
    bg.addEventListener('click', (e) => {
      const b = e.target.closest('[data-r]'); if (!b && e.target !== bg) return;
      const val = b ? b.dataset.r === '1' : false;
      const form = {}; $$('input,select,textarea', bg).forEach((i) => { form[i.name || i.id] = i.type === 'checkbox' ? i.checked : i.value; });
      bg.remove(); resolve(val ? form : null);
    });
    document.body.appendChild(bg); const f = $('input', bg); if (f) f.focus();
  });
}
async function busy(btn, fn) {
  const html = btn.innerHTML; btn.disabled = true; btn.innerHTML = `<span class="spinner"></span>${btn.textContent}`;
  try { return await fn(); } catch (e) { toast(e.message, 'err'); } finally { btn.disabled = false; btn.innerHTML = html; }
}
function lightbox(src) {
  const d = document.createElement('div'); d.className = 'lightbox'; d.innerHTML = `<img src="${esc(src)}">`;
  d.onclick = () => d.remove(); document.body.appendChild(d);
}

// ---------------- 账号状态 ----------------
const STATE = {
  online:       {t: '在线', c: 'green', hint: '微信已登录，密钥齐全，一切正常'},
  login_failed: {t: '登录失效', c: 'red', hint: '自动点「进入微信」没进去，已停止自动重试。可能是微信判了账号异常或需要手机确认：打开「扫码与桌面」看提示，按提示处理（必要时重新扫码）'},
  need_enter:   {t: '待进入', c: 'amber', pulse: true, hint: '微信停在「进入微信」页（容器或微信刚重启）。控制台会自动点，十几秒没好就手动点「进入微信」，不用扫码'},
  need_login:   {t: '待扫码', c: 'amber', hint: '微信在运行但没登录：打开「扫码与桌面」，用手机扫码（或点「进入微信」）'},
  keys_missing: {t: '缺密钥', c: 'amber', hint: '已登录但还读不了消息：点「刷新密钥」（约一分钟）'},
  wechat_down:  {t: '微信未运行', c: 'red', hint: '容器在跑但微信进程没起来：点「重启微信」'},
  starting:     {t: '启动中', c: 'amber', pulse: true, hint: '容器刚启动，后台还没就绪，稍等几十秒'},
  stopped:      {t: '已停止', c: 'gray', hint: '容器已停止，点「启动」'},
  missing:      {t: '容器不存在', c: 'red', hint: '容器被删除了；可以把它从控制台移除'},
  error:        {t: '出错', c: 'red', hint: '读不到容器状态'},
  unknown:      {t: '未知', c: 'gray', hint: ''},
};
const st = (s) => STATE[s.state] || STATE.unknown;
// 显示名:有备注用备注,没有就用微信昵称
const nm = (s) => s.label || s.name || s.container || s.id;
async function editNote(s) {
  const f = await modal({title: '备注', body: `<p class="muted small">只在控制台里显示，方便区分。留空就显示微信昵称${s.name ? `「${esc(s.name)}」` : ''}。</p>`,
    extra: `<input class="input" name="label" value="${esc(s.label || '')}" maxlength="30" placeholder="${esc(s.name || '例如：客服号、小号')}">`, ok: '保存'});
  if (!f) return;
  await api(`/api/console/accounts/${s.id}`, {method: 'PATCH', json: {label: f.label.trim()}});
  toast('已保存'); await loadAccounts(true);
}
const badge = (s) => `<span class="badge ${st(s).c}"><span class="dot ${st(s).c} ${st(s).pulse ? 'pulse' : ''}"></span>${st(s).t}</span>`;
function avatar(s, cls = '') {
  const letter = esc((s.name || s.label || '?').trim().slice(0, 1));
  if (s.wxid && s.backend) return `<img class="avatar ${cls}" src="/a/${s.id}/api/avatar?username=${encodeURIComponent(s.wxid)}" onerror="this.outerHTML='<div class=&quot;avatar ${cls}&quot;>${letter}</div>'">`;
  return `<div class="avatar ${cls}">${letter}</div>`;
}

let accounts = [];
let pollTimer = null;
async function loadAccounts(fresh = false) {
  try {
    accounts = (await api('/api/console/accounts' + (fresh ? '?fresh=1' : ''))).accounts;
    renderSide();
    window.dispatchEvent(new Event('accounts'));
  } catch (e) { /* 401 已跳转;网络抖动下次再试 */ }
}
const acct = (id) => accounts.find((a) => a.id === id);

// ---------------- 侧边栏 ----------------
const MENU = [
  [null, 'overview', '概览', '◉'],
  [null, 'chats', '消息', '💬'],
  [null, 'desktop', '扫码与桌面', '🖥'],
  ['机器人', 'bot', '机器人与规则', '🤖'],
  ['机器人', 'schedule', '定时任务', '⏰'],
  ['机器人', 'ai', 'AI 模型与知识库', '🧠'],
  ['机器人', 'faq', '业务词库', '📇'],
  ['机器人', 'persona', '人设与画像', '🎭'],
  ['机器人', 'battle', '战斗模式', '⚔️'],
  ['发送', 'send', '发送设置', '⚡'],
  ['发送', 'direct', '直发测试', '✉️'],
  ['对外接口', 'api', '发送接口', '⌘'],
  ['对外接口', 'webhook', 'Webhook 订阅', '🔗'],
  ['语音', 'voices', '音色与复刻', '🎙'],
  ['语音', 'voicereply', '语音回复', '🔊'],
  ['语音', 'voicecall', '语音通话', '📞'],
  ['内容', 'moments', '朋友圈', '🖼'],
  ['设置', 'settings', '配置导入导出', '⚙️'],
];
// 还没重做成新页面时,回退到旧版页面(经代理嵌入)
const LEGACY = {
  bot: ['/', '机器人与规则'], schedule: ['/', '定时任务'], ai: ['/', 'AI 模型与知识库'], settings: ['/', '配置导入导出'],
  persona: ['/personalization', '人设与画像'], battle: ['/battle', '战斗模式'],
  direct: ['/direct-send', '直发测试'], voices: ['/direct-send', '音色与复刻'], voicereply: ['/direct-send', '语音回复'],
  api: ['/send-curl', '发送接口'], moments: ['/moments', '朋友圈'],
};
// 页面模块(pages/*.js)注册到这里:WXPAGES[菜单 key] = async (view, 账号id) => {...}
window.WXPAGES = window.WXPAGES || {};
function renderSide() {
  const r = route();
  $('#navHome').classList.toggle('active', r.page === 'home');
  const g = $('#navGlobal'); if (g) g.classList.toggle('active', r.page === 'global');
  $('#acctList').innerHTML = accounts.length ? accounts.map((s) => {
    const on = r.id === s.id;
    let h = `<a class="acct ${on ? 'active' : ''}" href="#/a/${s.id}">
      <div class="avatar-wrap">${avatar(s, 'sm')}<span class="dot ${st(s).c}"></span></div>
      <div class="grow"><div class="name ellipsis">${esc(nm(s))}</div><div class="sub ellipsis">${esc(s.label && s.name ? s.name : st(s).t)}</div></div></a>`;
    if (on) {
      let group = undefined;
      h += '<div class="nav">';
      for (const [g, key, label, ico] of MENU) {
        if (g !== group) { if (g) h += `<div class="nav-group">${g}</div>`; group = g; }
        h += `<a href="#/a/${s.id}/${key === 'overview' ? '' : key}" class="${(r.sub || 'overview') === key ? 'active' : ''}"><span class="ico">${ico}</span>${label}</a>`;
      }
      h += '</div>';
    }
    return h;
  }).join('') : '<div class="faint small" style="padding:6px 8px">还没有微信，点「＋ 添加」</div>';
}

// ---------------- 路由 ----------------
function route() {
  const p = location.hash.replace(/^#\/?/, '').split('/').filter(Boolean);
  if (!p.length) return {page: 'home'};
  if (p[0] === 'add') return {page: 'add'};
  if (p[0] === 'global') return {page: 'global', sub: p[1] || 'voices'};
  if (p[0] === 'a') return {page: 'acct', id: p[1], sub: p[2] || 'overview'};
  return {page: 'home'};
}
let cleanup = [];
function onLeave(fn) { cleanup.push(fn); }
function setTop(title, actions = '') { $('#topTitle').innerHTML = title; $('#topActions').innerHTML = actions; }
async function render() {
  cleanup.forEach((f) => { try { f(); } catch (e) { /**/ } }); cleanup = [];
  $$('.modal-bg, .lightbox').forEach((el) => el.remove());     // 换页时关掉上一页没关的弹窗
  $('#app').classList.remove('side-open');
  const r = route(); renderSide();
  const view = $('#view'); view.className = 'content'; view.innerHTML = '';
  if (r.page === 'home') return pageHome(view);
  if (r.page === 'add') return pageAdd(view);
  if (r.page === 'global') return (window.WXPAGES.global || pageHome)(view);
  if (!acct(r.id)) { if (!accounts.length) await loadAccounts(); if (!acct(r.id)) { location.hash = '#/'; return; } }
  const fn = {overview: pageAccount, chats: pageChats, desktop: pageDesktop, send: pageSend}[r.sub] || window.WXPAGES[r.sub];
  if (fn) return fn(view, r.id);
  if (LEGACY[r.sub]) return pageLegacy(view, r.id, r.sub);
  location.hash = `#/a/${r.id}`;
}
window.addEventListener('hashchange', render);

// ---------------- 总览 ----------------
function pageHome(view) {
  setTop('<h1>总览</h1>', `<button class="btn" id="scanBtn">扫描已有容器</button><a class="btn primary" href="#/add">＋ 添加微信</a>`);
  $('#scanBtn').onclick = (e) => busy(e.currentTarget, async () => {
    const d = await api('/api/console/scan', {method: 'POST'}); toast(d.added ? `纳入了 ${d.added} 个微信` : '没有发现新的微信容器'); await loadAccounts(true);
  });
  const sel = new Set();
  const draw = () => {
    const n = (k) => accounts.filter((a) => k.includes(a.state)).length;
    for (const id of [...sel]) if (!accounts.some((a) => a.id === id)) sel.delete(id);
    const all = accounts.length && sel.size === accounts.length;
    view.innerHTML = `<div class="page">
      <div class="grid cols-4" style="margin-bottom:18px">
        ${[['微信总数', accounts.length, ''], ['在线', n(['online']), 'var(--brand-d)'], ['需要处理', n(['login_failed', 'need_enter', 'need_login', 'keys_missing', 'wechat_down', 'missing', 'error']), '#a5700c'], ['已停止', n(['stopped']), 'var(--text-3)']]
          .map(([l, v, c]) => `<div class="card stat"><div class="n" style="color:${c || 'inherit'}">${v}</div><div class="l">${l}</div></div>`).join('')}
      </div>
      ${accounts.length ? `<div class="card bulk-bar">
        <label class="row" style="gap:8px;cursor:pointer"><input type="checkbox" id="selAll" ${all ? 'checked' : ''}> 全选</label>
        <span class="muted small grow">${sel.size ? `已选 ${sel.size} 个微信` : '勾选卡片左上角可以批量启停或删除'}</span>
        <button class="btn sm primary" data-bulk="start" ${sel.size ? '' : 'disabled'}>启动</button>
        <button class="btn sm" data-bulk="restart" ${sel.size ? '' : 'disabled'}>重启</button>
        <button class="btn sm danger" data-bulk="stop" ${sel.size ? '' : 'disabled'}>停止</button>
      </div>` : ''}
      <div class="grid cols-3">${accounts.map((a) => cardHtml(a, sel.has(a.id))).join('')}
        <a class="card acct-card add" href="#/add"><div class="plus">＋</div><div style="font-weight:600">添加微信</div><div class="small faint">新建一个容器，扫码登录</div></a>
      </div></div>`;
    bindCardActions(view);
    $$('[data-uptime]', view).forEach((b) => b.onclick = () => showUptime(acct(b.dataset.uptime)).catch((e) => toast(e.message, 'err')));
    $$('[data-note]', view).forEach((b) => b.onclick = () => editNote(acct(b.dataset.note)).catch((e) => toast(e.message, 'err')));
    $$('[data-sel]', view).forEach((c) => c.onchange = () => { c.checked ? sel.add(c.dataset.sel) : sel.delete(c.dataset.sel); draw(); });
    const sa = $('#selAll', view);
    if (sa) sa.onchange = () => { sel.clear(); if (sa.checked) accounts.forEach((a) => sel.add(a.id)); draw(); };
    $$('[data-bulk]', view).forEach((b) => b.onclick = () => bulk(b, b.dataset.bulk));
  };
  const OPN = {start: '启动', stop: '停止', restart: '重启'};
  async function bulk(btn, op) {
    const picked = accounts.filter((a) => sel.has(a.id));
    const todo = picked.filter((a) => op === 'start' ? !isUp(a) : op === 'stop' ? isUp(a) : a.state !== 'missing');
    if (!todo.length) return toast(op === 'start' ? '选中的都已经在运行' : op === 'stop' ? '选中的都已经停止' : '没有可重启的', 'err');
    if (op !== 'start' && !await modal({title: `${OPN[op]} ${todo.length} 个微信？`, danger: op === 'stop', ok: OPN[op],
      body: `<p>${todo.map((a) => esc(nm(a))).join('、')}</p><p class="muted small">${op === 'stop'
        ? '会停掉整个容器：微信下线、机器人不回复、定时任务不执行。登录状态保留：启动后微信停在「进入微信」页，控制台会自动点进去，一般不用重新扫码。'
        : '容器重启约需 1 分钟，期间这些微信收不到消息。'}</p>`})) return;
    await busy(btn, async () => {
      const r = await Promise.allSettled(todo.map((a) => api(`/api/console/accounts/${a.id}/action`, {method: 'POST', json: {op}})));
      const bad = r.map((x, i) => x.status === 'rejected' ? `${nm(todo[i])}：${x.reason.message}` : '').filter(Boolean);
      bad.length ? toast(`${todo.length - bad.length} 个成功；失败 ${bad.join('；')}`, 'err') : toast(`已${OPN[op]} ${todo.length} 个`);
      sel.clear(); await sleep(1500); await loadAccounts(true);
    });
  }
  draw(); window.addEventListener('accounts', draw); onLeave(() => window.removeEventListener('accounts', draw));
}
const dur = (sec) => {
  sec = Math.max(0, Math.floor(sec || 0));
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  return d ? `${d}天${h}时` : h ? `${h}时${m}分` : m ? `${m}分` : `${sec}秒`;
};
const KIND_T = {login: '需要重新登录', process: '微信进程退出'};
const fmtDT = (t) => { const d = new Date(t * 1000), p = (n) => String(n).padStart(2, '0'); return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`; };
function uptimeLine(s) {
  const u = s.uptime; if (!u) return '';
  const cur = u.state === 'up' ? `稳定在线 <b>${dur(u.streak_secs)}</b>` : u.state === 'off' ? `<span class="faint">已停机（不算掉线）</span>` : `<span style="color:#a5700c">当前离线</span>`;
  return `<div class="small muted uptime-line" data-uptime="${s.id}" title="点开看掉线明细" style="cursor:pointer;margin-bottom:6px">${cur} · 掉线 ${u.drops} 次 · 重新登录 ${u.relogins} 次${u.availability != null ? ` · 可用率 ${(u.availability * 100).toFixed(1)}%` : ''}</div>`;
}
async function showUptime(s) {
  const r = await api(`/api/console/accounts/${s.id}/uptime`);
  const u = r.summary;
  if (!u) return toast('还没有统计数据，稍等一会儿', 'err');
  const evs = r.events.map((e) => e.type === 'stop'
    ? `<tr><td>${fmtDT(e.t)}</td><td><span class="badge">停机</span></td><td>容器已停止（手动停机，不算掉线）</td><td>${e.up_secs ? '此前连续在线 ' + dur(e.up_secs) : ''}</td></tr>`
    : e.type === 'resume'
    ? `<tr><td>${fmtDT(e.t)}</td><td><span class="badge">启动</span></td><td>容器重新启动，已在线</td><td>停机 ${dur(e.off_secs)}</td></tr>`
    : e.type === 'drop'
    ? `<tr><td>${fmtDT(e.t)}</td><td><span class="badge red">掉线</span></td><td>${esc((STATE[e.state] || {}).t || e.state)}（${KIND_T[e.kind] || ''}）</td><td>此前连续在线 ${dur(e.up_secs)}</td></tr>`
    : `<tr><td>${fmtDT(e.t)}</td><td><span class="badge green">恢复</span></td><td>${(e.kinds || []).includes('login') ? '重新登录成功' : '恢复在线'}</td><td>离线 ${dur(e.down_secs)}</td></tr>`).join('');
  await modal({title: `${nm(s)} · 在线稳定性`, cancel: '', ok: '关闭', body: `
    <div class="grid cols-4" style="margin-bottom:12px">${[
      ['当前连续在线', u.state === 'up' ? dur(u.streak_secs) : u.state === 'off' ? '已停机' : '离线中'], ['最长连续在线', dur(u.longest_secs)],
      ['掉线 / 重新登录', `${u.drops} / ${u.relogins} 次`], ['可用率', u.availability != null ? (u.availability * 100).toFixed(2) + '%' : '-']]
      .map(([l, v]) => `<div class="card stat"><div class="n" style="font-size:18px">${v}</div><div class="l">${l}</div></div>`).join('')}</div>
    <p class="muted small">统计从 ${fmtDT(u.tracked_since)} 开始（每 20 秒采样一次；累计在线 ${dur(u.up_secs)}，离线 ${dur(u.down_secs)}）。掉线原因：${Object.entries(u.by_kind).map(([k, n]) => `${KIND_T[k]} ${n} 次`).join('，')}。手动停机 ${u.stops || 0} 次、共 ${dur(u.off_secs)}，停机和控制台自己停机的时段都不计入掉线和可用率。</p>
    <div style="max-height:300px;overflow:auto">${evs ? `<table class="tbl" style="width:100%"><tbody>${evs}</tbody></table>` : '<div class="empty">还没有掉线记录 👍</div>'}</div>`});
}
const WX_EMOJI = '微笑 撇嘴 色 发呆 酷 流泪 害羞 闭嘴 睡觉 大哭 尴尬 发怒 调皮 呲牙 惊讶 难过 囧 抓狂 吐 偷笑 愉快 白眼 傲慢 困 惊恐 憨笑 悠闲 咒骂 疑问 嘘 晕 衰 骷髅 敲打 再见 擦汗 抠鼻 鼓掌 坏笑 右哼哼 鄙视 委屈 快哭了 阴险 亲亲 可怜 笑脸 生病 脸红 笑哭 恐惧 失望 无语 嘿哈 捂脸 奸笑 机智 皱眉 耶 吃瓜 加油 汗 天啊 Emm 社会社会 旺柴 好的 打脸 哇 翻白眼 666 让我看看 叹气 苦涩 裂开 嘴唇 爱心 心碎 拥抱 强 差劲 握手 胜利 抱拳 勾引 拳头 ok 合十 啤酒 咖啡 蛋糕 玫瑰 凋谢 刀 炸弹 便便 月亮 太阳 庆祝 礼物 红包 發 福 烟花 爆竹 猪头 跳跳 发抖 转圈'.split(' ');
// 文件名 → 微信里实际的表情代码(多数同名)
const WX_CODE = {'睡觉': '睡', '笑哭': '破涕为笑', 'ok': 'OK'};
const WX_BYCODE = Object.fromEntries(WX_EMOJI.map((n) => [WX_CODE[n] || n, n]));
const emjImg = (n, code) => `<img class="wxe" src="/ui/emoji/${encodeURIComponent(n)}.png" alt="[${code || n}]" title="[${code || n}]" draggable="false">`;
// 文本里的 [微笑] 渲染成微信表情图(输入是 esc 之后的 html)
const withEmoji = (h) => h.replace(/\[([^\[\]\s<>&]{1,8})\]/g, (m, c) => WX_BYCODE[c] ? emjImg(WX_BYCODE[c], c) : m);
const isUp = (s) => !['stopped', 'missing'].includes(s.state);
function cardHtml(s, checked = false) {
  const chips = [];
  if (s.state === 'online' || s.state === 'keys_missing') {
    chips.push(`<span class="badge ${s.bot_running ? 'green' : ''}">机器人 ${s.bot_running ? '运行中' : '已停止'}</span>`);
    chips.push(`<span class="badge ${s.send_mode === 'direct' ? 'blue' : ''}">${s.send_mode === 'direct' ? '直发' : '界面发送'}</span>`);
    if (s.direct && s.direct.version) chips.push(`<span class="badge">微信 ${esc(s.direct.version.split(' ')[0])}</span>`);
  }
  let act = '';
  if (s.state === 'stopped') act = `<button class="btn sm primary" data-op="start" data-id="${s.id}">启动</button>`;
  else if (s.state === 'need_login') act = `<a class="btn sm primary" href="#/a/${s.id}/desktop">去扫码</a>`;
  else if (s.state === 'need_enter') act = `<button class="btn sm primary" data-op="enter_wechat" data-id="${s.id}">进入微信</button>`;
  else if (s.state === 'login_failed') act = `<a class="btn sm danger" href="#/a/${s.id}/desktop">去看看</a>`;
  else if (s.state === 'wechat_down') act = `<button class="btn sm primary" data-op="restart_wechat" data-id="${s.id}">重启微信</button>`;
  else if (s.state === 'keys_missing') act = `<a class="btn sm primary" href="#/a/${s.id}">刷新密钥</a>`;
  const power = s.state === 'missing' ? '' : isUp(s)
    ? `<button class="btn sm ghost" data-op="stop" data-id="${s.id}" data-label="${esc(nm(s))}" title="停止这个微信的容器">停止</button>`
    : (s.state === 'stopped' ? '' : `<button class="btn sm primary" data-op="start" data-id="${s.id}">启动</button>`);
  const remove = `<button class="btn sm ghost danger" data-rm="${s.id}" data-label="${esc(nm(s))}" title="删除这个微信和它的容器">删除</button>`;
  return `<div class="card acct-card${checked ? ' picked' : ''}">
    <div class="top"><input type="checkbox" class="acct-sel" data-sel="${s.id}" ${checked ? 'checked' : ''} title="选中后可批量启停">${avatar(s, 'lg')}<div class="grow"><div class="row" style="gap:4px"><h2 class="ellipsis">${esc(nm(s))}</h2><button class="note-btn" data-note="${s.id}" title="${s.label ? '改备注' : '加备注'}">✎</button></div>
      <div class="muted small ellipsis">${s.label && s.name ? esc(s.name) + ' · ' : ''}${esc(s.wxid || '未登录')}</div></div>${badge(s)}</div>
    <div class="meta">${uptimeLine(s)}<div class="small muted" style="margin-bottom:8px">${esc(st(s).hint)}</div><div class="chips">${chips.join('')}</div></div>
    <div class="actions"><a class="btn sm" href="#/a/${s.id}">进入</a><a class="btn sm" href="#/a/${s.id}/chats">消息</a>${act}<span class="grow"></span>${power}${remove}</div></div>`;
}
function removeBody() {
  return '<p class="muted small">会停掉并删除这个微信的容器，从总览里去掉。登录数据还在数据卷里，之后用「扫描已有容器」纳不回来。</p>'
    + '<label class="row" style="margin-top:12px"><input type="checkbox" name="purge"> 同时删除数据卷（登录状态、聊天记录、密钥全部清空，不能恢复）</label>';
}
async function removeAccount(id, label) {
  const f = await modal({title: `删除「${label}」和它的容器？`, danger: true, ok: '删除', body: removeBody()});
  if (!f) return false;
  await api(`/api/console/accounts/${id}${f.purge ? '?purge=1' : ''}`, {method: 'DELETE'});
  toast('已删除');
  await loadAccounts(true);
  return true;
}
function bindCardActions(root) {
  $$('[data-op]', root).forEach((b) => b.onclick = async () => {
    if (b.dataset.op === 'stop' && !await modal({title: `停止「${b.dataset.label}」？`, danger: true, ok: '停止',
      body: '<p class="muted small">会停掉整个容器：微信下线、机器人不回复、定时任务不执行。登录状态保留：启动后微信停在「进入微信」页，控制台会自动点进去，一般不用重新扫码。</p>'})) return;
    return busy(b, async () => {
    await api(`/api/console/accounts/${b.dataset.id}/action`, {method: 'POST', json: {op: b.dataset.op}});
    toast('已执行'); await sleep(1500); loadAccounts(true);
  });
  });
  $$('[data-rm]', root).forEach((b) => b.onclick = () => busy(b, () => removeAccount(b.dataset.rm, b.dataset.label)));
}

// ---------------- 添加微信 ----------------
function pageAdd(view) {
  setTop('<h1>添加微信</h1>');
  let step = 1, id = null, timer = null;
  onLeave(() => clearInterval(timer));
  const steps = () => `<div class="steps">${['创建', '扫码登录', '读取密钥', '完成'].map((t, i) =>
    `<div class="step ${i + 1 === step ? 'on' : i + 1 < step ? 'done' : ''}"><span class="n">${i + 1 < step ? '✓' : i + 1}</span>${t}</div>`).join('')}</div>`;
  const draw = (inner) => { view.innerHTML = `<div class="page" style="max-width:880px">${steps()}${inner}</div>`; };
  draw(`<div class="card card-body stack">
      <h2>新建一个微信</h2>
      <div class="muted">会新建一个独立的容器（独立的微信、数据和机器人），创建后在下一步用手机扫码登录。</div>
      <div class="field"><label>备注（可不填，登录后默认显示微信昵称）</label><input class="input" id="label" placeholder="例如：客服号、小号 3" maxlength="30"></div>
      <div class="row"><button class="btn primary" id="go">创建</button><span class="faint small">第一次创建要拉镜像，可能要一会儿</span></div></div>`);
  $('#label').focus();
  $('#go').onclick = (e) => busy(e.currentTarget, async () => {
    const label = $('#label').value.trim();
    const d = await api('/api/console/accounts', {method: 'POST', json: {label}});
    id = d.id; await loadAccounts(true); step = 2; waitLogin();
  });
  function waitLogin() {
    draw(`<div class="card"><div class="card-head"><h2>用手机微信扫码登录</h2><span id="ws" class="badge amber"><span class="dot amber pulse"></span>等待容器启动…</span></div>
      <div class="vnc-wrap" style="height:520px;border-radius:0 0 12px 12px;overflow:hidden" id="vnc"><div class="empty" style="color:#aab">容器启动中，大约 20～60 秒…</div></div></div>`);
    let shown = false;
    timer = setInterval(async () => {
      await loadAccounts(true); const s = acct(id); if (!s) return;
      if (s.backend && !shown) { shown = true; $('#vnc').innerHTML = await vncIframe(id); }
      $('#ws').outerHTML = `<span id="ws">${badge(s)}</span>`;
      if (s.logged_in) { clearInterval(timer); step = 3; readKeys(); }
    }, 3000);
  }
  async function watchKeys(aid, prog, logEl) {
    await A(aid, '/api/keys/refresh', {method: 'POST'});
    for (let i = 0; i < 80; i++) {
      await sleep(1500);
      const g = await A(aid, '/api/keys/progress').catch(() => null);
      if (!g) continue;
      if (prog) prog.textContent = g.total ? `已获取 ${g.have}/${g.total}` + (g.missing.length ? `，还缺：${g.missing.join('、')}` : '，齐全') : '正在开始…';
      if (logEl) logEl.textContent = (g.log || []).join('\n');
      if (!g.running && i > 1) return g;
    }
    throw new Error('超时');
  }
  async function readKeys() {
    draw(`<div class="card card-body stack"><div class="row"><span class="spinner"></span><h2>登录成功，正在读取数据库密钥</h2></div>
      <div class="muted">会往这个微信自己的「文件传输助手」发一条文字和一条语音，并打开公众号列表。这些消息可以删掉。</div>
      <div id="kprog" class="muted"></div>
      <pre class="mono" id="klog" style="white-space:pre-wrap;background:var(--gray-50);padding:12px;border-radius:8px;min-height:60px"></pre></div>`);
    try {
      await sleep(8000);
      await watchKeys(id, $('#kprog'), $('#klog'));
    } catch (e) { $('#klog').textContent = '读取密钥失败：' + e.message + '\n可以稍后在账号概览里点「刷新密钥」重试。'; }
    step = 4;
    draw(`<div class="card card-body stack" style="align-items:flex-start"><h2>✓ 添加完成</h2>
      <div class="muted">机器人默认已启动。接下来可以在「机器人与规则」「人设与画像」里配置。</div>
      <a class="btn primary" href="#/a/${id}">打开这个微信</a></div>`);
    loadAccounts(true);
  }
}

// ---------------- 账号概览 ----------------
function pageAccount(view, id) {
  const draw = () => {
    const s = acct(id); if (!s) return;
    setTop(`<div class="row">${avatar(s, 'sm')}<h1 class="ellipsis">${esc(nm(s))}</h1>${badge(s)}</div>`, '<button class="btn" id="noteTop">✎ 备注</button>');
    $('#noteTop').onclick = () => editNote(s).catch((e) => toast(e.message, 'err'));
    const d = s.direct || {};
    const caps = ['revoke:撤回', 'voice:语音条', 'quote:引用', 'at:@提醒'].map((x) => { const [k, l] = x.split(':'); return `<span class="badge ${d[k] ? 'green' : ''}">${d[k] ? '✓' : '–'} ${l}</span>`; }).join('');
    const tip = st(s).hint ? `<div class="callout ${s.state === 'online' ? 'green' : st(s).c === 'red' ? 'red' : 'amber'}">${esc(st(s).hint)}</div>` : '';
    view.innerHTML = `<div class="page stack" style="gap:16px">
      <div class="card"><div class="card-body row gap-16" style="align-items:center">
        ${avatar(s, 'lg')}<div class="grow"><h2>${esc(s.name || nm(s))}</h2><div class="muted small">${s.label ? '备注「' + esc(s.label) + '」 · ' : ''}${esc(s.wxid || '未登录')} · 容器 ${esc(s.container)}</div></div>
        <div class="row wrap">${stateActions(s)}</div></div>${tip ? `<div style="padding:0 20px 18px">${tip}</div>` : ''}</div>
      <div class="grid cols-2">
        <div class="card"><div class="card-head"><h2>微信与密钥</h2></div><div class="card-body">
          <dl class="kv"><dt>微信进程</dt><dd>${s.wechat_running ? '运行中' : '未运行'}</dd>
          <dt>登录</dt><dd>${s.logged_in ? '已登录' : '未登录'}</dd>
          <dt>数据库密钥</dt><dd>${s.keys_ready ? '<span class="badge green">齐全</span>' : '<span class="badge amber">缺</span>'}</dd>
          <dt>图片密钥</dt><dd>${s.img_ready ? '<span class="badge green">有</span>' : '<span class="badge amber">没有（看不了收到的图）</span>'}</dd></dl>
          <div class="row wrap" style="margin-top:14px"><button class="btn sm" id="keyBtn">刷新密钥</button><button class="btn sm" id="imgKeyBtn">抓图片密钥</button></div>
          <div id="kprog" class="muted small" style="margin-top:8px"></div></div></div>
        <div class="card"><div class="card-head"><h2>机器人</h2><label class="switch"><input type="checkbox" id="botSw" ${s.bot_running ? 'checked' : ''}><span></span></label></div>
          <div class="card-body"><div class="muted small" style="margin-bottom:12px">${s.bot_running ? '正在监听新消息并按规则/人设自动回复' : '已停止：不会自动回复'}</div>
          <div class="row wrap"><a class="btn sm" href="#/a/${id}/bot">机器人与规则</a><a class="btn sm" href="#/a/${id}/persona">人设与画像</a></div></div></div>
        <div class="card"><div class="card-head"><h2>发送</h2><span class="badge ${s.send_mode === 'direct' ? 'blue' : ''}">${s.send_mode === 'direct' ? '直发' : '界面发送'}</span></div>
          <div class="card-body"><dl class="kv"><dt>微信版本</dt><dd>${esc(d.version || '未适配')}</dd><dt>直发</dt><dd>${d.supported ? (d.attached ? '已连接' : '支持，未连接') : '这个版本/架构不支持'}</dd></dl>
          <div class="chips" style="margin:12px 0">${caps}</div><a class="btn sm" href="#/a/${id}/send">发送设置</a></div></div>
        <div class="card"><div class="card-head"><h2>容器</h2><span class="badge">${esc(s.container_state || '-')}</span></div>
          <div class="card-body"><dl class="kv"><dt>容器名</dt><dd class="mono">${esc(s.container)}</dd><dt>镜像</dt><dd class="mono ellipsis" title="${esc(s.image || '')}">${esc(s.image || '-')}</dd>
          <dt>启动于</dt><dd>${s.started_at ? new Date(s.started_at).toLocaleString('zh-CN', {hour12: false}) : '-'}</dd><dt>来源</dt><dd>${s.managed ? '控制台创建' : '已有容器（纳入管理）'}</dd></dl>
          <div class="row wrap" style="margin-top:14px">
            <button class="btn sm" data-op="restart_wechat">重启微信</button><button class="btn sm" data-op="restart">重启容器</button>
            ${s.container_state === 'running' ? '<button class="btn sm" data-op="stop">停止</button>' : '<button class="btn sm primary" data-op="start">启动</button>'}
            <span class="grow"></span><button class="btn sm ghost" id="renameBtn">备注</button><button class="btn sm danger" id="rmBtn">删除</button></div></div></div>
      </div></div>`;
    bind(s);
  };
  const bind = (s) => {
    $$('[data-op]', view).forEach((b) => b.onclick = async () => {
      const op = b.dataset.op;
      if ((op === 'stop' || op === 'restart' || op === 'restart_wechat') && !await modal({title: b.textContent + '？', body: op === 'restart_wechat' ? '微信会退出再启动，之后要点一次「进入微信」（或扫码）。机器人中断一两分钟。' : '这个微信的机器人会中断。', ok: b.textContent})) return;
      busy(b, async () => { await api(`/api/console/accounts/${id}/action`, {method: 'POST', json: {op}}); toast('已执行'); await sleep(2000); loadAccounts(true); });
    });
    $('#keyBtn').onclick = (e) => busy(e.currentTarget, async () => {
      const g = await watchKeys(id, $('#kprog'), null);
      toast(g.ok ? `密钥齐全（${g.have}/${g.total}）` : `已获取 ${g.have}/${g.total}，还缺：${(g.missing || []).join('、')}`, g.ok ? 'ok' : 'err');
      loadAccounts(true);
    });
    $('#imgKeyBtn').onclick = (e) => busy(e.currentTarget, async () => {
      toast('会自动点开几个会话让微信显示图片，约半分钟…');
      const d = await A(id, '/api/keys/capture_img', {method: 'POST', json: {force: true}}); toast(d.ok ? '图片密钥已保存' : '没抓到：' + d.key, d.ok ? 'ok' : 'err'); loadAccounts(true);
    });
    $('#botSw').onchange = async (e) => {
      try { await A(id, e.target.checked ? '/api/bot/start' : '/api/bot/stop', {method: 'POST'}); toast(e.target.checked ? '机器人已启动' : '机器人已停止'); loadAccounts(true); }
      catch (x) { toast(x.message, 'err'); e.target.checked = !e.target.checked; }
    };
    $('#renameBtn').onclick = () => editNote(s).catch((e) => toast(e.message, 'err'));
    $('#rmBtn').onclick = async () => {
      if (await removeAccount(id, nm(s))) location.hash = '#/';
    };
  };
  draw(); window.addEventListener('accounts', draw); onLeave(() => window.removeEventListener('accounts', draw));
}
function stateActions(s) {
  if (s.state === 'stopped') return `<button class="btn primary" data-op="start">启动</button>`;
  if (s.state === 'need_login') return `<a class="btn primary" href="#/a/${s.id}/desktop">去扫码</a><button class="btn" data-op="enter_wechat">进入微信</button>`;
  if (s.state === 'need_enter') return `<button class="btn primary" data-op="enter_wechat">进入微信</button><a class="btn" href="#/a/${s.id}/desktop">看桌面</a>`;
  if (s.state === 'login_failed') return `<a class="btn primary" href="#/a/${s.id}/desktop">打开桌面处理</a><button class="btn" data-op="enter_wechat">再试一次进入微信</button>`;
  if (s.state === 'wechat_down') return `<button class="btn primary" data-op="restart_wechat">重启微信</button>`;
  return `<a class="btn" href="#/a/${s.id}/chats">打开消息</a><a class="btn" href="#/a/${s.id}/desktop">桌面</a>`;
}

// ---------------- 扫码与桌面 ----------------
let vncPw = null;
async function vncIframe(id) {
  if (vncPw === null) { try { vncPw = (await api('/api/console/vnc')).password || ''; } catch (e) { vncPw = ''; } }
  const q = new URLSearchParams({autoconnect: '1', resize: 'scale', reconnect: '1', reconnect_delay: '2000', path: `a/${id}/websockify`});
  if (vncPw) q.set('password', vncPw);
  return `<iframe src="/novnc/vnc.html?${q}" allow="clipboard-read; clipboard-write"></iframe>`;
}
async function pageDesktop(view, id) {
  const s = acct(id);
  setTop(`<div class="row">${avatar(s, 'sm')}<h1>扫码与桌面</h1>${badge(s)}</div>`,
    `<button class="btn" data-op="enter_wechat">进入微信</button><button class="btn" data-op="restart_wechat">重启微信</button>`);
  view.className = 'content flush';
  view.innerHTML = `<div class="callout blue" style="border-radius:0">这是这个微信所在容器的桌面。没登录时会显示二维码，用手机微信扫码；重启微信后点「进入微信」。</div><div class="vnc-wrap" id="vnc"></div>`;
  $('#vnc').innerHTML = await vncIframe(id);
  $$('#topActions [data-op]').forEach((b) => b.onclick = () => busy(b, async () => {
    await api(`/api/console/accounts/${id}/action`, {method: 'POST', json: {op: b.dataset.op}}); toast('已执行'); loadAccounts(true);
  }));
}

// ---------------- 发送设置 ----------------
async function pageSend(view, id) {
  const s = acct(id);
  setTop(`<div class="row">${avatar(s, 'sm')}<h1>发送设置</h1></div>`);
  view.innerHTML = '<div class="page"><div class="empty"><span class="spinner" style="margin:auto"></span></div></div>';
  let mode, ds;
  try { [mode, ds] = await Promise.all([A(id, '/api/send_mode'), A(id, '/api/direct/status').catch(() => ({}))]); }
  catch (e) { view.innerHTML = `<div class="page"><div class="callout red">${esc(e.message)}</div></div>`; return; }
  const can = !!ds.supported;
  const sw = (k, t, d) => `<div class="setting"><div class="grow"><div class="t">${t}</div><div class="d">${d}</div></div><label class="switch"><input type="checkbox" data-k="${k}" ${mode[k] ? 'checked' : ''}><span></span></label></div>`;
  view.innerHTML = `<div class="page stack" style="max-width:820px;gap:16px">
    <div class="card"><div class="card-head"><h2>发送方式</h2>${can ? '<span class="badge green">本机微信支持直发</span>' : '<span class="badge amber">本机微信不支持直发</span>'}</div><div class="card-body stack">
      <div class="seg" id="modeSeg"><button data-m="ui">界面自动化</button><button data-m="direct">直发</button></div>
      <div class="muted small">机器人回复、定时消息、发送接口都按这里走，改了立即生效。<b>直发</b>在微信进程里直接调用发送函数：一条约 0.1 秒，不抢桌面，还能撤回、真 @、引用回复、发语音条（arm64 + 微信 4.1.13）。<b>界面自动化</b>模拟鼠标键盘，任何版本都能用，较慢。</div>
      ${sw('fallback', '直发失败时改用界面发送', '只在「确定没发出」（没连上、没登录、版本不支持）时回退；结果不确定时不回退，避免重复发送')}
    </div></div>
    <div class="card"><div class="card-head"><h2>群聊与画图</h2><span class="faint small">需要直发 + 微信 4.1.13，做不到时照常发文字</span></div><div class="card-body">
      ${sw('group_quote', '群里回复时引用对方那句话', '第一条回复引用触发它的那条消息')}
      ${sw('group_at', '群里多人说话时 @ 要回答的人', '最近 10 分钟有两人以上在说话时，第一条回复 @ 对方（对方收到「有人@我」）')}
      ${sw('draw_quote', '画图时引用对方的请求', '发图前那句「在画了」引用对方要图的消息')}
    </div></div>
    <div class="card"><div class="card-head"><h2>直发能力</h2></div><div class="card-body">
      <dl class="kv"><dt>微信版本</dt><dd>${esc(ds.version || '未适配')}</dd><dt>连接</dt><dd>${ds.attached ? '已连接' : '未连接'}${ds.logged_in ? ' · 已登录' : ''}</dd></dl>
      <div class="chips" style="margin-top:12px">${['revoke:撤回', 'voice:语音条', 'quote:引用回复', 'at:@提醒'].map((x) => { const [k, l] = x.split(':'); return `<span class="badge ${ds[k] ? 'green' : ''}">${ds[k] ? '✓' : '–'} ${l}</span>`; }).join('')}</div>
      <div class="row" style="margin-top:14px"><a class="btn sm" href="#/a/${id}/direct">直发测试</a><a class="btn sm" href="#/a/${id}/voices">音色与复刻</a></div></div></div></div>`;
  // ---------- 防风控与发送节奏 ----------
  const paceBox = document.createElement('div');
  paceBox.className = 'card'; paceBox.id = 'paceCard';
  $('.page', view).insertBefore(paceBox, $('.page', view).children[1]);
  const NUM = (k, label, step, unit, hint) => `<div class="field"><label>${label}</label>
      <div class="row" style="gap:6px"><input class="input" type="number" step="${step}" data-h="${k}" style="max-width:120px"><span class="small muted">${unit}</span></div>
      ${hint ? `<div class="small faint" style="margin-top:2px">${hint}</div>` : ''}</div>`;
  const RANGE = (a, b, label, unit, hint) => `<div class="field"><label>${label}</label>
      <div class="row" style="gap:6px"><input class="input" type="number" step="0.5" data-h="${a}" style="max-width:100px"><span class="muted">～</span>
      <input class="input" type="number" step="0.5" data-h="${b}" style="max-width:100px"><span class="small muted">${unit}</span></div>
      ${hint ? `<div class="small faint" style="margin-top:2px">${hint}</div>` : ''}</div>`;
  let hz = null, vrate = 0.5;
  async function loadPace() {
    try {
      const [h, vr] = await Promise.all([A(id, '/api/bot/humanize'), A(id, '/api/voice_reply').catch(() => ({}))]);
      hz = h; vrate = vr.rate == null ? 0.5 : vr.rate; drawPace();
    } catch (e) { paceBox.innerHTML = `<div class="card-body"><div class="callout red">读取防风控设置失败：${esc(e.message)}</div></div>`; }
  }
  function drawPace() {
    paceBox.innerHTML = `<div class="card-head"><h2>防风控与发送节奏</h2><span class="faint small">机器人下一轮就生效</span></div>
      <div class="card-body stack">
        <div class="callout amber"><div>微信会把「同一时刻给很多人发消息」「大量合成语音条」当成机器行为。这里的限制对机器人回复、定时、推送、发送接口都生效；「直发测试」里手动发的不受限。</div></div>
        <div class="grid cols-2">
          ${RANGE('pace_other_min', 'pace_other_max', '发给另一个人：和上一条至少隔', '秒（随机）', '同一时刻不连着发给好几个人')}
          ${RANGE('pace_same_min', 'pace_same_max', '同一个人连着发：间隔', '秒（随机）', '一条回复拆成几段时用')}
        </div>
        <div class="field"><label>语音条触发比例 <span class="vc-val" id="hzRateT"></span></label>
          <input type="range" id="hzRate" min="0" max="100" step="5" value="${Math.round(vrate * 100)}">
          <div class="small faint">本来要发语音时，只有这个比例真发语音条，其余改发文字；对方点名要语音不打折。和「语音回复」页是同一个设置。</div></div>
        <details class="hz-more"><summary>拟人化（默认关，按需打开）</summary><div class="stack" style="margin-top:12px">
          <div class="small muted">打字延迟：回复前按字数等一会儿再发，像真人在打字。「最长」填 0 = 关闭。</div>
          <div class="grid cols-3">
            ${NUM('per_char', '每个字', '0.05', '秒')}
            ${NUM('base', '基础', '0.5', '秒')}
            ${NUM('jitter', '随机浮动', '0.05', '（0～1）', '0.3 = 上下浮动 30%')}
          </div>
          <div class="grid cols-2">${RANGE('min', 'cap', '打字时间范围', '秒', '最长为 0 时不延迟')}
            <div class="field"><label>深夜时段（打字变慢）</label><div class="row wrap hz-night" style="gap:6px">
              <input class="input" type="number" step="1" data-h="night_start"><span class="muted">点到</span>
              <input class="input" type="number" step="1" data-h="night_end"><span class="muted">点，慢</span>
              <input class="input" type="number" step="0.1" data-h="night_factor"><span class="muted">倍</span></div>
              <div class="small faint" style="margin-top:2px">1 倍 = 不变慢</div></div></div>
          <div class="grid cols-2">${RANGE('settle_min', 'settle_max', '等对方说完的时间（倍数）', '倍', '每批随机取一个倍数，1～1 = 不随机')}
            ${RANGE('battle_gap_min', 'battle_gap_max', '战斗模式两次回击间隔', '秒')}</div>
          <div class="grid cols-3">${NUM('battle_hourly_cap', '战斗每小时回击软上限', '1', '次', '超过后间隔变 3 倍；0 = 不限')}</div>
        </div></details>
        <div class="row"><button class="btn primary" id="hzSave">保存</button><button class="btn ghost" id="hzReset">恢复默认</button><span class="small faint" id="hzDirty"></span></div>
      </div>`;
    $$('[data-h]', paceBox).forEach((i) => { i.value = hz.values[i.dataset.h]; i.oninput = () => { $('#hzDirty').textContent = '有改动，记得保存'; }; });
    const rt = () => { $('#hzRateT').textContent = $('#hzRate').value + '%'; };
    rt(); $('#hzRate').oninput = () => { rt(); $('#hzDirty').textContent = '有改动，记得保存'; };
    $('#hzSave').onclick = (e) => busy(e.currentTarget, async () => {
      const values = {}; $$('[data-h]', paceBox).forEach((i) => { values[i.dataset.h] = i.value; });
      hz.values = (await A(id, '/api/bot/humanize', {method: 'POST', json: {values}})).values;
      const r = +$('#hzRate').value / 100;
      if (Math.abs(r - vrate) > 1e-6) { await A(id, '/api/voice_reply', {method: 'POST', json: {global: {rate: r}}}); vrate = r; }
      drawPace(); toast('已保存');
    });
    $('#hzReset').onclick = (e) => busy(e.currentTarget, async () => {
      if (!await modal({title: '恢复默认？', body: '<p class="muted small">发送间隔恢复成 换人 20～45 秒 / 同一人 2～5 秒，拟人化全部关闭；语音条比例不变。</p>', ok: '恢复默认'})) return;
      hz.values = (await A(id, '/api/bot/humanize', {method: 'POST', json: {reset: true}})).values;
      drawPace(); toast('已恢复默认');
    });
  }
  loadPace();
  const seg = () => $$('#modeSeg button').forEach((b) => b.classList.toggle('on', b.dataset.m === mode.mode));
  seg();
  const save = async (patch) => { try { mode = Object.assign(mode, await A(id, '/api/send_mode', {method: 'POST', json: patch})); seg(); toast('已保存'); loadAccounts(true); } catch (e) { toast(e.message, 'err'); } };
  $$('#modeSeg button').forEach((b) => b.onclick = () => { if (b.dataset.m === 'direct' && !can && !confirm('这个微信不支持直发，选了也会回退到界面发送。继续？')) return; save({mode: b.dataset.m}); });
  $$('[data-k]', view).forEach((i) => i.onchange = () => save({[i.dataset.k]: i.checked}));
}

// ---------------- 旧版页面 ----------------
function pageLegacy(view, id, key) {
  const [path, title] = LEGACY[key]; const s = acct(id);
  setTop(`<div class="row">${avatar(s, 'sm')}<h1>${esc(title)}</h1><span class="faint small ellipsis">旧版页面</span></div>`,
    `<a class="btn sm ghost" href="/a/${id}${path}" target="_blank">新窗口打开 ↗</a>`);
  view.className = 'content flush';
  view.innerHTML = `<iframe class="frame" src="/a/${id}${path}"></iframe>`;
}

// ---------------- 消息 ----------------
function fmtTime(ts) {
  if (!ts) return ''; const d = new Date(ts * 1000), now = new Date();
  const hm = d.toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit', hour12: false});
  if (d.toDateString() === now.toDateString()) return hm;
  const y = new Date(now); y.setDate(now.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return '昨天 ' + hm;
  return `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}
async function pageChats(view, id) {
  const s = acct(id);
  setTop(`<div class="row">${avatar(s, 'sm')}<h1>消息</h1>${badge(s)}</div>`);
  view.className = 'content flush';
  view.innerHTML = `<div class="chat" id="chat">
    <div class="chat-list"><div class="search"><input class="input" id="q" placeholder="搜索会话"></div><div class="chat-items" id="items"><div class="empty"><span class="spinner" style="margin:auto"></span></div></div></div>
    <div class="chat-pane" id="pane"><div class="empty" style="margin:auto"><div class="big">💬</div>选择左边的会话</div></div></div>`;
  let sessions = [], cur = null, quote = null, sig = '';
  let selMode = false, sel = new Set(), lastMs = [];
  const P = (p) => `/a/${id}${p}`;
  let listSig = '';
  async function loadSessions() {
    try {
      const next = await A(id, '/api/sessions');
      // 列表没变就别重画:重画会让每一行的头像重新请求。
      const sig = next.map((x) => [x.username, x.summary, x.last_timestamp, x.unread, x.pinned ? 1 : 0].join('\t')).join('\n');
      if (sig === listSig) return;
      listSig = sig; sessions = next; drawList();
    } catch (e) { $('#items').innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
  }
  function sessionRow(x) {
    if (x.category === 'folder') return `<div class="chat-item" data-folder="1">
      <div class="avatar" style="display:grid;place-items:center;background:var(--gray-100);font-size:18px">订</div>
      <div class="grow"><div class="row"><span class="n grow ellipsis">${esc(x.name)}</span><span class="t">${fmtTime(x.last_timestamp)}</span></div>
      <div class="row"><span class="s grow ellipsis">${esc(x.summary || '')}</span>${x.unread ? `<span class="unread">${x.unread > 99 ? '99+' : x.unread}</span>` : ''}</div></div></div>`;
    return `<div class="chat-item ${x.pinned ? 'pinned' : ''} ${cur && cur.username === x.username ? 'active' : ''}" data-u="${esc(x.username)}">
      <img class="avatar" src="${P('/api/avatar?username=' + encodeURIComponent(x.username))}" onerror="this.style.visibility='hidden'">
      <div class="grow"><div class="row"><span class="n grow ellipsis">${x.pinned ? '<span class="pin" title="置顶">📌</span>' : ''}${esc(x.name || x.username)}</span><span class="t">${fmtTime(x.last_timestamp)}</span></div>
      <div class="row"><span class="s grow ellipsis">${esc(x.summary || '')}</span>${x.unread ? `<span class="unread">${x.unread > 99 ? '99+' : x.unread}</span>` : ''}</div></div>
      <button class="greet-btn pin-btn" data-p="${esc(x.username)}" title="${x.pinned ? '取消置顶' : '置顶'}">${x.pinned ? '📍' : '📌'}</button>
      <button class="greet-btn" data-g="${esc(x.username)}" title="打招呼：可空直接发，或先写想说的内容再生成">👋</button></div>`;
  }
  function drawList() {
    const q = $('#q').value.trim().toLowerCase();
    const match = (x) => !q || (x.name || '').toLowerCase().includes(q) || (x.username || '').includes(q);
    const list = sessions.filter((x) => x.category === 'folder' ? (x.children || []).some(match) || match(x) : match(x));
    $('#items').innerHTML = list.map(sessionRow).join('') || '<div class="empty">没有会话</div>';
    $$('.chat-item').forEach((el) => el.onclick = () => {
      if (el.dataset.folder) { const f = sessions.find((x) => x.category === 'folder'); if (f) openFolder(f); return; }
      open(sessions.find((x) => x.username === el.dataset.u));
    });
    $$('.greet-btn[data-g]').forEach((el) => el.onclick = (e) => { e.stopPropagation(); greet(sessions.find((x) => x.username === el.dataset.g)); });
    $$('.pin-btn').forEach((el) => el.onclick = (e) => { e.stopPropagation(); togglePin(el.dataset.p); });
  }
  async function togglePin(u) {
    const x = sessions.find((y) => y.username === u) || sessions.flatMap((y) => y.children || []).find((y) => y.username === u);
    if (!x) return;
    try {
      const r = await A(id, '/api/session/pin', {method: 'POST', json: {username: u, pinned: !x.pinned}});
      toast((x.pinned ? '已取消置顶' : '已置顶') + (r.synced ? '（已同步微信）' : '（仅后台，微信里未改：' + (r.error || '直发不可用') + '）'), r.synced ? 'ok' : 'err');
      listSig = ''; loadSessions();
    } catch (e) { toast('置顶失败：' + e.message, 'err'); }
  }
  function openFolder(f) {
    cur = null;
    $('#pane').innerHTML = `<div class="chat-head"><b>${esc(f.name)}</b><span class="faint small">${(f.children || []).length} 个</span></div>
      <div class="chat-items" id="folderItems" style="overflow:auto"></div>`;
    const box = $('#folderItems');
    box.innerHTML = (f.children || []).map(sessionRow).join('') || '<div class="empty">没有</div>';
    $$('.chat-item', box).forEach((el) => el.onclick = () => open(f.children.find((x) => x.username === el.dataset.u)));
    $$('.pin-btn', box).forEach((el) => el.onclick = (e) => { e.stopPropagation(); togglePin(el.dataset.p); });
    $$('.greet-btn[data-g]', box).forEach((el) => el.onclick = (e) => { e.stopPropagation(); greet((f.children || []).find((x) => x.username === el.dataset.g)); });
  }
  async function greet(x) {
    if (!x) return;
    const f = await modal({title: `打招呼 · ${esc(x.name || x.username)}`,
      body: `<p class="muted small">留空就让 AI 按最近聊天和人设生成一句；也可以写你想说的意思，它据此发。</p>
        <textarea class="input" id="greetHint" rows="3" placeholder="可空。例如：问问周末有没有空"></textarea>`, ok: '发送'});
    if (!f) return;
    toast('生成并发送中…');
    try {
      const r = await A(id, '/api/greet', {method: 'POST', json: {chat: x.username, hint: (f.greetHint || '').trim()}});
      toast(r.ok ? (r.verified ? '已确认发送' : '已提交微信') + (r.message ? '：' + String(r.message).slice(0, 30) : '')
        : '未发送：' + (r.message || r.reason || '失败'), r.ok ? 'ok' : 'err');
    } catch (e) { toast('打招呼出错：' + e.message, 'err'); }
  }
  $('#q').oninput = drawList;
  function open(x) {
    cur = x; quote = null; sig = ''; selMode = false; sel = new Set(); lastMs = []; drawList(); $('#chat').classList.add('open');
    $('#pane').innerHTML = `<div class="chat-head"><button class="btn ghost sm menu-btn" id="back">←</button><img class="avatar sm" src="${P('/api/avatar?username=' + encodeURIComponent(x.username))}" onerror="this.style.visibility='hidden'">
      <div class="grow"><b class="ellipsis">${esc(x.name || x.username)}</b><div class="faint small mono">${esc(x.username)}</div></div>
      ${x.is_group ? '<button class="btn sm" id="atBtn">@ 成员</button>' : ''}<button class="btn sm" id="selBtn" title="多选消息,合并转发">☑ 多选</button></div>
      <div class="msgs" id="msgs"><div class="empty"><span class="spinner" style="margin:auto"></span></div></div>
      <div class="selbar" id="selbar" style="display:none"></div>
      <div class="compose"><div id="qbar"></div><textarea id="text" placeholder="输入消息，Enter 发送，Shift+Enter 换行；图片/文件可直接粘贴或拖进来"></textarea>
      <input type="file" id="imgFile" accept="image/*" style="display:none"><input type="file" id="fileFile" multiple style="display:none">
      <div class="row"><button class="btn sm ghost" id="imgBtn" title="发图片">🖼️ 图片</button><button class="btn sm ghost" id="fileBtn" title="发文件(也可以直接把文件拖进聊天窗口，或粘贴)">📎 文件</button><button class="btn sm ghost" id="emjBtn" title="插入微信表情">😊 表情</button><span class="faint small grow" id="sendHint">${s.send_mode === 'direct' ? '直发' : '界面发送'} · 可粘贴/拖入图片和文件 · 群里写「@成员名」会变成真 @（直发）</span><button class="btn primary" id="sendBtn">发送</button></div></div>`;
    $('#back').onclick = () => $('#chat').classList.remove('open');
    $('#selBtn').onclick = () => setSel(!selMode);
    $('#msgs').addEventListener('click', async (e) => {      // 语音「转文字」:点一次转一次,结果后台缓存
      const a = e.target.closest('[data-vt]'); if (!a || a.dataset.busy) return;
      a.dataset.busy = '1'; const old = a.textContent; a.textContent = '转换中…';
      try {
        const r = await A(id, '/api/voice_text', {method: 'POST', json: {chat: cur.username, id: +a.dataset.vt}});
        if (!r.ok) throw new Error(r.error || '转换失败');
        const d = document.createElement('div'); d.className = 'vtxt'; d.textContent = r.text; a.replaceWith(d);
        loadMsgs(true);
      } catch (err) { toast('语音转文字失败：' + err.message, 'err'); a.textContent = old; delete a.dataset.busy; }
    });
    $('#msgs').onclick = (e) => {
      if (!selMode) return;
      const row = e.target.closest('.msg[data-lid]'); if (!row) return;
      const k = row.dataset.lid; if (sel.has(k)) sel.delete(k); else sel.add(k);
      drawSel(); loadMsgs(true);
    };
    const ta = $('#text');
    ta.onkeydown = (e) => {
      if (atPop.open && atKey(e)) return;                  // @ 列表打开时,方向键/回车/Tab/Esc 先给列表
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
    };
    ta.oninput = () => { if (cur && cur.is_group) atCheck(); };
    ta.onclick = () => { if (cur && cur.is_group) atCheck(); };
    $('#sendBtn').onclick = send;
    // 图片:粘贴 / 拖拽 / 点按钮选文件
    ta.addEventListener('paste', (e) => {
      const items = (e.clipboardData && e.clipboardData.items) || [];
      for (const it of items) {
        if (it.type && it.type.startsWith('image/')) { const f = it.getAsFile(); if (f) { e.preventDefault(); sendImage(f); return; } }
        if (it.kind === 'file') { const f = it.getAsFile(); if (f) { e.preventDefault(); sendFiles([f]); return; } }
      }
    });
    const pane = $('#pane');
    const hasFiles = (e) => e.dataTransfer && [...(e.dataTransfer.types || [])].includes('Files');
    pane.ondragover = (e) => { e.preventDefault(); if (hasFiles(e)) pane.classList.add('dropping'); };
    pane.ondragleave = (e) => { if (!pane.contains(e.relatedTarget)) pane.classList.remove('dropping'); };
    pane.ondrop = (e) => {
      pane.classList.remove('dropping');
      const fs = e.dataTransfer ? [...(e.dataTransfer.files || [])] : [];
      if (fs.length) { e.preventDefault(); sendFiles(fs); }
    };
    $('#fileBtn').onclick = () => $('#fileFile').click();
    $('#fileFile').onchange = (ev) => { const fs = [...ev.target.files]; ev.target.value = ''; if (fs.length) sendFiles(fs, true); };
    $('#imgBtn').onclick = () => $('#imgFile').click();
    // 表情面板:像手机一样贴在输入框下面把消息往上顶;连点可连发多个,点输入框/发送/Esc/再点按钮收起
    const closeEmj = () => { const o = $('#emjPop'); if (o) { o.remove(); $('#emjBtn').classList.remove('on'); } };
    $('#emjBtn').onclick = () => {
      if ($('#emjPop')) return closeEmj();
      const pop = document.createElement('div'); pop.id = 'emjPop';
      pop.innerHTML = WX_EMOJI.map((n) => `<button type="button" class="emj" data-e="${n}" title="[${WX_CODE[n] || n}]">${emjImg(n)}</button>`).join('');
      pop.onclick = (e) => {
        const b = e.target.closest('[data-e]'); if (!b) return;
        const t = $('#text'), code = `[${WX_CODE[b.dataset.e] || b.dataset.e}]`, i = t.selectionStart ?? t.value.length, j = t.selectionEnd ?? i;
        t.value = t.value.slice(0, i) + code + t.value.slice(j); t.selectionStart = t.selectionEnd = i + code.length;   // 不抢焦点,面板保持打开
      };
      $('.compose').appendChild(pop); $('#emjBtn').classList.add('on');
      const m = $('#msgs'); if (m) m.scrollTop = m.scrollHeight;
    };
    ta.addEventListener('mousedown', closeEmj);
    ta.addEventListener('keydown', (e) => { if (e.key === 'Escape' || (e.key === 'Enter' && !e.shiftKey && !e.isComposing)) closeEmj(); });
    $('#sendBtn').addEventListener('click', closeEmj);
    $('#imgFile').onchange = (ev) => { const f = ev.target.files[0]; if (f) sendImage(f); ev.target.value = ''; };
    if ($('#atBtn')) $('#atBtn').onclick = () => {           // 按钮:插入一个 @ 并打开列表
      const pos = ta.selectionStart, v = ta.value, pre = pos > 0 && !/\s/.test(v[pos - 1]) ? ' ' : '';
      ta.value = v.slice(0, pos) + pre + '@' + v.slice(pos);
      ta.focus(); ta.selectionStart = ta.selectionEnd = pos + pre.length + 1; atCheck();
    };
    atPop.members = null;
    loadMsgs(true);
  }

  // ---------- 群里输入 @ 弹出成员列表 ----------
  const atPop = {open: false, members: null, list: [], idx: 0, start: -1};
  const memberName = (m) => m.group_nick || m.name || m.nick_name || m.wxid;
  async function atMembers() {
    if (atPop.members) return atPop.members;
    try { atPop.members = (await A(id, `/api/groups/${encodeURIComponent(cur.username)}/members`)).filter((m) => m.wxid && m.wxid !== acct(id).wxid); }
    catch (e) { atPop.members = []; toast('读不到群成员：' + e.message, 'err'); }
    return atPop.members;
  }
  function atQuery() {
    // 光标前最近的 @,中间没有空白;@ 前面是开头或空白(避免把邮箱里的 @ 当成提及)
    const ta = $('#text'); if (!ta) return null;
    const pos = ta.selectionStart, before = ta.value.slice(0, pos);
    const at = before.lastIndexOf('@');
    if (at < 0) return null;
    const q = before.slice(at + 1);
    if (/\s/.test(q) || q.length > 20) return null;
    if (at > 0 && !/\s/.test(before[at - 1])) return null;
    return {start: at, q};
  }
  async function atCheck() {
    const hit = atQuery();
    if (!hit) return atClose();
    const ms = await atMembers();
    const q = hit.q.toLowerCase();
    atPop.list = ms.filter((m) => !q || [m.group_nick, m.name, m.nick_name, m.remark, m.wxid].some((v) => (v || '').toLowerCase().includes(q))).slice(0, 8);
    atPop.start = hit.start; atPop.idx = Math.min(atPop.idx, Math.max(0, atPop.list.length - 1));
    atDraw();
  }
  function atDraw() {
    let el = $('#atPop');
    if (!el) { el = document.createElement('div'); el.id = 'atPop'; el.className = 'at-pop'; $('.compose').prepend(el); }
    el.hidden = false;
    atPop.open = true;
    el.innerHTML = atPop.list.length ? atPop.list.map((m, i) => `<div class="at-item ${i === atPop.idx ? 'on' : ''}" data-i="${i}">
        <img class="avatar sm" src="${P('/api/avatar?username=' + encodeURIComponent(m.wxid))}" onerror="this.style.visibility='hidden'">
        <span class="grow ellipsis">${esc(memberName(m))}</span>${m.group_nick && m.name && m.group_nick !== m.name ? `<span class="faint small ellipsis">${esc(m.name)}</span>` : ''}</div>`).join('')
      : '<div class="at-empty faint small">没有匹配的群成员</div>';
    $$('.at-item', el).forEach((it) => {
      it.onmousedown = (e) => { e.preventDefault(); atPick(+it.dataset.i); };   // mousedown:不让输入框先失焦
    });
    const on = $('.at-item.on', el); if (on) on.scrollIntoView({block: 'nearest'});
  }
  function atClose() { atPop.open = false; atPop.idx = 0; const el = $('#atPop'); if (el) el.hidden = true; }
  function atPick(i) {
    const m = atPop.list[i]; if (!m) return atClose();
    const ta = $('#text'), pos = ta.selectionStart, v = ta.value;
    const ins = '@' + memberName(m) + ' ';
    ta.value = v.slice(0, atPop.start) + ins + v.slice(pos);
    ta.selectionStart = ta.selectionEnd = atPop.start + ins.length;
    ta.focus(); atClose();
  }
  function atKey(e) {
    if (e.isComposing) return false;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (!atPop.list.length) return false;
      e.preventDefault();
      atPop.idx = (atPop.idx + (e.key === 'ArrowDown' ? 1 : -1) + atPop.list.length) % atPop.list.length;
      atDraw(); return true;
    }
    if ((e.key === 'Enter' || e.key === 'Tab') && atPop.list.length) { e.preventDefault(); atPick(atPop.idx); return true; }
    if (e.key === 'Escape') { e.preventDefault(); atClose(); return true; }
    return false;
  }
  const atOutside = (e) => { if (atPop.open && !e.target.closest('#atPop') && e.target.id !== 'text') atClose(); };
  document.addEventListener('mousedown', atOutside);
  onLeave(() => document.removeEventListener('mousedown', atOutside));

  // 文字里的 <a href="http…">文字</a>(微信团队的客服回复常有)显示成可点的链接;其余照常转义
  const linkify = (text) => esc(text || '').replace(/&lt;a\s+href=&quot;(https?:\/\/.+?)&quot;\s*&gt;(.*?)&lt;\/a&gt;/gi,
    (_, u, t) => `<a href="${u}" target="_blank" rel="noopener noreferrer">${t || u}</a>`);
  const safeUrl = (u) => /^https?:\/\//i.test(u || '') ? esc(u) : '';
  function cardHtml(a) {
    // 公众号图文 / 链接卡片 / 微信团队的安全提醒
    const arts = (a.articles || []).filter((x) => x.title);
    if (arts.length > 1) {
      return `<div class="msg-card">${arts.map((x) => `<div class="mc-row">${safeUrl(x.url)
        ? `<a href="${safeUrl(x.url)}" target="_blank" rel="noopener noreferrer">${esc(x.title)}</a>` : esc(x.title)}${x.digest && !x.digest.includes(x.title) ? `<div class="mc-des">${esc(x.digest)}</div>` : ''}</div>`).join('')}</div>`;
    }
    const u = safeUrl(a.url);
    return `<div class="msg-card"><div class="mc-title">${esc(a.title || '链接')}</div>
      ${a.des ? `<div class="mc-des">${esc(a.des)}</div>` : ''}
      ${u ? `<a class="mc-link" href="${u}" target="_blank" rel="noopener noreferrer">详情 ↗</a>` : ''}</div>`;
  }
  // 表情图床地址有的只有 http(vweixinf.tc.qq.com 的 https 证书对不上),控制台是 https,浏览器直接加载会被拦;统一走后端代取。
  const emojiSrc = (u) => /^https?:\/\//i.test(u || '') ? esc(P('/api/emoji?u=' + encodeURIComponent(u))) : '';
  // 撤回的消息:灰字说明 + 把被撤回的内容(图片/视频封面/表情)还原显示出来(文字已拼在说明里)
  function revokedMedia(m) {
    const q = `chat=${encodeURIComponent(cur.username)}&id=${m.revoke_local_id || m.local_id}`;
    if (m.revoke_image) return `<img class="revoked" src="${P('/api/msgimage?' + q)}" onclick="lightbox(this.src)" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'faint small',textContent:'[撤回的图片已不在本地]'}))">`;
    if (m.revoke_video) return `<img class="revoked" src="${P('/api/msgvideothumb?' + q)}" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'faint small',textContent:'[撤回的视频已不在本地]'}))">`;
    const u = m.revoke_emoji_url ? emojiSrc(m.revoke_emoji_url) : '';
    if (u) return `<img class="revoked emoji" src="${u}" alt="表情" onclick="lightbox(this.src)" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'faint small',textContent:'[撤回的表情已失效]'}))">`;
    return '';
  }
  function renderMsg(m) {
    if (m.type === 10000) {
      const media = m.revoke ? revokedMedia(m) : '';
      if (media) return `<div class="sys revoke-box"><div>${esc(m.content)}</div>${media}</div>`;
      return `<div class="sys">${esc(m.content)}</div>`;
    }
    if ((m.type === 47 || m.category === 'sticker') && m.emoji_url) {
      const u = emojiSrc(m.emoji_url);
      if (u) return `<div class="msg ${m.is_self ? 'self' : ''}">${m.is_self ? '' : `<img class="avatar sm" src="${P('/api/avatar?username=' + encodeURIComponent(m.sender || cur.username))}" onerror="this.style.visibility='hidden'">`}
        <img class="emoji" src="${u}" alt="表情" onclick="lightbox(this.src)" onerror="this.replaceWith('[表情]')"></div>`;
    }
    let body;
    if (m.type === 3) body = `<img src="${P(`/api/msgimage?chat=${encodeURIComponent(cur.username)}&id=${m.local_id}`)}" onclick="lightbox(this.src)" onerror="this.replaceWith('[图片]')">`;
    else if (m.type === 34) body = `<audio controls preload="none" src="${P(`/api/msgvoice?chat=${encodeURIComponent(cur.username)}&id=${m.local_id}`)}" style="height:32px;max-width:220px"></audio><div class="faint small">${esc(m.content)}</div>${m.voice_transcript ? `<div class="vtxt">${esc(m.voice_transcript)}</div>` : `<a class="vlink" data-vt="${m.local_id}">转文字</a>`}`;
    else if (m.type === 50) body = `<span class="call-rec">📞 ${esc(String(m.content || '[通话]').replace(/^\[(语音通话|通话)\]\s*/, '') || '通话')}</span>`;
    else if (m.type === 43) {
      const vq = `chat=${encodeURIComponent(cur.username)}&id=${m.local_id}`;
      body = `<div class="vid-box" data-vid="${P('/api/msgvideo?' + vq)}"><img src="${P('/api/msgvideothumb?' + vq)}" onerror="this.replaceWith('[视频]')"><span class="vid-play">▶</span></div><div class="faint small">视频 · 点击播放</div>`;
    }
    else if (m.type === 48 && m.location) {
      const L = m.location, q = L.lat != null ? `https://uri.amap.com/marker?position=${L.lng},${L.lat}&name=${encodeURIComponent(L.name || L.address || '')}` : '';
      body = `<div class="loc-card">📍 <b>${esc(L.name || L.address || '位置')}</b>${L.address && L.name ? `<div class="faint small">${esc(L.address)}</div>` : ''}${L.category ? `<div class="faint small">${esc(L.category.replace(/:/g, ' · '))}${L.price ? ' · 人均¥' + esc(L.price) : ''}${L.hours ? ' · ' + esc(L.hours) : ''}</div>` : ''}${q ? `<a href="${q}" target="_blank" rel="noopener">在地图中打开</a>` : ''}</div>`;
    }
    else if (m.category === 'pat') return `<div class="sys">👋 ${esc(m.content)}</div>`;
    else if (m.category === 'merged' && m.meta && m.meta.items) {
      body = `<div class="merged-card"><b>${esc(m.meta.title || '聊天记录')}</b>${m.meta.items.slice(0, 6).map((i) => `<div class="faint small">${esc(i.name)}：${esc(i.text)}</div>`).join('')}${m.meta.count > 6 ? `<div class="faint small">… 共 ${m.meta.count} 条</div>` : ''}</div>`;
    }
    else if (m.meta && m.meta.nickname && m.content.startsWith('[视频号]')) {
      body = `<div class="loc-card">🎬 <b>${esc(m.meta.nickname)}</b>${m.meta.desc ? `<div class="faint small">${esc(m.meta.desc)}</div>` : ''}${m.meta.duration ? `<div class="faint small">视频号 · ${m.meta.duration}秒</div>` : ''}</div>`;
    }
    else if (m.article && !m.refer) body = cardHtml(m.article);
    else body = withEmoji(linkify(m.content || `[${m.type_name || m.type}]`));
    if (m.refer) body += `<div class="refer">${esc((m.refer.displayname ? m.refer.displayname + '：' : '') + (m.refer.content || ''))}</div>`;
    const who = cur.is_group && !m.is_self ? `<div class="who">${esc(m.sender_name || m.sender)}</div>` : '';
    const d = acct(id).direct || {};
    const canQuote = d.quote && m.local_id && m.type !== 10000;
    // 撤回:自己发的、2 分钟内、底层直发支持撤回(文件传输助手不支持,后端会兜底报错)
    const canRevoke = d.revoke && m.is_self && m.local_id && m.type !== 10000
      && (Math.floor(Date.now() / 1000) - (m.create_time || 0) < 120);
    const tools = (canQuote ? `<button class="btn ghost sm" data-q="${m.local_id}" title="引用回复">↩</button>` : '')
      + (canRevoke ? `<button class="btn ghost sm" data-rev="${m.local_id}" title="撤回（2分钟内）">⟲</button>` : '');
    const canSel = selMode && m.local_id && m.type === 1;   // 合并转发暂只支持文字消息;其它类型显示占位、不可选
    const box = !selMode ? '' : canSel ? `<span class="sel-box ${sel.has(String(m.local_id)) ? 'on' : ''}"></span>` : '<span class="sel-box off" title="暂只支持文字消息"></span>';
    return `<div class="msg ${m.is_self ? 'self' : ''} ${selMode ? 'selmode' : ''} ${canSel && sel.has(String(m.local_id)) ? 'picked' : ''}" ${canSel ? `data-lid="${m.local_id}"` : ''}>${box}${m.is_self ? '' : `<img class="avatar sm" src="${P('/api/avatar?username=' + encodeURIComponent(m.sender || cur.username))}" onerror="this.style.visibility='hidden'">`}
      <div>${who}<div class="bubble">${body}</div></div>
      ${tools && !selMode ? `<div class="msg-tools">${tools}</div>` : ''}</div>`;
  }
  async function revokeMsg(localId, btn) {
    if (!cur) return;
    if (!await modal({title: '撤回这条消息？', body: '<p class="muted small">底层撤回，仅对 2 分钟内发出的消息有效；文件传输助手不支持。</p>', ok: '撤回', danger: true})) return;
    busy(btn, async () => {
      const r = await A(id, '/api/direct/revoke', {method: 'POST', json: {chat: cur.username, local_id: Number(localId)}});
      if (r.ok === false) throw new Error(r.error || r.message || '撤回失败');
      toast('已撤回', 'ok'); loadMsgs(false); setTimeout(() => loadMsgs(false), 1200);
    });
  }
  async function playVideo(box) {
    const url = box.dataset.vid; if (!url || box.dataset.busy) return;
    box.dataset.busy = '1';
    try {
      let r = await fetch(url, {headers: {Range: 'bytes=0-0'}});
      if (!r.ok) {
        toast('这个视频还没下载到本地，正在向微信下载…');
        r = await fetch(url + '&dl=1', {headers: {Range: 'bytes=0-0'}});
        if (!r.ok) {
          // 旧版后台不认 dl=1,只回一句 not-downloaded;代理注入的脚本/标签也不要显示出来
          const raw = (await r.text().catch(() => '')).replace(/<script[\s\S]*?<\/script>/gi, '').replace(/<[^>]*>/g, '').trim();
          const why = /^not-downloaded$/i.test(raw) ? '这个微信的后台还没升级「下载未播放视频」，需要先在手机/电脑上点开看一次' : raw.replace(/^[a-z_]+: /, '');
          toast('视频下载失败：' + (why || '微信没有返回'), 'err'); return;
        }
      }
    } catch (e) { toast('视频读取失败：' + e.message, 'err'); return; } finally { delete box.dataset.busy; }
    const v = document.createElement('video');
    v.src = url; v.controls = true; v.autoplay = true; v.playsInline = true; v.className = 'vid-player';
    v.onerror = () => toast('视频播放失败（格式浏览器不支持？）', 'err');
    box.replaceWith(v);   // 消息列表没变化时不会重画,播放器保持;有新消息重画后回到缩略图
  }
  async function loadMsgs(force) {
    if (!cur) return; const u = cur.username;
    let ms; try { ms = await A(id, `/api/messages?chat=${encodeURIComponent(u)}&limit=60`); } catch (e) { return; }
    if (!cur || cur.username !== u) return;
    lastMs = ms;
    const ns = (selMode ? 'S' + [...sel].join('.') + '|' : '') + ms.map((m) => m.local_id + ':' + m.type + ':' + (m.content || '').length).join(',');
    if (ns === sig && !force) return; sig = ns;
    const box = $('#msgs'); const atBottom = force || box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    let last = 0; let h = '';
    for (const m of ms) { if (m.create_time - last > 300) h += `<div class="time-sep">${fmtTime(m.create_time)}</div>`; last = m.create_time; h += renderMsg(m); }
    box.innerHTML = h || '<div class="empty">没有消息</div>';
    $$('[data-q]', box).forEach((b) => b.onclick = () => { const m = ms.find((x) => String(x.local_id) === b.dataset.q); quote = m; drawQuote(); $('#text').focus(); });
    $$('[data-rev]', box).forEach((b) => b.onclick = () => revokeMsg(b.dataset.rev, b));
    $$('.vid-box', box).forEach((b) => b.onclick = (e) => { e.stopPropagation(); playVideo(b); });
    if (atBottom) box.scrollTop = box.scrollHeight;
  }
  function setSel(on) {
    selMode = on; sel = new Set(); drawSel(); sig = ''; loadMsgs(true);
    const b = $('#selBtn'); if (b) b.textContent = on ? '✕ 退出多选' : '☑ 多选';
  }
  function drawSel() {
    const bar = $('#selbar'); if (!bar) return;
    bar.style.display = selMode ? '' : 'none';
    $('.compose') && ($('.compose').style.display = selMode ? 'none' : '');
    bar.innerHTML = selMode ? `<span class="grow">已选 <b>${sel.size}</b> 条文字消息 · 点消息勾选（图片/语音等暂不支持合并转发）</span><button class="btn primary" id="fwdBtn" ${sel.size ? '' : 'disabled'}>合并转发</button><button class="btn" id="selCancel">取消</button>` : '';
    if (selMode) { $('#selCancel').onclick = () => setSel(false); $('#fwdBtn').onclick = (e) => forwardSel(e.currentTarget); }
  }
  async function forwardSel(btn) {
    if (!cur || !sel.size) return;
    const list = sessions.filter((x) => x.category !== 'folder' && x.username && !x.username.startsWith('__'));
    const f = await modal({title: `合并转发 ${sel.size} 条消息`,
      body: `<p class="muted small">转发给：</p><select class="input" id="fwdTo" size="10" style="width:100%;height:240px">${list.map((x) => `<option value="${esc(x.username)}">${esc(x.name || x.username)}${x.is_group ? '（群）' : ''}</option>`).join('')}</select>`, ok: '转发'});
    if (!f || !f.fwdTo) { if (f) toast('没选转发对象', 'err'); return; }
    const ids = [...sel].map(Number).sort((a, b) => a - b);
    busy(btn, async () => {
      const r = await A(id, '/api/session/forward', {method: 'POST', json: {chat: cur.username, to: f.fwdTo, local_ids: ids}});
      if (!r.ok) throw new Error(r.error || '合并转发失败');
      toast(`已合并转发 ${r.count} 条`, 'ok'); setSel(false);
    });
  }
  function drawQuote() {
    $('#qbar').innerHTML = quote ? `<div class="quote-bar"><span class="grow ellipsis">引用 ${esc(quote.sender_name || (quote.is_self ? '我' : ''))}：${esc(quote.content || '')}</span><button class="btn ghost sm" id="qx">✕</button></div>` : '';
    if (quote) $('#qx').onclick = () => { quote = null; drawQuote(); };
  }
  async function sendImage(file) {
    if (!cur || !file) return;
    if (file.size > 25 * 1024 * 1024) { toast('图片太大（>25MB）', 'err'); return; }
    const btn = $('#sendBtn'); btn.disabled = true;
    const prev = $('#sendHint') && $('#sendHint').textContent;
    if ($('#sendHint')) $('#sendHint').textContent = '上传并发送图片中…';
    try {
      const fd = new FormData();
      const name = file.name || ('paste-' + Date.now() + '.png');
      fd.append('file', file, name);
      const up = await A(id, '/api/upload', {method: 'POST', body: fd});
      if (!up.ok) throw new Error(up.error || '上传失败');
      const d = await A(id, '/api/send', {method: 'POST', json: {to: cur.name || cur.username, chat: cur.username, type: 'image', path: up.path}});
      if (d.ok === false) throw new Error(d.error || '发送失败');
      for (let i = 0; i < 40 && d.job; i++) {
        await sleep(700); const r = await A(id, `/api/send/status?job=${d.job}`).catch(() => null);
        if (r && !['queued', 'running'].includes(r.status)) { if (!r.ok && r.status !== 'done') toast('发送失败：' + sendWhy(r), 'err'); break; }
      }
      loadMsgs(false); setTimeout(() => loadMsgs(false), 1500);
    } catch (e) { toast('发图失败：' + e.message, 'err'); } finally { btn.disabled = false; if ($('#sendHint')) $('#sendHint').textContent = prev; }
  }
  // 拖进来/粘贴/选择的文件:图片走图片发送(asFile 时按文件发),视频/音频/其它文件走直发(其它文件发成文件卡片)。发之前确认一次。
  const FILE_MAX = 100 * 1024 * 1024;
  const fsize = (n) => n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.ceil(n / 1024) + ' KB';
  async function sendFiles(files, asFile = false) {
    if (!cur || !files.length) return;
    const to = cur;
    const big = files.filter((f) => f.size > FILE_MAX), ok = files.filter((f) => f.size <= FILE_MAX && f.size > 0);
    if (big.length) toast(`「${big[0].name}」超过 100MB，发不了`, 'err');
    if (!ok.length) return;
    const imgs = asFile ? [] : ok.filter((f) => f.type.startsWith('image/'));
    const others = ok.filter((f) => !imgs.includes(f));
    imgs.forEach((f) => sendImage(f));
    if (!others.length) return;
    const list = others.map((f) => `<div class="small ellipsis">📎 ${esc(f.name)} <span class="faint">· ${fsize(f.size)}</span></div>`).join('');
    if (!await modal({title: `发送 ${others.length} 个文件？`, body: `<div style="margin-bottom:6px">发给「${esc(to.name || to.username)}」：</div>${list}<div class="faint small" style="margin-top:8px">${others.some((f) => /^(video|audio)\//.test(f.type)) ? '视频会按视频发，音频会转成语音，' : ''}其它文件以文件卡片发送。</div>`, ok: '发送'})) return;
    const btn = $('#sendBtn'); btn.disabled = true;
    const hint = $('#sendHint'), prev = hint && hint.textContent;
    let okN = 0;
    try {
      for (let i = 0; i < others.length; i++) {
        const f = others[i];
        if (hint) hint.textContent = `上传并发送 ${i + 1}/${others.length}：${f.name}（${fsize(f.size)}）…`;
        try {
          const fd = new FormData();
          fd.append('chat', to.username); fd.append('name', to.name || ''); fd.append('file', f, f.name);
          if (asFile || !/^(image|video|audio)\//.test(f.type)) fd.append('as_file', '1');
          const r = await A(id, '/api/direct/send_image', {method: 'POST', body: fd});
          if (r && r.ok === false) throw new Error(sendWhy({reason: r.code}) !== r.code ? sendWhy({reason: r.code}) : (r.error || '发送失败'));
          okN++;
        } catch (e) { toast(`「${f.name}」发送失败：${e.message}`, 'err'); break; }
      }
      if (okN) toast(`已发送 ${okN} 个文件`, 'ok');
      loadMsgs(false); setTimeout(() => loadMsgs(false), 1500);
    } finally { btn.disabled = false; if (hint) hint.textContent = prev; }
  }
  const SEND_WHY = {direct_too_long: '内容太长（超过 5000 字），请拆成几条再发', direct_empty: '内容是空的', direct_bad_image: '只支持 PNG / JPG / GIF / WEBP 图片',
    direct_too_large: '文件太大', wechat_upload_failed: '微信上传失败（需要重启微信）', file_unavailable: '文件不存在'};
  const sendWhy = (r) => SEND_WHY[r.reason] || r.reason || r.status;
  async function send() {
    const t = $('#text'); const content = t.value.trim(); if (!content || !cur) return;
    const btn = $('#sendBtn'); btn.disabled = true;
    try {
      const body = {to: cur.name || cur.username, chat: cur.username, content};
      if (quote) body.quote = quote.local_id;
      const d = await A(id, '/api/send', {method: 'POST', json: body});
      const q0 = quote; t.value = ''; quote = null; drawQuote();
      for (let i = 0; i < 40 && d.job; i++) {
        await sleep(700); const r = await A(id, `/api/send/status?job=${d.job}`).catch(() => null);
        if (r && !['queued', 'running'].includes(r.status)) {
          if (!r.ok && r.status !== 'done') { toast('发送失败：' + sendWhy(r), 'err'); if (r.status === 'not_sent' && !t.value) { t.value = content; quote = q0; drawQuote(); } }
          break;
        }
      }
      loadMsgs(false); setTimeout(() => loadMsgs(false), 1500);
    } catch (e) { toast(e.message, 'err'); } finally { btn.disabled = false; t.focus(); }
  }
  loadSessions();
  const t1 = setInterval(() => loadMsgs(false), 2500), t2 = setInterval(loadSessions, 8000);
  onLeave(() => {
    clearInterval(t1); clearInterval(t2);
    // 换页时停掉还在下的图片。一张本地没有的图，请求会占住这个微信的后台，
    // 接着点定时任务、机器人规则就一直转圈。
    const box = $('#msgs');
    if (box) box.querySelectorAll('img').forEach((img) => { img.onerror = null; img.removeAttribute('src'); });
  });
}
window.lightbox = lightbox;

// ---------------- 公共组件:选择联系人/群 ----------------
// 返回 {username, name, is_group} 或 null。opts.groups=false 只列联系人;opts.title 标题
async function pickChat(id, opts = {}) {
  const [contacts, groups] = await Promise.all([A(id, '/api/contacts').catch(() => []),
    opts.groups === false ? [] : A(id, '/api/groups').catch(() => [])]);
  const items = [...groups.map((g) => ({username: g.username, name: g.name || g.username, is_group: true, sub: `群 · ${g.member_count || '?'} 人`})),
    ...contacts.map((c) => ({username: c.username, name: c.remark || c.name || c.nick_name || c.username, is_group: false, sub: c.alias || c.username}))];
  return new Promise((resolve) => {
    const bg = document.createElement('div'); bg.className = 'modal-bg';
    bg.innerHTML = `<div class="modal" style="width:min(520px,calc(100vw - 32px))"><div class="mh"><h2>${esc(opts.title || '选择联系人或群')}</h2></div>
      <div class="mb"><input class="input" placeholder="搜索名字、备注、微信号" id="pk-q"><div id="pk-l" style="max-height:52vh;overflow:auto;margin-top:10px"></div></div>
      <div class="mf"><button class="btn" data-x>取消</button></div></div>`;
    const draw = () => {
      const q = $('#pk-q', bg).value.trim().toLowerCase();
      const list = items.filter((x) => !q || x.name.toLowerCase().includes(q) || x.username.toLowerCase().includes(q) || (x.sub || '').toLowerCase().includes(q)).slice(0, 300);
      $('#pk-l', bg).innerHTML = list.map((x, i) => `<div class="chat-item" data-i="${items.indexOf(x)}" style="border-radius:8px">
        <img class="avatar sm" src="/a/${id}/api/avatar?username=${encodeURIComponent(x.username)}" onerror="this.style.visibility='hidden'">
        <div class="grow"><div class="n ellipsis">${esc(x.name)}</div><div class="s ellipsis">${esc(x.sub || '')}</div></div></div>`).join('') || '<div class="empty">没有匹配的</div>';
    };
    bg.addEventListener('click', (e) => {
      const it = e.target.closest('[data-i]');
      if (it) { bg.remove(); resolve(items[+it.dataset.i]); return; }
      if (e.target === bg || e.target.closest('[data-x]')) { bg.remove(); resolve(null); }
    });
    document.body.appendChild(bg); $('#pk-q', bg).oninput = draw; draw(); $('#pk-q', bg).focus();
  });
}

// 给页面模块用的公共工具
window.WX = {$, $$, esc, sleep, api, A, toast, modal, busy, lightbox, badge, avatar, acct: (id) => acct(id),
  accounts: () => accounts, loadAccounts, setTop, onLeave, fmtTime, pickChat, STATE};

// ---------------- 启动 ----------------
// 手机菜单:☰ 打开;点遮罩 / ✕ / 按 Esc / 点侧栏里任何链接(包括当前页,当前页不会触发换页)都关掉
const closeSide = () => $('#app').classList.remove('side-open');
$('#menuBtn').onclick = () => $('#app').classList.toggle('side-open');
$('#sideMask').onclick = closeSide;
$('#sideClose').onclick = closeSide;
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeSide(); });
$('.side').addEventListener('click', (e) => { if (e.target.closest('a[href]')) closeSide(); });
// iOS Safari 不认 user-scalable=no:拦掉双指缩放手势
document.addEventListener('gesturestart', (e) => e.preventDefault(), {passive: false});
$('#addBtn').onclick = () => { location.hash = '#/add'; };
$('#logoutBtn').onclick = async () => { await api('/api/console/logout', {method: 'POST'}).catch(() => {}); location.replace('/ui/login.html'); };
(async () => {
  try { const a = await api('/api/console/auth'); if (!a.ok) { location.replace('/ui/login.html'); return; } $('#whoami').textContent = a.user; } catch (e) { return; }
  await loadAccounts(true);
  render();
  pollTimer = setInterval(() => loadAccounts(false), 5000);
})();
