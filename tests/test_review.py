"""Regression tests for legal-evidence intake and exact-revision review."""
import base64
import json
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dispatch import digest
from orchestrator_gate import (WEBSITE_STATUS, check_assignment, check_basis, evaluate, main, owner_website_change,
                               resolve_pr, revision, signal_pr, verdict)
from validate_contribution import Invalid, load_json, red_team, simplify


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.articles = [{"id": key, "text": "chaque condition conserve tous ses effets éventuels"} for key in "AB"]
        self.draft = {
            "mission": "simplify", "unit": "lot",
            "sections": [{"article_ids": ["A", "B"], "text": "Conditions applicables."}],
            "cases": [{"kind": kind, "article_ids": ["A"], "facts": facts,
                       "source_outcome": "effet motivé", "draft_outcome": "effet motivé"}
                      for kind, facts in (("nominal", "cas ordinaire"), ("limite", "échéance exacte"))],
        }
        self.negative = {"mission": "red-team", "unit": "lot", "findings": [], "checks": [
            {"article_ids": ["A"], "facts": facts, "expected": "issue", "reasoning": "dérivation"}
            for facts in ("Échéance exacte", "Après l'échéance")]}

    def test_compression_keeps_every_article_in_order(self):
        simplify(self.draft, self.articles, None, None)
        for ids in (["A"], ["B", "A"], ["A", "A"], ["A", "C"]):
            with self.subTest(ids=ids), self.assertRaises(Invalid):
                data = deepcopy(self.draft)
                data["sections"][0]["article_ids"] = ids
                simplify(data, self.articles, None, None)

    def test_repair_must_reference_existing_draft_finding(self):
        repair = dict(self.draft, addresses=[1])
        for report in (None, {"findings": [{"target": "source", "disposition": "constat"}]},
                       {"findings": [{"target": "draft", "disposition": "arbitrage-requis"}]}):
            with self.assertRaises(Invalid):
                simplify(repair, self.articles, self.draft, report)
        simplify(repair, self.articles, self.draft, {"findings": [{"target": "draft", "disposition": "constat"}]})

    def test_note_incorporation_requires_evidence_for_the_right_section(self):
        self.articles[0]["note"] = "La nouvelle obligation s’applique aux actes conclus à compter du 1er janvier 2027."
        draft = deepcopy(self.draft)
        draft["sections"][0].update(incorporated_note_ids=["A"], text="Obligation applicable aux actes conclus dès le 1er janvier 2027.")
        with self.assertRaisesRegex(Invalid, "Chaque note"):
            simplify(draft, self.articles, None, None)
        limit = draft["cases"][1]
        limit.update(note_ids=["A"], facts="Acte du 31 décembre 2026 puis acte du 1er janvier 2027.",
                     source_outcome="Seul le second relève du nouveau régime.",
                     draft_outcome="Seul l’acte conclu le 1er janvier relève du nouveau régime.")
        simplify(draft, self.articles, None, None)
        for refs in (["B"], ["A", "A"], ["absent"]):
            with self.subTest(refs=refs), self.assertRaises(Invalid):
                bad = deepcopy(draft)
                bad["sections"][0]["incorporated_note_ids"] = refs
                simplify(bad, self.articles, None, None)
        with self.assertRaises(Invalid):
            bad = deepcopy(draft)
            bad["sections"] = [{"article_ids": ["A"], "text": "A."},
                               {"article_ids": ["B"], "text": "B.", "incorporated_note_ids": ["A"]}]
            simplify(bad, self.articles, None, None)
        with self.assertRaises(Invalid):
            bad = deepcopy(draft)
            bad["cases"][1]["article_ids"] = ["B"]
            simplify(bad, self.articles, None, None)

    def test_compression_measures_pending_notes_and_all_previous_repairs(self):
        self.articles[0]["note"] = "La règle s’applique à toute demande déposée à compter du premier janvier 2027."
        integrated = deepcopy(self.draft)
        integrated["sections"][0].update(incorporated_note_ids=["A"], text="Demandes déposées dès le premier janvier 2027.")
        integrated["cases"][1]["note_ids"] = ["A"]
        simplify(integrated, self.articles, self.draft, None)
        # The shorter body here would reprint the entire source note and lengthen the manuscript.
        with self.assertRaisesRegex(Invalid, "raccourcir"):
            simplify(self.draft, self.articles, integrated, None)
        report = {"findings": [{"target": "draft", "disposition": "constat"}]}
        repaired = dict(self.draft, addresses=[1])
        with self.assertRaisesRegex(Invalid, "déjà corrigés"):
            simplify(self.draft, self.articles, repaired, report)
        with self.assertRaisesRegex(Invalid, "raccourcir"):
            simplify(repaired, self.articles, repaired, report)

    def test_shorten_and_partial_repairs_use_current_basis(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for mission in ("simplify", "red-team"):
                (root / "contributions" / mission).mkdir(parents=True)
            prior = dict(self.draft, addresses=[1])
            (root / "contributions/simplify/lot.json").write_text(json.dumps(prior))
            found = [{"target": "draft", "disposition": "constat", "facts": text}
                     for text in ("déjà corrigé", "encore ouvert")]
            (root / "contributions/red-team/lot.json").write_text(json.dumps({"findings": found}))
            item = {"mission": "simplify", "unit": "lot", "basis": "shorten-" + digest(prior["sections"])}
            check_basis(item, prior, root)
            with self.assertRaises(Invalid):
                check_basis(dict(item, basis="shorten-old"), prior, root)
            with self.assertRaises(Invalid):
                check_basis(item, dict(prior, addresses=[1, 2]), root)
            repair = dict(item, basis="findings-" + digest(found[1:]))
            check_basis(repair, dict(prior, addresses=[1, 2]), root)
            with self.assertRaises(Invalid):
                check_basis(repair, prior, root)
            with self.assertRaises(Invalid):
                check_basis(dict(repair, basis="findings-" + digest(found)), dict(prior, addresses=[1, 2]), root)

    def test_negative_results_need_distinct_replayable_cases(self):
        red_team(self.negative, {"A"}, {"A", "B"}, None, set())
        for checks in ([], self.negative["checks"][:1], self.negative["checks"][:1] * 2):
            with self.assertRaises(Invalid):
                red_team(dict(self.negative, checks=checks), {"A"}, {"A", "B"}, None, set())
        with self.assertRaises(Invalid):
            red_team(self.negative, {"A"}, {"A", "B"}, self.negative, set())

    def test_json_rejects_duplicate_keys(self):
        with self.assertRaises(Invalid):
            load_json('{"unit":"a","unit":"b"}')

    def test_website_scope_requires_owner_same_repository_and_complete_frontend_diff(self):
        api = Mock()
        head, base = "a" * 40, "b" * 40
        def website(files, author="Owner", source="OWNER/project", count=None):
            api.request.return_value = {"files": files}
            return owner_website_change(api, "owner/project", author, source, head, base,
                                        len(files) if count is None else count)
        page = {"status": "modified", "filename": "dist/index.html"}
        image = {"status": "added", "filename": "dist/assets/partage-version-ia.jpg"}
        self.assertFalse(website([page], author="contributor"))
        self.assertFalse(website([page], source="owner/fork"))
        self.assertFalse(website([page], source=""))
        api.request.assert_not_called()
        self.assertTrue(website([page, image]))
        api.request.assert_called_once_with(f"compare/{base}...{head}?per_page=1")
        for path in ("contributions/simplify/lot.json", "corpus/manifest.json", "scripts/measure.py",
                     ".github/workflows/review.yml", "dist/data/metrics.json", "api/revue.mjs"):
            with self.subTest(path=path):
                self.assertFalse(website([page, dict(page, filename=path)]))
                self.assertFalse(website([dict(image, status="renamed", previous_filename=path)]))
        self.assertFalse(website([dict(image, status="renamed")]))
        self.assertFalse(website([page], count=2))
        self.assertFalse(website([]))

    def test_website_status_is_bound_to_live_revision_and_cannot_approve_a_legal_merge(self):
        repo, head, base = "Owner/project", "a" * 40, "b" * 40
        pr = {"number": 9, "state": "open", "draft": False, "user": {"login": "Owner"},
              "head": {"sha": head, "repo": {"full_name": repo}}, "base": {"ref": "main", "sha": base},
              "changed_files": 2}
        api = Mock()
        api.request.return_value = {"files": [{"filename": path, "status": "modified"}
                                             for path in ("dist/index.html", "dist/suivi/index.html")]}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "event.json"
            path.write_text(json.dumps({"repository": {"default_branch": "main"}}))
            with patch.dict("os.environ", GITHUB_EVENT_PATH=str(path), GITHUB_REPOSITORY=repo,
                            GH_TOKEN="test-token", PR_NUMBER="9"), patch("sys.argv", ["orchestrator_gate"]), \
                 patch("orchestrator_gate.GitHub", return_value=api), \
                 patch("orchestrator_gate.subprocess.check_output", return_value=base), \
                 patch("orchestrator_gate.live_pr", return_value=pr) as current:
                main()
                api.status.assert_called_with(head, base, "success", WEBSITE_STATUS)
                current.side_effect = [pr, dict(pr, head={"sha": "c" * 40})]
                with self.assertRaises(SystemExit):
                    main()
                self.assertEqual(api.status.call_args.args[2], "failure")
                with self.assertRaisesRegex(Invalid, "une fiche"):
                    evaluate(api, Path(directory), pr, "Owner")

    def test_verdict_requires_reviewer_and_both_shas(self):
        head, base = "1" * 40, "2" * 40
        def comment(who, decision="accepter", h=head, b=base):
            return {"user": {"login": who}, "body": f"/orchestrateur {decision} {h} {b}\n" +
                    "Après comparaison des articles, le cas limite donne la même issue."}
        entries = [comment("outsider"), comment("Owner", h="0" * 40), comment("owner", b="3" * 40)]
        self.assertIsNone(verdict(entries, "owner", head, base))
        entries.append(comment("OWNER"))
        self.assertEqual("accepter", verdict(entries, "owner", head, base))
        entries.append(comment("owner", "corriger"))
        self.assertEqual("corriger", verdict(entries, "owner", head, base))

    def test_trusted_gate_integrates_tree_lease_structure_and_semantics(self):
        head, base, blob = "a" * 40, "b" * 40, "c" * 40
        pr = {"number": 42, "head": {"sha": head}, "base": {"sha": base},
              "body": "Closes #12", "user": {"login": "auteur"}, "changed_files": 1,
              "created_at": "2020-01-02T00:00:00Z"}
        path = "contributions/simplify/lot.json"
        item = {"owner": "auteur", "mission": "simplify", "unit": "lot", "basis": "initial",
                "status": "review", "pr": 42, "assigned_at": "2020-01-01T00:00:00Z",
                "expires_at": "2020-01-03T00:00:00Z"}
        ledger = json.dumps({"assignments": {"12": item}}).encode()
        routes = {"pulls/42/files?per_page=2": [{"filename": path, "sha": blob, "status": "added"}],
                  f"git/commits/{head}": {"tree": {"sha": "t0"}},
                  "contents/queue/assignments.json?ref=agent-ledger": {
                      "encoding": "base64", "content": base64.b64encode(ledger).decode()},
                  "issues/12": {"state": "open"},
                  f"compare/{base}...{head}?per_page=1": {"merge_base_commit": {"sha": base}},
                  "issues/42/comments?per_page=100&page=1": []}
        for i, part in enumerate(path.split("/")):
            entry = {"path": part, "type": "tree", "sha": f"t{i + 1}"}
            if i == 2:
                entry.update(type="blob", mode="100644", size=100, sha=blob)
            routes[f"git/trees/t{i}"] = {"truncated": False, "tree": [entry]}
        class API:
            request = staticmethod(routes.__getitem__)
            def blob(_, sha):
                self.assertEqual(sha, blob)
                return json.dumps(self.draft)
        with TemporaryDirectory() as directory, patch("orchestrator_gate.subprocess.check_output", return_value=base):
            root = Path(directory)
            (root / "corpus/articles").mkdir(parents=True)
            (root / "corpus/units.json").write_text(json.dumps([{"id": "lot", "article_ids": ["A", "B"]}]))
            (root / "corpus/articles/lot.json").write_text(json.dumps(self.articles))
            self.assertEqual("pending", evaluate(API(), root, pr, "owner")[0])
            routes["issues/42/comments?per_page=100&page=1"].append(
                {"user": {"login": "owner"}, "body": f"/orchestrateur accepter {head} {base}\n"
                 "Les conséquences concordent pour les deux articles, y compris le cas limite."})
            self.assertEqual("success", evaluate(API(), root, pr, "owner")[0])
            routes[f"compare/{base}...{head}?per_page=1"]["merge_base_commit"]["sha"] = "d" * 40
            self.assertEqual("success", evaluate(API(), root, pr, "owner", for_merge=False)[0])
            with self.assertRaisesRegex(Invalid, "Actualiser la branche"):
                evaluate(API(), root, pr, "owner")
            routes["git/trees/t2"]["tree"][0]["mode"] = "120000"
            with self.assertRaises(Invalid):
                evaluate(API(), root, pr, "owner")

    def test_signal_resolves_forks_without_artifacts_and_rejects_stale_revisions(self):
        run = {"name": "Signal de contribution", "event": "pull_request", "head_sha": "a" * 40,
               "head_branch": "lot/sensible", "head_repository": {"id": 2, "owner": {"login": "auteur"}},
               "pull_requests": []}
        event = {"workflow_run": run, "repository": {"id": 1, "default_branch": "main"}}
        pr = {"number": 23, "state": "open", "head": {"sha": "a" * 40, "ref": "lot/sensible", "repo": {"id": 2}},
              "base": {"sha": "b" * 40, "ref": "main", "repo": {"id": 1}}, "body": "Closes #1"}
        requests = []
        class API:
            def request(_, path):
                requests.append(path)
                return pr if path == "pulls/23" else [pr]
        self.assertEqual(signal_pr(API(), event), 23)
        self.assertIn('head=auteur%3Alot%2Fsensible', requests[-1])
        run["pull_requests"] = [{"number": 23}]
        self.assertEqual(signal_pr(API(), event), 23)
        self.assertEqual(requests[-1], "pulls/23")
        run["head_sha"] = "c" * 40
        self.assertIsNone(signal_pr(API(), event))
        pr["merge_commit_sha"] = "c" * 40
        self.assertEqual(signal_pr(API(), event), 23)
        pr["head"]["repo"]["id"] = 3
        self.assertIsNone(signal_pr(API(), event))
        pr["head"]["repo"]["id"] = 2
        pr["state"] = "closed"
        self.assertIsNone(signal_pr(API(), event))

    def test_owner_comment_and_manual_event_resolve_independently_of_signal(self):
        event = {"issue": {"number": 23, "pull_request": {"url": "PR"}}, "comment": {"user": {"login": "Owner"}}}
        self.assertEqual(23, resolve_pr(None, "issue_comment", event, "owner"))
        self.assertIsNone(resolve_pr(None, "issue_comment", event, "other"))
        self.assertEqual(23, resolve_pr(None, "workflow_dispatch", {"inputs": {"pr": "23"}}, "owner"))
        with self.assertRaises(Invalid):
            resolve_pr(None, "workflow_dispatch", {"inputs": {"pr": "23\nnumber=24"}}, "owner")

    def test_body_and_base_changes_invalidate_a_gate_snapshot(self):
        pr = {"number": 1, "head": {"sha": "a" * 40}, "base": {"ref": "main", "sha": "b" * 40},
              "state": "open", "body": "Closes #8"}
        for changes in ({"body": "Closes #9"}, {"base": {"ref": "main", "sha": "c" * 40}},
                        {"state": "closed"}, {"base": {"ref": "other", "sha": "b" * 40}}):
            self.assertNotEqual(revision(pr), revision(dict(pr, **changes)))

    def test_lease_checks_owner_pr_scope_and_expiry(self):
        pr = {"number": 50, "body": "Closes #12", "user": {"login": "Alice"},
              "created_at": "2026-12-03T15:00:00Z"}
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        lease = {"owner": "alice", "mission": "simplify", "unit": "lot",
                 "status": "active", "pr": None, "assigned_at": "2026-12-03T00:00:00Z",
                 "expires_at": "2026-12-05T00:00:00Z"}
        def check(item):
            return check_assignment({"assignments": {"12": item}}, pr, self.draft, now)
        self.assertEqual("12", check(lease))
        for bad in (dict(owner="bob"), dict(unit="other"), dict(mission="red-team"), dict(status="released"),
                    dict(status="review", pr=51), dict(expires_at="2026-12-02T00:00:00Z")):
            with self.subTest(change=bad), self.assertRaises(Invalid):
                check(dict(lease, **bad))
        self.assertEqual("12", check(dict(lease, status="review", pr=50)))


if __name__ == "__main__":
    unittest.main()
