import json

from srv.web.branding import OFFLINE_ACCENT_COOKIE, OFFLINE_PRODUCT_COOKIE
from srv.web.integrity import DEFAULT_PRODUCT_NAME, STATUS_PAGE


OFFLINE_REGISTRATION = """<script>
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/bundled-assets/offline-worker.js", {scope: "/"})
    .catch((error) => console.warn("Could not install the offline page", error));
}
</script>
<script defer src="/bundled-assets/offline-client.js"></script>"""

OFFLINE_CONTENT = r"""<h1>Unable to reach {product}</h1>
<p id="connection-help">Ensure your device is connected to the network/internet and try again</p>
<button type="button" id="retry">Try again</button>
<script>
function readCookie(name) {
  const prefix = name + "=";
  const cookie = document.cookie.split(";").map((value) => value.trim())
    .find((value) => value.startsWith(prefix));
  try {
    return cookie ? decodeURIComponent(cookie.slice(prefix.length)) : "";
  } catch {
    return "";
  }
}

const product = readCookie("{product_cookie}");
if (product) {
  document.querySelector("h1").textContent = "Unable to reach " + product;
  document.title = product;
}
document.documentElement.dataset.statusAccent = readCookie("{accent_cookie}") || "orange";

function isInternalAddress(hostname) {
  if (hostname.startsWith("[")) {
    const address = hostname.slice(1, -1);
    return address === "::1" || /^(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):/i.test(address);
  }
  if (!/^(?:\d{1,3}\.){3}\d{1,3}$/.test(hostname)) return false;
  const [first, second] = hostname.split(".").map(Number);
  return first === 10 || first === 127 ||
    (first === 172 && second >= 16 && second <= 31) ||
    (first === 192 && second === 168) ||
    (first === 169 && second === 254) ||
    (first === 100 && second >= 64 && second <= 127);
}

if (isInternalAddress(window.location.hostname)) {
  document.getElementById("connection-help").textContent =
    "Ensure your device and the server are on the same network";
}
document.getElementById("retry").addEventListener("click", () => window.location.reload());
</script>"""
OFFLINE_PAGE = (
    STATUS_PAGE.replace("{title}", DEFAULT_PRODUCT_NAME)
    .replace("{accent}", "orange")
    .replace(
        "{content}",
        OFFLINE_CONTENT.replace("{product}", DEFAULT_PRODUCT_NAME)
        .replace("{product_cookie}", OFFLINE_PRODUCT_COOKIE)
        .replace("{accent_cookie}", OFFLINE_ACCENT_COOKIE),
    )
)

OFFLINE_CLIENT = """(() => {
let toast;
let connectionCheck;

function showOffline() {
  if (!toast) {
    toast = document.createElement("div");
    toast.setAttribute("role", "status");
    toast.style.cssText = "position:fixed;z-index:2147483647;left:50%;" +
      "bottom:calc(1rem + env(safe-area-inset-bottom));transform:translateX(-50%);" +
      "padding:.65rem 1rem;border-radius:8px;background:#252525;color:#fff;" +
      "box-shadow:0 2px 8px #0004;font:inherit;pointer-events:none";
    document.body.append(toast);
  }
  toast.hidden = false;
  if (!toast.textContent) toast.textContent = "Unable to connect";
}

function canReachServer() {
  if (!navigator.onLine) return Promise.resolve(false);
  if (!connectionCheck) {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    connectionCheck = fetch("/bundled-assets/connection-check", {
      method: "HEAD",
      cache: "no-store",
      signal: controller.signal
    }).then((response) => response.status !== 502 && response.status !== 504, () => false)
      .finally(() => {
        window.clearTimeout(timeout);
        connectionCheck = null;
      });
  }
  return connectionCheck;
}

async function refreshConnection() {
  if (!await canReachServer() || !navigator.onLine) {
    showOffline();
    return;
  }
  if (toast) {
    toast.hidden = true;
    toast.textContent = "";
  }
}

window.addEventListener("offline", showOffline);
window.addEventListener("online", refreshConnection);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshConnection();
});
window.setInterval(() => {
  if (!document.hidden) refreshConnection();
}, 15000);

if (!navigator.onLine) showOffline();
})();
"""

OFFLINE_WORKER = "const offlinePage = " + json.dumps(OFFLINE_PAGE) + ";\n" + """
const cacheName = "ops-offline";
const offlineKey = "/bundled-assets/offline-page.html";

function offlineResponse() {
  return new Response(offlinePage, {
    status: 503,
    headers: {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}
  });
}

async function installOfflinePage() {
  try {
    const cache = await caches.open(cacheName);
    await cache.put(offlineKey, offlineResponse());
  } catch {
  }
  await self.skipWaiting();
}

async function savedOfflinePage() {
  try {
    const saved = await caches.match(offlineKey, {cacheName});
    if (saved) return saved;
  } catch {
  }
  return offlineResponse();
}

self.addEventListener("install", (event) => event.waitUntil(installOfflinePage()));
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

async function loadPage(request) {
  let deadline;
  try {
    const pending = fetch(request);
    let response = await Promise.race([
      pending,
      new Promise((resolve) => { deadline = setTimeout(resolve, 8000); })
    ]);
    if (!response && new URL(request.url).pathname === "/admin/marketplace") {
      const check = await fetch("/bundled-assets/connection-check", {
        method: "HEAD",
        cache: "no-store",
        signal: AbortSignal.timeout(5000)
      });
      if (check.status === 204) response = await pending;
    }
    if (response && response.status !== 502 && response.status !== 504) return response;
  } catch {
  } finally {
    clearTimeout(deadline);
  }
  return savedOfflinePage();
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.mode !== "navigate" || request.method !== "GET" ||
      new URL(request.url).origin !== self.location.origin) return;

  event.respondWith(loadPage(request));
});
"""
