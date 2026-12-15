import { icon } from './icons.js';
export const esc = (x) =>
  String(x ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );
export const num = (v, n = 0) => (v == null ? '—' : v.toLocaleString('zh-CN', { maximumFractionDigits: n }));
export const yen = (v, n = 0) => (v == null ? '—' : '¥' + num(v, n));
export const time = (v) => (v == null ? '—' : num(v, 1) + ' 分钟');
export const room = (l) =>
  !l || l === 'any'
    ? '不限户型'
    : (['', '一', '二', '三', '四', '五', '六', '七', '八', '九'][parseInt(l)] || parseInt(l)) + '居';
export const rentOf = (c) => c.rent_mean ?? c.rent_median;
export const unit = (c) =>
  c.method === 'community_mean'
    ? c.segment === 'community_entire'
      ? '整租 · 每套均价'
      : '合租 · 每间均价'
    : c.segment.startsWith('entire')
      ? '整租 · ' + room(c.layout)
      : '合租单间';
export const method = (c) =>
  ({
    community_mean: '小区挂牌均价',
    observed: '挂牌中位数',
    thin_observed: '少量挂牌',
    shrunk: '低样本估价',
    area_reference: '区域估价',
  })[c.method];
export const badge = (id) => `<b class="badge ${id}">${id}</b>`;
export const btn = (act, str, cls = '', data = '') =>
  `<button type="button" class="${cls}" data-act="${act}" ${data}>${str}</button>`;
export const metric = (k, v) => `<div class="between metric"><span>${k}</span><b>${v}</b></div>`;
export const price = (c) => `${yen(rentOf(c))}<small> / 月</small>`;
export const titles = {
  best_value: ['综合最优', 'award', 'green'],
  lowest_rent: ['租金最低', 'wallet', 'amber'],
  shortest_commute: ['通勤最短', 'clock', 'blue'],
  most_balanced: ['通勤均衡', 'scale', 'purple'],
};
export const houseId = (s) => s.community.id;
export function winners(result) {
  const out = [];
  for (const [key, [name, symbol, color]] of Object.entries(titles)) {
    const s = result.schemes[key];
    if (!s) continue;
    const other = out.find((t) => houseId(t.s) === houseId(s));
    if (other) other.name += ' · ' + name;
    else out.push({ name, symbol, color, s, key });
  }
  return out;
}

export function cards(result, selected) {
  return winners(result)
    .map(({ name, symbol, color, s }) => {
      const h = s.community,
        on = h.id === selected;
      return btn(
        'select',
        `<div class="cardtop ${color}">${icon(symbol, 17)}${name}${on ? '<span class="tick">' + icon('check', 13) + '</span>' : ''}</div>
      <div class="hname" title="${esc(h.name)}">${esc(h.name)}</div>
      <div class="cardprice">${price(h)}${h.method === 'shrunk' || h.method === 'area_reference' ? '<em>估</em>' : ''}</div>
      <div class="times">${s.commute_by_workplace.map((t) => `<span>${badge(t.workplace_id)}${num(t.one_way_minutes, 1)} 分</span>`).join('')}</div>`,
        'choice ' + (on ? 'chosen' : ''),
        `data-id="${esc(h.id)}" aria-pressed="${on}"`,
      );
    })
    .join('');
}
export function explanation(s, r, b) {
  const top = r.schemes,
    id = houseId(s),
    is = (k) => top[k] && houseId(top[k]) === id;
  const vs = top.lowest_rent,
    short = top.shortest_commute;
  if (is('best_value') && !is('lowest_rent')) {
    const minutes = vs.total_commute_minutes - s.total_commute_minutes;
    const saved = vs.generalized_monthly_cost - s.generalized_monthly_cost;
    return `比最低租金方案每月多付房租 ${yen(rentOf(s.community) - rentOf(vs.community))}，${minutes > 0 ? (b.mode_type === 'couple' ? '两人' : '') + '单程合计少 ' + time(minutes) + '，' : ''}每月综合成本少 ${yen(saved)}。`;
  }
  if (is('most_balanced')) return `两人单程通勤仅相差 ${time(s.commute_gap_minutes)}，在可行小区中差距最小。`;
  if (is('shortest_commute') && vs)
    return `相比最低租金方案，单程合计少 ${time(vs.total_commute_minutes - s.total_commute_minutes)}，月租相差 ${yen(rentOf(s.community) - rentOf(vs.community))}。`;
  if (is('lowest_rent') && short)
    return `比通勤最短方案每月少付 ${yen(rentOf(short.community) - rentOf(s.community))} 房租，单程合计多 ${time(s.total_commute_minutes - short.total_commute_minutes)}。`;
  return `预算内还余 ${yen(b.max_monthly_rent - rentOf(s.community))}，月现金支出约 ${yen(s.monthly_cash_cost)}。`;
}
export function line(l) {
  return /^\d+$|^S\d+$/i.test(l) ? l + '号线' : l;
}
export function legs(route) {
  const items = [];
  for (const seg of route.segments) {
    const prev = items.at(-1);
    if (seg.kind === 'ride' && prev?.kind === 'ride' && prev.service_pattern_id === seg.service_pattern_id) {
      prev.minutes += seg.minutes;
      prev.to_station_id = seg.to_station_id;
      prev.stops.push(seg.to_station_id);
    } else items.push({ ...seg, stops: [seg.to_station_id] });
  }
  return items;
}
export function details(s, r, b, routes, star) {
  const h = s.community,
    cash = s.monthly_cash_cost;
  return `<div class="between profile"><h2>${esc(h.name)}</h2><div>${btn('save', icon('bookmark'), star ? 'icon saved' : 'icon', 'title="收藏方案" aria-label="收藏方案"')}${btn('share', icon('share'), 'icon', 'title="生成分享图" aria-label="生成分享图"')}</div></div>
    <p class="muted">${esc(h.district)} · ${unit(h)}${h.area_median ? ' · ' + num(h.area_median, 1) + ' ㎡' : ''}</p>
    ${btn('rent', `<span class="rentnum">${price(h)}</span><small>${method(h)} · ${h.independent_sample_count} 条 ${icon('right', 14)}</small>`, 'rentline between')}
    <div class="commutes">${s.commute_by_workplace
      .map((t, i) => {
        const route = routes?.[i],
          rides = route && legs(route).filter((x) => x.kind === 'ride');
        const summary = route
          ? (rides.map((x) => esc(line(x.line_id))).join(' → ') || '同站接驳') +
            ' · ' +
            (route.transfer_count ? '换乘 ' + route.transfer_count + ' 次' : '无需换乘')
          : '地铁与步行';
        return btn(
          'route',
          `<div class="between"><strong>${badge(t.workplace_id)} ${esc(b.workplaces[i].name)}</strong><b>${time(t.one_way_minutes)} ${icon('right', 14)}</b></div>
        <div class="itinerary">${summary} · ${yen(t.one_way_fare, 2)} / 次</div>`,
          'commute',
          `data-index="${i}"`,
        );
      })
      .join('')}</div>
    <div class="costbox">
    ${metric('每月现金支出', yen(cash))}${metric('通勤时间折价', yen(s.monthly_time_cost))}
    ${btn('cost', `<strong>月综合成本 ${icon('info', 14)}</strong><b>${yen(s.generalized_monthly_cost)}</b>`, 'between')}
    </div>
    <p class="reason">${explanation(s, r, b)}</p>
    ${btn('detail', '小区与路线详情 ' + icon('arrow', 16), 'outline full')}`;
}
export function itinerary(route, w) {
  if (!route) return '<p>路线暂时无法读取，请重试。</p>';
  const station = (id) => esc(route.station_names[id] || '');
  const entrance = (key) => {
    const a = route.access[key];
    if (!a) return '';
    return (
      (a.entrance_ref ? ' · ' + esc(a.entrance_ref) + ' 口' : '') +
      ({ osm_foot_network: ' · 步行路网', station_center: ' · 站点中心', detour_factor: ' · 绕行系数估算' }[
        a.model
      ] || '')
    );
  };
  return `<section class="block"><h3>${badge(w.workplace_id)} ${esc(w.name)}<span class="push">${time(route.one_way_minutes)}</span></h3>
  <p>单程票价约 ${yen(route.one_way_fare, 2)} · 换乘 ${route.transfer_count} 次 · 月通勤 ${w.commuting_days_per_month} 天</p>
  <div class="steps">${legs(route)
    .map((x) => {
      let from = station(x.from_station_id),
        to = station(x.to_station_id);
      const copy = {
        home_walk: ['步行至 ' + to, '从小区出发' + entrance('home')],
        initial_wait: ['候车', from],
        ride: [
          esc(line(x.line_id || '')) + ' · ' + from + ' → ' + to,
          esc(x.direction_id) + '方向 · ' + x.stops.length + ' 站',
        ],
        transfer: [from + ' 换乘', '换乘步行 ' + time(x.walk_minutes) + '，候车 ' + time(x.wait_minutes)],
        work_walk: [
          '步行至 ' + esc(w.name),
          '从 ' + from + entrance('work') + (x.minutes > 15 ? ' · 末段步行较远' : ''),
        ],
      }[x.kind] || ['步行接驳', '静态估算'];
      return `<div class="leg ${x.kind}"><div class="between"><b>${copy[0]}</b><span>${time(x.minutes)}</span></div><small>${copy[1]}</small>
    ${x.kind === 'ride' && x.stops.length > 1 ? '<details><summary>途经站点</summary>' + from + ' → ' + x.stops.map(station).join(' → ') + '</details>' : ''}</div>`;
    })
    .join('')}</div>
  ${route.unverified_walk_estimate_minutes != null ? '<p class="warn">直走约 ' + time(route.unverified_walk_estimate_minutes) + '，尚未实地验证，不计入地铁推荐。</p>' : ''}
  <small>含等车及两端接驳。路线按站点示意，票价、步行及换乘为静态估计。</small></section>`;
}
export function rentInfo(h, ref) {
  const area = h.method === 'area_reference',
    thin = h.independent_sample_count < 6;
  return `<div class="block"><h3>${esc(h.name)} · ${unit(h)}</h3><p>${esc(h.district)} · ${h.observed_from === h.observed_to ? h.observed_to : h.observed_from + ' 至 ' + h.observed_to}</p>
  ${metric(method(h) + ' · 用于筛选和排序', yen(rentOf(h), 2))}
  ${metric('本小区挂牌中位数', yen(h.observed_rent_median, 2))}
  ${metric((area ? '近邻' : '挂牌') + '月租 P25 – P75', yen(h.rent_p25, 2) + ' – ' + yen(h.rent_p75, 2))}
  ${metric('面积 P25 – P75', h.area_p25 != null && h.area_p75 != null ? num(h.area_p25, 1) + ' – ' + num(h.area_p75, 1) + ' ㎡' : '暂无')}
  ${metric('去重挂牌 · 平台 · 来源组', h.independent_sample_count + ' 条 · ' + h.source_count + ' 个 · ' + h.source_families + ' 组')}
  ${metric('坐标来源', esc({ lj2019: '历史小区目录（2019）', fang_map: '房天下小区地图', osm: 'OpenStreetMap' }[h.coordinate_source] || h.coordinate_source))}
  ${h.neighbors ? metric('近邻估价依据', h.neighbors + ' 个小区 · ' + h.support_n + ' 条 · ' + num(h.max_distance_m) + ' 米内') : ''}
  <p class="${thin ? 'warn' : 'hint'}">${area ? '本小区没有挂牌，价格及分位数来自周边参考，无法证明有房可租。' : (thin ? '不足 6 条，样本较少。' : '样本达到 6 条。') + (h.method === 'shrunk' ? '用同类近邻租金校正了本地参考价。' : '') + '挂牌价格不代表实际成交或在租。'}</p>
  ${h.method === 'community_mean' ? '<small>同类租赁方式的去重挂牌按每条等权计算，不区分户型。大户型或高价房占比可能影响均价。</small>' : !area ? (ref ? `<p>${ref.kind === 'workplace_area' ? '工作地' : '两地中点'}周边 ${ref.radius_km} 公里内，${ref.qualified_communities} 个同类小区共 ${ref.independent_sample_count} 条样本，参考月租 ${yen(ref.rent_median)}。与本方案相差 ${yen(Math.abs(ref.rent_median - rentOf(h)))}，仅用于租金比较。</p>` : '<small>工作地或中点周边 3 公里内没有足够的同户型高样本小区，暂不提供区域基准。</small>') : ''}</div>`;
}
export function costs(s, b) {
  const paid = s.monthly_cash_cost;
  return `<div class="block"><h3>每月综合成本</h3>${metric('参考月租', yen(rentOf(s.community), 2))}
    ${s.commute_by_workplace
      .map((t, i) => {
        const w = b.workplaces[i];
        return metric(
          t.workplace_id + ' 交通 · ' + yen(t.one_way_fare, 2) + ' × 2 × ' + w.commuting_days_per_month + ' 天',
          yen(t.monthly_fare, 2),
        );
      })
      .join('')}
    ${metric('每月现金支出', yen(paid, 2))}
    <hr>${b.workplaces.map((w, i) => metric(w.workplace_id + ' 时间 · ' + w.time_value_yuan_per_hour + ' 元 / 小时', num((s.commute_by_workplace[i].one_way_minutes * 2 * w.commuting_days_per_month) / 60, 1) + ' 小时')).join('')}
    ${metric('时间折价合计', yen(s.monthly_time_cost, 2))}
    ${metric('现金支出 + 时间折价', yen(s.generalized_monthly_cost, 2))}
    <p>时间折价用于比较通勤取舍，不会产生实际账单。按未取整的单程时间、每天往返及各自通勤天数计算。预算只限制月租。</p>
    ${btn('advanced', '调整通勤天数与时间价值', 'outline')}</div>`;
}
export function funnel(r, b) {
  const average = b?.price_mode === 'community_mean';
  const c = r.demo_coverage;
  if (!c) return '';
  const steps = [
    [average ? '有该租赁方式均价的小区' : '租赁方式与户型匹配', c.available_cells],
    ['满足样本要求', c.eligible_cells],
    ['月租在预算内', c.within_budget],
    ['住宅端步行可到地铁站', c.within_budget_and_home_walk],
    ['满足全部条件', c.feasible_count],
  ];
  return `<div class="block"><h3>筛选过程</h3>${steps.map(([label, n]) => `<div class="between stepcount"><span>${label}</span><b>${num(n)} 个</b></div><div class="progress"><i style="width:${(100 * n) / Math.max(1, c.available_cells)}%"></i></div>`).join('')}
  <p>按小区去重。${average ? '同一小区合并所有户型，按去重后的月租算术平均值筛预算。' : '不限户型时，先筛样本，再取每个小区符合条件的最低月租户型。'}小区到站、候车、乘车、换乘和下车后步行均计入通勤。</p></div>`;
}
export function cause(r) {
  const fallback = {
    NO_FEASIBLE: '没有同时满足当前条件的小区',
    INSUFFICIENT_DATA: '当前户型或样本量不足',
    OUTSIDE_SERVICE_AREA: '工作地超出本市可评估范围',
    PARTIAL_ROUTING: '部分路线未算完，暂时无法确认最优结果',
    ROUTING_UNAVAILABLE: '地铁计算暂时不可用',
    INVALID_INPUT: '请检查输入条件',
  };
  return fallback[r.status] || '没有可展示的方案';
}
export function diagnostics(r, b) {
  const alts = r.diagnostics?.alternatives || [];
  const explain = r.status === 'NO_FEASIBLE' && r.demo_coverage?.within_budget_and_home_walk > 0;
  return `<div class="panel problem"><h2>${cause(r)}</h2>
  ${explain ? '<div id="reachResult" aria-live="polite">正在分别核算通勤时间…</div>' : ''}
  <p>${r.status === 'OUTSIDE_SERVICE_AREA' ? '请搜索本市地铁站或在地图上重新选点。' : r.status === 'INSUFFICIENT_DATA' ? '可尝试不限户型或调整最少挂牌数。数据不足不代表没有租房。' : alts.length ? '下列调整已经过重新计算，点击后才会应用。分钟上限向上取整，最终结果以重新计算为准。' : explain ? '' : '请试试其他地点或放宽筛选条件。'}</p>
  ${r.diagnostics && !r.diagnostics.single_dimension_unlocks ? '<p>已有的单项调整未找到可行方案。</p>' : ''}
  ${alts.map((a, i) => (a.verified ? btn('relax', a.changes.map((x) => ({ budget: '月租上限 ¥', person_time: x.workplace_id + ' 单程上限 ', total_time: '总单程上限 ', home_walk: '到站步行上限 ' })[x.field] + Math.ceil(x.new_value) + (x.field === 'budget' ? '' : ' 分钟')).join('，') + ' · 可新增 ' + a.newly_feasible_count + ' 个 ' + icon('arrow', 15), 'outline', `data-index="${i}"`) : '')).join('')}
  ${btn('advanced', '调整更多条件', 'plain')}${funnel(r, b)}</div>`;
}
