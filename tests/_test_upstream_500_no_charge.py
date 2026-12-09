# -*- coding: utf-8 -*-
"""无业务码的上游 500：不记账号故障，60 秒后后台刷新该账号凭证。

钉住意图，而不是重写整个 open_upstream：
1. 500 分支先区分 code is None；
2. 无 code 时不 charge_account、不打 fails；
3. 分流到 schedule_500_token_refresh，Timer 60s；
4. 回调里走 account.refresh() + account.save(ACCOUNTS_DIR)（与手动刷新同一路径）。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

src = open(os.path.join(ROOT, 'wb_proxy.py'), encoding='utf-8').read()
PASS = FAIL = 0


def check(label, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  [PASS] ' + label)
    else:
        FAIL += 1
        print('  [FAIL] ' + label)

branch = src[src.find('if exc.code >= 500:'):src.find('Same leak as the 400 branch')]
check('500 分支区分无业务码', 'if code is None:' in branch)
check('无业务码 500 不 charge_account',
      'if code is None:' in branch and
      branch.find('if code is None:') < branch.find('charge_account(account, "HTTP %d" % exc.code', branch.find('if code is None:')))
check('有业务码 500 仍记账号', 'charge_account(account, "HTTP %d" % exc.code' in branch)
check('无业务码分流到延迟刷新', 'schedule_500_token_refresh(account)' in branch)
check('日志明确不记账号', 'not charging account' in branch)

helper = src[src.find('def schedule_500_token_refresh(account):'):
             src.find('max_attempts = ', src.find('def schedule_500_token_refresh(account):'))]
check('延迟 60 秒', 'threading.Timer(60.0, _do_refresh)' in helper)
check('Timer 后台线程', 'timer.daemon = True' in helper)
check('刷新走账号 refresh()', 'account.refresh()' in helper)
check('落盘走 account.save(ACCOUNTS_DIR)', 'account.save(ACCOUNTS_DIR)' in helper)
check('同账号 5 分钟去重', 'now + 300.0' in helper)

print('PASS=%d FAIL=%d' % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
