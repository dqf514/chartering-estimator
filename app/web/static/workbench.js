/* ===================================================================
   工作台自动保存 + 自动重算

   三条不能省的规矩：
   1. **数字不在前端拼**。改完拿回服务端渲染好的 HTML 片段直接替换，
      格式化只有 Jinja 一套。前端自己拼数字 = 两套格式化器靠人肉对齐，
      改了一边另一边悄悄不对。
   2. **不重建输入区**。港口表的输入框和算出列在同一行，整表刷新会打断
      光标。所以只替换结果区/告警区，算出列按行号拷文字过去。
   3. **同一时刻只允许一个请求在飞**。700ms 防抖挡不住服务端慢：
      SQLite 的 busy_timeout 是 30 秒，请求会排队而不是快速失败。
      在飞的时候新改动只记一个「待发送」标记，回来后再补一发。

   航线 id 从页面上的 data-voyage-id 读，本文件不含任何模板语法。
   =================================================================== */
(function () {
  const VID = document.body.dataset.voyageId;
  const DELAY = 700;
  if (!VID) return;

  let timer = null;
  let inFlight = false;
  let pending = false;
  let seq = 0;

  const status = document.getElementById('save-status');

  function setStatus(text, bad) {
    if (!status) return;
    status.textContent = text || '';
    status.className = 'text-xs whitespace-nowrap '
      + (bad ? 'text-red-600 font-medium' : 'text-gray-500');
  }

  /* ---- 收集：一律在发送时从**当前 DOM** 读，不用快照。
     快照会把较早的编辑盖到较新的上面。 ---- */
  function collectRows(tbody) {
    return [...tbody.querySelectorAll('tr')].map(tr => {
      const o = {};
      tr.querySelectorAll('[data-f]').forEach(el => {
        const f = el.dataset.f;
        // 留空就留空。服务端靠 0/空区分「自动取主数据」和「显式填 0」，
        // 在这里把空串转成 0 会让「留空=自动」永久失效。
        o[f] = el.value;
      });
      return o;
    });
  }

  function buildPayload() {
    const form = document.querySelector('form[action="/quote"]');
    const el = n => form.querySelector(`[name="${n}"]`);
    const val = n => (el(n) ? el(n).value : '');
    const chk = n => !!(el(n) && el(n).checked);

    return {
      seq: ++seq,
      name: val('name'),
      vessel_id: document.getElementById('vessel-select').value,
      start_date: val('start_date'),
      start_port: val('start_port'),
      cargo_lines: collectRows(document.getElementById('cargo-body')),
      port_calls: collectRows(document.getElementById('port-body')),
      params: {
        target_margin: val('target_margin'),
        band: val('band'),
        fo_price: val('fo_price'),
        do_price: val('do_price'),
        persist: chk('persist'),
        fixes: {
          drop_first_leg: chk('drop_first_leg'),
          dedupe_port_da: chk('dedupe_port_da'),
          dedupe_cargo_claim: chk('dedupe_cargo_claim'),
          use_curve: chk('use_curve'),
        },
      },
    };
  }

  /* ---- 把服务端渲染好的片段塞回对应容器 ---- */
  function applyFragments(j) {
    const res = document.getElementById('wb-results');
    if (res && j.results) res.innerHTML = j.results;

    const ab = document.getElementById('alert-body');
    if (ab && j.alerts) {
      ab.innerHTML = j.alerts;
      const cnt = document.getElementById('alert-count');
      if (cnt) cnt.textContent = j.alert_count;
      if (typeof window.applyAlerts === 'function') window.applyAlerts();
    }

    // 算出列：按行号把文字拷进可见表格，输入框一动不动
    const holder = document.createElement('div');
    holder.innerHTML = j.legs || '';
    holder.querySelectorAll('tr').forEach(tr => {
      const row = document.querySelector(`#port-body tr[data-i="${tr.dataset.i}"]`);
      if (!row) return;
      ['c-sea', 'c-work', 'c-wait'].forEach(cls => {
        const cell = row.querySelector('.' + cls);
        const src = tr.querySelector('.' + cls);
        if (cell && src) cell.textContent = src.textContent;
      });
    });

    const lbl = document.getElementById('vessel-label');
    if (lbl && j.vessel_label) lbl.textContent = j.vessel_label;

    if (typeof window.syncExportLink === 'function') window.syncExportLink();
  }

  async function send() {
    if (inFlight) { pending = true; return; }
    inFlight = true;
    const payload = buildPayload();
    setStatus('保存中…');
    try {
      const r = await fetch(`/api/voyage/${VID}/live`, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
      });
      const j = await r.json().catch(() => ({}));
      // 期间又有改动 → 标记补发，别用旧结果覆盖新编辑
      if (payload.seq !== seq) { pending = true; return; }
      if (!j.ok) {
        // 失败必须说出来：用户以为存了而实际没存，比不自动保存更糟
        setStatus('保存失败：' + (j.msg || r.status), true);
        return;
      }
      applyFragments(j);
      setStatus('已自动保存 ' + j.saved_at);
    } catch (e) {
      setStatus('保存失败：' + e, true);
    } finally {
      inFlight = false;
      if (pending) { pending = false; window.queueSave(); }
    }
  }

  window.queueSave = function () {
    clearTimeout(timer);
    timer = setTimeout(send, DELAY);
  };

  const WATCH = '#cargo-body, #port-body, form[action="/quote"], #vessel-select';
  document.addEventListener('input', e => {
    if (e.target.closest(WATCH)) window.queueSave();
  });
  document.addEventListener('change', e => {
    if (e.target.closest(WATCH)) window.queueSave();
  });

  /* ---- 增删移 ----
     行号必须重排成连续，否则 data-i 会错位到别的港口上。
     新行由**最后一行克隆**再清空，列结构不会跟表头走样。 */
  function renumber(tbody) {
    [...tbody.querySelectorAll('tr')].forEach((tr, i) => { tr.dataset.i = i; });
  }

  function cloneRow(tbody, clear) {
    const src = tbody.querySelector('tr');
    if (!src) return null;
    const row = document.createElement('tr');
    row.innerHTML = [...src.children].map(c => c.outerHTML).join('');
    if (clear) {
      row.querySelectorAll('input,select').forEach(el => {
        // 吃水修正保持原值：清空会变 0，海运天数少约 4% 且不报错
        if (el.type === 'hidden') return;
        el.value = '';
      });
    }
    tbody.appendChild(row);
    renumber(tbody);
    return row;
  }

  window.addCargo = function () {
    cloneRow(document.getElementById('cargo-body'), true);
    window.queueSave();
  };
  window.delCargo = function (btn) {
    btn.closest('tr').remove();
    renumber(document.getElementById('cargo-body'));
    window.queueSave();
  };
  window.addPort = function () {
    cloneRow(document.getElementById('port-body'), true);
    window.queueSave();
  };
  window.delPort = function (btn) {
    btn.closest('tr').remove();
    renumber(document.getElementById('port-body'));
    window.queueSave();
  };
  window.movePort = function (btn, dir) {
    const tb = document.getElementById('port-body');
    const tr = btn.closest('tr');
    const sib = dir < 0 ? tr.previousElementSibling : tr.nextElementSibling;
    if (!sib) return;
    dir < 0 ? tb.insertBefore(tr, sib) : tb.insertBefore(sib, tr);
    renumber(tb);
    window.queueSave();
  };

  /* 切走前把最后一笔发出去 —— 否则最后半秒的编辑会丢 */
  window.addEventListener('pagehide', () => {
    clearTimeout(timer);
    if (!inFlight) send();
  });
})();