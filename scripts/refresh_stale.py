"""Refresh an assigned contribution only when the ordinary gate requires the new base."""
import os
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote

from merge_approved import review_pages
from orchestrator_gate import DECISION, GitHub, all_comments, evaluate, pr_number, revision, verdict
from review_sweep import BOT, login, pull_requests
from validate_contribution import Invalid

STALE = 'Actualiser la branche de la PR depuis main.'
BASE_MOVED = 'La branche de base a avancé. Relancer le contrôle.'


def stale_hint(row, tip):
    # BEHIND also catches a previous green decision invalidated by a change to main.
    if row['baseRefOid'] != tip or row.get('mergeStateStatus') == 'BEHIND':
        return True
    for node in row['commits']['nodes']:
        commit = node['commit']
        status = (commit.get('status') or {}).get('context') or {}
        if (commit['oid'] == row['headRefOid'] and login(status.get('creator')) == BOT
                and (status.get('state') == 'SUCCESS' or
                     (status.get('state') == 'FAILURE' and status.get('description') in {STALE, BASE_MOVED}))):
            return True
    return False


def editable(pr, repository, branch):
    source = pr['head'].get('repo')
    if (pr['state'] != 'open' or pr['draft'] or pr['base']['ref'] != branch or not source
            or pr['base']['repo']['full_name'].casefold() != repository.casefold() or pr['mergeable'] is not True):
        return False
    if source['full_name'].casefold() == repository.casefold():
        return pr['head']['ref'] not in {branch, 'agent-ledger', 'review-ledger'}
    return pr.get('maintainer_can_modify') is True


def contributor_action(api, reviewer, number, head):
    # A newer base alone cannot clear a correction requested on unchanged contributor work.
    decision = None
    for item in all_comments(api, number):
        lines = (item.get('body') or '').strip().splitlines()
        match = DECISION.fullmatch(lines[0]) if lines else None
        if match and match[2] == head:
            decision = verdict([item], reviewer, head, match[3]) or decision
    return decision in {'corriger', 'hors-mandat'}


def base_tip(api, branch):
    return api.request('git/ref/heads/' + quote(branch, safe=''))['object']['sha']


def based_on(api, base, head):
    return api.request(f'compare/{base}...{head}?per_page=1')['merge_base_commit']['sha'] == base


def dispatch_updated_review(api, repository, branch, number, old_head):
    # The branch update is asynchronous. GITHUB_TOKEN-driven pushes may suppress synchronize events.
    # If GitHub is still computing the head, the periodic sweep dispatches any head without a gate.
    for delay in (0, 2, 4, 8, 12, 18):
        if delay:
            time.sleep(delay)
        pr = api.request(f'pulls/{number}')
        if pr['state'] != 'open' or pr['draft'] or pr['base']['ref'] != branch:
            return
        if pr['head']['sha'] != old_head:
            subprocess.run(['gh', 'workflow', 'run', 'review.yml', '--repo', repository,
                            '--ref', branch, '-f', f'pr={number}'], check=True)
            return
    print(f'PR #{number} · branche en cours d’actualisation, reprise par la file périodique.')


def refresh(api, repository, branch, reviewer, root, row, base):
    number = pr_number(row['number'])
    pr = api.request(f'pulls/{number}')
    head = row['headRefOid']
    if not editable(pr, repository, branch) or pr['head']['sha'] != head or based_on(api, base, head):
        return False
    try:
        # REST/GraphQL PR metadata can lag main. Evaluate against the actual ref and trusted checkout.
        evaluate(api, root, {**pr, 'base': {**pr['base'], 'sha': base}}, reviewer)
    except Invalid as error:
        if str(error) != STALE:
            return False
    else:
        return False
    for fresh in review_pages(repository, number):
        if (fresh['state'] != 'OPEN' or fresh['isDraft'] or fresh['baseRefName'] != branch
                or fresh['headRefOid'] != head or fresh['mergeable'] != 'MERGEABLE'
                or fresh['reviewDecision'] == 'CHANGES_REQUESTED'
                or any(r['state'] == 'CHANGES_REQUESTED' for r in fresh['latestOpinionatedReviews']['nodes'])):
            return False
    if contributor_action(api, reviewer, number, head):
        return False
    latest = api.request(f'pulls/{number}')
    if (not editable(latest, repository, branch) or revision(latest) != revision(pr)
            or base_tip(api, branch) != base):
        return False
    api.request(f'pulls/{number}/update-branch', {'expected_head_sha': head}, method='PUT')
    return True


def run(api, repository, branch, reviewer, root, rows):
    tip = base_tip(api, branch)
    for row in rows:
        if row['isDraft'] or not stale_hint(row, tip):
            continue
        try:
            if refresh(api, repository, branch, reviewer, root, row, tip):
                print(f"Actualisation demandée pour la PR #{row['number']}. La nouvelle révision sera revue.")
                dispatch_updated_review(api, repository, branch, row['number'], row['headRefOid'])
                return
        except HTTPError as error:
            # In particular, an App token can lack contents:write on a contributor's fork.
            if error.code not in (403, 404, 405, 409, 422):
                raise
            print(f"PR #{row['number']} · actualisation indisponible (HTTP {error.code}).")


if __name__ == '__main__':
    repo = os.environ['GITHUB_REPOSITORY']
    default = os.environ['DEFAULT_BRANCH']
    owner = os.environ.get('ORCHESTRATOR_REVIEWER') or repo.split('/')[0]
    run(GitHub(repo, os.environ['GH_TOKEN']), repo, default, owner, Path.cwd(), pull_requests(repo, default))
