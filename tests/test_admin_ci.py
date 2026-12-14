import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from admin_ci import eligible_head


class AdminCITest(unittest.TestCase):
    head = "a" * 40
    base = "b" * 40

    def setUp(self):
        self.repository = {"id": 3, "owner": {"id": 5}, "full_name": "owner/project", "default_branch": "main"}
        self.pr = {"number": 12, "state": "open", "draft": False, "user": {"id": 5, "login": "owner"},
                   "head": {"sha": self.head, "repo": self.repository}, "changed_files": 2,
                   "base": {"sha": self.base, "ref": "main", "repo": self.repository}}
        self.event = {"repository": self.repository, "pull_request": self.pr,
                      "inputs": {"pr": "12", "head": self.head, "base": self.base}}
        self.api = Mock()
        self.api.request.return_value = {"merge_base_commit": {"sha": self.base}}
        self.live = self.enterContext(patch("admin_ci.live_pr", return_value=self.pr))
        self.scope = self.enterContext(patch("admin_ci.owner_admin_change", return_value=True))

    def head_for(self, trigger="workflow_dispatch", ref="refs/heads/main"):
        return eligible_head(self.api, self.event, trigger, ref, self.base)

    def test_supported_triggers_verify_the_live_pull_and_paths(self):
        for trigger in ("workflow_dispatch", "pull_request_target"):
            with self.subTest(trigger=trigger):
                self.assertEqual(self.head_for(trigger), self.head)
                self.live.assert_called_with(self.api, 12, "main")
                self.scope.assert_called_with(self.api, "owner/project", "owner", "owner/project",
                                              self.head, self.base, 2)
        self.scope.return_value = False
        self.assertIsNone(self.head_for())

    @patch("admin_ci.explicit_tooling_route")
    def test_explicit_route_checks_classification_and_current_ancestry(self, route):
        self.scope.return_value = False
        for disposition, expected in (("classification", None), ("technical", self.head)):
            with self.subTest(disposition=disposition):
                route.return_value = disposition
                self.assertEqual(self.head_for(), expected)
                route.assert_called_with(self.api, "owner/project", 12, "owner", "owner/project",
                                         self.head, self.base, 2)
        self.api.request.return_value = {"merge_base_commit": {"sha": "c" * 40}}
        self.assertIsNone(self.head_for())
        route.reset_mock()
        self.pr["head"]["sha"] = "d" * 40
        self.assertIsNone(self.head_for())
        route.assert_not_called()

    def test_stale_or_unverifiable_ancestry_blocks_candidate_execution(self):
        for comparison in ({"merge_base_commit": {"sha": "c" * 40}}, {}):
            with self.subTest(comparison=comparison):
                self.api.request.return_value = comparison
                self.assertIsNone(self.head_for())
                self.api.request.assert_called_with(f"compare/{self.base}...{self.head}?per_page=1")

    def test_rejects_forks_other_authors_and_changed_revisions(self):
        for change in [
            {"head": {"sha": self.head, "repo": {**self.repository, "id": 6}}},
            {"head": {"sha": self.head, "repo": None}},
            {"user": {"id": 9, "login": "another"}},
            {"head": {**self.pr["head"], "sha": "c" * 40}},
            {"base": {**self.pr["base"], "sha": "c" * 40}},
            {"base": {**self.pr["base"], "ref": "another"}},
            {"state": "closed"}, {"draft": True},
        ]:
            with self.subTest(change=change):
                self.live.return_value = {**self.pr, **change}
                self.assertIsNone(self.head_for())
        self.scope.assert_not_called()

    def test_manual_dispatch_requires_the_current_trusted_branch_and_pair(self):
        self.assertIsNone(self.head_for(ref="refs/heads/proposed-workflow"))
        self.assertIsNone(self.head_for(trigger="pull_request"))
        self.event["inputs"]["head"] = "invalid"
        self.assertIsNone(self.head_for())
        self.event["inputs"].update(head=self.head, base="c" * 40)
        self.assertIsNone(self.head_for())
        self.live.assert_not_called()
