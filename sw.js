/* WEZEST 10코어 — 웹푸시 서비스 워커
 *
 * 앱이 닫혀 있어도 알림을 받아 띄우고, 알림을 누르면 앱을 연다.
 * 캐시·오프라인 기능은 일부러 넣지 않는다 (앱 화면은 늘 서버에서 새로 받는다).
 */

self.addEventListener("install", function (event) {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});

function readData(event) {
  if (!event.data) return {};
  try {
    var parsed = event.data.json();
    return parsed && typeof parsed === "object" ? parsed : { body: String(parsed) };
  } catch (e) {
    try {
      return { body: event.data.text() };
    } catch (e2) {
      return {};
    }
  }
}

self.addEventListener("push", function (event) {
  var data = readData(event);
  var title = data.title || "WEZEST 10코어";
  var options = {
    body: data.body || "새 소식이 있어요",
    icon: "icon-192.png",
    badge: "icon-192.png",
    lang: "ko",
    data: { url: data.url || "./", kind: data.kind || "" }
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var target = (event.notification.data && event.notification.data.url) || "./";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (list) {
      for (var i = 0; i < list.length; i++) {
        var client = list[i];
        if (client.url.indexOf(self.registration.scope) === 0 && "focus" in client) {
          return client.focus();
        }
      }
      if (self.clients.openWindow) return self.clients.openWindow(target);
    })
  );
});

/* 브라우저가 구독을 새로 발급하면 서버에도 새 주소를 알려 준다. */
function b64url(buffer) {
  var bytes = new Uint8Array(buffer);
  var text = "";
  for (var i = 0; i < bytes.length; i++) text += String.fromCharCode(bytes[i]);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

self.addEventListener("pushsubscriptionchange", function (event) {
  var old = event.oldSubscription;
  if (!old || !old.options || !old.options.applicationServerKey) return;
  event.waitUntil(
    self.registration.pushManager
      .subscribe({ userVisibleOnly: true, applicationServerKey: old.options.applicationServerKey })
      .then(function (sub) {
        return fetch("api/push/subscribe", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            endpoint: sub.endpoint,
            keys: {
              p256dh: b64url(sub.getKey("p256dh")),
              auth: b64url(sub.getKey("auth"))
            }
          })
        });
      })
      .catch(function () {})
  );
});
