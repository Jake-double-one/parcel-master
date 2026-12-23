/* Service worker: makes the app installable, keeps its shell available
   offline and shows push messages. Data always comes fresh from the server. */
// A new name empties the old cache, which could hold an error page for good.
const CACHE = "parcelmaster-shell-v2";

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(["/"])));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/")) {
    return;
  }
  if (request.mode === "navigate") {
    // Network first and past the browser's own cache, so a new version shows up
    // at once; the cache is for offline. Only the app's page itself is kept, and
    // only a good answer: never an error or the page of a sign-in in front of it.
    event.respondWith(
      fetch(request, { cache: "no-cache" })
        .then((response) => {
          if (response.ok && !response.redirected && url.pathname === "/") {
            const copy = response.clone();
            caches.open(CACHE).then((cache) => cache.put("/", copy));
          }
          return response;
        })
        .catch(() => caches.match("/").then((hit) => hit ?? Response.error())),
    );
    return;
  }
  if (url.pathname.startsWith("/assets/")) {
    // Built files carry a hash in their name and never change.
    event.respondWith(
      caches.match(request).then(
        (hit) =>
          hit ??
          fetch(request).then((response) => {
            if (response.ok) {
              // An error under this name would otherwise be served for good.
              const copy = response.clone();
              caches.open(CACHE).then((cache) => cache.put(request, copy));
            }
            return response;
          }),
      ),
    );
  }
});

self.addEventListener("push", (event) => {
  let message = { title: "Parcel Master", body: "" };
  try {
    message = { ...message, ...event.data.json() };
  } catch {
    // A push without readable content still deserves a notification.
  }
  event.waitUntil(
    self.registration.showNotification(message.title, {
      body: message.body,
      icon: "/icon-192.png",
      // Android shows the badge as a mask: only its shape counts, so it is white on clear.
      badge: "/badge-96.png",
      tag: message.shipment_id ? `shipment-${message.shipment_id}` : undefined,
      // News of the same shipment takes the place of the last one, and is heard.
      renotify: Boolean(message.shipment_id),
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windows) => {
      const existing = windows.find((client) => "focus" in client);
      return existing ? existing.focus() : self.clients.openWindow("/");
    }),
  );
});
