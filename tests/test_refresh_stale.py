import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import refresh_stale as target
from validate_contribution import Invalid

HEAD, BASE, OLD = 'a'*40, 'b'*40, 'c'*40
REPO = 'alexmasmej/code-du-travail'
ROW = {'number': 8, 'headRefOid': HEAD, 'baseRefOid': BASE, 'isDraft': False,
       'commits': {'nodes': [{'commit': {'oid': HEAD, 'status': {'context': {
           'state': 'FAILURE', 'description': target.STALE, 'creator': {'login': target.BOT}}}}}]}}


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.pr = {'number': 8, 'base': {'ref': 'main', 'sha': BASE, 'repo': {'full_name': REPO}},
                   'head': {'sha': HEAD, 'ref': 'work', 'repo': {'full_name': REPO}}, 'state': 'open',
                   'mergeable': True, 'draft': False, 'body': 'Closes #7', 'maintainer_can_modify': True}
        self.page = {'state': 'OPEN', 'isDraft': False, 'baseRefName': 'main', 'mergeable': 'MERGEABLE',
                     'headRefOid': HEAD, 'baseRefOid': BASE, 'reviewDecision': None,
                     'latestOpinionatedReviews': {'nodes': []}}
        self.api = Mock()
        self.common = {'pulls/8': self.pr, 'git/ref/heads/main': {'object': {'sha': BASE}},
                       f'compare/{BASE}...{HEAD}?per_page=1': {'merge_base_commit': {'sha': OLD}}}
        self.api.request.side_effect = lambda path, *args, **kwargs: self.common.get(path)
        self.gate = self.enterContext(patch.object(target, 'evaluate', side_effect=Invalid(target.STALE)))
        self.pages = self.enterContext(patch.object(target, 'review_pages', return_value=[self.page]))
        self.items = self.enterContext(patch.object(target, 'all_comments', return_value=[]))

    def refresh(self):
        return target.refresh(self.api, REPO, 'main', 'Reviewer', Path('.'), ROW, BASE)

    def test_clean_conditional_update_and_editable_fork(self):
        for repo in [REPO, 'other/fork']:
            self.pr['head']['repo']['full_name'] = repo
            self.assertTrue(self.refresh())
            self.api.request.assert_called_with('pulls/8/update-branch', {'expected_head_sha': HEAD}, method='PUT')
        self.pr['maintainer_can_modify'] = False
        self.assertFalse(self.refresh())

    def test_other_gate_outcomes_or_conflict(self):
        self.gate.side_effect = Invalid('Une autre PR occupe cette attribution.')
        self.assertFalse(self.refresh())
        self.gate.side_effect = None
        self.gate.return_value = ('success', 'Dossier conforme.')
        self.assertFalse(self.refresh())
        self.gate.side_effect = Invalid(target.STALE)
        self.pr['mergeable'] = False
        self.assertFalse(self.refresh())
        self.pages.assert_not_called()

    def test_negative_decision_for_same_head_on_previous_base(self):
        self.items.return_value = [{'body': f'/orchestrateur corriger {HEAD} {OLD}\n' + 'motif ' * 20,
                                    'user': {'login': 'reviewer'}}]
        self.assertFalse(self.refresh())
        self.items.return_value[0]['user']['login'] = 'stranger'
        self.assertTrue(self.refresh())

    def test_formal_change_request_on_later_page_or_race(self):
        self.pages.return_value = [self.page, {**self.page, 'latestOpinionatedReviews': {
            'nodes': [{'state': 'CHANGES_REQUESTED'}]}}]
        self.assertFalse(self.refresh())
        self.pages.return_value = [self.page]
        self.api.request.side_effect = [self.pr, {'merge_base_commit': {'sha': OLD}}, {**self.pr, 'body': 'Closes #80'}]
        self.assertFalse(self.refresh())

    def test_require_stale_signal_or_behind_before_deep_check(self):
        self.assertTrue(target.stale_hint(ROW, BASE))
        self.assertTrue(target.stale_hint(dict(ROW, mergeStateStatus='BEHIND', commits={'nodes': []}), BASE))
        self.assertFalse(target.stale_hint(dict(ROW, commits={'nodes': []}), BASE))
        self.assertFalse(target.stale_hint(dict(ROW, headRefOid=OLD), BASE))

    def test_lagging_pr_base_uses_actual_tip_and_duplicate_update_is_avoided(self):
        self.pr['base']['sha'] = OLD
        self.page['baseRefOid'] = OLD
        self.assertTrue(self.refresh())
        self.assertEqual(self.gate.call_args.args[2]['base']['sha'], BASE)
        self.common[f'compare/{BASE}...{HEAD}?per_page=1']['merge_base_commit']['sha'] = BASE
        self.assertFalse(self.refresh())
        self.assertTrue(target.stale_hint(dict(ROW, baseRefOid=OLD, commits={'nodes': []}), BASE))
        hint = dict(ROW, commits={'nodes': [{'commit': {'oid': HEAD, 'status': {'context': {
            'state': 'FAILURE', 'description': target.BASE_MOVED, 'creator': {'login': target.BOT}}}}}]})
        self.assertTrue(target.stale_hint(hint, BASE))

    def test_dispatch_waits_for_changed_head_on_trusted_branch(self):
        self.api.request.side_effect = [self.pr, {**self.pr, 'head': {**self.pr['head'], 'sha': 'd'*40}}]
        with patch.object(target.time, 'sleep') as sleep, patch.object(target.subprocess, 'run') as dispatch:
            target.dispatch_updated_review(self.api, REPO, 'main', 8, HEAD)
        sleep.assert_called_once_with(2)
        dispatch.assert_called_once_with(['gh','workflow','run','review.yml','--repo',REPO,
                                         '--ref','main','-f','pr=8'], check=True)


if __name__ == '__main__':
    unittest.main()
