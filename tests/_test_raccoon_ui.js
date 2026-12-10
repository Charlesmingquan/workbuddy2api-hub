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
assert.ok(html.includes('id="raccoonDisabledSection"'), '缺少小浣熊当前禁用区');
assert.ok(html.includes('id="raccoonSearchFilter"') && html.includes('id="raccoonStatusFilter"')
  && html.includes('id="raccoonGroupFilter"') && html.includes('id="raccoonErrorFilter"'),
  '小浣熊账号区缺少搜索/状态/分组/错误码筛选栏');
assert.ok(html.includes('id="btnRaccoonExport"') && html.includes('id="btnRaccoonBulkTest"')
  && html.includes('id="btnRaccoonBulkDelete"') && html.includes('id="btnRaccoonGroupView"'),
  '小浣熊工具栏缺少导出/测试/批量删除/按分组查看按钮');
assert.ok(html.includes('id="raccoonAccounts"'), '缺少小浣熊账号表容器');
assert.ok(html.includes('id="raccoonLoginModal"'), '缺少小浣熊 OAuth 登录弹窗');
assert.ok(/id="btnRaccoonImport"[^>]*onclick="openRaccoonImportModal\(\)"/.test(html),
  '小浣熊工具栏缺少独立的「导入账号」按钮');
assert.ok(/id="btnRaccoonBulkEnable"[^>]*onclick="raccoonSetAll\(true, this\)"/.test(html),
  '小浣熊工具栏缺少「启用」按钮');
assert.ok(/id="btnRaccoonBulkDisable"[^>]*onclick="raccoonSetAll\(false, this\)"/.test(html),
  '小浣熊工具栏缺少「停用」按钮');
assert.ok(script.includes('id="raccoonSelAll"') && script.includes('class="raccoon-sel"'),
  '小浣熊账号表缺少全选框与行勾选框');
assert.ok(script.includes('class="credit-stack"') && script.includes('raccoonCreditsDetail'),
  '小浣熊账号表积分列应采用 .credit-stack 样式与明细徽章');
assert.ok(script.includes('class="acct-actions-col"') && script.includes('class="acct-actions-row"'),
  '小浣熊账号表操作按钮应采用两行 .acct-actions-col / .acct-actions-row 布局');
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
                   accounts: (global.window && global.window.RACCOON_OVERVIEW && global.window.RACCOON_OVERVIEW.accounts) || [],
                   data: [], models: [], rows: [], total: 0};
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
      renderRaccoonAccounts: renderRaccoonAccounts,
      renderRaccoonDisabled: renderRaccoonDisabled,
      toggleRaccoonSelection: toggleRaccoonSelection,
      toggleRaccoonSelAll: toggleRaccoonSelAll,
      raccoonScopeUids: raccoonScopeUids,
      raccoonSetAll: raccoonSetAll,
      raccoonCheckinAll: raccoonCheckinAll,
      refreshRaccoonCredits: refreshRaccoonCredits,
      raccoonKeepalive: raccoonKeepalive,
      raccoonTestAll: raccoonTestAll,
      raccoonDeleteSelected: raccoonDeleteSelected,
      raccoonAutoAssignSlots: raccoonAutoAssignSlots,
      exportRaccoonAccounts: exportRaccoonAccounts,
      toggleRaccoonGroupView: toggleRaccoonGroupView,
      clearRaccoonFilters: clearRaccoonFilters,
      RACCOON_FILTERS: RACCOON_FILTERS,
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
assert.equal(byId('raccoonDisabledSection').style.display, '', '小浣熊视图应显示小浣熊禁用区');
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

  // 渲染小浣熊账号表：积分样式、两行操作按钮与勾选批量逻辑
  const racOv = {
    accounts: [
      {
        uid: 'rc-1',
        nickname: '浣熊一号',
        disabled: false,
        tasks_enabled: true,
        active_concurrent: 1,
        max_concurrent: 2,
        rpm_1m: 3,
        credits: {
          remain: 1234.5,
          daily: 300,
          reward: 100,
          expiring: 300,
          expire_at: Math.floor(Date.now() / 1000) + 86400,
        },
        checkin: {ok: true},
      },
      {
        uid: 'rc-2',
        nickname: '浣熊二号',
        disabled: true,
        tasks_enabled: false,
        active_concurrent: 0,
        max_concurrent: 2,
        credits: null,
      },
    ],
  };
  window.updateUI = api.updateUI;
  window.RACCOON_OVERVIEW = racOv;
  api.renderRaccoonAccounts(racOv);
  const tableHtml = byId('raccoonAccounts').innerHTML;
  assert.ok(tableHtml.includes('id="raccoonSelAll"'), '表头应渲染全选复选框');
  assert.ok(tableHtml.includes('class="raccoon-sel"'), '每行应渲染勾选复选框');
  assert.ok(tableHtml.includes('class="credit-stack"') && tableHtml.includes('1,234.5')
    && tableHtml.includes('临期') && tableHtml.includes('未查询'),
    '积分列应展示余额、临期徽章与未查询状态');
  assert.equal((tableHtml.match(/class="acct-actions-row"/g) || []).length, 4,
    '2 个账号应各渲染 2 行 .acct-actions-row');

  // 未勾选时作用域为全部可见账号
  assert.deepEqual(api.raccoonScopeUids(), {uids: ['rc-1', 'rc-2'], selected: false});

  // 勾选 1 个账号后工具栏更新 (1) 且批量调用只发勾选的 uid
  api.toggleRaccoonSelection({checked: true, dataset: {uid: 'rc-2'}});
  assert.deepEqual(api.raccoonScopeUids(), {uids: ['rc-2'], selected: true});
  assert.equal(byId('btnRaccoonBulkEnable').textContent, '启用 (1)');
  assert.equal(byId('btnRaccoonBulkCheckin').textContent, '签到 (1)');

  posts.length = 0;
  await api.raccoonSetAll(true, null);
  const setAllCall = posts.find(p => p.url === '/raccoon/accounts/set-all');
  assert.ok(setAllCall && setAllCall.body.enabled === true
    && JSON.stringify(setAllCall.body.uids) === JSON.stringify(['rc-2']),
    'raccoonSetAll 应只提交勾选的 uids');

  posts.length = 0;
  await api.raccoonCheckinAll(null);
  const chkCall = posts.find(p => p.url === '/raccoon/accounts/checkin');
  assert.ok(chkCall && JSON.stringify(chkCall.body.uids) === JSON.stringify(['rc-2']),
    'raccoonCheckinAll 勾选时应带上 uids');

  await api.refreshRaccoonCredits(null);
  const credCall = posts.find(p => p.url === '/raccoon/credits/refresh');
  assert.ok(credCall && JSON.stringify(credCall.body.uids) === JSON.stringify(['rc-2']),
    'refreshRaccoonCredits 勾选时应带上 uids');

  await api.raccoonKeepalive(null);
  const kaCall = posts.find(p => p.url === '/raccoon/keepalive');
  assert.ok(kaCall && JSON.stringify(kaCall.body.uids) === JSON.stringify(['rc-2']),
    'raccoonKeepalive 勾选时应带上 uids');

  // 全选 / 取消全选
  api.toggleRaccoonSelAll({checked: true});
  const allScope = api.raccoonScopeUids();
  assert.deepEqual({uids: allScope.uids.slice().sort(), selected: allScope.selected},
    {uids: ['rc-1', 'rc-2'], selected: true});
  api.toggleRaccoonSelAll({checked: false});
  assert.deepEqual(api.raccoonScopeUids(), {uids: ['rc-1', 'rc-2'], selected: false});
  assert.equal(byId('btnRaccoonBulkEnable').textContent, '启用');

  // 对齐列渲染、筛选、禁用总览与新批量接口
  assert.ok(tableHtml.includes('id="raccoonAccountsTable"') && tableHtml.includes('data-label="用量"')
    && tableHtml.includes('data-label="权重"') && tableHtml.includes('data-label="保留积分"'),
    '小浣熊账号表应包含用量、权重与保留积分列');
  api.renderRaccoonDisabled({accounts: racOv.accounts});
  assert.ok(byId('raccoonDisabledList').innerHTML.includes('浣熊二号'),
    '小浣熊禁用总览应渲染已停用账号');

  posts.length = 0;
  await api.raccoonTestAll(null);
  assert.ok(posts.some(p => p.url === '/raccoon/accounts/test-all'), 'raccoonTestAll 应调用 test-all');

  await api.raccoonAutoAssignSlots(null);
  assert.ok(posts.some(p => p.url === '/raccoon/accounts/auto-assign-slots'), 'raccoonAutoAssignSlots 应调用 auto-assign-slots');

  await api.raccoonDeleteSelected(null);
  assert.ok(posts.some(p => p.url === '/raccoon/accounts/delete-batch'), 'raccoonDeleteSelected 应调用 delete-batch');

  api.RACCOON_FILTERS.status = 'disabled';
  api.renderRaccoonAccounts(racOv);
  assert.deepEqual(api.raccoonScopeUids(), {uids: ['rc-2'], selected: false});
  api.clearRaccoonFilters();
  assert.deepEqual(api.raccoonScopeUids(), {uids: ['rc-1', 'rc-2'], selected: false});

  console.log('raccoon UI assertions passed');
})();
