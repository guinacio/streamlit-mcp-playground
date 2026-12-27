// Draws the tree that ui/view.py sends. Everything from Python is data. No text becomes HTML.
const ICONS = __ICONS__;
const TAGS = new Set(
  ("a aside b button code dd div dl dt em footer h1 h2 h3 header i img input label li nav p pre section small span " +
    "table tbody td th thead tr ul").split(" "),
);
const PLAIN = new Set(["class", "title", "role", "alt", "colspan"]);
const FLAGS = new Set(["hidden", "disabled"]);
const SIZES = new Set(["left", "width", "second"]);
const IMAGE = /^data:image\/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+$/;
const seen = new Set(); // questions that were scrolled into view

// The page draws itself again with a timer of Streamlit. When a click arrives at a bad moment, that timer can get lost.
// Then the page would stand still, and the session would end. So this looks whether the timer still leaves its mark.
// The browser can load this script more than once, so what the copies share is on `window`.
const life = (window._mcpLife ||= { every: 0, at: 0, look: null });
clearInterval(window._mcpWatch);
window._mcpWatch = setInterval(() => {
  if (!life.at || !life.look) return;
  // A new run takes the focus from a field of a dialog, so there it waits as long as the session allows.
  const patience = document.querySelector("[role=dialog]") ? 90_000 : life.every * 1.5 + 4000;
  if (performance.now() - life.at < patience) return;
  life.at = performance.now();
  life.look();
}, 1000);

// An MCP App can move what is around it, and can make a question come and go. So a click that was meant for something
// else could land on a button that decides. While an app is open, such a button works only after all of them stayed in
// their places for a moment. It looks grey until then, see style.css.
const STILL = 1000; // ms
const DECIDES =
  ".decide :is(button, a), .asks button, .told button, .out .btn, .app-head button, [class*='st-key-asked-'] button";
const HARMLESS = "[class*='st-key-decline-'], [class*='st-key-cancel-']";
const guard = (window._mcpGuard ||= { at: -STILL, seen: -STILL, places: [] });
function checkPlaces() {
  const now = performance.now();
  if (document.querySelector("iframe.mcp-app, .st-key-app-asks :is(.decide, .head)")) guard.seen = now;
  else if (now - guard.seen > STILL) {
    guard.places = [];
    return false;
  }
  const places = [...document.querySelectorAll(DECIDES)].map((el) => {
    const { left, top } = el.getBoundingClientRect();
    return [JSON.stringify(el._act) ?? el.textContent, left, top]; // in the window, so scrolling counts too
  });
  const same = ([name, left, top], [other, x, y]) => name === other && Math.abs(left - x) < 4 && Math.abs(top - y) < 4;
  if (places.length !== guard.places.length || !places.every((one, n) => same(one, guard.places[n]))) {
    Object.assign(guard, { at: now, places });
  }
  return now - guard.at < STILL;
}
clearInterval(window._mcpPlaces);
window._mcpPlaces = setInterval(() => document.documentElement.toggleAttribute("data-wait", checkPlaces()), 100);
function tooEarly(event) {
  const el = event.target.closest?.(DECIDES);
  if (!el || el.closest(HARMLESS)) return;
  const [verb, , answer] = el._act ?? ["answer", "", "accept"]; // without one it is a button of Streamlit, or a link
  if (!["app", "app_allow"].includes(verb) && !(verb === "answer" && answer === "accept")) return;
  if (!checkPlaces()) return;
  event.preventDefault(); // also for a link
  event.stopImmediatePropagation();
}
const PRESSES = ["pointerdown", "mousedown", "pointerup", "mouseup", "click", "auxclick"];
if (window._mcpEarly) for (const type of PRESSES) window.removeEventListener(type, window._mcpEarly, true);
window._mcpEarly = tooEarly;
for (const type of PRESSES) window.addEventListener(type, tooEarly, true);

function setAttributes(el, tag, attributes) {
  const old = el._attributes || {};
  for (const name of Object.keys(old)) if (!(name in attributes)) clear(el, name);
  for (const [name, value] of Object.entries(attributes)) {
    if (JSON.stringify(old[name]) === JSON.stringify(value)) continue;
    if (PLAIN.has(name) || /^aria-[a-z]+$/.test(name)) el.setAttribute(name, String(value));
    else if (FLAGS.has(name)) el[name] = Boolean(value);
    else if (name === "act") el._act = value;
    else if (name === "focus" || name === "follow") el._look = [name, value];
    else if (name === "beat") Object.assign(life, { every: Number(value[0]) * 1000, at: performance.now() });
    else if (name === "size") {
      for (const [key, number] of Object.entries(value)) {
        if (SIZES.has(key)) el.style.setProperty(`--${key}`, `${Number(number) || 0}%`);
      }
    } else if (name === "href" && tag === "a" && /^https?:\/\//i.test(value)) {
      el.href = value;
      el.target = "_blank";
      el.rel = "noopener noreferrer";
    } else if (name === "src" && tag === "img" && IMAGE.test(value)) el.src = value;
  }
  el._attributes = attributes;
}

function clear(el, name) {
  if (name === "act") el._act = undefined;
  else if (name === "focus" || name === "follow") el._look = undefined;
  else if (name === "size") el.removeAttribute("style");
  else if (FLAGS.has(name)) el[name] = false;
  else el.removeAttribute(name);
}

function build(node) {
  if (!Array.isArray(node)) return document.createTextNode(String(node));
  const [tag, attributes, ...children] = node;
  if (tag === "icon") {
    const span = document.createElement("span");
    span.className = "i";
    span.setAttribute("aria-hidden", "true");
    span._tag = `icon:${attributes.name}`;
    if (Object.hasOwn(ICONS, attributes.name)) span.innerHTML = ICONS[attributes.name];
    return span;
  }
  const el = document.createElement(TAGS.has(tag) ? tag : "span");
  el._tag = tag;
  setAttributes(el, tag, attributes);
  for (const child of children) el.appendChild(build(child));
  return el;
}

// Changes only what is different, so focus, scroll position and hover survive an update.
function update(parent, children) {
  children.forEach((node, index) => {
    const have = parent.childNodes[index];
    if (!have) parent.appendChild(build(node));
    else if (!Array.isArray(node)) {
      if (have.nodeType !== Node.TEXT_NODE) have.replaceWith(build(node));
      else if (have.data !== String(node)) have.data = String(node);
    } else if (node[0] === "icon") {
      if (have._tag !== `icon:${node[1].name}`) have.replaceWith(build(node));
    } else if (have._tag === node[0]) {
      setAttributes(have, node[0], node[1]);
      update(have, node.slice(2));
    } else have.replaceWith(build(node));
  });
  while (parent.childNodes.length > children.length) parent.lastChild.remove();
}

function look(root) {
  root.querySelectorAll("*").forEach((el) => {
    if (!el._look || el._looked === el._look[1]) return;
    const [kind, value] = el._look;
    const first = el._looked === undefined;
    el._looked = value;
    // A question must be on screen without scrolling, once. New text is followed only by a reader who is at the end.
    if (kind === "focus") {
      if (seen.has(value)) return;
      seen.add(value);
    } else if (!first && el.getBoundingClientRect().top > innerHeight + 160) return;
    if (el.closest(".st-key-app-asks")) return; // is on screen anyway, and nothing may move because of it
    document.fonts.ready.then(() => setTimeout(() => el.scrollIntoView({ block: "nearest" }), 120));
  });
}

// Escape, and a click beside the panel, close it. Then the focus goes back to where it was.
let opener = null;
function closePanel(event) {
  const panel = document.querySelector(".st-key-panel");
  if (!panel || document.querySelector("[role=dialog]")) return;
  if (event.type === "keydown") {
    if (event.key !== "Escape" || event.defaultPrevented || event.target.matches?.("input, textarea")) return;
  } else {
    // Only where the page behind the panel is dimmed. There a click must not reach what is under it.
    const dimmed = innerWidth <= 1200 || document.querySelector(".st-key-list");
    const free = ".st-key-panel, .st-key-v-servers, .st-key-save-list, .st-key-session"; // the sidebar is not dimmed
    const inPage = document.getElementById("root")?.contains(event.target); // an open list of choices is outside
    if (!dimmed || !inPage || event.target.closest(free)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.type !== "click") return;
  }
  panel.querySelector(".close")?.click();
}
if (window._mcpClose) for (const type of ["keydown", "pointerdown", "mousedown", "click"]) {
  document.removeEventListener(type, window._mcpClose, true);
}
window._mcpClose = closePanel;
for (const type of ["keydown", "pointerdown", "mousedown", "click"]) document.addEventListener(type, closePanel, true);

export default function ({ data, parentElement, setTriggerValue }) {
  let root = parentElement.querySelector(":scope > .mcp");
  if (!root) {
    root = document.createElement("div");
    root.className = "mcp";
    parentElement.appendChild(root);
  }
  // Dialogs are drawn outside the element where Streamlit sets color-scheme, and light-dark() needs it.
  if (data.theme) root.style.colorScheme = data.theme === "dark" ? "dark" : "light";
  update(root, [data.tree]);
  look(root);
  if (root.querySelector(":scope > .top")) life.look = () => setTriggerValue("act", ["look"]);
  root.onclick = (event) => {
    let el = event.target;
    while (el && el !== root && !el._act) el = el.parentNode;
    if (!el || el === root || el.disabled) return;
    if (["call", "server"].includes(el._act[0])) opener = el;
    if (el._act[0] === "close" && opener) setTimeout(() => opener?.isConnected && opener.focus(), 50);
    setTriggerValue("act", el._act);
  };
}
