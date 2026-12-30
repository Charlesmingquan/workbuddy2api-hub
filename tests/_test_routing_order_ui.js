/* 路由调度中心 UI 接线校验：
 *  1. 设置页 #pageSettings 含 #routingCenterSection（模型与路由组），带顺序列表、
 *     试算输入与保存/恢复默认按钮；
 *  2. 锁定阶段在 HTML 之外由后端元数据驱动，前端需存在渲染与拖拽函数；
 *  3. 默认/调换顺序的提示文案函数存在，且中英繁词典覆盖标题与阶段名。
 *
 * Run with: node tests/_test_routing_order_ui.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();
dom.installDom({
  fetch: () => Promise.resolve({
    status: 200, ok: true,
    json: () => Promise.resolve({}),
    text: () => Promise.resolve('{}'),
  }),
});

function check(label, ok, detail) {
  assert.ok(ok, label + (detail === undefined ? '' : ' -> ' + detail));
}

const settingsPage = html.slice(html.indexOf('<div id="pageSettings"'), html.indexOf('<div id="pageApi"'));
const routingPage = html.slice(html.indexOf('<div id="pageRouting"'), html.indexOf('<div id="pageSettings"'));
const sections = [...settingsPage.matchAll(/<section\b[^>]*>[\s\S]*?<\/section>/g)].map(m => m[0]);
const routing = [...routingPage.matchAll(/<section\b[^>]*>[\s\S]*?<\/section>/g)].map(m => m[0]).find(s => s.includes('id="routingCenterSection"'));

check('路由调度是独立一级页面', routingPage.includes('<h2 class="tw-page-title">路由调度</h2>'));
check('路由调度页存在路由调度区块', Boolean(routing));
check('设置页不再包含路由调度区块', !settingsPage.includes('id="routingCenterSection"'));
const classicOrder = id => {
  const m = new RegExp('#' + id + '\\s*\\{order:(\\d+)\\}').exec(html);
  return m ? Number(m[1]) : null;
};
check('传统布局顶部页签：路由调度排在媒体与设置之间',
  classicOrder('btnNavMedia') !== null && classicOrder('btnNavRouting') !== null && classicOrder('btnNavSettings') !== null
  && classicOrder('btnNavMedia') < classicOrder('btnNavRouting')
  && classicOrder('btnNavRouting') < classicOrder('btnNavSettings'));

check('路由调度位于导航的媒体与设置之间',
  /data-next-tab="media"[\s\S]*?data-next-tab="routing"[\s\S]*?data-next-tab="settings"/.test(html)
  && /id="btnNavMedia"[\s\S]*?id="btnNavRouting"[\s\S]*?id="btnNavSettings"/.test(html));
check('路由调度中心包含阶段列表',
  routing && routing.includes('id="routingStageList"'));
check('路由调度包含试算控件',
  routingPage.includes('id="routingPreviewModel"')
        && routingPage.includes('id="routingPreviewRealm"')
        && routingPage.includes('id="routingPreviewKey"')
        && routingPage.includes('onclick="previewRoutingOrder(this)"'));
check('路由调度页按任务页样式拆成多区块（带本页导航）',
  routingPage.includes('id="sectionRoutingPreview"')
  && !routingPage.includes('id="sectionRoutingStages"')
  && (routingPage.match(/<section\b/g) || []).length >= 2);
check('保存/恢复按钮在调度顺序卡片右上角',
  routing && routing.includes('onclick="saveRoutingOrder(this)"')
        && routing.includes('onclick="resetRoutingOrder(this)"')
        && routing.indexOf('saveRoutingOrder') < routing.indexOf('routing-toolbar'));
check('路由调度页只有一个自定义 pill 下拉，不再保留原生 select',
  routingPage.includes('class="routing-pill-trigger"')
  && routingPage.includes('class="routing-pill-menu"')
  && !routingPage.includes('<select')
  && routingPage.includes('<input type="hidden" id="routingPreviewKey"')
  && routingPage.includes('<input type="hidden" id="routingPreviewRealm"')
  && /#pageRouting \.routing-pill-trigger\{[^}]*border-radius:999px/.test(html)
  && /#pageRouting \.routing-pill-menu\{/.test(html)
  && script.includes('function syncRoutingPillSelect(') && script.includes('function toggleRoutingPill(')
  && script.includes('function routingPillOptions('));

check('路由调度页含配置告警、24h 统计与覆盖徽标',
  routingPage.includes('id="setRoutingConfigWarn"')
  && routingPage.includes('id="routingStats"')
  && routingPage.includes('id="setRoutingOverrideBadge"')
  && script.includes('function loadRoutingStats(')
  && script.includes('/settings/routing/stats'));

check('路由调度页套用页面头部样式（#pageRouting 在共享选择器里）',
  /:is\([^)]*#pageTasks[^)]*#pageRouting[^)]*\)/.test(html) || /#pageRouting[^)]*#pageTasks/.test(html));

for (const fn of ['initRoutingCenter', 'renderRoutingCenter', 'routingMove', 'routingDropOn',
                  'saveRoutingOrder', 'resetRoutingOrder', 'previewRoutingOrder']) {
  check('前端暴露 ' + fn, new RegExp('function\\s+' + fn + '\\s*\\(').test(script)
    || new RegExp('(async\\s+)?function\\s+' + fn + '\\s*\\(').test(script));
}

check('锁定阶段不可拖动（渲染时按 meta.locked 设置 draggable）',
  script.includes("row.getAttribute('draggable') !== 'true'"));
check('顺序提示区分「先换出口」与「先换模型」',
  script.includes('先换出口再换模型') && script.includes('先换模型再换出口'));
check('保存走 /settings/save 的 routing 补丁',
  script.includes("postJSON('/settings/save', {routing: {order: st.globalOrder, key_orders: st.keyOrders}})"));
check('试算走 /settings/routing/preview',
  script.includes("postJSON('/settings/routing/preview'"));


check('路由阶段锚点对应的设置区块都存在',
  ['setModelAliases', 'setUnifiedModels', 'setRestrictionHoldSeconds', 'creditGuard',
   'setModelFallbackChains', 'setRealmFallbackChain'].every(id => html.includes('id="' + id + '"')));
check('去修改会先切到设置页再定位', script.includes("if(needSettings && typeof switchMainTab === 'function') switchMainTab('settings');"));

check('点击去修改前会先切到目标所在的设置分组（传统/新版两套布局）',
  script.includes("filterSettingsCategory(sec.dataset.cat || 'all')")
  && script.includes("nextSettingsGroup(g, null, {noScroll: true, noUrl: true})"));
check('中文词典含路由调度标题', html.includes("'路由调度'") || html.includes('"路由调度"'));
check('英文词典含 Routing', html.includes("'路由调度': 'Routing'"));
check('繁体词典含 路由調度', html.includes('"路由调度": "路由調度"'));

console.log('routing order UI checks OK');
