# -*- coding: utf-8 -*-
"""签到错峰扩大 + 单次退避重试（源码意图钉子）。

- 09:00 批次失败集中在多账号 1~2 分钟并发；失败间隔正态复核：n=18，
  均值 16.1s / 中位 12s / σ=9.1s，偏度 0.76、峰度 0.12；5~10s 档 0% 失败、
  10~15s 档 17.2% → 把整批错峰窗口扩到 30~600s。
- 单个账号签到失败只允许“一次”退避重试（5~10s），避免把定时批次变成轰炸。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
src = open(os.path.join(ROOT, 'wb_scheduler.py'), encoding='utf-8').read()
PASS = FAIL = 0


def check(label, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  [PASS] ' + label)
    else:
        FAIL += 1
        print('  [FAIL] ' + label)

check('签到错峰窗口扩到 30~600s', 'random.uniform(30.0, 600.0)' in src)
check('仅国内版签到用宽错峰', 'wide_stagger = (run_checkin and acc.realm == "cn"' in src)
check('其它巡检保持 2~5s', 'else random.uniform(2.0, 5.0)' in src)
check('保留正态研究说明', '16.1s' in src and '17.2%' in src)
check('失败后单次重试判断',
      src.count('res = acc.checkin(trigger="scheduler")') == 2)
check('重试退避 5~10s', 'time.sleep(random.uniform(5.0, 10.0))' in src)
check('只重试瞬时错误',
      all(k in src for k in ('请求处理中', '稍后重试', 'Temporary failure', 'HTTP 429')))
check('禁封账号不重试',
      src.find('not getattr(acc, "account_banned", False)') <
      src.find('time.sleep(random.uniform(5.0, 10.0))'))

print('PASS=%d FAIL=%d' % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
