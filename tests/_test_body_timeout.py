# -*- coding: utf-8 -*-
"""上游正文响应超时：全局 + effort / model / model|effort 覆盖与优先级。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wb_settings as S  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  [PASS] ' + label)
    else:
        FAIL += 1
        print('  [FAIL] ' + label + ('  ' + str(extra) if extra else ''))


d = tempfile.mkdtemp(prefix='wb-body-timeout-')
check('默认 300', S.body_timeout_seconds(d) == 300, S.body_timeout_seconds(d))
S.set_upstream_config(d, {'body_timeout_seconds': 300,
                          'body_timeout_by_effort': {'high': 420},
                          'body_timeout_by_model': {'hy4flash-free': 180},
                          'body_timeout_by_model_effort': {'hy4flash-free|max': 600}})

check('全局 300', S.body_timeout_seconds(d) == 300)
check('effort high -> 420', S.body_timeout_seconds(d, 'other', 'high') == 420)
check('model -> 180', S.body_timeout_seconds(d, 'hy4flash-free', 'low') == 180)
check('model|max -> 600', S.body_timeout_seconds(d, 'hy4flash-free', 'max') == 600)
check('大小写不敏感', S.body_timeout_seconds(d, 'HY4FLASH-FREE', 'MAX') == 600)
check('-sg 后缀回退 model 表',
      S.body_timeout_seconds(d, 'hy4flash-free-sg', 'low') == 180)

try:
    S.validate_upstream_patch({'body_timeout_by_model': {'x': 0}})
    check('拒绝 0 秒', False)
except ValueError:
    check('拒绝 0 秒', True)
try:
    S.validate_upstream_patch({'body_timeout_by_model_effort': {'x': '10'}})
    check('拒绝字符串秒数', False)
except ValueError:
    check('拒绝字符串秒数', True)

# 空表要能清空旧覆盖（整表替换，不是深度合并）
S.set_upstream_config(d, {'body_timeout_by_effort': {},
                          'body_timeout_by_model': {},
                          'body_timeout_by_model_effort': {}})
check('清空后 effort 回全局', S.body_timeout_seconds(d, 'other', 'high') == 300)
check('清空后 model 回全局', S.body_timeout_seconds(d, 'hy4flash-free', 'low') == 300)

print('PASS=%d FAIL=%d' % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
