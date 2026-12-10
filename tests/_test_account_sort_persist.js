/* 账号表排序：自动刷新必须以用户持久化的选择为准。
 * 钉住 applyTableSort 里“每次重绘从 localStorage 重读账号表排序”的防护：
 * 内存态即使被别的渲染路径改成“活动逆序(5:desc)”，也要恢复成用户点过的
 * “状态正序(4:asc)”。
 */
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');

const start = html.indexOf("  // 账号表是 5 秒重绘的：以 localStorage 里用户点过的选择为准，");
const end = html.indexOf('  const st = SORT_STATE[id] || null;', start);
assert.ok(start > 0 && end > start, '账号表排序持久化防护块不存在');
const src = html.slice(start, end);

const localStorage = {
  getItem(k){ return k === 'wb-sort-accounts' ? '4:asc' : null; },
};
const SORT_STATE = {accounts: {col: 5, dir: 'desc'}};
const SORT_KEY_PREFIX = 'wb-sort-';
new Function('id', 'localStorage', 'SORT_STATE', 'SORT_KEY_PREFIX', src + '\nreturn;')(
  'accounts', localStorage, SORT_STATE, SORT_KEY_PREFIX);

assert.deepStrictEqual(SORT_STATE.accounts, {col: 4, dir: 'asc'},
  '应从 localStorage 恢复用户选择的状态正序');
assert.ok(src.includes("localStorage.getItem(SORT_KEY_PREFIX + id)"));
console.log('account sort persist assertions passed');
