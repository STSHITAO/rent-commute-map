// Lightweight offline reverse lookup. A label never changes the point used for routing.
const cache = new Map();
export function landmarks(city, version) {
  const id = city + '@' + version;
  if (!cache.has(id))
    cache.set(
      id,
      fetch('/preview/landmarks/' + encodeURIComponent(city) + '?release_id=' + encodeURIComponent(version))
        .then((r) => {
          if (!r.ok) throw new Error('地标暂不可用');
          return r.json();
        })
        .catch(() => {
          cache.delete(id);
          return [];
        }),
    );
  return cache.get(id);
}
const north = 111195;
export function distanceLabel(m) {
  return m < 1000 ? Math.round(m) + ' 米' : (m / 1000).toFixed(1) + ' 公里';
}
function local(p) {
  const east = north * Math.cos((p.lat * Math.PI) / 180);
  return {
    x: (x) => (x - p.lng) * east,
    y: (y) => (y - p.lat) * north,
    m: (q) => Math.hypot((q.lng - p.lng) * east, (q.lat - p.lat) * north),
  };
}
function bearing(p, q) {
  const { x, y } = local(q);
  const n = Math.round(Math.atan2(x(p.lng), y(p.lat)) / (Math.PI / 4));
  return ['北', '东北', '东', '东南', '南', '西南', '西', '西北'][(n + 8) % 8];
}
function streets(p, groups) {
  const { x, y } = local(p),
    best = new Map();
  for (const kind of ['street', 'road', 'arterial']) {
    for (const f of groups[kind] || []) {
      if (
        !f.name ||
        f.name.length > 24 ||
        x(f.west) > 130 ||
        x(f.east) < -130 ||
        y(f.south) > 130 ||
        y(f.north) < -130
      )
        continue;
      const pts = f.rings[0];
      for (let i = 1; i < pts.length; i++) {
        const ax = x(pts[i - 1][0]),
          ay = y(pts[i - 1][1]),
          dx = x(pts[i][0]) - ax,
          dy = y(pts[i][1]) - ay;
        const t = Math.max(0, Math.min(1, -(ax * dx + ay * dy) / (dx * dx + dy * dy || 1)));
        const dist = Math.hypot(ax + t * dx, ay + t * dy);
        if (dist <= (best.get(f.name) ?? 130)) best.set(f.name, dist);
      }
    }
  }
  return [...best].sort((a, b) => a[1] - b[1]).map(([name, d]) => ({ name, d }));
}
const norm = (s) =>
  s
    .normalize('NFKC')
    .toLowerCase()
    .replace(/[\s·()]/g, '');
export function searchPlaces(source, extras, q) {
  if (!q.trim()) return source;
  const query = norm(q);
  const more = extras
    .filter((p) => norm(p.name).includes(query))
    .map((p) => ({ name: p.name, type: p.type, point: { lat: p.lat, lng: p.lng } }));
  const rank = (p) => {
    const n = norm(p.name);
    return n === query ? 0 : n.startsWith(query) ? 1 : 2;
  };
  const out = [];
  for (const p of [...source, ...more].sort((a, b) => rank(a) - rank(b))) {
    if (out.length >= 10) break;
    if (out.some((x) => norm(x.name) === norm(p.name) && local(x.point).m(p.point) < 120)) continue;
    out.push(p);
  }
  return out;
}
export function describePoint(p, net) {
  const { m } = local(p);
  const stations = Object.values(net.stations)
    .map((s) => ({ ...s, type: '地铁站', d: m(s) }))
    .sort((a, b) => a.d - b.d);
  const station = stations[0];
  const nearby = net.places
    .filter((s) => Math.abs(s.lat - p.lat) < 0.012 && Math.abs(s.lng - p.lng) < 0.016)
    .map((s) => ({ ...s, d: m(s) }))
    .filter((s) => s.d <= 1100)
    .sort((a, b) => a.d - b.d);
  const unique = [];
  for (const s of nearby) {
    if (unique.some((x) => s.name === x.name)) continue;
    if (s.type === '公交站' && unique.some((x) => x.type === '公交站')) continue;
    unique.push(s);
  }
  const poi = unique.find((s) => s.d < 170 && s.name.length <= 32 && s.type !== '公交站');
  const roads = streets(p, net.groups),
    road = roads[0];
  let name;
  if (station && station.d < 55 && (!poi || station.d <= poi.d)) name = station.name + '地铁站附近';
  else if (poi && poi.d < 90) name = poi.name + '附近';
  else if (road && roads[1]?.d < 40) name = road.name + '与' + roads[1].name + '附近';
  else if (!poi && unique[0]?.type === '公交站' && unique[0].d <= 65 && unique[0].name.length <= 22)
    name = unique[0].name + '公交站附近';
  else if (road && road.d < 95) name = road.name + (poi ? ' · ' + poi.name : '') + '附近';
  else if (poi) name = poi.name + '附近';
  else if (station) name = station.name + '地铁站' + bearing(p, station) + '侧约' + distanceLabel(station.d);
  else name = '自选位置（' + p.lat.toFixed(4) + '，' + p.lng.toFixed(4) + '）';
  return { name, road, station, choices: [...stations.slice(0, 1), ...unique.slice(0, 4)] };
}
