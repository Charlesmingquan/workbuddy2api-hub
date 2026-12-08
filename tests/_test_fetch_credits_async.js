/* 一键刷新积分：每个账号单独请求，先回来的先更新页面，不等整批。
 *
 * 钉住：第一个响应 resolve 后立即 renderAccounts + 合并该 uid，
 * 第二个响应还没回来时不算完成；全部完成后再统一 loadAccounts/refresh。
 */
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');
const start = html.indexOf('async function fetchCredits(btn){');
assert.ok(start > 0, '找不到 fetchCredits');
let depth = 0, end = -1;
for(let i = start; i < html.length; i++){
  if(html[i] === '{') depth++;
  else if(html[i] === '}'){ depth--; if(depth === 0){ end = i + 1; break; } }
}
assert.ok(end > start, 'fetchCredits 括号未闭合');
const src = html.slice(start, end);

const pending = [];
let renders = 0, loads = 0, refreshes = 0;
const toasts = [];
const win = {ACCOUNTS: [{uid: 'a', credits: null}, {uid: 'b', credits: null}]};
const postJSON = function(url, payload){
  return new Promise(resolve => pending.push({url: url, payload: payload, resolve: resolve}));
};
const scope = {uids: ['a', 'b'], selected: false};
const renderAccounts = function(){ renders++; };
const loadAccounts = async function(){ loads++; };
const refresh = async function(){ refreshes++; };
const toast = function(msg, kind){ toasts.push([msg, kind]); };
const fakeConsole = {log(){}};

const fetchCredits = new Function(
  'window', 'postJSON', 'acctScopeUids', 'renderAccounts',
  'loadAccounts', 'refresh', 'toast', 'console',
  src + '\nreturn fetchCredits;'
)(win, postJSON, () => scope, renderAccounts, loadAccounts, refresh, toast, fakeConsole);

(async () => {
  const p = fetchCredits(null);
  await new Promise(r => setImmediate(r));
  assert.strictEqual(pending.length, 2, '每个账号应单独请求');
  assert.deepStrictEqual(pending[0].payload, {uid: 'a'});
  assert.deepStrictEqual(pending[1].payload, {uid: 'b'});

  // 第一个账号回来：立刻更新页面，不等第二个。
  pending[0].resolve({accounts: [
    {uid: 'a', credits: {remain: 10}},
    {uid: 'b', credits: null},
  ]});
  await new Promise(r => setImmediate(r));
  assert.ok(renders >= 1, '第一个响应后应重绘');
  assert.strictEqual(win.ACCOUNTS[0].credits.remain, 10, '先到的 uid 应先更新');
  assert.strictEqual(win.ACCOUNTS[1].credits, null, '未完成的 uid 不应被旧快照覆盖');
  assert.strictEqual(loads, 0, '整批未完成时不应整表回读');

  pending[1].resolve({accounts: [
    {uid: 'a', credits: null},
    {uid: 'b', credits: {remain: 20}},
  ]});
  await p;
  assert.strictEqual(win.ACCOUNTS[1].credits.remain, 20, '第二个 uid 也更新');
  assert.strictEqual(win.ACCOUNTS[0].credits.remain, 10, '并发下先完成的不能被旧快照回退');
  assert.strictEqual(loads, 1, '最后统一回读一次');
  assert.strictEqual(refreshes, 1);
  assert.ok(toasts.length >= 1 && toasts[0][0].includes('已刷新'), '最终 toast');
  console.log('fetch credits async assertions passed');
})().catch(e => { console.error(e); process.exit(1); });
