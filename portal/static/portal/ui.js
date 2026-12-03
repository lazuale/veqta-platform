import { decorateIcons, installIconTokens } from './icons.js';

/** Снимаем только inert, установленный этим модулем. */
export function syncModalInert(root, overlay) {
    const active=!!overlay?.querySelector('[role="dialog"],[role="alertdialog"]');
    const skip = root.ownerDocument.querySelector('.vq-skip');
    for (const child of [skip, ...root.children]) {
        if (!child || child===overlay || child.hasAttribute('aria-live')) continue;
        if (active && !child.inert) {child.inert=true;child.dataset.vqModalInert='1';}
        else if (!active && child.dataset.vqModalInert) {child.inert=false;delete child.dataset.vqModalInert;}
    }
}
/* Управление фокусом не зависит от состояния заявок. */
/** Не выпускаем фокус за пределы открытого диалога. */
export function cycleFocus(event, container) {
    if (event.key !== 'Tab' || !container) return false;
    const focusable = [...container.querySelectorAll('a[href],button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex="0"]')]
        .filter(el => el.getClientRects().length && !el.closest('[hidden],[inert]'));
    if (!focusable.length) { event.preventDefault(); container.focus(); return true; }
    const first=focusable[0],last=focusable[focusable.length-1],active=container.ownerDocument.activeElement;
    if (event.shiftKey && (active===first || active===container)) {event.preventDefault();last.focus();return true;}
    if (!event.shiftKey && (active===last || !container.contains(active))) {event.preventDefault();first.focus();return true;}
    return false;
}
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
