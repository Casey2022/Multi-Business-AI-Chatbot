// static/site-chat.js: the chat button on a client's own website.
//
// Served by app.site_chat_script as /site/<slug>.js, which is this function
// followed by "(settings)": the frame's address, the websites it may appear
// on, the name, the button's words and colours. The client pastes one line:
//
//   <script src="https://answerwick.com/site/<slug>.js" defer></script>
//
// It runs on somebody else's page, so it keeps to itself: everything it
// draws is in a shadow root (their styles can't reach it, nor ours theirs),
// it sets no globals but one flag, and nothing of ours is loaded until the
// visitor opens the chat. The settings carry whole addresses because site
// "speed" plugins rename and merge scripts, so this can't ask where it came
// from. The mockup's widget (static/widget.js) is separate: it's part of our
// own pages and uses their stylesheet.
(function (settings) {
  "use strict";
  if (window.__answerwickChat) return;          // the line was pasted twice
  if (settings.hosts.indexOf(location.hostname.toLowerCase()) === -1) {
    console.warn("Answerwick chat: " + location.hostname + " isn't on this business's list of websites.");
    return;
  }
  window.__answerwickChat = true;

  const CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
    [hidden] { display: none !important; }
    .bubble { position: fixed; right: 20px; bottom: 20px; z-index: 2147483000;
      min-height: 48px; padding: 12px 20px; border: 0; border-radius: 999px; cursor: pointer;
      font-size: 16px; font-weight: 600; line-height: 1.3; box-shadow: 0 4px 16px rgba(0, 0, 0, .28); }
    .bubble:hover { filter: brightness(1.08); }
    button:focus-visible { outline: 3px solid #fff; box-shadow: 0 0 0 6px #1a1a1a; }
    .panel { position: fixed; right: 20px; bottom: 84px; z-index: 2147483000;
      width: min(400px, calc(100vw - 40px)); height: min(620px, calc(100vh - 110px));
      display: flex; flex-direction: column; overflow: hidden; background: #fff;
      border-radius: 14px; box-shadow: 0 10px 40px rgba(0, 0, 0, .3); }
    .head { display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 6px 6px 6px 16px; font-size: 16px; font-weight: 600; }
    .close { width: 44px; height: 44px; flex: none; border: 0; border-radius: 8px; cursor: pointer;
      background: transparent; color: inherit; font-size: 26px; line-height: 1; }
    iframe { flex: 1; width: 100%; border: 0; background: #fff; }
    @media (max-width: 700px) {
      .panel { inset: 0; width: 100%; height: 100%; height: 100dvh; border-radius: 0; }
      .bubble.is-open { display: none; }
    }
    @media print { .bubble, .panel { display: none; } }`;

  function make(tag, className, text) {
    const el = document.createElement(tag);
    el.className = className;
    if (text) el.textContent = text;
    return el;
  }

  function start() {
    const host = document.createElement("div");
    const root = host.attachShadow({ mode: "open" });
    try {                                        // not stopped by a strict site's rules
      const sheet = new CSSStyleSheet();
      sheet.replaceSync(CSS);
      root.adoptedStyleSheets = [sheet];
    } catch (e) {                                // older browsers
      root.appendChild(make("style", "", CSS));
    }

    const panel = make("div", "panel");
    panel.id = "panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", "Chat with " + settings.name);
    panel.hidden = true;
    const head = make("div", "head");
    const close = make("button", "close", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Close the chat");
    head.append(make("span", "", settings.name), close);
    panel.appendChild(head);

    const bubble = make("button", "bubble", settings.label);
    bubble.type = "button";
    bubble.setAttribute("aria-controls", "panel");
    bubble.setAttribute("aria-expanded", "false");
    for (const el of [head, bubble]) {
      el.style.background = settings.colour;
      el.style.color = settings.ink;
    }

    // Open on the next page too: a visitor who clicks a link mid-chat keeps
    // the chat in view. Not on a phone, where it covers the page they chose.
    const KEY = "answerwick-chat-open";
    function remember(open) {
      try { open ? sessionStorage.setItem(KEY, "1") : sessionStorage.removeItem(KEY); }
      catch (e) { /* storage blocked: it starts closed */ }
    }
    let frame = null;
    function show() {
      if (!frame) {
        frame = document.createElement("iframe");
        frame.title = "Chat with " + settings.name;
        frame.src = settings.frame;
        panel.appendChild(frame);
      }
      panel.hidden = false;
      bubble.classList.add("is-open");
      bubble.setAttribute("aria-expanded", "true");
      bubble.textContent = "Close chat";
      remember(true);
    }
    function shut() {
      panel.hidden = true;
      bubble.classList.remove("is-open");
      bubble.setAttribute("aria-expanded", "false");
      bubble.textContent = settings.label;
      bubble.focus();
      remember(false);
    }
    bubble.addEventListener("click", () => (panel.hidden ? show() : (shut())));
    close.addEventListener("click", shut);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !panel.hidden) shut();
    });

    root.append(bubble, panel);
    document.body.appendChild(host);
    let wasOpen = false;
    try { wasOpen = sessionStorage.getItem(KEY) === "1"; } catch (e) { /* blocked */ }
    if (wasOpen && window.innerWidth > 700) show();
  }

  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start);
})
