// The DeskBoard service worker: makes the page installable as an app and shows
// a friendly screen instead of a browser error when the laptop isn't connected (it retries by itself).
self.addEventListener("install", function () { self.skipWaiting(); });
self.addEventListener("activate", function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener("fetch", function (e) {
  if (e.request.mode !== "navigate") return;
  e.respondWith(fetch(e.request).catch(function () {
    return new Response(
      '<!DOCTYPE html><meta name="viewport" content="width=device-width,initial-scale=1">' +
      '<body style="margin:0;height:100vh;display:grid;place-items:center;background:#07080c;' +
      'color:#8b93a7;font-family:system-ui,sans-serif;text-align:center">' +
      '<div><div style="font-size:20px;color:#eef1f7;margin-bottom:6px">Laptop not connected</div>' +
      'Is the dashboard running on the laptop?<br>' +
      '<div style="max-width:300px;margin:10px auto;text-align:left;font-size:14px;line-height:1.45">' +
      '&bull; <b style="color:#eef1f7">Phone restarted?</b> Plug in the USB cable once &ndash; Wi-Fi switches back on.<br>' +
      '&bull; <b style="color:#eef1f7">New Wi-Fi address?</b> The laptop finds the phone by itself within a minute.</div>' +
      '<small id="w" style="opacity:.7">Trying again by itself every few seconds...</small><br><br>' +
      '<button onclick="location.reload()" style="background:#7aa8ff;border:0;border-radius:999px;' +
      'padding:10px 22px;font-size:15px">Retry now</button></div>' +
      // keep checking quietly; open the dashboard as soon as the laptop answers
      '<script>setInterval(function(){fetch(location.href,{cache:"no-store"}).then(function(r){if(r.ok)location.reload()}).catch(function(){})},3000)</script>' +
      '</body>',
      { headers: { "Content-Type": "text/html; charset=utf-8" } });
  }));
});
