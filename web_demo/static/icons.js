const paths = {
  pin: 'M20 10c0 5-8 12-8 12S4 15 4 10a8 8 0 1 1 16 0 M15 10a3 3 0 1 0-6 0 3 3 0 0 0 6 0',
  down: 'm6 9 6 6 6-6',
  right: 'm9 5 7 7-7 7',
  close: 'm6 6 12 12M6 18 18 6',
  compass: 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M16.5 7.5 14 14l-6.5 2.5L10 10Z',
  map: 'm3 6 6-3 6 3 6-3v15l-6 3-6-3-6 3zM9 3v15m6-12v15',
  compare: 'M3 5h7v14H3zm11 0h7v14h-7zM6 9h1m10 0h1',
  calc: 'M5 2h14a1 1 0 0 1 1 1v18H4V3a1 1 0 0 1 1-1 M8 6h8v3H8zM8 13h.1m3.9 0h.1m3.9 0h.1M8 17h.1m3.9 0h.1m3.9 0h.1',
  bookmark: 'M5 21V5q0-2 2-2h10q2 0 2 2v16l-7-5z',
  help: 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M9 9a3 3 0 1 1 5 2.4q-2 1-2 2.6m0 3h.01',
  tune: 'M3 6h3m4 0h11M3 12h12m4 0h2M3 18h6m4 0h8M6 4h4v4H6zm9 6h4v4h-4zm-6 6h4v4H9z',
  reset: 'M3 4v6h6M3 10a9 9 0 1 1 1 7',
  user: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0M4 21c0-9 16-9 16 0',
  users: 'M13 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0M2 21c0-9 14-9 14 0M16 4a4 4 0 0 1 0 8m2 3c3 1 4 3 4 6',
  search: 'M18 10.5A7.5 7.5 0 1 1 3 10.5a7.5 7.5 0 1 1 15 0M16 16l5 5',
  clock: 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M12 6v6l4 2',
  scale: 'M12 3v17M6 21h12M3 7l18-2M5 7l-4 8q4 4 8 0zm14-2-4 8q4 4 8 0z',
  wallet: 'M20 9V6H5a2 2 0 0 1 0-4h12v4M3 4v15a2 2 0 0 0 2 2h15v-5m1-6h-5a3 3 0 0 0 0 6h5zm-5 3h.1',
  award: 'M19 9A7 7 0 1 1 5 9a7 7 0 0 1 14 0M8 15l-1 7 5-3 5 3-1-7M10 9l1.5 1.5L15 7',
  check: 'm4 12 5 5L20 6',
  arrow: 'M4 12h16m-6-6 6 6-6 6',
  share: 'M4 13v7h16v-7M12 3v12M7 8l5-5 5 5',
  expand: 'M3 9V3h6m6 0h6v6m0 6v6h-6m-6 0H3v-6',
  cross: 'M20 12a8 8 0 1 1-16 0 8 8 0 0 1 16 0M12 1v5m0 12v5M1 12h5m12 0h5M12 12h.01',
  train: 'M5 16V6q0-3 7-3t7 3v10q0 2-2 2H7q-2 0-2-2M5 12h14M5 7h14M8 15h.1m7.9 0h.1M9 18l-3 4m9-4 3 4',
  layers: 'm2 8 10-5 10 5-10 5zM2 12l10 5 10-5M2 16l10 5 10-5',
  home: 'm2 11 10-8 10 8M5 9v12h5v-7h4v7h5V9',
  plus: 'M12 5v14m-7-7h14',
  minus: 'M5 12h14',
  chart: 'M3 4v16h18M7 14l4-5 4 3 6-8',
  info: 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M12 11v5m0-9h.01',
  star: 'm12 2 3 6 7 1-5 5 1 7-6-3-6 3 1-7-5-5 7-1z',
};
export function icon(name, size = 18) {
  return (
    '<svg aria-hidden="true" width="' +
    size +
    '" height="' +
    size +
    '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' +
    paths[name] +
    '"/></svg>'
  );
}
document.querySelectorAll('[data-icon]').forEach((el) => (el.outerHTML = icon(el.dataset.icon)));
