/* 设置页两套布局一致性：传统 data-cat 与新版 data-settings-group 同源，
 * 分类/分组计数与汇总必须动态统计，不得写死数字。
 * Run with: node tests/_test_settings_theme_parity.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');

const html = dashboardHtml();
const script = dashboardScript();
const settingsPage = html.slice(html.indexOf('<div id="pageSettings"'), html.indexOf('<div id="pageApi"'));
const sections = [...settingsPage.matchAll(/<section\b[^>]*>[\s\S]*?<\/section>/g)].map(m => m[0]);

function check(label, ok) { assert.ok(ok, label); }

check('每个设置区块的 data-cat 等于 data-settings-group', sections.every(sec => {
  const c = /data-cat="([^"]*)"/.exec(sec.split('>')[0]);
  const g = /data-settings-group="([^"]*)"/.exec(sec.split('>')[0]);
  return !g || (c && c[1] === g[1]);
}));
check('传统分类栏覆盖新版全部分组键',
  ['all', 'basic', 'api', 'model', 'stability', 'network', 'kernel', 'system'].every(k =>
    html.includes('data-count-cat="' + k + '"')));
check('传统分类角标不写死数字', !/class="cat-count"[^>]*>\s*\d+</.test(settingsPage));
check('新版分组角标不写死数字', !/class="next-settings-group-count">\s*\d+</.test(settingsPage));
check('分组汇总是动态占位', html.includes('data-settings-summary') && !/<small[^>]*>7 个分组/.test(html));
check('计数汇总按语言动态拼接并挂载切换钩子',
  script.includes('wbSyncSettingsCounts') && script.includes('data-settings-summary')
  && script.includes("lang === 'en'") && script.includes('個群組'));
check('旧分类值有兼容映射', script.includes('LEGACY_SETTINGS_CAT_MAP') && script.includes("access: 'basic'"));

console.log('settings theme parity checks OK');
