#!/usr/bin/env python3
"""Verify publication structure, manuscript metrics and the exact built artifacts."""

import argparse
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen


PATHS = ("index.html", "app.js", "style.css", "data/manifest.json", "data/units.json",
         "data/search.json", "data/metrics.json", "data/manuscrit.pdf")


class PageStructure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.ids = set()
        self.main = self.heading = self.title = self.application = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "main":
            self.main = True
        if tag == "h1" and "main" in self.tags:
            self.heading = True
        if tag == "script" and urlsplit(attrs.get("src", "")).path == "app.js":
            self.application = True
        if "main" in self.tags and attrs.get("id"):
            self.ids.add(attrs["id"])
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.tags.append(tag)

    def handle_endtag(self, tag):
        if tag in self.tags:
            del self.tags[len(self.tags) - 1 - self.tags[::-1].index(tag):]

    def handle_data(self, data):
        if "head" in self.tags and "title" in self.tags and data.strip():
            self.title = True


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(record, key, minimum=0):
    value = record.get(key)
    require(type(value) is int and value >= minimum, f"Mesure invalide : {key}")
    return value


def validate_provenance(metrics):
    commit = metrics.get("source_commit")
    require(isinstance(commit, str) and re.fullmatch(r"[a-f0-9]{40}", commit),
            "Révision de publication absente ou invalide")
    stamp = metrics.get("generated_at")
    require(isinstance(stamp, str) and stamp.endswith("Z"), "Date de publication absente ou invalide")
    try:
        generated = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Date de publication invalide") from error
    require(generated.utcoffset() == timezone.utc.utcoffset(generated), "Date de publication hors UTC")


def validate_artifacts(assets):
    page = PageStructure()
    page.feed(assets["index.html"].decode("utf-8"))
    require(page.main and page.heading and page.title and page.application,
            "Structure de la page ou application absente")
    require({"corpus", "progression", "manuscript"} <= page.ids,
            "Lecture du corpus ou suivi du manuscrit absent")
    manifest, units, search, metrics = (json.loads(assets[f"data/{name}.json"])
                                        for name in ("manifest", "units", "search", "metrics"))
    validate_provenance(metrics)
    count = integer(manifest, "article_count", 1)
    require(len(units) == integer(manifest, "unit_count", 1), "Nombre de lots discordant")
    require(len({unit["id"] for unit in units}) == len(units), "Lot en double")
    expected_index = [(unit["id"], article) for unit in units for article in unit["article_ids"]]
    require(len(expected_index) == count and len({article for _, article in expected_index}) == count,
            "Inventaire d’articles incomplet ou répété")
    require(len(search) == count and [(row[1], row[2]) for row in search] == expected_index,
            "Index de recherche discordant")
    require(integer(metrics, "source_articles", 1) == count, "Couverture du corpus discordante")
    require(metrics.get("source_date") == manifest.get("as_of") and manifest.get("as_of"),
            "Date du corpus discordante")
    covered = integer(metrics, "covered_articles")
    require(covered <= count, "Couverture supérieure au corpus")
    for key in ("baseline_pages", "manuscript_pages", "page_goal", "source_lines", "manuscript_lines"):
        integer(metrics, key, 1)
    require(type(metrics.get("lines_saved")) is int and
            metrics["lines_saved"] == metrics["source_lines"] - metrics["manuscript_lines"],
            "Gain de lignes discordant")
    for key in ("fixed_findings", "audited_units", "confirmed_findings", "source_findings",
                "draft_findings", "policy_questions"):
        integer(metrics, key)
    require(metrics["audited_units"] <= len(units), "Nombre de lots audités discordant")
    require(metrics["source_findings"] + metrics["draft_findings"] == metrics["confirmed_findings"] and
            metrics["policy_questions"] <= metrics["confirmed_findings"], "Constats discordants")
    full_scope = manifest.get("full_scope_verified") is True
    require(type(metrics.get("full_scope_verified")) is bool and metrics["full_scope_verified"] == full_scope,
            "Périmètre documentaire discordant")
    expected_goal = full_scope and covered == count and 0 < metrics["manuscript_pages"] <= metrics["page_goal"]
    require(type(metrics.get("goal_met")) is bool and metrics["goal_met"] == expected_goal,
            "Objectif du manuscrit discordant")
    require(metrics.get("manuscript_url") == "data/manuscrit.pdf", "Lien du manuscrit invalide")
    pdf = assets["data/manuscrit.pdf"]
    require(pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF"), "Manuscrit PDF incomplet")
    return metrics


def artifact_identity(content):
    return {"sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}


def create_proof(directory):
    assets = {path: (directory / path).read_bytes() for path in PATHS}
    metrics = validate_artifacts(assets)
    return {"schema": 1, "metrics": metrics,
            "files": {path: artifact_identity(content) for path, content in assets.items()}}


def fetch(url):
    request = Request(url, headers={"Cache-Control": "no-cache"})
    with urlopen(request, timeout=20) as response:
        return response.read()


def verify_url(url, proof, read=fetch):
    require(urlsplit(url).scheme == "https" and urlsplit(url).netloc, "URL de publication invalide")
    files = proof.get("files", {})
    expected = proof.get("metrics")
    require(proof.get("schema") == 1 and set(files) == set(PATHS) and isinstance(expected, dict),
            "Preuve de publication incomplète")
    validate_provenance(expected)
    query = "?" + urlencode({"revision": expected["source_commit"]})
    assets = {}
    for path in PATHS:
        identity = files[path]
        require(isinstance(identity, dict) and re.fullmatch(r"[a-f0-9]{64}", identity.get("sha256", ""))
                and type(identity.get("bytes")) is int and identity["bytes"] > 0,
                f"Preuve invalide : {path}")
        assets[path] = read(urljoin(url.rstrip("/") + "/", path) + query)
        require(artifact_identity(assets[path]) == identity, f"Publication différente du build : {path}")
    return validate_artifacts(assets)


def verify_edition_url(url, proof, read=fetch):
    """Check the separate public frontend's edition, without coupling its HTML to Pages."""
    parsed = urlsplit(url)
    require(parsed.scheme == "https" and parsed.netloc and not parsed.query and not parsed.fragment,
            "URL de publication invalide")
    files = proof.get("files", {})
    expected = proof.get("metrics")
    require(proof.get("schema") == 1 and set(files) == set(PATHS) and isinstance(expected, dict),
            "Preuve de publication incomplète")
    validate_provenance(expected)
    root = url.rstrip("/") + "/"
    query = "?" + urlencode({"revision": expected["source_commit"]})
    metrics = json.loads(read(urljoin(root, "data/metrics.json") + query))
    require(json.dumps(metrics, sort_keys=True) == json.dumps(expected, sort_keys=True),
            "Mesures du domaine public différentes du build")
    pdf = read(urljoin(root, "data/manuscrit.pdf") + query)
    require(artifact_identity(pdf) == files["data/manuscrit.pdf"],
            "Manuscrit du domaine public différent du build")
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--directory", type=Path, help="Créer la preuve du build local")
    mode.add_argument("--site-url", help="Vérifier la publication contre la preuve")
    mode.add_argument("--edition-url", help="Vérifier métriques et PDF sur le domaine public distinct")
    parser.add_argument("--proof", type=Path, required=True)
    args = parser.parse_args()
    if args.directory:
        args.proof.write_text(json.dumps(create_proof(args.directory), indent=2) + "\n")
        return
    proof = json.loads(args.proof.read_text())
    url = args.edition_url or args.site_url
    verifier = verify_edition_url if args.edition_url else verify_url
    for attempt in range(13):
        try:
            metrics = verifier(url, proof)
            print(f'{url} — {metrics["manuscript_pages"]} pages, '
                  f'{metrics["covered_articles"]}/{metrics["source_articles"]} articles réécrits; '
                  f'build {metrics["source_commit"]} vérifié, généré le {metrics["generated_at"]}.')
            return
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            if attempt == 12:
                raise
            time.sleep(5)


if __name__ == "__main__":
    main()
