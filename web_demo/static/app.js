import { startPriceSearch } from './auto-prices.js';
import { commutePrices } from './commute-prices.js';
import { picker, pickerHtml, breakdown } from './location.js';
import { landmarks, describePoint } from './places.js';
import { icon } from './icons.js';
import {
  esc,
  rentOf,
  num,
  yen,
  time,
  btn,
  metric,
  room,
  unit,
  method,
  houseId,
  winners,
  cards,
  details,
  costs,
  itinerary,
  rentInfo,
  funnel,
  diagnostics,
} from './views.js';
import {
  $,
  $$,
  api,
  call,
  activeKeys,
  config,
  city,
  picked,
  setMode,
  setPlace,
  layouts,
  initialize,
  setup,
  request,
  advanced,
  initAdvanced,
  settings,
} from './inputs.js';
import { CityMap, mapData } from './map.js';
import { curve, poster } from './extras.js';
import {
  movingForm,
  wireMove,
  movingSummary,
  storage,
  saveFavorite,
  renderHistory,
  remember,
  compare,
} from './tools.js';

const dlg = $('#dialog'),
  out = $('#results'),
  form = $('#filters'),
  busy = '<div class="empty"><div class="spin"></div>正在计算…</div>';
let catalog,
  body,
  result,
  selected,
  moving,
  rows,
  allRows,
  routes = [],
  map,
  overlay,
  requestId = 0,
  selectionId = 0,
  dialogId = 0,
  timer,
  changed = false;
let expanded = false,
  sort = 'cost',
  page = 0,
  query = '',
  checked = new Set(),
  pendingId = null;
const cityName = () => config().display_name.replace(/市$/, '');
const stamp = (mode = settings.mode) =>
  (mode === 'community_mean' ? config().mean_stats?.observed_to : null) ??
  config()
    .rent_units.map((x) => x.observed_to)
    .sort()
    .at(-1);
const getRow = (id) => rows?.find((s) => houseId(s) === id) || allRows?.find((s) => houseId(s) === id);
const active = () => selected?.community;
const matched = () => result?.demo_coverage?.feasible_count || 0;
const loadNet = () => mapData(city(), catalog.release_id);
const favorite = () =>
  storage('favorites').some(
    (f) =>
      f.id === active().id &&
      f.body.city === city() &&
      f.layout === active().layout &&
      f.body.rental_type === body.rental_type,
  );
function toast(text) {
  const t = $('#toast');
  t.textContent = text;
  t.classList.add('show');
  clearTimeout(timer);
  timer = setTimeout(() => t.classList.remove('show'), 3300);
}
function note(msg, error = false) {
  $('#note').textContent = msg;
  $('#note').classList.toggle('danger', error);
}
function dirty() {
  stopPrices();
  changed = true;
  note('条件已修改，点击计算更新结果。');
  $('#run').classList.add('changed');
  out.classList.add('old');
}
function close() {
  dialogId++;
  overlay?.destroy();
  overlay = null;
  if (dlg.open) dlg.close();
  $('#inside').replaceChildren();
}
dlg.oncancel = (e) => {
  e.preventDefault();
  close();
};
dlg.onclick = (e) => {
  if (e.target === dlg) {
    const r = dlg.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) close();
  }
};
function modal(title, html, wide = false) {
  overlay?.destroy();
  overlay = null;
  $('#modalTitle').textContent = title;
  $('#inside').innerHTML = html;
  dlg.className = wide ? 'wide' : '';
  if (!dlg.open) dlg.showModal();
  $('#inside').scrollTop = 0;
  return ++dialogId;
}
function error(e) {
  console.warn(e.message);
  toast(e.message || '操作未完成，请重试');
  if (dlg.open && $('#inside .spin')) $('#inside').innerHTML = '<p>加载失败，请稍后重试。</p>';
}
function clearResults() {
  requestId++;
  selectionId++;
  map?.destroy();
  map = null;
  result = selected = allRows = null;
  rows = [];
  routes = [];
  checked.clear();
  expanded = false;
  sort = 'cost';
  page = 0;
  query = '';
  out.innerHTML = busy;
}
async function reset(saved = null, target = null) {
  stopPrices();
  close();
  clearResults();
  form.inert = true;
  window.scrollTo(0, 0);
  pendingId = target;
  moving = saved?.moving || null;
  $('#run').disabled = true;
  try {
    if (await initialize(dirty, saved)) {
      const net = loadNet().catch(error);
      // Legacy queries already have the correct coordinates, only the label was missing.
      const legacy = activeKeys().filter((id) => /^地图选点 [AB]$/.test(picked[id]?.name));
      if (legacy.length) {
        const current = requestId;
        const data = await net;
        if (current !== requestId) return;
        for (const id of legacy) {
          const p = picked[id].point;
          const name = data
            ? describePoint(p, data).name
            : '自选位置（' + p.lat.toFixed(4) + '，' + p.lng.toFixed(4) + '）';
          setPlace(id, { name, point: p });
        }
      }
      await run(false, false);
    }
  } catch (e) {
    form.inert = false;
    $('#run').disabled = false;
    out.innerHTML = `<div class="panel empty">加载失败，请点击重置。${esc(e.message)}</div>`;
    error(e);
  }
}
let cancelPrices = null;
function reportPrices(message, running = false) {
  if ($('#priceState')) $('#priceState').textContent = message;
  if ($('#stopPrices')) $('#stopPrices').hidden = !running;
}
function stopPrices() {
  if (!cancelPrices) return;
  const cancelled = cancelPrices();
  cancelPrices = null;
  if (cancelled) reportPrices('已停止自动查价，查到的价格仍保留在缓存中。');
}
window.addEventListener('pagehide', stopPrices);

const pinned = (path, r = result) => {
  const version = r?.metadata?.rent_version;
  return r?.metadata?.price_mode === 'community_mean' && version
    ? path + '?rent_version=' + encodeURIComponent(version)
    : path;
};
const reading = () => dlg.open || document.activeElement === $('#filterName');
async function refreshPrices(current) {
  const b = { ...body };
  const r = await call('optimize', b, true);
  if (!current()) return;
  if (reading()) return false;
  if (r.status === 'PARTIAL_ROUTING' || r.status === 'ROUTING_UNAVAILABLE') throw Error('通勤计算暂不可用');
  const hasRows = r.demo_coverage?.feasible_count > 0;
  const listBefore = expanded || !!allRows;
  const all = hasRows && listBefore ? await api(pinned('/preview/candidates', r), b, true) : null;
  if (!current()) return;
  if (reading() || (!listBefore && expanded)) return false;
  if (all && all.length !== r.demo_coverage.feasible_count) throw Error('本次价格版本已变化');
  const selection = active()?.id,
    oldTop = winners(result)[0]?.s;
  // Follow the new winner unless a different community was selected.
  const kept = matched()
    ? {
        selection: oldTop && houseId(oldTop) === selection ? null : selection,
        all,
        expanded,
        sort,
        query,
        page,
        checked: new Set(checked),
      }
    : null;
  clearResults();
  body = b;
  result = r;
  await drawRecommendations(b, r, kept);
  return true;
}
async function drawRecommendations(b, r, kept = null) {
  if (!matched()) {
    out.innerHTML = diagnostics(r, b);
    analyze(r, b);
    if (pendingId) pendingId = null;
  } else {
    const main = winners(r).map((t) => t.s);
    rows = [...new Map([...main, ...r.pareto.items].map((s) => [houseId(s), s])).values()];
    checked = kept?.checked || new Set(main.map(houseId));
    if (kept) {
      allRows = kept.all;
      expanded = kept.expanded;
      sort = kept.sort;
      query = kept.query;
      page = kept.page;
      checked = new Set([...checked].filter((id) => getRow(id)));
    }
    if (pendingId && !getRow(pendingId)) await getAll();
    const first = getRow(kept?.selection || pendingId) || main[0];
    if (pendingId && houseId(first) !== pendingId) toast('该小区不在本次结果中，已显示当前最优方案。');
    pendingId = null;
    out.innerHTML = `<div class="resultsTitle between"><div><h1>推荐方案</h1><span>共 <b>${num(matched())}</b> 个小区符合条件</span></div>
        ${btn('funnel', icon('layers', 16) + '筛选过程 ' + icon('right', 14), 'subtle')}</div>
        ${r.status === 'PARTIAL_ROUTING' ? '<p class="warn">部分路线计算失败，以下只比较已算出的方案。</p>' : ''}
        ${b.price_mode === 'area_only' ? '<p class="warn">仅查看无挂牌区域。所有价格均为周边估算，不代表小区内有房可租。</p>' : ''}
        ${b.price_mode === 'community_mean' ? '<p class="hint">' + (b.rental_type === 'shared' ? '合租按间' : '整租按套') + '计算小区挂牌均价，不分户型。' + num(r.demo_coverage.available_cells) + ' 个小区有样本，' + num(r.demo_coverage.eligible_cells) + ' 个达到 ' + b.min_samples + ' 条门槛。' + (b.min_samples === 1 ? '只有一条时显示该条价格，请谨慎参考。' : '点击月租查看价格区间。') + '</p>' : ''}
        <div id="choices"></div>
        <section class="panel stage"><div id="map"><div class="spin"></div></div><aside id="detail"></aside></section>
        ${b.moving ? '<section id="gain" class="panel lower"></section>' : ''}
        ${curve(r)}
        <section class="panel lower" id="moreHomes"></section>`;
    if (first) {
      select(first);
      drawList();
    }
  }
  if (b.price_mode === 'community_mean') {
    const entry =
      '<div class="between hint lookup-entry"><div class="lookup-state"><span id="priceState" role="status">已读取本机均价库。提交后只补查通勤范围内缺价的小区。</span>' +
      btn('stopPrices', '停止补查', 'subtle', 'id="stopPrices" hidden') +
      '</div>' +
      btn('commutePrices', '查看均价明细 ' + icon('right', 14), 'plain') +
      '</div>';
    const line = out.querySelector('.resultsTitle + .hint');
    if (line) line.insertAdjacentHTML('afterend', entry);
    else out.insertAdjacentHTML('afterbegin', entry);
  }
}

async function run(scroll = true, history = true) {
  stopPrices();
  if (!form.reportValidity()) return;
  close();
  const id = ++requestId;
  form.inert = true;
  $('#run').disabled = true;
  note('正在计算地铁、步行和租金…');
  try {
    const b = await request(moving);
    if (id !== requestId) return;
    const r = await call('optimize', b, true);
    if (id !== requestId) return;
    clearResults();
    body = b;
    result = r;
    changed = false;
    $('#run').classList.remove('changed');
    out.classList.remove('old');
    const unique = (key) => [...new Set(body.workplaces.map((w) => w[key]))].join(' / ');
    note(
      (moving ? '已带入搬家条件 · ' : '') +
        unique('commuting_days_per_month') +
        ' 天/月 · 时间价值 ' +
        unique('time_value_yuan_per_hour') +
        ' 元/小时',
    );
    if (history) {
      try {
        remember(body);
      } catch {
        toast('浏览器存储不可用，本次查询未保存。');
      }
    }
    await drawRecommendations(b, r);
    if (
      history &&
      body === b &&
      b.price_mode === 'community_mean' &&
      ['OK', 'INSUFFICIENT_DATA', 'NO_FEASIBLE'].includes(r.status)
    ) {
      cancelPrices = startPriceSearch(b, {
        report: reportPrices,
        refresh: refreshPrices,
        count: matched,
        busy: reading,
      });
    }
    if (scroll && innerWidth <= 900) out.scrollIntoView({ behavior: 'smooth', block: 'start' });
    else if (scroll) window.scrollTo({ top: 0, behavior: 'smooth' });
  } catch (e) {
    if (id !== requestId && result == null) return;
    note(e.message, true);
    error(e);
    if (!result)
      out.innerHTML = `<div class="panel empty">${esc(e.message)}${btn('reset', '重试示例', 'outline')}</div>`;
  } finally {
    if (id === requestId || result) {
      $('#run').disabled = false;
      form.inert = false;
    }
  }
}
const params = (b, h) => ({
  city: b.city,
  release_id: b.release_id,
  price_type: b.price_type,
  rental_type: b.rental_type,
  min_samples: b.min_samples,
  price_mode: b.price_mode,
  ...(b === body &&
    b.price_mode === 'community_mean' &&
    result?.metadata?.rent_version && { rent_version: result.metadata.rent_version }),
  ...(h && { layout: h.layout }),
});
async function heatmap(b) {
  return call('cities/' + b.city + '/heatmap', { ...params(b), room_type: b.layout });
}
async function fetchRoutes(s, b) {
  return Promise.all(
    s.commute_by_workplace.map((t, i) =>
      call(
        'routes/metro',
        {
          city: b.city,
          release_id: b.release_id,
          community_id: s.community.id,
          route_id: t.route_id,
          workplace: b.workplaces[i],
          max_home_walk_minutes: b.max_home_walk_minutes,
        },
        true,
      ),
    ),
  );
}
function renderSide() {
  $('#detail').innerHTML = details(selected, result, body, routes, favorite());
  if ($('#gain')) $('#gain').innerHTML = movingSummary(selected, body, result.baseline);
}
function opts(net, heat) {
  const pin = (h) => ({ id: h.id, name: h.name, rent_median: rentOf(h), ...h.point });
  const source = [...winners(result).map((t) => t.s), ...result.pareto.items];
  return {
    works: body.workplaces,
    home: pin(active()),
    homes: [...new Set(source.map(houseId))].map((id) => pin(getRow(id).community)),
    net,
    routes,
    cells: new Set(result.feasible_h3_cells),
    select: (id) => {
      close();
      select(getRow(id));
    },
    inspect: (r) => toast(r.name + '站'),
    heat,
    expand: () => act('expand'),
  };
}
function select(s, jump = false) {
  if (!s) return;
  const id = ++selectionId;
  routes = [];
  selected = s;
  $('#choices').innerHTML = cards(result, houseId(s));
  renderSide();
  if (jump) $('#choices').scrollIntoView({ behavior: 'smooth', block: 'start' });
  if ($('#rows')) drawRows();
  const heat = heatmapCached(body);
  Promise.all([loadNet(), fetchRoutes(s, body)])
    .then(([net, rs]) => {
      if (id !== selectionId) return;
      routes = rs;
      renderSide();
      map?.destroy();
      map = new CityMap($('#map'), opts(net));
      heat.then((data) => {
        if (id === selectionId && map) {
          map.o.heat = data;
          map.paint();
        }
      });
    })
    .catch(error);
}
let currentHeat;
function heatmapCached(b) {
  if (currentHeat?.b !== b)
    currentHeat = {
      b,
      p: heatmap(b).catch((e) => {
        error(e);
        return null;
      }),
    };
  return currentHeat.p;
}
async function getAll() {
  if (allRows) return allRows;
  const b = body;
  const list = await api(pinned('/preview/candidates'), b, true);
  if (body !== b || list.length !== matched()) throw Error('结果发生变化，请重新计算。');
  allRows = list;
  return list;
}
function drawList() {
  $('#moreHomes').innerHTML =
    `<div class="between listhead"><h2>${expanded ? '全部可选小区' : '更多备选小区'}</h2><div>
    ${btn('all', expanded ? '只看推荐' : '全部 ' + num(matched()) + ' 个小区', 'plain')}
    ${btn('compare', icon('compare', 16) + '对比 <span id="checkedCount"></span>', 'outline')}</div></div>
    <div class="between listtools"><input id="filterName" placeholder="按小区或行政区搜索" value="${esc(query)}" aria-label="本列表筛选"><select aria-label="排序" id="sort">
    <option value="cost">综合成本最低</option><option value="rent">租金最低</option><option value="time">通勤最短</option>${body.mode_type === 'couple' ? '<option value="gap">双方最均衡</option>' : ''}<option value="n">样本数最多</option></select></div>
    <div id="rows"></div>
    <small>${expanded ? '当前为所有通过本次筛选的小区，按小区去重。' : '包含各项最优方案及最多 20 个兼顾月现金支出、单程时间' + (body.mode_type === 'couple' ? '和双方时间差' : '') + '的备选，已合并同一小区。'} 加入对比最多 4 个。</small>`;
  $('#sort').value = sort;
  $('#sort').onchange = (e) => {
    sort = e.target.value;
    page = 0;
    drawRows();
  };
  $('#filterName').oninput = (e) => {
    query = e.target.value;
    page = 0;
    drawRows();
  };
  drawRows();
}
function drawRows() {
  const key = (s) =>
    ({
      cost: s.generalized_monthly_cost ?? Infinity,
      rent: rentOf(s.community),
      time: s.total_commute_minutes,
      gap: s.commute_gap_minutes,
      n: -s.community.independent_sample_count,
    })[sort];
  const list = (expanded ? allRows : rows)
    .filter((s) => (s.community.district + s.community.name).includes(query.trim()))
    .sort((a, b) => key(a) - key(b) || a.total_commute_minutes - b.total_commute_minutes);
  const limit = 10,
    pages = Math.ceil(list.length / limit);
  page = Math.max(0, Math.min(page, pages - 1));
  $('#checkedCount').textContent = '(' + checked.size + ')';
  $('#rows').innerHTML =
    `<div class="scroll"><table><thead><tr><th>对比</th><th>小区</th><th>月租</th>${body.workplaces.map((w) => '<th>单程 ' + w.workplace_id + '</th>').join('')}<th>月综合成本</th><th>样本</th></tr></thead><tbody>
  ${list
    .slice(page * limit, page * limit + limit)
    .map((s) => {
      const h = s.community;
      return `<tr class="${h.id === active().id ? 'current' : ''}"><td><input type="checkbox" aria-label="对比 ${esc(h.name)}" data-check="${esc(h.id)}" ${checked.has(h.id) ? 'checked' : ''}></td>
    <td>${btn('row', esc(h.name), 'plain', `data-id="${esc(h.id)}"`)}<small>${esc(h.district)} · ${unit(h)}</small></td><td>${yen(rentOf(h))}<small>${method(h)}</small></td>
    ${s.commute_by_workplace.map((t) => '<td>' + time(t.one_way_minutes) + '</td>').join('')}<td>${yen(s.generalized_monthly_cost)}</td><td>${h.independent_sample_count} 条</td></tr>`;
    })
    .join('')}</tbody></table></div>
  <div class="between pager"><small>本列表共 ${num(list.length)} 个</small>
    ${pages > 1 ? `<div>${btn('prev', '上一页', 'subtle', page === 0 ? 'disabled' : '')} ${page + 1} / ${pages} ${btn('next', '下一页', 'subtle', page + 1 >= pages ? 'disabled' : '')}</div>` : ''}</div>`;
}
function presetChange(x) {
  const id = {
    budget: '#budget',
    person_time: '#limit' + x.workplace_id,
    total_time: '#total',
    home_walk: '#walk',
  }[x.field];
  $(id).value = Math.ceil(x.new_value);
  if (id === '#limitA' && +settings.wider <= +$(id).value) settings.wider = '';
  $(id).dispatchEvent(new Event('input'));
}
function choosePoint(key) {
  const n = modal('选择工作地 ' + key, pickerHtml(), true);
  loadNet()
    .then((net) => {
      if (n !== dialogId) return;
      overlay = picker({
        net,
        key,
        city: city(),
        version: catalog.release_id,
        limit: +$('#limit' + key).value,
        works: activeKeys()
          .filter((id) => picked[id])
          .map((id) => ({ ...picked[id].point, name: picked[id].name, workplace_id: id })),
        save(item) {
          setPlace(key, item);
          dirty();
          close();
        },
      });
    })
    .catch(error);
}
async function analyze(r, b) {
  const el = $('#reachResult');
  if (!el) return;
  try {
    const d = await api(pinned('/preview/explain', r), b, true);
    if (!el.isConnected || result !== r) return;
    el.innerHTML = breakdown(r, b, d);
    el.querySelector('[data-act=reach]')?.addEventListener('click', () => {
      if (changed) return toast('条件已修改，请先重新计算。');
      const s = d.suggestion;
      for (const w of b.workplaces) {
        const value = s.limits[w.workplace_id];
        if (value > w.max_commute_minutes)
          presetChange({ field: 'person_time', workplace_id: w.workplace_id, new_value: value });
      }
      if (s.total != null && s.total > b.max_total_commute_minutes)
        presetChange({ field: 'total_time', new_value: s.total });
      run();
    });
  } catch {
    el.textContent = '暂时无法分解通勤时间，请稍后重新计算。';
  }
}
async function showHeat() {
  const b = {
    city: city(),
    release_id: catalog.release_id,
    layout: $('#layout').value,
    rental_type: $('#rental').value,
    price_type: 'listing',
    price_mode: settings.mode,
    min_samples: settings.mode === 'area_only' ? 0 : settings.floor,
  };
  const n = modal(
    cityName() + '租金地图',
    `<div class="heatfilters"><select id="heatRental" aria-label="租金地图租赁方式">${$('#rental').innerHTML}</select><select id="heatLayout" aria-label="租金地图户型"></select><select id="heatMode" aria-label="租金地图统计方式">${config().price_modes.includes('community_mean') ? '<option value="community_mean">小区均价</option>' : ''}<option value="hybrid">智能估价</option><option value="observed">挂牌中位数</option><option value="area_only">无样本参考</option></select><select id="heatFloor" aria-label="租金地图挂牌数"><option value="1">至少 1 条</option><option value="3">至少 3 条</option><option value="6">至少 6 条</option></select></div><div class="large" id="large"></div><p id="heatText" class="hint"></p><small>点击色块或站点查租金。分级按当前图层五等分，灰色无数据。地图独立统计全市同口径价格，不受本次预算和通勤限制。无样本参考仅代表周边估价。</small>`,
    true,
  );
  $('#heatRental').value = b.rental_type;
  $('#heatMode').value = b.price_mode;
  $('#heatFloor').value = b.min_samples || 1;
  let seq = 0;
  function updateLayout() {
    const shared = $('#heatRental').value === 'shared';
    const average = $('#heatMode').value === 'community_mean';
    $('#heatLayout').disabled = average || shared;
    $('#heatLayout').innerHTML = (average || shared ? ['any'] : ['any', ...config().open_layouts])
      .map((l) => `<option value="${l}">${average ? '全部户型' : shared ? '单间' : room(l)}</option>`)
      .join('');
  }
  updateLayout();
  $('#heatLayout').value = b.layout;
  async function redraw() {
    const token = ++seq;
    b.rental_type = $('#heatRental').value;
    b.layout = $('#heatLayout').value;
    b.price_mode = $('#heatMode').value;
    $('#heatFloor').disabled = b.price_mode === 'area_only';
    b.min_samples = b.price_mode === 'area_only' ? 0 : +$('#heatFloor').value;
    const prev = overlay?.layer;
    overlay?.destroy();
    overlay = null;
    $('#large').innerHTML = busy;
    const [net, h] = await Promise.all([loadNet(), heatmap(b)]);
    if (n !== dialogId || seq !== token) return;
    const info = (row) => {
      $('#heatText').textContent = row
        ? (row.station_name ? row.station_name + '站周边' : '当前网格') +
          ' · ' +
          (b.price_mode === 'community_mean' ? '小区均价的中位数 ' : '') +
          yen(row.rent_median, 2) +
          '/月 · ' +
          row.community_count +
          ' 个小区 · ' +
          row.independent_sample_count +
          ' 条本地挂牌'
        : stamp(b.price_mode) +
          ' · ' +
          h.coarse_heatmap.length +
          ' 个网格 · ' +
          h.station_heatmap.length +
          ' 个站点 · 分界值 ' +
          (overlay?.ticks?.map((x) => yen(x)).join(' / ') || '暂无');
    };
    overlay = new CityMap($('#large'), { net, works: [], heat: h, isHeat: true, inspect: info });
    if (prev === 'stations') $('#large [data-map=stations]').click();
    $('#large').onclick = () => {
      if (overlay) info();
    };
    $('#large canvas').addEventListener('click', (e) => e.stopPropagation());
    info();
  }
  $$('.heatfilters select').forEach(
    (x) =>
      (x.onchange = () => {
        if (x.id === 'heatRental' || x.id === 'heatMode') updateLayout();
        redraw().catch(error);
      }),
  );
  await redraw();
}
async function openDetail(action, index) {
  const s = selected,
    h = s.community,
    b = body;
  const n = modal(
    { share: '匿名分享图', detail: '小区与通勤详情', rent: '租金与样本依据', route: '通勤路线' }[action],
    busy,
  );
  const need = action !== 'route';
  const [home, ref, rs] = await Promise.all([
    need ? call('communities/' + encodeURIComponent(h.id), params(b, h)) : null,
    need && b.price_mode !== 'community_mean'
      ? api('/preview/reference', { ...b, layout: h.layout }, true)
      : null,
    action === 'detail' || action === 'route' ? (routes.length ? routes : fetchRoutes(s, b)) : [],
  ]);
  if (n !== dialogId) return;
  if (action === 'share') {
    const canvas = poster(s, b, result.metadata, ref);
    $('#inside').innerHTML =
      `<p>分享图隐藏了小区、精确地点和坐标。仅在本机生成。</p>${btn('download', '下载图片', 'primary full')}`;
    $('#inside').prepend(canvas);
    $('[data-act=download]').onclick = () => {
      const a = document.createElement('a');
      a.download = '住哪划算-方案.png';
      a.href = canvas.toDataURL();
      a.click();
    };
    return;
  }
  $('#inside').innerHTML =
    (need ? rentInfo(home, ref) : '') +
    rs.map((r, i) => (action === 'route' && i !== +index ? '' : itinerary(r, b.workplaces[i]))).join('') +
    (action === 'detail' ? costs(s, b) + (b.moving ? movingSummary(s, b, result.baseline) : '') : '');
}
async function help() {
  const n = modal('数据与计算说明', busy);
  const [d, points] = await Promise.all([
    call('data/status', { city: city(), release_id: catalog.release_id }),
    landmarks(city(), catalog.release_id),
  ]);
  if (n !== dialogId) return;
  const t = d.traffic[city()],
    units = d.rent_units;
  $('#inside').innerHTML = `<h3>${cityName()} · 本地研究样本</h3>
    ${t.mean_stats ? metric('原始均价库小区', num(t.mean_stats.communities) + ' 个') + metric('原始均价库去重样本', num(t.mean_stats.samples) + ' 条') : ''}
    ${metric('历史分户型库小区', num(t.communities) + ' 个')}${metric('另有无样本参考', num(t.area_references) + ' 个')}
    ${metric('历史分户型去重样本', num(units.reduce((sum, u) => sum + u.quality.independent_sample_count, 0)) + ' 条')}
    ${metric('原有地点库', num(t.places) + ' 个')}${metric('离线地标索引', num(points.length) + ' 条')}
    <p>两个地点库有交集，不能直接相加。地图选点显示附近地标或道路，只用于辨认位置。未改选时保留原始坐标。校园或园区建议选常用入口。</p>
    <p>观测截至 ${stamp()}。仅覆盖部分公开挂牌，无法确认当前是否在租。标注“估”的价格来自近邻校正或区域参考。样本数不足 6 条请谨慎核对。</p>
    <h3>筛选和排序</h3><p>按同一版本计算，先满足预算、住宅步行到站及每人单程上限，再分别找月租最低、单程时间之和最小、两人时间差最小、综合成本最低的方案。同一小区可同时胜出。双人模式代表两个工作地点，合租价格只对应一间。</p>
    <p>月综合成本 = 月租 + 每人往返地铁费 + 时间折价。所有路线依据静态路网，等车、票价及两端步行均为估算。接驳虚线仅为示意。路线策略不含公交和驾车。</p>
    <h3>隐私与来源</h3><p>提交小区均价方案后，本机后端会自动补查通勤范围内缺价小区。只向对应平台提交区县和公开小区名，不发送工作地点。均价库定期更新，7 天内已查空的来源也会跳过。可随时停止补查。默认不保存精确查询。收藏和开启历史后，会在此浏览器保存相应查询参数，可在“我的收藏”中清除。分享图只保留汇总值。</p>
    <small>© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">OpenStreetMap contributors</a> · ODbL 1.0<br>版本 ${esc(d.release_id)} · <a href="/openapi.json" target="_blank">接口契约</a></small>`;
}

async function act(action, d = {}) {
  if (action === 'close') return close();
  if (['confirmPick', 'original', 'reach'].includes(action)) return;
  if (action === 'home') {
    close();
    window.scrollTo({ top: 0, behavior: 'smooth' });
    return;
  }
  if (action === 'reset') return reset();
  if (action === 'help') return help();
  if (action === 'heat') return showHeat();
  if (action === 'pick') return choosePoint(d.key);
  if (action === 'clear') {
    setPlace(d.key, null);
    $('#name' + d.key).focus();
    dirty();
    return;
  }
  if (action === 'advanced') {
    modal('更多设置', advanced());
    initAdvanced(() => {
      close();
      dirty();
      run();
    });
    return;
  }
  if (action === 'move') {
    modal('搬家测算', movingForm(moving, selected, body, result?.baseline));
    wireMove(moving, (x) => {
      moving = x;
      close();
      dirty();
      run().then(() => $('#gain')?.scrollIntoView({ block: 'center', behavior: 'smooth' }));
    });
    return;
  }
  if (action === 'dropMove') {
    moving = null;
    dirty();
    close();
    return run();
  }
  if (action === 'history') {
    modal('我的收藏与历史', renderHistory(catalog));
    $('#remember').onchange = (e) => storage('enabled', e.target.checked);
    return;
  }
  if (action === 'remove') {
    storage(
      d.group,
      storage(d.group).filter((x, i) => i !== +d.i),
    );
    if (selected) renderSide();
    return act('history');
  }
  if (action === 'purge') {
    if (confirm('清空本机收藏和查询记录，并停止记录历史？')) {
      storage('favorites', []);
      storage('history', []);
      storage('enabled', false);
      if (selected) renderSide();
      return act('history');
    }
    return;
  }
  if (action === 'restore') {
    const { body: b, id } = storage(d.group)[+d.i];
    return reset(b, id);
  }
  if (action === 'relax') {
    if (changed) return toast('条件已修改，请先重新计算。');
    result.diagnostics.alternatives[d.index].changes.forEach(presetChange);
    return run();
  }
  if (action === 'threshold') {
    if (changed) return toast('条件已修改，请先重新计算。');
    presetChange({ workplace_id: 'A', field: 'person_time', new_value: +d.value });
    return run(false);
  }
  if (!selected) return toast('请先计算一组有可选小区的方案。');
  if (action === 'compare') {
    const data = [...checked].map(getRow).filter(Boolean);
    if (data.length < 2) {
      $('#moreHomes').scrollIntoView({ behavior: 'smooth' });
      return toast('请在列表中勾选 2–4 个小区。');
    }
    modal('方案对比 · ' + data.length + ' 个小区', compare(data, body), true);
    return;
  }
  if (action === 'editCompare') {
    close();
    $('#moreHomes').scrollIntoView({ behavior: 'smooth' });
    return;
  }
  if (action === 'save') {
    if (!favorite() && !confirm('将本次工作地与筛选条件一同收藏到当前浏览器？可随时在“我的收藏”删除。')) return;
    toast(saveFavorite(selected, body) ? '已收藏到本机' : '已取消收藏');
    renderSide();
    return;
  }
  if (action === 'select' || action === 'row') {
    close();
    return select(getRow(d.id), action === 'row');
  }
  if (action === 'expand') {
    const n = modal(
      '通勤路线与备选小区',
      '<div class="large" id="large"></div><p>点击其他小区可切换方案。实线为地铁站点连线，虚线为步行示意。</p>',
      true,
    );
    const [net, h] = await Promise.all([loadNet(), heatmapCached(body)]);
    if (n !== dialogId) return;
    overlay = new CityMap($('#large'), { ...opts(net), expand: null });
    overlay.o.heat = h;
    return;
  }
  if (action === 'all') {
    if (!expanded) await getAll();
    expanded = !expanded;
    query = '';
    page = 0;
    drawList();
    return;
  }
  if (action === 'prev' || action === 'next') {
    page += action === 'prev' ? -1 : 1;
    drawRows();
    $('#moreHomes').scrollIntoView({ block: 'start' });
    return;
  }
  if (action === 'stopPrices') return stopPrices();
  if (action === 'commutePrices') {
    if (changed) return toast('请先计算更新后的通勤条件。');
    modal('通勤范围内的小区均价', '<div id="scopeRows">' + busy + '</div>', true);
    return commutePrices($('#scopeRows'), body, pinned('/preview/commute-prices'));
  }
  if (action === 'funnel') {
    modal(
      '样本与条件',
      funnel(result, body) + '<div id="reachResult" aria-live="polite">正在分别核算通勤时间…</div>',
    );
    analyze(result, body);
    return;
  }
  if (action === 'cost') {
    modal('成本构成', costs(selected, body));
    return;
  }
  if (['rent', 'detail', 'route', 'share'].includes(action)) await openDetail(action, d.index);
}
form.onsubmit = (e) => {
  e.preventDefault();
  run();
};
form.oninput = dirty;
$('#cap').onchange = () => setMode('couple');
$('#city').onchange = () => reset();
$('#rental').onchange = () => layouts();
document.addEventListener('click', (e) => {
  const mode = e.target.closest('[data-mode]')?.dataset.mode;
  if (mode) {
    if ($('#mode .on').dataset.mode !== mode) {
      setMode(mode);
      dirty();
    }
    return;
  }
  const target = e.target.closest('[data-act]');
  if (target) act(target.dataset.act, target.dataset).catch(error);
});
document.onchange = (e) => {
  const el = e.target,
    id = el.dataset.check;
  if (!id) return;
  if (el.checked && checked.size === 4) {
    el.checked = false;
    toast('最多对比 4 个，请先取消一项。');
    return;
  }
  if (el.checked) checked.add(id);
  else checked.delete(id);
  $('#checkedCount').textContent = '(' + checked.size + ')';
};
async function start() {
  form.inert = true;
  try {
    catalog = await call('cities');
    setup(catalog);
    await reset();
  } catch {
    out.innerHTML =
      '<div class="empty panel">本地服务未就绪，请在项目中启动 web_demo，再刷新页面。<button onclick="location.reload()" class="outline">重新连接</button></div>';
  } finally {
    form.inert = false;
  }
}
start();
