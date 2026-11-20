/* Interactive incident map (Leaflet + OpenStreetMap). Live-updates on incident events. */
(function () {
  'use strict';
  if (!window.L) return;
  var map = L.map('map').setView([53.55, -2.2], 9);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19, attribution: '&copy; OpenStreetMap contributors' }).addTo(map);
  var colours = { critical: '#c62828', high: '#e67e00', medium: '#d4a300', low: '#1d4ed8' };
  var incLayer = L.layerGroup().addTo(map), routeLayer = L.layerGroup().addTo(map), wxLayer = L.layerGroup().addTo(map);
  var esc = TG.esc, focus = new URLSearchParams(location.search).get('focus'), fitted = false, markers = {};

  function get(url) { return fetch(url, { credentials: 'same-origin' }).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); }); }

  function loadIncidents() {
    var activeOnly = document.getElementById('m-active').checked;
    get('/api/incidents?limit=500' + (activeOnly ? '&active_only=true' : '')).then(function (list) {
      incLayer.clearLayers(); markers = {};
      var bounds = [];
      list.forEach(function (i) {
        if (i.latitude == null) return;
        var resolved = i.status === 'resolved' || i.status === 'closed';
        var c = resolved ? '#16a34a' : colours[i.severity] || '#1d4ed8';
        var m = L.circleMarker([i.latitude, i.longitude], { radius: i.severity === 'critical' ? 12 : 9, color: '#fff', weight: 2, fillColor: c, fillOpacity: .95 })
          .bindPopup('<strong>' + esc(i.reference) + '</strong> ' + (i.is_sos ? '<b style="color:#c62828">SOS</b> ' : '') + (i.is_simulation ? '<i>(simulation)</i>' : '') +
            '<br>' + esc(i.title) + '<br><b>' + esc(i.severity.toUpperCase()) + '</b> · ' + esc(i.status) +
            '<br><small>' + esc((i.ai_summary || '').slice(0, 160)) + '</small><br>Vehicle ' + esc(i.vehicle || '—') + ' · Route ' + esc(i.route || '—') +
            '<br><a href="/control/incidents/' + i.id + '">Manage incident →</a>');
        m.addTo(incLayer); markers[i.id] = m; bounds.push([i.latitude, i.longitude]);
      });
      if (focus && markers[focus]) { map.setView(markers[focus].getLatLng(), 14); markers[focus].openPopup(); focus = null; fitted = true; }
      else if (!fitted && bounds.length) { map.fitBounds(bounds, { padding: [40, 40], maxZoom: 12 }); fitted = true; }
    }).catch(function () { TG.toast('Map', 'Could not load incidents.', 'high'); });
  }
  function loadRoutes() {
    get('/api/reference/routes').then(function (routes) {
      routeLayer.clearLayers();
      routes.forEach(function (r) {
        var pts = (r.waypoints || []).map(function (w) { return [w[0], w[1]]; }); if (pts.length < 2) return;
        L.polyline(pts, { color: r.transport_type === 'train' ? '#6d28d9' : '#0b3d91', weight: 4, opacity: .55, dashArray: r.transport_type === 'train' ? '8 8' : null })
          .bindTooltip(r.code + ' — ' + r.name).addTo(routeLayer);
        if (!fitted) map.fitBounds(pts, { padding: [40, 40] });
      });
    });
  }
  function loadWeather() {
    get('/api/weather/alerts').then(function (alerts) {
      wxLayer.clearLayers();
      alerts.forEach(function (a) {
        if (a.latitude == null) return;
        L.marker([a.latitude, a.longitude], { icon: L.divIcon({ className: '', html: '<div style="font-size:22px;filter:drop-shadow(0 1px 2px #000)">⛆</div>', iconSize: [24, 24] }) })
          .bindPopup('<strong>FORECAST: ' + esc(a.title) + '</strong>' + (a.is_simulation ? ' <i>(simulation)</i>' : '') + '<br>' + esc(a.message) + '<br><small>Until ' + new Date(a.valid_to).toLocaleString('en-GB') + '</small>')
          .addTo(wxLayer);
      });
    });
  }
  function toggle(id, layer) { document.getElementById(id).addEventListener('change', function (e) { e.target.checked ? map.addLayer(layer) : map.removeLayer(layer); }); }
  toggle('m-routes', routeLayer); toggle('m-weather', wxLayer);
  document.getElementById('m-active').addEventListener('change', loadIncidents);
  document.addEventListener('tg:incident', loadIncidents);
  loadRoutes(); loadIncidents(); loadWeather();
  setInterval(loadWeather, 5 * 60 * 1000);
})();
