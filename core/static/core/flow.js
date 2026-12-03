/* Recipient flow: one item per screen. Camera-first uploads, instant feedback, auto-advance.
   Works as an enhancement: without JavaScript the server-rendered list and /i/<id>/ pages still do the job. */
(function () {
  'use strict';
  var root = document.getElementById('flow'), dataEl = document.getElementById('flow-data');
  if (!root || !dataEl) return;

  var data = JSON.parse(dataEl.textContent);
  var items = data.items, req = data.request, consent = !!data.consent, cur = -2, booting = true;
  var screens = document.getElementById('screens'), rail = document.getElementById('rail'), of = document.getElementById('of');
  var dock = document.getElementById('dock'), dockInner = document.getElementById('dock-inner');
  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  var coarse = window.matchMedia && matchMedia('(pointer: coarse)').matches;
  var busy = false, timer = null;

  var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); };
  var csrf = function () { return document.querySelector('#csrf-form [name=csrfmiddlewaretoken]').value; };
  var icon = function (n) { return '<svg class="icon"><use href="#i-' + n + '"/></svg>'; };
  var isDone = function (it) { return it.status === 'verified' || it.status === 'needs_review'; };
  var isFile = function (it) { return it.kind === 'document' || it.kind === 'signature'; };
  var $ = function (s, r) { return (r || document).querySelector(s); };

  // ---------- Navigation ----------
  function firstTodo() { for (var i = 0; i < items.length; i++) if (!isDone(items[i])) return i; return -1; }
  function firstRequiredTodo() { for (var i = 0; i < items.length; i++) if (items[i].required && !isDone(items[i])) return i; return -1; }

  function go(i, dir, push) {
    clearTimeout(timer); busy = false; cur = i;
    drawRail(); drawDock(i);  // before the screen: item screens add their own primary button to the dock
    var sec = document.createElement('section'); sec.className = 'screen on' + (booting || reduce ? '' : (dir === 'back' ? ' back' : ' fwd'));
    if (i === -1) helloScreen(sec); else if (i >= items.length) doneScreen(sec); else itemScreen(sec, i);
    screens.innerHTML = ''; screens.appendChild(sec);
    of.textContent = (i >= 0 && i < items.length) ? (i + 1) + ' of ' + items.length : '';
    if (push !== false) { try { history.pushState({ i: i }, ''); } catch (e) { /* ignore */ } }
    window.scrollTo(0, 0);
    var h = $('h1', sec); if (h) { h.setAttribute('tabindex', '-1'); if (!booting) h.focus({ preventScroll: true }); }
  }
  window.addEventListener('popstate', function (e) { var i = e.state && typeof e.state.i === 'number' ? e.state.i : -1; if (!consent && i !== -1) i = -1; go(i, i < cur ? 'back' : 'fwd', false); });

  function advance(from) {
    if (from + 1 < items.length) return go(from + 1, 'fwd');
    finish();
  }
  function finish() {
    if (req.status === 'complete' || firstRequiredTodo() === -1) return go(items.length, 'fwd');
    go(firstRequiredTodo(), 'fwd');
  }

  function drawRail() {
    rail.innerHTML = '';
    if (!consent) return;
    items.forEach(function (it, i) {
      var b = document.createElement('button'); b.type = 'button';
      b.className = it.status + (i === cur ? ' cur' : '');
      var st = it.status === 'verified' ? 'done' : it.status === 'needs_review' ? 'sent for review' : it.status === 'needs_fix' ? 'needs a fix' : 'to do';
      b.setAttribute('aria-label', 'Item ' + (i + 1) + ' of ' + items.length + ': ' + it.label + ', ' + st);
      if (i === cur) b.setAttribute('aria-current', 'step');
      b.addEventListener('click', function () { if (!busy) go(i, i < cur ? 'back' : 'fwd'); });
      rail.appendChild(b);
    });
  }

  function drawDock(i) {
    dockInner.innerHTML = ''; dock.hidden = true;
    if (i === -1 || i >= items.length) return;
    dock.hidden = false;
    var it = items[i];
    var row = document.createElement('div'); row.className = 'row'; row.style.justifyContent = 'space-between';
    row.innerHTML = '<button type="button" class="link" data-d="back">' + icon('left') + ' Back</button>' +
      (isDone(it) ? '<button type="button" class="link" data-d="next">Next ' + icon('right') + '</button>' : '<button type="button" class="link" data-d="skip">' + (it.required ? 'Do this later' : 'Skip this one') + '</button>');
    dockInner.appendChild(row);
    row.addEventListener('click', function (e) {
      var d = e.target.closest('[data-d]'); if (!d || busy) return; var k = d.getAttribute('data-d');
      if (k === 'back') go(i - 1, 'back'); else advance(i);
    });
  }
  function dockPrimary(text, onclick, disabled) {
    var old = $('.btn', dockInner); if (old) old.remove();
    var b = document.createElement('button'); b.type = 'button'; b.className = 'btn big'; b.id = 'primary'; b.disabled = !!disabled;
    b.innerHTML = '<span>' + esc(text) + '</span>' + icon('right'); b.addEventListener('click', onclick);
    dockInner.insertBefore(b, dockInner.firstChild); return b;
  }

  // ---------- Talking to the server ----------
  function send(it, fd, onprog) {
    return new Promise(function (resolve) {
      var x = new XMLHttpRequest(); x.open('POST', it.href);
      x.setRequestHeader('X-CSRFToken', csrf()); x.setRequestHeader('Accept', 'application/json'); x.setRequestHeader('X-Requested-With', 'fetch');
      if (onprog && x.upload) x.upload.onprogress = function (e) { if (e.lengthComputable) onprog(e.loaded / e.total); };
      x.onload = function () { var j = {}; try { j = JSON.parse(x.responseText); } catch (e) { /* not json */ } resolve({ status: x.status, j: j }); };
      x.onerror = function () { resolve({ status: 0, j: {} }); };
      x.timeout = 90000; x.ontimeout = x.onerror; x.send(fd);
    });
  }
  function apply(r) {
    if (r.status === 0) return { kind: 'fix', msg: "We couldn't reach the internet. Check your connection and try again." };
    if (r.status === 429) return { kind: 'fix', msg: "That's a lot of tries in a row. Please wait a few minutes and try again." };
    if (r.status === 403 && !(r.j && r.j.error)) return { kind: 'fix', msg: 'This page timed out. Please reload it and try again.' };
    var j = r.j || {};
    if (!j.ok) return { kind: 'fix', msg: j.error || 'Something went wrong. Please try again.' };
    items = j.items; req = j.request;
    return { kind: j.status === 'verified' ? 'good' : j.status === 'needs_review' ? 'wait' : 'fix', msg: j.message, status: j.status };
  }

  // ---------- Screens ----------
  function helloScreen(sec) {
    sec.className += ' hello';
    var n = items.length, mins = Math.max(1, Math.round(n * 0.7)), allDone = req.status === 'complete';
    var list = items.map(function (it, i) {
      var t = it.status === 'verified' ? 'Done' : it.status === 'needs_review' ? 'A person is reviewing it' : it.status === 'needs_fix' ? 'Needs a fix' : 'To do';
      return '<li class="' + it.status + '"' + (consent && !allDone ? ' data-i="' + i + '" style="cursor:pointer" tabindex="0" role="button"' : '') + '><span class="tick">' + icon('check') + '</span><span>' + esc(it.label) + (it.required ? '' : ' <small>(optional)</small>') + '</span><small>' + t + '</small></li>';
    }).join('');
    var anyProgress = items.some(isDone);
    sec.innerHTML =
      (allDone ? '<div class="done-badge"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></div>' : '') +
      '<h1>' + (allDone ? "You're all set" : (anyProgress ? 'Welcome back, ' : 'Hi ') + esc(data.firstName) + '. ' + esc(data.org) + ' needs ' + n + ' thing' + (n === 1 ? '' : 's') + ' from you.') + '</h1>' +
      '<p class="help">' + (allDone ? 'Everything has been checked and sent to ' + esc(data.org) + '. You can close this page.' : 'Takes about ' + mins + ' minute' + (mins === 1 ? '' : 's') + '. Use your phone camera if you like. You can stop and come back to this link any time.') + '</p>' +
      (data.note && !allDone ? '<p class="note">' + esc(data.note) + '</p>' : '') +
      '<ul class="list">' + list + '</ul>' +
      (!consent && !allDone ? '<div class="consent"><p>' + esc(data.org) + ' will receive what you share and keep it securely for this request only.</p><label class="check" for="consent"><input id="consent" type="checkbox"><span>I agree to share these items with ' + esc(data.org) + '.</span></label></div>' : '') +
      '<p class="legal">' + icon('shield') + ' Private link. Encrypted in transit. No account needed.</p>';
    sec.addEventListener('click', function (e) { var li = e.target.closest('li[data-i]'); if (li && !busy) go(+li.getAttribute('data-i'), 'fwd'); });
    sec.addEventListener('keydown', function (e) { var li = e.target.closest('li[data-i]'); if (li && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); go(+li.getAttribute('data-i'), 'fwd'); } });
    if (allDone) return;
    // The primary button lives in the dock-less hello screen so it stays with the consent box.
    var b = document.createElement('button'); b.type = 'button'; b.className = 'btn big'; b.style.marginTop = '1rem';
    b.innerHTML = '<span>' + (anyProgress ? 'Continue' : 'Start') + '</span>' + icon('right');
    var box = $('#consent', sec);
    if (!consent) b.disabled = true;
    if (box) box.addEventListener('change', function () { b.disabled = !box.checked; });
    b.addEventListener('click', function () {
      if (!consent) {
        b.disabled = true; var fd = new FormData(); fd.append('consent', '1');
        fetch(data.consentUrl, { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-CSRFToken': csrf(), 'Accept': 'application/json', 'X-Requested-With': 'fetch' } })
          .then(function (r) { return r.json().catch(function () { return {}; }); })
          .then(function (j) { if (j.ok) { consent = true; var t = firstTodo(); go(t === -1 ? items.length : t, 'fwd'); } else { b.disabled = false; } })
          .catch(function () { b.disabled = false; });
      } else { var t = firstTodo(); go(t === -1 ? items.length : t, 'fwd'); }
    });
    sec.appendChild(b); sec.insertBefore(b, $('.legal', sec));
  }

  function doneScreen(sec) {
    sec.className += ' done';
    var complete = req.status === 'complete', first = esc(data.firstName);
    sec.innerHTML = '<div class="done-badge"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></div>' +
      '<h1>' + (complete ? "You're all set" : 'Thank you, ' + first) + '</h1>' +
      '<p class="help">' + (complete ? 'Everything has been checked and sent to ' + esc(data.org) + '. You can close this page.' :
        'Everything is in. A person at ' + esc(data.org) + ' is taking a quick look and will only get in touch if something needs fixing. You can close this page.') + '</p>' +
      '<ul class="list">' + items.map(function (it) { return '<li class="' + it.status + '"><span class="tick">' + icon('check') + '</span><span>' + esc(it.label) + '</span><small>' + (it.status === 'verified' ? 'Done' : it.status === 'needs_review' ? 'Being reviewed' : 'Skipped') + '</small></li>'; }).join('') + '</ul>' +
      '<p class="legal">' + icon('shield') + ' Your files are stored securely.</p>';
  }

  function itemScreen(sec, i) {
    var it = items[i];
    var helpers = { document: docScreen, signature: sigScreen, choice: choiceScreen, yesno: choiceScreen, date: dateScreen, text: textScreen, longtext: textScreen };
    sec.innerHTML = '<h1>' + esc(it.label) + '</h1>' + (it.help ? '<p class="help">' + esc(it.help) + '</p>' : '<p class="help"></p>') + '<div id="body"></div><div class="feedback" id="fb" role="status" aria-live="polite"></div>';
    var fb = $('#fb', sec);
    if (it.status === 'needs_fix' && it.message) feedback(fb, 'fix', it.message);
    if (it.status === 'needs_review') feedback(fb, 'wait', 'A person is reviewing this. You can replace it if you like.');
    if (it.status === 'verified') { verifiedScreen(sec, it); return; }
    (helpers[it.kind] || docScreen)(sec, i, it, fb);
  }

  function verifiedScreen(sec, it) {
    var shown = it.kind === 'document' || it.kind === 'signature' ? 'Received and checked.' : esc(it.value);
    $('#body', sec).innerHTML = '<div class="card" style="display:flex;gap:.7rem;align-items:center"><span class="avatar" style="background:var(--accent);color:var(--accent-ink)">' + icon('check') + '</span><div><b>Done</b><div class="muted small" style="white-space:pre-wrap">' + shown + '</div></div></div>';
  }

  function feedback(fb, kind, msg) { fb.className = 'feedback show ' + kind; fb.textContent = msg; }
  function after(i, ms) { busy = true; timer = setTimeout(function () { busy = false; advance(i); }, ms); }
  function shake(el) { if (reduce) return; el.classList.remove('shake'); void el.offsetWidth; el.classList.add('shake'); }

  function settle(i, res, fb, target) {
    busy = false;
    if (res.kind === 'good') { feedback(fb, 'good', res.msg || 'Verified. Thank you!'); if (target) target.classList.add('ok-flash'); drawRail(); after(i, 1100); }
    else if (res.kind === 'wait') { feedback(fb, 'wait', res.msg); drawRail(); after(i, 1500); }
    else { feedback(fb, 'fix', res.msg); if (target) shake(target); drawRail(); }
  }

  // --- Documents: camera, file picker, drag and drop
  function prep(file) {
    return new Promise(function (resolve) {
      if (!/^image\/(jpeg|png)$/.test(file.type) || file.size < 2.5 * 1048576) return resolve(file);
      var img = new Image(), url = URL.createObjectURL(file);
      img.onload = function () {
        var s = Math.min(1, 2400 / Math.max(img.width, img.height)), c = document.createElement('canvas');
        c.width = Math.round(img.width * s); c.height = Math.round(img.height * s); c.getContext('2d').drawImage(img, 0, 0, c.width, c.height); URL.revokeObjectURL(url);
        c.toBlob(function (b) { resolve(b && b.size < file.size ? b : file); }, 'image/jpeg', 0.86);
      };
      img.onerror = function () { URL.revokeObjectURL(url); resolve(file); };
      img.src = url;
    });
  }

  function docScreen(sec, i, it, fb) {
    var body = $('#body', sec), limit = data.maxMb;
    body.innerHTML = '<div class="drop" id="drop"><span class="big-ico">' + icon('camera') + '</span><strong>' + (coarse ? 'Take a photo or choose a file' : 'Drop a file here') + '</strong><small>PDF, JPG or PNG, up to ' + limit + ' MB</small>' +
      '<div class="btns">' + (coarse ? '<button type="button" class="btn" id="cam">' + icon('camera') + 'Take a photo</button>' : '') + '<button type="button" class="btn ' + (coarse ? 'quiet' : '') + '" id="pick">' + icon('upload') + 'Choose a file</button></div></div>' +
      '<input type="file" id="f-cam" accept="image/*" capture="environment" hidden><input type="file" id="f-pick" accept="application/pdf,image/*" hidden>' +
      '<div class="bar-wrap hide" id="bar"><i></i></div>';
    var drop = $('#drop', sec), bar = $('#bar', sec), fcam = $('#f-cam', sec), fpick = $('#f-pick', sec);
    var cam = $('#cam', sec); if (cam) cam.addEventListener('click', function () { fcam.click(); });
    $('#pick', sec).addEventListener('click', function () { fpick.click(); });
    [fcam, fpick].forEach(function (f) { f.addEventListener('change', function () { if (f.files[0]) take(f.files[0]); f.value = ''; }); });
    ['dragenter', 'dragover'].forEach(function (ev) { drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.add('over'); }); });
    ['dragleave', 'drop'].forEach(function (ev) { drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.remove('over'); }); });
    drop.addEventListener('drop', function (e) { if (e.dataTransfer.files[0]) take(e.dataTransfer.files[0]); });

    function take(file) {
      if (busy) return;
      if (file.size > limit * 1048576) { feedback(fb, 'fix', 'That file is too large. The limit is ' + limit + ' MB. Try a smaller photo or a PDF.'); shake(drop); return; }
      busy = true; fb.className = 'feedback';
      if (/^image\//.test(file.type)) { var u = URL.createObjectURL(file); drop.innerHTML = '<img class="pv" alt="Your photo" src="' + u + '"><span class="muted small">Checking your document…</span>'; }
      else drop.innerHTML = '<span class="big-ico">' + icon('file') + '</span><span class="fname">' + esc(file.name) + '</span><span class="muted small">Checking your document…</span>';
      drop.classList.add('has'); bar.classList.remove('hide', 'ind');
      prep(file).then(function (blob) {
        var fd = new FormData(); fd.append('file', blob, blob === file ? file.name : file.name.replace(/\.\w+$/, '') + '.jpg');
        return send(it, fd, function (p) { $('i', bar).style.width = Math.round(p * 100) + '%'; if (p >= 1) bar.classList.add('ind'); });
      }).then(function (r) {
        bar.classList.add('hide'); var res = apply(r); it = items[i];
        var cap = $('.muted.small', drop); if (cap) cap.textContent = res.kind === 'fix' ? '' : 'Received';  // no stale "Checking…"
        if (res.kind === 'fix') restore();
        settle(i, res, fb, $('#drop', sec));
      });
    }
    function restore() { docScreen(sec, i, items[i], fb); }
  }

  // --- Signature
  function sigScreen(sec, i, it, fb) {
    $('#body', sec).innerHTML = '<div class="sigbox"><canvas id="pad" aria-label="Signature area"></canvas><div class="hint" id="hint">Sign here with your finger or mouse</div></div><div class="sigtools"><button type="button" class="link" id="clear">Clear</button></div>';
    var cv = $('#pad', sec), ctx = cv.getContext('2d'), drawing = false, inked = false, ratio = Math.max(1, window.devicePixelRatio || 1), last = null;
    function size() { var w = cv.clientWidth, h = cv.clientHeight; cv.width = w * ratio; cv.height = h * ratio; ctx.setTransform(ratio, 0, 0, ratio, 0, 0); ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, w, h); ctx.lineWidth = 2.6; ctx.lineCap = ctx.lineJoin = 'round'; ctx.strokeStyle = '#111'; }
    requestAnimationFrame(size);
    var save = dockPrimary('Save signature', submit, true);
    function pt(e) { var r = cv.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; }
    cv.addEventListener('pointerdown', function (e) { drawing = true; cv.setPointerCapture(e.pointerId); last = pt(e); ctx.beginPath(); ctx.moveTo(last.x, last.y); ctx.lineTo(last.x + 0.01, last.y + 0.01); ctx.stroke(); mark(); });
    cv.addEventListener('pointermove', function (e) { if (!drawing) return; var p = pt(e); ctx.beginPath(); ctx.moveTo(last.x, last.y); ctx.lineTo(p.x, p.y); ctx.stroke(); last = p; });
    ['pointerup', 'pointercancel'].forEach(function (ev) { cv.addEventListener(ev, function () { drawing = false; }); });
    function mark() { if (!inked) { inked = true; save.disabled = false; $('#hint', sec).style.display = 'none'; } }
    $('#clear', sec).addEventListener('click', function () { size(); inked = false; save.disabled = true; $('#hint', sec).style.display = ''; fb.className = 'feedback'; });
    function submit() {
      if (busy || !inked) return; busy = true; save.disabled = true; fb.className = 'feedback';
      cv.toBlob(function (blob) {
        var fd = new FormData(); fd.append('file', blob, 'signature.png');
        send(it, fd).then(function (r) { var res = apply(r); busy = false; if (res.kind === 'fix') save.disabled = false; settle(i, res, fb, $('.sigbox', sec)); });
      }, 'image/png');
    }
  }

  // --- Typed answers
  function textScreen(sec, i, it, fb) {
    var long = it.kind === 'longtext', mode = { phone: 'tel', aadhaar: 'numeric', pincode: 'numeric', number: 'decimal', email: 'email' }[it.format] || 'text';
    var caps = it.format === 'pan' || it.format === 'ifsc' || it.format === 'gstin';
    $('#body', sec).innerHTML = '<div class="field">' + (long ? '<textarea id="ans" rows="5" maxlength="2000" aria-label="Your answer" placeholder="Type your answer"></textarea>' :
      '<input id="ans" maxlength="500" aria-label="Your answer" placeholder="Type your answer" inputmode="' + mode + '" autocomplete="off"' + (caps ? ' autocapitalize="characters" spellcheck="false"' : '') + '>') + '</div>';
    var ans = $('#ans', sec); if (it.value) ans.value = it.value; setTimeout(function () { if (!booting) ans.focus({ preventScroll: true }); }, 60);
    var save = dockPrimary('Save and continue', submit, !ans.value.trim());
    ans.addEventListener('input', function () { save.disabled = !ans.value.trim(); });
    ans.addEventListener('keydown', function (e) { if (e.key === 'Enter' && !long) { e.preventDefault(); submit(); } });
    function submit() { sendValue(i, it, ans.value, fb, save, ans); }
  }
  function dateScreen(sec, i, it, fb) {
    var today = new Date().toISOString().slice(0, 10);
    $('#body', sec).innerHTML = '<div class="field"><input id="ans" type="date" aria-label="Pick a date"' + (it.notFuture ? ' max="' + today + '"' : '') + (it.notPast ? ' min="' + today + '"' : '') + '></div>';
    var ans = $('#ans', sec), save = dockPrimary('Save and continue', function () { sendValue(i, it, ans.value, fb, save, ans); }, true);
    ans.addEventListener('input', function () { save.disabled = !ans.value; });
  }
  function choiceScreen(sec, i, it, fb) {
    var opts = it.kind === 'yesno' ? ['Yes', 'No'] : it.options;
    $('#body', sec).innerHTML = '<div class="' + (it.kind === 'yesno' ? 'yn' : 'choices') + '" role="radiogroup" aria-label="' + esc(it.label) + '">' +
      opts.map(function (o) { return '<button type="button" role="radio" aria-checked="false" class="choice" data-v="' + esc(o) + '"><span class="rd"></span><span>' + esc(o) + '</span></button>'; }).join('') + '</div>';
    $('#body', sec).addEventListener('click', function (e) {
      var b = e.target.closest('.choice'); if (!b || busy) return;
      Array.prototype.forEach.call(sec.querySelectorAll('.choice'), function (c) { c.classList.remove('sel'); c.setAttribute('aria-checked', 'false'); });
      b.classList.add('sel'); b.setAttribute('aria-checked', 'true');
      setTimeout(function () { sendValue(i, it, b.getAttribute('data-v'), fb, null, b); }, reduce ? 0 : 220);
    });
  }
  function sendValue(i, it, value, fb, save, target) {
    if (busy || !String(value).trim()) return; busy = true; if (save) save.disabled = true; fb.className = 'feedback';
    var fd = new FormData(); fd.append('value', value);
    send(it, fd).then(function (r) { var res = apply(r); busy = false; if (res.kind === 'fix' && save) save.disabled = false; settle(i, res, fb, target); });
  }

  // ---------- Start-up ----------
  var start = -1;
  if (consent) { if (req.status === 'complete' || (req.recipient_done && firstRequiredTodo() === -1 && firstTodo() === -1)) start = items.length; else { var t = firstTodo(); start = t === -1 ? items.length : t; } }
  if (req.status === 'complete') start = -1;  // finished: show the welcome screen's "all set" state
  go(start, 'fwd', false);
  try { history.replaceState({ i: start }, ''); } catch (e) { /* ignore */ }
  booting = false;
})();
