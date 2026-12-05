from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "codex-pr-review.py"

spec = importlib.util.spec_from_file_location("codex_pr_review", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def sample_doc(findings=None, correctness="patch is correct"):
    return {
        "review_completed": True,
        "findings": findings if findings is not None else [],
        "overall_correctness": correctness,
        "overall_explanation": "Looks good.",
        "overall_confidence_score": 0.9,
    }


def sample_finding(priority=1, title="[P1] Null dereference"):
    return {
        "title": title,
        "body": "Dereferences pointer without checking for NULL.",
        "confidence_score": 0.95,
        "priority": priority,
        "code_location": {
            "absolute_file_path": "/repo/src/main.c",
            "line_range": {"start": 10, "end": 12},
        },
    }


class TestCodexPrReview(unittest.TestCase):
    def test_validate_review_json_valid(self):
        self.assertIsNone(mod.validate_review_json(sample_doc()))
        self.assertIsNone(
            mod.validate_review_json(
                sample_doc([sample_finding(1, "[P1] Bug")], "patch is incorrect")
            )
        )

    def test_validate_review_json_rejects_contradictory_priority(self):
        doc = sample_doc([sample_finding(2, "[P1] Bug")], "patch is incorrect")
        err = mod.validate_review_json(doc)
        self.assertIsNotNone(err)
        self.assertIn("contradicts", err)

    def test_validate_review_json_rejects_incorrect_without_findings(self):
        err = mod.validate_review_json(sample_doc([], "patch is incorrect"))
        self.assertIsNotNone(err)
        self.assertIn("empty", err)

    def test_render_markdown_blocking_vs_advisory(self):
        md_ok, rc_ok = mod.render_markdown(
            repo="owner/repo",
            head_sha="abcdef1234567890",
            base_ref="main",
            merge_base="1234567890abcdef",
            event_name="pull_request",
            model="gpt-6.2-sol",
            effort="medium",
            data=sample_doc([sample_finding(2, "[P2] Minor cleanup")], "patch is correct"),
            error_msg=None,
            workspace="/repo",
            run_url="https://github.com/owner/repo/actions/runs/1",
        )
        self.assertEqual(rc_ok, 0)
        self.assertIn("Passed (1 non-blocking P2/P3)", md_ok)
        self.assertIn("`src/main.c:10`", md_ok)

        md_fail, rc_fail = mod.render_markdown(
            repo="owner/repo",
            head_sha="abcdef1234567890",
            base_ref="main",
            merge_base="1234567890abcdef",
            event_name="pull_request",
            model="gpt-6.2-sol",
            effort="medium",
            data=sample_doc([sample_finding(1, "[P1] Crash")], "patch is incorrect"),
            error_msg=None,
            workspace="/repo",
            run_url="",
        )
        self.assertEqual(rc_fail, 1)
        self.assertIn("Action Required (1 blocking P0/P1)", md_fail)

    def test_evaluate_timeout_error_takes_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            summary = pathlib.Path(td) / "summary.md"
            old_summary = os.environ.get("GITHUB_STEP_SUMMARY")
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
            try:
                ns = mod.argparse.Namespace(
                    review_json=str(pathlib.Path(td) / "missing.json"),
                    repo="",
                    pr="",
                    head_sha="abcdef1234567890",
                    base_ref="",
                    merge_base="",
                    model="gpt-6.2-sol",
                    effort="medium",
                    workspace=td,
                    sticky_marker="",
                    tree_dirty="false",
                    prep_failed="false",
                    codex_failed="true",
                    codex_timed_out="true",
                    timeout_minutes="10",
                )
                rc = mod.cmd_evaluate(ns)
                self.assertEqual(rc, 1)
                text = summary.read_text(encoding="utf-8")
                self.assertIn("Codex review timed out after 10 minute(s)", text)
            finally:
                if old_summary is None:
                    os.environ.pop("GITHUB_STEP_SUMMARY", None)
                else:
                    os.environ["GITHUB_STEP_SUMMARY"] = old_summary

    def test_resolve_sticky_marker(self):
        self.assertEqual(mod.resolve_sticky_marker("<!-- custom -->"), "<!-- custom -->")
        old = os.environ.pop("STICKY_MARKER", None)
        try:
            self.assertEqual(mod.resolve_sticky_marker(""), mod.DEFAULT_STICKY_MARKER)
        finally:
            if old is not None:
                os.environ["STICKY_MARKER"] = old

    def test_schema_file_is_valid_json(self):
        schema = json.loads((ROOT / "codex" / "review-schema.json").read_text(encoding="utf-8"))
        self.assertEqual(schema["type"], "object")
        self.assertIn("findings", schema["properties"])

    def test_guidelines_enforce_four_step_gate_and_reject_speculative_downgrades(self):
        text = (ROOT / "codex" / "review-guidelines.md").read_text(encoding="utf-8")
        self.assertIn("4-step self-check", text)
        self.assertIn("concrete, practical impact", text)
        self.assertIn("do **not** downgrade it to P2 or P3", text)
        self.assertNotIn("Continue until you've listed every qualifying in-scope finding", text)
        self.assertNotIn("edge-case hardening", text)

    def test_prepare_prompt_includes_four_step_gate_and_p0_p3_convergence(self):
        prev_body = (
            "<!-- codex-pr-review -->\n"
            "### ✅ Codex Review: Passed (1 non-blocking P2/P3) — `11111111`\n\n"
            "**Model**: `gpt-6.2-sol` (`thinking: medium`) · **Commit**: `11111111` · "
            "**Base**: `main` · **Merge-Base**: `22222222`\n"
        )
        with tempfile.TemporaryDirectory() as td:
            out_path = pathlib.Path(td) / "prompt.md"
            ns = mod.argparse.Namespace(
                guidelines=str(ROOT / "codex" / "review-guidelines.md"),
                extra_guidelines="",
                out=str(out_path),
                repo="owner/repo",
                pr="42",
                base_ref="main",
                merge_base="2222222222222222222222222222222222222222",
                workspace=td,
                sticky_marker="<!-- codex-pr-review -->",
            )

            def fake_gh_request(method, path, token, payload=None, **kwargs):
                self.assertEqual(method, "GET")
                self.assertEqual(path, "/repos/owner/repo/pulls/42")
                return {
                    "base": {"ref": "main"},
                    "head": {"ref": "feat"},
                    "title": "Demo PR",
                    "body": "Body",
                    "user": {"login": "dev"},
                    "author_association": "OWNER",
                }

            def fake_gh_paginate(path, token):
                if path.endswith("/issues/42/comments"):
                    return [
                        {
                            "id": 1,
                            "body": prev_body,
                            "user": {"login": "github-actions[bot]"},
                            "author_association": "NONE",
                        }
                    ]
                return []

            def fake_git_out(args, cwd):
                if args[:2] == ["rev-parse", "--verify"]:
                    target = args[2].split("^", 1)[0]
                    return target.ljust(40, "0")
                raise AssertionError(f"unexpected git args: {args}")

            with (
                mock.patch.object(mod, "gh_request", side_effect=fake_gh_request),
                mock.patch.object(mod, "gh_paginate", side_effect=fake_gh_paginate),
                mock.patch.object(mod, "git_out", side_effect=fake_git_out),
            ):
                rc = mod.cmd_prepare(ns)

            self.assertEqual(rc, 0)
            prompt = out_path.read_text(encoding="utf-8")
            self.assertIn("4-step Strict PR Scope Boundary & Pre-Reporting Gate", prompt)
            self.assertIn("Only flag NEW findings (across all severities, P0–P3)", prompt)
            self.assertIn("Do NOT invent new findings (P0–P3) on unchanged code", prompt)


if __name__ == "__main__":
    unittest.main()
