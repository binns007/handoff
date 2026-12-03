/* Request builder: plain English -> editable checklist -> send. No framework, no inline script (strict CSP). */
(function () {
  'use strict';
  var form = document.getElementById('builder');
  if (!form) return;

  var KINDS = {
    document: { label: 'Document', icon: 'i-file' }, text: { label: 'Short answer', icon: 'i-text' },
    longtext: { label: 'Long answer', icon: 'i-long' }, choice: { label: 'Pick one', icon: 'i-list' },
    date: { label: 'Date', icon: 'i-cal' }, yesno: { label: 'Yes or no', icon: 'i-yn' }, signature: { label: 'Signature', icon: 'i-pen' }
  };
  var FORMATS = [['', 'No format check'], ['pan', 'PAN'], ['aadhaar', 'Aadhaar number'], ['ifsc', 'IFSC code'], ['gstin', 'GSTIN'],
    ['phone', 'Mobile number'], ['email', 'Email'], ['pincode', 'PIN code'], ['number', 'Number']];
  var state = { items: [], title: '', source: '', step: 1, fresh: false }, booting = true;

  var $ = function (s, r) { return (r || form).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || form).querySelectorAll(s)); };
  var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); };
  var csrf = function () { return $('[name=csrfmiddlewaretoken]').value; };
  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;

  // ---------- Steps ----------
  function showStep(n, dir, push) {
    state.step = n;
    $$('.pane').forEach(function (p) {
      var on = +p.getAttribute('data-pane') === n;
      p.classList.remove('on', 'in-fwd', 'in-back');
      p.hidden = !on;
      if (on) { p.classList.add('on'); if (!reduce) p.classList.add(dir === 'back' ? 'in-back' : 'in-fwd'); }
    });
    $$('.s', document).forEach(function (s) {
      var k = +s.getAttribute('data-s');
      s.classList.toggle('on', k === n); s.classList.toggle('done', k < n);
      if (k === n) s.setAttribute('aria-current', 'step'); else s.removeAttribute('aria-current');
    });
    if (push !== false) { try { history.pushState({ step: n }, ''); } catch (e) { /* ignore */ } }
    window.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
    var h = $('[data-pane="' + n + '"] h1'); if (h && !booting) h.focus({ preventScroll: true });
  }
  window.addEventListener('popstate', function (e) {
    var n = (e.state && e.state.step) || 1;
    if (n > 1 && !state.items.length) n = 1;
    showStep(n, n < state.step ? 'back' : 'fwd', false);
  });
  $$('[data-back]').forEach(function (b) { b.addEventListener('click', function () { showStep(state.step - 1, 'back'); }); });

  // ---------- Talking to the server ----------
  function post(body) {
    return fetch(form.getAttribute('data-draft-url'), {
      method: 'POST', credentials: 'same-origin', body: JSON.stringify(body),
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-Requested-With': 'fetch', 'X-CSRFToken': csrf() }
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { j.httpOk = r.ok; j.status = r.status; return j; });
    });
  }

  function loadDraft(j) {
    state.title = j.title || '';
    state.source = j.source || '';
    state.fresh = true;
    state.items = (j.items || []).map(function (i) {
      return { label: i.label, help_text: i.help_text || '', kind: i.kind, required: i.required !== false, rules: i.rules || {}, autoType: false };
    });
    renderItems(); renderSource(); showStep(2, 'fwd');
  }

  function setBusy(btn, busy, text) {
    btn.disabled = busy; btn.classList.toggle('busy', busy);
    var t = btn.querySelector('span'); if (t) { if (busy) { btn._t = t.textContent; t.textContent = text; } else if (btn._t) { t.textContent = btn._t; } }
  }

  function showDraftError(msg) { var e = $('#draft-err'); e.textContent = msg; e.hidden = !msg; }

  function build() {
    var text = $('#prompt').value.trim();
    if (text.length < 3) { showDraftError('Tell us what you need first.'); $('#prompt').focus(); return; }
    var btn = $('#build'); showDraftError(''); setBusy(btn, true, 'Reading your note');
    state.items = []; renderSkeleton(); showStep(2, 'fwd');
    post({ text: text }).then(function (j) {
      setBusy(btn, false);
      if (j.ok) return loadDraft(j);
      showStep(1, 'back'); showDraftError(j.error || 'We could not build that. Try naming the documents, like "PAN card and bank statement".');
    }).catch(function () {
      setBusy(btn, false); showStep(1, 'back'); showDraftError('We could not reach the server. Check your connection and try again.');
    });
  }
  $('#build').addEventListener('click', build);
  $('#prompt').addEventListener('keydown', function (e) { if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') { e.preventDefault(); build(); } });
  $$('[data-example]').forEach(function (c) {
    c.addEventListener('click', function () { var p = $('#prompt'); p.value = c.getAttribute('data-example'); p.focus(); });
  });
  $$('[data-pack]').forEach(function (b) {
    b.addEventListener('click', function () {
      state.items = []; renderSkeleton(); showStep(2, 'fwd');
      post({ pack: b.getAttribute('data-pack') }).then(function (j) {
        if (j.ok) return loadDraft(j);
        showStep(1, 'back'); showDraftError(j.error || 'That template could not be loaded.');
      }).catch(function () { showStep(1, 'back'); showDraftError('We could not reach the server.'); });
    });
  });

  // ---------- The editable checklist ----------
  function renderSource() {
    var s = $('#source'), t = state.source;
    var msg = t === 'ai' ? 'Built from your note by AI. Give it a quick check.' : t === 'template' ? 'Loaded from "' + state.title + '". Change anything you like.' :
      t === 'offline' ? 'Built from your note. Give it a quick check.' : '';
    s.innerHTML = msg ? '<svg class="icon"><use href="#i-spark"/></svg>' + esc(msg) : '';
  }

  function renderSkeleton() { $('#items').innerHTML = '<div class="sk"></div><div class="sk"></div><div class="sk"></div>'; $('#source').textContent = ''; }

  function blank(kind) {
    var it = { label: '', help_text: '', kind: kind, required: true, rules: {}, autoType: kind === 'document' };
    if (kind === 'choice') it.rules.options = ['Yes', 'No'];
    return it;
  }

  function renderItems() {
    var box = $('#items'); box.innerHTML = '';
    state.items.forEach(function (it, n) {
      var k = KINDS[it.kind] || KINDS.document, r = it.rules || {};
      var el = document.createElement('div');
      el.className = 'ritem' + (state.fresh ? ' pop' : ''); el.style.setProperty('--i', n); el.setAttribute('data-n', n);
      var opts = Object.keys(KINDS).map(function (key) { return '<option value="' + key + '"' + (key === it.kind ? ' selected' : '') + '>' + KINDS[key].label + '</option>'; }).join('');
      var fmts = FORMATS.map(function (f) { return '<option value="' + f[0] + '"' + ((r.format || '') === f[0] ? ' selected' : '') + '>' + f[1] + '</option>'; }).join('');
      el.innerHTML =
        '<div class="kico"><svg class="icon"><use href="#' + k.icon + '"/></svg></div>' +
        '<input class="lab" data-f="label" maxlength="120" aria-label="Item ' + (n + 1) + ' name" placeholder="' + (it.kind === 'document' ? 'Name the document' : 'Write the question') + '">' +
        '<div class="ctl"><button type="button" class="iconbtn" data-act="up" aria-label="Move up"' + (n === 0 ? ' disabled' : '') + '><svg class="icon"><use href="#i-up"/></svg></button>' +
        '<button type="button" class="iconbtn" data-act="down" aria-label="Move down"' + (n === state.items.length - 1 ? ' disabled' : '') + '><svg class="icon"><use href="#i-down"/></svg></button>' +
        '<button type="button" class="iconbtn" data-act="del" aria-label="Remove"><svg class="icon"><use href="#i-trash"/></svg></button></div>' +
        '<div class="sub"><select data-f="kind" aria-label="Type">' + opts + '</select>' +
        '<label><input type="checkbox" data-f="required"' + (it.required ? ' checked' : '') + '> Required</label>' +
        (it.kind === 'document' ? '<label><input type="checkbox" data-f="review"' + (r.always_review ? ' checked' : '') + '> A person checks it</label>' : '') +
        ((it.kind === 'text' || it.kind === 'longtext') ? '<select data-f="format" aria-label="Format check">' + fmts + '</select>' : '') + '</div>' +
        (it.kind === 'choice' ? '<div class="opts"><input data-f="options" aria-label="Options" placeholder="Options, separated by commas" value="' + esc((r.options || []).join(', ')) + '"></div>' : '') +
        '<div class="opts"><input data-f="help_text" maxlength="300" aria-label="Hint" placeholder="Hint for them (optional)"></div>';
      el.querySelector('[data-f=label]').value = it.label;
      el.querySelector('[data-f=help_text]').value = it.help_text || '';
      box.appendChild(el);
    });
    state.fresh = false; fieldError('');
    var docs = state.items.filter(function (i) { return i.kind === 'document' || i.kind === 'signature'; }).length;
    var rc = $('#recap');
    if (rc) rc.innerHTML = '<span>' + docs + ' document' + (docs === 1 ? '' : 's') + '</span><span>' + (state.items.length - docs) + ' question' + (state.items.length - docs === 1 ? '' : 's') + '</span>';
  }

  function fieldError(msg) { var e = $('#items-err'); e.textContent = msg; e.hidden = !msg; }

  // One delegated listener edits state without re-rendering, so typing never loses focus.
  $('#items').addEventListener('input', function (e) {
    var row = e.target.closest('.ritem'); if (!row) return;
    var it = state.items[+row.getAttribute('data-n')], f = e.target.getAttribute('data-f'); if (!it) return;
    if (f === 'label') it.label = e.target.value;
    else if (f === 'help_text') it.help_text = e.target.value;
    else if (f === 'required') it.required = e.target.checked;
    else if (f === 'review') { if (e.target.checked) it.rules.always_review = true; else delete it.rules.always_review; }
    else if (f === 'format') { if (e.target.value) it.rules.format = e.target.value; else delete it.rules.format; }
    else if (f === 'options') it.rules.options = e.target.value.split(/[,\n]/).map(function (s) { return s.trim(); }).filter(Boolean);
  });
  $('#items').addEventListener('change', function (e) {
    if (e.target.getAttribute('data-f') !== 'kind') return;
    var row = e.target.closest('.ritem'), it = state.items[+row.getAttribute('data-n')], kind = e.target.value, r = it.rules;
    it.kind = kind;
    if (kind !== 'document') { delete r.doc_type; delete r.always_review; delete r.expiry; it.autoType = false; } else if (!r.doc_type) it.autoType = true;
    if (kind !== 'text' && kind !== 'longtext') delete r.format;
    if (kind !== 'choice') delete r.options; else if (!r.options || r.options.length < 2) r.options = ['Yes', 'No'];
    renderItems(); var again = $('[data-n="' + state.items.indexOf(it) + '"] [data-f=label]'); if (again) again.focus();
  });
  $('#items').addEventListener('click', function (e) {
    var b = e.target.closest('[data-act]'); if (!b) return;
    var n = +b.closest('.ritem').getAttribute('data-n'), act = b.getAttribute('data-act'), a = state.items;
    if (act === 'del') {
      if (a.length === 1) { fieldError('Keep at least one item.'); return; }
      a.splice(n, 1); renderItems();
    } else {
      var m = act === 'up' ? n - 1 : n + 1; if (m < 0 || m >= a.length) return;
      var t = a[n]; a[n] = a[m]; a[m] = t; renderItems();
      var keep = $('[data-n="' + m + '"] [data-act=' + act + ']:not(:disabled)') || $('[data-n="' + m + '"] .lab'); if (keep) keep.focus();
    }
  });
  $$('[data-add]').forEach(function (b) {
    b.addEventListener('click', function () {
      state.items.push(blank(b.getAttribute('data-add'))); renderItems();
      var rows = $$('.ritem', $('#items')), last = rows[rows.length - 1];
      if (last) { last.querySelector('.lab').focus(); last.scrollIntoView({ block: 'center', behavior: reduce ? 'auto' : 'smooth' }); }
    });
  });

  // ---------- Hand-off to the server ----------
  function serialize() {
    return JSON.stringify(state.items.map(function (it) {
      var rules = JSON.parse(JSON.stringify(it.rules || {}));
      if (it.kind === 'document' && (it.autoType || !rules.doc_type)) rules.doc_type = it.label.trim();
      return { label: it.label.trim(), help_text: (it.help_text || '').trim(), kind: it.kind, required: it.required, rules: rules };
    }));
  }
  function problem() {
    if (!state.items.length) return 'Add at least one item.';
    for (var i = 0; i < state.items.length; i++) {
      var it = state.items[i];
      if (!it.label.trim()) return 'Item ' + (i + 1) + ' needs a name.';
      if (it.kind === 'choice' && (it.rules.options || []).length < 2) return '"' + it.label + '" needs at least two options.';
    }
    return '';
  }
  $('#to-send').addEventListener('click', function () {
    var p = problem(); if (p) { fieldError(p); return; }
    var title = $('#id_title'); if (title && !title.value && state.title) title.value = state.title;
    showStep(3, 'fwd'); $('#id_recipient_name').focus({ preventScroll: true });
  });
  form.addEventListener('submit', function (e) {
    var p = problem();
    if (p) { e.preventDefault(); showStep(2, 'back'); fieldError(p); return; }
    var name = $('#id_recipient_name'), mail = $('#id_recipient_email'), tel = $('#id_recipient_phone');
    if (!name.value.trim()) { e.preventDefault(); name.focus(); return; }
    var se = $('#send-err'); se.hidden = true;
    if (!mail.value.trim() && !tel.value.trim()) { e.preventDefault(); se.textContent = 'Add a mobile number or an email so we can send the link.'; se.hidden = false; tel.focus(); return; }
    $('#items_json').value = serialize();
    setBusy($('#send'), true, 'Sending');
  });

  // ---------- Start-up: restore state after a server-side error, otherwise begin at step 1 ----------
  var saved = $('#items_json').value;
  if (saved) {
    try {
      state.items = JSON.parse(saved).map(function (i) { return { label: i.label, help_text: i.help_text || '', kind: i.kind, required: i.required !== false, rules: i.rules || {}, autoType: false }; });
    } catch (e) { state.items = []; }
  }
  if (state.items.length && +form.getAttribute('data-step') === 3) { renderItems(); showStep(3, 'fwd', false); try { history.replaceState({ step: 3 }, ''); } catch (e) { /* ignore */ } }
  else { showStep(1, 'fwd', false); try { history.replaceState({ step: 1 }, ''); } catch (e) { /* ignore */ } }
  booting = false;
})();
