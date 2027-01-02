/* WebCash shared client-side helpers */

(function (global) {
  'use strict';

  /**
   * Searchable account picker dropdown widget.
   * Expects `.acct-picker-search`, `.acct-picker-value`, and `.acct-picker-drop`
   * inside `pickerEl`. Attaches `pickerEl._setPickerValue(id)` for programmatic updates.
   * Optional `options`: `{ allowEmpty: boolean, emptyLabel: string }`.
   */
  function initAccountPicker(pickerEl, accounts, selectedId, options) {
    if (!pickerEl) return;
    const search = pickerEl.querySelector('.acct-picker-search');
    const hidden = pickerEl.querySelector('.acct-picker-value');
    const drop   = pickerEl.querySelector('.acct-picker-drop');
    if (!search || !hidden || !drop) return;

    const opts = options || {};
    const allowEmpty = Boolean(opts.allowEmpty);
    const emptyLabel = opts.emptyLabel || '— none —';

    let confirmedId = selectedId ? String(selectedId) : (hidden.value ? String(hidden.value) : '');

    if (confirmedId) {
      const acc = accounts.find(a => String(a.id) === confirmedId);
      if (acc) {
        search.value = acc.name;
        hidden.value = confirmedId;
        search.classList.add('has-value');
      }
    }

    let focusedIdx = -1;
    let results = [];

    function esc(s) {
      return String(s).replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[c]));
    }

    function hlMark(text, q) {
      if (!q) return esc(text);
      const lo = text.toLowerCase(), lq = q.toLowerCase();
      const i = lo.indexOf(lq);
      if (i < 0) return esc(text);
      return esc(text.slice(0, i)) + '<mark>' + esc(text.slice(i, i + q.length)) + '</mark>' + esc(text.slice(i + q.length));
    }

    function render(q) {
      const lq = (q || '').toLowerCase();
      results = lq ? accounts.filter(a => a.name.toLowerCase().includes(lq)) : accounts.slice();
      if (allowEmpty && (!lq || emptyLabel.toLowerCase().includes(lq))) {
        results.unshift({ id: '', name: emptyLabel, _empty: true });
      }
      focusedIdx = -1;
      drop.innerHTML = results.length
        ? results.map((a, i) => {
            const cls = a._empty ? 'acct-picker-opt acct-picker-opt-empty' : 'acct-picker-opt';
            return `<div class="${cls}" data-idx="${i}">${hlMark(a.name, q)}</div>`;
          }).join('')
        : '<div class="acct-picker-empty">No matching accounts</div>';
      drop.classList.add('open');
    }

    function pick(acc) {
      if (acc._empty || acc.id === '') {
        confirmedId = '';
        hidden.value = '';
        search.value = '';
        search.classList.remove('has-value');
      } else {
        confirmedId = String(acc.id);
        hidden.value = confirmedId;
        search.value = acc.name;
        search.classList.add('has-value');
      }
      drop.classList.remove('open');
      focusedIdx = -1;
      hidden.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function restore() {
      drop.classList.remove('open');
      if (allowEmpty && search.value.trim() === '') {
        const changed = confirmedId !== '';
        confirmedId = '';
        hidden.value = '';
        search.value = '';
        search.classList.remove('has-value');
        if (changed) hidden.dispatchEvent(new Event('change', { bubbles: true }));
        return;
      }
      if (confirmedId) {
        const acc = accounts.find(a => String(a.id) === confirmedId);
        if (acc) {
          hidden.value = confirmedId;
          search.value = acc.name;
          search.classList.add('has-value');
          return;
        }
      }
      hidden.value = '';
      search.value = '';
      search.classList.remove('has-value');
    }

    function moveFocus(delta) {
      const opts = drop.querySelectorAll('.acct-picker-opt');
      if (!opts.length) return;
      opts[focusedIdx]?.classList.remove('focused');
      focusedIdx = Math.max(0, Math.min(focusedIdx + delta, results.length - 1));
      opts[focusedIdx]?.classList.add('focused');
      opts[focusedIdx]?.scrollIntoView({ block: 'nearest' });
    }

    search.addEventListener('focus', () => { search.select(); render(''); });
    search.addEventListener('input', () => {
      hidden.value = '';
      search.classList.remove('has-value');
      render(search.value.trim());
    });
    search.addEventListener('blur', () => setTimeout(restore, 120));
    search.addEventListener('keydown', e => {
      if (!drop.classList.contains('open')) { render(search.value.trim()); return; }
      if (e.key === 'ArrowDown') { e.preventDefault(); moveFocus(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); moveFocus(-1); }
      else if (e.key === 'Enter') { e.preventDefault(); if (results[focusedIdx]) pick(results[focusedIdx]); }
      else if (e.key === 'Escape') { e.preventDefault(); restore(); search.blur(); }
    });
    drop.addEventListener('mousedown', e => {
      const opt = e.target.closest('.acct-picker-opt');
      if (!opt) return;
      e.preventDefault();
      const acc = results[parseInt(opt.dataset.idx, 10)];
      if (acc) pick(acc);
    });

    pickerEl._setPickerValue = function (id) {
      const acc = accounts.find(a => String(a.id) === String(id));
      if (acc) pick(acc);
      else {
        confirmedId = '';
        hidden.value = '';
        search.value = '';
        search.classList.remove('has-value');
      }
    };
  }

  /** Format a JS Date object as YYYY-MM-DD in local time. */
  function fmtDate(d) {
    return d.getFullYear() + '-' +
      String(d.getMonth() + 1).padStart(2, '0') + '-' +
      String(d.getDate()).padStart(2, '0');
  }

  /** Resolve a named report date preset to an ISO YYYY-MM-DD string. */
  function getPreset(p) {
    const n = new Date(), y = n.getFullYear(), mo = n.getMonth();
    switch (p) {
      case 'today':              return fmtDate(n);
      case 'start_month':        return fmtDate(new Date(y, mo, 1));
      case 'end_month':          return fmtDate(new Date(y, mo + 1, 0));
      case 'start_prev_month':   return fmtDate(new Date(y, mo - 1, 1));
      case 'end_prev_month':     return fmtDate(new Date(y, mo, 0));
      case 'start_quarter':      { const q = Math.floor(mo / 3); return fmtDate(new Date(y, q * 3, 1)); }
      case 'end_quarter':        { const q = Math.floor(mo / 3); return fmtDate(new Date(y, q * 3 + 3, 0)); }
      case 'start_prev_quarter': {
        const q = Math.floor(mo / 3) - 1;
        const py = q < 0 ? y - 1 : y;
        const pm = ((q % 4 + 4) % 4) * 3;
        return fmtDate(new Date(py, pm, 1));
      }
      case 'end_prev_quarter':   { const q = Math.floor(mo / 3); return fmtDate(new Date(y, q * 3, 0)); }
      case 'start_year':         return fmtDate(new Date(y, 0, 1));
      case 'end_year':           return fmtDate(new Date(y, 11, 31));
      case 'start_prev_year':    return fmtDate(new Date(y - 1, 0, 1));
      case 'end_prev_year':      return fmtDate(new Date(y - 1, 11, 31));
      default:                   return '';
    }
  }

  /** Apply a `<select id="{which}-preset">` value into `<input id="{which}-date">`. */
  function applyPreset(which) {
    const sel = document.getElementById(which + '-preset');
    const inp = document.getElementById(which + '-date');
    if (sel && inp && sel.value) inp.value = getPreset(sel.value);
  }

  /** Resolve a preset or custom date string. */
  function resolveDate(preset, custom) {
    return preset ? getPreset(preset) : (custom || '');
  }

  global.initAccountPicker = initAccountPicker;
  global.fmtDate = fmtDate;
  global.getPreset = getPreset;
  global.applyPreset = applyPreset;
  global.resolveDate = resolveDate;
})(window);
