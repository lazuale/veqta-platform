import { decorateIcons, installIconTokens } from "./icons.js";

function enhanceShell(root = document) {
  const html = root.documentElement;
  if (!html || html.dataset.vqShellReady) return;
  html.dataset.vqShellReady = "1";

  const menus = () => [...root.querySelectorAll("details.vq-menu")];
  root.addEventListener("click", event => {
    for (const menu of menus()) {
      if (!menu.contains(event.target)) menu.open = false;
    }
  });
  root.addEventListener("toggle", event => {
    if (event.target.matches?.("details.vq-menu") && event.target.open) {
      for (const other of menus()) {
        if (other !== event.target) other.open = false;
      }
    }
  }, true);
  root.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    const opened = menus().find(menu => menu.open);
    if (opened) {
      event.preventDefault();
      opened.open = false;
      opened.querySelector("summary")?.focus();
    }
  });

  root.body?.addEventListener("htmx:after:swap", event => {
    const target = event.detail?.ctx?.target || event.detail?.target;
    if (target) decorateIcons(target);
  });
}

function initialize() {
  installIconTokens();
  enhanceShell();
  decorateIcons();
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initialize, { once: true });
  } else {
    initialize();
  }
}
