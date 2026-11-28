// static/widget.js — the chat bubble in the corner of a website.
//
// On the website mockup (/demo/site/<slug>, app.demo_site) it sits over the
// pictures of the prospect's own pages: what the chat would look like on
// their site. The element it builds from:
//
//   <div data-simon-widget data-src="/chat/<slug>/embed" data-name="Dragon House"
//        data-open="true"><a href="/chat/<slug>">Chat with us</a></div>
//
// Progressive enhancement: without this script the link is the chat. With
// it, the link is hidden and a bubble opens a panel holding the chat page
// in a frame (/chat/<slug>/embed). A frame keeps the chat's own script and
// styles apart from the page around it, which matters once this goes onto
// a client's real website; the frame is loaded on first open, not before.
(function () {
  "use strict";
  const host = document.querySelector("[data-simon-widget]");
  if (!host) return;
  const src = host.getAttribute("data-src");
  const name = host.getAttribute("data-name") || "us";
  if (!src) return;
  const fallback = host.querySelector("a");
  if (fallback) fallback.hidden = true;

  const panel = document.createElement("div");
  panel.className = "widget-panel";
  panel.id = "simonWidgetPanel";
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-label", "Chat with " + name);
  panel.hidden = true;

  const head = document.createElement("div");
  head.className = "widget-head";
  const title = document.createElement("span");
  title.className = "widget-title";
  title.textContent = name;
  const close = document.createElement("button");
  close.type = "button";
  close.className = "widget-close";
  close.setAttribute("aria-label", "Close the chat");
  close.textContent = "×";
  head.append(title, close);
  panel.appendChild(head);

  const bubble = document.createElement("button");
  bubble.type = "button";
  bubble.className = "widget-bubble";
  bubble.setAttribute("aria-controls", panel.id);
  bubble.setAttribute("aria-expanded", "false");
  bubble.textContent = "Chat with us";

  let frame = null;
  function open() {
    if (!frame) {
      frame = document.createElement("iframe");
      frame.className = "widget-frame";
      frame.title = "Chat with " + name;
      frame.src = src;
      panel.appendChild(frame);
    }
    panel.hidden = false;
    bubble.setAttribute("aria-expanded", "true");
    bubble.textContent = "Close chat";
  }
  function shut() {
    panel.hidden = true;
    bubble.setAttribute("aria-expanded", "false");
    bubble.textContent = "Chat with us";
    bubble.focus();
  }
  bubble.addEventListener("click", () => (panel.hidden ? open() : shut()));
  close.addEventListener("click", shut);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !panel.hidden) shut();
  });

  host.append(panel, bubble);
  // The mockup opens it straight away: it's what the visitor came to see.
  // Not on a phone, where the panel would cover the site they're looking at.
  if (host.getAttribute("data-open") === "true" && window.innerWidth > 700) open();
})();
