"""Trusted PR gate: read contributions as blobs, bind Codex's verdict to both commits."""
import base64
from collections import OrderedDict
from copy import deepcopy
import json
import hashlib
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from subprocess import run as run_checkout_git
from urllib.error import HTTPError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen

from dispatch import ApiUsage, digest
from validate_contribution import Invalid, PATH, load_json, read, require, validate


SHA = r"[a-f0-9]{40}"
IMMUTABLE_READ = re.compile(rf"(?:git/(?:trees|commits|blobs)/{SHA}(?:\?recursive=1)?|compare/{SHA}\.\.\.{SHA}\?per_page=1)")
DECISION = re.compile(rf"/orchestrateur (accepter|corriger|hors-mandat) ({SHA}) ({SHA})")
CHECK = "orchestrateur/revue"
# Réviseur délégué : l’application GitHub NanoCorp, exploitée pour le propriétaire
# avec son accord, publie des verdicts selon docs/review.md. Elle s’ajoute au
# compte de décision (propriétaire ou ORCHESTRATOR_REVIEWER) sans le remplacer.
# REST renvoie « nanocorp-app[bot] », GraphQL « nanocorp-app ».
DELEGATED_REVIEWERS = frozenset({"nanocorp-app[bot]", "nanocorp-app"})


def is_reviewer(login, reviewer):
    """Vrai pour le compte de décision configuré ou le réviseur délégué."""
    login = (login or "").casefold()
    return bool(login) and (login == (reviewer or "").casefold() or login in DELEGATED_REVIEWERS)
MAX_BYTES = 512 * 1024
CONDITIONAL_READ_LIMIT = 128
REVIEW_API_RESERVE = 150
# Socket timeout resets on every packet. Cap the whole body so one slow read
# cannot consume the five-minute job before a status is published.
HTTP_TOTAL_SECONDS = 60
HTTP_MAX_BYTES = 32 * 1024 * 1024
GIT_HEAD_TIMEOUT = 15
WEBSITE_STATUS = "Maintenance du site. Revue juridique sans objet."
OWNER_APPROVED = "Maintenance [ADMIN]. Identité du propriétaire, titre et diff du projet vérifiés pour ces versions."
ADMIN_APPROVED = "Maintenance du dépôt. Tests réussis et approbation explicite du propriétaire."
ADMIN_ROUTINE = "Maintenance de pagination. Périmètre vérifié et tests réussis pour ces versions."
ADMIN_WAITING_TESTS = "Maintenance du dépôt. Tests techniques attendus pour ces versions."
ADMIN_WAITING_REBASE = "Maintenance du dépôt. Mettre la branche à jour depuis la base avant validation."
ADMIN_WAITING_APPROVAL = "Maintenance du dépôt. Approbation explicite du propriétaire attendue pour ces versions."
ADMIN_CLASSIFICATION = "Classement maintenance requis. Vérifier le périmètre et la demande personnelle du propriétaire."
ADMIN_FAILED = "Maintenance du dépôt. Les tests techniques de ces versions ont échoué."
ADMIN_WORKFLOW = ".github/workflows/admin-checks.yml"
ADMIN_PATHS = frozenset({
    "README.md", "AGENT.md", "AGENTS.md", "docs/administration.md", "docs/evaluation.md", "docs/review.md",
    ADMIN_WORKFLOW, ".github/workflows/review.yml", ".github/workflows/review-sweep.yml", ".github/workflows/dispatch.yml",
    "scripts/admin_ci.py", "scripts/dispatch.py", "scripts/orchestrator_gate.py",
    "scripts/measure.py", "scripts/review_sweep.py", "scripts/merge_approved.py", "scripts/validate_contribution.py",
    "tests/test_admin_ci.py", "tests/test_dispatch.py", "tests/test_measure.py", "tests/test_merge_approved.py",
    "tests/test_review.py", "tests/test_review_sweep.py", "tests/test_web_reservation.py",
})
WEBSITE_PATH = re.compile(
    r"dist/(?:index\.html|app\.js|style\.css|favicon\.ico|suivi/(?:index\.html|suivi\.(?:js|css))|"
    r"assets/[\w-]+(?:\.[\w-]+)*\.(?:css|js|svg|png|webp|jpg|jpeg|ico|mp4))"
)


class GitHubRateLimit(RuntimeError):
    """The installation cannot serve the remaining requests in this pass."""

    def __init__(self, reason, headers=None):
        headers = headers or {}
        now = int(time.time())
        retry = headers.get("Retry-After", "")
        reset = headers.get("X-RateLimit-Reset", "")
        deadlines = []
        if retry.isdecimal():
            deadlines.append(now + int(retry))
        elif retry:
            try:
                deadlines.append(int(parsedate_to_datetime(retry).timestamp()))
            except (ValueError, TypeError, OverflowError):
                pass
        if reset.isdecimal() and (not deadlines or headers.get("X-RateLimit-Remaining") == "0"):
            deadlines.append(int(reset))
        self.retry_at = max(now + 1, max(deadlines, default=now + 60))
        until = datetime.fromtimestamp(self.retry_at, timezone.utc).isoformat()
        super().__init__(f"{reason} Reprise au plus tôt à {until}.")


class GitHub:
    def __init__(self, repo, token):
        self.url = f"https://api.github.com/repos/{repo}/"
        self.usage = ApiUsage()
        self.reserve = 0
        self._reserve_stop = None
        self._conditional_reads = OrderedDict()
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-du-travail-orchestrateur"}

    def request(self, endpoint, payload=None, *, method=None):
        if payload is None and method in (None, "GET") and IMMUTABLE_READ.fullmatch(endpoint):
            return self._git_read(endpoint)
        return self._request(endpoint, payload, method)

    @lru_cache(maxsize=64)
    def _git_read(self, endpoint):
        # Names, refs, comments, leases, protection and check results must always be live.
        return self._request(endpoint, None, "GET")

    def _request(self, endpoint, payload, method):
        return self._send(self.url + endpoint, payload, method, endpoint)

    def quota_preflight(self):
        # GET /rate_limit does not consume the primary REST budget. Its two
        # pools are distinct; either can block background reconciliation.
        resources = self._send("https://api.github.com/rate_limit", None, "GET", "rate_limit")["resources"]
        for name in ("core", "graphql"):
            pool = resources[name]
            self.usage.remaining[name] = str(pool["remaining"])
            if pool["remaining"] <= self.reserve:
                raise GitHubRateLimit(f"Réserve GitHub atteinte ({name}).",
                                      {"X-RateLimit-Reset": str(pool["reset"])})

    def graphql(self, query, variables):
        data = self._send("https://api.github.com/graphql", {"query": query, "variables": variables},
                          "POST", "graphql")
        errors = data.get("errors", [])
        if any(e.get("type") == "RATE_LIMITED" or "rate limit" in e.get("message", "").lower()
               for e in errors):
            raise GitHubRateLimit("Quota GitHub atteint (GraphQL).", self._last_headers)
        if errors:
            raise RuntimeError(f"Échec GraphQL : {errors[0].get('type', 'erreur')}")
        return data

    def _send(self, url, payload, method, endpoint):
        if self._reserve_stop:
            raise self._reserve_stop
        body = json.dumps(payload).encode() if payload is not None else None
        pool = endpoint if endpoint in ("graphql", "rate_limit") else "core"
        headers = dict(self.headers)
        key = (url, tuple(sorted(headers.items())))
        conditional = pool == "core" and payload is None and method in (None, "GET")
        cached = self._conditional_reads.get(key) if conditional else None
        if cached is not None:
            # Every mutable read still reaches GitHub. Only its authenticated
            # 304 response can confirm that the saved representation is current.
            headers["If-None-Match"] = cached[0]
            self._conditional_reads.move_to_end(key)
        req = Request(url, headers=headers, data=body, method=method)
        self.usage.calls[pool] += 1
        try:
            with urlopen(req, timeout=30) as response:
                self._observe_headers(pool, getattr(response, "headers", {}) or {})
                data = _bounded_body(response)
                result = json.loads(data) if data else None
                if conditional:
                    etag = self._last_headers.get("ETag", "")
                    if isinstance(etag, str) and re.fullmatch(r'(?:W/)?"[^"\r\n]+"', etag):
                        # Callers may normalize PR metadata. Never let their
                        # mutations alter the server representation being validated.
                        self._conditional_reads[key] = (etag, deepcopy(result))
                        self._conditional_reads.move_to_end(key)
                        while len(self._conditional_reads) > CONDITIONAL_READ_LIMIT:
                            self._conditional_reads.popitem(last=False)
                    else:
                        self._conditional_reads.pop(key, None)
                return result
        except HTTPError as error:
            self._observe_headers(pool, error.headers or {})
            if error.code == 304:
                # No stale fallback: a missing body/validator or an inconsistent
                # response must fail, just like a denied or unavailable live read.
                if cached is None or self._last_headers.get("ETag", cached[0]) != cached[0]:
                    raise
                self.usage.calls["not_modified"] += 1
                error.close()
                return deepcopy(cached[1])
            if error.code not in (403, 429):
                raise
            # An ordinary denial on a fork is local to the PR. A rate limit is shared
            # by the installation. Stop the pass instead of querying every other PR.
            detail = error.read(4096)
            headers = error.headers or {}
            retry = headers.get("Retry-After")
            if (error.code == 429 or headers.get("X-RateLimit-Remaining") == "0"
                    or retry or b"rate limit" in detail.lower()):
                raise GitHubRateLimit(f"Quota GitHub atteint sur {endpoint} (HTTP {error.code}).", headers) from error
            raise HTTPError(error.url, error.code, error.reason, error.headers, BytesIO(detail)) from error

    def _observe_headers(self, pool, headers):
        self._last_headers = headers
        self.usage.observe(pool, headers)
        remaining = headers.get("X-RateLimit-Remaining", "")
        if self.reserve and remaining.isdecimal() and int(remaining) <= self.reserve:
            # Preserve an acknowledged response, including a fresh 304, then
            # stop before the next call. Never retry through a provider limit.
            self._reserve_stop = GitHubRateLimit("Réserve GitHub atteinte.", headers)

    def status(self, sha, base, state, message):
        run_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        return self.request(f"statuses/{sha}", {"state": state, "context": CHECK, "description": message[:140],
                                         "target_url": f"{run_url}#base-{base}"})

    @lru_cache(maxsize=64)
    def _checkout_blob(self, sha):
        # Only use Git objects already present in the trusted Actions checkout.
        # No network, ref resolution, working-tree content or Git replacements.
        workspace = os.environ.get("GITHUB_WORKSPACE")
        if not workspace:
            return None
        try:
            options = dict(cwd=workspace, capture_output=True, check=False, timeout=3,
                           env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
            command = ["git", "--no-replace-objects", "cat-file"]
            size = run_checkout_git([*command, "-s", sha], **options)
            if size.returncode != 0 or not size.stdout.strip().isdigit() or int(size.stdout) > MAX_BYTES:
                return None
            result = run_checkout_git([*command, "blob", sha], **options)
            raw = result.stdout
            if result.returncode != 0 or len(raw) != int(size.stdout):
                return None
            header = f"blob {len(raw)}\0".encode("ascii")
            if hashlib.sha1(header + raw, usedforsecurity=False).hexdigest() != sha:
                return None
            return raw.decode("utf-8")
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
            return None

    def blob(self, sha):
        require(re.fullmatch(SHA, sha), "Blob Git invalide.")
        local = self._checkout_blob(sha)
        if local is not None:
            self.usage.calls["checkout_blob"] += 1
            return local
        return decode(self.request(f"git/blobs/{sha}"))


def _bounded_body(response):
    """Read a GitHub body with a total deadline. An incomplete body is not a result."""
    deadline = time.monotonic() + HTTP_TOTAL_SECONDS
    chunks = []
    size = 0
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("Réponse GitHub au-delà du délai de lecture.")
        block = response.read(65536)
        if not block:
            return b"".join(chunks)
        size += len(block)
        if size > HTTP_MAX_BYTES:
            raise TimeoutError("Réponse GitHub trop volumineuse.")
        chunks.append(block)
        # A short read is the end of this body. One full chunk does not mean more
        # bytes are waiting, but a caller that returns its whole body at once
        # (shorter than the chunk) must not be read again.
        if len(block) < 65536:
            return b"".join(chunks)


def stage(label):
    """One line, flushed immediately. A killed interpreter otherwise keeps an empty log."""
    print(f"orchestrateur · {label} · {time.perf_counter() - stage.started:.3f}s", flush=True)


stage.started = time.perf_counter()


def git_head(cwd=None):
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True,
                                       timeout=GIT_HEAD_TIMEOUT).strip()
    except subprocess.TimeoutExpired as exc:
        raise OSError("git rev-parse a dépassé le délai.") from exc


def decode(obj):
    require(obj["encoding"] == "base64", "Encodage Git inattendu.")
    return base64.b64decode(obj["content"]).decode("utf-8")


def owner_website_change(api, repository, author, head_repo, head, base, changed_files):
    if (author.casefold() != repository.split("/")[0].casefold()
            or head_repo.casefold() != repository.casefold() or not changed_files):
        return False
    # GitHub's comparison binds both revisions and returns at most 300 changed paths.
    # An incomplete or ambiguous diff must go through the normal gate.
    files = api.request(f"compare/{base}...{head}?per_page=1")["files"]
    if not files or len(files) != changed_files or len(files) >= 300:
        return False
    for change in files:
        if change["status"] not in ("added", "modified", "removed", "renamed"):
            return False
        if not WEBSITE_PATH.fullmatch(change["filename"]):
            return False
        if change["status"] == "renamed" and not WEBSITE_PATH.fullmatch(change.get("previous_filename", "")):
            return False
    return True


@lru_cache(maxsize=64)
def admin_comparison(api, base, head):
    # Both object names are immutable. Cache only this comparison, never decisions, jobs or ref tips.
    return api.request(f"compare/{base}...{head}?per_page=1")


@lru_cache(maxsize=8)
def admin_tree(api, commit):
    tree = api.request(f"git/trees/{commit}?recursive=1")
    if tree.get("truncated") is not False:
        return None
    return {entry["path"]: entry for entry in tree["tree"]}


def owner_admin_change(api, repository, author, head_repo, head, base, changed_files, *, allowed_paths=ADMIN_PATHS):
    if (author.casefold() != repository.split("/")[0].casefold() or head_repo.casefold() != repository.casefold()
            or not re.fullmatch(SHA, head) or not re.fullmatch(SHA, base)
            or not isinstance(changed_files, int) or not 0 < changed_files <= len(allowed_paths)):
        return False
    comparison = admin_comparison(api, base, head)
    files = comparison["files"]
    common = comparison.get("merge_base_commit", {}).get("sha", "")
    if (not re.fullmatch(SHA, common) or len(files) != changed_files or len({f["filename"] for f in files}) != changed_files
            or any(f["filename"] not in allowed_paths or f["status"] not in ("added", "modified")
                   or "previous_filename" in f for f in files)):
        return False
    # Reject symlinks, submodules, mode changes, and incomplete Git tree responses.
    # Only regular data blobs at the allowed path can supply the diff on both sides.
    for commit, original in ((common, True), (head, False)):
        entries = admin_tree(api, commit)
        if entries is None:
            return False
        for change in files:
            item = entries.get(change["filename"])
            if original and change["status"] == "added":
                if item is not None:
                    return False
                continue
            if (not item or item.get("type") != "blob" or item.get("mode") != "100644"
                    or not re.fullmatch(SHA, item.get("sha", ""))
                    or (not original and item["sha"] != change.get("sha"))):
                return False
    return True


def verified_owner_pr(pr, repository, head, base, changed_files):
    target = pr["base"].get("repo") or {}
    source = pr["head"].get("repo") or {}
    actor = pr.get("user") or {}
    owner = repository.split("/")[0].casefold()
    owner_id = 26338480
    return (pr["state"] == "open" and not pr["draft"] and pr["base"]["ref"] == "main"
            and (pr["head"]["sha"], pr["base"]["sha"], pr["changed_files"]) == (head, base, changed_files)
            and actor.get("type") == "User" and actor.get("id") == owner_id and actor.get("login", "").casefold() == owner
            and (target.get("owner") or {}).get("id") == owner_id and type(target.get("id")) is int
            and target["id"] > 0 and source.get("id") == target["id"]
            and target.get("full_name", "").casefold() == repository.casefold()
            and source.get("full_name", "").casefold() == repository.casefold())


def explicit_tooling_route(api, repository, number, author, head_repo, head, base, changed_files):
    owner = repository.split("/")[0].casefold()
    if (repository.casefold() != "alexmasmej/code-du-travail" or author.casefold() != owner
            or head_repo.casefold() != repository.casefold() or not re.fullmatch(SHA, head)
            or not re.fullmatch(SHA, base) or type(changed_files) is not int or not 0 < changed_files < 300):
        return None
    files = admin_comparison(api, base, head)["files"]
    paths = frozenset(change["filename"] for change in files)
    if (len(files) != changed_files or len(paths) != changed_files or paths <= ADMIN_PATHS
            or ("api/mission.mjs" in paths and len(paths) != 1)
            or not all(path.startswith(("api/", "scripts/", "tests/", "tools/", ".github/workflows/", ".github/actions/"))
                       for path in paths)):
        return None

    number = pr_number(number)
    pr = live_pr(api, number, "main")
    if not verified_owner_pr(pr, repository, head, base, changed_files):
        return None
    # For classification only: every path must be an ordinary, fully verified tooling blob.
    # Only the separately enumerated API change below can enter the technical runner.
    if not owner_admin_change(api, repository, author, head_repo, head, base, changed_files, allowed_paths=paths):
        return None
    if paths != {"api/mission.mjs"} or files[0]["status"] != "modified":
        return "classification"

    return personal_tooling_decision(api, number, owner, head, base)


def personal_tooling_decision(api, number, owner, head, base):
    owner_id = 26338480
    command = f"/maintenance examiner {head} {base}"
    for comment in all_comments(api, number):
        user = comment.get("user") or {}
        lines = (comment.get("body") or "").splitlines()
        created = comment.get("created_at")
        if (user.get("type") == "User" and user.get("id") == owner_id and user.get("login", "").casefold() == owner
                and comment.get("performed_via_github_app", True) is None and github_time(created) is not None
                and created == comment.get("updated_at") and lines and lines[0] == command):
            return "technical"
    return "classification"


# The trusted base supplies the known project files. A new name in a project
# directory can wait for classification, but never authorizes its own execution.
PROJECT_CODE_DIRS = ("scripts/", "tests/", "tools/", "api/", "src/", "lib/", "bin/", "internal/",
                     "automation/", "packages/", ".github/workflows/", ".github/actions/")
PROJECT_DIRS = PROJECT_CODE_DIRS + ("docs/", ".github/", "config/", "ci/")
PROJECT_FILES = ADMIN_PATHS | {
    ".github/workflows/merge-approved.yml",
    "scripts/verdict_proof.py", "tests/test_verdict_proof.py",
    "scripts/verify_publication.py", "tests/test_publication.py",
}
PROJECT_ROOT_FILES = {".gitignore", ".gitattributes", "LICENSE", "Makefile", "Dockerfile", "package.json",
                      "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "pyproject.toml", "requirements.txt"}
PROJECT_METADATA = {".editorconfig", ".dockerignore", "CONTRIBUTING.md", "CHANGELOG.md", "SECURITY.md",
                    "CODEOWNERS", "tsconfig.json", "jsconfig.json", "Cargo.toml", "Cargo.lock", "go.mod", "go.sum"}
PROJECT_CODE_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".go", ".rs", ".rb")
NON_PROJECT_DIRS = {"contributions", "corpus", "articles", "fiches", "legal", "juridique", "lots", "data",
                    "queue", "agent-ledger", "ledger", "assignments", "attributions", "registre", "reservations",
                    "dist", "design", "site", "website", "web", "frontend", "public", "assets", ".vercel"}


def project_path(path):
    parts = path.split("/")
    if any(part in NON_PROJECT_DIRS or part in ("", ".", "..") for part in parts):
        return False
    return (path in PROJECT_FILES or path in PROJECT_ROOT_FILES or path in PROJECT_METADATA or path.startswith(PROJECT_DIRS)
            or path.endswith(PROJECT_CODE_SUFFIXES))


@lru_cache(maxsize=16)
def changed_tree_paths(api, common, head):
    """Changed leaves and anomalous directory entries in two complete Git trees."""
    before, after = admin_tree(api, common), admin_tree(api, head)
    if before is None or after is None:
        return None
    paths, directories = set(), set()
    for path in before.keys() | after.keys():
        left, right = before.get(path, {}), after.get(path, {})
        if all(left.get(key) == right.get(key) for key in ("type", "mode", "sha")):
            continue
        entries = [item for item in (left, right) if item]
        if all((item["type"], item["mode"]) == ("tree", "040000") for item in entries):
            directories.add(path)
        else:
            paths.add(path)
    parents = {str(parent) for path in paths for parent in Path(path).parents}
    return frozenset(paths | (directories - parents))


def original_admin_title(api, number):
    # Issue events include a "renamed" event for every PR title change, even if
    # someone later restores the exact original string. Never cache this history.
    page = 1
    while True:
        events = api.request(f"issues/{number}/events?per_page=100&page={page}")
        if not isinstance(events, list) or len(events) > 100:
            return False
        for event in events:
            if not isinstance(event, dict) or not event.get("event") or event["event"] == "renamed":
                return False
        if len(events) < 100:
            return True
        page += 1


def project_admin_route(api, repository, number, author, head_repo, head, base, changed_files, *, title, pr=None):
    scope = (api, repository, author, head_repo, head, base, changed_files)
    if not admin_title({"title": title}):
        if owner_admin_change(*scope):
            return "technical"
        return explicit_tooling_route(api, repository, number, *scope[2:])

    if (repository.casefold() != "alexmasmej/code-du-travail" or author.casefold() != "alexmasmej"
            or head_repo.casefold() != repository.casefold() or type(changed_files) is not int or changed_files <= 0
            or not re.fullmatch(SHA, head) or not re.fullmatch(SHA, base)):
        return None
    number = pr_number(number)
    if pr is None:
        pr = live_pr(api, number, "main")
    if (pr["number"] != number or pr.get("title") != title or not admin_title(pr)
            or not pr["head"].get("ref") or pr["head"]["ref"] == "main"
            or not verified_owner_pr(pr, repository, head, base, changed_files)):
        return None

    comparison = admin_comparison(api, base, head)
    common = comparison.get("merge_base_commit", {}).get("sha", "")
    files = comparison["files"]
    listed = {path for row in files for path in (row["filename"], row.get("previous_filename")) if path}
    if any(not project_path(path) for path in listed):
        return None
    if not re.fullmatch(SHA, common):
        return "classification"
    paths = changed_tree_paths(api, common, head)
    if paths is None:
        # A partial response establishes neither technical eligibility nor a legal filing.
        return "classification"
    if any(not project_path(path) for path in paths):
        return None
    if not paths:
        return "classification"
    # A provider summary can be capped at 300 changes. Even a provably pure
    # project tree diff must then wait for classification before an owner status.
    if (paths != listed or len(files) != changed_files or len({row["filename"] for row in files}) != changed_files):
        return "classification"
    before, after = admin_tree(api, common), admin_tree(api, head)
    for path in paths:
        entries = [tree[path] for tree in (before, after) if path in tree]
        if any(item["type"] != "blob" or item["mode"] != "100644"
               or not re.fullmatch(SHA, item["sha"]) for item in entries):
            return "classification"
    for row in files:
        path, status = row["filename"], row["status"]
        origin = row.get("previous_filename") if status == "renamed" else path
        if (status not in ("added", "modified", "removed", "renamed")
                or ("previous_filename" in row) != (status == "renamed")
                or (origin in before) != (status != "added") or (path in after) != (status != "removed")):
            return "classification"
        blob = before[path] if status == "removed" else after[path]
        if blob["sha"] != row.get("sha"):
            return "classification"
    for path in paths:
        known_code = path in before and (path in PROJECT_ROOT_FILES or path.startswith(PROJECT_CODE_DIRS))
        if path not in PROJECT_FILES and not known_code:
            return "classification"
    if not original_admin_title(api, number):
        return "classification"
    return "owner" if common == base else "stale-owner"


def github_time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def admin_approval(comments, owner, head, base, completed_at, *, initial=False):
    decision = initial
    for comment in comments:
        actor = comment.get("user") or {}
        if actor.get("type") != "User" or actor.get("login", "").casefold() != owner.casefold():
            continue
        lines = (comment.get("body") or "").splitlines()
        if lines and lines[0] == f"/maintenance retirer {head} {base}":
            decision = False
        elif lines and lines[0] == f"/maintenance approuver {head} {base}":
            # Require a new comment after the successful job, even when an old comment
            # was edited later. A tie at the API's timestamp resolution proves no order.
            created_at = github_time(comment.get("created_at"))
            decision = created_at is not None and created_at > completed_at
    return decision


def admin_runs(api, workflow_id, base, title):
    # GitHub's filtered runs endpoint has a 1,000-result cap. Never infer a passing
    # result from an incomplete listing. Newest matching run wins, including reruns.
    runs = []
    seen = set()
    expected = None
    for page in range(1, 11):
        result = api.request(f"actions/workflows/{workflow_id}/runs?head_sha={base}&per_page=100&page={page}")
        if expected is None:
            expected = result["total_count"]
        if expected != result["total_count"] or expected > 1000:
            return None
        rows = result["workflow_runs"]
        seen.update(row["id"] for row in rows)
        runs.extend(row for row in rows if row.get("display_title") == title)
        if len(rows) < 100 or page * 100 >= expected:
            break
    return runs if len(seen) == expected else None


def admin_tests(api, repository, branch, number, head, base, notified_attempt=None):
    try:
        workflow = api.request("actions/workflows/admin-checks.yml")
    except HTTPError as error:
        if error.code == 404:
            return "pending", None
        raise
    if workflow.get("path") != ADMIN_WORKFLOW or workflow.get("state") != "active":
        return "pending", None
    workflow_id = pr_number(workflow["id"])
    title = f"maintenance #{pr_number(number)} {head} {base}"
    trusted = []
    runs = admin_runs(api, workflow_id, base, title)
    if runs is None:
        return "pending", None
    for run in runs:
        if (run.get("workflow_id") == workflow_id and run.get("path") == ADMIN_WORKFLOW
                and run.get("head_sha") == base
                and (run.get("repository") or {}).get("full_name", "").casefold() == repository.casefold()
                and (run.get("head_repository") or {}).get("full_name", "").casefold() == repository.casefold()
                and run.get("event") in ("pull_request_target", "workflow_dispatch")
                and (run["event"] != "workflow_dispatch" or run.get("head_branch") == branch)):
            trusted.append(run)
    if notified_attempt is not None:
        run_id, attempt = notified_attempt
        if not any(row["id"] == run_id and row["run_attempt"] >= attempt for row in trusted):
            return "pending", None
    if not trusted:
        return "pending", None
    # A rerun of an older run has the same ID. Compare the start of each current
    # attempt, not just run IDs; queued first attempts use their creation time.
    attempts = []
    for row in trusted:
        started_at = row.get("run_started_at")
        if not started_at and row["run_attempt"] == 1:
            started_at = row.get("created_at")
        start = github_time(started_at)
        if start is None:
            return "pending", None
        attempts.append((start, row["id"], row["run_attempt"], row))
    run = max(attempts, key=lambda item: item[:3])[3]
    if run["status"] != "completed":
        return "pending", None
    if run["conclusion"] != "success":
        return "failure", None
    # Attempt-specific job listing prevents an old passing job from satisfying a retry.
    jobs = api.request(f"actions/runs/{pr_number(run['id'])}/attempts/{pr_number(run['run_attempt'])}/jobs?per_page=100")
    if jobs["total_count"] != len(jobs["jobs"]):
        return "failure", None
    required = [job for job in jobs["jobs"] if job["name"] == "tests-techniques"]
    if len(required) != 1 or required[0]["status"] != "completed" or required[0]["conclusion"] != "success":
        return "failure", None
    finished = github_time(required[0].get("completed_at"))
    return ("success", finished) if finished is not None else ("failure", None)


# Only these literal edits can introduce the shared page cap. Later changes
# substitute its numeric value in the same positions. All other bytes come
# directly from the trusted base, including intervening changes to review rules.
_PAGE_CAP_TEST = '''    def test_page_goal_includes_one_thousand_pages(self):
        self.write("contributions/simplify/lot.json", {
            "mission": "simplify", "unit": "lot",
            "sections": [{"article_ids": ["1", "2"], "text": "Règle."}],
        })
        for pages, expected in [(0, False), ({goal}, True), ({next}, False)]:
            with self.subTest(pages=pages):
                def render(path, *args):
                    path.touch()
                    return pages, 100

                with patch.object(measure, "render_pdf", side_effect=render):
                    metrics = measure.build(self.root, self.root / "out")
                self.assertEqual(metrics["page_goal"], {goal})
                self.assertEqual(metrics["goal_met"], expected)

'''
_NEXT_MEASURE_TEST = "    def test_lines_and_verified_corrections(self):\n"
_PAGE_CAP_EDITS = {
    "AGENT.md": (
        ("## Comment tester l’objectif des 100 pages ?",
         "## Comment tester l’objectif de {goal} pages A4 au plus ?"),
        ("Les 100 pages sont une hypothèse à tester à l’échelle du Code.",
         "L’hypothèse à tester est celle d’un Code complet qui tient en {goal} pages A4 au plus, à droit constant."),
    ),
    "AGENTS.md": (
        ("Le gain de pages ne compense aucune perte juridique.",
         "L’objectif de {goal} pages A4 au plus s’applique au manuscrit complet. "
         "Le gain de pages ne compense aucune perte juridique."),
    ),
    "README.md": (
        ("Ils cherchent à produire un texte de moins de 100 pages, à droit constant,",
         "Ils cherchent à ramener le manuscrit complet à {goal} pages A4 au plus, à droit constant,"),
        ("L’objectif de 99 pages au plus reste subordonné à l’intégrité du droit.",
         "L’objectif de {goal} pages A4 au plus pour l’ensemble du manuscrit reste subordonné à l’intégrité du droit."),
    ),
    "docs/evaluation.md": (
        ("**99 pages A4 au maximum pour le périmètre complet**",
         "**{goal} pages A4 au maximum pour le périmètre complet**"),
        ("et descendre sous 100 pages pour que `goal_met` devienne vrai.",
         "et compter au plus {goal} pages A4 pour que `goal_met` devienne vrai."),
    ),
    "docs/review.md": (
        ("Le protocole d’évaluation définit la pagination du manuscrit complet.",
         "Le protocole d’évaluation définit la pagination du manuscrit complet. "
         "Le plafond de {goal} pages A4 à droit constant s’apprécie à cette échelle, sans quota de pages par lot."),
    ),
    "scripts/measure.py": (
        ('ROOT = Path(__file__).resolve().parents[1]\nMARGIN = 22 * mm',
         'ROOT = Path(__file__).resolve().parents[1]\nPAGE_GOAL = {goal}\nMARGIN = 22 * mm'),
        ('"manuscript_pages": pages, "page_goal": 99,',
         '"manuscript_pages": pages, "page_goal": PAGE_GOAL,'),
        ('"goal_met": full_scope and covered == manifest["article_count"] and 0 < pages < 100,',
         '"goal_met": full_scope and covered == manifest["article_count"] and 0 < pages <= PAGE_GOAL,'),
    ),
    "tests/test_measure.py": (
        ("from pathlib import Path\n\nsys.path.insert(", "from pathlib import Path\nfrom unittest.mock import patch\n\nsys.path.insert("),
        (_NEXT_MEASURE_TEST, _PAGE_CAP_TEST + _NEXT_MEASURE_TEST),
    ),
}
PAGE_PATHS = frozenset(_PAGE_CAP_EDITS)


def routine_page_edit(path, before, after, goal):
    rules = _PAGE_CAP_EDITS.get(path)
    if not rules or type(goal) is not int or not 1 <= goal <= 999999 or before == after:
        return False

    def render(template, value):
        separator = "_" if path.endswith(".py") else "\u202f"
        return (template.replace("{goal}", f"{value:,}".replace(",", separator))
                .replace("{next}", f"{value + 1:,}".replace(",", separator)))

    def matches(old_goal=None):
        expected = before
        for legacy, template in rules:
            source = legacy if old_goal is None else render(template, old_goal)
            if expected.count(source) != 1:
                return False
            expected = expected.replace(source, render(template, goal), 1)
        return expected == after

    # Recover the prior value from a complete canonical fragment of the trusted
    # file. Never execute either blob, parse a candidate-supplied pattern or
    # normalize surrounding text. Formatting and each occurrence must agree.
    first = next(template for _, template in rules if "{goal}" in template)
    prefix, suffix = first.split("{goal}", 1)
    end = re.split(r"\{(?:goal|next)\}", suffix, maxsplit=1)[0]
    values = re.findall(re.escape(prefix) + r"([1-9][0-9_\u202f]{0,7})" + re.escape(end), before)
    if len(values) == 1:
        value = int(values[0].replace("_", "").replace("\u202f", ""))
        if render(first, value) in before:
            if value == goal:
                return False
            if matches(value):
                return True
    return goal == 1000 and matches()


@lru_cache(maxsize=16)
def verified_page_goal(api, base, head):
    # These are immutable trees already checked for completeness, modes and paths.
    before, after = admin_tree(api, base), admin_tree(api, head)
    # Compare both complete trees as well: the PR summary must account for every
    # changed leaf. Only directory object IDs on the seven paths can also change.
    parents = {path.rsplit("/", 1)[0] for path in PAGE_PATHS if "/" in path}
    def entry(tree, path):
        item = tree.get(path, {})
        return item.get("type"), item.get("mode"), item.get("sha")
    for path in before.keys() | after.keys():
        left, right = entry(before, path), entry(after, path)
        if path in PAGE_PATHS:
            if left == right:
                return False
        elif left != right and not (path in parents and left[:2] == right[:2] == ("tree", "040000")):
            return False
    for path in PAGE_PATHS:
        if any(tree[path].get("size", MAX_BYTES + 1) > MAX_BYTES for tree in (before, after)):
            return False
    measure = api.blob(after["scripts/measure.py"]["sha"])
    literals = re.findall(r"^PAGE_GOAL = ([0-9_]+)$", measure, re.M)
    if len(literals) != 1 or not re.fullmatch(r"[1-9][0-9_]{0,8}", literals[0]):
        return False
    goal = int(literals[0].replace("_", ""))
    if not 1 <= goal <= 999999:
        return False
    return all(routine_page_edit(path, api.blob(before[path]["sha"]),
                                 measure if path == "scripts/measure.py" else api.blob(after[path]["sha"]), goal)
               for path in sorted(PAGE_PATHS))


def admin_title(pr):
    return re.fullmatch(r"\[ADMIN\] \S[^\r\n]*", pr.get("title") or "") is not None


def routine_owner_pagination(api, repository, branch, number, head, base, comparison):
    changes = comparison.get("files") or []
    if (repository.casefold() != "alexmasmej/code-du-travail" or branch != "main"
            or comparison.get("merge_base_commit", {}).get("sha") != base
            or len(changes) != len(PAGE_PATHS) or {c["filename"] for c in changes} != PAGE_PATHS
            or any(c["status"] != "modified" or "previous_filename" in c for c in changes)):
        return False
    pr = live_pr(api, number, branch)
    if not verified_owner_pr(pr, repository, head, base, len(changes)):
        return False
    return (owner_admin_change(api, repository, pr["user"]["login"], pr["head"]["repo"]["full_name"],
                               head, base, pr["changed_files"], allowed_paths=PAGE_PATHS)
            and admin_title(pr)
            and verified_page_goal(api, base, head))


def admin_status(api, repository, branch, number, head, base, notified_attempt=None):
    comparison = admin_comparison(api, base, head)
    if comparison.get("merge_base_commit", {}).get("sha") != base:
        return "pending", ADMIN_WAITING_REBASE
    tests, finished = admin_tests(api, repository, branch, number, head, base, notified_attempt)
    # The notification job can still be finishing while this gate starts. Read
    # the authoritative run list again, including any newer attempt for this pair.
    if notified_attempt is not None:
        for delay in (2, 4, 8, 16, 30):
            if tests != "pending":
                break
            time.sleep(delay)
            tests, finished = admin_tests(api, repository, branch, number, head, base, notified_attempt)
    if tests != "success":
        return (tests, ADMIN_FAILED if tests == "failure" else ADMIN_WAITING_TESTS)
    routine = routine_owner_pagination(api, repository, branch, number, head, base, comparison)
    if not admin_approval(all_comments(api, number), repository.split("/")[0], head, base, finished, initial=routine):
        return "pending", ADMIN_WAITING_APPROVAL
    return "success", ADMIN_ROUTINE if routine else ADMIN_APPROVED


EVENT_SHA = re.compile(r"[a-f0-9]{40}\Z")


def record_review_event(kind, pr, head, base=None, *, provenance, at=None, evidence=None, **fields):
    path = os.getenv("REVIEW_EVENTS_FILE")
    if not path:
        return
    try:
        repo = os.environ["GITHUB_REPOSITORY"]
        run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
        if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or
                not run.isdecimal() or not attempt.isdecimal() or type(pr) is not int or pr < 1 or
                not EVENT_SHA.fullmatch(head) or base is not None and not EVENT_SHA.fullmatch(base)):
            return
        dt = datetime.now(timezone.utc) if at is None else datetime.fromisoformat(at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return
        evidence = evidence or f"actions/runs/{run}/attempts/{attempt}"
        if not re.fullmatch(r"(?:actions/runs/[0-9]+(?:/attempts/[0-9]+)?|pull/[0-9]+#issuecomment-[0-9]+|commit/[0-9a-f]{40})", evidence):
            return
        obj = dict(schema=1, kind=kind, pr=pr, head=head, provenance=provenance,
                   at=dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                   evidence_url=f"https://github.com/{repo}/{evidence}", **fields)
        if base is not None:
            obj["base"] = base
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, separators=(",", ":"), sort_keys=True) + "\n")
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                f.write("latency_events=true\n")
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        # Missing optional evidence must never suppress a protection or change a result.
        return


def review_comment_event(kind, number, head, base, comment, **fields):
    if (isinstance(comment, dict) and type(comment.get("id")) is int and
            comment["id"] > 0 and isinstance(comment.get("created_at"), str)):
        record_review_event(kind, number, head, base, at=comment["created_at"],
               evidence=f"pull/{number}#issuecomment-{comment['id']}",
               provenance="github.issue_comment.created_at", **fields)


def observe_review_signal(pr, event):
    run = event.get("workflow_run") or {}
    hs, bs = pr["head"], pr["base"]
    if (run.get("name") == "Signal de contribution" and run.get("path") == ".github/workflows/pr-signal.yml" and run.get("event") == "pull_request"
            and type(run.get("id")) is int and run["id"] > 0 and isinstance(run.get("created_at"), str)
            and type((bs.get("repo") or {}).get("id")) is int and type((hs.get("repo") or {}).get("id")) is int
            and (run.get("repository") or {}).get("id") == bs["repo"]["id"]
            and (run.get("head_repository") or {}).get("id") == hs["repo"]["id"]
            and run.get("head_branch") == hs["ref"] and run.get("head_sha") == hs["sha"]):
        record_review_event("head_observed", pr["number"], hs["sha"], at=run["created_at"],
               evidence=f"actions/runs/{run['id']}", provenance="github.workflow_run.created_at")


def review_contribution_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode()).hexdigest()


START_OPEN = re.compile(r"<!--\s*debut-revue\b", re.I)
START_BLOCK = re.compile(r"<!--\s*debut-revue\b.*?(?:-->|\Z)", re.I | re.S)
START_LINE = re.compile(r"<!-- debut-revue:([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z) -->")
RECTIFICATION_LINE = re.compile(r"<!-- rectification-modele:[1-9][0-9]{0,18} -->")


def review_reason_lines(lines):
    """Optional metadata, including malformed measurements, cannot supply legal reasons."""
    body = START_BLOCK.sub("", "\n".join(lines))
    body = re.sub(r"<!--[\s\S]*?(?:-->|\Z)", "", body)
    return [line for line in body.splitlines() if not RECTIFICATION_LINE.fullmatch(line)]


def reviewer_reported_start(comment):
    """Accept one footer in an already selected, unedited, authorized verdict only."""
    body = (comment.get("body") or "").replace("\r\n", "\n")
    if len(START_OPEN.findall(body)) != 1:
        return None
    # In the metadata footer, outside quoted examples and fenced code blocks.
    lines = body.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if not line.strip() or RECTIFICATION_LINE.fullmatch(line):
            continue
        fence = None
        for earlier in lines[:i]:
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", earlier)
            if marker:
                token, tail = marker.groups()
                if fence is None:
                    fence = token
                elif token[0] == fence[0] and len(token) >= len(fence) and not tail.strip():
                    fence = None
        if fence:
            return None
        match = START_LINE.fullmatch(line)
        if not match:
            return None
        start = github_time(match[1])
        created = github_time(comment.get("created_at"))
        if (start is not None and created is not None and start <= created
                and start <= datetime.now(timezone.utc) and comment.get("created_at") == comment.get("updated_at")):
            return match[1]
        break
    return None


def review_rectification(history, reviewer, latest, refs):
    """Validate an explicit admission against this PR's already-read comment history."""
    from verdict_proof import selected_verdict
    if not latest:
        return None
    current = latest[0]
    body = current.get("body") or ""
    tags = re.findall(r"^<!-- rectification-modele:([1-9][0-9]{0,18}) -->$", body, re.M)
    if len(tags) != 1 or type(current.get("id")) is not int:
        return None
    prior_id = int(tags[0])
    if prior_id >= current["id"]:
        return None
    prior = next((c for c in history if c.get("id") == prior_id), None)
    previous = selected_verdict([prior], reviewer, refs) if prior else None
    if not previous or not prior.get("created_at") or prior.get("created_at") != prior.get("updated_at"):
        return None
    lines = (prior.get("body") or "").strip().splitlines()
    parsed = DECISION.fullmatch(lines[0]) if lines else None
    if (parsed and parsed.groups() == (previous[3], previous[1], previous[2]) and
            len(" ".join(review_reason_lines(lines[1:])).strip()) >= 40):
        return prior_id
    return None


def review_comment_is_current(event, snapshot):
    current = snapshot.get("selected")
    ident = (event.get("comment") or {}).get("id")
    return bool(current and event.get("action") == "created" and type(ident) is int
                and current[0].get("id") == ident)


def observe_review_gate(pr, snapshot, ack):
    hs, bs = pr["head"], pr["base"]
    external = (hs.get("repo") or {}).get("id") != (bs.get("repo") or {}).get("id")
    if isinstance(ack, dict) and isinstance(ack.get("created_at"), str) and "contribution_digest" in snapshot:
        record_review_event("structurally_ready", pr["number"], hs["sha"], bs["sha"], at=ack["created_at"],
               provenance="trusted_gate.status.created_at", external=external,
               contribution_digest=snapshot["contribution_digest"], contribution_blob=snapshot.get("contribution_blob"),
               contribution_path=snapshot["contribution_path"])
    latest = snapshot.get("selected")
    if latest:
        comment, head, base, decision = latest
        lines = (comment.get("body") or "").strip().splitlines()
        # A malformed command can hold the gate on corriger without constituting
        # a published substantive rejection by the reviewer.
        parsed = DECISION.fullmatch(lines[0]) if lines else None
        reasons = review_reason_lines(lines[1:])
        if (parsed and parsed.groups() == (decision, head, base) and
                len(" ".join(reasons).strip()) >= 40 and
                comment.get("updated_at") == comment.get("created_at")):
            reported = reviewer_reported_start(comment)
            if reported and type(comment.get("id")) is int and comment["id"] > 0:
                record_review_event("review_started", pr["number"], head, base, at=reported,
                                    evidence=f"pull/{pr['number']}#issuecomment-{comment['id']}",
                                    provenance="reviewer.reported_start", external=external)
            review_comment_event("verdict", pr["number"], head, base, comment, decision=decision, external=external)
            if snapshot.get("rectifies"):
                supersedes = (f"https://github.com/{os.getenv('GITHUB_REPOSITORY')}/pull/"
                              f"{pr['number']}#issuecomment-{snapshot['rectifies']}")
                review_comment_event("verdict_rectified", pr["number"], head, base, comment,
                                     supersedes_url=supersedes, reason="reviewer_misread",
                                     decision=decision, external=external)


def candidate_file(api, pr, *, observed=None):
    require(pr["changed_files"] == 1, "La PR doit modifier exactement une fiche de mission.")
    files = api.request(f"pulls/{pr['number']}/files?per_page=2")
    require(len(files) == 1, "Liste de fichiers incohérente.")
    file = files[0]
    path = file["filename"]
    require(file["status"] in ("added", "modified") and PATH.fullmatch(path),
            "Seuls l'ajout ou la modification d'une fiche de mission sont admis.")
    tree_sha = api.request(f"git/commits/{pr['head']['sha']}")["tree"]["sha"]
    # Walk only the three path components. Truncation is never interpreted as evidence.
    parts = path.split("/")
    for i, part in enumerate(parts):
        tree = api.request(f"git/trees/{tree_sha}")
        require(not tree["truncated"], "Arbre Git tronqué.")
        entries = [entry for entry in tree["tree"] if entry["path"] == part]
        require(len(entries) == 1, "Fiche absente de l'arbre proposé.")
        entry = entries[0]
        if i < len(parts) - 1:
            require(entry["type"] == "tree", "Conteneur Git inattendu.")
            tree_sha = entry["sha"]
    require(entry["mode"] == "100644" and entry["type"] == "blob" and entry["sha"] == file["sha"],
            "La contribution doit être un fichier texte ordinaire.")
    require(0 < entry["size"] <= MAX_BYTES, "Fiche vide ou supérieure à 512 Kio.")
    if observed is not None:
        observed["contribution_blob"] = entry["sha"]
    return path, load_json(api.blob(entry["sha"]))


def lease_number(body):
    # GitHub's own closing keyword closes the assignment when the PR actually lands.
    issues = re.findall(r"(?im)^Closes #([1-9][0-9]*)[ \t]*\r?$", body or "")
    require(len(issues) == 1, "Ajouter une seule ligne « Closes #123 » avec le numéro d'attribution.")
    return issues[0]


def check_assignment(ledger, pr, data, now):
    number = lease_number(pr.get("body"))
    item = ledger["assignments"].get(number)
    require(item and item["owner"].casefold() == pr["user"]["login"].casefold(),
            "Attribution absente ou réservée à un autre compte.")
    require((item["unit"], item["mission"]) == (data["unit"], data["mission"]),
            "Cette attribution correspond à une autre mission ou à un autre lot.")
    opened = datetime.fromisoformat(pr["created_at"].replace("Z", "+00:00"))
    earliest = datetime.fromisoformat(item["assigned_at"].replace("Z", "+00:00"))
    latest = datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
    require(earliest <= opened <= latest and opened <= now, "La PR doit être ouverte pendant l’attribution.")
    if item["status"] == "review":
        require(item["pr"] == pr["number"], "Une autre PR occupe cette attribution.")
    else:
        require(item["status"] == "active" and item.get("pr") in (None, pr["number"]),
                "Cette attribution a pris fin.")
    return number


def check_basis(item, data, root):
    unit = item["unit"]
    basis = item["basis"]
    if item["mission"] == "cross-check":
        # validate() has reconstructed this immutable, source-addressed packet from main.
        require(basis == "cross-" + unit, "Le dossier inter-lots ne correspond pas à la réservation.")
        return
    draft_path = root / "contributions/simplify" / f"{unit}.json"
    audit_path = root / "contributions/red-team" / f"{unit}.json"
    previous = read(audit_path)["findings"] if audit_path.exists() else []
    if item["mission"] == "red-team":
        target = "source"
        if basis.startswith("draft-"):
            require(draft_path.is_file() and basis == "draft-" + digest(read(draft_path)["sections"]),
                    "La réécriture auditée a changé. Fermer la demande et reprendre un lot.")
            target = "draft"
        else:
            require(basis == "source", "Tour de red team inconnu.")
        require(all(f["target"] == target for f in data["findings"][len(previous):]),
                "Les nouveaux constats doivent viser la version attribuée.")
    elif basis == "initial":
        require(not draft_path.exists(), "Une première réécriture existe déjà. Reprendre un lot.")
    else:
        require(draft_path.is_file(), "La réécriture de référence est introuvable.")
        draft = read(draft_path)
        addressed = set(draft.get("addresses", []))
        new_repairs = set(data.get("addresses", [])) - addressed
        if basis.startswith("shorten-"):
            require(basis == "shorten-" + digest(draft["sections"]), "La réécriture à raccourcir a changé.")
            require(not new_repairs, "Le tour de compression doit raccourcir le texte, sans déclarer de rectification.")
            # validate() already required a strict reduction versus this draft (including notes).
        else:
            actionable = [f for i, f in enumerate(previous, 1) if i not in addressed
                          and f["target"] == "draft" and f["disposition"] == "constat"]
            require(basis == "findings-" + digest(actionable) and new_repairs,
                    "La rectification doit viser un constat encore ouvert du tour attribué.")


def verdict(comments, reviewer, head, base, cross_refs=()):
    decision = None
    for comment in comments:
        if not is_reviewer(comment["user"]["login"], reviewer):
            continue
        lines = comment["body"].strip().splitlines()
        if not lines:
            continue
        match = DECISION.fullmatch(lines[0])
        if match and match.groups()[1:] == (head, base):
            # A malformed new decision cannot fall back to a previous pass.
            reasons = review_reason_lines(lines[1:])
            valid = len(" ".join(reasons).strip()) >= 40
            if cross_refs and match[1] == "accepter":
                body = "\n".join(reasons)
                source_lines = [line for line in reasons if line.startswith("Issue selon les sources : ")]
                cited = set(re.findall(r"\bLEGIARTI[0-9]+\b", " ".join(source_lines)))
                valid = valid and set(cross_refs) <= cited and all(
                    re.search(r"^" + label + r" : (?=.{16,}$)\S", body, re.M)
                    for label in ("Cas indépendant", "Issue selon les sources", "Issue selon la proposition"))
            decision = match[1] if valid else "corriger"
    return decision


def all_comments(api, number):
    page = 1
    while True:
        batch = api.request(f"issues/{number}/comments?per_page=100&page={page}")
        yield from batch  # GitHub returns issue comments in ascending ID order.
        if len(batch) < 100:
            break
        page += 1


def get_ledger(api):
    item = api.request("contents/queue/assignments.json?ref=agent-ledger")
    return load_json(decode(item) if item.get("encoding") == "base64" else api.blob(item["sha"]))


def base_tip(api, branch):
    sha = api.request("git/ref/heads/" + quote(branch, safe=""))["object"]["sha"]
    require(re.fullmatch(SHA, sha), "Révision de base invalide.")
    return sha


def live_pr(api, number, branch):
    pr = api.request(f"pulls/{number}")
    if pr["base"]["ref"] == branch:
        # GitHub can keep returning the opening base SHA after the branch advances.
        pr["base"]["sha"] = base_tip(api, branch)
    return pr


FIRST_REVIEW = "Dossier conforme. Revue sémantique de Codex attendue pour ces deux commits."
CORRECTED_REVIEW = "Dossier conforme. Nouvelle tête après correction, revue sémantique attendue."


def corrected_head(latest, head):
    return bool(latest and latest[1] and latest[1] != head and latest[3] == "corriger"
                and latest[0]["body"].strip().startswith("/orchestrateur corriger "))


class StaleBranch(Invalid):
    """A valid, accepted contribution needs an ordinary branch synchronization."""


def evaluate(api, root, pr, reviewer, *, for_merge=True, cross_refs=None, assignment_snapshot=None,
             authorization_snapshot=None, event_snapshot=None):
    from verdict_proof import assignment_authority, resolve_authorization, selected_verdict
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    stage("évaluation · départ")
    tree_base = git_head(root)
    require(tree_base == base, "La branche de base a avancé. Relancer le contrôle.")
    behind = False
    if for_merge and pr.get("changed_files") == 1:
        comparison = api.request(f"compare/{base}...{head}?per_page=1")
        behind = comparison["merge_base_commit"]["sha"] != base
    history = list(all_comments(api, pr["number"]))
    stage("évaluation · commentaires")
    path, data = candidate_file(api, pr) if event_snapshot is None else candidate_file(api, pr, observed=event_snapshot)
    stage("évaluation · fiche")
    summary = validate(root, path, data)
    stage("évaluation · validation")
    ledger = get_ledger(api)
    stage("évaluation · attribution")
    issue_number = check_assignment(ledger, pr, data, datetime.now(timezone.utc))
    issue = api.request(f"issues/{issue_number}")
    require(issue["state"] == "open", "L’attribution est fermée.")
    assigned = ledger["assignments"][issue_number]
    check_basis(assigned, data, root)
    # Use the same validated grant as the proof: dispatch's two bookkeeping
    # caches may move independently, while every authority field stays bound.
    authority = assignment_authority(assigned)
    if assignment_snapshot is not None:
        assignment_snapshot.update(authority)
    print(f"Dossier conforme. {summary}", flush=True)
    stage("évaluation · dossier conforme")
    refs = [row["article_id"] for row in data["sources"]] if data["mission"] == "cross-check" else []
    if cross_refs is not None:
        cross_refs.extend(refs)
    latest = selected_verdict(history, reviewer, refs)
    if event_snapshot is not None:
        event_snapshot.update(contribution_digest=review_contribution_digest(data), contribution_path=path,
                              selected=latest, rectifies=review_rectification(history, reviewer, latest, refs))
    decision = latest[3] if latest else None
    exact = latest is not None and latest[1:3] == (head, base)
    authorization = None
    # Old callers and legacy comments can still obtain their exact-revision
    # result, but never mint a transferable proof without complete metadata.
    sealable = latest is not None and type(latest[0].get("id")) is int
    if decision == "accepter" and sealable:
        stage("évaluation · autorisation")
        authorization = resolve_authorization(api, root, pr, reviewer, path, data, assigned, issue, history, refs)
        stage("évaluation · autorisation terminée")
    if decision == "accepter" and (authorization is not None or exact and not sealable):
        if authorization_snapshot is not None:
            authorization_snapshot.update(deepcopy({"proof": authorization.snapshot if authorization else None,
                                           "history": history, "assignment": authority, "issue": issue,
                                           "source": latest[1:3]}))
        if for_merge and behind:
            # The serialized worker owns consent, durable retry deadlines and
            # capability recovery. A historical notice must not prevent it
            # from evaluating those guards for this accepted current pair.
            raise StaleBranch("Actualiser la branche de la PR depuis main.")
        return "success", (authorization.message if authorization else
                           "Dossier conforme. Équivalence ou constat vérifié par l’orchestrateur.")
    if corrected_head(latest, head):
        return "pending", CORRECTED_REVIEW
    if decision in ("corriger", "hors-mandat"):
        return "failure", f"Décision de l’orchestrateur : {decision}. Voir sa revue sur la PR."
    return "pending", FIRST_REVIEW


def authorization_current(api, root, pr, reviewer, snapshot, cross_refs=()):
    """Re-read all mutable authorization inputs immediately before a trusted write."""
    from verdict_proof import selected_verdict
    latest = selected_verdict(list(all_comments(api, pr["number"])), reviewer, cross_refs)
    if latest is None or latest[3] != "accepter":
        return False
    current = {}
    state, _ = evaluate(api, root, pr, reviewer, for_merge=False, authorization_snapshot=current, assignment_snapshot={})
    return state == "success" and current == snapshot


def record_withdrawal(api, event_name, event, pr, reviewer, base):
    """Durable tombstone: deleting/editing a verdict must not resurrect an earlier one."""
    from verdict_proof import WITHDRAWAL_PREFIX
    if event_name != "issue_comment" or event.get("action") not in ("edited", "deleted"):
        return False
    comment = event.get("comment") or {}
    if not is_reviewer(comment.get("user", {}).get("login", ""), reviewer):
        return False
    number = pr_number(comment.get("id"))
    heads = {pr["head"]["sha"]}
    for row in list(all_comments(api, pr["number"])) + [comment]:
        if not is_reviewer(row.get("user", {}).get("login", ""), reviewer):
            continue
        lines = (row.get("body") or "").strip().splitlines()
        match = DECISION.fullmatch(lines[0]) if lines else None
        if match and row.get("id", number) <= number:
            heads.add(match[2])
    # The original body of an edited comment is not available from GitHub.
    # Invalidating every earlier authorization head fails closed for this PR.
    run_url = (f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/"
               f"{os.environ['GITHUB_RUN_ID']}#base-{base}")
    for head in sorted(heads):
        api.request(f"statuses/{head}", {"state": "success", "context": f"orchestrateur/retrait-{pr['number']}",
                    "description": WITHDRAWAL_PREFIX + str(number), "target_url": run_url})
    return True


def pr_number(value):
    require(re.fullmatch(r"[1-9][0-9]*", str(value)), "Numéro de PR incorrect.")
    return int(value)


def signal_pr(api, event):
    run = event["workflow_run"]
    if run["event"] != "pull_request" or run["name"] != "Signal de contribution":
        return None
    head_repo = run.get("head_repository") or {}
    if not head_repo.get("id") or not head_repo.get("owner") or not run.get("head_branch"):
        return None
    base_repo = event["repository"]
    numbers = [pr_number(link["number"]) for link in run.get("pull_requests", [])]
    if numbers:
        candidates = [api.request(f"pulls/{number}") for number in numbers]
    else:
        # For external forks GitHub can omit workflow_run.pull_requests entirely.
        query = urlencode({"state": "open", "base": base_repo["default_branch"], "per_page": 100,
                           "head": head_repo["owner"]["login"] + ":" + run["head_branch"]})
        candidates = api.request("pulls?" + query)
    matches = [pr for pr in candidates if pr["state"] == "open"
               and pr["base"]["repo"]["id"] == base_repo["id"]
               and pr["base"]["ref"] == base_repo["default_branch"]
               and (pr["head"].get("repo") or {}).get("id") == head_repo["id"]
               and pr["head"]["ref"] == run["head_branch"]
               and run["head_sha"] in (pr["head"]["sha"], pr.get("merge_commit_sha"))]
    require(len(matches) <= 1, "Signal ambigu. La revue explicite par numéro reste disponible.")
    return pr_number(matches[0]["number"]) if matches else None


def resolve_pr(api, event_name, event, reviewer):
    if event_name == "workflow_run":
        run = event["workflow_run"]
        if run.get("path") == ADMIN_WORKFLOW:
            repo = event["repository"]
            target = re.fullmatch(rf"maintenance #([1-9][0-9]*) ({SHA}) ({SHA})", run.get("display_title") or "")
            if (not target or run.get("event") not in ("pull_request_target", "workflow_dispatch")
                    or run.get("head_sha") != target[3]
                    or run.get("repository", {}).get("id") != repo["id"]
                    or (run["event"] == "workflow_dispatch" and run.get("head_branch") != repo["default_branch"])):
                return None
            number = pr_number(target[1])
            pr = live_pr(api, number, repo["default_branch"])
            if (pr["state"] == "open" and pr["base"]["ref"] == repo["default_branch"]
                    and (pr["head"]["sha"], pr["base"]["sha"]) == (target[2], target[3])):
                return number
            return None
        return signal_pr(api, event)
    if event_name == "issues":
        number = get_ledger(api)["assignments"].get(str(event["issue"]["number"]), {}).get("pr")
        return pr_number(number) if number else None
    if event_name == "issue_comment":
        actor = event["comment"]["user"]
        owner = event.get("repository", {}).get("owner", {}).get("login", "")
        if (not event["issue"].get("pull_request") or
                (not is_reviewer(actor["login"], reviewer) and
                 not (actor.get("type") == "User" and actor["login"].casefold() == owner.casefold()))):
            return None
        if event.get("action") == "created":
            lines = (event["comment"].get("body") or "").strip().splitlines()
            if not lines or not (DECISION.fullmatch(lines[0]) or
                                 re.fullmatch(rf"/maintenance (?:examiner|approuver|retirer) {SHA} {SHA}", lines[0])):
                return None
        # Edits/deletions can withdraw a decision even when the new body is ordinary text.
        return pr_number(event["issue"]["number"])
    if event_name == "workflow_dispatch":
        return pr_number(event["inputs"]["pr"])
    raise Invalid("Événement de revue inconnu.")


def revision(pr):
    return (pr["number"], pr["head"]["sha"], pr["base"]["sha"], pr["base"]["ref"],
            pr.get("body"), pr["state"], pr.get("draft"), pr.get("changed_files"),
            (pr["head"].get("repo") or {}).get("full_name"), (pr.get("user") or {}).get("login"),
            (pr["head"].get("repo") or {}).get("id"), (pr["base"].get("repo") or {}).get("id"),
            (pr.get("user") or {}).get("id"), pr.get("title"),
            (pr.get("user") or {}).get("type"), (pr["base"].get("repo") or {}).get("owner", {}).get("id"))


def already_published(api, repository, number, head, base, branch, state, message):
    # Statuses live on a commit, which can be shared by several PRs. Check the
    # source workflow and PR as well as the complete result before suppressing a write.
    statuses = api.request(f"commits/{head}/statuses?per_page=100")
    row = next((s for s in statuses if s["context"] == CHECK), None)
    if not row or (row["state"], row.get("description")) != (state, message[:140]):
        return False
    actor = row.get("creator") or {}
    if (actor.get("type"), actor.get("login")) != ("Bot", "github-actions[bot]"):
        return False
    run = bound_gate_run(api, repository, number, head, base, branch, row.get("target_url"))
    return (run is not None and run.get("status") == "completed"
            and run.get("conclusion") == ("failure" if state == "failure" else "success"))


def bound_gate_run(api, repository, number, head, base, branch, url):
    prefix = re.escape(f"https://github.com/{repository}/actions/runs/")
    match = re.fullmatch(prefix + rf"([1-9][0-9]*)#base-{base}", url or "", re.I)
    if not match:
        return None
    run = api.request(f"actions/runs/{match[1]}")
    if (run.get("path") == ".github/workflows/review.yml" and run.get("head_sha") == base
            and run.get("head_branch") == branch
            and (run.get("repository") or {}).get("full_name", "").casefold() == repository.casefold()
            and run.get("display_title") in (f"revue #{number}", f"revue #{number} {head} {base}")):
        return run
    return None


def direct_review_event(event_name, event):
    if event_name == "issue_comment":
        return True
    if event_name == "workflow_dispatch":
        # A post-sync recheck must hand its independently verified green pair
        # back to the existing queue. main() already checks the trusted checkout,
        # current revisions, full authorization and duplicate status before use.
        inputs = event.get("inputs") or {}
        return (re.fullmatch(r"[1-9][0-9]*", str(inputs.get("pr", ""))) is not None
                and all(isinstance(inputs.get(key), str) and re.fullmatch(SHA, inputs[key])
                        for key in ("head", "base")))
    run = event.get("workflow_run") or {}
    return (event_name == "workflow_run" and run.get("event") == "pull_request"
            and run.get("name") == "Signal de contribution" and run.get("path") == ".github/workflows/pr-signal.yml"
            and run.get("repository", {}).get("id") == event["repository"]["id"])


def main():
    stage("départ")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    repo = os.environ["GITHUB_REPOSITORY"]
    reviewer = os.environ.get("ORCHESTRATOR_REVIEWER") or repo.split("/")[0]
    api = GitHub(repo, os.environ["GH_TOKEN"])
    api.usage.report_at_exit()
    # The sweep's pause alone cannot protect the shared installation budget:
    # direct resolvers and gates also admit above the same reserve and stop as
    # soon as live response headers reach it. The cursor recovers deferred work.
    api.reserve = REVIEW_API_RESERVE
    api.quota_preflight()
    stage("quota")
    if "--resolve" in sys.argv:
        number = resolve_pr(api, os.environ["GITHUB_EVENT_NAME"], event, reviewer)
        if number is not None:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"number={pr_number(number)}", file=output)
        return
    number = pr_number(os.environ["PR_NUMBER"])
    branch = event["repository"]["default_branch"]
    pr = live_pr(api, number, branch)
    stage("pull request")
    if pr["state"] != "open" or pr["draft"] or pr["base"]["ref"] != branch:
        return
    head = pr["head"]["sha"]
    # A delayed run must identify its own checkout, including when the current tip differs.
    base = git_head()
    stage("routage")
    inputs = event.get("inputs") or {}
    if pr["base"]["sha"] != base:
        return
    pinned = bool(inputs.get("head") or inputs.get("base"))
    if pinned and (inputs.get("head"), inputs.get("base")) != (head, base):
        return
    notified_attempt = None
    if any(inputs.get(key) for key in ("tested_head", "tested_base", "technical_run", "technical_attempt")):
        if (inputs.get("tested_head"), inputs.get("tested_base")) != (head, base) or pr["base"]["sha"] != base:
            return
        notified_attempt = (pr_number(inputs.get("technical_run")), pr_number(inputs.get("technical_attempt")))
    legal = False
    telemetry = {} if os.getenv("REVIEW_EVENTS_FILE") else None
    route = None
    try:
        source = pr["head"].get("repo") or {}
        scope = (api, repo, pr["user"]["login"], source.get("full_name", ""), head, base, pr["changed_files"])
        website = owner_website_change(*scope)
        if website and admin_title(pr):
            website = verified_owner_pr(pr, repo, head, base, pr["changed_files"])
        event_repo = event["repository"]
        target = pr["base"].get("repo") or {}
        trusted_owner_event = (event_repo.get("id") is not None and event_repo["id"] == target.get("id")
                               and event_repo.get("full_name", "").casefold() == repo.casefold()
                               and (event_repo.get("owner") or {}).get("id") == 26338480)
        # Historical callers lacking repository metadata can only select the
        # legacy route. The owner status also binds the trusted event's repository.
        routing_title = pr.get("title") if "id" in event_repo else None
        route = None if website else project_admin_route(api, repo, number, *scope[2:], title=routing_title, pr=pr)
        if route in ("owner", "stale-owner") and not trusted_owner_event:
            route = "classification"
        if notified_attempt is not None and route != "technical":
            return
        if website:
            state, message = "success", WEBSITE_STATUS
        elif route == "classification":
            state, message = "pending", ADMIN_CLASSIFICATION
        elif route == "stale-owner":
            state, message = "pending", ADMIN_WAITING_REBASE
        elif route == "owner":
            state, message = "success", OWNER_APPROVED
        elif route == "technical":
            state, message = admin_status(api, repo, branch, number, head, base, notified_attempt)
        else:
            legal = True
            stage("revue juridique")
            refs, assigned, authorization = [], {}, {}
            withdrawal = record_withdrawal(api, os.getenv("GITHUB_EVENT_NAME"), event, pr, reviewer, base)
            state, message = evaluate(api, Path.cwd(), pr, reviewer, for_merge=False,
                                      cross_refs=refs, assignment_snapshot=assigned, authorization_snapshot=authorization,
                                      **({"event_snapshot": telemetry} if telemetry is not None else {}))
            if withdrawal:
                state, message = "failure", "La revue a été modifiée ou retirée. Nouveau verdict requis."
            if state == "success":
                from verdict_proof import assignment_authority
                # Withdrawals and edits during a long legal/structural check must fail closed.
                require(authorization_current(api, Path.cwd(), pr, reviewer, authorization, refs),
                        "La décision ou la preuve de revue a changé.")
                assignment = lease_number(pr.get("body"))
                require(api.request(f"issues/{assignment}")["state"] == "open", "L’attribution a été fermée.")
                require(assignment_authority(get_ledger(api)["assignments"].get(assignment)) == assigned,
                        "L’attribution a changé pendant la revue.")
        if route == "technical":
            if state == "success":
                state, message = admin_status(api, repo, branch, number, head, base, notified_attempt)
            # The personal routing command can be withdrawn while tests are read.
            # Revision() below also binds the final write to the current title and IDs.
            if project_admin_route(api, repo, number, *scope[2:], title=routing_title, pr=pr) != "technical":
                state, message = "pending", ADMIN_CLASSIFICATION
    except Invalid as exc:
        state, message = "failure", " ".join(str(exc).split())
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        state, message = "error", f"Contrôle indisponible ({type(exc).__name__}). Relancer après vérification."
        print(f"Échec de lecture : {type(exc).__name__} ({getattr(exc, 'code', '')}).")
    # Reuse only a result we have independently recalculated. In particular, a
    # closed assignment or an edited/deleted verdict on the same commits takes effect.
    duplicate = (legal or route == "owner") and state != "error" and already_published(
        api, repo, number, head, base, branch, state, message)
    latest = live_pr(api, number, branch)
    if latest["base"]["ref"] != branch or latest["base"]["sha"] != base:
        return
    if revision(latest) != revision(pr):
        if pinned or latest["state"] != "open" or latest["draft"]:
            return
        state, message = "failure", "La PR a changé pendant la revue. Relancer le contrôle."
        duplicate = False
    elif route == "owner" and state == "success":
        if project_admin_route(api, repo, number, *scope[2:], title=latest.get("title"), pr=latest) != "owner":
            state, message, duplicate = "pending", ADMIN_CLASSIFICATION, False
    if legal and state == "success":
        try:
            if not authorization_current(api, Path.cwd(), pr, reviewer, authorization, refs):
                state, message, duplicate = "failure", "La preuve de revue a changé avant publication.", False
            if revision(live_pr(api, number, branch)) != revision(pr):
                return
        except Invalid as exc:
            state, message, duplicate = "failure", " ".join(str(exc).split()), False
        except (HTTPError, OSError, ValueError, KeyError, TypeError):
            state, message, duplicate = "error", "Preuve de revue indisponible avant publication.", False
    stage("publication")
    print(f"Contrôle {state} : {message}", flush=True)
    observe = legal and telemetry is not None and revision(latest) == revision(pr)
    if observe:
        observe_review_signal(pr, event)
    admissible = (state == "success" or state == "pending" and message in (FIRST_REVIEW, CORRECTED_REVIEW) or
                  state == "failure" and message.startswith("Décision de l’orchestrateur :"))
    if observe and duplicate and admissible and review_comment_is_current(event, telemetry):
        # A newly published revision of the rationale can retain the original
        # decision and gate status. Record the comment once without a new status.
        observe_review_gate(pr, telemetry, None)
    if not duplicate:
        ack = api.status(head, base, state, message)
        if observe and admissible:
            observe_review_gate(pr, telemetry, ack)
        review_due = legal and state == "pending" and message in (FIRST_REVIEW, CORRECTED_REVIEW)
        if (route == "owner" and state == "success" or
                legal and (state == "success" or review_due) and direct_review_event(os.getenv("GITHUB_EVENT_NAME"), event)):
            require(re.fullmatch(SHA, head) and re.fullmatch(SHA, base), "Révisions de notification invalides.")
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"pr={number}\nhead={head}\nbase={base}", file=output)
                if review_due:
                    print("mode=recheck", file=output)
    if legal and state == "success" and authorization.get("proof"):
        from verdict_proof import artifact_name, digest
        fingerprint = digest(authorization["proof"])
        proof_file = Path(os.environ["RUNNER_TEMP"]) / "legal-proof.json"
        proof_file.write_text(json.dumps({"schema": 1, "pr": number, "head": head, "base": base,
                                          "fingerprint": fingerprint}, sort_keys=True), encoding="utf-8")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"proof_name={artifact_name(number, head, base, fingerprint, pr_number(os.environ.get('GITHUB_RUN_ATTEMPT', '1')))}", file=output)
            print(f"proof_path={proof_file}", file=output)
    if state in ("failure", "error"):
        sys.exit(1)


if __name__ == "__main__":
    main()
