import { decorateIcons, installIconTokens } from "./icons.js";

installIconTokens();
decorateIcons();

document.body.addEventListener("htmx:after:swap", event => {
    const target = event.detail.ctx.target;
    if (target) decorateIcons((target.id && document.getElementById(target.id)) || target);
});
