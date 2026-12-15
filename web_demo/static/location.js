import { $, api } from './inputs.js';
import { badge, btn, esc, num, time } from './views.js';
import { CityMap } from './map.js';
import { describePoint, distanceLabel } from './places.js';

const models = {
  osm_foot_network: '步行路网估算',
  station_center: '站点中心',
  detour_factor: '按绕行系数估算',
};
export const pickerHtml = () => `<div class="pickgrid">
  <div id="large" class="large"></div>
  <div class="pickinfo"><div id="pointText" aria-live="polite">点击地图选择具体位置。放大地图可查看地铁口、园区和校园。</div>
    <div id="accessText"></div><div id="nearPlaces"></div>
  </div></div>
  <div class="between pickFoot"><small>距离按直线估算，步行时间单独计算。确认时保留落点，点击“改选”可换到地标位置。</small>
  ${btn('confirmPick', '使用此位置', 'primary', 'disabled')}</div>`;

export function picker({ net, key, city, version, works, limit, save }) {
  const ok = $('[data-act=confirmPick]'),
    panel = $('#nearPlaces'),
    info = $('#pointText'),
    walk = $('#accessText');
  const initial = works.find((w) => w.workplace_id === key);
  let seq = 0,
    original = null;
  const view = new CityMap($('#large'), {
    net,
    works,
    pick: (p) => {
      original = { lat: p.lat, lng: p.lng };
      choose(original);
    },
  });
  async function choose(p, explicit = '', move = false) {
    const current = ++seq;
    const { name, station, road, choices } = describePoint(p, net);
    const label = explicit || name;
    view.o.works = works.filter((w) => w.workplace_id !== key);
    view.o.chosen = p;
    view.o.label = label;
    if (
      move &&
      (view.x(p.lng) < 35 || view.x(p.lng) > view.w - 35 || view.y(p.lat) < 55 || view.y(p.lat) > view.h - 45)
    ) {
      view.cx = p.lng;
      view.cy = p.lat;
    }
    view.paint();
    info.innerHTML = `<h3>${badge(key)} ${esc(label)}</h3>
      <small>WGS-84 · ${p.lat.toFixed(5)}, ${p.lng.toFixed(5)}</small>
      ${road ? '<p>靠近 ' + esc(road.name) + ' · 约 ' + distanceLabel(road.d) + '</p>' : ''}
      ${station ? '<p>直线最近 · ' + esc(station.name) + '地铁站 · ' + distanceLabel(station.d) + '</p>' : ''}`;
    panel.innerHTML =
      `<div class="between"><strong>附近可选位置</strong>${p !== original ? btn('original', '回到原落点', 'plain') : ''}</div>` +
      choices
        .map(
          (item, i) =>
            `<button type="button" class="placeOption between" data-near="${i}"><span><b>${esc(item.name)}</b><small>${esc(item.type)} · ${distanceLabel(item.d)}</small></span><em>改选</em></button>`,
        )
        .join('');
    panel.onclick = (e) => {
      if (e.target.closest('[data-act=original]')) return choose(original, '', true);
      const item = choices[e.target.closest('[data-near]')?.dataset.near];
      if (item)
        choose({ lat: item.lat, lng: item.lng }, item.name + (item.type === '地铁站' ? '地铁站' : ''), true);
    };
    ok.disabled = true;
    ok.onclick = null;
    walk.innerHTML = '<small>正在核对站点至此处的步行时间…</small>';
    try {
      const a = await api(
        '/preview/access/' + encodeURIComponent(city) + '?release_id=' + encodeURIComponent(version),
        { lat: p.lat, lng: p.lng, coord_type: 'wgs84' },
        true,
      );
      if (seq !== current || !info.isConnected) return;
      if (!a.inside) {
        walk.innerHTML = '<p class="warn">选点超出当前城市服务范围，请重选。</p>';
        return;
      }
      const caution = a.walk == null || a.walk > 15 || a.walk >= limit;
      const tip =
        a.walk == null
          ? '工作地附近的步行路网未连通，无法可靠估计。试试实际使用的园区入口。'
          : '步行最短 · 从' +
            esc(a.station) +
            '站到此约 ' +
            time(a.walk) +
            '（' +
            models[a.model] +
            '）。' +
            (a.walk >= limit
              ? '仅末段步行已用完单程上限，建议核对位置。'
              : caution
                ? '末段较远，建议核对实际入口。'
                : '');
      walk.innerHTML = `<p class="${caution ? 'warn' : 'hint'}">${tip}</p>`;
      ok.disabled = false;
      ok.onclick = () => save({ name: label, point: { lat: p.lat, lng: p.lng }, access: a });
    } catch (e) {
      if (current === seq) walk.innerHTML = '<p class="warn">接驳检查不可用，请重新选点或刷新页面。</p>';
    }
  }
  if (initial) {
    original = { lat: initial.lat, lng: initial.lng };
    choose(original, /^地图选点 [AB]$/.test(initial.name) ? '' : initial.name);
  }
  return view;
}

export function breakdown(r, b, d) {
  if (d.failures || d.final_count !== r.demo_coverage.feasible_count)
    return '<p class="warn">两次路线计算结果不完整或不一致，暂不推断无解原因。</p>';
  const pair = b.workplaces.length === 2,
    zero = d.people.find((p) => !p.count);
  const lines = d.people.map((p, i) => {
    const w = b.workplaces[i];
    const tail =
      p.walk == null
        ? '地铁接驳数据不足'
        : '末段步行最短 · 从' + esc(p.station) + '站约 ' + time(p.walk) + ' · ' + models[p.model];
    return `<div class="personCheck"><div class="between"><strong>${badge(p.id)} ${esc(w.name)}</strong><b>${num(p.count)} 个</b></div>
      <small>单程 ≤ ${num(w.max_commute_minutes, 2)} 分钟 · ${p.fastest != null ? '最快约 ' + time(p.fastest) : '没有可核算的地铁路线'}</small>
      <small>${tail}</small></div>`;
  });
  let cause = '';
  if (!d.budget_count) cause = '月租预算内没有小区。';
  else if (!d.home_count) cause = '预算内的小区均未通过住宅端步行限制。';
  else if (zero) {
    cause =
      zero.id +
      ' 在限定时间内没有可选小区。' +
      (zero.fastest == null
        ? '请核对工作地是否能通过步行路网接入地铁。'
        : '当前候选中最快也要约 ' + time(zero.fastest) + '。');
  } else if (!d.both_count) cause = '两人各自都有可选小区，但没有同一个小区能同时满足两人的单程上限。';
  else if (!d.total_count)
    cause =
      '两人各自都达标的方案中，最短合计也要 ' +
      time(d.min_total) +
      '，超过了 ' +
      b.max_total_commute_minutes +
      ' 分钟的总上限。';
  else if (!d.final_count) cause = '个人和合计时间都可满足，但与现住地相比，搬家通勤条件未通过。';
  const suggestion = d.suggestion;
  const changes = [];
  if (suggestion) {
    for (const w of b.workplaces) {
      const value = suggestion.limits[w.workplace_id];
      if (value > w.max_commute_minutes) changes.push(w.workplace_id + ' 单程调至 ' + value + ' 分钟');
    }
    if (suggestion.total > b.max_total_commute_minutes) changes.push('合计调至 ' + suggestion.total + ' 分钟');
  }
  const suggest =
    changes.length &&
    !(r.diagnostics?.alternatives || []).some(
      (x) =>
        x.verified &&
        x.changes.length === 1 &&
        changes.length === 1 &&
        x.newly_feasible_count === suggestion.count &&
        ((x.changes[0].field === 'total_time' &&
          suggestion.total > b.max_total_commute_minutes &&
          Math.ceil(x.changes[0].new_value) === suggestion.total) ||
          (x.changes[0].field === 'person_time' &&
            b.workplaces.some(
              (w) =>
                w.workplace_id === x.changes[0].workplace_id &&
                suggestion.limits[w.workplace_id] > w.max_commute_minutes &&
                Math.ceil(x.changes[0].new_value) === suggestion.limits[w.workplace_id],
            ))),
    );
  return `<section class="reach">
    ${cause ? '<p class="warn">' + cause + '</p>' : ''}
    <div class="personGrid">${lines.join('')}</div>
    <small>从预算内、住宅端步行达标的 ${num(d.home_count)} 个小区分别计算。${pair ? '两组数量不可相加。' : ''}只统计地铁与两端步行。</small>
    ${pair ? `<div class="between reachRow"><span>同时满足两人单程上限</span><b>${num(d.both_count)} 个</b></div>` : ''}
    ${b.max_total_commute_minutes != null ? `<div class="between reachRow"><span>再满足合计 ≤ ${b.max_total_commute_minutes} 分钟</span><b>${num(d.total_count)} 个</b></div>` : ''}
    ${b.moving ? `<div class="between reachRow"><span>再满足搬家要求</span><b>${num(d.final_count)} 个</b></div>` : ''}
    ${suggest ? `<p>保留预算和步行限制，下列调整已复算。点击后才会应用。</p>${btn('reach', changes.join('、') + ' · 可选 ' + num(suggestion.count) + ' 个', 'outline')}` : ''}
    </section>`;
}
