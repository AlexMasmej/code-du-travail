import unittest
from datetime import datetime, timedelta, timezone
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

    WEB = ('simplify', 'lot-004', 'initial')
    ASSIGNED = datetime(2026, 9, 1, 10, tzinfo=timezone.utc)
    # The web store identifies a lease by its expiry, in milliseconds. This one was opened an hour
    # before the first GitHub assignment.
    LEASE = int((ASSIGNED - timedelta(hours=1) + dispatch.LEASE).timestamp() * 1000)

    def record(self, ticket, **changes):
        row = dict(owner='Author', owner_id=41, unit=self.WEB[1], mission=self.WEB[0], basis=self.WEB[2],
                   status='released', pr=7, web_ticket=ticket, web_expires=self.LEASE,
                   assigned_at=dispatch.utc_string(self.ASSIGNED),
                   expires_at=dispatch.utc_string(self.ASSIGNED + dispatch.LEASE))
        row.update(changes)
        # None drops a field an older ledger did not have; a claim without PR keeps pr=None.
        return {key: value for key, value in row.items() if value is not None or key == 'pr'}

    def resume(self, book, issues, claim, author_id=None, tasks=None, pulls=()):
        dispatch.reconcile(book, issues, pulls, tasks or [self.WEB], self.ASSIGNED + timedelta(hours=2), 'main',
                           lambda pr, record: True, lambda pr, now: False, lambda *args: claim, author_id)
        return book['assignments']

    @staticmethod
    def request(number, ticket, login, user_id, title='[agent] simplify'):
        user = {'login': login} if user_id is None else {'login': login, 'id': user_id}
        return dict(number=number, title=title, body='Mission-Web: ' + ticket, user=user)

    def test_released_ticket_returns_same_lot_to_its_first_account_only(self):
        ticket = 'c' * 32
        claim = self.WEB + (self.LEASE,)
        # A closed PR released the claim. The login "Author" now belongs to another account, the
        # original account was renamed, and a request without a numeric id cannot be verified.
        issues = [self.request(2, ticket, 'Author', 99), self.request(3, ticket, 'author', None),
                  self.request(4, ticket, 'renamed', 41), self.request(5, ticket, 'renamed', 41)]
        rows = self.resume({'assignments': {'1': self.record(ticket)}}, issues, claim)
        self.assertEqual(sorted(rows), ['1', '4'])
        resumed = {key: rows['4'][key] for key in ('owner', 'owner_id', 'unit', 'status', 'web_ticket', 'web_expires')}
        self.assertEqual(resumed, dict(owner='renamed', owner_id=41, unit=self.WEB[1], status='active',
                                       web_ticket=ticket, web_expires=self.LEASE))
        # A claim still active, in review or merged keeps its ticket spent, including for its author.
        first = dict(self.request(1, ticket, 'Author', 41), title='[agent] simplify')
        opened = dispatch.utc_string(self.ASSIGNED + timedelta(hours=1))
        pull = dict(number=7, body='Closes #1', base={'ref': 'main'}, head={'sha': 'a' * 40}, user={'login': 'Author'},
                    created_at=opened, updated_at=opened, state='open')
        for status, issues, pulls in (('active', [first], []), ('review', [first], [pull]), ('done', [], [])):
            with self.subTest(status=status):
                book = {'assignments': {'1': self.record(ticket, status=status, pr=7 if pulls or status == 'done' else None)}}
                rows = self.resume(book, issues + [self.request(4, ticket, 'Author', 41)], claim, pulls=pulls)
                self.assertEqual((list(rows), rows['1']['status']), (['1'], status))

    def test_released_ticket_cannot_claim_a_replacement_web_lease(self):
        ticket = 'e' * 32
        for previous, replacement in (
            (self.record(ticket), ('simplify', 'lot-008', 'initial')),
            (self.record(ticket), ('red-team', 'lot-004', 'source')),
            (self.record(ticket, mission='cross-check', unit='packet', basis='previous'),
             ('cross-check', 'packet', 'current')),
        ):
            with self.subTest(replacement=replacement):
                book = {'assignments': {'1': dict(previous)}}
                issue = self.request(2, ticket, 'Author', 41, title='[agent] next')
                rows = self.resume(book, [issue], replacement + (self.LEASE,), tasks=[replacement])
                self.assertEqual(rows, {'1': previous})

    def test_same_task_under_a_new_lease_cannot_be_resumed(self):
        ticket = 'f' * 32
        issue = self.request(2, ticket, 'Author', 41)
        # The original lease expired and was purged, then the ticket drew the same task again.
        later = self.LEASE + int(timedelta(days=5).total_seconds() * 1000)
        for claim in (self.WEB + (later,), self.WEB + (None,), self.WEB, self.WEB + ('soon',)):
            with self.subTest(claim=claim):
                book = {'assignments': {'1': self.record(ticket)}}
                self.assertEqual(list(self.resume(book, [issue], claim)), ['1'])
        book = {'assignments': {'1': self.record(ticket)}}
        self.assertEqual(self.resume(book, [issue], self.WEB + (self.LEASE,))['2']['unit'], self.WEB[1])

    def test_older_record_needs_its_author_and_a_lease_that_predates_it(self):
        ticket = 'a' * 31 + 'b'
        issue = self.request(2, ticket, 'renamed', 41)
        claim = self.WEB + (self.LEASE,)
        def older():
            # Written before the ledger kept the account id and the web lease.
            return {'assignments': {'1': self.record(ticket, owner_id=None, web_expires=None)}}
        asked = []
        def author(number):
            asked.append(number)
            return 41
        rows = self.resume(older(), [issue], claim, author)
        self.assertEqual((asked, rows['1']['owner_id'], rows['2']['unit']), (['1'], 41, self.WEB[1]))
        # Another account, an author that can no longer be read, or no way to ask: the claim waits.
        for lookup in (lambda number: 99, lambda number: None, None):
            with self.subTest(lookup=lookup):
                self.assertEqual(list(self.resume(older(), [issue], claim, lookup)), ['1'])
        # A lease opened after the first assignment cannot be the one that assignment came from.
        replaced = int((self.ASSIGNED + timedelta(days=4) + dispatch.LEASE).timestamp() * 1000)
        self.assertEqual(list(self.resume(older(), [issue], self.WEB + (replaced,), author)), ['1'])

    def test_expired_web_lease_cannot_be_resumed(self):
        ticket = 'd' * 32
        book = {'assignments': {'1': self.record(ticket)}}
        # The store answers 410 for an expired lease, which the dispatcher reads as no reservation.
        self.assertEqual(list(self.resume(book, [self.request(2, ticket, 'Author', 41)], None)), ['1'])
