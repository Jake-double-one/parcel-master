/* Service worker: makes the app installable, keeps its shell available
   offline and shows push messages. Data always comes fresh from the server. */
// A new name empties the old cache, which could hold an error page for good.
const CACHE = "parcelmaster-shell-v2";

// The app's own page says so in a header. A sign-in page a proxy puts in its
// place, answered with 200, does not, and must never be kept as the app.
const ours = (response) => response.ok && !response.redirected && response.headers.has("X-Parcel-Master");

self.addEventListener("install", (event) => {
  // The page and the files it names, so that the app starts without the server
  // from the first visit on, not only from the second.
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE);
      const page = await fetch("/");
      if (!ours(page)) return;
      await cache.put("/", page.clone());
      const files = (await page.text()).match(/\/assets\/[^"'\s)]+/g) ?? [];
      await Promise.all(
        [...new Set(files)].map((file) =>
          fetch(file)
            .then((answer) => (answer.ok ? cache.put(file, answer) : undefined))
            .catch(() => undefined),
        ),
      );
    })().catch(() => undefined),
  );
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
    // Network first, so a new version shows up at once (the server tells the
    // browser not to keep the page); the cache is for offline. The request goes
    // out as the browser made it: a proxy tells a page load from a call for data
    // by it. Only the app's own page is kept, never an error or a sign-in page.
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (ours(response) && url.pathname === "/") {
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
      data: { shipment_id: message.shipment_id || null },
      // News of the same shipment takes the place of the last one, and is heard.
      renotify: Boolean(message.shipment_id),
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windows) => {
      // A tap leads to the shipment the news is about, in the app if it is open.
      const id = event.notification.data && event.notification.data.shipment_id;
      const existing = windows.find((client) => "focus" in client);
      if (!existing) return self.clients.openWindow(id ? `/?shipment=${id}` : "/");
      if (id) existing.postMessage({ type: "show-shipment", id });
      return existing.focus();
    }),
  );
});
