// 业务词库(固定话术 FAQ):客服会话命中关键词就原样回固定答案(可带图片),不走大模型
(() => {
  const {$, $$, esc, A, toast, modal, busy, setTop, avatar, acct, onLeave, pickChat} = WX;

  WXPAGES.faq = async (view, id) => {
    const s = acct(id);
    setTop(`<div class="row">${avatar(s, 'sm')}<h1>业务词库</h1></div>`,
      '<button class="btn primary" id="fqAdd">＋ 新增词条</button>');
    let d = null;
    const imgUrl = (name) => `/a/${id}/api/faq/image/${encodeURIComponent(name)}`;

    async function load() {
      try { d = await A(id, '/api/faq'); } catch (e) { view.innerHTML = `<div class="page"><div class="callout red">${esc(e.message)}</div></div>`; return; }
      draw();
    }
    const chatName = (u) => (d.chat_names && d.chat_names[u]) || u;

    function draw() {
      const fb = d.fallback || 'ai';
      view.innerHTML = `<div class="page stack faq-page">
        <div class="callout blue"><div>只在下面选中的<b>客服会话/群</b>里生效:对方消息命中某个词条的关键词,就<b>原样回这条固定答案</b>(可连图片一起发),不经过大模型。
          这些会话要同时开着自动回复(在「机器人与规则」里勾上监听)。</div></div>

        <div class="card"><div class="card-head"><h2>生效的客服会话 / 群</h2><button class="btn sm" id="fqAddChat">＋ 添加会话</button></div>
          <div class="card-body">
            <div class="chips" id="fqChats">${(d.enabled_chats || []).length
              ? d.enabled_chats.map((u) => `<span class="badge">${esc(chatName(u))} <a href="#" data-rmchat="${esc(u)}">×</a></span>`).join('')
              : '<span class="faint small">还没选会话。只有加进来的会话才会用词库回复。</span>'}</div>
            <div class="setting" style="margin-top:14px"><div class="grow"><div class="t">没命中任何词条时</div>
              <div class="d">对方问的话词库里没有时怎么办。</div></div>
              <select class="input" id="fqFb" style="max-width:220px">
                <option value="ai" ${fb === 'ai' ? 'selected' : ''}>交给 AI 按人设正常回</option>
                <option value="text" ${fb === 'text' ? 'selected' : ''}>发一句固定兜底话术</option>
                <option value="none" ${fb === 'none' ? 'selected' : ''}>不自动回复(等人工)</option>
              </select></div>
            <div class="field" id="fqFbTextF" style="${fb === 'text' ? '' : 'display:none'}"><label>兜底话术</label>
              <input class="input" id="fqFbText" maxlength="500" value="${esc(d.fallback_text || '')}" placeholder="例如:这个我帮您记一下,稍后安排同事回复您。"></div>
            <div class="row" style="margin-top:6px"><button class="btn primary" id="fqSaveCfg">保存会话与兜底设置</button></div>
          </div></div>

        <div class="card"><div class="card-head"><h2>试一句</h2></div><div class="card-body row" style="gap:8px">
          <input class="input grow" id="fqTry" placeholder="输入一句对方可能问的话,看命中哪条">
          <button class="btn" id="fqTryBtn">测试</button>
        </div><div class="card-body" id="fqTryOut" style="padding-top:0"></div></div>

        <div class="card"><div class="card-head"><h2>词条</h2><span class="badge">${(d.entries || []).length} 条</span></div>
          <div class="faq-list">${(d.entries || []).length ? d.entries.map(rowHtml).join('') : '<div class="empty small">还没有词条。点右上角「新增词条」,录入问法、固定答案,需要的话挂一张图。</div>'}</div></div>
      </div>`;
      bind();
    }

    function rowHtml(e) {
      return `<div class="faq-row ${e.enabled === false ? 'off' : ''}" data-e="${esc(e.id)}">
        <label class="switch sm" title="启用/停用"><input type="checkbox" data-toggle ${e.enabled === false ? '' : 'checked'}><span></span></label>
        ${e.image ? `<img class="faq-thumb" src="${imgUrl(e.image)}" onerror="this.style.display='none'">` : ''}
        <div class="grow" style="min-width:0">
          <div class="row wrap" style="gap:4px">${(e.triggers || []).map((t) => `<span class="faq-trig">${esc(t)}</span>`).join('')}
            ${e.match === 'exact' ? '<span class="badge amber">完全一致</span>' : ''}${e.image ? '<span class="badge blue">带图</span>' : ''}${e.note ? `<span class="faint small">· ${esc(e.note)}</span>` : ''}</div>
          ${e.answer ? `<div class="faq-ans">${esc(e.answer)}</div>` : '<div class="faq-ans faint">(只发图片)</div>'}</div>
        <div class="row"><button class="btn ghost sm" data-edit>编辑</button><button class="btn ghost sm danger" data-del>删除</button></div>
      </div>`;
    }

    function bind() {
      $('#fqAdd').onclick = () => edit(null);
      $('#fqAddChat').onclick = async () => {
        const c = await pickChat(id, {title: '加一个客服会话/群', groups: true});
        if (!c) return;
        d.enabled_chats = [...new Set([...(d.enabled_chats || []), c.username])];
        d.chat_names = {...(d.chat_names || {}), [c.username]: c.name || c.username};
        draw(); toast('已加入,记得点保存');
      };
      $$('[data-rmchat]', view).forEach((a) => a.onclick = (ev) => { ev.preventDefault(); d.enabled_chats = (d.enabled_chats || []).filter((u) => u !== a.dataset.rmchat); draw(); toast('已移除,记得保存'); });
      $('#fqFb').onchange = (e) => { d.fallback = e.target.value; $('#fqFbTextF').style.display = e.target.value === 'text' ? '' : 'none'; };
      $('#fqSaveCfg').onclick = (e) => busy(e.currentTarget, async () => {
        d = await A(id, '/api/faq', {method: 'POST', json: {enabled_chats: d.enabled_chats || [], fallback: $('#fqFb').value, fallback_text: $('#fqFbText') ? $('#fqFbText').value : (d.fallback_text || '')}});
        toast('已保存'); draw();
      });
      $('#fqTryBtn').onclick = (e) => busy(e.currentTarget, async () => {
        const t = $('#fqTry').value.trim(); if (!t) return;
        const r = await A(id, '/api/faq/test', {method: 'POST', json: {text: t}});
        const h = r.hit;
        $('#fqTryOut').innerHTML = h
          ? `<div class="callout green"><div>命中「<b>${esc(h.trigger)}</b>」${h.note ? '(' + esc(h.note) + ')' : ''} → 回复:
              ${h.answer ? '<br>' + esc(h.answer) : ''}${h.image ? `<br><img class="faq-prev" src="${imgUrl(h.image)}">` : ''}</div></div>`
          : '<div class="callout amber"><div>没有命中任何词条(会走你设的「没命中」处理)。</div></div>';
      });
      $$('[data-e]', view).forEach((el) => {
        const e = d.entries.find((x) => x.id === el.dataset.e);
        el.querySelector('[data-toggle]').onchange = (ev) => saveEntries(d.entries.map((x) => x.id === e.id ? {...x, enabled: ev.target.checked} : x), ev.target.checked ? '已启用' : '已停用');
        el.querySelector('[data-edit]').onclick = () => edit(e);
        el.querySelector('[data-del]').onclick = async () => {
          if (!await modal({title: '删除这条词条?', danger: true, ok: '删除', body: `<p class="muted small">${esc((e.triggers || []).join('、'))}</p>`})) return;
          saveEntries(d.entries.filter((x) => x.id !== e.id), '已删除');
        };
      });
    }

    async function saveEntries(entries, msg) {
      try { d = await A(id, '/api/faq', {method: 'POST', json: {entries}}); toast(msg || '已保存'); draw(); }
      catch (e) { toast(e.message, 'err'); }
    }

    function edit(e) {
      const isNew = !e;
      e = e || {triggers: [], answer: '', match: 'contains', note: '', enabled: true, image: ''};
      let image = e.image || '';
      const bg = document.createElement('div'); bg.className = 'modal-bg';
      bg.innerHTML = `<div class="modal"><div class="mh"><h2>${isNew ? '新增词条' : '编辑词条'}</h2></div>
        <div class="mb stack" style="gap:12px">
          <div class="field"><label>问法 / 关键词(每行一个,对方说的话包含任意一个就命中)</label>
            <textarea class="input" id="eTrig" rows="3" placeholder="报价&#10;多少钱&#10;价格怎么算">${esc((e.triggers || []).join('\n'))}</textarea></div>
          <div class="field"><label>固定答案(文字;可留空只发图片)</label>
            <textarea class="input" id="eAns" rows="4" placeholder="我们标准版 X 元/年,企业版 Y 元/年,支持免费试用 7 天。">${esc(e.answer || '')}</textarea></div>
          <div class="field"><label>图片(命中时和文字一起发,可选)</label><div id="eImgBox"></div>
            <input type="file" accept="image/*" id="eFile" style="display:none"></div>
          <div class="row" style="gap:16px"><label class="row" style="gap:6px"><input type="checkbox" id="eExact" ${e.match === 'exact' ? 'checked' : ''}> 整句完全一致才命中</label>
            <input class="input" id="eNote" maxlength="60" style="max-width:160px" placeholder="备注(如:价格)" value="${esc(e.note || '')}"></div>
        </div>
        <div class="mf"><button class="btn" data-x>取消</button><button class="btn primary" id="eSave">保存</button></div></div>`;
      document.body.appendChild(bg);
      const close = () => bg.remove();
      const drawImg = () => {
        $('#eImgBox', bg).innerHTML = image
          ? `<div class="faq-imgedit"><img class="faq-prev" src="${imgUrl(image)}"><button class="btn sm danger" id="eImgRm">移除图片</button></div>`
          : '<button class="btn sm" id="eImgAdd">＋ 上传图片</button>';
        const add = $('#eImgAdd', bg); if (add) add.onclick = () => $('#eFile', bg).click();
        const rm = $('#eImgRm', bg); if (rm) rm.onclick = () => { image = ''; drawImg(); };
      };
      drawImg();
      $('#eFile', bg).onchange = async (ev) => {
        const file = ev.target.files[0]; if (!file) return;
        const btn = $('#eImgAdd', bg);
        try {
          if (btn) { btn.disabled = true; btn.textContent = '上传中…'; }
          const fd = new FormData(); fd.append('file', file);
          const r = await A(id, '/api/faq/image', {method: 'POST', body: fd});
          image = r.image; drawImg();
        } catch (err) { toast(err.message, 'err'); drawImg(); }
      };
      bg.querySelector('[data-x]').onclick = close;
      $('#eSave', bg).onclick = () => {
        const triggers = ($('#eTrig', bg).value || '').split('\n').map((x) => x.trim()).filter(Boolean);
        const answer = ($('#eAns', bg).value || '').trim();
        if (!triggers.length) return toast('至少填一个问法/关键词', 'err');
        if (!answer && !image) return toast('填固定答案,或至少上传一张图片', 'err');
        const entry = {id: e.id, enabled: e.enabled !== false, match: $('#eExact', bg).checked ? 'exact' : 'contains',
                       triggers, answer, image, note: ($('#eNote', bg).value || '').trim()};
        const entries = isNew ? [...(d.entries || []), entry] : d.entries.map((x) => x.id === e.id ? entry : x);
        close(); saveEntries(entries, isNew ? '已新增' : '已保存');
      };
    }

    await load();
  };
})();
