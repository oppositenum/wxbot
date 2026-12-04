/* 微信外面的公共设置。现在先放两块：音色与复刻、大模型。
 * 某个微信自己保存过的继续用自己的；没保存过的用这里。 */
(() => {
  const {$, esc, setTop} = WX;

  WXPAGES.global = async (view) => {
    const tab = () => (location.hash.replace(/^#\/?/, '').split('/')[1] === 'ai' ? 'ai' : 'voices');
    view.innerHTML = `<div class="page stack" style="gap:14px">
      <div class="callout blue"><div>这里的音色、复刻密钥、大模型，给所有还没单独设置过的微信用。某个微信里已经保存过自己的，仍然用它自己的，不受这里影响。</div></div>
      <div class="seg" id="gTabs">
        <button type="button" data-t="voices">音色与复刻</button>
        <button type="button" data-t="ai">大模型</button>
      </div>
      <div id="gBody"></div>
    </div>`;
    const body = $('#gBody');
    let current = '';
    const show = async (name) => {
      if (name === current) return;
      current = name;
      $('#gTabs').querySelectorAll('button').forEach((b) => b.classList.toggle('on', b.dataset.t === name));
      if (location.hash !== '#/global' + (name === 'ai' ? '/ai' : '')) {
        history.replaceState(null, '', '#/global' + (name === 'ai' ? '/ai' : ''));
      }
      body.innerHTML = '<div class="empty"><span class="spinner" style="margin:auto"></span></div>';
      try {
        if (name === 'ai') await WXPAGES.ai(body, null);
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
