import { decorateIcons, installIconTokens } from './icons.js';

export function enhanceShell(root=document) {
    if (root.documentElement?.dataset.vqShellReady) return;
    if (root.documentElement) root.documentElement.dataset.vqShellReady='1';
    const menus=()=>[...root.querySelectorAll('details.vq-menu')];
    root.addEventListener('click',event=>{
        for (const menu of menus()) if (!menu.contains(event.target)) menu.open=false;
    });
    root.addEventListener('toggle',event=>{
        if (event.target.matches?.('details.vq-menu') && event.target.open)
            for (const other of menus()) if (other!==event.target) other.open=false;
    },true);
    root.addEventListener('keydown',event=>{
        if (event.key!=='Escape') return;
        const opened=menus().find(el=>el.open);
        if (opened) {event.preventDefault();opened.open=false;opened.querySelector('summary')?.focus();}
    });
}
if (typeof document!=='undefined') {
    const initialize=()=>{installIconTokens();enhanceShell();decorateIcons();};
    if (document.readyState==='loading') document.addEventListener('DOMContentLoaded',initialize);
    else initialize();
}
