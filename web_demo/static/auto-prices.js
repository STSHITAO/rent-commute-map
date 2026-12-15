import { api } from './inputs.js';
import { num } from './views.js';

const endpoint = '/preview/auto-prices';
const cancel = (token) =>
  fetch(endpoint + '/' + encodeURIComponent(token) + '/cancel', {
    method: 'POST',
    keepalive: true,
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  }).catch(() => {});

function message(s, delta) {
  if (s.unsupported) return '当前租赁方式暂无在线来源，已用本地均价推荐。';
  if (!s.total && !s.skipped) return '通勤范围内没有需要补查的缺价小区。';
  const text = [s.running ? '正在自动查价' : s.failed.length ? '查价部分完成' : '自动查价完成'];
  if (s.total) text.push('已查 ' + num(s.done) + ' / ' + num(s.total) + ' 个原缺价小区');
  if (s.cached) text.push('其中 ' + num(s.cached) + ' 个直接读库');
  if (s.skipped) text.push(num(s.skipped) + ' 个名称待核实');
  if (s.failed.length) text.push(s.failed.length + ' 个来源暂停');
  if (s.blocked) text.push(num(s.blocked) + ' 个未查到结果');
  if (delta) text.push('符合条件的小区' + (delta > 0 ? '增加' : '减少') + num(Math.abs(delta)) + ' 个');
  return text.join(' · ');
}

// Run only on a submitted search. The initial example and static reads never start remote work.
export function startPriceSearch(body, { report, refresh, count, busy }) {
  let stopped = false,
    token,
    timer,
    state,
    applied = 0,
    failures = 0;
  const initial = count();
  async function poll() {
    try {
      if (!token) {
        state = await api(endpoint, body, true);
        token = state.token;
        if (stopped) return cancel(token);
      } else if (state.running) {
        state = await api(endpoint + '/' + encodeURIComponent(token), {}, true);
      }
      if (stopped) return;
      if (applied !== state.revision && !busy()) {
        report('查到新挂牌，正在更新推荐…', true);
        const updated = await refresh(() => !stopped);
        if (stopped) return;
        if (updated) applied = state.revision;
      }
      failures = 0;
      const pending = applied !== state.revision;
      report(
        message(state, count() - initial) + (pending ? ' · 查看结束后更新推荐' : ''),
        state.running || pending,
      );
      if (state.running || pending) timer = setTimeout(poll, 3000);
      else {
        stopped = true;
        cancel(token);
      }
    } catch {
      if (stopped) return;
      if (token && ++failures < 3) timer = setTimeout(poll, 4000);
      else {
        if (token) cancel(token);
        report('自动查价暂时中断，已保留现有推荐。', false);
      }
    }
  }
  report('正在确定通勤范围，已有均价已参与推荐。', true);
  poll();
  return () => {
    if (stopped) return false;
    stopped = true;
    clearTimeout(timer);
    if (token) cancel(token);
    return true;
  };
}
