/* Выбранные контуры Lucide 1.91.0. Runtime-каталог иконок не загружается. */
const ICONS = {
  plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
  back: '<path d="m12 19-7-7 7-7"/><path d="M19 12H5"/>',
  'chevron-right': '<path d="m9 18 6-6-6-6"/>',
  'chevron-down': '<path d="m6 9 6 6 6-6"/>',
  'list-checks': '<path d="M13 5h8"/><path d="M13 12h8"/><path d="M13 19h8"/><path d="m3 17 2 2 4-4"/><path d="m3 7 2 2 4-4"/>',
  'file-text': '<path d="M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z"/><path d="M14 2v5a1 1 0 0 0 1 1h5"/><path d="M10 9H8"/><path d="M16 13H8"/><path d="M16 17H8"/>',
  bell: '<path d="M10.268 21a2 2 0 0 0 3.464 0"/><path d="M3.262 15.326A1 1 0 0 0 4 17h16a1 1 0 0 0 .74-1.673C19.41 13.956 18 12.499 18 8A6 6 0 0 0 6 8c0 4.499-1.411 5.956-2.738 7.326"/>',
  menu: '<path d="M4 5h16"/><path d="M4 12h16"/><path d="M4 19h16"/>',
  house: '<path d="M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8"/><path d="M3 10a2 2 0 0 1 .709-1.528l7-6a2 2 0 0 1 2.582 0l7 6A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  'chart-no-axes-column': '<path d="M5 21v-6"/><path d="M12 21V3"/><path d="M19 21V9"/>',
};

export function iconSvg(name) {
  if (!Object.hasOwn(ICONS, name)) return "";
  return '<svg xmlns="http://www.w3.org/2000/svg" class="vq-icon icon-svg" width="16" height="16" viewBox="0 0 24 24" stroke="currentColor" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' + ICONS[name] + '</svg>';
}

export function installIconTokens(root = document) {
  const element = root.documentElement;
  if (!element) return;
  const image = svg => 'url("data:image/svg+xml,' + encodeURIComponent(svg) + '")';
  const chevron = iconSvg("chevron-down");
  const color = root.defaultView?.getComputedStyle(element).getPropertyValue("--bs-secondary").trim() || "#626f7f";
  element.style.setProperty("--vq-icon-chevron-down", image(chevron));
  element.style.setProperty(
    "--vq-select-chevron",
    image(chevron.replace('stroke="currentColor"', 'stroke="' + color + '"'))
  );
  element.dataset.vqIcons = "";
}

export function decorateIcons(root = document) {
  if (!root.querySelectorAll) return;
  for (const element of root.querySelectorAll("[data-vq-icon]")) {
    const name = element.dataset.vqIcon;
    const svg = iconSvg(name);
    if (svg) {
      element.innerHTML = svg;
    }
  }
}
