/* 小浣熊 (Raccoon) 第四出口看板 UI 测试：结构、视图切换、Key 绑定与估价设置。
 *
 * Run with Node: node tests/_test_raccoon_ui.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 1. 结构断言 ---- */
assert.ok(/\.realm-badge-raccoon\{/.test(html), '缺少 .realm-badge-raccoon 样式');
assert.ok(/id="tabRaccoon"[^>]*onclick="switchViewRealm\('raccoon'\)"/.test(html),
  '网关页缺少小浣熊出口卡片');
const viewMenuAt = html.indexOf('id="headerViewMenu"');
const viewMenuEnd = html.indexOf('</div>', viewMenuAt);
assert.ok(viewMenuAt > 0 && html.slice(viewMenuAt, viewMenuEnd).includes('data-realm="raccoon"'),
  '顶栏视图下拉缺少小浣熊选项');
assert.ok(/id="nextGatewayRealmRaccoon"[^>]*onclick="switchViewRealm\('raccoon'\)"/.test(html),
  '新壳网关页缺少小浣熊视图按钮');
assert.ok(html.includes('id="raccoonSummary"'), '缺少小浣熊统计条');
assert.ok(html.includes('id="raccoonCards"'), '缺少小浣熊统计卡片容器');
assert.ok(html.includes('id="raccoonAccountsSection"'), '缺少小浣熊账号区');
assert.ok(html.includes('id="raccoonAccounts"'), '缺少小浣熊账号表容器');
assert.ok(html.includes('id="raccoonLoginModal"'), '缺少小浣熊 OAuth 登录弹窗');
assert.ok(/id="btnRaccoonImport"[^>]*onclick="openRaccoonImportModal\(\)"/.test(html),
  '小浣熊工具栏缺少独立的「导入账号」按钮');
assert.ok(html.includes('id="raccoonImportModal"'), '缺少小浣熊导入弹窗');
assert.ok(/id="raccoonImportFileInput"[^>]*accept="\.json,application\/json"/.test(html),
  '小浣熊导入弹窗缺少 .json 文件选择器');
assert.ok(/id="btnRaccoonPickJson"[^>]*onclick="pickRaccoonImportFiles\(\)"/.test(html),
  '小浣熊导入弹窗缺少 JSON 文件选择按钮');
assert.ok(html.includes('id="raccoonCreditsModal"'), '缺少小浣熊积分明细弹窗');
assert.ok(html.includes('id="setRaccoonEnabled"'), '缺少设置页小浣熊总开关');
assert.ok(html.includes('id="setRaccoonSoftCooldownMax"'), '缺少设置页小浣熊 429 软冷却上限输入框');
assert.ok(script.includes('a.model_cooldowns') && script.includes('a.rpm_1m'),
  '小浣熊账号表缺少模型冷却或 1m RPM 展示');
assert.ok(html.includes('id="setRaccoonPricingEstimate"'), '缺少设置页小浣熊估价开关');
assert.ok(html.includes('class="um-raccoon"') || script.includes('um-raccoon'),
  '互备模型表缺少小浣熊列 (um-raccoon)');
assert.ok(/<button data-realm="raccoon">小浣熊<\/button>/.test(html),
  '用量页出口筛选缺少小浣熊按钮');

assert.ok(/if\(r === "raccoon"\)\{/.test(script), 'switchViewRealm 缺少 raccoon 分支');
assert.ok(/viewFromUrl === 'raccoon'/.test(script), '?view=raccoon 应被接受');

/* ---- 2. 行为：updateUI / keyRealmBadge / loadKeyModelCatalog / saveUsageModelSettings ---- */
const posts = [];
const fetchCalls = [];
dom.installDom({
  confirm: () => true,
  fetch: (url, opts) => {
    fetchCalls.push(String(url));
    if (opts && opts.method === 'POST') {
      posts.push({url: String(url), body: JSON.parse(String(opts.body || '{}'))});
    }
    let payload = {current: 'intl', options: ['intl', 'cn', 'codearts', 'raccoon'],
                   accounts: [], data: [], models: [], rows: [], total: 0};
    if (String(url).indexOf('/v1/models?realm=raccoon') === 0) {
      payload = {object: 'list', realm: 'raccoon',
                 data: [{id: 'raccoon-8c4485'}, {id: 'raccoon-image-gen'}]};
    }
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  },
});

const realLog = console.log;
console.log = () => {};
let api;
try {
  api = new Function(script + `
    window.RACCOON_OVERVIEW = {online: true, stats: {total: 3, healthy: 2, credits: 900},
                               models: [{id: 'raccoon-8c4485'}, {id: 'raccoon-image-gen'}],
                               accounts: [], base_url: 'https://xiaohuanxiong.com'};
    window.REALM_OPTIONS = ['intl', 'cn', 'codearts', 'raccoon'];
    return {
      updateUI: updateUI,
      setViewRealm: setViewRealm,
      realmLabel: realmLabel,
      keyRealmBadge: keyRealmBadge,
      loadKeyModelCatalog: loadKeyModelCatalog,
      saveUsageModelSettings: saveUsageModelSettings,
    };
  `)();
} finally {
  console.log = realLog;
}

const byId = id => document.getElementById(id);

api.setViewRealm('raccoon');
api.updateUI();
assert.notEqual(byId('tabRaccoon').style.display, 'none', '已启用时小浣熊卡片应显示');
assert.equal(byId('raccoonAccountsSection').style.display, '', '小浣熊视图应显示小浣熊账号区');
assert.equal(byId('codeartsAccountsSection').style.display, 'none', '小浣熊视图应隐藏 CodeArts 账号区');
assert.equal(byId('workbuddyAccountsSection').style.display, 'none', '小浣熊视图应隐藏 WorkBuddy 账号区');
assert.equal(byId('workbuddyDisabledSection').style.display, 'none', '小浣熊视图应隐藏 WorkBuddy 禁用区');
assert.equal(byId('workbuddyActivitySection').style.display, '', '小浣熊视图不应隐藏签到与活跃记录区');
assert.equal(byId('tabRaccoonHealthy').textContent, 2, '小浣熊卡片应显示健康账号数');
assert.equal(byId('tabRaccoonModels').textContent, 2, '小浣熊卡片应显示模型数');
assert.equal(api.realmLabel('raccoon'), '小浣熊');

window.REALM_OPTIONS = ['intl', 'cn'];
api.setViewRealm('intl');
api.updateUI();
assert.equal(byId('tabRaccoon').style.display, 'none', '未启用时小浣熊卡片应隐藏');
assert.equal(byId('raccoonAccountsSection').style.display, 'none', '切换回国际版应隐藏小浣熊账号区');
assert.equal(byId('workbuddyAccountsSection').style.display, '', '切换回国际版应恢复 WorkBuddy 账号区');

assert.ok(/realm-badge-raccoon[^>]*>固定小浣熊出口</.test(api.keyRealmBadge('raccoon')),
  'keyRealmBadge(raccoon) 应渲染固定小浣熊出口徽章');

(async function(){
  window.REALM_OPTIONS = ['intl', 'cn', 'raccoon'];
  window.KEY_MODEL_CATALOG_CACHE = {};
  fetchCalls.length = 0;
  const models = await api.loadKeyModelCatalog({realm: 'raccoon'});
  assert.ok(fetchCalls.some(u => u === '/v1/models?realm=raccoon'),
    '绑定 raccoon 的 Key 应请求 /v1/models?realm=raccoon');
  assert.ok(models.some(m => m.id === 'raccoon-8c4485'), '应包含小浣熊模型');

  // saveUsageModelSettings 应提交 raccoon_pricing_estimate
  const racEst = byId('setRaccoonPricingEstimate');
  if (racEst) racEst.checked = true;
  posts.length = 0;
  await api.saveUsageModelSettings(null);
  const saveCall = posts.find(p => p.url === '/settings/save');
  assert.ok(saveCall && saveCall.body.raccoon_pricing_estimate === true,
    'saveUsageModelSettings 应提交 raccoon_pricing_estimate');

  console.log('raccoon UI assertions passed');
})();
