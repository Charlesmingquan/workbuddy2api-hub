/* 上游正文响应超时：设置卡片与保存入口必须存在。 */
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');
const script = html;
for(const id of ['setBodyTimeout','setBodyTimeoutLow','setBodyTimeoutMedium',
                 'setBodyTimeoutHigh','setBodyTimeoutMax','setBodyTimeoutModels',
                 'setBodyTimeoutCross']){
  assert.ok(html.includes('id="' + id + '"'), '缺少 #' + id);
}
assert.ok(html.includes('上游正文响应超时'));
assert.ok(/onclick="saveBodyTimeout\(this\)"/.test(html));
assert.ok(html.includes('body_timeout_by_model_effort'));
assert.ok(html.includes('body_timeout_by_effort'));
console.log('body timeout UI assertions passed');
