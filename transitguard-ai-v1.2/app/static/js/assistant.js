/* Driver AI assistant chat: send questions, show answers, voice input and read-aloud. */
(function () {
  'use strict';
  var form = document.getElementById('chat-form'); if (!form) return;
  var log = document.getElementById('chat-log'), input = document.getElementById('message'), send = document.getElementById('ask-send');
  var stopped = document.getElementById('stopped-ack'), readAloud = document.getElementById('read-aloud'), micBtn = document.getElementById('ask-mic');
  var esc = TG.esc, busy = false;
  try { stopped.checked = sessionStorage.getItem('tg-stopped') === '1'; readAloud.checked = localStorage.getItem('tg-readaloud') === '1'; } catch (e) {}
  stopped.addEventListener('change', function () { try { sessionStorage.setItem('tg-stopped', stopped.checked ? '1' : '0'); } catch (e) {} });
  readAloud.addEventListener('change', function () { try { localStorage.setItem('tg-readaloud', readAloud.checked ? '1' : '0'); } catch (e) {} });

  function scroll() { log.scrollTop = log.scrollHeight; }
  function bubble(role, text, extra) {
    var w = document.getElementById('welcome'); if (w && role === 'user') w.remove();
    var div = document.createElement('div');
    div.className = 'msg ' + role + (extra && extra.emergency ? ' emergency' : '') + (extra && extra.thinking ? ' thinking' : '');
    var html = '<div class="bubble">' + esc(text) + '</div>';
    if (extra && extra.actions && extra.actions.length) {
      html += '<div class="msg-actions">' + extra.actions.map(function (a) {
        var danger = a.href.indexOf('tel:') === 0 || a.href === '/driver/sos';
        return '<a class="btn small ' + (danger ? 'danger' : 'secondary') + '" href="' + esc(a.href) + '">' + esc(a.label) + '</a>';
      }).join('') + '</div>';
    }
    if (extra && extra.meta) html += '<small class="muted">' + esc(extra.meta) + '</small>';
    div.innerHTML = html;
    log.insertBefore(div, document.getElementById('bottom'));
    scroll(); return div;
  }

  function ask(text) {
    text = (text || '').trim();
    if (!text || busy) return;
    if (!stopped.checked) { TG.toast('Safety check', 'Please confirm your vehicle is safely stopped before using the assistant.', 'high'); stopped.focus(); return; }
    busy = true; send.disabled = true;
    bubble('user', text, { meta: new Date().toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) });
    input.value = '';
    var thinking = bubble('assistant', 'Thinking…', { thinking: true });
    fetch('/api/assistant/ask', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': TG.csrf }, body: JSON.stringify({ message: text }) })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : 'Request failed'); return j; }); })
      .then(function (m) {
        thinking.remove();
        var src = (['anthropic', 'gemini', 'openai'].indexOf(m.provider) >= 0) ? (m.model || 'AI') : 'Offline assistant';
        if (m.cost_gbp !== null && m.cost_gbp !== undefined) src += ' · £' + m.cost_gbp.toFixed(5);
        bubble('assistant', m.content, { actions: m.actions, emergency: m.is_emergency,
          meta: src + (m.safety_filtered ? ' · safety-filtered' : '') + ' · ' + new Date(m.created_at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) });
        if (readAloud.checked || m.is_emergency) TG.speak(m.content.replace(/[⚠️•]/g, ''));
      })
      .catch(function (e) {
        thinking.remove();
        bubble('assistant', (navigator.onLine ? 'Sorry, I could not answer that (' + e.message + ').' : 'You are offline.') + ' If anyone is in danger call 999 and use SOS.', { emergency: true });
      })
      .finally(function () { busy = false; send.disabled = false; input.focus(); });
  }

  form.addEventListener('submit', function (e) { e.preventDefault(); ask(input.value); });
  input.addEventListener('keydown', function (e) { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(input.value); } });
  document.querySelectorAll('.chip').forEach(function (c) { c.addEventListener('click', function () { ask(c.dataset.q); }); });

  // Voice question (browser speech recognition, en-GB)
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition, rec = null;
  if (!SR) { micBtn.title = 'Voice input not supported in this browser'; micBtn.disabled = true; }
  micBtn.addEventListener('click', function () {
    if (!SR) return;
    if (!stopped.checked) { TG.toast('Safety check', 'Confirm your vehicle is safely stopped first.', 'high'); return; }
    if (rec) { rec.stop(); return; }
    rec = new SR(); rec.lang = 'en-GB'; rec.interimResults = true;
    micBtn.classList.add('recording');
    rec.onresult = function (e) { var t = ''; for (var i = 0; i < e.results.length; i++) t += e.results[i][0].transcript; input.value = t; };
    rec.onend = function () { micBtn.classList.remove('recording'); rec = null; if (input.value.trim()) ask(input.value); };
    rec.onerror = function () { micBtn.classList.remove('recording'); rec = null; };
    rec.start();
  });
  // Stop if the device reports movement
  if (navigator.geolocation && navigator.geolocation.watchPosition) {
    navigator.geolocation.watchPosition(function (p) {
      if (p.coords.speed !== null && p.coords.speed > 2) { stopped.checked = false; try { sessionStorage.removeItem('tg-stopped'); } catch (e) {} }
    }, function () {}, { maximumAge: 5000 });
  }
  scroll();
})();
