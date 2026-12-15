import { landmarks } from './places.js';
import { icon } from './icons.js';
import { badge, esc, num, yen } from './views.js';
const colors = ['#3577ed', '#ed8140'],
  mint = '#008571';
const cache = new Map();
export async function mapData(city, version) {
  const k = city + version;
  if (!cache.has(k)) {
    const get = async (part) => {
      const r = await fetch(
        '/preview/' + part + '/' + encodeURIComponent(city) + '?release_id=' + encodeURIComponent(version),
      );
      if (!r.ok) throw Error('地图数据读取失败');
      return r.json();
    };
    cache.set(
      k,
      Promise.all([get('network'), get('streets'), landmarks(city, version)])
        .then(([net, geo, places]) => {
          const groups = {};
          for (const f of geo.features) {
            const { kind, name } = f.properties,
              pts = f.geometry.coordinates;
            const rings = f.geometry.type === 'Point' ? [[pts]] : f.geometry.type === 'Polygon' ? pts : [pts];
            let west = Infinity,
              east = -Infinity,
              north = -Infinity,
              south = Infinity;
            for (const [x, y] of rings[0]) {
              west = Math.min(west, x);
              east = Math.max(east, x);
              north = Math.max(north, y);
              south = Math.min(south, y);
            }
            (groups[kind] ??= []).push({ name, rings, west, east, north, south });
          }
          return { ...net, groups, places };
        })
        .catch((e) => {
          cache.delete(k);
          throw e;
        }),
    );
  }
  return cache.get(k);
}
const control = (act, title, sym) =>
  `<button type="button" data-map="${act}" title="${title}" aria-label="${title}">${icon(sym, 17)}</button>`;
const segment = (k, t, active) =>
  `<button type="button" data-map="${k}" class="${active ? 'active' : ''}">${t}</button>`;
const palette = ['#278f7d', '#70b88e', '#efbb59', '#ec8652', '#d95355'];
export class CityMap {
  constructor(el, opts) {
    this.el = el;
    this.o = opts;
    this.zoom = 1;
    this.layer = opts.pick ? 'rail' : opts.isHeat ? 'grid' : 'route';
    el.classList.add('map');
    el.innerHTML = `<canvas aria-label="地铁和小区示意图"></canvas><div class="markers"></div>
    <div class="mapbar">${opts.pick ? '点击地图放置标记' : opts.heat ? segment('grid', '网格租金', true) + segment('stations', '站点租金') : segment('route', '通勤路线', true) + segment('rail', '地铁线网') + segment('range', '可选范围')}</div>
    <div class="maptools">${opts.expand ? control('expand', '放大地图', 'expand') : ''}${control('fit', '回到初始范围', 'cross')}${control('in', '放大', 'plus')}${control('out', '缩小', 'minus')}</div>
    <div class="maplegend"></div><div class="attr"><span></span><a target="_blank" rel="noreferrer" href="https://www.openstreetmap.org/copyright">© OpenStreetMap</a></div>`;
    this.c = el.querySelector('canvas');
    this.ctx = this.c.getContext('2d');
    this.events = new AbortController();
    const on = (element, k, fn) =>
      element.addEventListener(k, fn, { signal: this.events.signal, passive: false });
    on(el, 'click', (e) => {
      const b = e.target.closest('[data-map]');
      if (!b) return;
      const k = b.dataset.map;
      if (k === 'in' || k === 'out') this.scale(k === 'in' ? 1.4 : 1 / 1.4);
      else if (k === 'fit') this.fit();
      else if (k === 'expand') opts.expand();
      else if (k === 'select') opts.select?.(b.dataset.id);
      else {
        this.layer = k;
        el.querySelectorAll('.mapbar button').forEach((x) => x.classList.toggle('active', x === b));
        this.paint();
      }
    });
    on(this.c, 'wheel', (e) => {
      e.preventDefault();
      this.scale(e.deltaY > 0 ? 0.8 : 1.25, e.offsetX, e.offsetY);
    });
    on(this.c, 'pointerdown', (e) => {
      if (this.drag) return;
      this.c.setPointerCapture(e.pointerId);
      this.drag = { x: e.clientX, y: e.clientY, lng: this.cx, lat: this.cy, id: e.pointerId };
    });
    on(this.c, 'pointermove', (e) => {
      const d = this.drag;
      if (!d || d.id !== e.pointerId) return;
      this.cx = d.lng - (e.clientX - d.x) / this.sx;
      this.cy = d.lat + (e.clientY - d.y) / this.sy;
      this.redraw();
    });
    on(this.c, 'pointerup', (e) => {
      const d = this.drag;
      if (!d || d.id !== e.pointerId) return;
      this.drag = null;
      if (Math.hypot(e.clientX - d.x, e.clientY - d.y) < 5) this.click(e.offsetX, e.offsetY);
    });
    on(this.c, 'pointercancel', () => {
      this.drag = null;
    });
    this.resize = new ResizeObserver(() => this.fit());
    this.resize.observe(el);
    this.fit();
  }
  destroy() {
    this.events.abort();
    this.resize.disconnect();
    cancelAnimationFrame(this.raf);
  }
  redraw() {
    cancelAnimationFrame(this.raf);
    this.raf = requestAnimationFrame(() => this.paint());
  }
  scale(k, x = this.w / 2, y = this.h / 2) {
    const z = Math.min(36, Math.max(0.12, this.zoom * k));
    k = z / this.zoom;
    this.zoom = z;
    this.cx += ((x - this.w / 2) * (1 - 1 / k)) / this.sx;
    this.cy -= ((y - this.h / 2) * (1 - 1 / k)) / this.sy;
    this.sx *= k;
    this.sy *= k;
    this.paint();
  }
  paths() {
    const { routes, home, works, net } = this.o;
    return (routes || []).map((r, i) => {
      const ids = [];
      for (const s of r.segments)
        for (const id of [s.from_station_id, s.to_station_id]) if (id && id !== ids.at(-1)) ids.push(id);
      return [home, ...ids.map((id) => net.stations[id]), works[i]].filter(Boolean);
    });
  }
  fit() {
    const { el, o } = this;
    this.w = el.clientWidth;
    this.h = el.clientHeight;
    if (!this.w || !this.h) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    this.c.width = this.w * dpr;
    this.c.height = this.h * dpr;
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    let pts = [o.home, o.chosen, ...o.works, ...this.paths().flat()].filter(Boolean);
    if (!pts.length) pts = Object.values(o.net.stations);
    if (o.isHeat && o.heat.station_heatmap.length) pts = o.heat.station_heatmap.map((p) => p.point);
    const bounds = (key) => {
      const values = pts.map((p) => p[key]).sort((a, b) => a - b);
      const inset = o.isHeat || (o.pick && !o.chosen && !o.works.length) ? Math.floor(values.length * 0.18) : 0;
      return [values[inset], values[values.length - 1 - inset]];
    };
    const [w, e] = bounds('lng'),
      [s, n] = bounds('lat');
    this.cx = (w + e) / 2;
    this.cy = (s + n) / 2;
    const ratio = Math.cos((this.cy * Math.PI) / 180);
    this.zoom = 1;
    const min = o.isHeat ? 0.135 : o.pick ? 0.145 : 0.062;
    this.sy = Math.min(
      Math.max(150, this.w - (o.isHeat ? 44 : 170)) / Math.max((e - w) * ratio, min),
      Math.max(125, this.h - (o.isHeat ? 72 : 186)) / Math.max(n - s, min * 0.77),
    );
    this.sx = ratio * this.sy;
    this.cy += 9 / this.sy;
    this.paint();
  }
  xy(p) {
    return [this.x(p.lng), this.y(p.lat)];
  }
  x(lng) {
    return (lng - this.cx) * this.sx + this.w / 2;
  }
  y(lat) {
    return (this.cy - lat) * this.sy + this.h / 2;
  }
  click(x, y) {
    const p = { lng: this.cx + (x - this.w / 2) / this.sx, lat: this.cy - (y - this.h / 2) / this.sy };
    if (this.o.pick) {
      this.o.chosen = p;
      this.o.pick(p);
      this.paint();
      return;
    }
    const hit = this.hits?.find((h) =>
      this.ctx.isPointInPath(h.path, (x * this.c.width) / this.w, (y * this.c.height) / this.h),
    );
    if (this.o.isHeat) {
      this.o.inspect(hit?.row);
      return;
    }
    if (hit?.row?.station_id) this.o.inspect?.(hit.row);
  }
  path(pts, stroke, width, dash = []) {
    const c = this.ctx;
    c.beginPath();
    for (const p of pts) c.lineTo(...this.xy(p));
    c.strokeStyle = stroke;
    c.lineWidth = width;
    c.setLineDash(dash);
    c.stroke();
    c.setLineDash([]);
  }
  dot(x, y, r, fill, stroke = '#fff', border = 1.7) {
    const c = this.ctx;
    c.beginPath();
    c.arc(x, y, r, 0, Math.PI * 2);
    c.fillStyle = fill;
    c.fill();
    if (border) {
      c.strokeStyle = stroke;
      c.lineWidth = border;
      c.stroke();
    }
  }
  text(txt, x, y, size, color, weight = 500) {
    if (!txt || x < 8 || y < 12 || x > this.w - 15 || y > this.h - 16) return;
    const c = this.ctx;
    c.font = weight + ' ' + size + 'px "Microsoft YaHei", sans-serif';
    c.textAlign = 'center';
    c.textBaseline = 'middle';
    const len = c.measureText(txt).width / 2;
    const box = [x - len - 5, y - size * 0.7 - 3, x + len + 5, y + size * 0.7 + 3];
    if (!this.free(box)) return;
    c.strokeStyle = '#ffffffd9';
    c.lineWidth = 3;
    c.strokeText(txt, x, y);
    c.fillStyle = color;
    c.fillText(txt, x, y);
    this.boxes.push(box);
  }
  free([a, b, c, d]) {
    return this.boxes.every(([l, t, r, u]) => l > c || r < a || t > d || u < b);
  }
  base() {
    const { ctx: c, o, w, h } = this;
    c.fillStyle = '#edf0ed';
    c.fillRect(0, 0, w, h);
    c.lineCap = 'round';
    c.lineJoin = 'round';
    this.names = [];
    const width = Math.min(2.1, Math.max(0.7, this.sy / 4700));
    for (const [kind, color, line] of [
      ['park', '#cde6cb', 0],
      ['river', '#b3d7ed', 3],
      ['water', '#afd5ee', 0],
      ['street', '#fff', 1.7],
      ['road', '#fff', 3.3],
      ['arterial', '#fff', 5.4],
      ['arterial', '#f6e3b6', 2.8],
      ['district'],
      ['neighborhood'],
    ]) {
      c.fillStyle = color || '#edf0ed';
      c.strokeStyle = color || '#edf0ed';
      c.lineWidth = line * width || 1;
      c.beginPath();
      for (const f of o.net.groups[kind] || []) {
        const left = this.x(f.west),
          right = this.x(f.east),
          top = this.y(f.north),
          bottom = this.y(f.south);
        if (right < 0 || left > w || top > h || bottom < 0) continue;
        const extent = Math.hypot(bottom - top, right - left);
        if (color) {
          if (extent < 1) continue;
          if (!line) c.beginPath();
          for (const ring of f.rings) {
            c.moveTo(this.x(ring[0][0]), this.y(ring[0][1]));
            for (const [x, y] of ring) c.lineTo(this.x(x), this.y(y));
          }
          if (!line) c.fill('evenodd');
        }
        if (f.name) {
          const x = (left + right) / 2,
            y = (top + bottom) / 2;
          if (kind === 'district') this.names.unshift([f.name.split('').join(' '), x, y, 16, '#657683', 600]);
          else if (kind === 'neighborhood' && this.sy > 3600)
            this.names.push([f.name.replace('街道', ''), x, y, 12, '#7e8c96']);
          else if ((kind === 'water' || kind === 'park') && extent > 85)
            this.names.push([f.name, x, y, 11, kind === 'water' ? '#4f90b8' : '#528a5e']);
          else if (kind === 'arterial' && extent > 115 && line < 3)
            this.names.push([f.name, x, y, 10, '#a7997c']);
        }
      }
      if (line) c.stroke();
    }
  }
  tracks() {
    const { net } = this.o,
      rail = this.layer === 'rail',
      colors = ['#7da5cc', '#dfad6e', '#85b292', '#ac9acf', '#dd8997', '#9db9b4'];
    for (const [id, u, v] of net.edges) {
      const a = net.stations[u],
        b = net.stations[v];
      this.path(
        [a, b],
        rail ? colors[(parseInt(id) || id.charCodeAt(0)) % colors.length] : '#aabac4a8',
        rail ? 2.5 : 1.25,
      );
    }
    for (const [station_id, p] of Object.entries(net.stations)) {
      const [x, y] = this.xy(p);
      if (x < 0 || y < 0 || x > this.w || y > this.h) continue;
      this.dot(x, y, rail ? 3 : 1.9, '#fff', '#9aafb9', 1.2);
      if (rail || this.sy > 5800) this.names.push([p.name, x, y + 12, 10.5, '#758795']);
      const path = new Path2D();
      path.arc(x, y, 8, 0, Math.PI * 2);
      this.hits.push({ path, row: { ...p, station_id } });
    }
  }
  lines() {
    const paths = this.paths();
    paths.forEach((pts, i) => {
      const mid = pts.slice(1, -1);
      // When the two commutes use the same station, keep both walks visible.
      const parallel = i === 1 && mid[0] === paths[0][1];
      if (parallel) {
        const angle = Math.atan2(
          this.y(mid[0].lat) - this.y(pts[0].lat),
          this.x(mid[0].lng) - this.x(pts[0].lng),
        );
        this.ctx.save();
        this.ctx.translate(-Math.sin(angle) * 4.5, Math.cos(angle) * 4.5);
      }
      for (const pair of [pts.slice(0, 2), pts.slice(-2)]) {
        this.path(pair, '#ffffff', 5);
        this.path(pair, colors[i], 3.3, [5, 5]);
      }
      if (parallel) this.ctx.restore();
      this.path(mid, 'white', 8);
      this.path(mid, colors[i], 5);
      for (const p of mid) this.dot(...this.xy(p), 3.5, '#fff', colors[i], 2.1);
      for (const p of mid.slice(1, -1))
        this.names.unshift([p.name, this.x(p.lng), this.y(p.lat) - 15, 11, '#324451', 600]);
    });
  }
  heat() {
    const grid = this.layer !== 'stations',
      range = this.layer === 'range';
    const layer = grid ? this.o.heat?.coarse_heatmap : this.o.heat?.station_heatmap;
    if (!layer) return;
    const vals = layer.map((p) => p.rent_median).sort((a, b) => a - b);
    this.ticks = [0.2, 0.4, 0.6, 0.8].map((x) => vals[Math.floor(x * vals.length)]);
    const c = this.ctx;
    for (const row of layer) {
      if (range && !this.o.cells.has(row.h3_cell)) continue;
      const path = new Path2D(),
        v = row.rent_median;
      if (grid) for (const [lng, lat] of row.geometry.coordinates[0]) path.lineTo(this.x(lng), this.y(lat));
      else path.arc(...this.xy(row.point), Math.min(14, Math.max(5, this.sy / 550)), 0, Math.PI * 2);
      path.closePath();
      c.fillStyle = range
        ? '#17aa8560'
        : palette[this.ticks.filter((t) => v > t).length] + (grid ? 'bc' : 'ed');
      c.fill(path);
      c.lineWidth = 1;
      c.strokeStyle = '#fff';
      c.stroke(path);
      if (!range) this.hits.unshift({ path, row });
      if (!grid)
        this.names.unshift([
          row.station_name,
          this.x(row.point.lng),
          this.y(row.point.lat) + 18,
          11,
          '#56697d',
        ]);
    }
  }
  markers() {
    const { o } = this,
      m = this.el.querySelector('.markers');
    m.replaceChildren();
    const mark = (p, str, cls, id, dx, dy, important = false) => {
      const [x, y] = this.xy(p);
      if (x < 0 || x > this.w || y < 0 || y > this.h) return;
      const node = document.createElement(id ? 'button' : 'div');
      node.innerHTML = str;
      node.className = 'marker ' + cls;
      if (id) {
        node.dataset.map = 'select';
        node.dataset.id = id;
        node.type = 'button';
      }
      m.append(node);
      const w = node.offsetWidth,
        h = node.offsetHeight;
      let left = x + dx * w,
        top = y + dy * h;
      for (const [l, t] of [
        [left, top],
        [x - w * 0.5, y - h - 12],
        [x - w * 0.5, y + 12],
        [x + 10, y - h * 0.5],
        [x - w - 10, y - h * 0.5],
      ]) {
        if (
          l > 3 &&
          t > 3 &&
          l + w < this.w - 3 &&
          t + h < this.h - 3 &&
          this.free([l - 4, t - 4, l + w + 4, t + h + 4])
        ) {
          left = l;
          top = t;
          break;
        }
      }
      left = Math.max(5, Math.min(this.w - w - 5, left));
      top = Math.max(5, Math.min(this.h - h - 5, top));
      const box = [left - 3, top - 4, left + w + 3, top + h + 4];
      if (
        !important &&
        (!this.free(box) || Math.abs(left + w / 2 - x) > w * 0.6 || Math.abs(top + h / 2 - y) > h)
      ) {
        node.remove();
        return;
      }
      this.boxes.push(box);
      node.style.left = left + 'px';
      node.style.top = top + 'px';
      if (!important) {
        this.path(
          [p, { lng: p.lng + (left + w / 2 - x) / this.sx, lat: p.lat - (top + h / 2 - y) / this.sy }],
          '#4b8075',
          1,
        );
        this.dot(x, y, 3, mint);
      }
      if (important) {
        this.path(
          [p, { lng: p.lng + (left + w / 2 - x) / this.sx, lat: p.lat - (top + h / 2 - y) / this.sy }],
          '#738694',
          1,
        );
        this.dot(x, y, 6, cls === 'focus' ? mint : cls === 'wa' ? colors[0] : colors[1], 'white', 2.5);
      }
    };
    if (o.chosen) mark(o.chosen, icon('pin') + esc(o.label || '当前落点'), 'focus', null, -0.5, -1.4, true);
    if (o.home)
      mark(
        o.home,
        icon('home', 16) + esc(o.home.name) + ' ' + yen(o.home.rent_median),
        'focus',
        o.home.id,
        -0.8,
        -1.48,
        true,
      );
    o.works.forEach((p, i) => {
      const id = p.workplace_id || (i ? 'B' : 'A');
      mark(p, badge(id) + esc(p.name), id === 'B' ? 'wb' : 'wa', null, -0.15, 0.42, true);
    });
    if (this.layer === 'route') {
      for (const pts of this.paths())
        for (const p of pts) {
          const [x, y] = this.xy(p);
          this.boxes.push([x - 7, y - 6, x + 7, y + 6]);
        }
    }
    if (!o.pick && !o.isHeat && this.layer === 'route')
      for (const p of (o.homes || []).slice(0, this.zoom > 1.5 ? 20 : this.w < 480 ? 4 : 7)) {
        if (p.id !== o.home?.id) mark(p, esc(p.name) + ' ' + yen(p.rent_median), 'other', p.id, -0.5, -0.6);
      }
  }
  paint() {
    if (!this.w) return;
    this.hits = [];
    this.boxes = [
      [0, 0, this.o.pick ? 170 : 235, 48],
      [this.w - 54, 0, this.w, 181],
      [0, this.h - 42, 175, this.h],
    ];
    this.base();
    this.tracks();
    if (this.layer === 'route') this.lines();
    else if (this.layer !== 'rail') this.heat();
    this.markers();
    for (const t of this.names) this.text(...t);
    // Only show local POIs on close views. Station and selected-point labels have priority.
    if (this.o.pick && this.sy > 6400) {
      for (const place of this.o.net.places) {
        if (place.type === '公交站' && this.sy < 22000) continue;
        const [x, y] = this.xy(place);
        if (x < 25 || x > this.w - 25 || y < 12 || y > this.h - 18) continue;
        this.text(place.name, x, y, 11, '#346963', 550);
      }
    }
    const range = this.layer === 'range';
    const legend = this.el.querySelector('.maplegend');
    legend.innerHTML = this.o.pick
      ? '拖动平移 · 滚轮缩放'
      : this.o.isHeat
        ? this.ticks?.[0] != null
          ? '低 ' + palette.map((k) => '<i style="background:' + k + '"></i>').join('') + ' 高 · 元/月'
          : '暂无样本'
        : range
          ? '绿色网格含可行小区'
          : this.layer === 'rail'
            ? '地铁网络示意'
            : this.o.works
                .map((_, i) => `<span><i style="background:${colors[i]}"></i>通勤 ${i ? 'B' : 'A'}</span>`)
                .join('') + '<span><i class="dash"></i>步行</span>';
    const d = this.sy / 111.2;
    const km = [0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50].filter((x) => x * d < 80).at(-1) || 0.05;
    const scale = this.el.querySelector('.attr span');
    scale.style.width = Math.round(km * d) + 'px';
    scale.textContent = km < 1 ? num(km * 1000) + ' m' : km + ' km';
  }
}
