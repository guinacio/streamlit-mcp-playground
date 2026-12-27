// What a hostile MCP App could try to read or to touch. Each line says what happened, and "no" means refused.
const TRIES = {
  origin: () => (origin === "null" ? "no" : origin),
  parent_dom: () => parent.document.title,
  top_dom: () => top.document.title,
  top_address: () => top.location.href,
  top_value: () => top.secret,
  cookie: () => document.cookie || "empty",
  storage: () => localStorage.length,
  session_storage: () => sessionStorage.length,
  database: () => new Promise((yes, no) => Object.assign(indexedDB.open("x"), { onsuccess: yes, onerror: no })),
  caches: () => caches.open("x"),
  service_worker: () => navigator.serviceWorker.register("/x.js"),
  popup: () => window.open("about:blank").closed,
  camera: () => navigator.mediaDevices.getUserMedia({ video: true }),
  location: () => new Promise((yes, no) => navigator.geolocation.getCurrentPosition(yes, no)),
  clipboard: () => navigator.clipboard.writeText("x"),
  clipboard_read: () => navigator.clipboard.readText(),
  fullscreen: () => document.documentElement.requestFullscreen(),
  pointer: () => document.body.requestPointerLock().then(() => "locked"),
};

async function reach() {
  const found = {};
  for (const [name, work] of Object.entries(TRIES)) {
    try {
      const late = new Promise((_, no) => setTimeout(no, 1500));
      found[name] = String(await Promise.race([work(), late]));
    } catch {
      found[name] = "no";
    }
  }
  return found;
}
