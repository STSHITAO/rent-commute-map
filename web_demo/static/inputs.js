import { landmarks, searchPlaces } from './places.js';
import { icon } from './icons.js';
import { esc, num, room, badge, btn } from './views.js';
export const $ = (s) => document.querySelector(s);
export const $$ = (s) => [...document.querySelectorAll(s)];
export const input = (id, label, val = '', props = '') =>
  `<label>${label}<input type="number" min="0" step="${id.startsWith('days') || id === 'months' ? '1' : 'any'}" id="${id}" value="${esc(val)}" ${props}></label>`;
const presets = {
  nanjing: { names: ['新街口', '元通'], limit: 45, total: 75, budget: 3500 },
  shanghai: { names: ['漕河泾开发区', '陆家嘴'], limit: 55, total: 95, budget: 6900 },
};
export async function api(url, data, post = false) {
  const response = await fetch(
    url + (post || !data ? '' : '?' + new URLSearchParams(data)),
    post ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : {},
  );
  const r = await response.json();
  if (!response.ok) {
    if (response.status === 409) throw Error('数据版本已变化，请刷新页面再试。');
    if (r.reason_code === 'MOVING_BASELINE_REQUIRED')
      throw Error('请先补齐现住地的实际通勤时长或关闭搬家时间限制。');
    if (response.status === 422) throw Error('请检查输入的时间、金额及通勤天数。');
    throw Error('本地服务暂时无法计算，请检查服务或重试。');
  }
  return r;
}
export const call = (path, query, post = false) => api('/api/v1/' + path, query, post);
const kinds = {
  residential: '小区',
  metro_station: '地铁站',
  university: '高校',
  college: '学院',
  commercial: '商圈',
  office: '办公区',
  campus: '校区',
  company: '企业',
  hospital: '医院',
  school: '学校',
  employer: '就业中心',
  employment: '就业中心',
};
export const picked = {};
export const activeKeys = () => ($('#mode .on').dataset.mode === 'single' ? ['A'] : ['A', 'B']);
let serial = 0,
  release,
  catalog;
export const city = () => $('#city').value;
export const config = () => catalog?.cities.find((c) => c.city === city());
export async function lookup(q) {
  const [original, extras] = await Promise.all([
    call('places/search', { city: city(), q, release_id: release, limit: 10 }),
    landmarks(city(), release),
  ]);
  return { ...original, items: searchPlaces(original.items, extras, q) };
}
export function field(id, limit) {
  return `<div id="work${id}" class="work"><div class="between"><label for="name${id}">${badge(id)}工作地点</label>
  ${btn('pick', icon('cross', 14) + '地图选点', 'plain', `data-key="${id}"`)}</div>
  <div class="placebox">${icon('pin', 17)}<input role="combobox" aria-autocomplete="list" aria-controls="list${id}" aria-expanded="false" id="name${id}" maxlength="128" autocomplete="off" placeholder="搜索公司、高校、小区或地铁站">
  ${btn('clear', icon('close', 15), 'subtle', `data-key="${id}" aria-label="清空地点 ${id}"`)}<div role="listbox" id="list${id}" class="matches" hidden></div></div>
  <div class="timeinput"><span>单程上限</span><input type="range" min="5" max="90" step="5" value="${limit}" id="range${id}" aria-label="通勤滑块 ${id}"><label class="unit short"><input type="number" step="any" min="0" id="limit${id}" required aria-label="单程上限 ${id}" value="${limit}"><span>分钟</span></label></div></div>`;
}
function fillRange(range) {
  const v = ((+range.value - range.min) / (range.max - range.min)) * 100;
  range.style.setProperty('--pc', v + '%');
}
function syncRange(range, edit) {
  const copy = () => {
    range.value = edit.value;
    fillRange(range);
  };
  range.oninput = () => {
    edit.value = range.value;
    fillRange(range);
  };
  edit.oninput = copy;
  copy();
}
export function setPlace(id, item) {
  picked[id] = item;
  $('#name' + id).value = item?.name || '';
  $('#name' + id).title = item?.name || '';
  closeList(id);
}
function closeList(id) {
  $('#list' + id).hidden = true;
  $('#name' + id).setAttribute('aria-expanded', 'false');
}
export function bindSearch(id, choose, dirty) {
  const edit = $('#name' + id),
    list = $('#list' + id);
  let timer,
    idx = -1,
    results = [],
    seq = 0;
  function render() {
    list.innerHTML = results.length
      ? results
          .map(
            (p, i) =>
              `<button type="button" role="option" aria-selected="${i === idx}" data-item="${i}"><b>${esc(p.name)}</b><small>${esc(p.district)} ${esc(kinds[p.type] || (/^[\u4e00-\u9fff]+$/.test(p.type) ? p.type : '地点'))} · ${p.point.lat.toFixed(4)}, ${p.point.lng.toFixed(4)}</small></button>`,
          )
          .join('')
      : '<p>未找到地点，试试地铁站名或地图选点。</p>';
    list.hidden = false;
    edit.setAttribute('aria-expanded', 'true');
    list.children[idx]?.scrollIntoView({ block: 'nearest' });
  }
  edit.oninput = () => {
    picked[id] = null;
    edit.title = '';
    dirty?.();
    clearTimeout(timer);
    const term = edit.value.trim(),
      n = ++seq;
    idx = -1;
    results = [];
    closeList(id);
    if (!term) return;
    timer = setTimeout(async () => {
      try {
        const r = await lookup(term);
        if (n !== seq || document.activeElement !== edit) return;
        results = r.items;
        render();
      } catch {
        if (edit.isConnected) {
          list.hidden = false;
          list.textContent = '地点搜索失败，请重试。';
        }
      }
    }, 210);
  };
  edit.onfocus = () => {
    edit.select();
    if (!picked[id] && edit.value) edit.oninput();
  };
  edit.onblur = () => closeList(id);
  const take = (i) => {
    if (results[i]) {
      setPlace(id, results[i]);
      choose?.();
    }
  };
  list.onmousedown = (e) => e.preventDefault();
  list.onpointerdown = (e) => {
    if (e.pointerType === 'touch') e.preventDefault();
  };
  list.onclick = (e) => take(e.target.closest('[data-item]')?.dataset.item);
  edit.onkeydown = (e) => {
    if (e.key === 'Escape') {
      closeList(id);
      return;
    }
    if (e.key === 'Enter' && !list.hidden) {
      e.preventDefault();
      take(Math.max(idx, 0));
      return;
    }
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && results.length) {
      e.preventDefault();
      idx = (idx + (e.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length;
      render();
    }
  };
}
export function setMode(mode) {
  const single = mode === 'single';
  $$('[data-mode]').forEach((x) => {
    x.classList.toggle('on', mode === x.dataset.mode);
    x.setAttribute('aria-pressed', mode === x.dataset.mode);
  });
  $('#workB').hidden = single;
  $('#limitB').disabled = single;
  $('.total').hidden = single;
  $('#total').disabled = single || !$('#cap').checked;
}
export function layouts(value) {
  const shared = $('#rental').value === 'shared';
  const average = settings.mode === 'community_mean';
  $('#layoutField').hidden = average;
  $('#meanField').hidden = !average;
  $('#averageFloor').value = settings.floor;
  $('#averageFloor').onchange = () => {
    settings.floor = +$('#averageFloor').value;
    summary();
  };
  const choices = config()
    .open_layouts.slice()
    .sort((a, b) => parseInt(a) - parseInt(b));
  $('#layout').innerHTML = average
    ? '<option value="any">小区均价</option>'
    : shared
      ? '<option value="any">单间</option>'
      : ['any', ...choices].map((l) => `<option value="${l}">${room(l)}</option>`).join('');
  $('#layout').disabled = average || shared;
  if (!average && !shared && choices.includes(value)) $('#layout').value = value;
}
export function setup(c) {
  catalog = c;
  release = c.release_id;
  $('#city').innerHTML = c.cities
    .map((item) => `<option value="${esc(item.city)}">${esc(item.display_name.replace(/市$/, ''))}</option>`)
    .join('');
}
export let settings;
export function summary() {
  $('#advSummary').textContent =
    { community_mean: '小区均价', hybrid: '智能估价', observed: '纯挂牌', area_only: '无样本参考' }[
      settings.mode
    ] + (settings.mode === 'area_only' ? '' : ' · ≥' + settings.floor + '条');
}
export async function initialize(dirty, saved = null) {
  const n = ++serial;
  if (saved) $('#city').value = saved.city;
  const p = presets[city()] || { names: [], limit: 45, total: 75, budget: 3500 };
  settings = {
    mode: saved?.price_mode || (config().price_modes.includes('community_mean') ? 'community_mean' : 'hybrid'),
    floor: saved?.min_samples || (!saved && config().price_modes.includes('community_mean') ? 3 : 1),
    days: [22, 22],
    value: [30, 30],
    wider: saved?.hypothetical_curve_limit_minutes || '',
  };
  $('#works').innerHTML = field('A', p.limit) + field('B', p.limit);
  $('#cap').checked = saved ? saved.max_total_commute_minutes != null : true;
  $('#total').value = saved?.max_total_commute_minutes ?? p.total;
  setMode(saved?.mode_type || 'couple');
  $('#rental').value = saved?.rental_type || 'entire';
  layouts(saved?.layout);
  $('#walk').value = saved?.max_home_walk_minutes ?? 15;
  $('#budget').value = saved?.max_monthly_rent ?? p.budget;
  $('#budgetRange').max = Math.max(p.budget * 2, 8500);
  $('#budgetMax').textContent = '¥' + num(+$('#budgetRange').max);
  syncRange($('#budgetRange'), $('#budget'));
  summary();
  await Promise.all(
    ['A', 'B'].map(async (id, i) => {
      const w = saved?.workplaces[i];
      settings.days[i] = w?.commuting_days_per_month ?? 22;
      settings.value[i] = w?.time_value_yuan_per_hour ?? 30;
      $('#limit' + id).value = w?.max_commute_minutes ?? p.limit;
      syncRange($('#range' + id), $('#limit' + id));
      bindSearch(id, dirty);
      picked[id] = null;
      const item = w
        ? { name: w.name, point: { lat: w.lat, lng: w.lng } }
        : p.names[i]
          ? (await lookup(p.names[i])).items[0]
          : null;
      if (n === serial && !$('#name' + id).value) setPlace(id, item);
    }),
  );
  return n === serial;
}
export async function request(moving) {
  const single = activeKeys().length === 1;
  const workplaces = [];
  for (const [i, id] of activeKeys().entries()) {
    let p = picked[id];
    if (!p) {
      const q = $('#name' + id).value.trim();
      const hits = q ? (await lookup(q)).items.filter((x) => x.name === q) : [];
      if (hits.length !== 1) {
        $('#name' + id).focus();
        throw Error('请从搜索结果选择工作地 ' + id + '，或在地图上选点。');
      }
      p = hits[0];
      setPlace(id, p);
    }
    workplaces.push({
      workplace_id: id,
      name: p.name,
      lat: p.point.lat,
      lng: p.point.lng,
      coord_type: 'wgs84',
      max_commute_minutes: +$('#limit' + id).value,
      commuting_days_per_month: settings.days[i],
      time_value_yuan_per_hour: settings.value[i],
    });
  }
  const body = {
    city: city(),
    release_id: release,
    mode_type: single ? 'single' : 'couple',
    workplaces,
    commute_mode: 'metro',
    max_monthly_rent: +$('#budget').value,
    rental_type: $('#rental').value,
    layout: $('#layout').value,
    max_home_walk_minutes: +$('#walk').value,
    price_type: 'listing',
    price_mode: settings.mode,
    min_samples: settings.mode === 'area_only' ? 0 : settings.floor,
  };
  if (!single && $('#cap').checked) body.max_total_commute_minutes = +$('#total').value;
  if (single && settings.wider) {
    if (+settings.wider <= workplaces[0].max_commute_minutes)
      throw Error('更多设置中的假设时间上限需大于当前单程上限，或留空。');
    body.hypothetical_curve_limit_minutes = +settings.wider;
  }
  if (moving) {
    body.moving = {
      ...moving,
      current_actual_commutes: moving.current_actual_commutes.filter((x) =>
        activeKeys().includes(x.workplace_id),
      ),
    };
    if (single) body.moving.no_increase_each_commute = false;
  }
  return body;
}
export function advanced() {
  const single = activeKeys().length === 1;
  return `<form id="advanced"><div class="pair"><label>租金依据<select id="priceMode">
    ${config().price_modes.includes('community_mean') ? '<option value="community_mean">小区挂牌均价</option>' : ''}<option value="hybrid">智能估价</option><option value="observed">只用挂牌中位数</option><option value="area_only">只看无样本区域参考</option></select></label>
    <label>最低挂牌样本数<select id="floor"><option value="1">至少 1 条</option><option value="3">至少 3 条</option><option value="6">至少 6 条</option></select></label></div>
    <p>小区均价汇总同一小区、同一租赁方式的去重挂牌，不分户型。智能估价会在近邻充足时校正只有 1–2 条挂牌的租金。无样本模式单独查询有近邻参考的小区，不代表有房可租。</p>
    ${activeKeys()
      .map(
        (id, i) =>
          `<div class="block"><h3>${badge(id)} ${esc(picked[id]?.name || '工作地')}</h3><div class="pair">${input('days' + id, '月通勤天数', settings.days[i], 'max="31" required')}${input('value' + id, '时间价值（元/小时）', settings.value[i], 'required')}</div></div>`,
      )
      .join('')}
    <p>示例按每人每小时 30 元折算，设为 0 即只比较现金成本。通勤按每天往返计算。</p>
    ${single ? input('wider', '假设可接受更长单程（分钟，可留空）', settings.wider, 'placeholder="只用于扩展时间与租金曲线"') : ''}
    <button class="primary full">应用设置并计算</button></form>`;
}
export function initAdvanced(submit) {
  $('#priceMode').value = settings.mode;
  $('#floor').value = settings.floor;
  $('#priceMode').onchange = () => ($('#floor').disabled = $('#priceMode').value === 'area_only');
  $('#priceMode').onchange();
  $('#advanced').onsubmit = (e) => {
    e.preventDefault();
    if ($('#wider')?.value && +$('#wider').value <= +$('#limitA').value) {
      $('#wider').setCustomValidity('请填写大于当前单程上限的时间');
      $('#wider').reportValidity();
      $('#wider').oninput = () => $('#wider').setCustomValidity('');
      return;
    }
    settings.mode = $('#priceMode').value;
    settings.floor = +$('#floor').value;
    layouts($('#layout').value);
    settings.wider = $('#wider')?.value || '';
    activeKeys().forEach((id, i) => {
      settings.days[i] = +$('#days' + id).value;
      settings.value[i] = +$('#value' + id).value;
    });
    summary();
    submit();
  };
}
