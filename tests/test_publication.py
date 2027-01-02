import copy
import json
import subprocess
import sys
import textwrap
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from verify_publication import PATHS, create_proof, validate_artifacts, verify_edition_url, verify_url


class PublicationRevisionTest(unittest.TestCase):
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pages.yml").read_text(encoding="utf-8")

    def guard(self, tip, revision="a" * 40, status=0):
        # Run the actual shell guard, substituting only the GitHub CLI.
        block = self.workflow.split("      - &check_tip\n", 1)[1].split("\n      - ", 1)[0]
        script = textwrap.dedent(block.split("        run: |\n", 1)[1])
        fake = """gh() {
            [[ "$*" == "api repos/example/repo/git/ref/heads/main --jq .object.sha" ]] || return 2
            printf '%s\\n' "$TIP"
            return "$STATUS"
        }
        """
        with tempfile.TemporaryDirectory() as work:
            output = Path(work) / "output"
            output.touch()
            result = subprocess.run(["bash", "-c", fake + script], capture_output=True, text=True,
                                    env={"GITHUB_REPOSITORY": "example/repo", "GITHUB_SHA": revision,
                                         "TIP": tip, "STATUS": str(status), "GITHUB_OUTPUT": str(output)})
            return result.returncode, output.read_text()

    def test_current_then_superseded_during_build(self):
        self.assertEqual(self.guard("a" * 40), (0, "current=true\n"))
        self.assertEqual(self.guard("b" * 40), (0, "current=false\n"))

    def test_delayed_dispatch_cannot_republish_older_edition(self):
        self.assertEqual(self.guard("96ed54baf8a445ade9bcd6fb3e112daf991f7e85",
                                    "9f7ececaa9bd8415114c6842ed33b35901e44a66"), (0, "current=false\n"))

    def test_failure_or_bad_sha_cannot_authorize_deployment(self):
        for tip, revision, status in [("", "a"*40, 0), ("a"*40, "a"*40, 1),
                                      ("a"*39, "a"*40, 0), ("a"*40, "main", 0),
                                      ("a"*40 + "\ncurrent=true", "a"*40, 0)]:
            with self.subTest(tip=tip, revision=revision, status=status):
                code, fields = self.guard(tip, revision, status)
                self.assertNotEqual(code, 0)
                self.assertEqual(fields, "")

    def test_both_jobs_gate_all_publication_steps(self):
        build, publish = self.workflow.split("\n  publish:\n")
        self.assertIn("group: publication-pages\n", build)
        self.assertIn("queue: max\n", build)
        self.assertIn("cancel-in-progress: false", build)
        self.assertIn("if: github.ref == 'refs/heads/main'", build)
        self.assertIn("current: ${{ steps.tip.outputs.current }}", build)
        self.assertIn("if: needs.build.outputs.current == 'true'", publish)
        guard = "if: steps.tip.outputs.current == 'true'"
        for step in build.split("\n      - &check_tip\n")[1].split("\n      - ")[1:]:
            self.assertTrue(step.startswith(guard))
        self.assertLess(publish.index("actions/download-artifact"), publish.index("- *check_tip"))
        after = publish.split("- *check_tip")[1]
        for marker in ("actions/deploy-pages", "--site-url", "--edition-url"):
            self.assertIn(marker, after)
        for step in after.split("\n      - ")[1:]:
            self.assertIn(guard, step)


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.assets = {path: b"asset" for path in PATHS}
        self.assets["index.html"] = b'''<!doctype html><html lang="fr"><head><title>New name</title>
            <script src="app.js" defer></script></head><body><main><h1>New headline</h1>
            <section id="progression"></section><section id="corpus"><a id="manuscript"></a>
            </section></main></body></html>'''
        self.assets["data/manuscrit.pdf"] = b"%PDF-1.4\nfixture\n%%EOF\n"
        self.set_json("manifest", {"article_count": 2, "unit_count": 1, "as_of": "2026-12-03",
                                   "full_scope_verified": False})
        self.set_json("units", [{"id": "lot", "article_ids": ["a", "b"]}])
        self.set_json("search", [["L1", "lot", "a"], ["L2", "lot", "b"]])
        self.metrics = {"source_articles": 2, "covered_articles": 1, "source_date": "2026-12-03",
                        "baseline_pages": 100, "manuscript_pages": 99, "page_goal": 1000,
                        "source_lines": 2000, "manuscript_lines": 1990, "lines_saved": 10,
                        "fixed_findings": 0, "audited_units": 1, "confirmed_findings": 2,
                        "source_findings": 1, "draft_findings": 1, "policy_questions": 0,
                        "full_scope_verified": False, "goal_met": False,
                        "manuscript_url": "data/manuscrit.pdf", "source_commit": "a" * 40,
                        "generated_at": "2026-12-05T20:11:10Z"}
        self.set_json("metrics", self.metrics)

    def set_json(self, name, value):
        self.assets[f"data/{name}.json"] = json.dumps(value).encode()

    def proof(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path, content in self.assets.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(content)
            return create_proof(root)

    def test_branding_is_independent_of_structure_and_exact_publication(self):
        proof = self.proof()
        urls = []
        def read(url):
            urls.append(url)
            self.assertEqual(parse_qs(urlsplit(url).query), {"revision": [self.metrics["source_commit"]]})
            return self.assets[urlsplit(url).path.removeprefix("/project/")]
        self.assertEqual(verify_url("https://example.test/project", proof, read), self.metrics)
        self.assertEqual(len(urls), len(PATHS))
        self.assertTrue(all(url.startswith("https://example.test/project/") for url in urls))

    def test_missing_structure_and_incomplete_pdf_fail(self):
        valid = copy.deepcopy(self.assets)
        for before, after in [(b"<main>", b"<div>"), (b"<h1>", b"<p>"),
                              (b'id="corpus"', b'id="other"'), (b'src="app.js"', b'src="other.js"'),
                              (b"New name", b"")]:
            with self.subTest(before=before):
                self.assets = copy.deepcopy(valid)
                self.assets["index.html"] = self.assets["index.html"].replace(before, after)
                with self.assertRaises(ValueError):
                    validate_artifacts(self.assets)
        self.assets = valid
        self.assets["data/manuscrit.pdf"] = b"%PDF-1.4\ntruncated"
        with self.assertRaises(ValueError):
            validate_artifacts(self.assets)

    def test_metric_semantics_and_inventory(self):
        for key, value in [("covered_articles", 3), ("source_articles", 3), ("baseline_pages", 0),
                           ("manuscript_pages", True), ("source_date", "2026-12-02"),
                           ("lines_saved", 11), ("goal_met", True), ("full_scope_verified", True),
                           ("source_findings", 3), ("audited_units", 2),
                           ("manuscript_url", "https://elsewhere.test/document.pdf")]:
            with self.subTest(key=key):
                self.set_json("metrics", dict(self.metrics, **{key: value}))
                with self.assertRaises(ValueError):
                    validate_artifacts(self.assets)
        self.set_json("metrics", self.metrics)
        for index in [[["L1", "lot", "a"], ["L2", "lot", "a"]], [["L1", "lot", "a"]]]:
            self.set_json("search", index)
            with self.assertRaises(ValueError):
                validate_artifacts(self.assets)

    def test_goal_requires_complete_verified_corpus_and_page_boundary(self):
        self.set_json("manifest", {"article_count": 2, "unit_count": 1, "as_of": "2026-12-03",
                                   "full_scope_verified": True})
        for pages, expected in [(1000, True), (1001, False)]:
            self.set_json("metrics", dict(self.metrics, full_scope_verified=True, covered_articles=2,
                                          manuscript_pages=pages, goal_met=expected))
            self.assertEqual(validate_artifacts(self.assets)["goal_met"], expected)

    def test_stale_metrics_or_changed_pdf_cannot_pass_build_identity(self):
        proof = self.proof()
        for changed in ("data/metrics.json", "data/manuscrit.pdf", "index.html", "app.js"):
            with self.subTest(changed=changed):
                def read(url):
                    path = urlsplit(url).path.lstrip("/")
                    return self.assets[path] + (b" " if path == changed else b"")
                with self.assertRaisesRegex(ValueError, "différente du build"):
                    verify_url("https://example.test/", proof, read)
        proof["files"].pop("data/manuscrit.pdf")
        with self.assertRaisesRegex(ValueError, "incomplète"):
            verify_url("https://example.test/", proof, lambda _: b"")

    def test_public_frontend_checks_semantic_metrics_and_exact_pdf_only(self):
        proof = self.proof()
        urls = []
        def read(url):
            urls.append(url)
            parsed = urlsplit(url)
            self.assertEqual(parse_qs(parsed.query), {"revision": [self.metrics["source_commit"]]})
            if parsed.path == "/data/metrics.json":
                # A JSON proxy is allowed to change whitespace and key order.
                return json.dumps(self.metrics, indent=4, sort_keys=True).encode()
            return self.assets[parsed.path.lstrip("/")]
        self.assertEqual(verify_edition_url("https://public.test/", proof, read), self.metrics)
        self.assertEqual(len(urls), 2)

    def test_public_frontend_rejects_stale_origin_even_when_pages_build_is_valid(self):
        proof = self.proof()
        for field, value in [("covered_articles", 0), ("covered_articles", True), ("source_commit", "b" * 40),
                             ("generated_at", "2026-12-05T19:15:24Z")]:
            with self.subTest(field=field):
                def read(url):
                    return json.dumps(dict(self.metrics, **{field: value})).encode()
                with self.assertRaisesRegex(ValueError, "Mesures du domaine public"):
                    verify_edition_url("https://public.test/", proof, read)
        def changed_pdf(url):
            path = urlsplit(url).path.lstrip("/")
            return self.assets[path] + (b"changed" if path.endswith(".pdf") else b"")
        with self.assertRaisesRegex(ValueError, "Manuscrit du domaine public"):
            verify_edition_url("https://public.test/", proof, changed_pdf)

    def test_publication_requires_traceable_commit_and_generation_time(self):
        for field, value in [("source_commit", None), ("source_commit", "main"),
                             ("generated_at", None), ("generated_at", "2026-02-30T00:00:00Z"),
                             ("generated_at", "2026-12-05T20:11:10")]:
            with self.subTest(field=field):
                self.set_json("metrics", dict(self.metrics, **{field: value}))
                with self.assertRaises(ValueError):
                    validate_artifacts(self.assets)


if __name__ == "__main__":
    unittest.main()
