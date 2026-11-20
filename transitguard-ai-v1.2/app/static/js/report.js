/* Optional AI preview on the report form. */
(function () {
  var btn = document.getElementById('preview-btn'); if (!btn) return;
  var form = document.getElementById('report-form'), box = document.getElementById('preview');
  function esc(s) { var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
  btn.addEventListener('click', function () {
    var fd = new FormData();
    fd.append('text', form.description.value); fd.append('category_code', form.category_code.value);
    var img = Array.prototype.find.call(form.files.files || [], function (f) { return f.type.indexOf('image/') === 0; });
    if (img) fd.append('files', img);
    fd.append('transport_type', form.dataset.transport || 'bus');
    btn.disabled = true; btn.textContent = 'Analysing…';
    fetch('/api/incidents/analyze', { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-CSRF-Token': TG.csrf } })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || r.status); return j; }); })
      .then(function (a) { box.innerHTML = window.TG.renderAnalysis(a); box.classList.remove('hidden'); })
      .catch(function (e) { box.innerHTML = '<div class="alert error">Preview unavailable (' + esc(e.message) + '). You can still submit — the control room will classify it.</div>'; box.classList.remove('hidden'); })
      .finally(function () { btn.disabled = false; btn.textContent = 'Preview AI assessment'; });
  });
})();
