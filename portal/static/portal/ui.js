import { decorateIcons, installIconTokens } from "./icons.js";

installIconTokens();
decorateIcons();

document.body.addEventListener("htmx:after:swap", event => {
    const target = event.detail.ctx.target;
    if (target) decorateIcons((target.id && document.getElementById(target.id)) || target);
});

// Bootstrap управляет фокусом и backdrop; фон мобильного меню не интерактивен.
const navigation = document.getElementById("platform-navigation");
if (navigation) {
    const background = [document.querySelector(".vq-header"), document.getElementById("main")].filter(Boolean);
    let restored = [];
    navigation.addEventListener("shown.bs.offcanvas", () => {
        restored = background.filter(element => !element.inert);
        for (const element of restored) element.inert = true;
    });
    navigation.addEventListener("hide.bs.offcanvas", () => {
        for (const element of restored) element.inert = false;
        restored = [];
    });
}
