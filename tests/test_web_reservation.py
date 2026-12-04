import unittest
from datetime import datetime, timezone
from scripts import dispatch


class TestWebReservation(unittest.TestCase):
    def test_github_and_web_share_exact_task_without_double_assignment(self):
        web = ('simplify', 'lot-004', 'initial')
        native = ('simplify', 'lot-001', 'initial')
        ticket = 'a' * 32
        def reserve(candidate, target, lookup):
            self.assertEqual((candidate, target, lookup), (ticket, 'simplify', True))
            return web
        def issue(n, body):
            return dict(number=n, title='[agent] simplify', body=body, user={'login': f'user{n}'})
        ledger = {'assignments': {}}
        issues = [issue(1, ''), issue(2, 'Mission-Web: ' + ticket), issue(3, 'Mission-Web: ' + ticket)]
        dispatch.reconcile(ledger, issues, [], [web, native], datetime.now(timezone.utc), 'main', None, None, reserve)
        self.assertEqual(ledger['assignments']['1']['unit'], native[1])
        self.assertEqual(ledger['assignments']['2']['unit'], web[1])
        self.assertNotIn('3', ledger['assignments'])

    def test_unknown_ticket_does_not_assign_another_lot(self):
        issue = dict(number=1, title='[agent] next', body='Mission-Web: ' + 'b' * 32, user={'login':'external'})
        ledger = {'assignments': {}}
        dispatch.reconcile(ledger, [issue], [], [('simplify','lot-001','initial')], datetime.now(timezone.utc),
                           'main', None, None, lambda *args: None)
        self.assertFalse(ledger['assignments'])
