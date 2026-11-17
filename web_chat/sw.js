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
