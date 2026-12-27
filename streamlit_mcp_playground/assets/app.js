// The frame of one MCP App. It makes the frame of the proxy, passes messages on, and counts them. Python decides.
//
// Streamlit has no channel for messages, so both sides keep numbered messages until the other side says that it has
// them. A run of the page that is cut off, or that comes twice, then loses nothing and repeats nothing.
const [LOW, HIGH] = [80, 720]; // pixels
const PAUSE = 250; // ms between two reports to Python. Each one is a run of the page.
const CLICK = 1000; // ms after a click in the page without a report. A run that starts during another one can undo it.
const PER_SECOND = 200; // messages
const WAITING = 100; // messages that Python does not have yet
const SIZE = 1_000_000; // characters in them
const RESERVED = "ui/notifications/sandbox-";
const TYPING = 1000; // ms after a key or a click in the page in which no app gets the keyboard
const THEFTS = 3; // in five seconds. An app that takes the keyboard more often than that is closed.

// What the person used last in the page. For some seconds after a click in an app the browser lets that app take the
// keyboard at any time, also in the middle of a password that is typed in the page.
const page = { used: -TYPING, clicked: -CLICK, element: null };
// A click in a frame, or the frame that got the keyboard, is no use of the page.
const inFrame = (event) => event.composedPath()[0].tagName === "IFRAME";
for (const name of ["pointerdown", "keydown"])
  addEventListener(name, (event) => event.key !== "Tab" && !inFrame(event) && (page.used = performance.now()), true);
for (const name of ["pointerdown", "click"]) // the second one is also Enter on a button
  addEventListener(name, (event) => !inFrame(event) && (page.clicked = performance.now()), true);
addEventListener("focusin", (event) => !inFrame(event) && (page.element = event.composedPath()[0]), true);

class App {
  constructor(parent, url) {
    this.url = url;
    this.origin = new URL(url).origin;
    this.mount = crypto.randomUUID?.() ?? String(Math.random()); // a frame that was made again is a new app
    this.got = 0; // the last message from Python
    this.out = []; // [number, text] for Python
    this.number = 0;
    this.ready = false;
    this.stopped = "";
    this.counts = {};
    this.frame = document.createElement("iframe");
    this.frame.className = "mcp-app";
    this.frame.setAttribute("sandbox", "allow-scripts allow-same-origin"); // the origin is that of the proxy
    this.frame.referrerPolicy = "no-referrer";
    this.frame.src = url;
    this.listen = (event) => {
      if (event.source === this.frame.contentWindow && event.origin === this.origin) this.receive(event.data);
    };
    this.guard = () => setTimeout(() => this.keepKeyboard());
    addEventListener("message", this.listen);
    addEventListener("blur", this.guard);
    parent.appendChild(this.frame);
  }

  end(why = "") {
    this.stopped ||= why;
    removeEventListener("message", this.listen);
    removeEventListener("blur", this.guard);
    this.frame.remove();
  }

  // The keyboard is with the app now. Not when the person is busy in the page, or has to answer a question there.
  keepKeyboard() {
    const taken = this.frame.isConnected && this.frame.getRootNode().activeElement === this.frame;
    if (!taken || !(this.frame.inert || performance.now() - page.used < TYPING)) return;
    this.frame.blur();
    if (page.element?.isConnected) page.element.focus({ preventScroll: true });
    if (this.often("thefts", 5000) > THEFTS) this.stop("flood");
  }

  // How often something happened in this period.
  often(what, period = 1000) {
    const now = performance.now();
    const last = this.counts[what];
    if (!last || now - last.at > period) this.counts[what] = { at: now, count: 0 };
    return ++this.counts[what].count;
  }

  // From the view, except for the first one, which is from the proxy. Nothing in it can be trusted.
  receive(message) {
    if (this.often("messages") > PER_SECOND) return this.stop("flood");
    if (message?.method === `${RESERVED}proxy-ready`) {
      this.ready = true;
      return this.deliver();
    }
    if (message?.method === `${RESERVED}unsafe`) return this.stop("browser");
    if (message?.method === "ui/notifications/size-changed") {
      const height = Number(message.params?.height);
      if (height > 0) this.frame.style.height = `${Math.min(HIGH, Math.max(LOW, Math.ceil(height)))}px`;
      return;
    }
    let text;
    try {
      text = JSON.stringify(message) ?? "null";
    } catch {
      text = "null"; // not JSON. Python counts it as a bad message.
    }
    const waiting = this.out.reduce((sum, [, one]) => sum + one.length, text.length);
    if (waiting > SIZE || this.out.length >= WAITING) return this.stop("flood");
    this.out.push([++this.number, text]);
    this.report();
  }

  stop(why) {
    this.end(why);
    this.out = [];
    this.report();
  }

  update(data, tell) {
    this.data = data;
    this.tell = tell;
    if (data.mount === this.mount) this.out = this.out.filter(([number]) => number > data.seen);
    this.frame.title = data.title;
    this.frame.inert = Boolean(data.inert); // a question is open. A click that was meant for the app must not count.
    this.keepKeyboard(); // `inert` alone leaves it with the app
    this.deliver();
    if (this.told !== this.state()) this.report();
  }

  // Messages of Python for this frame. Those for an earlier one are of no use to it.
  deliver() {
    if (!this.ready || !this.data || this.stopped) return;
    for (const [number, message] of this.data.messages) {
      if (number <= this.got || (this.data.mount && this.data.mount !== this.mount)) continue;
      this.got = number;
      this.frame.contentWindow.postMessage(message, this.origin);
    }
    this.report();
  }

  state() {
    return JSON.stringify({ mount: this.mount, got: this.got, stopped: this.stopped, out: this.out });
  }

  report() {
    if (this.timer || !this.tell) return;
    const pause = () => Math.max(0, (this.at ?? -PAUSE) + PAUSE - performance.now(), page.clicked + CLICK - performance.now());
    this.timer = setTimeout(() => {
      this.timer = 0;
      if (pause() > 5) return this.report(); // there was a click in the meantime
      if (this.data.hold || this.told === this.state()) return; // a run of the page would disturb an open dialog
      this.at = performance.now();
      this.told = this.state();
      this.tell("box", JSON.parse(this.told));
    }, pause());
  }
}

export default function ({ data, parentElement, setStateValue }) {
  let app = parentElement._app;
  if (app?.url !== data.url) {
    app?.end();
    app = parentElement._app = new App(parentElement, data.url);
  }
  app.update(data, setStateValue);
  return () => {
    if (!parentElement.isConnected) app.end();
  };
}
