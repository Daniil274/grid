/* Grid's service worker, kept for one reason: on a phone a page cannot show a
 * system notification by itself.
 *
 * Chrome on Android has `new Notification(...)` and throws from it ("Illegal
 * constructor"); an iPhone shows web notifications only for a web app added to
 * the Home Screen. Both go through `registration.showNotification`, which the
 * page reaches through this registration (`web_chat/js/ui/alerts.js`).
 *
 * It catches nothing and caches nothing: the app's modules are fetched by the
 * page as before, and a stale cache here would outlive every deploy. The only
 * thing it does besides showing what the page asks for is a click: bring the
 * tallest Grid window forward with that chat open, or open a new one.
 */

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

/* The notification the server sends (web_chat/push.py): a turn that ended with
 * an answer, or a call waiting for the user's Allow/Decline. This is the only
 * way to reach a phone whose browser is in the background - there the page is
 * frozen and its timers, streams and events never run.
 *
 * A page that is on screen already announces these itself (ui/alerts.js), so
 * one that is focused and visible means the notification is a duplicate and is
 * left out: the user sees the toast, not the same news twice. */
self.addEventListener("push", (event) => {
  event.waitUntil(announce(event));
});

async function announce(event) {
  let message = null;
  try {
    message = event.data ? event.data.json() : null;
  } catch {
    message = null;
  }
  if (!message) return;
  const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  const watched = windows.some((client) => client.focused && client.visibilityState === "visible");
  if (watched) return;
  return self.registration.showNotification(message.title || "Grid", {
    body: message.body || "",
    tag: message.tag,
    renotify: true,
    requireInteraction: Boolean(message.sticky),
    icon: "/static/apple-touch-icon.png",
    badge: "/static/apple-touch-icon.png",
    timestamp: message.timestamp,
    data: { contextId: message.contextId ?? null, type: message.type ?? null },
  });
}

/* A phone that replaced its subscription (a reinstall, an expired endpoint)
 * cannot sign up from a push event: the page asks again on its next visit. */
self.addEventListener("pushsubscriptionchange", (event) => {
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windows) => {
      for (const client of windows) client.postMessage({ type: "grid:subscribe-push" });
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  const contextId = event.notification.data?.contextId ?? null;
  event.notification.close();
  event.waitUntil(reveal(contextId));
});

/** An open Grid window takes the chat itself; without one, open it here. */
async function reveal(contextId) {
  const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  for (const client of windows) {
    if (!client.url.startsWith(self.location.origin)) continue;
    client.postMessage({ type: "grid:open-chat", contextId });
    return client.focus();
  }
  const target = contextId ? `/?conversation=${encodeURIComponent(contextId)}` : "/";
  return self.clients.openWindow(target);
}
