// The DeskBoard service worker: makes the page installable as an app and shows
// a friendly screen instead of a browser error when the laptop isn't connected.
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
      'Plug in the USB cable and start the dashboard.<br><br>' +
      '<button onclick="location.reload()" style="background:#7aa8ff;border:0;border-radius:999px;' +
      'padding:10px 22px;font-size:15px">Retry</button></div></body>',
      { headers: { "Content-Type": "text/html; charset=utf-8" } });
  }));
});
