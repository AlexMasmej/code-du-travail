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
from verdict_proof import (CORRECTION_CONTEXT, correction_scope, PROOF_PREFIX, REVIEW_INPUTS, WITHDRAWAL_PREFIX, artifact_name,
                           legal_dependencies, references, resolve_authorization, reviewer_external_sources,
                           selected_verdict, withdrawn)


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
        self.write("corpus/manifest.json", {"code_id": "LEGITEXT1", "as_of": "2026-12-03"})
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

    def independent_fixture(self, *, enabled=True, mock_records=True):
        # A future independent addition in lot-b. B is the reviewed lot-a
        # candidate. A third historical fiche cites lot-a and has opaque
        # external references, so it stays a legal dependency of the candidate.
        ref, unit = "LEGIARTI3", "lot-c"
        self.units.append(dict(id=unit, article_ids=[ref]))
        self.write("corpus/units.json", self.units)
        self.write("corpus/articles/lot-c.json", [dict(id=ref, number="L3-1", text="Règle distincte.")])
        opaque = "contributions/simplify/lot-c.json"
        self.write(opaque, dict(mission="simplify", unit=unit,
                                sections=[dict(article_ids=[ref],
                                               text="Renvoi à L. 1-1 : " + self.external_record()["url"])]))
        for tree in self.trees.values():
            tree.update(self.tree())
        payload = dict(mission="simplify", unit="lot-b",
                       sections=[dict(article_ids=["LEGIARTI2"], text="Règle indépendante.")])
        raw = json.dumps(payload).encode()
        blob = hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
        self.proposed = dict(path="contributions/simplify/lot-b.json", raw=raw, blob=blob,
                             scope_a=["lot-b"], scope_b=["lot-a"], candidate_blob="f"*40)
        self.hist = {opaque: dict(scope=["lot-a", "lot-c"], sources=[self.external_record()])}
        if not mock_records:
            return opaque
        # Independent tests authenticate these two inputs. Here we isolate
        # the normalization and its effect on the full durable seal.
        p = patch("verdict_proof.reviewer_independence_pair", return_value=self.proposed, create=True)
        self.policy = p.start()
        self.addCleanup(p.stop)
        h = patch("verdict_proof.reviewer_historical_sources", return_value=self.hist, create=True)
        self.external = h.start()
        self.addCleanup(h.stop)
        if enabled:
            self.comment["body"] += "\n<!-- integration-prevue:v1\n{}\n-->"
        return opaque

    def add_independent(self, sync=True, raw=None):
        item = self.proposed
        raw = raw if raw is not None else item["raw"]
        self.write(item["path"], raw.decode())
        actual = hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
        for sha in (self.base, self.head):
            self.trees[sha][item["path"]] = dict(type="blob",mode="100644",sha=actual)
        self.advance(sync=sync)

    def test_planned_addition_with_historical_scope_consumes_same_durable_seal(self):
        # Exercise the actual attestations, complete tree checks, durable history,
        # initial trusted seal + artifact and both successor states together.
        opaque = self.independent_fixture(mock_records=False)
        def git_blob(raw):
            return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()

        historical_blob = git_blob((self.root / opaque).read_bytes())
        candidate_blob = git_blob(json.dumps(self.data).encode())
        for tree in self.trees.values():
            tree[opaque]["sha"] = historical_blob
            if self.path in tree:
                tree[self.path]["sha"] = candidate_blob
        number, peer_head = 43, "7" * 40
        path, raw = self.proposed["path"], self.proposed["raw"]
        self.trees[peer_head] = dict(self.trees[self.old_base], **{path: dict(
            mode="100644", type="blob", sha=self.proposed["blob"])})
        self.common[self.old_base, peer_head] = self.old_base
        other = dict(number=number, base=deepcopy(self.pr["base"]), head={"sha": peer_head},
                     state="open", draft=False, merged=False)
        parents = [{"sha": self.old_base}, {"sha": peer_head}]

        def request(route, *args):
            if route == f"pulls/{number}":
                return deepcopy(other)
            if route == f"git/commits/{self.base}":
                return {"sha": self.base, "parents": parents}
            return self.request(route, *args)

        self.api.request = request
        self.api.blob = {self.proposed["blob"]: raw.decode()}.__getitem__
        history = dict(self.hist[opaque], path=opaque, blob=historical_blob,
                       reason="La règle externe du lot C ne régit ni le lot A ni le lot B.")
        pair = {k: v for k, v in self.proposed.items() if k != "raw"}
        pair.update(pr=number, head=peer_head, candidate_blob=candidate_blob,
                    analysis_a="L’ajout régit seulement le cas local du deuxième lot.",
                    analysis_b="La règle du premier lot reste identique dans les cas testés.",
                    independence="Aucune condition du deuxième lot ne modifie celle du premier.")
        self.comment["body"] += (f"\n<!-- sources-historiques:v1\n{json.dumps([history])}\n-->\n"
                                 f"<!-- integration-prevue:v1\n{json.dumps(pair)}\n-->\n"
                                 "<!-- debut-revue:2026-12-01T10:57:03Z -->")
        initial = self.seal()
        self.assertEqual(initial.snapshot["schema"], 4)
        self.assertEqual(initial.snapshot["inputs"][path][2], git_blob(raw))
        self.assertEqual(initial.snapshot["prospective"]["historical"][opaque]["blob"], historical_blob)
        self.add_independent(sync=False)
        self.assertIsNone(self.resolve())  # only a confirmed integration may carry the seal
        other.update(state="closed", merged=True, merge_commit_sha=self.base,
                     merged_by={"login": "github-actions[bot]", "type": "Bot"})
        self.assertEqual(self.resolve(), initial)
        self.advance(sync=True)
        self.assertEqual(self.resolve(), initial)
        self.assertEqual(len(self.comments), 1)
        parents.reverse()
        self.assertIsNone(self.resolve())
        parents.reverse()
        self.artifacts.clear()
        self.assertIsNone(self.resolve())

    def test_unqualified_opaque_reference_no_longer_blocks_independent_merge(self):
        # The historical fiche cites lot-a: it stays pinned with its external IDs.
        # Its opaque IDs no longer pin the unrelated lot-b addition.
        opaque = self.independent_fixture(enabled=False)
        initial = self.seal()
        self.policy.assert_not_called()
        self.assertIn(opaque, initial.snapshot["inputs"])
        self.assertEqual(initial.snapshot["accepted_opaque_refs"], {opaque: ["LEGIARTI9"]})
        self.add_independent()
        self.assertNotIn(self.proposed["path"], self.resolve().snapshot["inputs"])
        self.assertEqual(self.resolve().fingerprint, initial.fingerprint)

    def test_projection_pins_every_existing_file_and_exact_future_addition_across_merge_and_sync(self):
        opaque = self.independent_fixture()
        first = self.seal()
        self.assertEqual(first.snapshot["schema"], 4)
        self.assertIn(opaque, first.snapshot["inputs"])
        self.assertIn(opaque, first.snapshot["accepted_opaque_refs"])
        self.assertIn(opaque, first.snapshot["prospective"]["historical"])
        self.assertEqual(first.snapshot["inputs"][self.proposed["path"]][2], self.proposed["blob"])
        self.add_independent(sync=False)
        self.assertEqual(self.resolve().snapshot, first.snapshot)
        self.advance(sync=True)
        self.assertEqual(self.resolve().fingerprint, first.fingerprint)
        self.assertEqual(len(self.comments), 1)
        self.statuses.clear()
        self.assertIsNone(self.resolve())  # never mints a new source seal after main moves

    def test_fallback_on_incomplete_or_invalid_optional_proof_is_still_valid_for_exact_pair(self):
        opaque = self.independent_fixture()
        for bad in (None, {}, {opaque: {"scope":["lot-b"]}},
                    {opaque: {"scope":["lot-a","lot-b","lot-c"]}}):
            with self.subTest(bad=bad):
                self.external.return_value = bad
                snapshot = self.resolve().snapshot
                self.assertEqual(snapshot["schema"], 3)
                self.assertIn(opaque, snapshot["inputs"])
                self.assertNotIn(self.proposed["path"], snapshot["inputs"])
        self.external.return_value = None
        initial = self.seal()
        self.add_independent()
        # Without any optional projection, the unrelated addition carries the exact seal.
        self.assertEqual(self.resolve().fingerprint, initial.fingerprint)

    def test_projection_rejects_modification_of_presumed_independent_blob(self):
        self.independent_fixture()
        self.seal()
        self.add_independent(raw=self.proposed["raw"] + b" ")
        self.assertIsNone(self.resolve())

    def test_projection_rejects_extra_insertions_changed_source_and_protocol(self):
        self.independent_fixture()
        self.seal()
        self.add_independent()
        for path in ("docs/review.md", "corpus/articles/lot-b.json", "scripts/verdict_proof.py",
                     "contributions/red-team/lot-c.json"):
            with self.subTest(path=path):
                saved = self.trees[self.base].get(path)
                for sha in (self.base, self.head):
                    self.trees[sha][path] = dict(type="blob", mode="100644", sha="9"*40)
                admin_tree.cache_clear()
                self.assertIsNone(self.resolve())
                for sha in (self.base, self.head):
                    if saved:
                        self.trees[sha][path] = saved
                    else:
                        self.trees[sha].pop(path)

    def test_projection_still_requires_unchanged_verdict_assignment_and_history(self):
        self.independent_fixture()
        self.seal()
        self.add_independent()
        self.assignment["basis"] = "changed"
        self.assertIsNone(self.resolve())
        self.assignment["basis"] = "initial"
        self.comment["body"] += " "
        self.assertIsNone(self.resolve())

    def test_projection_rejects_overlapping_or_incomplete_scope_including_notes(self):
        self.independent_fixture()
        self.policy.return_value = dict(self.proposed, scope_a=["lot-a","lot-b"])
        self.assertEqual(self.resolve().snapshot["schema"], 3)
        self.policy.return_value = self.proposed
        self.write("corpus/articles/lot-b.json",
                   [dict(id="LEGIARTI2", number="L2-1", text="Règle locale.", note="Voir L. 1-1.")])
        from verdict_proof import minimum_pair_scope
        self.assertEqual(minimum_pair_scope(self.root, json.loads(self.proposed["raw"])), ["lot-a", "lot-b"])
        self.assertEqual(self.resolve().snapshot["schema"], 3)

    def test_projection_not_available_for_prospective_external_source_or_sharing_source(self):
        self.independent_fixture()
        for ref in ("LEGIARTI1","LEGIARTI9"):
            obj = json.loads(self.proposed["raw"])
            obj["cases"] = [{"explanation":ref}]
            raw = json.dumps(obj).encode()
            sha = hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
            self.policy.return_value = dict(self.proposed,raw=raw,blob=sha)
            self.assertEqual(self.resolve().snapshot["schema"], 3)

    def test_numeric_reference_ranges_include_interior_articles_across_lot_boundaries(self):
        index = {"L1233-1": {"LEGIARTI1"}, "L1233-20": {"LEGIARTI2"}, "L1233-50": {"LEGIARTI3"}}
        self.assertEqual(references({"text": "Articles L. 1233-1\nà L. 1233-50"}, index),
                         {"LEGIARTI1", "LEGIARTI2", "LEGIARTI3"})

    def external_record(self, ref="LEGIARTI9"):
        return {"article_id": ref, "document_id": "LEGITEXT99",
                "url": f"https://www.legifrance.gouv.fr/codes/article_lc/{ref}",
                "version_start": "1994-03-01",
                "evidence": "Autre code vérifié à la date du corpus ; portée du renvoi conservée."}

    def external_verdict(self, records):
        self.comment["body"] = self.comment["body"].split("\n<!-- sources-externes:")[0]
        self.comment["body"] += "\n<!-- sources-externes:v1\n" + json.dumps(records, ensure_ascii=False) + "\n-->"

    def external_candidate(self, records=None, attest=True):
        records = records or [self.external_record()]
        self.data["sections"][0]["text"] = "Renvois documentés : " + " ; ".join(
            row["article_id"] + " " + row["url"] for row in records)
        if attest:
            self.external_verdict(records)
        return records

    def add_accepted(self, ref="LEGIARTI9"):
        path = "contributions/simplify/lot-b.json"
        self.write(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": f"Renvoi historique {ref}."}]})
        item = self.tree()[path]
        for tree in self.trees.values():
            tree[path] = deepcopy(item)
        return path

    def historical_fixture(self):
        source = self.external_record()
        path = self.add_accepted(ref=source["url"])
        raw = (self.root / path).read_bytes()
        blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        record = {"path": path, "blob": blob, "scope": ["lot-b"], "sources": [source],
                  "reason": "Le renvoi ne porte que sur la prestation du lot B et ne régit pas la règle A."}
        return record, {path: dict(self.tree()[path], sha=blob)}, {path: ["LEGIARTI9"]}

    def test_historical_document_attestation_checks_blob_sources_and_scope(self):
        from verdict_proof import reviewer_historical_sources
        record, tree, expected = self.historical_fixture()
        def read(rows):
            body = self.comment["body"] + "\n<!-- sources-historiques:v1\n" + json.dumps(rows) + "\n-->"
            return reviewer_historical_sources(self.root, {"body": body}, tree, expected)
        valid = read([record])[record["path"]]
        self.assertEqual(valid["scope"], ["lot-b"])
        self.assertEqual(valid["sources"][0]["version_start"], "1994-03-01")
        self.assertIn("evidence_sha256", valid["sources"][0])
        for changes in ({"blob": "d"*40}, {"scope": ["lot-a"]}, {"scope": ["lot-b", "outside"]},
                        {"scope": ["lot-b", "lot-b"]}, {"sources": []}, {"reason": "oui"},
                        {"path": "../elsewhere"}, {"sources": [self.external_record("LEGIARTI404")]},
                        {"sources": [dict(self.external_record(), version_start="2100-01-01")]},
                        {"sources": [dict(self.external_record(), document_id="LEGITEXT1")]},
                        {"sources": [dict(self.external_record(), url="https://example.org/LEGIARTI9")]}):
            with self.subTest(changes=changes):
                self.assertIsNone(read([dict(record, **changes)]))
        self.assertIsNone(read([record, record]))
        (self.root / record["path"]).write_text("{}", encoding="utf-8")
        self.assertIsNone(read([record]))

    def test_historical_sources_require_one_explicit_marker_on_selected_verdict(self):
        from verdict_proof import reviewer_historical_sources
        record, tree, expected = self.historical_fixture()
        marker = "\n<!-- sources-historiques:v1\n" + json.dumps([record]) + "\n-->"
        fake = dict(self.comment, id=8, user={"login": "author"}, body=self.comment["body"] + marker)
        selected, *_ = selected_verdict([self.comment, fake], "reviewer")
        self.assertIsNone(reviewer_historical_sources(self.root, selected, tree, expected))
        for suffix in ("", marker * 2, "\n~~~" + marker + "\n~~~", marker[:-2],
                       marker.replace(":v1", ":v2"), marker.replace('"scope":', '"scope":[],"scope":')):
            with self.subTest(suffix=suffix[:45]):
                self.assertIsNone(reviewer_historical_sources(
                    self.root, dict(self.comment, body=self.comment["body"] + suffix), tree, expected))

    def test_optional_attestations_never_substitute_for_substantive_review(self):
        record, *_ = self.historical_fixture()
        header = self.comment["body"].splitlines()[0]
        for kind in ("sources-historiques", "integration-prevue"):
            marker = f"\n<!-- {kind}:v1\n" + json.dumps([record]) + "\n-->"
            self.assertEqual(selected_verdict([dict(self.comment, body=header + marker)], "reviewer")[3], "corriger")
            rubrics = ("\nCas indépendant : un exemple de vingt caractères."
                       "\nIssue selon les sources : référence LEGIARTI9 conservée."
                       "\nIssue selon la proposition : même résultat pour les deux parties.")
            forged = dict(self.comment, body=self.comment["body"] + marker[:-3] + rubrics + "\n-->")
            self.assertEqual(selected_verdict([forged], "reviewer", ["LEGIARTI9"])[3], "corriger")

    def test_external_evidence_from_selected_reviewer_seals_and_carries_identical_sync(self):
        records = self.external_candidate()
        original = self.seal()
        evidence = original.snapshot["external_sources"][0]
        self.assertEqual(evidence, dict(records[0], evidence_sha256=
                                      hashlib.sha256(records[0]["evidence"].encode()).hexdigest()))
        self.assertEqual(original.snapshot["schema"], 3)
        self.advance()
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)

    def test_unknown_prose_needs_authorized_attestation_not_candidate_or_other_author(self):
        records = self.external_candidate(attest=False)
        marker = "\n<!-- sources-externes:v1\n" + json.dumps(records) + "\n-->"
        self.data["sections"][0]["text"] += marker
        self.comments.append(dict(self.comment, id=8, user={"login": "author"}, body=self.comment["body"] + marker))
        with self.assertRaisesRegex(Invalid, "sans attestation"):
            self.resolve()

    def test_structured_internal_source_cannot_be_exempted_by_external_attestation(self):
        self.external_candidate()
        for field in ("article_ids", "note_ids", "incorporated_note_ids"):
            with self.subTest(field=field):
                original = deepcopy(self.data)
                self.data["sections"][0][field] = ["LEGIARTI9"]
                with self.assertRaisesRegex(Invalid, "interne absente"):
                    self.resolve()
                self.data = original
        self.data["sources"] = [{"article_id": "LEGIARTI9", "analysis": "Source manquante."}]
        with self.assertRaisesRegex(Invalid, "interne absente"):
            self.resolve()

    def test_missing_unattested_prose_id_still_fails_in_mixed_candidate(self):
        self.external_candidate()
        self.data["sections"][0]["text"] += " Voir aussi LEGIARTI404."
        with self.assertRaisesRegex(Invalid, "sans attestation"):
            self.resolve()

    def test_malformed_duplicate_or_extra_external_attestations_fail_closed(self):
        record = self.external_record()
        valid = json.dumps([record])
        invalid_blocks = [
            "not JSON", "{}", "[]", json.dumps([record] * 2), json.dumps([record] * 33),
            json.dumps([dict(record, unrecognized="ignored")]),
            valid.replace('"document_id": "LEGITEXT99"', '"document_id":"LEGITEXT99","document_id":"LEGITEXT1"'),
        ]
        for payload in invalid_blocks:
            with self.subTest(payload=payload[:80]):
                with self.assertRaises(Invalid):
                    reviewer_external_sources({"body": "<!-- sources-externes:v1\n" + payload + "\n-->"})
        for body in ("<!-- sources-externes:v2\n" + valid + "\n-->",
                     "<!-- sources-externes:v1\n" + valid,
                     ("<!-- sources-externes:v1\n" + valid + "\n-->\n") * 2,
                     "<!-- sources-externes:v1\n" + " " * 65537 + "\n-->"):
            with self.subTest(body=body[:80]):
                with self.assertRaises(Invalid):
                    reviewer_external_sources({"body": body})

    def test_external_attestation_requires_exact_source_version_and_evidence(self):
        records = self.external_candidate()
        for key, bad in (("url", records[0]["url"] + "?version=current"),
                         ("url", records[0]["url"].replace("www.legifrance.gouv.fr", "www.legifrance.gouv.fr.example.org")),
                         ("url", records[0]["url"].replace("LEGIARTI9", "LEGIARTI8")),
                         ("document_id", "LEGITEXT1"), ("document_id", "JORFTEXT99"),
                         ("version_start", "2027-01-01"), ("version_start", "19940301"),
                         ("version_start", "not-a-date"), ("evidence", "  ")):
            with self.subTest(key=key, bad=bad):
                self.external_verdict([dict(records[0], **{key: bad})])
                with self.assertRaises(Invalid):
                    self.resolve()
        self.external_verdict(records + [self.external_record("LEGIARTI8")])
        with self.assertRaisesRegex(Invalid, "superflue"):
            self.resolve()

    def test_mixed_code_and_statute_evidence_is_bound_to_review_history(self):
        code = self.external_record()
        statute = dict(self.external_record("LEGIARTI8"), document_id="JORFTEXT88", version_start="2000-02-01",
                       url="https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI8")
        self.external_candidate([code, statute])
        original = self.seal()
        self.assertEqual([x["article_id"] for x in original.snapshot["external_sources"]], ["LEGIARTI8", "LEGIARTI9"])
        self.advance()
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        for key, changed in (("document_id", "LEGITEXT98"), ("version_start", "1995-01-01"),
                             ("evidence", "Une autre analyse des effets du même texte.")):
            with self.subTest(key=key):
                self.external_verdict([dict(code, **{key: changed}), statute])
                self.assertIsNone(self.resolve())
        # Parsing is canonical, but an edited review body must still invalidate a seal.
        self.external_verdict([statute, code])
        self.assertIsNone(self.resolve())

    def add_to_base(self, path, value):
        """Merge one more accepted file into main after the seal (base and synced head)."""
        self.write(path, value)
        item = self.tree()[path]
        for sha in (self.base, self.head):
            self.trees[sha][path] = deepcopy(item)
        admin_tree.cache_clear()
        changed_tree_paths.cache_clear()
        return path

    def test_candidate_external_sources_pin_only_fiches_sharing_them(self):
        self.external_candidate()
        original = self.seal()
        self.advance()
        self.add_to_base("contributions/simplify/lot-b.json", {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Règle locale sans renvoi."}]})
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.add_to_base("contributions/red-team/lot-b.json", {"mission": "red-team", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Même texte externe : " + self.external_record()["url"]}]})
        self.assertIsNone(self.resolve())

    def test_accepted_opaque_prose_is_resolved_to_its_own_sources_and_changed_ids_block_reuse(self):
        path = self.add_accepted()
        original = self.seal()
        self.assertEqual(original.snapshot["accepted_opaque_refs"], {})
        self.assertNotIn(path, original.snapshot["inputs"])
        self.assertEqual(legal_dependencies(self.root, self.data), [])
        # The same historical fiche citing lot-a is a dependency, external IDs explicit.
        self.set_everywhere(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Renvoi historique LEGIARTI9 et L. 1-1."}]})
        original = self.seal()
        self.assertEqual(original.snapshot["accepted_opaque_refs"], {path: ["LEGIARTI9"]})
        self.assertIn(path, original.snapshot["inputs"])
        self.advance()
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.add_to_base(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Renvoi historique LEGIARTI8 et L. 1-1."}]})
        self.assertIsNone(self.resolve())

    def test_accepted_structured_internal_reference_still_fails_even_if_attested(self):
        self.external_candidate()
        path = self.add_accepted()
        self.write(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI9"], "text": "Référence interne manquante."}]})
        with self.assertRaisesRegex(Invalid, "interne acceptée absente"):
            self.resolve()

    def test_related_and_reverse_scope_dependencies_are_pinned_but_not_the_whole_code(self):
        path = "contributions/simplify/lot-b.json"
        # The whole Code is the frozen corpus, sealed byte for byte in every proof.
        self.write(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Le présent code impose une autre condition."}]})
        self.assertNotIn(path, legal_dependencies(self.root, self.data))
        # Reverse: the accepted fiche cites the candidate's article.
        self.write(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Le délai de L. 1-1 demeure applicable."}]})
        self.assertIn(path, legal_dependencies(self.root, self.data))
        # Cross-lot lead on the candidate's article.
        self.write(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Règle b."}],
            "cross_lot": [{"question": "Même délai ?", "article_ids": ["LEGIARTI1", "LEGIARTI2"]}]})
        self.assertIn(path, legal_dependencies(self.root, self.data))
        # Forward: the candidate's source article cites lot-b.
        self.write(path, {"mission": "simplify", "unit": "lot-b", "sections": [
            {"article_ids": ["LEGIARTI2"], "text": "Règle b."}]})
        self.assertNotIn(path, legal_dependencies(self.root, self.data))
        self.write("corpus/articles/lot-a.json", [{"id": "LEGIARTI1", "number": "L1-1", "text": "Sous réserve de L. 2-1.",
                                                   "path": ["Partie législative", "Titre lot-a", "Chapitre I"]}])
        self.assertIn(path, legal_dependencies(self.root, self.data))
        # Relative scope: « présent titre » covers every article of the same title.
        self.write("corpus/articles/lot-a.json", [{"id": "LEGIARTI1", "number": "L1-1", "text": "Règle locale.",
                                                   "path": ["Partie législative", "Titre Ier : Commun", "Chapitre I"]}])
        self.write("corpus/articles/lot-b.json", [{"id": "LEGIARTI2", "number": "L2-1",
                                                   "text": "Les règles du présent titre s’appliquent.",
                                                   "path": ["Partie législative", "Titre Ier : Commun", "Chapitre II"]}])
        self.assertIn(path, legal_dependencies(self.root, self.data))

    # Real legal dependencies: an unrelated merge keeps the proof, a related one does not.

    def set_everywhere(self, path, value):
        """Change a file in the reviewed state and in every tree before the seal."""
        self.write(path, value)
        item = self.tree()[path]
        for tree in self.trees.values():
            tree[path] = deepcopy(item)
        admin_tree.cache_clear()
        changed_tree_paths.cache_clear()

    def add_lot_c(self, text="Règle distincte."):
        self.units.append({"id": "lot-c", "article_ids": ["LEGIARTI3"]})
        self.set_everywhere("corpus/units.json", self.units)
        self.set_everywhere("corpus/articles/lot-c.json", [{"id": "LEGIARTI3", "number": "L3-1", "text": text,
                                                             "path": ["Partie législative", "Titre lot-c", "Chapitre I"]}])

    def merged_after_seal(self, path, value):
        original = self.seal()
        self.advance()
        self.add_to_base(path, value)
        return original

    def test_unrelated_merges_keep_the_proof_even_with_global_or_external_wording(self):
        self.add_lot_c()
        original = self.merged_after_seal("contributions/simplify/lot-b.json", {
            "mission": "simplify", "unit": "lot-b", "sections": [{"article_ids": ["LEGIARTI2"], "text":
                "Le présent code, le code pénal, les dispositions ci-dessus, le titre II et l’article 76 "
                "du code de procédure pénale s’appliquent."}]})
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.add_to_base("contributions/cross-check/inter-bc.json", {
            "mission": "cross-check", "unit": "inter-bc", "conclusion": "garder-distinct", "text": "Deux règles.",
            "sources": [{"article_id": "LEGIARTI2", "analysis": "B."}, {"article_id": "LEGIARTI3", "analysis": "C."}],
            "cases": [{"kind": "nominal", "article_ids": ["LEGIARTI2", "LEGIARTI3"], "facts": "F",
                       "source_outcome": "X", "draft_outcome": "X"}]})
        self.add_to_base("contributions/red-team/lot-c.json", {"mission": "red-team", "unit": "lot-c", "sections": [
            {"article_ids": ["LEGIARTI3"], "text": "Cas limite du lot C, voir " + self.external_record()["url"]}]})
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)

    def test_merge_of_an_accepted_fiche_citing_the_candidate_invalidates(self):
        self.merged_after_seal("contributions/simplify/lot-b.json", {"mission": "simplify", "unit": "lot-b",
            "sections": [{"article_ids": ["LEGIARTI2"], "text": "Le délai de l’article L. 1-1 s’applique."}]})
        self.assertIsNone(self.resolve())

    def test_merge_on_an_article_the_candidate_cites_invalidates(self):
        self.set_everywhere("corpus/articles/lot-a.json", [{"id": "LEGIARTI1", "number": "L1-1",
            "text": "Dans les conditions de l’article L. 2-1.", "path": ["Partie législative", "Titre lot-a", "Chapitre I"]}])
        self.merged_after_seal("contributions/simplify/lot-b.json", {"mission": "simplify", "unit": "lot-b",
            "sections": [{"article_ids": ["LEGIARTI2"], "text": "Règle b."}]})
        self.assertIsNone(self.resolve())

    def test_indirect_source_condition_keeps_the_cited_contribution_bound(self):
        self.add_lot_c()
        self.units.append({"id": "lot-d", "article_ids": ["LEGIARTI4"]})
        self.set_everywhere("corpus/units.json", self.units)
        self.set_everywhere("corpus/articles/lot-d.json", [{"id": "LEGIARTI4", "number": "L4-1",
            "text": "Règle indépendante.", "path": ["Partie législative", "Titre lot-d"]}])
        self.set_everywhere("corpus/articles/lot-a.json", [{"id": "LEGIARTI1", "number": "L1-1",
            "text": "Dans les conditions de l’article L. 2-1.", "path": ["Partie législative", "Titre lot-a"]}])
        self.set_everywhere("corpus/articles/lot-b.json", [{"id": "LEGIARTI2", "number": "L2-1",
            "text": "Sous réserve de l’article L. 3-1.", "path": ["Partie législative", "Titre lot-b"]}])
        original = self.merged_after_seal("contributions/simplify/lot-d.json", {
            "mission": "simplify", "unit": "lot-d", "sections": [
                {"article_ids": ["LEGIARTI4"], "text": "Réécriture indépendante du délai."}]})
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.add_to_base("contributions/simplify/lot-c.json", {
            "mission": "simplify", "unit": "lot-c", "sections": [
                {"article_ids": ["LEGIARTI3"], "text": "Exception décisive au délai."}]})
        self.assertIsNone(self.resolve())

    def test_unresolved_normative_reservation_fails_closed(self):
        self.add_lot_c()
        self.set_everywhere("corpus/articles/lot-a.json", [{"id": "LEGIARTI1", "number": "L1-1",
            "text": "L’autorisation est acquise, sous réserve des exceptions du titre II.",
            "path": ["Partie législative", "Titre lot-a"]}])
        self.merged_after_seal("contributions/simplify/lot-b.json", {
            "mission": "simplify", "unit": "lot-b", "sections": [
                {"article_ids": ["LEGIARTI2"], "text": "Exception à l’autorisation."}]})
        self.assertIsNone(self.resolve())

    def test_merge_of_a_covering_cross_check_or_red_team_invalidates(self):
        for path, value in (
                ("contributions/cross-check/inter-ab.json", {
                    "mission": "cross-check", "unit": "inter-ab", "conclusion": "regrouper", "text": "Règle commune.",
                    "sources": [{"article_id": "LEGIARTI1", "analysis": "A."}, {"article_id": "LEGIARTI2", "analysis": "B."}],
                    "cases": [{"kind": "nominal", "article_ids": ["LEGIARTI1", "LEGIARTI2"], "facts": "F",
                               "source_outcome": "X", "draft_outcome": "X"}]}),
                ("contributions/red-team/lot-a.json", {"mission": "red-team", "unit": "lot-a", "sections": [
                    {"article_ids": ["LEGIARTI1"], "text": "Faille du lot A."}]})):
            with self.subTest(path=path):
                self.merged_after_seal(path, value)
                self.assertIsNone(self.resolve())
                for tree in self.trees.values():
                    tree.pop(path, None)
                (self.root / path).unlink()
                self.pr["base"]["sha"], self.pr["head"]["sha"] = self.old_base, self.old_head
                admin_tree.cache_clear()
                changed_tree_paths.cache_clear()

    def test_corpus_and_review_inputs_still_invalidate_every_proof(self):
        for path in ("corpus/articles/lot-a.json", "corpus/articles/lot-b.json", "corpus/units.json",
                     "docs/review.md", "scripts/verdict_proof.py"):
            with self.subTest(path=path):
                self.seal()
                self.advance()
                saved = self.trees[self.base][path]
                for sha in (self.base, self.head):
                    self.trees[sha][path] = dict(saved, sha="9" * 40)
                admin_tree.cache_clear()
                self.assertIsNone(self.resolve())
                for sha in (self.base, self.head):
                    self.trees[sha][path] = saved
                self.pr["base"]["sha"], self.pr["head"]["sha"] = self.old_base, self.old_head
                admin_tree.cache_clear()
                changed_tree_paths.cache_clear()

    def test_citing_a_common_third_article_does_not_link_two_lots(self):
        self.add_lot_c()
        self.set_everywhere("corpus/articles/lot-a.json", [{"id": "LEGIARTI1", "number": "L1-1",
            "text": "Selon l’article L. 3-1.", "path": ["Partie législative", "Titre lot-a", "Chapitre I"]}])
        original = self.merged_after_seal("contributions/simplify/lot-b.json", {"mission": "simplify", "unit": "lot-b",
            "sections": [{"article_ids": ["LEGIARTI2"], "text": "Selon l’article L. 3-1."}]})
        self.assertEqual(self.resolve().fingerprint, original.fingerprint)
        self.add_to_base("contributions/simplify/lot-c.json", {"mission": "simplify", "unit": "lot-c",
            "sections": [{"article_ids": ["LEGIARTI3"], "text": "Règle c réécrite."}]})
        self.assertIsNone(self.resolve())

    def test_relative_scope_levels_follow_the_corpus_hierarchy(self):
        from verdict_proof import implicit_references
        part = ["Partie réglementaire", "Quatrième partie : Santé", "Livre III : Équipements", "Chapitre II : Règles"]
        other = ["Partie réglementaire", "Cinquième partie : Emploi", "Livre Ier : Dispositifs", "Chapitre II : Règles"]
        sibling = ["Partie réglementaire", "Quatrième partie : Santé", "Livre IV : Risques", "Chapitre Ier : Champ"]
        source = {"A": {"path": part}, "B": {"path": other}, "C": {"path": sibling}}
        # « présente partie » designates the numbered part, not the whole Partie réglementaire.
        self.assertEqual(implicit_references({"text": "la présente partie"}, [source["A"]], source), {"A", "C"})
        # A level absent from the article's hierarchy: its deepest higher heading.
        self.assertEqual(implicit_references({"text": "la présente section"}, [source["A"]], source), {"A"})
        self.assertEqual(implicit_references({"text": "le présent titre"}, [source["A"]], source), {"A"})
        self.assertEqual(implicit_references({"text": "le présent code ; le code pénal ; ci-dessus"},
                                             [source["A"]], source), set())
        # An ambiguous or empty hierarchy still pins everything.
        self.assertEqual(implicit_references({"text": "le présent livre"}, [{"path": None}], source), set(source))
        self.assertEqual(implicit_references({"text": "le présent livre"}, [{"path": ["Partie réglementaire"]}],
                                             source), set(source))

    def test_shared_regulatory_numbering_ranges_are_resolved(self):
        index = {"R3243-1": {"R1"}, "D3243-2": {"D2"}, "R3243-9": {"R9"}, "L3243-3": {"L3"}, "D3243-8": {"D8"}}
        self.assertEqual(references({"text": "articles R. 3243-1 à D. 3243-8"}, index), {"R1", "D2", "D8"})
        # A range mixing law and regulation numbers, or reversed bounds, stays fail-closed.
        everything = {ref for refs in index.values() for ref in refs}
        self.assertEqual(references({"text": "articles L. 3243-1 à R. 3243-9"}, index), everything)
        self.assertEqual(references({"text": "articles R. 3243-9 à R. 3243-1"}, index), everything)

    def test_indexed_references_match_the_full_scan(self):
        from verdict_proof import _hierarchy_index, _parsed_numbers, implicit_references
        index = {"R3243-1": {"R1"}, "D3243-2": {"D2"}, "R3243-9": {"R9"}, "L3243-3": {"L3"},
                 "D3243-8": {"D8"}, "Annexe": {"AX"}}
        parsed = _parsed_numbers(index)
        samples = (
            {"text": "articles R. 3243-1 à D. 3243-8"},
            {"text": "articles L. 3243-1 à R. 3243-9"},
            {"text": "articles R. 3243-9 à R. 3243-1"},
            {"text": "Articles L. 1233-1\nà L. 1233-50"},
            {"text": "hors plage"},
        )
        wide = {"L1233-1": {"LEGIARTI1"}, "L1233-20": {"LEGIARTI2"}, "L1233-50": {"LEGIARTI3"}}
        for sample in samples:
            self.assertEqual(references(sample, index, parsed), references(sample, index))
        self.assertEqual(references(samples[0], wide, _parsed_numbers(wide)), references(samples[0], wide))
        part = ["Partie réglementaire", "Quatrième partie : Santé", "Livre III : Équipements", "Chapitre II : Règles"]
        other = ["Partie réglementaire", "Cinquième partie : Emploi", "Livre Ier : Dispositifs", "Chapitre II : Règles"]
        sibling = ["Partie réglementaire", "Quatrième partie : Santé", "Livre IV : Risques", "Chapitre Ier : Champ"]
        source = {"A": {"path": part}, "B": {"path": other}, "C": {"path": sibling}}
        indexed = _hierarchy_index(source)
        for text in ("la présente partie", "la présente section", "le présent titre", "le présent livre"):
            self.assertEqual(implicit_references({"text": text}, [source["A"]], source, indexed),
                             implicit_references({"text": text}, [source["A"]], source))
        self.assertEqual(implicit_references({"text": "le présent livre"}, [{"path": None}], source, indexed),
                         implicit_references({"text": "le présent livre"}, [{"path": None}], source))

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


def correction_blob(b):
    return hashlib.sha1(b"blob " + str(len(b)).encode() + b"\0" + b).hexdigest()


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        text = '{"mission":"simplify","cases":[{"facts":"Léa attend 5 jours.","result":"oui"},{"facts":"Léa attend 5 jours.","result":"non"}]}\n'
        path = "contributions/simplify/lot.json"
        data = text.encode()
        self.prev = dict(head="a"*40, base="b"*40, path=path, blob=correction_blob(data), data=data,
                         repository_id=15, pr=113, applicable_comment=17, full_diff_paths=[path],
                         context={k: hashlib.sha256(k.encode()).hexdigest() for k in CORRECTION_CONTEXT})
        self.curr = deepcopy(self.prev)
        self.curr.update(head="c"*40, base="d"*40)
        self.set_current(text.replace("5 jours", "six jours", 1))
        self.comment = dict(verdict="corriger", comment=17, head=self.prev["head"],
                            base=self.prev["base"], blob=self.prev["blob"])
        self.zones = [dict(path=["cases", 0, "facts"], key="R1", offset=11, excerpt="5 jours"),
                      dict(path=["cases", 1, "result"], key="R2", offset=0, excerpt="non")]
        self.repls = {"R1": "six jours"}

    def set_current(self, text):
        data = text.encode()
        self.curr.update(blob=correction_blob(data), data=data)

    def plan(self, *, ancestry=True):
        return correction_scope(self.prev, self.curr, self.comment, self.zones, self.repls,
                                ancestry_verified=ancestry)

    def ordinary(self, **opts):
        self.assertEqual(self.plan(**opts)["route"], "ordinary_review")

    def test_exact_requested_string_and_current_base(self):
        # Active second point must still be replayed even though it did not change.
        self.assertEqual(self.plan(), {"route":"replay_requested_points","requests":["R1","R2"]})

    def test_another_case_with_identical_text_is_not_the_requested_case(self):
        self.set_current(self.prev["data"].decode().replace("5 jours.", "six jours.").replace("six jours.", "5 jours.", 1))
        self.ordinary()

    def test_unrequested_edit_in_same_field_or_elsewhere(self):
        for a, b in [("attend six", "exige six"), ("oui", "non"), ('"mission":', '"mission" :')]:
            with self.subTest(a=a):
                self.setUp()
                self.set_current(self.curr["data"].decode().replace(a, b))
                self.ordinary()

    def test_new_field_and_injected_json(self):
        self.repls["R1"] = '5 jours.","article_id":"un autre'
        self.set_current(self.prev["data"].decode().replace("5 jours", self.repls["R1"], 1))
        self.ordinary()

    def test_missing_or_changed_trusted_inputs(self):
        for k in sorted(CORRECTION_CONTEXT):
            with self.subTest(k=k):
                self.setUp()
                self.curr["context"][k] = "e"*64
                self.ordinary()
                del self.curr["context"][k]
                self.ordinary()

    def test_replaced_or_inapplicable_request(self):
        for k, v in [("comment",18),("verdict","accepter"),("head","e"*40),("base","f"*40),("blob","0"*40)]:
            with self.subTest(k=k):
                self.setUp()
                self.comment[k]=v
                self.ordinary()
        self.setUp()
        self.curr["applicable_comment"] = 18
        self.ordinary()

    def test_base_only_and_unproved_ancestry(self):
        self.ordinary(ancestry=False)
        self.set_current(self.prev["data"].decode())
        self.assertEqual(self.plan(), {"route": "no_returned_correction"})

    def test_incomplete_or_wider_file_diff_and_blob_mismatch(self):
        for k, v in [("full_diff_paths", []), ("full_diff_paths", self.prev["full_diff_paths"]+["README"]),
                     ("blob", "a"*40),("path","x.json"),("repository_id", False),("pr",112)]:
            with self.subTest(k=k):
                self.setUp()
                self.curr[k] = v
                self.ordinary()

    def test_ambiguous_duplicated_or_overlapping_zone(self):
        self.zones.append(dict(self.zones[0]))
        self.ordinary()
        self.zones[-1]["key"] = "R3"
        self.ordinary()

    def test_disallow_cut_in_escape_and_invalid_utf8(self):
        old = r'{"facts":"\u00e9"}'
        for doc, raw in [(self.prev,old), (self.curr,old.replace("e9","e8"))]:
            doc.update(data=raw.encode(),blob=correction_blob(raw.encode()))
        self.comment["blob"] = self.prev["blob"]
        self.zones=[dict(path=["facts"],key="R1",offset=4,excerpt="e9")]
        self.repls={"R1":"e8"}
        self.ordinary()
        self.zones[0].update(offset=0,excerpt=r"\u00e9")
        self.repls={"R1": r"\u00e8"}
        self.assertEqual(self.plan()["route"], "replay_requested_points")
        self.curr.update(data=b"\xff",blob=correction_blob(b"\xff"))
        self.ordinary()

    def test_duplicate_keys_invalid_json_and_unmatched_excerpt(self):
        for raw in ['{"facts":"a","facts":"b"}', '{"facts":NaN}', '{"facts":"a/"']:
            self.prev.update(blob=correction_blob(raw.encode()),data=raw.encode())
            self.comment["blob"]=self.prev["blob"]
            self.ordinary()
        self.setUp()
        self.zones[0]["offset"]=10
        self.ordinary()

    def test_added_array_item_and_extra_status_never_imply_acceptance(self):
        self.set_current(self.curr["data"].decode().replace("]}",',{"facts":"autre"}]}'))
        self.ordinary()
        self.setUp()
        self.curr["can_publish"] = True
        self.assertNotIn("verdict", self.plan())
        self.assertNotIn("can_publish", self.plan())


class ReviewNotesTests(unittest.TestCase):
    def packet(self, replay, findings, *, stage="return", reread=True, requested=None):
        from verdict_proof import review_notes
        return review_notes(stage, list(replay) if requested is None else requested,
                            replay, findings, second_read_complete=reread)

    def finding(self, key, origin, **fields):
        entry = dict(id=key, origin=origin, passage="Cas 1, faits", facts="S a reçu la lettre le 12.",
                     rule_and_version="Article et version figée", source_outcome="Délai en cours",
                     candidate_outcome="Échéance présentée comme expirée", expected_change="Préciser la date")
        return dict(entry, **fields)

    def test_first_round_groups_all_model_verified_blockers_without_style(self):
        notes = self.packet({}, [self.finding("seuil","initial"), self.finding("délai","initial"),
                                 dict(id="conseil", origin="style", advice="Réduire la répétition")], stage="first")
        self.assertEqual(notes["blocking"], ["seuil","délai"])
        self.assertEqual(notes["style"], ["conseil"])
        self.assertEqual(notes["safety_holds"], [])

    def test_satisfied_point_never_reappears_and_preexisting_material_holds(self):
        notes = self.packet({"R1":"satisfied","R2":"uncertain"},
                            [self.finding("délai","requested",request="R2"),
                             self.finding("débit","preexisting"),
                             self.finding("seuil","introduced",change_and_cause="Le seuil modifié s’étend au cas 4.")])
        self.assertEqual(notes["satisfied"], ["R1"])
        self.assertEqual(notes["blocking"], ["délai","seuil"])
        self.assertEqual(notes["safety_holds"], ["débit"])
        self.assertNotIn("verdict", notes)
        self.assertNotIn("can_publish", notes)

    def test_missing_model_reread_previous_replay_or_evidence_gets_no_packet(self):
        for packet in [self.packet({},[],stage="first",reread=False),
                       self.packet({"R1":"satisfied"},[],requested=["R1","R2"]),
                       self.packet({"R1":"unresolved"},[]),
                       self.packet({"R1":"satisfied"},[self.finding("m","requested",request="R1")]),
                       self.packet({"R1":"satisfied"},[self.finding("m","introduced")]),
                       self.packet({"R1":"satisfied"},[self.finding("m","preexisting",rule_and_version="")])]:
            self.assertEqual(packet["route"], "complete_review_notes")


    def test_392_fulfilled_request_and_conflicting_annex_need_a_separate_review(self):
        from verdict_proof import review_notes
        model = {"act_and_version": "Arrêté du 27 juin 2025, modèle applicable",
                 "citation": "https://www.legifrance.gouv.fr/loda/id/JORFTEXT000051806498/2026-05-23",
                 "annex_and_article": "Première annexe, articles 6 et 8",
                 "exact_clause": "durée minimale fixée à huit ans",
                 "effect_and_rank": "La durée que l’on peut convenir ne suffit pas à résoudre le renvoi de la loi."}
        omitted = self.finding("instruction-antérieure", "preexisting",
                               facts="Convention de dix ans ; dénonciation la neuvième année.")
        def prepare(record):
            return review_notes("return", ["R1"], {"R1": "satisfied"}, [omitted],
                                second_read_complete=True, model_clauses=[record])
        for k in model:
            with self.subTest(k=k):
                self.assertEqual(prepare(dict(model, **{k: ""}))["route"], "complete_review_notes")
        packet = prepare(model)
        self.assertEqual(packet["satisfied"], ["R1"])
        self.assertEqual(packet["safety_holds"], ["instruction-antérieure"])
        self.assertEqual(packet["blocking"], [])
        self.assertNotIn("verdict", packet)


class PairPlanningTests(unittest.TestCase):
    """Offline preflight never publishes or manufactures a durable authorization."""

    def setUp(self):
        import base64
        from verdict_proof import pair_offline_preflight
        self.preflight = pair_offline_preflight
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base, self.merge = 'b'*40, 'c'*40
        self.heads = ['1'*40, '2'*40]
        units = ['lot-a', 'lot-b']
        ids = ['LEGIARTI1', 'LEGIARTI2']
        self.paths = [f'contributions/simplify/{unit}.json' for unit in units]

        def entry(name, raw):
            sha = hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()
            return dict(path=name, sha=sha, type='blob', mode='100644')

        tree = []
        def write(name, obj):
            raw = json.dumps(obj).encode()
            dest = self.root / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(raw)
            tree.append(entry(name, raw))

        write('corpus/units.json', [dict(id=u, article_ids=[i]) for u, i in zip(units,ids)])
        write('corpus/manifest.json', {'code_id':'LEGITEXT1','as_of':'2026-12-03'})
        for name in REVIEW_INPUTS:
            write(name, 'Document de confiance.')
        for n, unit in enumerate(units):
            write(f'corpus/articles/{unit}.json', [dict(id=ids[n], number=f'L{n+1}-1', text='Règle locale.',
                  path=['Partie législative', f'Titre {unit}', 'Chapitre I'])])
        def tree_route(sha):
            return f'git/trees/{sha}?recursive=1'
        self.tree_route = tree_route
        responses = {'git/ref/heads/main':{'object':{'sha':self.base}},
                     tree_route(self.base):dict(truncated=False,tree=tree)}
        self.blobs=[]
        for n, unit in enumerate(units):
            doc = dict(mission='simplify',unit=unit,sections=[dict(article_ids=[ids[n]],text='Règle locale.')])
            raw = json.dumps(doc).encode()
            row = entry(self.paths[n],raw)
            self.blobs.append(row['sha'])
            head = self.heads[n]
            responses[f"git/blobs/{row['sha']}"] = dict(encoding='base64',content=base64.b64encode(raw).decode())
            responses[tree_route(head)] = dict(truncated=False,tree=tree+[row])
            responses[f'compare/{self.base}...{head}?per_page=1'] = dict(status='ahead',merge_base_commit=dict(sha=self.base))
            responses[f'pulls/{n+1}'] = dict(number=n+1,draft=False,state='open',merged=False,body=f'Closes #{n+11}',
                  head={'sha':head},base={'sha':self.base,'ref':'main','repo':{'id':99}})
        self.links=[]
        proposals=[]
        for n in range(2):
            peer=1-n
            reason="Attribution distincte et règle locale dans le cas voisin."
            item=dict(pr=peer+1, head=self.heads[peer], path=self.paths[peer],blob=self.blobs[peer],
                  candidate_blob=self.blobs[n],scope_a=[units[peer]],scope_b=[units[n]],
                  analysis_a=reason,analysis_b=reason,independence=reason)
            self.links.append(item)
            proposals.append({'pr':n+1,'body':self.body(n,item)})
        self.packet=dict(proposals=proposals,pending=[],inventory_complete=True,responses=responses)
        self.responses=responses

    def body(self, n, item):
        return (f'/orchestrateur accepter {self.heads[n]} {self.base}\n'
                'Examen des cas et de la contre-épreuve indépendante.\n'
                '<!-- integration-prevue:v1\n'+json.dumps(item)+'\n-->\n'
                '<!-- debut-revue:2026-12-06T10:00:00Z -->')

    def plan(self):
        return self.preflight(self.root,self.packet)

    def test_preflight_is_reciprocal_read_only_and_capped(self):
        before=deepcopy(self.packet)
        result=self.plan()
        self.assertTrue(result['routing_only'])
        self.assertEqual(result['next']['pr'],1)
        self.assertEqual(self.packet,before)
        for pending in (result['pair'], [result['pair'][1]], [dict(result['pair'][0],head='d'*40)]):
            self.packet['pending']=pending
            self.assertIsNone(self.plan()['pair'])
        self.packet['pending']=result['pair'][:1]
        self.assertEqual(self.plan()['next']['pr'],2)
        self.packet['inventory_complete']=False
        self.assertIsNone(self.plan()['pair'])

    def test_no_pair_if_uncertain_inventory_candidate_or_tree(self):
        initial=deepcopy(self.packet)
        for field, val in [('state','closed'), ('draft',True), ('body','Closes #11'), ('head',{'sha':'f'*40})]:
            with self.subTest(field=field):
                self.packet=deepcopy(initial)
                self.packet['responses']['pulls/2'][field]=val
                self.assertIsNone(self.plan()['pair'])
        self.packet=deepcopy(initial)
        self.packet['responses'][self.tree_route(self.heads[0])]['tree'].append(
            dict(path='surplus',type='blob',mode='100644',sha='f'*40))
        self.assertIsNone(self.plan()['pair'])
        self.packet=deepcopy(initial)
        del self.packet['responses']['pulls/1']
        self.assertEqual(self.plan(),dict(pair=None,missing_read='pulls/1'))
        self.packet=deepcopy(initial)
        (self.root/'corpus/units.json').write_text('[]')
        self.assertIsNone(self.plan()['pair'])

    def test_quoted_ambiguous_or_contradictory_stanza_does_not_route(self):
        from verdict_proof import pair_declaration
        item=self.links[0]
        body=self.body(0,item)
        self.assertEqual(pair_declaration(body+'\n<!-- rectification-modele:17 -->'),item)
        for text in (body+body,body.replace('integration-prevue:v1','integration-prevue:v2'),
                     body.replace('<!-- integration','> <!-- integration'), '~~~\n'+body,
                     body.replace('"pr":', '"pr": 9, "pr":'),self.body(0,dict(item,scope_b=item['scope_a'])),
                     self.body(0,dict(item,pr=True)),self.body(0,dict(item,independence='indépendant'))):
            self.assertIsNone(pair_declaration(text))
        self.packet['proposals'][0]['body']=self.body(0,dict(item,scope_b=['lot-z']))
        self.assertIsNone(self.plan()['pair'])

    def test_transfer_requires_exact_other_protected_merge(self):
        from orchestrator_gate import decode
        from verdict_proof import reviewer_independence_pair
        packet=self.responses
        head=self.heads[0]
        packet[self.tree_route(self.merge)]=packet[self.tree_route(head)]
        packet[f'compare/{self.base}...{self.merge}?per_page=1']=dict(status='ahead',merge_base_commit=dict(sha=self.base))
        commit=dict(sha=self.merge,parents=[dict(sha=self.base),dict(sha=head)])
        packet[f'git/commits/{self.merge}']=commit
        other=packet['pulls/1']
        other.update(state='closed',merged=True,merged_by={'type':'Bot','login':'github-actions[bot]'},merge_commit_sha=self.merge)
        pr=packet['pulls/2']
        pr['base']['sha']=self.merge
        selected=(dict(body=self.packet['proposals'][1]['body']),self.heads[1],self.base,'accepter')
        class Reader:
            def request(_, endpoint):
                return packet[endpoint]
            def blob(_, sha):
                return decode(packet[f'git/blobs/{sha}'])
        def check():
            return reviewer_independence_pair(Reader(),pr,selected,self.paths[1],self.blobs[1])
        self.assertEqual(check()['path'],self.paths[0])
        for field,value in (('merged_by',dict(type='User',login='owner')),('merge_commit_sha','f'*40),('merged',False)):
            initial=other[field]
            other[field]=value
            self.assertIsNone(check())
            other[field]=initial
        commit['parents'].reverse()
        self.assertIsNone(check())
        commit['parents'].reverse()
        packet[f'git/blobs/{self.blobs[0]}']['content']='Zg=='
        self.assertIsNone(check())




class PairArchiveTests(unittest.TestCase):
    def test_cache_is_data_only_and_full_current_tree_wins(self):
        import hashlib, io, tarfile, tempfile, verdict_proof
        from pathlib import Path
        from unittest.mock import patch
        def oid(b): return hashlib.sha1(b"blob " + str(len(b)).encode() + b"\0" + b).hexdigest()
        files = {"corpus/units.json": b"[]", "corpus/manifest.json": b"{}"}
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:xz") as tf:
            for path, data in {**files, "../outside":b"x", "scripts/not-trusted.py":b"x"}.items():
                member = tarfile.TarInfo(path)
                member.size = len(data)
                tf.addfile(member, io.BytesIO(data))
        archive = buf.getvalue()
        files["corpus/manifest.json"] = b"new"
        tree = dict(truncated=False, tree=[dict(path=p,type="blob",mode="100644",sha=oid(d)) for p,d in files.items()])
        with tempfile.TemporaryDirectory() as tmp, patch.object(verdict_proof, "PAIR_ARCHIVE_BLOB", oid(archive)):
            out = Path(tmp)/"out"; out.mkdir()
            def prepare(**kw): return verdict_proof.prepare_pair_tree(out,tree,archive,kw)
            self.assertEqual(prepare(), ["corpus/manifest.json"])
            with self.assertRaises(ValueError): prepare(**{oid(b"new"):b"wrong"})
            self.assertEqual(list(out.iterdir()), [])
            self.assertEqual(prepare(**{oid(b"new"):b"new"}), [])
            self.assertEqual((out/"corpus/manifest.json").read_bytes(), b"new")
            self.assertFalse((out/"scripts").exists())
            self.assertFalse((out.parent/"outside").exists())
            with self.assertRaises(ValueError): prepare(**{oid(b"new"):b"new"})


if __name__ == "__main__":
    unittest.main()
