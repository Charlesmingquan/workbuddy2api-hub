"""Realtime credit deduction hook: switch, idempotency and shared Go/Python path."""
import os, sys, tempfile, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'backend'))
import wb_settings, wb_usage_events

class FakeAccount(object):
    def __init__(self): self.spent = []
    def consume_credit(self, amount): self.spent.append(amount)

class FakePool(object):
    def __init__(self, account): self.account = account
    def get(self, uid): return self.account

class FakeApp(object):
    pass

tmp = tempfile.mkdtemp(prefix='wb-realtime-credit-')
app = FakeApp(); app.ACCOUNTS_DIR = tmp
account = FakeAccount(); app.POOL = FakePool(account)
wb_usage_events.initialize(app)

wb_settings.set_realtime_credit_deduct(tmp, False)
row = {'credit': 12.5, 'outcome': 'completed'}
assert wb_usage_events.apply_credit_to_account(account, row) is False
assert account.spent == []
assert not row.get('credit_applied')

wb_settings.set_realtime_credit_deduct(tmp, True)
assert wb_usage_events.apply_credit_to_account(account, row) is True
assert account.spent == [12.5]
assert row['credit_applied'] is True
assert row['credit_source'] == 'upstream_response'

# idempotent: Go policy observer may see the same ledger row again
assert wb_usage_events.apply_credit_to_account(account, row) is False
assert account.spent == [12.5]

# failed/unknown outcomes and bogus values never touch the balance
for bad in ({'credit': 3, 'outcome': 'failed'},
            {'credit': 3, 'outcome': 'completed', 'error': True},
            {'credit': 99999, 'outcome': 'completed'}):
    assert wb_usage_events.apply_credit_to_account(account, bad) is False
assert account.spent == [12.5]

print('PASS realtime credit hook')
