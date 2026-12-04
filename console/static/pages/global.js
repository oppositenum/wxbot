/* 微信外面的公共设置。现在先放两块：音色与复刻、大模型。
 * 某个微信自己保存过的继续用自己的；没保存过的用这里。 */
(() => {
  const {$, esc, setTop} = WX;

  const netTab = async (box) => {
    const r = await fetch('/api/console/global/net.json', {credentials: 'same-origin', cache: 'no-store'});
    const cur = r.ok ? await r.json() : {};
    box.innerHTML = `<div class="card"><div class="card-head"><h2>搜索代理</h2></div><div class="card-body">
      <div class="callout"><div>本项目对微信和大模型一律直连。只有 AI 的「联网搜索」(DuckDuckGo，国内打不开)可以单独走一个代理，这里只影响它，不影响别的任何请求。留空 = 不走代理，联网搜索会失败。</div></div>
      <div class="field" style="margin-top:10px;max-width:520px"><label>搜索代理地址</label>
        <input class="input" id="netProxy" value="${esc(cur.search_proxy || '')}" placeholder="http://192.168.110.183:7890"></div>
      <div style="margin-top:10px"><button class="btn primary" id="netSave" type="button">保存</button> <span class="muted small" id="netMsg"></span></div>
    </div></div>`;
    $('#netSave').onclick = async () => {
      const v = $('#netProxy').value.trim();
      const m = $('#netMsg');
      if (v && !/^(https?|socks5h?):\/\/\S+$/.test(v)) { m.textContent = '格式应为 http://主机:端口'; return; }
      const w = await fetch('/api/console/global/net.json', {method: 'PUT', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({search_proxy: v})});
      m.textContent = w.ok ? '已保存（各微信几秒内生效）' : '保存失败';
    };
  };

  WXPAGES.global = async (view) => {
    const tab = () => { const t = location.hash.replace(/^#\/?/, '').split('/')[1]; return t === 'ai' || t === 'net' ? t : 'voices'; };
    view.innerHTML = `<div class="page stack" style="gap:14px">
      <div class="callout blue"><div>这里的音色、复刻密钥、大模型，给所有还没单独设置过的微信用。某个微信里已经保存过自己的，仍然用它自己的，不受这里影响。</div></div>
      <div class="seg" id="gTabs">
        <button type="button" data-t="voices">音色与复刻</button>
        <button type="button" data-t="ai">大模型</button>
        <button type="button" data-t="net">网络</button>
      </div>
      <div id="gBody"></div>
    </div>`;
    const body = $('#gBody');
    let current = '';
    const show = async (name) => {
      if (name === current) return;
      current = name;
      $('#gTabs').querySelectorAll('button').forEach((b) => b.classList.toggle('on', b.dataset.t === name));
      const h = '#/global' + (name === 'voices' ? '' : '/' + name);
      if (location.hash !== h) {
        history.replaceState(null, '', h);
      }
      body.innerHTML = '<div class="empty"><span class="spinner" style="margin:auto"></span></div>';
      try {
        if (name === 'ai') await WXPAGES.ai(body, null);
        else if (name === 'net') await netTab(body);
        else await WXPAGES.voices(body, null);
      } catch (e) {
        body.innerHTML = `<div class="callout red">${esc(e.message)}</div>`;
      }
    };
    $('#gTabs').onclick = (e) => {
      const b = e.target.closest('button'); if (!b || b.dataset.t === current) return;
      show(b.dataset.t);
    };
    setTop('<h1>公共设置</h1>', '');
    await show(tab());
  };
})();
