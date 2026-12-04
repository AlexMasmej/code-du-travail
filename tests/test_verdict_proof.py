"""Carry-forward must prove immutable identity and trusted authorization provenance."""
import hashlib
import json
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from orchestrator_gate import CHECK, admin_tree, changed_tree_paths, record_withdrawal
from dispatch import reconcile
from validate_contribution import Invalid
from verdict_proof import (PROOF_PREFIX, REVIEW_INPUTS, WITHDRAWAL_PREFIX, artifact_name,
                           legal_dependencies, references, resolve_authorization, selected_verdict, withdrawn)


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old_base, self.old_head, self.base, self.head = (c * 40 for c in "abcd")
        self.repository = "AlexMasmej/code-du-travail"
        self.path = "contributions/simplify/lot-a.json"
        self.units = [{"id": "lot-a", "article_ids": ["LEGIARTI1"]},
                      {"id": "lot-b", "article_ids": ["LEGIARTI2"]}]
        self.write("corpus/units.json", self.units)
        for unit, ref, number in (("lot-a", "LEGIARTI1", "L1-1"), ("lot-b", "LEGIARTI2", "L2-1")):
            self.write(f"corpus/articles/{unit}.json", [{"id": ref, "number": number, "text": "Règle locale.",
                                                        "path": ["Partie législative", f"Titre {unit}", "Chapitre I"]}])
        for path in REVIEW_INPUTS:
            self.write(path, "Protocole fixé.\n")
        self.data = {"mission": "simplify", "unit": "lot-a", "sections": [
            {"article_ids": ["LEGIARTI1"], "text": "Règle inchangée."}]}
        self.original = self.tree()
        self.trees = {self.old_base: deepcopy(self.original), self.base: deepcopy(self.original)}
        candidate = {"type": "blob", "mode": "100644", "sha": "f" * 40}
        self.trees[self.old_head] = dict(deepcopy(self.original), **{self.path: candidate})
        self.trees[self.head] = dict(deepcopy(self.original), **{self.path: candidate})
        self.owner = {"id": 99, "login": "author"}
        repo = {"id": 123, "full_name": self.repository}
        self.pr = {"number": 42, "head": {"sha": self.old_head, "repo": repo},
                   "base": {"sha": self.old_base, "repo": repo, "ref": "main"},
                   "user": self.owner, "body": "Closes #12", "created_at": "2026-12-01T10:00:00Z",
                   "updated_at": "2026-12-01T11:00:00Z"}
        self.assignment = {"owner": "author", "mission": "simplify", "unit": "lot-a", "basis": "initial"}
        self.issue = {"id": 12, "number": 12, "state": "open", "body": "Lot a", "updated_at": "2026-12-01T09:00:00Z"}
        self.comment = {"id": 7, "user": {"login": "reviewer"}, "created_at": "2026-12-01T11:00:00Z",
                        "updated_at": "2026-12-01T11:00:00Z", "body":
                        f"/orchestrateur accepter {self.old_head} {self.old_base}\n"
                        "Les règles et le cas indépendant conservent leurs effets juridiques."}
        self.comments = [self.comment]
        self.statuses = []
        self.run = {"id": 77, "path": ".github/workflows/review.yml", "head_sha": self.old_base,
                    "head_branch": "main", "repository": repo, "display_title": "revue #42",
                    "status": "completed", "conclusion": "success"}
        self.artifacts = []
        self.deleted_events = []
        self.edit_overrides = {}
        self.history_override = None
        self.calls = []
        self.common = {(self.old_base, self.old_head): self.old_base, (self.base, self.head): self.base,
                       (self.old_base, self.base): self.old_base, (self.old_head, self.head): self.old_head}
        class API:
            def request(inner, endpoint, payload=None, **kwargs):
                return self.request(endpoint, payload)
            def graphql(inner, query, variables):
                return self.graphql(query, variables)
        self.api = API()
        admin_tree.cache_clear()
        changed_tree_paths.cache_clear()
        self.addCleanup(admin_tree.cache_clear)
        self.addCleanup(changed_tree_paths.cache_clear)

    def write(self, path, value):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(value) if not isinstance(value, str) else value)

    def tree(self):
        return {p.relative_to(self.root).as_posix(): {"type": "blob", "mode": "100644",
                "sha": hashlib.sha1(p.read_bytes()).hexdigest()} for p in self.root.rglob("*") if p.is_file()}

    def request(self, endpoint, payload=None):
        self.calls.append(endpoint)
        if endpoint.startswith("git/trees/"):
            sha = endpoint.split("/")[2].split("?")[0]
            return {"truncated": False, "tree": [dict(path=p, **e) for p, e in self.trees[sha].items()]}
        if endpoint.startswith("compare/"):
            left, right = endpoint.split("/")[1].split("?")[0].split("...")
            return {"merge_base_commit": {"sha": self.common[left, right]}, "status": "ahead"}
        if endpoint.startswith("commits/"):
            return self.statuses
        if endpoint == "actions/runs/77":
            return self.run
        if endpoint == "actions/runs/77/artifacts?per_page=100&page=1":
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        raise AssertionError(endpoint)

    def graphql(self, query, variables):
        if self.history_override is not None:
            return self.history_override
        nodes = []
        for row in self.comments:
            nodes.append(dict({"__typename": "IssueComment", "id": f"IC_{row['id']}", "fullDatabaseId": str(row["id"]),
                               "author": {"login": row["user"]["login"], "__typename": "User"}, "body": row["body"],
                               "createdAt": row["created_at"], "updatedAt": row["updated_at"], "lastEditedAt": None,
                               "includesCreatedEdit": False, "editor": None, "userContentEdits": {"totalCount": 0}},
                              **self.edit_overrides.get(row["id"], {})))
        nodes.extend(self.deleted_events)
        return {"data": {"repository": {"ref": {"target": {"oid": self.pr["base"]["sha"]}}, "pullRequest": {
            "headRefOid": self.pr["head"]["sha"], "baseRefOid": self.pr["base"]["sha"], "baseRefName": "main",
            "timelineItems": {"totalCount": len(nodes) + 10, "filteredCount": len(nodes), "pageCount": len(nodes), "nodes": nodes,
                              "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}

    def resolve(self):
        return resolve_authorization(self.api, self.root, self.pr, "reviewer", self.path, self.data,
                                     self.assignment, self.issue, self.comments)

    def seal(self):
        authorization = self.resolve()
        self.statuses[:] = [{"context": CHECK, "state": "success", "description": authorization.message,
                             "creator": {"type": "Bot", "login": "github-actions[bot]"},
                             "target_url": f"https://github.com/{self.repository}/actions/runs/77#base-{self.old_base}"}]
        self.artifacts[:] = [{"id": 8, "name": artifact_name(42, self.old_head, self.old_base, authorization.fingerprint),
                              "expired": False, "size_in_bytes": 100, "workflow_run": {
                                  "id": 77, "head_sha": self.old_base, "head_branch": "main",
                                  "repository_id": 123, "head_repository_id": 123}}]
        return authorization

    def advance(self, sync=True):
        self.pr["base"]["sha"] = self.base
        self.pr["head"]["sha"] = self.head if sync else self.old_head
        if not sync:
            self.common[self.base, self.old_head] = self.old_base

    def test_dispatch_checked_head_cache_refresh_does_not_change_assignment_authority(self):
        self.assignment.update(status="review", pr=42, assigned_at="2026-12-01T09:00:00Z",
                               expires_at="2026-12-03T09:00:00Z", notified="active",
                               checked_head=self.old_head, file_matches=True)
        original = self.seal()
        self.advance()
        current_pr = dict(self.pr, state="open", merged_at=None)
        current_pr["base"]["ref"] = "main"
        ledger = {"assignments": {"12": self.assignment}}
        # Exercise the actual production reconciler; only its cache pointer moves.
        before = deepcopy(self.assignment)
        reconcile(ledger, [{"number": 12}], [current_pr], [],
                  datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc), "main",
                  lambda pr, record: True, lambda pr, now: False)
        self.assertEqual(self.assignment["checked_head"], self.head)
        self.assertEqual({key for key in self.assignment if self.assignment[key] != before.get(key)}, {"checked_head"})
        carried = self.resolve()
        self.assertIsNotNone(carried)
        self.assertEqual(carried.fingerprint, original.fingerprint)
        self.assertNotIn("checked_head", carried.snapshot["assignment"])
        self.assertTrue(carried.snapshot["assignment"]["file_matches"])

    def test_inactivity_inspection_schedule_is_bookkeeping_but_grant_fields_remain_bound(self):
        self.assignment.update(checked_head=self.old_head, next_status_check="2026-12-01T14:00:00Z",
                               status="review", pr=42, assigned_at="2026-12-01T09:00:00Z",
                               expires_at="2026-12-03T09:00:00Z", file_matches=True)
        original = self.seal()
        self.advance()
        self.assignment.update(checked_head=self.head, next_status_check="2026-12-01T20:00:00Z")
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        for key, changed in (("owner", "other"), ("unit", "lot-b"), ("mission", "red-team"),
                             ("basis", "changed"), ("status", "released"), ("pr", 43),
                             ("assigned_at", "2026-12-01T08:00:00Z"), ("expires_at", "2026-12-04T09:00:00Z"),
                             ("file_matches", False), ("unknown_future_authority", "changed")):
            with self.subTest(key=key):
                old, existed = self.assignment.get(key), key in self.assignment
                self.assignment[key] = changed
                self.assertIsNone(self.resolve())
                if existed:
                    self.assignment[key] = old
                else:
                    del self.assignment[key]

    def test_invalid_bookkeeping_metadata_fails_closed(self):
        for key, invalid in (("checked_head", "not-a-sha"), ("checked_head", None),
                             ("next_status_check", "not-a-date"), ("next_status_check", None)):
            with self.subTest(key=key, invalid=invalid):
                self.assignment[key] = invalid
                with self.assertRaises(Invalid):
                    self.resolve()
                del self.assignment[key]

    def test_exact_seal_carries_unrelated_base_and_identical_sync_with_durable_history(self):
        original = self.seal()
        self.advance(sync=False)
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.advance(sync=True)
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.assertLessEqual(len(original.message), 140)

    def test_new_current_base_status_does_not_hide_original_immutable_seal(self):
        original = self.seal()
        self.advance(sync=False)
        carried = dict(self.statuses[0], target_url=
                       f"https://github.com/{self.repository}/actions/runs/78#base-{self.base}")
        self.statuses.insert(0, carried)
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.advance(sync=True)
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)

    def test_unrelated_accepted_contribution_can_advance(self):
        original = self.seal()
        self.write("contributions/simplify/lot-b.json", {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Règle locale b."}]})
        extra = self.tree()["contributions/simplify/lot-b.json"]
        for sha in (self.base, self.head):
            self.trees[sha]["contributions/simplify/lot-b.json"] = extra
        self.advance(sync=False)
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)

    def test_candidate_change_extra_hidden_diff_and_rewritten_ancestry_fail_closed(self):
        self.seal()
        self.advance()
        self.trees[self.head][self.path]["sha"] = "e" * 40
        with self.assertRaises(Invalid):
            self.resolve()
        self.setUpFreshTrees()
        self.trees[self.head]["scripts/hidden.py"] = {"type": "blob", "mode": "100644", "sha": "e" * 40}
        with self.assertRaises(Invalid):
            self.resolve()
        self.setUpFreshTrees()
        self.common[self.old_head, self.head] = "e" * 40
        with self.assertRaises(Invalid):
            self.resolve()

    def setUpFreshTrees(self):
        self.trees[self.head] = deepcopy(self.trees[self.old_head])
        admin_tree.cache_clear()
        changed_tree_paths.cache_clear()

    def test_changed_assignment_ticket_latest_verdict_or_protocol_blocks_carry(self):
        self.seal()
        self.advance(sync=False)
        for target, key, value in ((self.assignment, "basis", "changed"), (self.issue, "updated_at", "later"),
                                   (self.comment, "updated_at", "later")):
            old = target[key]
            target[key] = value
            self.assertIsNone(self.resolve())
            target[key] = old
        self.comments.append(dict(self.comment, id=8, body=f"/orchestrateur corriger {self.head} {self.base}\n"
                                  "Le délai applicable doit être corrigé dans le cas limite."))
        self.assertIsNone(self.resolve())
        self.comments.pop()
        self.trees[self.base]["docs/review.md"]["sha"] = "e" * 40
        self.trees[self.head]["docs/review.md"]["sha"] = "e" * 40
        admin_tree.cache_clear()
        changed_tree_paths.cache_clear()
        self.assertIsNone(self.resolve())

    def test_legacy_or_forged_status_has_no_transferable_authority(self):
        self.seal()
        self.advance(sync=False)
        self.artifacts.clear()
        self.assertIsNone(self.resolve())
        # A forged Actions status pointing at a genuine trusted run is insufficient.
        self.assertTrue(self.statuses[0]["description"].startswith(PROOF_PREFIX))
        self.artifacts.append({"id": 9, "name": self.statuses[0]["description"], "expired": False})
        self.assertIsNone(self.resolve())

    def test_wrong_run_or_expired_artifact_is_not_proof(self):
        self.seal()
        self.advance(sync=False)
        self.artifacts[0]["workflow_run"]["head_sha"] = self.head
        self.assertIsNone(self.resolve())
        self.artifacts[0]["workflow_run"]["head_sha"] = self.old_base
        self.artifacts[0]["expired"] = True
        self.assertIsNone(self.resolve())

    def test_hidden_posted_then_deleted_rejection_is_read_from_durable_timeline(self):
        self.seal()
        self.advance()
        # The deleted comment and its webhook have not reached the gate yet.
        self.deleted_events.append({"__typename": "CommentDeletedEvent", "id": "DE_1",
                                    "createdAt": self.comment["created_at"],
                                    "deletedCommentAuthor": {"login": "reviewer", "__typename": "User"}})
        with self.assertRaisesRegex(Invalid, "supprimé"):
            self.resolve()

    def test_edited_then_restored_verdict_and_redacted_edit_history_cannot_recover_authority(self):
        self.seal()
        self.advance()
        for metadata in ({"lastEditedAt": self.comment["created_at"], "editor": {"login": "reviewer"}},
                         {"lastEditedAt": self.comment["created_at"], "userContentEdits": {"totalCount": 2}}):
            self.edit_overrides[7] = metadata
            with self.assertRaisesRegex(Invalid, "modifiée"):
                self.resolve()

    def test_unknown_deletion_author_or_incomplete_timeline_fails_closed(self):
        self.deleted_events.append({"__typename": "CommentDeletedEvent", "id": "DE_1",
                                    "createdAt": "2026-12-01T10:00:00Z", "deletedCommentAuthor": None})
        with self.assertRaisesRegex(Invalid, "Auteur"):
            self.resolve()
        self.deleted_events.clear()
        response = self.graphql(None, {})
        timeline = response["data"]["repository"]["pullRequest"]["timelineItems"]
        timeline["filteredCount"] += 1
        self.history_override = response
        with self.assertRaisesRegex(Invalid, "tronqué"):
            self.resolve()

    def test_pr_updated_timestamp_is_not_used_as_a_review_history_proxy(self):
        original = self.seal()
        self.advance()
        self.pr["updated_at"] = "2026-12-01T11:04:00Z"
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)

    def test_history_pagination_reads_every_page_and_rejects_repeated_cursor(self):
        original = self.graphql(None, {})
        reviewed = original["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"][0]
        other = [{"__typename": "IssueComment", "id": f"other-{i}",
                  "author": {"login": "contributor", "__typename": "User"}} for i in range(100)]
        def page(nodes, more, cursor):
            response = deepcopy(original)
            response["data"]["repository"]["pullRequest"]["timelineItems"] = {
                "totalCount": 111, "filteredCount": 101 if len(nodes) == 100 else 1,
                "pageCount": len(nodes), "nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}
            return response
        calls = []
        def graphql(query, variables):
            calls.append(variables["after"])
            return page(other, True, "next") if variables["after"] is None else page([reviewed], False, None)
        self.api.graphql = graphql
        self.assertIsNotNone(self.resolve())
        self.assertEqual(calls, [None, "next"])
        self.api.graphql = lambda query, variables: page(other, True, "next")
        with self.assertRaises(Invalid):
            self.resolve()

    def test_opening_base_snapshot_is_ignored_but_actual_root_ref_must_match(self):
        original = self.seal()
        self.advance()
        response = self.graphql(None, {})
        response["data"]["repository"]["pullRequest"]["baseRefOid"] = self.old_base
        self.history_override = response
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        response["data"]["repository"]["ref"]["target"]["oid"] = "e" * 40
        with self.assertRaisesRegex(Invalid, "Révisions"):
            self.resolve()

    def test_unfiltered_count_can_exceed_relevant_nodes_without_rejecting_complete_history(self):
        # Real GitHub probe: totalCount=25, filteredCount=9, pageCount=9.
        response = self.graphql(None, {})
        response["data"]["repository"]["pullRequest"]["timelineItems"]["totalCount"] = 25
        self.history_override = response
        self.assertIsNotNone(self.resolve())

    def test_duplicate_git_tree_paths_are_ambiguous(self):
        original = self.api.request
        def request(endpoint, *args, **kwargs):
            response = original(endpoint, *args, **kwargs)
            if endpoint == f"git/trees/{self.old_head}?recursive=1":
                response["tree"].append(deepcopy(response["tree"][0]))
            return response
        self.api.request = request
        with self.assertRaisesRegex(Invalid, "dupliqué"):
            self.resolve()

    def test_rerun_artifact_names_are_attempt_specific_and_old_seals_remain_immutable(self):
        original = self.seal()
        self.run["run_attempt"] = 2
        name = artifact_name(42, self.old_head, self.old_base, original.fingerprint, 2)
        self.assertNotEqual(name, self.artifacts[0]["name"])
        self.advance(sync=False)
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)

    def test_numeric_reference_ranges_include_interior_articles_across_lot_boundaries(self):
        index = {"L1233-1": {"LEGIARTI1"}, "L1233-20": {"LEGIARTI2"}, "L1233-50": {"LEGIARTI3"}}
        self.assertEqual(references({"text": "Articles L. 1233-1\nà L. 1233-50"}, index),
                         {"LEGIARTI1", "LEGIARTI2", "LEGIARTI3"})

    def test_related_and_reverse_implicit_scope_dependencies_are_pinned(self):
        self.write("contributions/simplify/lot-b.json", {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Le présent code impose une autre condition."}]})
        self.assertIn("contributions/simplify/lot-b.json", legal_dependencies(self.root, self.data))
        self.write("contributions/simplify/lot-b.json", {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Le délai de L. 1-1 demeure applicable."}]})
        self.assertIn("contributions/simplify/lot-b.json", legal_dependencies(self.root, self.data))

    def test_deleted_latest_verdict_tombstone_survives_status_pagination(self):
        row = {"context": "orchestrateur/retrait-42", "description": WITHDRAWAL_PREFIX + "9",
               "creator": {"type": "Bot", "login": "github-actions[bot]"},
               "target_url": f"https://github.com/{self.repository}/actions/runs/77#base-{self.old_base}"}
        original = self.api.request
        def request(endpoint, *args, **kwargs):
            if endpoint == f"commits/{self.old_head}/statuses?per_page=100":
                return [{"context": f"other-{i}"} for i in range(100)]
            if endpoint == f"commits/{self.old_head}/statuses?per_page=100&page=2":
                return [row]
            return original(endpoint, *args, **kwargs)
        self.api.request = request
        self.assertTrue(withdrawn(self.api, self.pr, self.old_head, 7))
        self.assertFalse(withdrawn(self.api, self.pr, self.old_head, 10))

    def test_newer_decision_on_other_pair_revokes_old_favorable_reuse(self):
        self.comments.append(dict(self.comment, id=8, body=f"/orchestrateur hors-mandat {self.head} {self.base}\n"
                                  "La nouvelle proposition change les droits et doit être écartée."))
        self.assertEqual(selected_verdict(self.comments, "reviewer")[3], "hors-mandat")
        self.assertIsNone(self.resolve())


if __name__ == "__main__":
    unittest.main()
