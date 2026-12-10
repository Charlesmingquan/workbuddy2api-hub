/* 传统布局的版本（视图）切换。
 *
 * 账号列表、「当前禁用」与签到记录都按 window.VIEW_REALM 过滤。原来账号页页头有
 * 横向版本按钮，现在改为顶栏「视图」下拉：内容与网关默认出口一致（国际版 /
 * 国内版 / CodeArts / 小浣熊），行为与被移除的按钮一致（switchViewRealm）。
 *
 * 钉住：结构（下拉存在、四选项、旧按钮已删除）+ 同步（setViewRealm 更新下拉）。
 *
 * Run with Node: node tests/_test_accounts_realm_switch.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');

const html = dashboardHtml();
const script = dashboardScript();

assert.ok(html.includes('id="headerViewPill"') &&
          html.includes('id="headerViewToggle"') &&
          html.includes('id="headerViewMenu"'),
  '顶栏缺少「视图」下拉');
assert.ok(!html.includes('id="accountsRealmSwitch"'),
  '账号页头部旧的横向版本按钮应删除');
assert.ok(/id="headerViewToggle"[^>]*title="切换当前查看版本"/.test(html),
  '视图下拉 title 应为切换当前查看版本');

const viewMenu = html.slice(html.indexOf('id="headerViewMenu"'),
                            html.indexOf('</div>', html.indexOf('id="headerViewMenu"')));
for(const realm of ['intl', 'cn', 'codearts', 'raccoon']){
  assert.ok(viewMenu.includes('data-realm="' + realm + '"'),
    '视图下拉缺少 ' + realm + ' 选项');
}

assert.ok(/function setViewRealm\(r\)\{[\s\S]{0,200}window\.syncHeaderViewPill\(\)/.test(script),
  'setViewRealm 应同步顶栏视图下拉');
assert.ok(/menu\.addEventListener\('click'[\s\S]{0,400}switchViewRealm\(item\.getAttribute\('data-realm'\)\)/.test(script),
  '视图下拉点击应调用 switchViewRealm');
assert.ok(html.includes("'视图': 'View'"), 'DICT 缺少「视图」英文词条');

const pageAccountsStart = html.indexOf('<div id="pageAccounts"');
const pageAccountsEnd = html.indexOf('</div><!-- /pageAccounts -->', pageAccountsStart);
assert.ok(pageAccountsStart > 0 && pageAccountsEnd > pageAccountsStart, '找不到 #pageAccounts');
const pageAccountsHtml = html.slice(pageAccountsStart, pageAccountsEnd);
const nextAccountsSwitchAt = pageAccountsHtml.indexOf('id="nextAccountsRealmSwitch"');
assert.ok(nextAccountsSwitchAt > 0, '账号页缺少新版 #nextAccountsRealmSwitch 分段开关');
const nextAccountsSwitchBlock = pageAccountsHtml.slice(
  nextAccountsSwitchAt, pageAccountsHtml.indexOf('</div>', nextAccountsSwitchAt));
for(const realm of ['intl', 'cn', 'codearts', 'raccoon']){
  assert.ok(new RegExp('data-realm="' + realm + '"[^>]*onclick="switchViewRealm\\(\'' + realm + '\'\\)"')
              .test(nextAccountsSwitchBlock),
    '账号页 #nextAccountsRealmSwitch 缺少 ' + realm + ' 切换按钮');
}

console.log('header view switch assertions passed');
