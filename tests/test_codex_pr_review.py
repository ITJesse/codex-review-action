from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "codex-pr-review.py"

spec = importlib.util.spec_from_file_location("codex_pr_review", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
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

            def fake_git_raw_diff(merge_base, cwd):
                return (
                    b":100644 100644 "
                    + b"a" * 40
                    + b" "
                    + b"b" * 40
                    + b" M\x00src/app.py\x00"
                )

            with (
                mock.patch.object(mod, "gh_request", side_effect=fake_gh_request),
                mock.patch.object(mod, "gh_paginate", side_effect=fake_gh_paginate),
                mock.patch.object(mod, "git_out", side_effect=fake_git_out),
                mock.patch.object(mod, "git_raw_diff", side_effect=fake_git_raw_diff),
            ):
                rc = mod.cmd_prepare(ns)

            self.assertEqual(rc, 0)
            prompt = out_path.read_text(encoding="utf-8")
            self.assertIn("4-step Strict PR Scope Boundary & Pre-Reporting Gate", prompt)
            self.assertIn("Only flag NEW findings (across all severities, P0–P3)", prompt)
            self.assertIn("Do NOT invent new findings (P0–P3) on unchanged code", prompt)
            self.assertNotIn("Submodule Pointer Changes", prompt)

    def test_guidelines_cover_uninitialized_gitlink_boundary(self):
        text = (ROOT / "codex" / "review-guidelines.md").read_text(encoding="utf-8")
        self.assertIn("uninitialized `160000`", text)
        self.assertIn("Never set `overall_correctness` to `\"patch is incorrect\"` with an empty `findings` list", text)

    def _git(self, cwd: pathlib.Path, *args: str) -> str:
        env = dict(os.environ)
        env.update(
            {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, env=env).strip()

    def _init_parent_and_submodule(self, root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, str, str, str]:
        """Create a parent repo with a gitlink submodule, returning (parent, sub_src, base_commit, sub_c1, sub_c2)."""
        sub_src = root / "sub-src"
        sub_src.mkdir()
        self._git(sub_src, "init")
        (sub_src / "core.c").write_text("int v = 1;\n", encoding="utf-8")
        self._git(sub_src, "add", "core.c")
        self._git(sub_src, "commit", "-m", "core v1")
        sub_c1 = self._git(sub_src, "rev-parse", "HEAD")

        (sub_src / "core.c").write_text("int v = 2;\n", encoding="utf-8")
        self._git(sub_src, "add", "core.c")
        self._git(sub_src, "commit", "-m", "core v2")
        sub_c2 = self._git(sub_src, "rev-parse", "HEAD")

        parent = root / "parent"
        parent.mkdir()
        self._git(parent, "init")
        (parent / "README.md").write_text("hello\n", encoding="utf-8")
        (parent / ".gitmodules").write_text(
            f'[submodule "vish-core"]\n\tpath = vish-core\n\turl = {sub_src}\n',
            encoding="utf-8",
        )
        (parent / "vish-core").mkdir()
        self._git(parent, "add", "README.md", ".gitmodules")
        self._git(parent, "update-index", "--add", "--cacheinfo", f"160000,{sub_c1},vish-core")
        self._git(parent, "commit", "-m", "initial")
        base_commit = self._git(parent, "rev-parse", "HEAD")
        return parent, sub_src, base_commit, sub_c1, sub_c2

    def test_pure_uninitialized_gitlink_bump_skips_codex_and_evaluates_pass(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            parent, _, base_commit, sub_c1, sub_c2 = self._init_parent_and_submodule(root)

            # Bump only vish-core gitlink; directory stays empty (uninitialized).
            self._git(parent, "update-index", "--cacheinfo", f"160000,{sub_c2},vish-core")
            self._git(parent, "commit", "-m", "bump vish-core")
            head_sha = self._git(parent, "rev-parse", "HEAD")

            out_prompt = root / "prompt.md"
            skip_json = root / "skip.json"
            ns_prep = mod.argparse.Namespace(
                guidelines=str(ROOT / "codex" / "review-guidelines.md"),
                extra_guidelines="",
                out=str(out_prompt),
                repo="owner/repo",
                pr="115",
                base_ref="master",
                merge_base=base_commit,
                workspace=str(parent),
                sticky_marker="<!-- vish-codex-review -->",
                skip_submodule_only="true",
                skip_out=str(skip_json),
            )
            with (
                mock.patch.object(mod, "gh_request", side_effect=AssertionError("should not call GitHub API on skip")),
                mock.patch.object(mod, "gh_paginate", side_effect=AssertionError("should not paginate on skip")),
            ):
                rc = mod.cmd_prepare(ns_prep)

            self.assertEqual(rc, 0)
            self.assertFalse(out_prompt.exists())
            self.assertTrue(skip_json.is_file())
            skip_doc = json.loads(skip_json.read_text(encoding="utf-8"))
            self.assertIsNone(mod.validate_skip_json(skip_doc))
            self.assertEqual(skip_doc["gitlinks"], [{"path": "vish-core", "old_sha": sub_c1, "new_sha": sub_c2}])

            summary = root / "summary.md"
            old_summary = os.environ.get("GITHUB_STEP_SUMMARY")
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
            try:
                ns_eval = mod.argparse.Namespace(
                    review_json=str(root / "missing-review.json"),
                    review_skipped="true",
                    skip_json=str(skip_json),
                    repo="",
                    pr="",
                    head_sha=head_sha,
                    base_ref="master",
                    merge_base=base_commit,
                    model="gpt-6.2-sol",
                    effort="medium",
                    workspace=str(parent),
                    sticky_marker="<!-- vish-codex-review -->",
                    tree_dirty="false",
                    prep_failed="false",
                    codex_failed="false",
                    codex_timed_out="false",
                    timeout_minutes="10",
                )
                rc_eval = mod.cmd_evaluate(ns_eval)
                self.assertEqual(rc_eval, 0)
                text = summary.read_text(encoding="utf-8")
                self.assertIn("Codex Review: Skipped (submodule pointer update only)", text)
                self.assertIn(f"`vish-core`: `{sub_c1[:8]}` → `{sub_c2[:8]}`", text)
                self.assertNotIn("**Model**:", text)
            finally:
                if old_summary is None:
                    os.environ.pop("GITHUB_STEP_SUMMARY", None)
                else:
                    os.environ["GITHUB_STEP_SUMMARY"] = old_summary

    def test_pure_uninitialized_gitlink_bump_when_skip_disabled_injects_boundary_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            parent, _, base_commit, sub_c1, sub_c2 = self._init_parent_and_submodule(root)
            self._git(parent, "update-index", "--cacheinfo", f"160000,{sub_c2},vish-core")
            self._git(parent, "commit", "-m", "bump vish-core")

            out_prompt = root / "prompt.md"
            skip_json = root / "skip.json"
            ns_prep = mod.argparse.Namespace(
                guidelines=str(ROOT / "codex" / "review-guidelines.md"),
                extra_guidelines="",
                out=str(out_prompt),
                repo="owner/repo",
                pr="115",
                base_ref="master",
                merge_base=base_commit,
                workspace=str(parent),
                sticky_marker="<!-- vish-codex-review -->",
                skip_submodule_only="false",
                skip_out=str(skip_json),
            )
            fake_pr = {
                "base": {"ref": "master"},
                "head": {"ref": "bump"},
                "title": "Bump vish-core",
                "body": "Updates vish-core pointer.",
                "user": {"login": "dev"},
                "author_association": "OWNER",
            }
            with (
                mock.patch.object(mod, "gh_request", return_value=fake_pr),
                mock.patch.object(mod, "gh_paginate", return_value=[]),
            ):
                rc = mod.cmd_prepare(ns_prep)

            self.assertEqual(rc, 0)
            self.assertFalse(skip_json.exists())
            prompt = out_prompt.read_text(encoding="utf-8")
            self.assertIn("## Submodule Pointer Changes (Offline / Uninitialized Checkout)", prompt)
            self.assertIn("0 parent-repository files changed", prompt)
            self.assertIn(f"`vish-core` (`M`): `{sub_c1[:8]}` -> `{sub_c2[:8]}`", prompt)
            self.assertIn("Do NOT attempt network commands", prompt)
            self.assertIn('never return `"patch is incorrect"` with empty `findings`', prompt)

    def test_mixed_gitlink_and_parent_file_pr_runs_codex_with_submodule_context(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            parent, _, base_commit, sub_c1, sub_c2 = self._init_parent_and_submodule(root)
            self._git(parent, "update-index", "--cacheinfo", f"160000,{sub_c2},vish-core")
            (parent / "README.md").write_text("hello world\n", encoding="utf-8")
            self._git(parent, "add", "README.md")
            self._git(parent, "commit", "-m", "bump vish-core and update README")

            out_prompt = root / "prompt.md"
            skip_json = root / "skip.json"
            ns_prep = mod.argparse.Namespace(
                guidelines=str(ROOT / "codex" / "review-guidelines.md"),
                extra_guidelines="",
                out=str(out_prompt),
                repo="owner/repo",
                pr="114",
                base_ref="master",
                merge_base=base_commit,
                workspace=str(parent),
                sticky_marker="<!-- vish-codex-review -->",
                skip_submodule_only="true",
                skip_out=str(skip_json),
            )
            fake_pr = {
                "base": {"ref": "master"},
                "head": {"ref": "mixed"},
                "title": "Mixed PR",
                "body": "",
                "user": {"login": "dev"},
                "author_association": "OWNER",
            }
            with (
                mock.patch.object(mod, "gh_request", return_value=fake_pr),
                mock.patch.object(mod, "gh_paginate", return_value=[]),
            ):
                rc = mod.cmd_prepare(ns_prep)

            self.assertEqual(rc, 0)
            self.assertFalse(skip_json.exists())
            prompt = out_prompt.read_text(encoding="utf-8")
            self.assertIn("## Submodule Pointer Changes (Offline / Uninitialized Checkout)", prompt)
            self.assertIn("1 parent-repository file(s)", prompt)
            self.assertIn(f"`vish-core` (`M`): `{sub_c1[:8]}` -> `{sub_c2[:8]}`", prompt)
            self.assertIn("do NOT fabricate undefined-symbol", prompt)

    def test_structural_gitlink_changes_and_initialized_submodules_do_not_skip(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            parent, sub_src, base_commit, sub_c1, sub_c2 = self._init_parent_and_submodule(root)

            # 1. Full local submodule checkout: must NOT skip and must NOT mark incomplete.
            shutil.rmtree(parent / "vish-core")
            self._git(root, "clone", str(sub_src), str(parent / "vish-core"))
            self._git(parent, "update-index", "--cacheinfo", f"160000,{sub_c2},vish-core")
            self._git(parent, "commit", "-m", "bump with full checkout")
            summary_full = mod.inspect_diff_gitlinks(str(parent), base_commit)
            self.assertFalse(summary_full.is_uninitialized_submodule_update_only)
            self.assertEqual(summary_full.incomplete_gitlinks, [])
            self.assertEqual(summary_full.gitlinks[0].checkout_state, "full")

            # 2. Shallow/partial local checkout (only new commit present): must NOT skip.
            shutil.rmtree(parent / "vish-core")
            self._git(root, "clone", "--depth=1", f"file://{sub_src}", str(parent / "vish-core"))
            summary_partial = mod.inspect_diff_gitlinks(str(parent), base_commit)
            self.assertFalse(summary_partial.is_uninitialized_submodule_update_only)
            self.assertEqual(summary_partial.gitlinks[0].checkout_state, "partial")

            # 3. Reset to base and delete gitlink (status D): must NOT skip.
            shutil.rmtree(parent / "vish-core")
            self._git(parent, "reset", "--hard", base_commit)
            self._git(parent, "update-index", "--force-remove", "vish-core")
            self._git(parent, "commit", "-m", "remove submodule gitlink")
            summary_del = mod.inspect_diff_gitlinks(str(parent), base_commit)
            self.assertFalse(summary_del.is_uninitialized_submodule_update_only)
            self.assertEqual(summary_del.gitlinks[0].status, "D")

            # 4. Reset to base and add a new gitlink (status A): must NOT skip.
            self._git(parent, "reset", "--hard", base_commit)
            self._git(parent, "update-index", "--add", "--cacheinfo", f"160000,{sub_c2},other-sub")
            self._git(parent, "commit", "-m", "add new gitlink")
            summary_add = mod.inspect_diff_gitlinks(str(parent), base_commit)
            self.assertFalse(summary_add.is_uninitialized_submodule_update_only)
            self.assertEqual(summary_add.gitlinks[0].status, "A")

            # 5. Reset to base and change .gitmodules alongside gitlink bump: must NOT skip.
            self._git(parent, "reset", "--hard", base_commit)
            self._git(parent, "update-index", "--cacheinfo", f"160000,{sub_c2},vish-core")
            (parent / ".gitmodules").write_text(
                f'[submodule "vish-core"]\n\tpath = vish-core\n\turl = {sub_src}\n\tbranch = main\n',
                encoding="utf-8",
            )
            self._git(parent, "add", ".gitmodules")
            self._git(parent, "commit", "-m", "bump gitlink and edit .gitmodules")
            summary_gm = mod.inspect_diff_gitlinks(str(parent), base_commit)
            self.assertFalse(summary_gm.is_uninitialized_submodule_update_only)
            self.assertEqual(summary_gm.parent_file_count, 1)

            # 6. Type change (160000 -> 100644): must NOT skip and counts as parent file change.
            self._git(parent, "reset", "--hard", base_commit)
            shutil.rmtree(parent / "vish-core", ignore_errors=True)
            (parent / "vish-core").write_text("replaced by file\n", encoding="utf-8")
            self._git(parent, "add", "vish-core")
            self._git(parent, "commit", "-m", "replace gitlink with file")
            summary_tc = mod.inspect_diff_gitlinks(str(parent), base_commit)
            self.assertFalse(summary_tc.is_uninitialized_submodule_update_only)
            self.assertEqual(summary_tc.parent_file_count, 1)

            # 7. Empty diff: must NOT skip.
            self._git(parent, "reset", "--hard", base_commit)
            summary_empty = mod.inspect_diff_gitlinks(str(parent), base_commit)
            self.assertFalse(summary_empty.is_uninitialized_submodule_update_only)
            self.assertEqual(summary_empty.total_entries, 0)

    def test_skipped_sticky_comment_does_not_trigger_followup_convergence_mode(self):
        prev_skipped = (
            "<!-- codex-pr-review -->\n"
            "### ✅ Codex Review: Skipped (submodule pointer update only) — `11111111`\n\n"
            "**Commit**: `11111111` · **Base**: `main` · **Merge-Base**: `22222222`\n"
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
                skip_submodule_only="true",
                skip_out="",
            )
            fake_pr = {
                "base": {"ref": "main"},
                "head": {"ref": "feat"},
                "title": "PR",
                "body": "",
                "user": {"login": "dev"},
                "author_association": "OWNER",
            }
            with (
                mock.patch.object(mod, "gh_request", return_value=fake_pr),
                mock.patch.object(
                    mod,
                    "gh_paginate",
                    side_effect=lambda path, tok: (
                        [
                            {
                                "id": 1,
                                "body": prev_skipped,
                                "user": {"login": "github-actions[bot]"},
                                "author_association": "NONE",
                            }
                        ]
                        if path.endswith("/issues/42/comments")
                        else []
                    ),
                ),
                mock.patch.object(mod, "git_out", return_value="2" * 40),
                mock.patch.object(
                    mod,
                    "git_raw_diff",
                    return_value=b":100644 100644 " + b"a" * 40 + b" " + b"b" * 40 + b" M\x00src/a.c\x00",
                ),
            ):
                rc = mod.cmd_prepare(ns)

            self.assertEqual(rc, 0)
            prompt = out_path.read_text(encoding="utf-8")
            self.assertNotIn("Previous Codex Review (Follow-up Convergence Mode)", prompt)

    def test_evaluate_preserves_fail_closed_for_review_completed_false_and_bad_skip(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            review_file = root / "review.json"
            review_file.write_text(
                json.dumps(
                    {
                        "review_completed": False,
                        "findings": [],
                        "overall_correctness": "patch is correct",
                        "overall_explanation": "git diff failed",
                        "overall_confidence_score": 0.1,
                    }
                ),
                encoding="utf-8",
            )
            summary = root / "summary.md"
            old_summary = os.environ.get("GITHUB_STEP_SUMMARY")
            os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
            try:
                ns_normal = mod.argparse.Namespace(
                    review_json=str(review_file),
                    review_skipped="false",
                    skip_json="",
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
                    codex_failed="false",
                    codex_timed_out="false",
                    timeout_minutes="10",
                )
                self.assertEqual(mod.cmd_evaluate(ns_normal), 1)
                self.assertIn("Codex reported review_completed=false", summary.read_text(encoding="utf-8"))

                # Missing skip metadata when review_skipped=true must fail closed.
                ns_bad_skip = mod.argparse.Namespace(
                    review_json=str(root / "missing.json"),
                    review_skipped="true",
                    skip_json=str(root / "missing-skip.json"),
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
                    codex_failed="false",
                    codex_timed_out="false",
                    timeout_minutes="10",
                )
                self.assertEqual(mod.cmd_evaluate(ns_bad_skip), 1)
                self.assertIn("Skip metadata file", summary.read_text(encoding="utf-8"))

                # Dirty working tree even on skipped run must fail closed.
                good_skip = root / "good-skip.json"
                good_skip.write_text(
                    json.dumps(
                        {
                            "reason": "submodule_only",
                            "gitlinks": [{"path": "vish-core", "old_sha": "1" * 40, "new_sha": "2" * 40}],
                        }
                    ),
                    encoding="utf-8",
                )
                ns_dirty_skip = mod.argparse.Namespace(**{**vars(ns_bad_skip), "skip_json": str(good_skip), "tree_dirty": "true"})
                self.assertEqual(mod.cmd_evaluate(ns_dirty_skip), 1)
                self.assertIn("Working tree was modified", summary.read_text(encoding="utf-8"))
            finally:
                if old_summary is None:
                    os.environ.pop("GITHUB_STEP_SUMMARY", None)
                else:
                    os.environ["GITHUB_STEP_SUMMARY"] = old_summary


if __name__ == "__main__":
    unittest.main()
