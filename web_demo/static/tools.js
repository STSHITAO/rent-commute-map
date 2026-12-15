import { rentOf, esc, btn, metric, yen, num, time, unit, method, houseId } from './views.js';
import { $, input, activeKeys, bindSearch, picked, setPlace } from './inputs.js';
const prefix = 'commute.web.v1.';
export function storage(k, v) {
  const key = prefix + k;
  if (v !== undefined) localStorage.setItem(key, JSON.stringify(v));
  try {
    return JSON.parse(localStorage.getItem(key)) ?? [];
  } catch {
    return [];
  }
}
export function remember(body) {
  if (storage('enabled') !== true) return;
  const b = { ...body };
  delete b.moving;
  const key = JSON.stringify(b);
  storage(
    'history',
    [{ body: b }, ...storage('history').filter((x) => JSON.stringify(x.body) !== key)].slice(0, 8),
  );
}
export function saveFavorite(s, b) {
  const h = s.community;
  const list = storage('favorites'),
    rest = list.filter(
      (x) =>
        !(
          x.id === h.id &&
          x.body.city === b.city &&
          x.layout === h.layout &&
          x.body.rental_type === b.rental_type
        ),
    );
  const saved = list.length === rest.length;
  const body = { ...b };
  delete body.moving;
  if (saved) rest.unshift({ id: h.id, name: h.name, layout: h.layout, body, rent: rentOf(h) });
  storage('favorites', rest.slice(0, 40));
  return saved;
}
export function renderHistory(catalog) {
  const group = (k) =>
    storage(k)
      .map((x, i) => {
        const label =
          (catalog.cities.find((c) => c.city === x.body.city)?.display_name || '') +
          ' · ' +
          x.body.workplaces.map((w) => w.name).join(' / ');
        const data = `data-group="${k}" data-i="${i}"`;
        return `<div class="between record"><div><strong>${esc(x.name || label)}</strong><small>${x.name ? esc(label) + ' · ' : ''}${yen(x.rent ?? x.body.max_monthly_rent)}${x.name ? '/月' : ' 预算'}</small></div><div>${btn('restore', '重算', 'plain', data)}${btn('remove', '删除', 'subtle', data)}</div></div>`;
      })
      .join('') || '<p>暂无记录</p>';
  return `<h3>已收藏方案</h3>${group('favorites')}<hr>
  <h3>最近查询</h3><label><input id="remember" type="checkbox" ${storage('enabled') === true ? 'checked' : ''}> 在本机保留最近 8 次查询</label>
  <p>收藏和历史包含工作地、预算和偏好，仅保存在本浏览器，不保存搬家资料。重算时使用当前数据版本，结果可能变化。</p>
  ${group('history')}${btn('purge', '清除本地收藏和历史', 'outline full')}`;
}
export function compare(list, b) {
  if (!list.length) return '<p>在备选小区列表中勾选最多 4 个小区，再回来对比。</p>';
  function row(title, fn, fmt = (x) => x, best = false) {
    const values = list.map(fn),
      min = Math.min(...values.filter((x) => typeof x === 'number' && x != null));
    return `<tr><th>${title}</th>${values.map((v, i) => `<td class="${best && v === min && list.length > 1 ? 'better' : ''}">${fmt(v, i)}</td>`).join('')}</tr>`;
  }
  return `<p>绿色表示该行数值最低。各方案使用相同的工作地、时间价值与筛选条件。</p><div class="scroll"><table class="matrix"><thead><tr><th>每月费用 / 单程时间</th>
  ${list.map((s) => `<th>${btn('row', esc(s.community.name), 'plain', `data-id="${esc(houseId(s))}"`)}<small>${esc(s.community.district)} · ${unit(s.community)}</small></th>`).join('')}</tr></thead><tbody>
  ${row('月租', (s) => rentOf(s.community), yen0, true)}
  ${row('租金依据', (s) => method(s.community) + ' · ' + s.community.independent_sample_count + ' 条')}
  ${row(
    '面积中位数',
    (s) => s.community.area_median,
    (x) => (x == null ? '—' : num(x, 1) + ' ㎡'),
  )}
  ${b.workplaces.map((w, i) => row('单程 ' + w.workplace_id, (s) => s.commute_by_workplace[i].one_way_minutes, time, true) + row('单程票价 ' + w.workplace_id, (s) => s.commute_by_workplace[i].one_way_fare, yen0, true)).join('')}
  ${b.workplaces.length === 2 ? row('双方单程合计', (s) => s.total_commute_minutes, time, true) + row('两人时间差', (s) => s.commute_gap_minutes, time, true) : ''}
  ${row('月交通费', (s) => (s.monthly_cash_cost == null ? null : s.monthly_cash_cost - rentOf(s.community)), yen0, true)}
  ${row('月现金支出', (s) => s.monthly_cash_cost, yen0, true)}
  ${row('时间折价', (s) => s.monthly_time_cost, yen0, true)}
  ${row('月综合成本', (s) => s.generalized_monthly_cost, yen0, true)}
  ${
    b.moving
      ? row('月现金净节省', (s) => s.comparison.monthly_cash_net_saving, yen0) +
        row(
          '回本周期',
          (s) => s.comparison.payback_months,
          (x) => (x == null ? '—' : num(x, 1) + ' 月'),
          true,
        )
      : ''
  }
  </tbody></table></div><p>点击小区名查看详情。在列表的对比列可更换组合。</p>${btn('editCompare', '选择其他小区', 'outline')}`;
}
function yen0(n) {
  return yen(n, 2);
}
const fields = {
  moving_fee: '搬家费',
  agency_fee: '中介费',
  early_termination_penalty: '提前解约金',
  overlap_extra_cost: '重叠租期成本',
  deposit_loss: '不可退押金',
  other_nonrefundable_loss: '其他损失',
  refundable_deposit: '可退押金（不计损失）',
};
export function movingForm(m, s, b, base) {
  const keys = activeKeys();
  const commute = (k) => m?.current_actual_commutes?.find((w) => w.workplace_id === k);
  return `${s && b.moving ? movingSummary(s, b, base) : ''}
  <form id="moving" autocomplete="off"><h3>现住房与通勤</h3>
  <div class="pair">${input('currentRent', '目前月租（元）', m?.current_monthly_rent, 'placeholder="可选"')}${input('months', '计划居住（月）', m?.expected_stay_months ?? 12, 'max="36" required')}</div>
  <label for="nameH">现住地附近站点或地标（可选）</label>
  <div class="placebox"><input id="nameH" value="${esc(m?.current_home?.name)}" placeholder="搜索地点，自动估算目前的交通费和时间" autocomplete="off" aria-label="现住地附近地标" maxlength="128"><div class="matches" hidden id="listH"></div></div>
  ${keys.map((k) => `<div class="pair">${input('oldTime' + k, k + ' 实际单程（分钟）', commute(k)?.one_way_minutes, 'placeholder="可选"')}${input('oldFare' + k, k + ' 实际月交通费（元）', commute(k)?.monthly_fare, 'placeholder="可选"')}</div>`).join('')}
  <p>实际数据优先于地标估算。月租及每人月交通费均有值时，才能计算月现金节省。缺项会单独提示。</p>
  <label><input type="checkbox" id="noTotal" ${m?.no_increase_total_commute ? 'checked' : ''}> 搬家后通勤总时长不增加</label>
  ${keys.length === 2 ? `<label><input id="noEach" type="checkbox" ${m?.no_increase_each_commute ? 'checked' : ''}> 每人通勤均不增加</label>` : ''}
  <hr><h3>一次性费用（元）</h3>
  <div class="pair">${Object.entries(fields)
    .map(([k, v]) =>
      input(
        k,
        v,
        m?.costs?.[k] ?? (k === 'moving_fee' || k === 'agency_fee' ? '' : 0),
        'placeholder="无费用请填 0"',
      ),
    )
    .join('')}</div>
  <p>可退押金不计入损失。只计算租金和交通现金开支，时间折价不计入回本。</p>
  <div class="actions">${btn('dropMove', '清除搬家条件', 'outline')}<button type="submit" class="primary">带入选址并测算</button></div><p id="moveError" class="danger"></p></form>`;
}
export function wireMove(m, save) {
  picked.H = m?.current_home ? { name: '已选现住地', point: m.current_home } : null;
  if (picked.H) setPlace('H', picked.H);
  bindSearch('H');
  $('#moving').onsubmit = async (e) => {
    e.preventDefault();
    try {
      save(await readMove());
    } catch (err) {
      $('#moveError').textContent = err.message;
    }
  };
}
export async function readMove() {
  const value = (id) => ($('#' + id).value === '' ? undefined : Number($('#' + id).value));
  const months = value('months');
  if (!Number.isInteger(months) || months < 1) throw Error('居住期限为 1–36 个整月');
  const m = {
    current_monthly_rent: value('currentRent'),
    expected_stay_months: months,
    current_actual_commutes: activeKeys().map((id) => ({
      workplace_id: id,
      one_way_minutes: value('oldTime' + id),
      monthly_fare: value('oldFare' + id),
    })),
    no_increase_total_commute: $('#noTotal').checked,
    no_increase_each_commute: $('#noEach')?.checked || false,
    costs: Object.fromEntries(Object.keys(fields).map((k) => [k, value(k)])),
  };
  if ($('#nameH').value.trim() && !picked.H) throw Error('请从搜索结果选择现住地附近的位置');
  if (picked.H) {
    const { lat, lng } = picked.H.point;
    m.current_home = { lat, lng, coord_type: 'wgs84' };
  }
  if (
    !m.current_home &&
    (m.no_increase_total_commute || m.no_increase_each_commute) &&
    m.current_actual_commutes.some((x) => x.one_way_minutes == null)
  )
    throw Error('限制通勤不增加时，请补全每人当前时间或指定附近地标。');
  return m;
}
export function movingSummary(s, b, base) {
  const c = s.comparison,
    m = b.moving,
    years = m.expected_stay_months;
  const msg =
    c.payback_status === 'not_recoverable'
      ? '当前假设无法回本'
      : c.payback_months == null
        ? '费用信息不全'
        : num(c.payback_months, 2) + ' 个月';
  const gain =
    c.horizon_net_cash_gain ??
    (c.monthly_cash_net_saving != null && c.one_time_nonrefundable_cost != null
      ? years * c.monthly_cash_net_saving - c.one_time_nonrefundable_cost
      : null);
  return `<div class="block"><h3>搬家测算 · ${esc(s.community.name)}</h3>
    ${metric('月租节省', yen(c.actual_rent_difference, 2))}
    ${base.current_home.commutes
      .map((w) => {
        const delta = c.commute_changes_by_workplace[w.workplace_id];
        return (
          metric(
            w.workplace_id + ' 当前单程 / 月交通费',
            time(w.one_way_minutes) + ' / ' + yen(w.monthly_fare, 2),
          ) +
          metric(
            w.workplace_id + ' 单程变化',
            delta == null
              ? '—'
              : delta === 0
                ? '不变'
                : (delta > 0 ? '增加 ' : '减少 ') + time(Math.abs(delta)),
          ) +
          (w.time_source === 'model_estimated' || w.fare_source === 'model_estimated'
            ? '<small>' +
              w.workplace_id +
              ' 当前' +
              (w.time_source === 'model_estimated' ? '通勤时间 ' : '') +
              (w.fare_source === 'model_estimated' ? '交通费' : '') +
              '为地标估算</small>'
            : '')
        );
      })
      .join('')}
    ${metric('月现金净节省', yen(c.monthly_cash_net_saving, 2))}
    ${metric('不可退成本 / 可退押金', yen(c.one_time_nonrefundable_cost, 2) + ' / ' + yen(c.refundable_deposit, 2))}
    ${metric('预计回本', msg)}${metric(years + ' 个月净现金收益', yen(gain, 2))}
    <p>净收益 = 月现金净节省 × 居住月数 − 不可退成本。负值表示增加支出。${gain == null ? '补全当前月租、交通费及一次性费用后可计算净收益。' : ''}</p>
  </div>`;
}
