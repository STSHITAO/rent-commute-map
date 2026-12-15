import { rentOf, btn, method, num, time, unit, yen } from './views.js';

// Draw only aggregate fields. A screenshot of the page would include both work addresses.
export function poster(s, b, meta, ref = null) {
  const h = s.community,
    stats = s.comparison || {},
    trips = s.commute_by_workplace;
  const cash = stats.monthly_cash_net_saving;
  const reference =
    ref?.rent_median ??
    (stats.theoretical_rent_difference == null ? null : rentOf(h) + stats.theoretical_rent_difference);
  const notes = [];
  if (cash != null)
    notes.push(['与现住所相比，每月现金' + (cash < 0 ? '多支出' : '节省'), yen(Math.abs(cash), 2)]);
  if (reference != null && h.method !== 'area_reference') {
    const base = b.mode_type === 'couple' ? '两地中点' : '工作地';
    notes.push([base + '周边同类月租中位数', yen(reference, 2)]);
  }
  const height = 606 + notes.length * 34;
  const image = document.createElement('canvas');
  image.width = 1080;
  image.height = 2 * height;
  image.setAttribute('aria-label', '匿名通勤与租金方案分享图');
  image.setAttribute('role', 'img');
  const g = image.getContext('2d');
  g.scale(2, 2);
  const green = '#078671',
    ink = '#153f38',
    soft = '#526f6d';
  function text(value, x, y, size, color = ink, weight = 500, align = 'left', width = 454) {
    g.fillStyle = color;
    g.font = `${weight} ${size}px "Microsoft YaHei", "PingFang SC", sans-serif`;
    g.textAlign = align;
    g.fillText(value, x, y, width);
  }
  function box(x, y, w, h, r, color) {
    g.fillStyle = color;
    g.beginPath();
    g.roundRect(x, y, w, h, r);
    g.fill();
  }
  const wash = g.createLinearGradient(0, 0, 520, 225);
  wash.addColorStop(0, '#074d46');
  wash.addColorStop(1, green);
  g.fillStyle = '#eff7f4';
  g.fillRect(0, 0, 540, height);
  g.fillStyle = wash;
  g.fillRect(0, 0, 540, 228);
  g.lineCap = g.lineJoin = 'round';
  g.lineWidth = 6;
  g.strokeStyle = '#ffffff25';
  g.stroke(new Path2D('M293 0L358 65H434L545 176 M328 221L429 120V78L510 -3'));
  for (const [x, y] of [
    [358, 65],
    [429, 65],
    [429, 120],
    [492, 123],
    [472, 35],
  ]) {
    box(x - 6, y - 6, 12, 12, 6, '#67b9a5');
    box(x - 3, y - 3, 6, 6, 3, '#116d5d');
  }
  g.save();
  g.translate(35, 21);
  g.strokeStyle = 'white';
  g.lineWidth = 3;
  g.stroke(new Path2D('M5 17L18 6L31 17M8 15V28H15V18H21V28H28V15'));
  box(26, 4, 7, 7, 4, '#a5ffc8');
  g.restore();
  text('住哪划算', 79, 46, 20, 'white', 700);
  text(trips.length === 1 ? '单人通勤' : '双人通勤', 498, 46, 16, '#dbfff5', 600, 'right');
  text([h.district, unit(h)].filter(Boolean).join('   ·   '), 42, 96, 26, 'white', 700);
  text(yen(rentOf(h)), 40, 159, 50, 'white', 700, 'left', 242);
  text('每月参考租金', 498, 132, 17, 'white', 600, 'right');
  text(
    method(h) + (h.independent_sample_count ? ' · ' + h.independent_sample_count + ' 条' : ''),
    498,
    160,
    15,
    '#c1f4e7',
    500,
    'right',
  );
  box(22, 190, 496, height - 294, 22, '#ffffff');
  const cell = 450 / trips.length;
  trips.forEach((trip, i) => {
    const x = 46 + i * cell;
    const color = i ? '#5467ad' : green;
    box(x, 214, 24, 24, 8, color);
    text(i ? 'B' : 'A', x + 12, 232, 16, 'white', 700, 'center');
    text('单程通勤', x + 34, 232, 16, soft);
    text(time(trip.one_way_minutes), x, 276, 30, ink, 700, 'left', cell - 12);
    text('单程票价约 ' + yen(trip.one_way_fare, 2), x, 305, 16, soft);
  });
  if (trips.length === 2) box(249, 220, 1, 85, 0, '#dcece6');
  box(46, 328, 448, 1, 0, '#dcece6');
  const costs = [
    ['月现金支出（房租和交通）', yen(s.monthly_cash_cost, 2)],
    ['每月通勤时间折价', yen(s.monthly_time_cost, 2)],
    ...notes,
  ];
  costs.forEach(([name, value], i) => {
    text(name, 46, 366 + i * 34, 16, soft);
    text(value, 494, 366 + i * 34, 18, ink, 600, 'right', 190);
  });
  box(40, height - 184, 460, 62, 13, '#e9f8f2');
  text('月综合成本', 59, height - 146, 18, green, 700);
  text(yen(s.generalized_monthly_cost, 2), 482, height - 145, 27, green, 700, 'right', 247);
  const date = h.observed_to || meta.observed_to || '日期待核';
  const version = /^demo-[a-z]+-\d+$/.test(meta.algorithm_version) ? '   ·   ' + meta.algorithm_version : '';
  text('数据快照 ' + date + version, 270, height - 68, 15, soft, 500, 'center');
  text('租金仅供参考，通勤时间与票价均为估算。', 270, height - 39, 15, soft, 500, 'center');
  return image;
}

function stairs(actual, extra, limit, end) {
  const rents = [...actual, ...extra].map((p) => p.min_rent);
  const hi = Math.max(...rents),
    lo = Math.min(...rents);
  const x = (t) => +(64 + (t * 349) / Math.max(end, 1)).toFixed(2);
  const y = (r) => (hi === lo ? 72 : +(18 + (106 * (hi - r)) / (hi - lo)).toFixed(2));
  function line(points, until, isExtra) {
    if (!points.length) return '';
    const [first, ...rest] = points;
    const d =
      'M' +
      x(first.threshold_minutes) +
      ' ' +
      y(first.min_rent) +
      rest.map((p) => 'H' + x(p.threshold_minutes) + 'V' + y(p.min_rent)).join('') +
      'H' +
      x(until);
    return `<g stroke="${isExtra ? '#bb721d' : '#078671'}" fill="none">
      <path d="${d}" stroke-width="2.6" ${isExtra ? 'stroke-dasharray="5 4"' : ''}/>
      ${points
        .filter((p) => !isExtra || p.threshold_minutes > limit)
        .map(
          (p) =>
            `<circle cx="${x(p.threshold_minutes)}" cy="${y(p.min_rent)}" r="3.3" fill="white" stroke-width="2"><title>${time(p.threshold_minutes)} · ${yen(p.min_rent, 2)}</title></circle>`,
        )
        .join('')}
      </g>`;
  }
  const last = actual.at(-1);
  const ext = last ? [{ threshold_minutes: limit, min_rent: last.min_rent }, ...extra] : extra;
  const grid = hi === lo ? [lo] : [hi, (hi + lo) / 2, lo];
  const split = end > limit;
  return `<svg viewBox="0 0 432 165" role="img" aria-label="单程通勤上限与最低月租，详细数值见下表">
    ${grid.map((r) => `<path stroke="#e3eeeb" d="M64 ${y(r)}H413"/><text x="55" text-anchor="end" y="${y(r) + 4}">${yen(r)}</text>`).join('')}
    ${split ? `<path stroke="#abbdb8" stroke-dasharray="3 4" d="M${x(limit)} 10V135"/>` : ''}
    ${line(actual, limit, false)}${split ? line(ext, end, true) : ''}
    <text x="64" y="153">0 分</text>
    ${split && x(limit) > 127 && x(limit) < 340 ? `<text x="${x(limit)}" y="153" text-anchor="middle">${num(limit, 1)} 分</text>` : ''}
    <text x="413" y="153" text-anchor="end">${num(end, 1)} 分</text>
    </svg>`;
}

export function curve(r) {
  const now = r.time_rent_curve,
    more = r.hypothetical_time_rent_curve;
  if (!now) return '';
  const limit = now.limit_minutes,
    end = more?.limit_minutes ?? limit;
  const actual = now.steps.filter((p) => p.min_rent != null);
  // The hypothetical response repeats the current range. Keep only the extension.
  const extra = (more?.steps || []).filter((p) => p.min_rent != null && p.threshold_minutes > limit);
  if (!actual.length && !extra.length) return '<p class="muted">当前时间范围内没有符合条件的小区。</p>';
  const rows = [...actual, ...extra];
  const before = actual.at(-1)?.min_rent,
    after = extra.at(-1)?.min_rent;
  const summary =
    before == null
      ? '当前上限内没有可行小区。'
      : '单程 ' + time(limit) + ' 内，最低参考月租为 ' + yen(before, 2) + '。';
  const wider = !more
    ? ''
    : after == null
      ? '继续放宽到 ' + time(end) + '，最低月租没有变化。'
      : before == null
        ? '放宽到 ' + time(end) + '，最低参考月租为 ' + yen(after, 2) + '。'
        : '若放宽到 ' + time(end) + '，最低月租可再降 ' + yen(before - after, 2) + '。';
  // Several price drops may happen within one minute. An integer limit includes all of them.
  const choices = new Map(rows.map((p) => [Math.ceil(p.threshold_minutes), p.min_rent]));
  return `<section class="block commute-curve">
    <h3>通勤时间与最低月租</h3>
    <p>${summary}${wider}</p>
    <div class="curve-key"><span>当前范围 · ${num(limit, 1)} 分</span>${more ? `<span>假设放宽至 ${num(end, 1)} 分</span>` : ''}</div>
    ${stairs(actual, extra, limit, end)}
    <details open><summary>选择单程上限，重新计算推荐</summary>
      <div class="curve-options">${[...choices]
        .map(([t, rent]) =>
          btn(
            'threshold',
            `<span>${t} 分钟${t > limit ? ' · 假设' : ''}</span><b>${yen(rent, 2)}</b>`,
            'outline' + (t > limit ? ' wider' : ''),
            `data-value="${t}"`,
          ),
        )
        .join('')}</div>
    </details>
    <p class="muted">图中每个折点代表一次租金下降。选项按分钟向上取整，金额为该上限内的最低参考月租，不含通勤费用。</p>
  </section>`;
}
