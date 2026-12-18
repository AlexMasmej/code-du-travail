"""Immutable evidence for reusing a legal verdict; no candidate code is executed.

A legacy favorable comment is never enough to authorize a different revision.
A trusted exact-revision gate first seals the assignment, ticket, review history,
full candidate diff and legal dependency context in its successful status.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path


PROOF_PREFIX = "Dossier conforme. Verdict favorable et contexte vérifiés. preuve:"
WITHDRAWAL_PREFIX = "Retrait de revue, commentaire "
REVIEW_INPUTS = frozenset({
    "AGENT.md", "AGENTS.md", "docs/review.md", "docs/evaluation.md",
    "scripts/orchestrator_gate.py", "scripts/verdict_proof.py", "scripts/validate_contribution.py",
    "scripts/cross_check.py", "scripts/dispatch.py", ".github/workflows/review.yml",
})
SHA = re.compile(r"[a-f0-9]{40}")
ARTICLE = re.compile(r"\bLEGIARTI[0-9]+\b")
NUMBER = re.compile(r"\b([LRD])\s*\.?\s*([0-9]+(?:\s*-\s*[0-9]+)+)\b")
RANGE = re.compile(r"\b([LRD])\s*\.?\s*([0-9]+(?:\s*-\s*[0-9]+)+)\s+(?:à|au)\s+"
                   r"(?:([LRD])\s*\.?\s*)?([0-9]+(?:\s*-\s*[0-9]+)+)")
NUMBER_BODY = re.compile(r"[0-9]+(?:-[0-9]+)+")
EXTERNAL_MARKER = "<!-- sources-externes:"
INTERNAL_REFERENCE_FIELDS = frozenset({"article_id", "article_ids", "note_ids", "incorporated_note_ids"})


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def entry(item):
    return (item.get("type"), item.get("mode"), item.get("sha")) if item else None


def trusted_tree(api, commit):
    from orchestrator_gate import admin_tree
    from validate_contribution import require
    require(SHA.fullmatch(commit or ""), "Révision de preuve invalide.")
    raw = api.request(f"git/trees/{commit}?recursive=1")
    require(isinstance(raw, dict) and raw.get("truncated") is False and isinstance(raw.get("tree"), list),
            "Arbre de preuve incomplet.")
    paths = []
    for item in raw["tree"]:
        require(isinstance(item, dict) and isinstance(item.get("path"), str)
                and all(part not in ("", ".", "..") for part in item["path"].split("/"))
                and SHA.fullmatch(item.get("sha", "")), "Entrée de l’arbre Git ambiguë.")
        paths.append(item["path"])
    require(len(paths) == len(set(paths)), "Chemin Git dupliqué dans la preuve.")
    tree = admin_tree(api, commit)
    require(tree is not None, "Arbre de preuve incomplet.")
    return tree


def ordinary(item):
    return (item is not None and item.get("type") == "blob" and item.get("mode") == "100644"
            and SHA.fullmatch(item.get("sha", "")) is not None)


def full_diff(api, base, head, path):
    from orchestrator_gate import changed_tree_paths
    from validate_contribution import require
    comparison = api.request(f"compare/{base}...{head}?per_page=1")
    common = comparison.get("merge_base_commit", {}).get("sha")
    before, after, target = (trusted_tree(api, sha) for sha in (common, head, base))
    require(changed_tree_paths(api, common, head) == {path}, "Le diff complet de la contribution a changé.")
    original, candidate = before.get(path), after.get(path)
    require(ordinary(candidate) and (original is None or ordinary(original)), "Fiche Git non ordinaire.")
    require(entry(target.get(path)) == entry(original), "La fiche acceptée sur la base a changé.")
    return path, entry(original), entry(candidate)


def require_ancestor(api, older, newer):
    from validate_contribution import require
    if older == newer:
        return
    comparison = api.request(f"compare/{older}...{newer}?per_page=1")
    require(comparison.get("merge_base_commit", {}).get("sha") == older
            and comparison.get("status") in ("ahead", "identical"), "Ascendance Git non démontrée.")


def prose(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(prose(item) for item in value.values())
    if isinstance(value, list):
        return "\n".join(prose(item) for item in value)
    return ""


def _parsed_numbers(number_ids):
    """One tuple index per numbering letter.

    Keys that are not an L, R or D number are absent from the index. The full
    scan ignores them too: a range only admits those three letters.
    """
    parsed = {letter: [] for letter in "LRD"}
    for number, values in number_ids.items():
        if not isinstance(number, str) or not number or number[0] not in parsed:
            continue
        body = number[1:]
        if NUMBER_BODY.fullmatch(body):
            parsed[number[0]].append((tuple(int(part) for part in body.split("-")), values))
    return parsed


def _hierarchy_index(source):
    """Prefix → article ids. Articles whose path is not a list of strings stay in the odd list."""
    index, odd = {}, []
    for ref, article in source.items():
        path = article.get("path", []) if isinstance(article, dict) else None
        if isinstance(path, list) and all(isinstance(part, str) for part in path):
            parts = tuple(path)
            for depth in range(1, len(parts) + 1):
                index.setdefault(parts[:depth], set()).add(ref)
        else:
            odd.append(ref)
    return index, tuple(odd)


def references(value, number_ids, parsed_numbers=None):
    text = prose(value)
    refs = set(ARTICLE.findall(text))
    for match in NUMBER.finditer(text):
        key = match[1] + re.sub(r"\s+", "", match[2])
        refs.update(number_ids.get(key, ()))
    for match in RANGE.finditer(text):
        prefix, first, final_prefix, last = match.groups()
        left = tuple(int(part) for part in re.split(r"\s*-\s*", first))
        right = tuple(int(part) for part in re.split(r"\s*-\s*", last))
        # R. and D. articles share one numbering: « R. 3243-1 à D. 3243-8 » is an ordinary range.
        prefixes = {prefix, final_prefix or prefix}
        if (len(prefixes) > 1 and prefixes != {"R", "D"}) or left > right:
            refs.update(ref for values in number_ids.values() for ref in values)
            continue
        if parsed_numbers is None:
            for number, values in number_ids.items():
                if number[:1] in prefixes and NUMBER_BODY.fullmatch(number[1:]):
                    if left <= tuple(int(part) for part in number[1:].split("-")) <= right:
                        refs.update(values)
        else:
            for letter in prefixes:
                for key, values in parsed_numbers.get(letter, ()):
                    if left <= key <= right:
                        refs.update(values)
    return refs


HEADING_LEVELS = ("partie", "livre", "titre", "chapitre", "section", "sous-section", "paragraphe")


def heading_level(part):
    """Level of a corpus heading; « Partie législative » is the outer category, not a « partie »."""
    text = part.casefold()
    if re.match(r"\S+ partie\b", text):
        return "partie"
    return next((level for level in HEADING_LEVELS[1:] if text.startswith(level + " ")), None)


def implicit_references(value, contexts, source, indexed=None):
    """Resolve relative legal scopes from the corpus hierarchy.

    Mentions of the whole Code (« présent code », « code du travail »), of named
    external texts, of absolute structural headings and anaphoric wording
    (« ci-dessus », « précité », « ce dernier »...) designate no article that
    this closure can resolve. They remain bound through the complete frozen
    corpus, sealed in every proof, and through the whole lots already in the
    closure; on their own they no longer pin every accepted contribution.
    A relative scope designates the article's own division of that level; when
    the corpus omits that level for the article, its deepest higher heading.
    An ambiguous or empty hierarchy, or an unidentified scope governing a legal
    reservation, still pins everything.
    """
    text = prose(value).casefold()
    # Do not interpret an unidentified title, chapter or whole-Code scope
    # as a harmless mention when a legal exception is expressly tied to it.
    if re.search(r"\b(?:sous réserve|par dérogation|sans préjudice|à l['’]exception)"
                 r"[^;\n]{0,100}\b(?:(?:présent code|code du travail)\b|"
                 r"(?:livre|titre|chapitre|section|sous-section|partie)\s+"
                 r"(?:[ivxlcdm]+(?:er|e)?|[0-9]+)\b)", text):
        return set(source)
    scopes = re.findall(r"\b(présent(?:e)?|même|précédent(?:e)?|suivant(?:e)?)\s+"
                        r"(sous-section|section|chapitre|titre|livre|partie|code)\b", text)
    result = set()
    for relative, label in scopes:
        if label == "code":
            # The whole Code is the frozen corpus, already sealed byte for byte.
            continue
        if not contexts:
            return set(source)
        for row in contexts:
            path = row.get("path")
            if not isinstance(path, list) or not all(isinstance(part, str) for part in path):
                return set(source)
            depths = [i for i, part in enumerate(path) if heading_level(part) == label]
            if len(depths) > 1:
                return set(source)
            if depths:
                depth = depths[0] + (0 if relative.startswith(("précédent", "suivant")) else 1)
            else:
                # The corpus omits this level for the article: the designated
                # division lies inside the article's deepest higher heading.
                higher = [i for i, part in enumerate(path)
                          if heading_level(part) in HEADING_LEVELS[:HEADING_LEVELS.index(label)]]
                depth = higher[-1] + 1 if higher else 0
            prefix = path[:depth]
            if not prefix:
                return set(source)
            if indexed is None:
                result.update(ref for ref, article in source.items() if article.get("path", [])[:depth] == prefix)
            else:
                index, odd = indexed
                result.update(index.get(tuple(prefix), ()))
                if odd:
                    result.update(ref for ref in odd if source[ref].get("path", [])[:depth] == prefix)
    return result


def reviewer_external_sources(comment):
    """Parse only the selected authorized accepter comment, never candidate prose.

    This records the reviewer's factual verification; the gate does not fetch or
    infer the ownership or content of an external legal source from its URL.
    """
    from validate_contribution import require
    body = comment["body"].replace("\r\n", "\n")
    if EXTERNAL_MARKER not in body:
        return []
    blocks = re.findall(r"(?m)^<!-- sources-externes:v1\n([\s\S]*?)\n-->$", body)
    require(body.count(EXTERNAL_MARKER) == 1 and len(blocks) == 1 and len(blocks[0]) <= 65536,
            "Attestation de sources externes absente, dupliquée ou mal formée.")

    def unique_object(pairs):
        require(len(pairs) == len({key for key, value in pairs}), "Champ d’attestation externe dupliqué.")
        return dict(pairs)

    try:
        records = json.loads(blocks[0], object_pairs_hook=unique_object)
    except (ValueError, TypeError):
        require(False, "JSON d’attestation externe invalide.")
    return checked_source_records(records)


def checked_source_records(records):
    from validate_contribution import require
    require(isinstance(records, list) and 0 < len(records) <= 32,
            "Liste d’attestations externes invalide.")
    fields = {"article_id", "document_id", "url", "version_start", "evidence"}
    for record in records:
        require(isinstance(record, dict) and set(record) == fields
                and all(isinstance(value, str) and 0 < len(value) <= 4096 for value in record.values()),
                "Champs d’attestation externe invalides.")
    require(len({row["article_id"] for row in records}) == len(records),
            "Source externe attestée plusieurs fois.")
    return sorted(records, key=lambda row: row["article_id"])


HISTORICAL_MARKER = "<!-- sources-historiques:"


def reviewer_historical_sources(root, favorable_comment, tree, expected):
    """Read a fresh scoped reattestation by B's authorized reviewer, or decline.

    Caller supplies the selected verdict *after* withdrawal and durable history
    checks. Old artifacts attest a global digest, never a standalone scope.
    Reuse their source records only when explicitly reattested here, binding
    every opaque document to its unchanged Git blob, dated sources and scope.
    The declaration's legal relevance to the planned pair is checked separately.
    This optional optimization never blocks a normal exact review.
    """
    from validate_contribution import PATH, load_json, read
    body = (favorable_comment or {}).get("body")
    if not isinstance(body, str):
        return None
    body = body.replace("\r\n", "\n")
    if not expected and HISTORICAL_MARKER not in body:
        return {}
    if (not expected or body.count(HISTORICAL_MARKER) != 1
            or not re.match(r"^/orchestrateur accepter [0-9a-f]{40} [0-9a-f]{40}\n", body)):
        return None
    m = re.search(r"(?m)^<!-- sources-historiques:v1\n([^\n]+)\n-->$", body)
    if (not m or len(m[1]) > 32768 or any(t in m[1] for t in ("<!--", "-->"))
            or any(t in body[:m.start()] for t in ("\x60\x60\x60", "~~~"))
            or body[:m.start()].rfind("<!--") > body[:m.start()].rfind("-->")):
        return None
    try:
        records = load_json(m[1])
        if not isinstance(records, list) or not 1 <= len(records) == len(expected) <= 16:
            return None
        owners = {ref: u["id"] for u in read(root / "corpus/units.json") for ref in u["article_ids"]}
        units = set(owners.values())
        result, versions = {}, {}
        for record in records:
            if not isinstance(record, dict) or set(record) != {"path", "blob", "scope", "sources", "reason"}:
                return None
            path, blob, scope, reason = (record[k] for k in ("path", "blob", "scope", "reason"))
            if (not isinstance(path, str) or path not in expected or not PATH.fullmatch(path)
                    or path in result or not ordinary(tree.get(path)) or tree[path]["sha"] != blob
                    or not isinstance(scope, list) or not 1 <= len(scope) <= 256
                    or len(scope) != len(set(scope)) or not set(scope) <= units
                    or not isinstance(reason, str) or not 40 <= len(reason.strip()) <= 4096):
                return None
            raw = (root / path).read_bytes()
            git_blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            if git_blob != blob:
                return None
            payload = load_json(raw)
            unknown = set(ARTICLE.findall(prose(payload))) - owners.keys()
            if not unknown or unknown != set(expected[path]):
                return None
            required = {owners[ref] for ref in internal_references(payload)}
            if payload["mission"] != "cross-check":
                required.add(payload["unit"])
            if not required <= set(scope):
                return None
            sources = attested_external_sources(root, payload, unknown, checked_source_records(record["sources"]))
            for row in sources:
                article = row["article_id"]
                identity = row["url"], row["document_id"], row["version_start"]
                if versions.setdefault(article, identity) != identity:
                    return None
            result[path] = {"path": path, "blob": blob, "scope": sorted(scope), "sources": sources, "reason": reason}
        # Reject non-UTF8 escapes inside JSON strings before digest() is called.
        digest(result)
        return result
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        return None


def internal_references(value):
    """Structured contribution source fields always refer to the frozen corpus."""
    from validate_contribution import require
    refs = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in INTERNAL_REFERENCE_FIELDS:
                values = [item] if key == "article_id" else item
                require(isinstance(values, list) and all(isinstance(ref, str) and ARTICLE.fullmatch(ref)
                                                        for ref in values), "Référence interne structurée invalide.")
                refs.update(values)
            else:
                refs.update(internal_references(item))
    elif isinstance(value, list):
        for item in value:
            refs.update(internal_references(item))
    return refs


def attested_external_sources(root, data, unknown, records):
    from validate_contribution import read, require
    require({row["article_id"] for row in records} == unknown,
            "Référence hors corpus sans attestation explicite du réviseur, ou attestation superflue.")
    if not records:
        return []
    manifest = read(root / "corpus/manifest.json")
    try:
        frozen_date = date.fromisoformat(manifest["as_of"])
        corpus_code = manifest["code_id"]
        require(isinstance(corpus_code, str) and re.fullmatch(r"LEGITEXT[0-9]+", corpus_code),
                "Identité du corpus non vérifiable.")
    except (KeyError, TypeError, ValueError):
        require(False, "Date ou identité du corpus non vérifiable.")
    urls = {url.rstrip(".,;") for url in re.findall(r"https://[^\s<>\"'()]+", prose(data))}
    result = []
    for row in records:
        url = re.fullmatch(r"https://www\.legifrance\.gouv\.fr/(codes|loda)/article_lc/(LEGIARTI[0-9]+)",
                           row["url"])
        require(url is not None and url[2] == row["article_id"] and row["url"] in urls,
                "La source externe attestée doit avoir une URL officielle de version citée dans la fiche.")
        require(re.fullmatch(r"(?:LEGITEXT|JORFTEXT)[0-9]+", row["document_id"])
                and row["document_id"] != corpus_code
                and (url[1] != "codes" or row["document_id"].startswith("LEGITEXT")),
                "Le document attesté doit être distinct du corpus interne.")
        try:
            version = date.fromisoformat(row["version_start"])
            require(version.isoformat() == row["version_start"] and version <= frozen_date,
                    "Date de version externe incompatible avec le corpus figé.")
        except (TypeError, ValueError):
            require(False, "Date de version externe invalide.")
        require(row["evidence"].strip(), "Motif de vérification externe absent.")
        result.append(dict(row, evidence_sha256=hashlib.sha256(row["evidence"].encode()).hexdigest()))
    return result


def legal_dependency_context(root, data, external_sources=()):
    """Accepted contributions on which the candidate's legal analysis depends.

    All corpus bytes and protocol inputs remain pinned by proof_context. Each
    fiche, candidate or accepted, has two article sets resolved on the frozen
    corpus. Its own articles are its lot (simplify, red-team) and every
    structured source or cross-lot lead (``article_id``, ``article_ids``...).
    Its citations add every article that its prose, or the source texts of its
    own articles, designate by identifier, number, range or resolvable
    relative scope. An accepted fiche is pinned when it covers or cites one of
    the candidate's own articles, or when the candidate cites one of its own
    articles. Two fiches that merely cite a common third article are not
    linked, and pinning is not transitive through other contributions, which
    never change the frozen corpus. Unknown structured source IDs and unknown
    contribution paths fail closed. Unknown candidate prose IDs require the
    authorized reviewer's explicit evidence. A scope that cannot be resolved
    pins every file.

    An article ID outside the frozen corpus (an external text) cannot change in
    this repository. In accepted prose it is resolved to the fiche's own and
    cited corpus articles, and acts as a shared key: any accepted fiche citing
    an external ID that the candidate cites is pinned as well. The external
    IDs of every pinned fiche remain explicit in the proof's context. A fiche
    whose only links are external IDs is pinned for every candidate.
    """
    from validate_contribution import read, require
    units = read(root / "corpus/units.json")
    owners = {ref: unit["id"] for unit in units for ref in unit["article_ids"]}
    source = {}
    number_ids = {}
    for unit in units:
        rows = read(root / "corpus/articles" / (unit["id"] + ".json"))
        for row in rows:
            source[row["id"]] = row
            number_ids.setdefault(row["number"], set()).add(row["id"])
    # The same article text is cited from every fiche. The indexes and the two
    # caches are pure functions of this frozen corpus: they do not change which
    # articles or fiches are pinned.
    parsed_numbers = _parsed_numbers(number_ids)
    indexed = _hierarchy_index(source)
    full_mentions, scoped = {}, {}

    def row_mentions(ref):
        if ref not in full_mentions:
            full_mentions[ref] = references(source[ref], number_ids, parsed_numbers) & owners.keys()
        return full_mentions[ref]

    def scoped_mentions(ref):
        if ref not in scoped:
            row = source[ref]
            scope = {key: row.get(key, "") for key in ("text", "note")}
            cited_ids = references(scope, number_ids, parsed_numbers) & owners.keys()
            implied = implicit_references(scope, [row], source, indexed)
            scoped[ref] = (cited_ids, implied)
        return scoped[ref]

    def articles(payload):
        """Own articles, then cited articles, of one fiche; external IDs apart."""
        cited = references(payload, number_ids, parsed_numbers)
        unknown = cited - owners.keys()
        own = internal_references(payload)
        if payload["mission"] != "cross-check":
            own.update(ref for ref, owner in owners.items() if owner == payload["unit"])
        cited = (cited & owners.keys()) | own
        speaking = own or cited
        cited.update(implicit_references(payload, [source[ref] for ref in speaking], source, indexed))
        for ref in tuple(own):
            if len(cited) == len(source):
                break
            cited.update(row_mentions(ref))
            cited.update(scoped_mentions(ref)[1])
        return own, cited, unknown

    require(internal_references(data) <= owners.keys(), "Référence interne absente du corpus figé.")
    if data["mission"] != "cross-check":
        require(data["unit"] in {u["id"] for u in units}, "Lot de preuve inconnu.")
    own, cited, keys = articles(data)
    external = attested_external_sources(root, data, keys, external_sources)
    require(own or cited, "Dépendances juridiques ambiguës.")
    # Follow the frozen legal chain, not a graph of incidental co-citations
    # between contributions. An exception in A→B→C can change the outcome.
    expanded = set(own)
    queued = set(cited) - expanded
    while queued and len(cited) < len(source):
        ref = queued.pop()
        expanded.add(ref)
        further_cited, further_implied = scoped_mentions(ref)
        further = further_cited | further_implied
        queued.update(further - cited - expanded)
        cited.update(further)
    core = own or cited
    all_pinned = len(cited) == len(source)
    selected, opaque = set(), {}
    for path in sorted((root / "contributions").rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        require(re.fullmatch(r"contributions/(simplify|red-team|cross-check)/[^/]+\.json", relative),
                "Fichier de contribution non classé.")
        payload = read(path)
        require(internal_references(payload) <= owners.keys(), "Référence interne acceptée absente du corpus figé.")
        if all_pinned:
            # The outcome is already conservative. Still validate each fiche
            # and account for its opaque references, but skip source expansion.
            unknown = references(payload, number_ids, parsed_numbers) - owners.keys()
            selected.add(relative)
        else:
            other_own, other_cited, unknown = articles(payload)
            if (other_cited & core or other_own & cited or unknown & keys
                    or (unknown and not other_cited)):
                selected.add(relative)
        if unknown:
            opaque[relative] = sorted(unknown)
    return {"paths": sorted(selected), "external_sources": external,
            "accepted_opaque_refs": {name: opaque[name] for name in sorted(selected) if name in opaque}}


def legal_dependencies(root, data, external_sources=()):
    return legal_dependency_context(root, data, external_sources)["paths"]


def history_snapshot(comments, reviewer):
    """Include ordinary reviewer comments too: an edit cannot silently retain a seal."""
    from orchestrator_gate import is_reviewer
    from validate_contribution import require
    result = []
    for row in comments:
        if not is_reviewer(row.get("user", {}).get("login", ""), reviewer):
            continue
        require(type(row.get("id")) is int and row["id"] > 0 and row.get("created_at") and row.get("updated_at"),
                "Historique de revue non vérifiable.")
        result.append({key: row.get(key) for key in ("id", "body", "created_at", "updated_at")})
    return result


def selected_verdict(comments, reviewer, cross_refs=()):
    from orchestrator_gate import DECISION, is_reviewer, verdict
    selected = None
    for row in comments:
        if not is_reviewer(row.get("user", {}).get("login", ""), reviewer):
            continue
        lines = (row.get("body") or "").strip().splitlines()
        if not lines:
            continue
        match = DECISION.fullmatch(lines[0])
        if match:
            selected = (row, match[2], match[3], verdict([row], reviewer, match[2], match[3], cross_refs))
        elif lines[0].startswith("/orchestrateur"):
            selected = (row, None, None, "corriger")
    return selected


# timelineItems (not deprecated timeline) exposes durable deletion events.
# Reading the event objects directly avoids depending on webhook delivery order.
REVIEW_HISTORY = """query($owner:String!,$name:String!,$number:Int!,$after:String,$base_ref:String!) {
  repository(owner:$owner,name:$name) {
    ref(qualifiedName:$base_ref) {target {oid}}
    pullRequest(number:$number) {
      headRefOid baseRefOid baseRefName
      timelineItems(first:100,after:$after,itemTypes:[ISSUE_COMMENT,COMMENT_DELETED_EVENT]) {
        totalCount filteredCount pageCount pageInfo {hasNextPage endCursor}
        nodes {
          __typename
          ... on IssueComment {
            id fullDatabaseId body createdAt updatedAt lastEditedAt includesCreatedEdit
            author {login __typename} editor {login __typename}
            userContentEdits(first:1) {totalCount}
          }
          ... on CommentDeletedEvent {
            id createdAt deletedCommentAuthor {login __typename}
          }
        }
      }
    }
  }
}"""


def durable_history(api, pr, comments, reviewer, favorable):
    from orchestrator_gate import github_time, is_reviewer
    from validate_contribution import require
    repository = pr["base"]["repo"]["full_name"]
    owner, name = repository.split("/")
    variables = {"owner": owner, "name": name, "number": pr["number"], "after": None,
                 "base_ref": "refs/heads/" + pr["base"]["ref"]}
    rows, seen, cursors = [], set(), set()
    total, filtered = None, None
    while True:
        response = api.graphql(REVIEW_HISTORY, variables)
        require(isinstance(response, dict) and not response.get("errors"), "Historique GitHub indisponible.")
        repository_state = response["data"]["repository"]
        current = repository_state["pullRequest"]
        # GitHub keeps baseRefOid as an opening snapshot even hours after main
        # advances. Read the actual root ref, just as live_pr does for REST.
        selected_base = ((repository_state.get("ref") or {}).get("target") or {}).get("oid")
        require(current and (current["headRefOid"], selected_base, current["baseRefName"])
                == (pr["head"]["sha"], pr["base"]["sha"], pr["base"]["ref"]),
                "Révisions modifiées pendant la lecture de l’historique.")
        connection = current["timelineItems"]
        count, remaining, page_count = (connection[key] for key in ("totalCount", "filteredCount", "pageCount"))
        batch, page = connection["nodes"], connection["pageInfo"]
        require(all(type(value) is int and value >= 0 for value in (count, remaining, page_count))
                and isinstance(batch, list) and len(batch) <= 100 and page_count == len(batch)
                and remaining >= page_count, "Historique GitHub incomplet.")
        require(total is None or total == count, "Historique GitHub modifié pendant la pagination.")
        # totalCount is the UNFILTERED timeline size. filteredCount applies the
        # itemTypes and after cursor, while pageCount also applies first:100.
        # Account for the already-read prefix rather than comparing relevant
        # nodes against totalCount (which includes unrelated commits/events).
        if filtered is None:
            filtered = remaining
        require(len(rows) + remaining == filtered, "Historique filtré modifié pendant la pagination.")
        total = count
        for row in batch:
            require(isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] not in seen,
                    "Événement GitHub manquant ou dupliqué.")
            seen.add(row["id"])
            rows.append(row)
        require(type(page.get("hasNextPage")) is bool, "Pagination GitHub inconnue.")
        if not page["hasNextPage"]:
            require(len(rows) == filtered, "Historique GitHub tronqué.")
            break
        cursor = page.get("endCursor")
        require(batch and isinstance(cursor, str) and cursor and cursor not in cursors,
                "Curseur GitHub incomplet ou répété.")
        cursors.add(cursor)
        variables["after"] = cursor
    published = github_time(favorable.get("created_at"))
    require(published is not None, "Date de verdict inconnue.")
    visible, evidence = [], []
    for row in rows:
        kind = row.get("__typename")
        require(kind in ("IssueComment", "CommentDeletedEvent"), "Événement de revue inconnu.")
        field = "author" if kind == "IssueComment" else "deletedCommentAuthor"
        actor = row.get(field)
        require(isinstance(actor, dict) and isinstance(actor.get("login"), str) and actor["login"],
                "Auteur de l’historique non vérifiable.")
        if not is_reviewer(actor["login"], reviewer):
            continue
        if kind == "CommentDeletedEvent":
            when = github_time(row.get("createdAt"))
            require(when is not None, "Date de retrait inconnue.")
            require(when < published, "Un commentaire de revue a été supprimé depuis le verdict.")
            evidence.append(row)
            continue
        identifier = str(row.get("fullDatabaseId", ""))
        require(re.fullmatch(r"[1-9][0-9]*", identifier), "Identifiant de commentaire GitHub invalide.")
        visible.append({"id": int(identifier), "body": row["body"], "created_at": row["createdAt"],
                        "updated_at": row["updatedAt"]})
        require("lastEditedAt" in row and "editor" in row and type(row.get("includesCreatedEdit")) is bool,
                "Historique des modifications absent.")
        edits = row.get("userContentEdits")
        require(isinstance(edits, dict) and type(edits.get("totalCount")) is int and edits["totalCount"] >= 0,
                "Historique des modifications incomplet.")
        edited = row["lastEditedAt"] is not None or row["editor"] is not None or row["includesCreatedEdit"] or edits["totalCount"] > 0
        if edited:
            when = github_time(row["lastEditedAt"])
            require(when is not None and when < published and int(identifier) != favorable["id"],
                    "Une revue a été modifiée depuis le verdict. Publier un nouveau verdict.")
        evidence.append(row)
    expected = history_snapshot(comments, reviewer)
    require(sorted(visible, key=lambda row: row["id"]) == sorted(expected, key=lambda row: row["id"]),
            "Les lectures de l’historique et des commentaires ne concordent pas.")
    return evidence


ASSIGNMENT_BOOKKEEPING = frozenset({"checked_head", "next_status_check"})


def assignment_authority(assignment):
    """Seal the assignment grant, excluding two independently checked caches.

    checked_head is dispatch's memoized file_matches input, not a reservation or
    legal decision. Full candidate trees, blob identity and ancestry establish
    the proposed revision independently. next_status_check only throttles a
    future inactivity inspection. Everything else, including unknown fields,
    remains bound so releases, reassignment, expiry and scope edits fail closed.
    """
    from copy import deepcopy
    from orchestrator_gate import github_time
    from validate_contribution import require
    require(isinstance(assignment, dict), "Attribution non vérifiable.")
    if "checked_head" in assignment:
        require(isinstance(assignment["checked_head"], str) and SHA.fullmatch(assignment["checked_head"]),
                "Révision du cache d’attribution invalide.")
    if "next_status_check" in assignment:
        require(github_time(assignment["next_status_check"]) is not None, "Date de contrôle d’attribution invalide.")
    return deepcopy({key: value for key, value in assignment.items() if key not in ASSIGNMENT_BOOKKEEPING})


def _scope_index(root):
    from validate_contribution import read, require
    owners, source, numbers, scopes = {}, {}, {}, set()
    for unit in read(root / "corpus/units.json"):
        scope = unit["id"]
        require(scope not in scopes, "Lot de portée ambigu.")
        scopes.add(scope)
        refs = set(unit["article_ids"])
        require(refs and len(refs) == len(unit["article_ids"]) and refs.isdisjoint(owners),
                "Articles de portée ambigus.")
        rows = read(root / "corpus/articles" / (scope + ".json"))
        require({s["id"] for s in rows} == refs and len(rows) == len(refs), "Corpus de portée incomplet.")
        for s in rows:
            owners[s["id"]] = scope
            source[s["id"]] = s
            numbers.setdefault(s["number"], set()).add(s["id"])
    return owners, source, numbers, scopes


def _explicit_units(data, index, *, allowed_external=()):
    """Lower bound, never evidence of independence. Include direct citations
    in every section, source, example, lead and the cited source texts/notes."""
    from validate_contribution import require
    owners, source, numbers, scopes = index
    allowed = set(allowed_external)

    def explicit(payload):
        refs = references(payload, numbers)
        for prefix, n in re.findall(r"\b([LRD])\s*\.?\s*(\d+)\b(?!\s*-)", prose(payload)):
            refs.update(numbers.get(prefix + n, ()))
        return refs

    refs = explicit(data)
    require(internal_references(data) <= owners.keys(), "Référence interne absente.")
    require(refs - owners.keys() == allowed, "Source externe hors portée.")
    refs &= owners.keys()
    declared_units = set(re.findall(r"\blot-\d+\b", prose(data)))
    if data["mission"] != "cross-check":
        declared_units.add(data["unit"])
    require(declared_units <= scopes, "Lot mentionné inconnu.")
    refs.update(ref for ref, unit in owners.items() if unit in declared_units)
    require(refs, "Portée vide.")
    for ref in list(refs):
        links = explicit({key: source[ref].get(key, "") for key in ("text", "note")})
        require(not (links - owners.keys() - allowed), "Renvoi de source hors corpus sans preuve.")
        refs.update(links & owners.keys())
    return {owners[r] for r in refs}


def minimum_pair_scope(root, data, historical_external=()):
    """Preparation aid for a reviewer. Extend it with legally relevant implicit
    and indirect dependencies after reading the actual rules and every case."""
    return sorted(_explicit_units(data, _scope_index(root), allowed_external=historical_external))


def _pair_json(raw):
    from validate_contribution import require
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "Clé dupliquée.")
        return obj

    def reject(_):
        raise ValueError("Constante JSON non valide.")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject)


def prospective_context(api, root, pr, selected, candidate_path, candidate_blob, data, tree, dependencies):
    """Opt-in pre-pinning of ONE exact future addition in a durable accepter.

    A valid authorized verdict attests that the result for B holds with A
    absent AND with A present as the named regular blob. Normalize only that
    single transition. Keep every other contribution, both legal scopes,
    historical attestations, all corpus and all protocol inputs bound. No
    optimization or extra API work on ordinary reviews.
    """
    from validate_contribution import require
    if (not selected or selected[3] != "accepter" or
            "<!-- integration-prevue:" not in selected[0]["body"] or dependencies["external_sources"]):
        return None
    try:
        pair = reviewer_independence_pair(api, pr, selected, candidate_path, candidate_blob)
        if not pair:
            return None
        path, blob, raw = pair["path"], pair["blob"], pair["raw"]
        require(path != candidate_path and candidate_path not in tree and
                hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == blob,
                "Ajout indépendant non vérifiable.")
        if path in tree:
            require(ordinary(tree[path]) and tree[path]["sha"] == blob and (root / path).read_bytes() == raw,
                    "L’ajout intégré diffère de la pièce examinée.")
        accepted = {name for name, item in tree.items() if name.startswith("contributions/") and item["type"] != "tree"}
        local = {x.relative_to(root).as_posix() for x in (root / "contributions").rglob("*") if x.is_file()}
        require(accepted == local and all(ordinary(tree[n]) for n in accepted), "Contributions incomplètes.")
        unknown = dependencies["accepted_opaque_refs"]
        historical = reviewer_historical_sources(root, selected[0], tree, unknown)
        require(historical is not None and set(historical) == set(unknown), "Portées historiques manquantes.")
        index = _scope_index(root)
        def checked_scope(document, claim, external=()):
            require(isinstance(claim, list) and len(set(claim)) == len(claim), "Portée mal formée.")
            scope = set(claim)
            require(_explicit_units(document, index, allowed_external=external) <= scope <= index[-1],
                    "Portée revendiquée incomplète.")
            return scope
        proposed = _pair_json(raw)
        for doc, name in ((proposed, path), (data, candidate_path)):
            require(doc["mission"] in ("simplify", "red-team", "cross-check") and
                    name == f"contributions/{doc['mission']}/{doc['unit']}.json", "Identité de fiche différente.")
        a = checked_scope(proposed, pair["scope_a"])
        b = checked_scope(data, pair["scope_b"])
        require(a.isdisjoint(b), "Portées qui se recoupent.")
        for name, item in historical.items():
            scope = checked_scope(_pair_json((root / name).read_bytes()), item["scope"], unknown[name])
            require(scope.isdisjoint(a) or scope.isdisjoint(b), "Portée historique commune.")
        return {"pair": {k: v for k, v in pair.items() if k != "raw"}, "historical": historical}
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        # Optional evidence is never required for an otherwise valid exact
        # verdict. A lost projection changes the fingerprint, invalidating
        # transfer of a previously projected seal.
        return None


def proof_context(api, root, pr, path, data, assignment, issue, comments, reviewer, durable, external_sources=(), *, selected=None):
    from validate_contribution import require
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    tree = trusted_tree(api, base)
    candidate = full_diff(api, base, head, path)
    inputs = {p: entry(item) for p, item in tree.items() if p.startswith("corpus/") and item["type"] != "tree"}
    for name in REVIEW_INPUTS:
        require(ordinary(tree.get(name)), "Entrée de protocole absente ou non ordinaire.")
        inputs[name] = entry(tree[name])
    dependencies = legal_dependency_context(root, data, external_sources)
    for name in dependencies["paths"]:
        require(ordinary(tree.get(name)), "Contribution acceptée non ordinaire.")
        inputs[name] = entry(tree[name])
    prospective = prospective_context(api, root, pr, selected, path, candidate[2][2], data, tree, dependencies)
    if prospective:
        inputs.update({name: entry(item) for name, item in tree.items()
                       if name.startswith("contributions/") and item["type"] != "tree"})
        added = prospective["pair"]
        inputs[added["path"]] = ("blob", "100644", added["blob"])
    source, target, actor = pr["head"].get("repo") or {}, pr["base"].get("repo") or {}, pr.get("user") or {}
    require(all(type(value) is int and value > 0 for value in (source.get("id"), target.get("id"), actor.get("id"))),
            "Identité de PR non vérifiable.")
    require(issue.get("state") == "open" and type(issue.get("id")) is int and issue.get("updated_at"),
            "Ticket d’attribution non vérifiable.")
    return {"schema": 4 if prospective else 3, "candidate": candidate, "inputs": inputs,
            **({"prospective": prospective} if prospective else {}),
            "external_sources": dependencies["external_sources"],
            "accepted_opaque_refs": dependencies["accepted_opaque_refs"],
            "pr": {"number": pr["number"], "body": pr.get("body"), "created_at": pr["created_at"],
                   "actor": (actor["id"], actor["login"]), "source": (source["id"], source.get("full_name")),
                   "target": (target["id"], target.get("full_name")), "branch": pr["base"]["ref"]},
            "assignment": assignment_authority(assignment), "issue": issue,
            "history": history_snapshot(comments, reviewer), "durable_history": durable}


@dataclass(frozen=True)
class Authorization:
    head: str
    base: str
    comment: int
    fingerprint: str
    snapshot: dict

    @property
    def message(self):
        return PROOF_PREFIX + self.fingerprint


def status_history(api, head):
    # Withdrawals remain effective after any number of reruns or status writers.
    page = 1
    while True:
        endpoint = f"commits/{head}/statuses?per_page=100" + (f"&page={page}" if page > 1 else "")
        rows = api.request(endpoint)
        yield from rows
        if len(rows) < 100:
            return
        page += 1


def artifact_name(number, head, base, fingerprint, attempt=1):
    return f"legal-proof-{number}-{head}-{base}-{fingerprint}-attempt-{attempt}"


def sealed_artifact(api, pr, run, head, base, fingerprint):
    prefix = f"legal-proof-{pr['number']}-{head}-{base}-{fingerprint}-attempt-"
    artifacts, page = [], 1
    while True:
        response = api.request(f"actions/runs/{run['id']}/artifacts?per_page=100&page={page}")
        rows = response.get("artifacts")
        if not isinstance(rows, list) or type(response.get("total_count")) is not int:
            return False
        artifacts.extend(rows)
        if len(rows) < 100:
            if len(artifacts) != response["total_count"]:
                return False
            break
        page += 1
    target = pr["base"]["repo"]
    for item in artifacts:
        match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)", item.get("name", ""))
        if not match or int(match[1]) > run.get("run_attempt", 1):
            continue
        provenance = item.get("workflow_run") or {}
        if (item.get("expired") is False and type(item.get("id")) is int
                and item.get("size_in_bytes", 0) > 0 and provenance.get("id") == run["id"]
                and provenance.get("head_sha") == base and provenance.get("head_branch") == pr["base"]["ref"]
                and provenance.get("repository_id") == target["id"]
                and provenance.get("head_repository_id") == target["id"]):
            return True
    return False


def trusted_status(api, pr, head, base, *, context, fingerprint):
    from orchestrator_gate import bound_gate_run
    repository = pr["base"]["repo"]["full_name"]
    # A carried status on the same head is bound to the NEW base and replaces
    # the visible CHECK. The original immutable seal remains in status history.
    # Its digest and run-owned artifact, rather than recency, prove provenance.
    for row in status_history(api, head):
        if (row.get("context") != context or row.get("state") != "success"
                or row.get("description") != PROOF_PREFIX + fingerprint):
            continue
        actor = row.get("creator") or {}
        if (actor.get("type"), actor.get("login")) != ("Bot", "github-actions[bot]"):
            continue
        run = bound_gate_run(api, repository, pr["number"], head, base, pr["base"]["ref"], row.get("target_url"))
        if (run and run.get("status") == "completed" and run.get("conclusion") == "success"
                and sealed_artifact(api, pr, run, head, base, fingerprint)):
            return row
    return None


def withdrawn(api, pr, head, comment):
    """Tombstones use their actual trusted run base, independent of the old head."""
    from orchestrator_gate import bound_gate_run
    repository = pr["base"]["repo"]["full_name"]
    rows = status_history(api, head)
    for row in rows:
        if row.get("context") != f"orchestrateur/retrait-{pr['number']}":
            continue
        match = re.fullmatch(re.escape(WITHDRAWAL_PREFIX) + r"([1-9][0-9]*)", row.get("description", ""))
        base = re.search(r"#base-([a-f0-9]{40})$", row.get("target_url") or "")
        actor = row.get("creator") or {}
        if not match or not base or (actor.get("type"), actor.get("login")) != ("Bot", "github-actions[bot]"):
            return True
        run = bound_gate_run(api, repository, pr["number"], head, base[1], pr["base"]["ref"], row.get("target_url"))
        # A recorded withdrawal is conservative even while its own gate is still running.
        if not run or run.get("status") not in ("completed", "in_progress", "queued"):
            return True
        if int(match[1]) >= comment:
            return True
    return False


def resolve_authorization(api, root, pr, reviewer, path, data, assignment, issue, comments, cross_refs=()):
    from orchestrator_gate import CHECK
    from validate_contribution import require
    selected = selected_verdict(comments, reviewer, cross_refs)
    if not selected or selected[3] != "accepter":
        return None
    row, old_head, old_base, _ = selected
    require(type(row.get("id")) is int, "Verdict sans identifiant vérifiable.")
    if withdrawn(api, pr, old_head, row["id"]):
        return None
    durable = durable_history(api, pr, comments, reviewer, row)
    context = proof_context(api, root, pr, path, data, assignment, issue, comments, reviewer, durable,
                            reviewer_external_sources(row), selected=selected)
    authorization = Authorization(old_head, old_base, row["id"], digest(context), context)
    if (old_head, old_base) == (pr["head"]["sha"], pr["base"]["sha"]):
        return authorization
    # Durable deletion/edit metadata must match the source artifact. Identical
    # branch synchronization can therefore retain the verdict without relying
    # on asynchronous issue_comment notifications or coarse PR timestamps.
    require_ancestor(api, old_base, pr["base"]["sha"])
    require_ancestor(api, old_head, pr["head"]["sha"])
    require(full_diff(api, old_base, old_head, path) == context["candidate"], "La contribution favorable n’est plus identique.")
    row = trusted_status(api, pr, old_head, old_base, context=CHECK, fingerprint=authorization.fingerprint)
    if not row or row.get("state") != "success" or row.get("description") != authorization.message:
        return None
    return authorization


# Reviewer-side preparation only. Never called by the authorization or merge gate.
CORRECTION_DIGEST = re.compile(r"[0-9a-f]{64}")
CORRECTION_FILING = re.compile(r"contributions/(?:simplify|red-team|cross-check)/[^/]+\.json")
CORRECTION_CONTEXT = frozenset(("rules", "validator", "corpus_notes_and_references", "external_sources",
                     "accepted_dependencies", "assignment", "ticket", "review_history", "original_entry"))
CORRECTION_MAX_BYTES = 2 * 1024 * 1024  # larger documents still get ordinary substantive review


def _correction_require(condition, message):
    if not condition:
        raise ValueError(message)


def _correction_object(pairs):
    result = {}
    for key, value in pairs:
        _correction_require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _correction_constant(value):
    raise ValueError("non-JSON number")


def _correction_blob(payload):
    return hashlib.sha1(b"blob " + str(len(payload)).encode("ascii") + b"\0" + payload).hexdigest()


def _correction_literal_spans(text, wanted):
    """Locate requested JSON string values; offsets are in the original UTF-8-decoded text."""
    decoder = json.JSONDecoder(object_pairs_hook=_correction_object, parse_constant=_correction_constant)
    # Reject duplicates, invalid numbers, trailing data, and malformed JSON everywhere.
    obj = decoder.decode(text)
    _correction_require(isinstance(obj, dict), "not a filing object")
    result = {}
    ws = re.compile(r"[ \n\r\t]*")
    skip = lambda i: ws.match(text, i).end()

    def visit(i, path):
        i = skip(i)
        ch = text[i]
        if ch == "{":
            i = skip(i + 1)
            while text[i] != "}":
                key, i = decoder.raw_decode(text, i)
                i = skip(i)
                i = skip(visit(i + 1, path + (key,)))
                if text[i] == "}":
                    break
                i = skip(i + 1)
            return i + 1
        if ch == "[":
            i, index = skip(i + 1), 0
            while text[i] != "]":
                i = skip(visit(i, path + (index,)))
                index += 1
                if text[i] == "]":
                    break
                i = skip(i + 1)
            return i + 1
        _, end = decoder.raw_decode(text, i)
        if ch == '"' and path in wanted:
            result[path] = (i + 1, end - 1)
        return end

    visit(0, ())
    return result


def _correction_fragment(text):
    _correction_require(isinstance(text, str), "not a string fragment")
    decoded = json.loads('"' + text + '"')
    decoded.encode("utf-8", errors="strict")  # a cut between UTF-16 surrogate halves is invalid
    return decoded


def correction_scope(before, after, previous, zones, replacements, *, ancestry_verified):
    """Return a review plan, never an acceptance, status, publication or merge.

    before/after include raw UTF-8 blob bytes, verified GitHub metadata, context
    digests and COMPLETE candidate diff paths. previous identifies the actual
    applicable authorized corriger. zones are derived *only* from that request;
    replacements contain the exact new literal fragment reconstructed from the
    returned candidate. Missing or ambiguous evidence selects ordinary review.
    """
    try:
        for doc in (before, after):
            data = doc["data"]
            _correction_require(isinstance(data, bytes) and len(data) <= CORRECTION_MAX_BYTES, "raw filing unavailable")
            _correction_require(type(doc["repository_id"]) is int
                     and doc["repository_id"] > 0 and type(doc["pr"]) is int and doc["pr"] > 0,
                     "missing repository or PR")
            _correction_require(all(isinstance(doc[k], str) and SHA.fullmatch(doc[k]) for k in ("head", "base", "blob")),
                     "missing immutable pair")
            _correction_require(_correction_blob(data) == doc["blob"], "blob mismatch")
            _correction_require(CORRECTION_FILING.fullmatch(doc["path"]) and doc["full_diff_paths"] == [doc["path"]],
                     "incomplete or non-single filing diff")
            ctx = doc["context"]
            _correction_require(isinstance(ctx, dict) and set(ctx) == CORRECTION_CONTEXT
                     and all(isinstance(v, str) and CORRECTION_DIGEST.fullmatch(v) for v in ctx.values()),
                     "incomplete review context")
            _correction_require(type(doc["applicable_comment"]) is int and doc["applicable_comment"] > 0,
                     "applicable comment unavailable")
        _correction_require(ancestry_verified is True, "unproved ancestry")
        _correction_require(all(before[k] == after[k] for k in ("repository_id", "pr", "path", "context", "applicable_comment")),
                 "review inputs or decision have changed")
        _correction_require(previous["verdict"] == "corriger" and type(previous["comment"]) is int
                 and previous["comment"] == before["applicable_comment"]
                 and all(previous[k] == before[k] for k in ("head", "base", "blob")),
                 "previous request not bound to this filing")
        if before["blob"] == after["blob"]:
            return {"route": "no_returned_correction"}
        _correction_require(before["head"] != after["head"], "different blobs at the same immutable head")
        _correction_require(isinstance(zones, list) and 0 < len(zones) <= 256 and isinstance(replacements, dict),
                 "no bounded previous request")
        keys = [z["key"] for z in zones]
        _correction_require(all(isinstance(k, str) and k.strip() for k in keys) and len(set(keys)) == len(keys)
                 and set(replacements) <= set(keys), "ambiguous requests")
        old = before["data"].decode("utf-8")
        new = after["data"].decode("utf-8")
        paths = []
        for zone in zones:
            path = zone["path"]
            _correction_require(isinstance(path, list) and path and all((isinstance(p, str) and p)
                     or (type(p) is int and p >= 0) for p in path), "invalid JSON path")
            paths.append(tuple(path))
        leaves = _correction_literal_spans(old, set(paths))
        _correction_require(set(leaves) == set(paths), "previous passage is not a string value")
        spans = []
        for zone, path in zip(zones, paths):
            lo, hi = leaves[path]
            raw = old[lo:hi]
            at, quoted = zone["offset"], zone["excerpt"]
            _correction_require(type(at) is int and at >= 0 and isinstance(quoted, str) and quoted
                     and raw.startswith(quoted, at), "previous excerpt not located")
            for fragment in (raw[:at], quoted, raw[at + len(quoted):]):
                _correction_fragment(fragment)
            revised = replacements.get(zone["key"], quoted)
            _correction_fragment(revised)
            spans.append((lo + at, lo + at + len(quoted), revised))
        parts, cursor = [], 0
        for start, stop, replacement in sorted(spans):
            _correction_require(start >= cursor, "overlapping previous requests")
            parts.extend((old[cursor:start], replacement))
            cursor = stop
        parts.append(old[cursor:])
        _correction_require("".join(parts) == new, "change outside the cited passages or unmatched replacement")
        # Reconstructing a valid file exclusively with valid string fragments
        # preserves the JSON tree, including the exact bytes of all other lines.
        return {"route": "replay_requested_points", "requests": keys}
    except (ValueError, TypeError, KeyError, IndexError, RecursionError) as exc:
        return {"route": "ordinary_review", "reason": str(exc)}


def review_notes(stage, requested_ids, replays, observations, *, second_read_complete, model_clauses=()):
    """Organize model-reviewed findings for one public response and separate safety holds.

    Only the reviewer supplies legal classifications, source versions and replays.
    The packet is NOT a command, even when every list is empty.
    """
    try:
        _correction_require(stage in ("first", "return") and second_read_complete is True, "independent reread needed")
        _correction_require(isinstance(requested_ids, list) and all(isinstance(k, str) and k.strip() for k in requested_ids)
                 and len(requested_ids) == len(set(requested_ids)), "ambiguous previous requests")
        _correction_require((stage == "return") == bool(requested_ids), "previous requests not reconciled")
        _correction_require(isinstance(replays, dict) and set(replays) == set(requested_ids)
                 and all(v in ("satisfied", "unresolved", "uncertain") for v in replays.values()),
                 "a previous request has not been replayed")
        _correction_require(isinstance(observations, list), "missing observations")
        # The reviewer identifies and verifies binding models against the
        # frozen sources. A bare link or an act title cannot evidence a clause.
        _correction_require(isinstance(model_clauses, (tuple, list)), "invalid model evidence")
        for model in model_clauses:
            _correction_require(isinstance(model, dict) and all(isinstance(model.get(field), str)
                                and model[field].strip() for field in ("act_and_version", "citation",
                                "annex_and_article", "exact_clause", "effect_and_rank")),
                                "missing exact regulatory clause or source")
        blocking, held, explained, seen, advice = [], [], set(), set(), []
        for finding in observations:
            key, kind = finding["id"], finding["origin"]
            _correction_require(isinstance(key, str) and key.strip() and key not in seen, "duplicate finding")
            seen.add(key)
            if kind == "style":
                _correction_require(isinstance(finding["advice"], str) and finding["advice"].strip(), "empty advice")
                advice.append(key)
                continue
            _correction_require(all(isinstance(finding.get(field), str) and finding[field].strip()
                         for field in ("passage", "facts", "rule_and_version", "source_outcome",
                                       "candidate_outcome", "expected_change")), "incomplete material finding")
            if stage == "first":
                _correction_require(kind == "initial", "unknown origin in first review")
                blocking.append(key)
            elif kind == "requested":
                req = finding["request"]
                _correction_require(req in replays and replays[req] != "satisfied", "previous request already satisfied")
                explained.add(req)
                blocking.append(key)
            elif kind == "introduced":
                _correction_require(isinstance(finding.get("change_and_cause"), str) and finding["change_and_cause"].strip(),
                         "new material finding lacks a causal connection to the diff")
                blocking.append(key)
            else:
                _correction_require(kind == "preexisting", "unknown origin in follow-up")
                held.append(key)
        _correction_require(explained == {k for k, v in replays.items() if v != "satisfied"},
                 "a remaining previous request lacks its reason")
        return {"route": "reviewer_packet", "blocking": blocking, "safety_holds": held, "style": advice,
                "satisfied": [k for k in requested_ids if replays[k] == "satisfied"]}
    except (KeyError, TypeError, ValueError) as exc:
        return {"route": "complete_review_notes", "reason": str(exc)}

# An optional attestation in the reviewer's own verdict. This is a planned
# *addition*, not a way to ignore a changed existing dependency.
PAIR_MARKER = "<!-- integration-prevue:"
PAIR_FIELDS = frozenset({"pr", "head", "path", "blob", "candidate_blob", "scope_a", "scope_b",
                         "analysis_a", "analysis_b", "independence"})


def pair_declaration(body):
    """Read the single versioned stanza, never a declaration from the PR body."""
    from validate_contribution import PATH, load_json
    if not isinstance(body, str):
        return None
    body = body.replace("\r\n", "\n")
    if body.count(PAIR_MARKER) != 1:
        return None
    # Put the marker at the end of the verdict. A quotation, a fenced
    # example or a nested HTML comment is not an attestation.
    m = re.search(r"(?m)^<!-- integration-prevue:v1\n([^\n]+)\n-->(?:\n(?:<!-- (?:debut-revue:[0-9TZ:-]+|rectification-modele:[0-9]+) -->)?)*\s*\Z", body)
    if not m or len(m[1]) > 16384 or any(mark in m[1] for mark in ("<!--", "-->")):
        return None
    prefix = body[:m.start()]
    if ("\x60\x60\x60" in prefix or "~~~" in prefix or prefix.rfind("<!--") > prefix.rfind("-->")):
        return None
    try:
        item = load_json(m[1])
    except (ValueError, RecursionError):
        return None
    if (not isinstance(item, dict) or item.keys() != PAIR_FIELDS or type(item["pr"]) is not int
            or not 0 < item["pr"] < 2**53 or not isinstance(item["path"], str)
            or not PATH.fullmatch(item["path"])):
        return None
    if any(not isinstance(item[k], str) or not SHA.fullmatch(item[k])
           for k in ("head", "blob", "candidate_blob")):
        return None
    for name in ("scope_a", "scope_b"):
        units = item[name]
        if (not isinstance(units, list) or not 1 <= len(units) <= 200 or
                not all(isinstance(u, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", u) for u in units)
                or len(set(units)) != len(units)):
            return None
        item[name] = sorted(units)
    if not set(item["scope_a"]).isdisjoint(item["scope_b"]):
        return None
    for k in ("analysis_a", "analysis_b", "independence"):
        # Text bounds catch empty or truncated records. Only the authorized
        # reviewer can judge the legal reasons and the implicit scopes.
        if not isinstance(item[k], str) or not 40 <= len(item[k].strip()) <= 4000:
            return None
    return item


def pair_blob(api, expected):
    """Obtain and rehash immutable UTF-8 contribution bytes."""
    from orchestrator_gate import MAX_BYTES
    from validate_contribution import require
    raw = api.blob(expected).encode("utf-8")
    require(0 < len(raw) <= MAX_BYTES and
            hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == expected,
            "Fiche prospective non vérifiable.")
    return raw


def reviewer_independence_pair(api, pr, selected, candidate_path, candidate_blob):
    """Verify the Git facts of a reviewer's planned independent addition.

    The caller must pass the selected, unwithdrawn, authorized verdict and
    check durable history. This function alone grants nothing. Legal scope is
    checked by prospective_context. Only one intervening protected merge can
    match. On absent or unusable evidence use the ordinary proof algorithm.
    """
    if not selected or selected[3] != "accepter":
        return None
    item = pair_declaration(selected[0]["body"])
    if not item or item["candidate_blob"] != candidate_blob or item["pr"] == pr["number"] or item["path"] == candidate_path:
        return None
    old_base = selected[2]
    base, number, proposed = pr["base"]["sha"], item["pr"], item["head"]
    path, blob = item["path"], item["blob"]
    expected = (path, None, ("blob", "100644", blob))
    try:
        other = api.request(f"pulls/{number}")
        # PR endpoint bound to the target repository. A submitted or later
        # synchronized SHA must still represent precisely the original addition.
        if (other.get("number") != number or other.get("draft") is not False or
                other["base"]["repo"]["id"] != pr["base"]["repo"]["id"] or
                other["base"]["ref"] != pr["base"]["ref"] or pr["base"]["ref"] != "main"):
            return None
        if full_diff(api, old_base, proposed, path) != expected:
            return None
        current = other["head"]["sha"]
        if current != proposed:
            require_ancestor(api, proposed, current)
            if full_diff(api, old_base, current, path) != expected:
                return None
        if base == old_base:
            if other.get("state") != "open" or other.get("merged") is not False:
                return None
        else:
            # Never invent a synthetic revision in the ancestry chain. Only
            # the expected old base -> protected A merge is eligible.
            bot = other.get("merged_by") or {}
            if (other.get("state") != "closed" or other.get("merged") is not True
                    or other.get("merge_commit_sha") != base
                    or bot.get("type") != "Bot" or bot.get("login") != "github-actions[bot]"):
                return None
            commit = api.request(f"git/commits/{base}")
            if (commit["sha"] != base or [p["sha"] for p in commit["parents"]] != [old_base, current]
                    or full_diff(api, old_base, base, path) != expected):
                return None
        return {**item, "raw": pair_blob(api, blob)}
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        # GitHubRateLimit (RuntimeError) deliberately propagates.
        return None


def pair_preflight(api, root, proposals, pending, *, inventory_complete):
    """Read-only planning on verified data. 'pair' never licenses a publication.

    proposals are two draft comments (PR number and body) or, on the second
    check, the first authenticated verdict and the second draft. pending is
    the live list of legal acceptances currently on their way to a merge.
    """
    from orchestrator_gate import DECISION, base_tip, lease_number
    from validate_contribution import load_json
    if (inventory_complete is not True or not isinstance(pending, list) or len(pending) > 1
            or not isinstance(proposals, list) or len(proposals) != 2):
        return None
    try:
        links = [pair_declaration(p["body"]) for p in proposals]
        if not all(links) or links[0]["scope_a"] != links[1]["scope_b"] or links[1]["scope_a"] != links[0]["scope_b"]:
            return None
        base = base_tip(api, "main")
        tree = trusted_tree(api, base)
        plans, tickets = [], set()
        for pos, proposal in enumerate(proposals):
            number, body = proposal["pr"], proposal["body"]
            peer = links[1-pos]
            if (type(number) is not int or peer["pr"] != number or
                    links[pos]["candidate_blob"] != peer["blob"]):
                return None
            head, path, blob = peer["head"], peer["path"], peer["blob"]
            pr = api.request(f"pulls/{number}")
            if (pr["number"] != number or pr["state"] != "open" or pr["draft"] is not False
                    or pr["base"]["ref"] != "main" or pr["head"]["sha"] != head):
                return None
            pr = dict(pr, base=dict(pr["base"], sha=base))
            ticket = lease_number(pr["body"])
            if not ticket or ticket in tickets:
                return None
            tickets.add(ticket)
            command = DECISION.fullmatch(body.splitlines()[0])
            if not command or command.groups() != ("accepter", head, base):
                return None
            # Never represent the draft as a published or authenticated comment.
            plan = ({"body": body}, head, base, "accepter")
            data = load_json(pair_blob(api, blob))
            deps = legal_dependency_context(root, data, reviewer_external_sources(plan[0]))
            if not prospective_context(api, root, pr, plan, path, blob, data, tree, deps):
                return None
            plans.append(dict(pr=number, head=head, base=base))
        if pending and pending != plans[:1]:
            return None
        return {"pair": plans, "next": plans[len(pending)], "routing_only": True}
    except (ValueError, TypeError, AttributeError, KeyError, OSError, IndexError):
        return None


def pair_offline_preflight(root, packet):
    """Use read-only responses supplied by the authorized GitHub connector.

    This adapter makes no network requests. It cannot authenticate its packet.
    The reviewer supplies only independently read API responses and verified
    code from main, never input assembled by a contributor.
    """
    from orchestrator_gate import decode
    from validate_contribution import require

    class Missing(Exception):
        pass

    class Offline:
        def request(self, endpoint):
            if endpoint not in packet["responses"]:
                raise Missing(endpoint)
            return packet["responses"][endpoint]

        def blob(self, sha):
            return decode(self.request(f"git/blobs/{sha}"))

    try:
        api = Offline()
        base = api.request("git/ref/heads/main")["object"]["sha"]
        tree = trusted_tree(api, base)
        tracked = {p for p, row in tree.items()
                   if p.startswith(("contributions/", "corpus/")) and row["type"] != "tree"}
        found = {p.relative_to(root).as_posix() for directory in ("contributions", "corpus")
                 for p in (root / directory).rglob("*") if p.is_symlink() or p.is_file()}
        require(found == tracked, "Fichiers du corpus ou des contributions non réconciliés.")
        for path in tracked | REVIEW_INPUTS:
            f = root / path
            require(ordinary(tree.get(path)) and f.is_file() and not f.is_symlink(),
                    "Entrée de comparaison non ordinaire.")
            raw = f.read_bytes()
            hashed = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            require(hashed == tree[path]["sha"], "Version locale incompatible avec la base.")
        return pair_preflight(api, root, packet["proposals"], packet["pending"],
                              inventory_complete=packet["inventory_complete"]) or {"pair": None}
    except Missing as exc:
        return {"pair": None, "missing_read": exc.args[0]}
    except (ValueError, KeyError, TypeError, OSError):
        return {"pair": None}


PAIR_ARCHIVE_COMMIT = "51a07b566685ec5503eb98d702c7475544d3c4b8"
PAIR_ARCHIVE_BLOB = "c47cdcd17d08d0c55954eb4a9c3ba0f1e57a7325"


def prepare_pair_tree(out, live_tree, archive, overlay=None):
    """Materialize only data verified against the independently read main tree.

    The optional immutable bundle saves hundreds of reads in the hosted
    preparation environment. Never extract archive paths or executable files.
    Return missing paths without writing anything if the bundle is stale.
    The gate and worker always use their own trusted checkouts.
    """
    import io
    import tarfile

    def oid(raw):
        return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()

    if live_tree.get("truncated") is not False or not isinstance(live_tree.get("tree"), list):
        raise ValueError("tree incomplete")
    required = {}
    for row in live_tree["tree"]:
        path = row["path"]
        if not path.startswith(("corpus/", "contributions/")) or row["type"] == "tree":
            continue
        if (not ordinary(row) or path in required or not re.fullmatch(r"[a-zA-Z0-9_.\-/]+\.(json|md)", path)
                or any(x in ("", ".", "..") for x in path.split("/"))):
            raise ValueError("unexpected data entry")
        required[path] = row["sha"]
    if not {"corpus/units.json", "corpus/manifest.json"} <= required.keys():
        raise ValueError("missing corpus")
    data = {}
    if archive is not None:
        if oid(archive) != PAIR_ARCHIVE_BLOB:
            raise ValueError("unrecognized archive")
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r|xz") as src:
            for file in src:
                if file.name in required and file.isfile() and file.size <= 2**20:
                    raw = src.extractfile(file).read()
                    if oid(raw) == required[file.name]:
                        data[file.name] = raw
    for path, sha in required.items():
        if path not in data and sha in (overlay or {}):
            raw = overlay[sha]
            if oid(raw) != sha:
                raise ValueError("unexpected data blob")
            data[path] = raw
    missing = sorted(required.keys()-data.keys())
    if missing:
        return missing
    # Caller provides a private temp directory. Existing files and symlinks
    # cannot contribute stale data or redirect writes.
    out = Path(out)
    if out.is_symlink() or not out.is_dir() or any(out.iterdir()):
        raise ValueError("expected empty temporary directory")
    for path, raw in data.items():
        target = out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as f:
            f.write(raw)
    return []
