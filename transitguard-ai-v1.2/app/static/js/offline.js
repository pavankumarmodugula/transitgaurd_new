/* Offline page: poll the server and return to the page the user wanted once it is reachable again. */
(function () {
  var status = document.getElementById('reconnect-status'), btn = document.getElementById('retry-now');
  function check() {
    fetch('/api/health', { cache: 'no-store', credentials: 'same-origin' }).then(function (r) {
      if (r.ok) { if (status) status.textContent = 'Back online — reloading…'; location.reload(); }
    }).catch(function () { if (status) status.textContent = 'Still unreachable at ' + new Date().toLocaleTimeString('en-GB') + '. Retrying every 5 seconds.'; });
  }
  if (btn) btn.addEventListener('click', check);
  setInterval(check, 5000);
})();
