import { api } from './inputs.js';
import { esc, num, time, yen } from './views.js';

export async function commutePrices(root, body, endpoint) {
  const data = await api(endpoint, body, true);
  if (!root.isConnected) return;
  const { items, providers } = data,
    sources = Object.keys(providers),
    floor = body.min_samples ?? 3;
  const names = (ids) => ids.map((id) => providers[id] || id).join('、');
  const valid = (r) => r.n >= floor && r.mean <= body.max_monthly_rent;
  const fits = (r) => r.baseline_n >= floor && r.baseline_mean <= body.max_monthly_rent;
  const modes = [
    ['全部小区', () => true],
    ['符合预算与样本数', valid],
    ['首次补到价格', (r) => !r.baseline_n && r.n > 0],
    ['补查后达标', (r) => valid(r) && !fits(r)],
    ['已采用补查均价', (r) => r.lookup?.usable],
    ['仍缺价格', (r) => !r.n],
    ['样本不足', (r) => r.n > 0 && r.n < floor],
  ];
  const size = 10;
  let page = 0;
  root.innerHTML = `<div class="hint">本地目录 ${num(data.directory)} 个小区，${num(data.walkable)} 个步行可到站，<b>${num(data.reachable)} 个符合通勤限制</b>。原缺价 ${num(data.no_price)} 个，当前仍缺价 ${num(items.filter((r) => !r.n).length)} 个。${body.workplaces.length === 2 ? '按较长一程从短到长排列，再看合计时间。' : '按单程从短到长排列。'}</div>
    <p>${body.rental_type === 'shared' ? '合租每间' : '整租每套'}月均价 · 不限户型 · 预算 ${yen(body.max_monthly_rent)} · 至少 ${floor} 条。${body.moving ? '此处仅比较通勤与租金，未套用搬家限制。' : ''}</p>
    <div class="listtools">
      <select aria-label="筛选通勤小区" id="scopeFilter"></select>
      <input aria-label="查找小区或区县" type="search" placeholder="查找小区或区县" />
    </div>
    <p id="scopeHelp"><small>${sources.length ? '先读本机均价库，再向' + esc(names(sources)) + '补查缺价小区，只发送区县和公开小区名，7 天内已查空的来源也会跳过。' : '当前城市与租赁方式暂时只支持本地均价。'}均价按去重挂牌计算。此表与本次推荐使用相同价格，打开时暂停刷新显示，后台仍在查询。</small></p>
    <div class="scopeRows"></div>`;
  const select = root.querySelector('select'),
    input = root.querySelector('input'),
    table = root.querySelector('.scopeRows');
  const entry = (r) => {
    const q = r.lookup,
      ready = q && sources.every((s) => q.checked.includes(s)),
      quoted = q?.usable;
    const provenance = quoted
      ? names(q.matched_sources)
      : q?.quoted_n
        ? '补查结果待核实'
        : q
          ? '无有效同名挂牌'
          : '本地样本';
    const info = quoted
      ? q.retained
        ? '沿用上次均价'
        : q.status === 'merged'
          ? '合并去重'
          : '库中均价'
      : q
        ? '原样本'
        : '';
    const label = valid(r)
      ? fits(r)
        ? '达标'
        : '补查后达标'
      : !r.n
        ? ready
          ? '暂无报价'
          : '待查价'
        : r.mean > body.max_monthly_rent
          ? '超预算'
          : '样本不足';
    const lookup = !r.searchable ? '需核实名称' : ready ? '已查' : q ? '部分来源已查' : r.n ? '' : '暂无报价';
    return `<tr>
      <td><b>${esc(r.name)}</b><small>${esc(r.district)}</small></td>
      ${r.minutes.map((m) => ' <td>' + time(m) + '</td>').join('')}
      <td>${r.baseline_n ? yen(r.baseline_mean) : '缺价'}<small>${r.baseline_n} 条</small></td>
      <td><b>${r.n ? yen(r.mean) : '暂无'}</b><small>${q?.needs_review ? '价格异常，待核实 · ' : ''}${info} ${r.n} 条 · ${label}</small></td>
      <td>${lookup}<small>${q || r.n ? esc(provenance) : ''} ${esc(q?.observed_to || q?.checked_day || r.baseline_day)}</small></td>
    </tr>`;
  };
  function draw() {
    const scope = select.selectedIndex < 0 ? 0 : select.selectedIndex;
    select.innerHTML = modes
      .map(([label, test], i) => `<option value="${i}">${label} (${num(items.filter(test).length)})</option>`)
      .join('');
    select.selectedIndex = scope;
    const list = items
      .filter(modes[scope][1])
      .filter((r) => (r.name + r.district).includes(input.value.trim()));
    const pages = Math.ceil(list.length / size);
    page = Math.max(0, Math.min(page, pages - 1));
    table.innerHTML = list.length
      ? `<div class="scroll"><table><thead><tr><th>小区</th>${body.workplaces.map((_, i) => '<th>单程 ' + 'AB'[i] + '</th>').join('')}<th>原均价</th><th>推荐用价</th><th>公开列表</th></tr></thead><tbody>
      ${list
        .slice(page * size, page * size + size)
        .map(entry)
        .join('')}</tbody></table></div>
      <div class="between pager"><small>共 ${num(list.length)} 个</small>
      <div><button class="subtle" type="button" data-turn="-1" ${page ? '' : 'disabled'}>上一页</button> ${page + 1} / ${pages} <button class="subtle" type="button" data-turn="1" ${page + 1 < pages ? '' : 'disabled'}>下一页</button></div></div>`
      : '<p>当前条件下没有小区。可以清空搜索或切换筛选条件。</p>';
  }
  input.oninput = select.onchange = () => {
    page = 0;
    draw();
  };
  table.onclick = (e) => {
    const el = e.target.closest('[data-turn]');
    if (!el) return;
    page += Number(el.dataset.turn);
    draw();
  };
  draw();
}
