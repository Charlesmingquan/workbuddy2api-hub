/* 互备模型表命中时，请求列表模型栏必须渲染「对外名 xxx」后缀。 */
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');
assert.ok(html.includes('r.unified_name'), 'recent row must read unified_name');
assert.ok(html.includes('对外名' + "'" + ' + esc(r.unified_name)'), 'recent model cell must render 对外名 suffix');
assert.ok(html.includes('（对外名 '), 'detail modal must render unified name');
console.log('unified name badge assertions passed');
