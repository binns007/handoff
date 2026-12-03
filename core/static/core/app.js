/* Small staff-side helpers: copy buttons. */
(function () {
  'use strict';
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-copy]'); if (!b) return;
    var text = b.getAttribute('data-copy'), label = b.querySelector('span');
    function done(ok) { if (!label) return; var old = label.textContent; label.textContent = ok ? 'Copied' : 'Press Ctrl+C'; setTimeout(function () { label.textContent = old; }, 1600); }
    if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); }); return; }
    var t = document.createElement('textarea'); t.value = text; t.style.position = 'fixed'; t.style.opacity = '0'; document.body.appendChild(t); t.select();
    var ok = false; try { ok = document.execCommand('copy'); } catch (err) { ok = false; } document.body.removeChild(t); done(ok);
  });
})();
