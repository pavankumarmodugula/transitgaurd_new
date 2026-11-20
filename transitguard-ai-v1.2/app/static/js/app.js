/* TransitGuard AI — shared page behaviour: theme, live alerts, geolocation, offline outbox, PWA. */
(function () {
  'use strict';
  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
  var role = document.body.dataset.role;
  window.TG = { csrf: CSRF, role: role };

  // ---------- theme ----------
  var tbtn = document.getElementById('theme-toggle');
  if (tbtn) tbtn.addEventListener('click', function () {
    var next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    try { localStorage.setItem('tg-theme', next); } catch (e) {}
  });

  // ---------- confirm & autosubmit ----------
  document.addEventListener('submit', function (e) {
    var f = e.target, msg = f.getAttribute('data-confirm') || (e.submitter && e.submitter.getAttribute('data-confirm'));
    if (msg && !window.confirm(msg)) e.preventDefault();
  }, true);
  document.querySelectorAll('[data-autosubmit]').forEach(function (el) {
    el.addEventListener('change', function () { el.form && el.form.submit(); });
  });

  // ---------- toasts ----------
  function esc(s) { var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
  function toast(title, body, sev, href) {
    var box = document.getElementById('toasts'); if (!box) return;
    var t = document.createElement('div'); t.className = 'toast ' + (sev || '');
    t.innerHTML = '<strong>' + esc(title) + '</strong><div>' + esc(body || '').replace(/\n/g, '<br>') + '</div>' + (href ? '<a href="' + esc(href) + '">Open</a>' : '');
    box.appendChild(t);
    setTimeout(function () { t.remove(); }, sev === 'critical' ? 30000 : 9000);
  }
  window.TG.toast = toast;
  window.TG.esc = esc;

  // Shared renderer for AI analysis previews (report form + voice flow).
  window.TG.renderAnalysis = function (a) {
    var sev = '<span class="badge sev-' + esc(a.severity) + '">' + esc(a.severity) + '</span>';
    var ex = a.extracted || {}, rows = '';
    ['vehicle_mentioned', 'route_mentioned', 'location_mentioned', 'people_involved', 'injuries_reported', 'hazards'].forEach(function (k) {
      if (ex[k] !== undefined && ex[k] !== null && ex[k] !== '') rows += '<dt>' + esc(k.replace(/_/g, ' ')) + '</dt><dd>' + esc(Array.isArray(ex[k]) ? ex[k].join(', ') : ex[k]) + '</dd>';
    });
    return '<section class="ai-box"><div class="ai-head"><span class="badge b-ai">AI-generated</span> Suggested assessment — not verified</div>' +
      '<p class="row"><strong>' + esc(a.category_name) + '</strong> ' + sev + ' <small>confidence ' + Math.round((a.confidence || 0) * 100) + '% · ' + esc(a.provider) + '</small></p>' +
      '<p>' + esc(a.summary) + '</p>' + (rows ? '<dl class="kv">' + rows + '</dl>' : '') +
      (a.safety_floor_applied ? '<p><strong>Safety rule raised the urgency</strong> because of words like: ' + esc((ex.safety_keywords || []).join(', ')) + '</p>' : '') +
      (a.error ? '<p class="hint">' + esc(a.error) + '</p>' : '') +
      '<strong>Escalation (approved procedures):</strong><ul>' + (a.recommendations || []).map(function (r) { return '<li>' + esc(r) + '</li>'; }).join('') + '</ul>' +
      '<p class="hint">' + esc(a.disclaimer) + '</p></section>';
  };

  function beep() {
    try {
      var ctx = new (window.AudioContext || window.webkitAudioContext)(), o = ctx.createOscillator(), g = ctx.createGain();
      o.type = 'square'; o.frequency.value = 880; o.connect(g); g.connect(ctx.destination); g.gain.value = 0.08;
      o.start(); setTimeout(function () { o.frequency.value = 660; }, 250); setTimeout(function () { o.stop(); ctx.close(); }, 600);
    } catch (e) {}
  }

  function showCritical(title, body, href) {
    var ov = document.getElementById('critical-overlay'); if (!ov) return;
    document.getElementById('co-title').textContent = title;
    document.getElementById('co-body').textContent = body || '';
    var open = document.getElementById('co-open'); open.href = href || '#'; open.classList.toggle('hidden', !href);
    ov.classList.add('show'); beep();
  }
  var dismiss = document.getElementById('co-dismiss');
  if (dismiss) dismiss.addEventListener('click', function () { document.getElementById('critical-overlay').classList.remove('show'); });

  function bumpUnread() {
    var b = document.getElementById('unread-count'); if (!b) return;
    b.textContent = String((parseInt(b.textContent, 10) || 0) + 1); b.classList.remove('hidden');
  }

  // ---------- live WebSocket ----------
  var conn = document.getElementById('conn'), retry = 1000, refreshTimer = null;
  function incidentHref(id) { return (role === 'driver' ? '/driver/incidents/' : '/control/incidents/') + id; }
  function refreshFeed() {
    var feed = document.querySelector('[data-live-refresh]'); if (!feed) return;
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(function () {
      fetch(location.href, { credentials: 'same-origin' }).then(function (r) { return r.text(); }).then(function (html) {
        var doc = new DOMParser().parseFromString(html, 'text/html'), fresh = doc.querySelector('[data-live-refresh]');
        if (!fresh) return;
        var before = {}; feed.querySelectorAll('tr[data-incident-id]').forEach(function (r) { before[r.dataset.incidentId] = 1; });
        feed.innerHTML = fresh.innerHTML;
        feed.querySelectorAll('tr[data-incident-id]').forEach(function (r) { if (!before[r.dataset.incidentId]) r.classList.add('flash-new'); });
        var up = document.getElementById('feed-updated'); if (up) up.textContent = 'Updated ' + new Date().toLocaleTimeString();
        ['critical'].forEach(function (k) { var n = doc.getElementById('count-' + k), o = document.getElementById('count-' + k); if (n && o) o.textContent = n.textContent; });
      }).catch(function () {});
    }, 400);
  }
  function connect() {
    if (!role) return;
    var ws;
    try { ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws'); } catch (e) { return; }
    ws.onopen = function () { retry = 1000; if (conn) { conn.className = 'conn on hide-sm'; conn.textContent = 'Live'; } };
    ws.onclose = function () {
      if (conn) { conn.className = 'conn off hide-sm'; conn.textContent = 'Reconnecting'; }
      setTimeout(connect, retry); retry = Math.min(retry * 2, 30000);
    };
    ws.onmessage = function (ev) {
      var msg; try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === 'sos_alert') { showColleagueSos(msg); return; }
      if (msg.type === 'sos_cancelled') {
        document.getElementById('sos-overlay').classList.remove('show');
        toast('SOS cancelled', msg.reference + ': the driver reports they are safe.', 'low', '/driver/sos-alerts/' + msg.incident_id);
        refreshFeed(); return;
      }
      if (msg.type === 'notification') {
        var n = msg.notification; bumpUnread();
        if (role === 'driver' && n.kind === 'sos' && n.severity === 'critical') return; // shown by the SOS overlay
        var href = n.incident_id ? incidentHref(n.incident_id) : '/notifications';
        if ((n.kind === 'sos' || n.severity === 'critical') && role !== 'driver') showCritical(n.title, n.body, href);
        else if (n.kind === 'instruction' && role === 'driver') { showCritical(n.title, n.body, href); speak(n.title + '. ' + n.body); }
        else toast(n.title, n.body, n.severity, href);
      } else if (msg.type === 'incident') {
        refreshFeed();
        document.dispatchEvent(new CustomEvent('tg:incident', { detail: msg }));
      }
    };
    setInterval(function () { if (ws.readyState === 1) ws.send('ping'); }, 25000);
  }
  function showColleagueSos(m) {
    var ov = document.getElementById('sos-overlay'); if (!ov) return;
    document.getElementById('so-title').textContent = m.title;
    document.getElementById('so-body').textContent = m.body;
    document.getElementById('so-open').href = '/driver/sos-alerts/' + m.incident_id;
    ov.classList.add('show'); beep();
    // One short spoken line only — drivers must not read or tap while moving.
    speak(m.speak || 'SOS. A colleague needs help. Respond only when stopped.');
  }
  var soDismiss = document.getElementById('so-dismiss');
  if (soDismiss) soDismiss.addEventListener('click', function () { document.getElementById('sos-overlay').classList.remove('show'); });

  function speak(text) {
    try { if ('speechSynthesis' in window) { var u = new SpeechSynthesisUtterance(text); u.lang = 'en-GB'; speechSynthesis.speak(u); } } catch (e) {}
  }
  window.TG.speak = speak;
  document.querySelectorAll('[data-speak]').forEach(function (b) { b.addEventListener('click', function () { speak(b.dataset.speak); }); });
  connect();

  // ---------- geolocation (only with consent; never tracked in background) ----------
  document.querySelectorAll('form[data-geo]').forEach(function (form) {
    var status = form.querySelector('[data-geo-status]');
    if (!navigator.geolocation) { if (status) status.textContent = 'Location not available on this device.'; return; }
    navigator.geolocation.getCurrentPosition(function (pos) {
      form.querySelector('[name=latitude]').value = pos.coords.latitude.toFixed(6);
      form.querySelector('[name=longitude]').value = pos.coords.longitude.toFixed(6);
      if (status && status.textContent.indexOf('off') === -1) status.textContent = 'Location captured (±' + Math.round(pos.coords.accuracy) + ' m).';
      window.TG.lastSpeed = pos.coords.speed;
    }, function () { if (status && status.textContent.indexOf('off') === -1) status.textContent = 'Location permission not granted — report will be sent without GPS.'; },
    { enableHighAccuracy: true, timeout: 10000, maximumAge: 30000 });
  });
  var st = document.getElementById('sos-time'); if (st) st.textContent = new Date().toLocaleString('en-GB');

  // ---------- offline outbox (fallback reporting) ----------
  var OUTBOX = 'tg-outbox';
  function loadOutbox() { try { return JSON.parse(localStorage.getItem(OUTBOX) || '[]'); } catch (e) { return []; } }
  function saveOutbox(items) { try { localStorage.setItem(OUTBOX, JSON.stringify(items)); } catch (e) {} }
  function setOffline() { document.body.classList.toggle('is-offline', !navigator.onLine); }
  window.addEventListener('online', function () { setOffline(); flushOutbox(); });
  window.addEventListener('offline', setOffline); setOffline();

  document.querySelectorAll('form[data-outbox]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      if (navigator.onLine || e.defaultPrevented) return;
      e.preventDefault();
      var fd = new FormData(form), item = { saved_at: new Date().toISOString(), fields: {} };
      fd.forEach(function (v, k) { if (typeof v === 'string' && k !== 'csrf_token') item.fields[k] = v; });
      var items = loadOutbox(); items.push(item); saveOutbox(items);
      toast('Saved offline', 'No connection. Your report is stored on this device and will be sent automatically. If life is at risk call 999.', 'high');
      form.reset();
    });
  });
  function flushOutbox() {
    var items = loadOutbox(); if (!items.length || !navigator.onLine || role !== 'driver') return;
    var remaining = [];
    var chain = Promise.resolve();
    items.forEach(function (it) {
      chain = chain.then(function () {
        if (it.type === 'sos') {
          var f = it.fields, body = { category_code: f.category_code, note: ((f.note || '') + ' [queued offline at ' + it.saved_at + ']').trim(),
            latitude: f.latitude ? parseFloat(f.latitude) : null, longitude: f.longitude ? parseFloat(f.longitude) : null, is_simulation: !!f.is_simulation };
          return fetch('/api/incidents/sos', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }, body: JSON.stringify(body) })
            .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
            .then(function (inc) { showCritical('QUEUED SOS SENT', inc.reference + ' delivered to the control room.', '/driver/sos/' + inc.id); })
            .catch(function () { remaining.push(it); });
        }
        var fd = new FormData();
        Object.keys(it.fields).forEach(function (k) { if (['description','category_code','latitude','longitude','location_text','source'].indexOf(k) >= 0) fd.append(k, it.fields[k]); });
        if (it.fields.description) fd.set('description', it.fields.description + '\n\n[Submitted offline at ' + it.saved_at + ']');
        return fetch('/api/incidents', { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-CSRF-Token': CSRF } })
          .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
          .then(function (inc) { toast('Offline report sent', inc.reference + ' delivered to the control room.', 'low', '/driver/incidents/' + inc.id); })
          .catch(function () { remaining.push(it); });
      });
    });
    chain.then(function () { saveOutbox(remaining); renderOutbox(); });
  }
  function renderOutbox() {
    var list = document.getElementById('outbox-list'); if (!list) return;
    var items = loadOutbox();
    list.innerHTML = items.length ? items.map(function (i) { return '<li><strong>' + esc((i.fields.description || '').slice(0, 80)) + '</strong><br><small>Saved ' + esc(i.saved_at) + '</small></li>'; }).join('') : '<li class="muted">No queued reports.</li>';
  }
  renderOutbox(); flushOutbox();

  // ---------- live location while on shift (consent given; used only to find the nearest colleagues for SOS) ----------
  if (document.body.dataset.shareLocation === '1' && navigator.geolocation) {
    var every = (parseInt(document.body.dataset.pingSeconds, 10) || 30) * 1000, lastSent = 0;
    navigator.geolocation.watchPosition(function (p) {
      var now = Date.now(); if (now - lastSent < every) return; lastSent = now;
      fetch('/api/location', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF },
        body: JSON.stringify({ latitude: p.coords.latitude, longitude: p.coords.longitude, accuracy: p.coords.accuracy, speed: p.coords.speed }) })
        .catch(function () {});
    }, function () {}, { enableHighAccuracy: true, maximumAge: 15000 });
  }

  // ---------- SOS: hold for two seconds to send ----------
  var holdBtn = document.getElementById('sos-hold');
  if (holdBtn) {
    var sosForm = holdBtn.form, timer = null, armed = false, label = document.getElementById('hold-label');
    var startHold = function (e) {
      if (e) e.preventDefault();
      if (timer) return;
      if (!sosForm.checkValidity()) { sosForm.reportValidity(); return; }
      holdBtn.classList.add('holding'); label.textContent = 'KEEP HOLDING…';
      if (navigator.vibrate) navigator.vibrate(60);
      timer = setTimeout(function () {
        timer = null; armed = true; label.textContent = 'SENDING SOS…';
        if (navigator.vibrate) navigator.vibrate([100, 50, 100]);
        if (sosForm.requestSubmit) sosForm.requestSubmit(); else sosForm.submit();
      }, 2000);
    };
    var cancelHold = function () {
      if (!timer) return;
      clearTimeout(timer); timer = null; holdBtn.classList.remove('holding'); label.textContent = 'HOLD FOR 2 SECONDS TO SEND SOS';
    };
    holdBtn.addEventListener('pointerdown', startHold);
    ['pointerup', 'pointerleave', 'pointercancel'].forEach(function (ev) { holdBtn.addEventListener(ev, cancelHold); });
    holdBtn.addEventListener('keydown', function (e) { if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) startHold(e); });
    holdBtn.addEventListener('keyup', function (e) { if (e.key === ' ' || e.key === 'Enter') cancelHold(); });
    holdBtn.addEventListener('contextmenu', function (e) { e.preventDefault(); });
    sosForm.addEventListener('submit', function (e) {
      if (!armed) { e.preventDefault(); toast('Hold to send', 'Press and hold the SOS button for two seconds.', 'high'); return; }
      if (!navigator.onLine) {
        e.preventDefault(); armed = false; cancelHold();
        var fd = new FormData(sosForm), items = loadOutbox();
        items.push({ type: 'sos', saved_at: new Date().toISOString(), fields: { category_code: fd.get('category_code'), note: fd.get('note') || '',
          latitude: fd.get('latitude'), longitude: fd.get('longitude'), is_simulation: !!fd.get('is_simulation') } });
        saveOutbox(items);
        showCritical('NO CONNECTION — SOS QUEUED', 'Your SOS will send automatically when signal returns. Call control or 999 now.',
          document.getElementById('call-control') ? document.getElementById('call-control').href : 'tel:999');
      }
    });
  }

  // ---------- PWA ----------
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(function () {});
})();
