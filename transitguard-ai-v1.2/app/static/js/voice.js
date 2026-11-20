/* Voice reporting: speech-to-text (browser or server), AI preview, confirm before sending, text-to-speech read-back.
   Disabled unless the driver confirms they are stopped; paused automatically if the device reports movement. */
(function () {
  'use strict';
  var app = document.getElementById('voice-app'); if (!app) return;
  var stopped = document.getElementById('stopped'), mic = document.getElementById('mic'), statusEl = document.getElementById('mic-status');
  var transcript = document.getElementById('transcript'), analyzeBtn = document.getElementById('analyze');
  var confirmForm = document.getElementById('confirm-form'), movingWarn = document.getElementById('moving-warning');
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  var recognition = null, recorder = null, chunks = [], recording = false, moving = false, audioBlob = null;

  function setStatus(t) { statusEl.textContent = t; }
  function updateMic() { mic.disabled = !stopped.checked || moving; }
  stopped.addEventListener('change', updateMic);

  // Movement guard (uses device speed if the browser provides it; nothing is sent to the server).
  if (navigator.geolocation && navigator.geolocation.watchPosition) {
    navigator.geolocation.watchPosition(function (p) {
      moving = p.coords.speed !== null && p.coords.speed > 2; // ~7 km/h
      movingWarn.classList.toggle('hidden', !moving);
      if (moving && recording) stop();
      updateMic();
    }, function () {}, { enableHighAccuracy: true, maximumAge: 5000 });
  }

  function startRecorder() {
    if (!navigator.mediaDevices || !window.MediaRecorder) return Promise.resolve(false);
    return navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      chunks = []; recorder = new MediaRecorder(stream);
      recorder.ondataavailable = function (e) { if (e.data.size) chunks.push(e.data); };
      recorder.onstop = function () {
        stream.getTracks().forEach(function (t) { t.stop(); });
        audioBlob = new Blob(chunks, { type: (recorder.mimeType || 'audio/webm').split(';')[0] });
        if (!SR) serverTranscribe(audioBlob);
      };
      recorder.start(); return true;
    }).catch(function () { setStatus('Microphone permission denied. You can type your report instead.'); return false; });
  }

  function serverTranscribe(blob) {
    setStatus('Transcribing…');
    var fd = new FormData(); fd.append('file', blob, 'report.' + (blob.type.indexOf('ogg') >= 0 ? 'ogg' : 'webm'));
    fetch('/api/voice/transcribe', { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-CSRF-Token': TG.csrf } })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail); return j; }); })
      .then(function (j) { transcript.value = j.text; setStatus('Transcribed (' + j.provider + '). Check the text, then tap “Prepare report”.'); })
      .catch(function (e) { setStatus((e.message || 'Transcription unavailable') + ' The recording will be attached — please type a short description.'); });
  }

  function start() {
    audioBlob = null; recording = true; mic.classList.add('recording'); mic.setAttribute('aria-label', 'Stop recording');
    setStatus('Listening… tap again to stop.');
    startRecorder();
    if (SR) {
      recognition = new SR(); recognition.lang = 'en-GB'; recognition.continuous = true; recognition.interimResults = true;
      var base = transcript.value ? transcript.value + ' ' : '';
      recognition.onresult = function (e) {
        var text = '';
        for (var i = 0; i < e.results.length; i++) text += e.results[i][0].transcript;
        transcript.value = base + text;
      };
      recognition.onerror = function (e) { setStatus('Speech recognition error: ' + e.error + '. You can type instead.'); };
      recognition.onend = function () { if (recording) stop(); };
      try { recognition.start(); } catch (e) {}
    }
  }
  function stop() {
    recording = false; mic.classList.remove('recording'); mic.setAttribute('aria-label', 'Start recording');
    if (recognition) { try { recognition.stop(); } catch (e) {} recognition = null; }
    if (recorder && recorder.state !== 'inactive') recorder.stop();
    if (SR) setStatus('Done. Check the text, then tap “Prepare report”.');
  }
  mic.addEventListener('click', function () { if (mic.disabled) return; recording ? stop() : start(); });

  analyzeBtn.addEventListener('click', function () {
    var text = transcript.value.trim();
    if (!text && !audioBlob) { setStatus('Say or type what happened first.'); return; }
    var fd = new FormData(); fd.append('text', text); fd.append('transport_type', app.dataset.transport || 'bus');
    analyzeBtn.disabled = true; analyzeBtn.textContent = 'Analysing…';
    fetch('/api/incidents/analyze', { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-CSRF-Token': TG.csrf } })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || r.status); return j; }); })
      .then(function (a) {
        document.getElementById('analysis').innerHTML = TG.renderAnalysis(a);
        document.getElementById('final-description').value = text || '(voice recording attached)';
        var sel = document.getElementById('v-category'); sel.value = a.category_code;
        var note = document.getElementById('audio-note');
        if (audioBlob && window.DataTransfer) {
          try {
            var dt = new DataTransfer(); dt.items.add(new File([audioBlob], 'voice-report.webm', { type: audioBlob.type || 'audio/webm' }));
            document.getElementById('audio-file').files = dt.files; note.textContent = 'Your voice recording will be attached (encrypted).';
          } catch (e) { note.textContent = ''; }
        }
        confirmForm.classList.remove('hidden'); app.classList.add('hidden');
        confirmForm.dataset.readback = 'Prepared report. ' + a.category_name + ', severity ' + a.severity + '. ' + a.summary + ' Tap confirm to send.';
        TG.speak(confirmForm.dataset.readback);
        confirmForm.scrollIntoView({ behavior: 'smooth' });
      })
      .catch(function (e) { setStatus('Could not analyse (' + e.message + '). You can still send it from the Report page.'); })
      .finally(function () { analyzeBtn.disabled = false; analyzeBtn.textContent = 'Prepare report'; });
  });
  document.getElementById('speak').addEventListener('click', function () { TG.speak(confirmForm.dataset.readback || ''); });
  document.getElementById('restart').addEventListener('click', function () { confirmForm.classList.add('hidden'); app.classList.remove('hidden'); });
  if (!SR && !window.MediaRecorder) setStatus('Voice input is not supported in this browser — type your report and tap “Prepare report”.');
})();
