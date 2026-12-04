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

    def test_released_ticket_returns_same_lot_to_its_first_account_only(self):
        web = ('simplify', 'lot-004', 'initial')
        ticket = 'c' * 32
        def reserve(candidate, target, lookup):
            self.assertEqual((candidate, target, lookup), (ticket, 'simplify', True))
            return web
        def issue(n, login):
            return dict(number=n, title='[agent] simplify', body='Mission-Web: ' + ticket, user={'login': login})
        def ledger(status):
            return {'assignments': {'1': dict(owner='Author', unit=web[1], mission=web[0], basis=web[2], status=status,
                                              pr=7, web_ticket=ticket, assigned_at='2026-09-01T10:00:00Z',
                                              expires_at='2099-01-01T00:00:00Z')}}
        def run(book, issues):
            dispatch.reconcile(book, issues, [], [web], datetime.now(timezone.utc), 'main',
                               lambda pr, record: True, lambda pr, now: False, reserve)
            return book['assignments']
        # A closed PR released the claim: the same account gets the same lot back, once.
        rows = run(ledger('released'), [issue(2, 'someone-else'), issue(3, 'author'), issue(4, 'author')])
        self.assertNotIn('2', rows)
        self.assertEqual((rows['3']['unit'], rows['3']['status'], rows['3']['web_ticket']), (web[1], 'active', ticket))
        self.assertNotIn('4', rows)
        # A merged contribution keeps its ticket spent, including for its author.
        self.assertEqual(list(run(ledger('done'), [issue(3, 'author')])), ['1'])

    def test_released_ticket_cannot_claim_a_replacement_web_lease(self):
        ticket = 'e' * 32
        web = ('simplify', 'lot-004', 'initial')
        issue = dict(number=2, title='[agent] next', body='Mission-Web: ' + ticket, user={'login': 'author'})
        original = dict(owner='author', unit=web[1], mission=web[0], basis=web[2], status='released',
                        pr=7, web_ticket=ticket)
        for previous, replacement in (
            (original, ('simplify', 'lot-008', 'initial')),
            (original, ('red-team', 'lot-004', 'source')),
            (dict(original, mission='cross-check', unit='packet', basis='previous'),
             ('cross-check', 'packet', 'current')),
        ):
            with self.subTest(replacement=replacement):
                book = {'assignments': {'1': previous.copy()}}
                dispatch.reconcile(book, [issue], [], [replacement], datetime.now(timezone.utc), 'main',
                                   None, None, lambda *args: replacement)
                self.assertEqual(book['assignments'], {'1': previous})

    def test_expired_web_lease_cannot_be_resumed(self):
        ticket = 'd' * 32
        book = {'assignments': {'1': dict(owner='author', unit='lot-004', mission='simplify', basis='initial',
                                          status='released', pr=7, web_ticket=ticket)}}
        issue = dict(number=2, title='[agent] simplify', body='Mission-Web: ' + ticket, user={'login': 'author'})
        dispatch.reconcile(book, [issue], [], [('simplify', 'lot-004', 'initial')], datetime.now(timezone.utc),
                           'main', None, None, lambda *args: None)
        self.assertEqual(list(book['assignments']), ['1'])

