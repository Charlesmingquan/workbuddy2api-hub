/* 签到与活跃记录的时间区间：系统默认仍是 HTML 里的「今日」，
 * 只有用户改过才写 localStorage，下次打开读本地值。 */
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');
assert.ok(/id="activityRange"[^>]*onchange="saveActivityRange\(\); loadActivityBoard\(\)"/.test(html),
  '时间区间 onchange 应先保存本地值');

const start = html.indexOf("const ACTIVITY_RANGE_KEY = 'wb-activity-range';");
const end = html.indexOf('function activityValue(id){', start);
assert.ok(start > 0 && end > start, '找不到签到区间本地存储逻辑');
const src = html.slice(start, end);

function harness(stored, readyState){
  const store = new Map();
  if(stored !== undefined) store.set('wb-activity-range', stored);
  const select = {value: '7d'};
  const listeners = {};
  const doc = {
    readyState: readyState || 'complete',
    getElementById: id => (id === 'activityRange' ? select : null),
    addEventListener: (ev, fn) => { listeners[ev] = fn; },
  };
  const localStorage = {
    getItem: k => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
  };
  const api = new Function('document', 'localStorage', src + '\nreturn {saveActivityRange, applyActivityRange, ACTIVITY_RANGE_KEY};')(doc, localStorage);
  return {select, store, api, listeners, doc};
}

// 1. 没存过：保持系统默认 today
let h = harness(undefined);
assert.strictEqual(h.select.value, '7d');

// 2. 存过合法值：加载时应用
h = harness('7d');
assert.strictEqual(h.select.value, '7d', '应读取本地值 7d');

// 3. 非法值：回退默认，不破坏下拉
h = harness('bogus');
assert.strictEqual(h.select.value, '7d');

// 4. 用户修改时写入本地
h = harness(undefined);
h.select.value = '30d';
h.api.saveActivityRange();
assert.strictEqual(h.store.get('wb-activity-range'), '30d');

// 5. loading 状态下等 DOMContentLoaded 再应用
h = harness('90d', 'loading');
assert.strictEqual(h.select.value, '7d', 'loading 阶段还没应用');
h.listeners.DOMContentLoaded();
assert.strictEqual(h.select.value, '90d');

console.log('activity range localStorage assertions passed');
