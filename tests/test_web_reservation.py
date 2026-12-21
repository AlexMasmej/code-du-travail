import unittest
from unittest.mock import patch
import urllib.error
import json
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from scripts import dispatch
from scripts.prepare_site import prepare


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

    def test_web_provider_failure_breaks_only_that_mode_for_current_pass(self):
        task = ("simplify", "lot-004", "initial")
        with patch("scripts.dispatch.web_reservation", side_effect=[dispatch.WebReservationUnavailable("HTTP 503"), task,
                                                                    dispatch.WebReservationUnavailable("HTTP 503"), task]) as call:
            reserve = dispatch.reservation_for_pass()
            self.assertIsNone(reserve("a" * 32, "simplify", False))
            for _ in range(1000):
                self.assertIsNone(reserve("b" * 32, "simplify", False))
            self.assertEqual(call.call_count, 1)
            self.assertEqual(reserve("c" * 32, "simplify", True), task)
            self.assertIsNone(reserve("d" * 32, "simplify", True))
            self.assertIsNone(reserve("e" * 32, "simplify", True))
            self.assertEqual(call.call_count, 3)
            self.assertEqual(dispatch.reservation_for_pass()("f" * 32, "simplify", False), task)

    def test_absence_does_not_trip_the_provider_circuit(self):
        absent = urllib.error.HTTPError("https://codedutravail.tech/api/mission", 404, "absent", None, None)
        with patch("scripts.dispatch.urllib.request.urlopen", side_effect=absent) as call:
            reserve = dispatch.reservation_for_pass()
            self.assertIsNone(reserve("a" * 32, "simplify", True))
            self.assertIsNone(reserve("b" * 32, "simplify", True))
            self.assertEqual(call.call_count, 2)
        unavailable = urllib.error.HTTPError("https://codedutravail.tech/api/mission", 503, "stale", None, None)
        with patch("scripts.dispatch.urllib.request.urlopen", side_effect=unavailable) as call:
            reserve = dispatch.reservation_for_pass()
            self.assertIsNone(reserve("a" * 32, "simplify", False))
            self.assertIsNone(reserve("b" * 32, "simplify", False))
            self.assertEqual(call.call_count, 1)

    def test_unknown_ticket_does_not_assign_another_lot(self):
        issue = dict(number=1, title='[agent] next', body='Mission-Web: ' + 'b' * 32, user={'login':'external'})
        ledger = {'assignments': {}}
        dispatch.reconcile(ledger, [issue], [], [('simplify','lot-001','initial')], datetime.now(timezone.utc),
                           'main', None, None, lambda *args: None)
        self.assertFalse(ledger['assignments'])

    def test_published_inventory_counts_integrated_files_independently_of_the_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'corpus/articles').mkdir(parents=True)
            (root / 'contributions/simplify').mkdir(parents=True)
            (root / 'docs').mkdir()
            (root / 'AGENT.md').write_text('Guide')
            (root / 'docs/review.md').write_text('Revue')
            (root / 'corpus/units.json').write_text(json.dumps([
                {'id': 'lot-004', 'article_ids': ['LEGIARTI1']},
                {'id': 'lot-008', 'article_ids': ['LEGIARTI2']},
            ]))
            (root / 'corpus/manifest.json').write_text(json.dumps({'unit_count': 2, 'article_count': 2}))
            for number, unit in enumerate(('lot-004', 'lot-008'), 1):
                (root / 'corpus/articles' / (unit + '.json')).write_text(json.dumps([
                    {'id': f'LEGIARTI{number}', 'number': f'L{number}'},
                ]))
            (root / 'contributions/simplify/lot-004.json').write_text(json.dumps({'sections': [{'text': 'Règle.'}]}))
            prepare(root, source_commit='a' * 40)
            inventory = json.loads((root / 'dist/data/assignment-inventory.json').read_text())
            self.assertEqual(inventory, {'schema': 1, 'source_commit': 'a' * 40,
                'units': ['lot-004', 'lot-008'], 'integrated_simplify': ['lot-004']})


HANDLER_SCENARIOS = r"""
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { createMissionHandler } from './mission.mjs';
import { BlobPreconditionFailedError } from '@vercel/blob';

const now = Date.parse('2026-12-07T12:00:00Z');
const stamp = new Date(now).toISOString();
const ticketA = 'a'.repeat(32), ticketB = 'b'.repeat(32);
const hash = value => createHash('sha256').update(value).digest('hex');
const simple = unit => ({ mission: 'simplify', unit, basis: 'initial' });
const cross = unit => ({ mission: 'cross-check', unit, basis: 'cross-' + unit });
const grant = (unit, status, extra = {}) => ({ ...simple(unit), status, owner: 'private-owner',
  expires_at: new Date(now + 100000).toISOString(), ...extra });

function fixture({ units = ['lot-004'], integrated = [], candidates = [simple('lot-004')],
  assignments = {}, leases = {}, protectedTasks = [], parallel = false, missing = false,
  index = true, inventory = true, ledgerStamp = stamp, observationStamp = stamp } = {}) {
  const state = { leases: structuredClone(leases), revision: 1, exists: !missing,
    reads: 0, writes: 0, commits: 0, conflicts: 0 };
  let release;
  const barrier = new Promise(resolve => { release = resolve; });
  const ledger = { updated_at: ledgerStamp, assignments, ...(index ? { open_contributions: {
    schema: 1, observed_at: observationStamp, complete: true, entries: protectedTasks
  } } : {}) };
  const getBlob = async (path, options) => {
    assert.equal(path, 'missions/leases-v1.json');
    assert.equal(options.useCache, false);
    assert.equal(options.headers['Accept-Encoding'], 'identity');
    const snapshot = JSON.stringify(state.leases), etag = '"' + state.revision + '"';
    const exists = state.exists;
    if (parallel && ++state.reads <= 2) {
      if (state.reads === 2) release();
      await barrier;
    }
    return exists ? { blob: { etag }, stream: new Response(snapshot).body } : null;
  };
  const putBlob = async (path, content, options) => {
    state.writes++;
    assert.equal(path, 'missions/leases-v1.json');
    assert.equal(options.access, 'private');
    assert.equal(options.addRandomSuffix, false);
    if (state.exists ? options.ifMatch !== '"' + state.revision + '"' : options.allowOverwrite !== false) {
      state.conflicts++;
      throw new BlobPreconditionFailedError('CAS conflict');
    }
    state.leases = JSON.parse(content);
    state.exists = true;
    state.revision++;
    state.commits++;
  };
  const fetcher = async address => {
    const path = new URL(address).pathname;
    let data;
    if (path === '/data/web-missions.json') data = candidates;
    else if (path.endsWith('/queue/assignments.json')) data = ledger;
    else if (path === '/data/assignment-inventory.json') {
      if (!inventory) return new Response('', { status: 404 });
      data = { schema: 1, source_commit: 'a'.repeat(40), units, integrated_simplify: integrated };
    } else if (path.startsWith('/data/articles/')) data = [{ id: 'LEGIARTI1', text: 'Source.' }];
    else if (path.startsWith('/data/cross-check/')) data = { questions: ['Comparer les règles.'], sources: [] };
    else throw Error('Unexpected network request: ' + address);
    return new Response(JSON.stringify(data));
  };
  const handler = createMissionHandler({ getBlob, putBlob, fetcher, clock: () => now, pause: async () => {} });
  const request = async address => {
    const response = { statusCode: 200, headers: {},
      setHeader(key, value) { this.headers[key] = value; },
      status(value) { this.statusCode = value; return this; },
      json(value) { this.body = value; return this; },
      send(value) { this.body = value; return this; },
      end(value) { this.body = value; return this; }
    };
    await handler({ method: 'GET', url: address }, response);
    return response;
  };
  return { state, request };
}
const inspect = mission => '/api/mission?action=lookup&availability=1&ticket=' + '0'.repeat(32) + '&format=json&mission=' + mission;
const claim = (ticket, mission = 'next') => '/api/mission?format=json&ticket=' + ticket + '&mission=' + mission;

switch (process.argv[2]) {
  case 'scope': {
    const v2 = { ...simple('lot-004'), basis: 'shorten-' + 'b'.repeat(64) };
    const pool = { integrated: [v2.unit], candidates: [cross('inter-one'), v2],
      assignments: { 1: grant(v2.unit, 'done') } };
    const next = fixture(pool);
    assert.equal((await next.request(inspect('next'))).body.counts.integrated, 1);
    assert.equal((await next.request(claim(ticketA))).body.basis, v2.basis);
    assert.equal((await next.request(claim(ticketA))).body.basis, v2.basis);
    assert.equal((await next.request(claim(ticketB, 'simplify'))).statusCode, 409);
    for (const status of ['done', 'active', 'review']) {
      const blocked = fixture({ ...pool, assignments: { ...pool.assignments, 2: { ...v2, status } } });
      assert.equal((await blocked.request(claim(ticketB, 'simplify'))).statusCode, 409);
    }
    const stale = fixture({ ...pool, integrated: [] });
    assert.equal((await stale.request(claim(ticketB, 'simplify'))).statusCode, 409);
    const f = fixture({ units: ['lot-004', 'lot-008', 'lot-012', 'lot-016', 'lot-999'],
      integrated: ['lot-004'], candidates: [simple('lot-004'), simple('lot-008'), simple('lot-012'), simple('lot-016'), cross('inter-one')],
      assignments: { 1: grant('lot-004', 'released'), 2: grant('lot-008', 'review'), 3: grant('lot-012', 'active') },
      leases: { old: { ...simple('lot-016'), expires: now + 100000 } } });
    const r = await f.request(inspect('simplify'));
    assert.equal(r.statusCode, 200);
    assert.deepEqual(r.body.counts, { total_units: 5, integrated: 1, review: 1, preparing: 1, reserved_web: 1, free: 1 });
    assert.equal(r.body.available_by_mission.simplify, 0);
    assert.equal(r.body.offered_mission, null);
    assert(!r.body.message.startsWith('Tous les lots sont attribués'));
    assert(r.body.message.includes('parcours Web'));
    assert.equal((await f.request(inspect('next'))).body.offered_mission, null);
    const defaultClaim = await f.request(claim(ticketA));
    assert.equal(defaultClaim.statusCode, 409);
    assert.equal(defaultClaim.body.github_request_url, r.body.github_request_url);
    assert(defaultClaim.body.alternatives.some(a => a.mission === 'cross-check'));
    assert.equal(f.state.writes, 0);
    // A native free lot must remain reachable even if every Web pool is empty.
    const native = fixture({ units: ['lot-004', 'lot-001'], candidates: [simple('lot-004')],
      assignments: { 1: grant('lot-004', 'review') } });
    const emptyWeb = await native.request(claim(ticketA, 'simplify'));
    assert.equal(emptyWeb.statusCode, 409);
    assert.equal(emptyWeb.body.counts.free, 1);
    assert.equal(emptyWeb.body.alternatives.length, 0);
    const request = new URL(emptyWeb.body.github_request_url);
    assert.equal(request.hostname, 'github.com');
    assert.equal(request.searchParams.get('title'), '[agent] simplify');
    assert(!request.searchParams.get('body').includes('Mission-Web:'));
    assert(!request.href.includes(ticketA));
    assert.equal(native.state.writes, 0);
    // A confirmed merge in a newer ledger precedes the asynchronous Pages build.
    const pendingPublication = fixture({ integrated: [], assignments: { 1: grant('lot-004', 'done') } });
    const merged = (await pendingPublication.request(inspect('simplify'))).body;
    assert.equal(merged.counts.integrated, 1);
    assert.equal(merged.counts.free, 0);
    assert.equal(merged.available_by_mission.simplify, 0);
    assert.equal(merged.github_request_url, null);
    assert.equal(pendingPublication.state.writes, 0);
    break;
  }
  case 'v2-availability': {
    const v2 = { ...simple('lot-004'), basis: 'shorten-' + 'b'.repeat(64) };
    const pool = { integrated: [v2.unit], candidates: [simple(v2.unit), v2] };
    const plain = url => url.replace('&format=json', '').replace('?format=json&', '?');
    const f = fixture(pool);
    for (const mission of ['simplify', 'next']) {
      const info = (await f.request(inspect(mission))).body;
      assert.equal(info.offered_mission, 'simplify');
      assert.equal(info.available_by_mission.simplify, 1);
      assert.equal(info.github_request_url, null);
      assert.match(info.message, /^V2/);
      const text = (await f.request(plain(inspect(mission)))).body;
      assert.match(text, /Fiches V2 à raccourcir sur le site · 1/);
      assert(!text.includes('Tous les lots sont attribués'));
    }
    assert.equal(f.state.writes, 0);
    assert.equal((await f.request(claim(ticketA))).body.basis, v2.basis);
    const receipt = (await f.request(plain(claim(ticketA)))).body;
    assert(receipt.includes(v2.basis));
    assert.match(receipt, /renvois entrants et sortants/);
    assert.match(receipt, /notes comprises/);
    assert.match(receipt, /cas courant et un cas limite/);
    assert.equal(f.state.writes, 1);
    // Exhaustion must never reserve a second ticket or include it in the GitHub request.
    for (const mission of ['simplify', 'next']) {
      for (const [url, status] of [[inspect(mission), 200], [claim(ticketB, mission), 409]]) {
        const response = await f.request(url);
        assert.equal(response.statusCode, status);
        assert.equal(response.body.offered_mission, null);
        assert.equal(response.body.available_by_mission.simplify, 0);
        const link = new URL(response.body.github_request_url);
        assert.equal(link.hostname, 'github.com');
        assert.equal(link.searchParams.get('title'), '[agent] simplify');
        assert.match(link.searchParams.get('body'), /V2/);
        assert(!link.searchParams.get('body').includes('Mission-Web:'));
        assert(!link.href.includes(ticketB));
        const text = await f.request(plain(url));
        assert.equal(text.statusCode, status);
        assert.match(response.body.message, /^V2/);
        assert(text.body.includes(response.body.message));
        assert(text.body.includes(link.href));
        assert(!text.body.includes('Tous les lots sont attribués'));
      }
    }
    for (const mission of ['red-team', 'cross-check']) {
      const r = await f.request(claim(ticketB, mission));
      assert.equal(r.statusCode, 409);
      assert.equal(r.body.github_request_url, null);
    }
    assert.equal(f.state.writes, 1);
    const audit = fixture({ integrated: [v2.unit], candidates: [cross('inter-one')] });
    const waiting = (await audit.request(claim(ticketB, 'simplify'))).body;
    assert(waiting.github_request_url);
    assert.equal(waiting.alternatives[0].mission, 'cross-check');
    assert.equal(audit.state.writes, 0);
    assert.equal((await audit.request(claim(ticketB))).body.mission, 'cross-check');
    break;
  }
  case 'initial-priority': {
    const f = fixture({ units: ['lot-004', 'lot-001'],
      candidates: [simple('lot-004'), ...Array.from({ length: 2000 }, (_, i) => cross('inter-' + i))] });
    const inspection = await f.request(inspect('next'));
    assert.equal(inspection.body.offered_mission, 'simplify');
    assert.equal(f.state.writes, 0);
    // Explicit mission requests and an already allocated receipt are respected.
    const audit = await f.request(claim(ticketB, 'cross-check'));
    assert.equal(audit.statusCode, 200);
    assert.equal(audit.body.mission, 'cross-check');
    const chosen = await f.request(claim(ticketA));
    assert.equal(chosen.statusCode, 200);
    assert.equal(chosen.body.unit, 'lot-004');
    assert.equal(chosen.body.mission, 'simplify');
    const third = await f.request(claim('c'.repeat(32)));
    assert.equal(third.statusCode, 409);
    assert.equal(third.body.counts.free, 1);
    assert.equal(new URL(third.body.github_request_url).searchParams.get('title'), '[agent] simplify');
    assert.equal(f.state.commits, 2);
    assert.deepEqual((await f.request(claim(ticketB))).body, audit.body);
    assert.equal(f.state.commits, 2);
    break;
  }
  case 'expired': {
    const expired = new Date(now - 1000).toISOString();
    const f = fixture({ units: ['lot-004', 'lot-008', 'lot-012', 'lot-016'], integrated: ['lot-016'],
      candidates: ['lot-004', 'lot-008', 'lot-012', 'lot-016'].map(simple),
      assignments: { 1: grant('lot-008', 'active', { expires_at: expired }),
        2: grant('lot-012', 'review', { expires_at: expired }), 3: grant('lot-016', 'released') },
      leases: { expired: { ...simple('lot-004'), expires: now - 1 } } });
    const status = (await f.request(inspect('simplify'))).body;
    assert.deepEqual(status.counts, { total_units: 4, integrated: 1, review: 1, preparing: 1, reserved_web: 0, free: 1 });
    assert.deepEqual(status.expiry, { scope: 'first_simplification_units', web_expired: 1, active_deadline_passed: 1, review_deadline_passed: 1 });
    const result = await f.request(claim(ticketA, 'simplify'));
    assert.equal(result.statusCode, 200);
    assert.equal(result.body.unit, 'lot-004');
    assert.equal(f.state.commits, 1);
    break;
  }
  case 'exhausted': {
    const f = fixture({ units: ['lot-004', 'lot-008', 'lot-012', 'lot-016'], integrated: ['lot-004'],
      candidates: ['lot-004', 'lot-008', 'lot-012', 'lot-016'].map(simple).concat([cross('inter-one'), cross('inter-two')]),
      assignments: { 1: grant('lot-004', 'released'), 2: grant('lot-008', 'review'), 3: grant('lot-012', 'active') },
      leases: { held: { ...simple('lot-016'), expires: now + 100000 } } });
    const r = await f.request(claim(ticketA, 'simplify'));
    assert.equal(r.statusCode, 409);
    assert(r.body.message.startsWith('Tous les lots sont attribués, 1 restent en revue.'));
    assert.equal(r.body.counts.free, 0);
    assert.equal(f.state.writes, 0);
    const alternative = r.body.alternatives.find(a => a.mission === 'cross-check');
    assert.equal(new URL(alternative.url).searchParams.get('ticket'), ticketA);
    const accepted = await f.request(alternative.url + '&format=json');
    assert.equal(accepted.statusCode, 200);
    assert.equal(accepted.body.mission, 'cross-check');
    assert.deepEqual((await f.request(claim(ticketA))).body, accepted.body);
    assert.equal((await f.request(claim(ticketA, 'simplify'))).statusCode, 409);
    assert.equal(f.state.commits, 1);
    break;
  }
  case 'parallel': {
    const f = fixture({ integrated: ['lot-004'], candidates: [cross('inter-one'), cross('inter-two')], parallel: true });
    const results = await Promise.all([f.request(claim(ticketA)), f.request(claim(ticketB))]);
    assert(results.every(r => r.statusCode === 200 && r.body.mission === 'cross-check'));
    assert.equal(new Set(results.map(r => r.body.unit)).size, 2);
    assert.equal(Object.keys(f.state.leases).length, 2);
    assert.equal(f.state.commits, 2);
    assert.equal(f.state.conflicts, 1);
    break;
  }
  case 'same-ticket': {
    const f = fixture({ candidates: [simple('lot-004'), cross('inter-one'), cross('inter-two')], parallel: true, missing: true });
    const results = await Promise.all([f.request(claim(ticketA)), f.request(claim(ticketA))]);
    assert(results.every(r => r.statusCode === 200));
    assert.deepEqual(results[0].body, results[1].body);
    assert.equal(results[0].body.mission, 'simplify');
    assert.equal(Object.keys(f.state.leases).length, 1);
    assert.equal(f.state.commits, 1);
    assert.equal(f.state.conflicts, 1);
    break;
  }
  case 'last-simplify': {
    const f = fixture({ candidates: [simple('lot-004'), cross('inter-one')], parallel: true });
    const results = await Promise.all([f.request(claim(ticketA, 'simplify')), f.request(claim(ticketB, 'simplify'))]);
    assert.deepEqual(results.map(r => r.statusCode).sort(), [200, 409]);
    assert.equal(f.state.commits, 1);
    const deferred = results.find(r => r.statusCode === 409);
    const alternative = deferred.body.alternatives.find(a => a.mission === 'cross-check');
    const accepted = await f.request(alternative.url + '&format=json');
    assert.equal(accepted.statusCode, 200);
    assert.equal(accepted.body.mission, 'cross-check');
    assert.equal(Object.keys(f.state.leases).length, 2);
    assert.equal(f.state.commits, 2);
    break;
  }
  case 'readonly': {
    const f = fixture({ candidates: [simple('lot-004'), cross('inter-one')],
      assignments: { 1: grant('lot-004', 'review') },
      leases: { 'private-reservation-key': { ...cross('inter-other'), expires: now + 100000 } } });
    for (const address of [inspect('next'), '/api/mission?action=availability&format=json']) {
      const r = await f.request(address);
      assert.equal(r.statusCode, 200);
      assert.equal(r.body.kind, 'availability');
      assert.equal(r.body.offered_mission, 'cross-check');
      assert(!JSON.stringify(r.body).includes('private-reservation-key'));
      assert(!JSON.stringify(r.body).includes('private-owner'));
      assert(!JSON.stringify(r.body).includes('lot-004'));
      assert(r.body.alternatives.every(a => !new URL(a.url).searchParams.has('ticket')));
    }
    assert.equal((await f.request('/api/mission?action=misspelled&ticket=' + ticketA)).statusCode, 400);
    assert.equal((await f.request('/api/mission?mission=&ticket=' + ticketA)).statusCode, 400);
    assert.equal((await f.request('/api/mission?action=lookup&ticket=' + ticketB)).statusCode, 404);
    assert.equal(f.state.writes, 0);
    break;
  }
  case 'stale-ledger': {
    const old = new Date(now - 31 * 60 * 1000).toISOString();
    const future = new Date(now + 2 * 60 * 1000).toISOString();
    for (const options of [{ ledgerStamp: old }, { observationStamp: old },
      { ledgerStamp: future }, { observationStamp: future }, { ledgerStamp: null }, { observationStamp: 'invalid' }]) {
      const f = fixture({ ...options, leases: { [hash(ticketA)]: { ...simple('lot-004'), expires: now + 100000 } } });
      for (const address of [inspect('next'), claim(ticketB)]) {
        const r = await f.request(address);
        assert.equal(r.statusCode, 503);
        assert.equal(r.headers['Retry-After'], '30');
      }
      assert.equal((await f.request(claim(ticketA))).statusCode, 200);
      assert.equal((await f.request('/api/mission?action=lookup&format=json&ticket=' + ticketA)).statusCode, 200);
      assert.equal((await f.request('/api/mission?action=lookup&format=json&ticket=' + ticketB)).statusCode, 404);
      assert.equal(f.state.writes, 0);
    }
    const fresh = fixture({ observationStamp: new Date(now - 29 * 60 * 1000).toISOString() });
    assert.equal((await fresh.request(claim(ticketB))).statusCode, 200);
    assert.equal(fresh.state.commits, 1);
    break;
  }
  case 'protected': {
    const f = fixture({ candidates: [cross('inter-held'), cross('inter-free')],
      protectedTasks: [{ mission: 'cross-check', unit: 'inter-held', pr: 462, head: 'c'.repeat(40), owner: 'external' }],
      leases: { old: { ...cross('inter-held'), expires: now - 1 } } });
    assert.equal((await f.request(inspect('next'))).body.available_by_mission['cross-check'], 1);
    assert.equal((await f.request(claim(ticketA, 'cross-check'))).body.unit, 'inter-free');
    const missing = fixture({ index: false });
    assert.equal((await missing.request(claim(ticketA))).statusCode, 503);
    assert.equal(missing.state.writes, 0);
    const existing = fixture({ index: false, inventory: false,
      leases: { [hash(ticketA)]: { ...cross('inter-held'), expires: now + 100000 } } });
    const receipt = await existing.request('/api/mission?action=lookup&format=json&ticket=' + ticketA);
    assert.equal(receipt.statusCode, 200);
    assert.equal(receipt.body.unit, 'inter-held');
    assert.equal(existing.state.writes, 0);
    break;
  }
  default: throw Error('Unknown scenario');
}
console.log(JSON.stringify({ scenario: process.argv[2], passed: true }));
"""


@unittest.skipUnless(shutil.which('node'), 'Les scénarios du handler nécessitent Node ; exécutés dans tests-techniques et Pages.')
class TestMissionHandler(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'api/mission.mjs', cls.root / 'mission.mjs')
        package = cls.root / 'node_modules/@vercel/blob'
        package.mkdir(parents=True)
        (package / 'package.json').write_text(json.dumps({'name': '@vercel/blob', 'type': 'module', 'exports': './index.mjs'}))
        (package / 'index.mjs').write_text('export class BlobPreconditionFailedError extends Error {}\n'
            'export const get = () => { throw Error("No live storage allowed"); };\n'
            'export const put = () => { throw Error("No live storage allowed"); };\n')
        (cls.root / 'scenarios.mjs').write_text(HANDLER_SCENARIOS)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def scenario(self, name):
        result = subprocess.run([shutil.which('node'), str(self.root / 'scenarios.mjs'), name],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)['passed'])

    def test_v2_availability_and_github_fallback_in_json_and_text(self):
        self.scenario('v2-availability')

    def test_generic_invitation_prioritizes_first_pass_even_under_large_audit_backlog(self):
        self.scenario('initial-priority')

    def test_free_global_lot_is_not_misreported_as_global_exhaustion(self):
        self.scenario('scope')

    def test_expired_web_hold_is_free_but_github_and_open_review_holders_remain_protected(self):
        self.scenario('expired')

    def test_exhausted_simplification_offers_cross_lot_without_silently_reserving_it(self):
        self.scenario('exhausted')

    def test_two_simultaneous_requests_survive_real_cas_conflict_without_duplicate(self):
        self.scenario('parallel')

    def test_simultaneous_same_ticket_is_idempotent_including_first_registry_creation(self):
        self.scenario('same-ticket')

    def test_two_requests_for_last_simplification_offer_distinct_cross_lot_to_second_agent(self):
        self.scenario('last-simplify')

    def test_availability_and_unknown_actions_cannot_write_or_disclose_reservation_keys(self):
        self.scenario('readonly')

    def test_orphan_open_pr_remains_protected_after_web_expiry_and_missing_index_fails_closed(self):
        self.scenario('protected')

    def test_stale_or_future_ledger_fails_closed_for_new_claims_but_preserves_existing_receipts(self):
        self.scenario('stale-ledger')
