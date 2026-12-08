#!/usr/bin/env python3
"""Prepare PR review prompt for openai/codex-action and evaluate structured JSON findings.

Subcommands:
  prepare   Build the prompt combining review-guidelines.md (plus optional repo-specific
            extra guidelines), PR description, any prior Codex review report (for incremental
            convergence), trusted collaborator discussion/evidence on the PR, and merge-base
            diff task.
  evaluate  Validate Codex's JSON output against review-schema.json, render Markdown to
            $GITHUB_STEP_SUMMARY, upsert a single sticky PR comment when HEAD/base are still
            current, and exit 1 iff any P0/P1 finding is present (or the review/working-tree
            check failed).
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_STICKY_MARKER = "<!-- codex-pr-review -->"
USER_AGENT = "codex-pr-review-action"
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
TRUSTED_PERMISSIONS = {"admin", "maintain", "write"}
PERM_LOOKUP_TIMEOUT_SEC = 5.0
PERM_LOOKUP_BUDGET_SEC = 15.0
BOT_LOGINS = {"github-actions[bot]", "github-actions"}
PRIO_RE = re.compile(r"^\s*\[?\s*P([0-3])\s*\]?", re.IGNORECASE)
PREV_SHA_RE = re.compile(r"\*\*Commit\*\*:\s*`([0-9a-f]{7,40})`")
PREV_BASE_RE = re.compile(r"\*\*Base\*\*:\s*`([^`]+)`")
PREV_MBASE_RE = re.compile(r"\*\*Merge-Base\*\*:\s*`([0-9a-f]{7,40})`")
MAX_COMMENT_CHARS = 60000
ZERO_OID = "0" * 40
SKIP_HEADER_TOKEN = "Codex Review: Skipped"


@dataclasses.dataclass(frozen=True)
class GitlinkChange:
    path: str
    status: str
    old_mode: str
    new_mode: str
    old_sha: str
    new_sha: str
    checkout_state: str  # "uninitialized" | "partial" | "full"


@dataclasses.dataclass(frozen=True)
class DiffSummary:
    total_entries: int
    parent_file_count: int
    gitlinks: list[GitlinkChange]

    @property
    def incomplete_gitlinks(self) -> list[GitlinkChange]:
        return [g for g in self.gitlinks if g.checkout_state != "full"]

    @property
    def is_uninitialized_submodule_update_only(self) -> bool:
        return (
            self.total_entries > 0
            and self.parent_file_count == 0
            and len(self.gitlinks) == self.total_entries
            and all(
                g.status == "M"
                and g.old_mode == "160000"
                and g.new_mode == "160000"
                and g.checkout_state == "uninitialized"
                for g in self.gitlinks
            )
        )


def api_base() -> str:
    return os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")


def gh_request(
    method: str,
    path: str,
    token: str,
    payload: dict | None = None,
    *,
    timeout: float = 30.0,
    max_attempts: int = 3,
):
    url = f"{api_base()}{path}" if path.startswith("/") else path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    last_err: Exception | None = None
    attempts = max(1, max_attempts)
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", USER_AGENT)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (500, 502, 503, 504, 429) and attempt < attempts - 1:
                time.sleep(2 * (attempt + 1))
                continue
            body = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"GitHub API {method} {path} -> HTTP {e.code}: {body[:300]}") from e
        except Exception as e:
            last_err = e
            if attempt < attempts - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"GitHub API {method} {path} failed: {last_err}")


def gh_paginate(path: str, token: str) -> list[dict]:
    sep = "&" if "?" in path else "?"
    items: list[dict] = []
    page = 1
    while True:
        batch = gh_request("GET", f"{path}{sep}per_page=100&page={page}", token)
        if not batch:
            break
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return items


def git_out(args: list[str], cwd: str) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def git_raw_diff(merge_base: str, workspace: str) -> bytes:
    return subprocess.check_output(
        ["git", "-c", "diff.renames=false", "diff", "--raw", "--no-renames", "-z", "--no-abbrev", merge_base, "HEAD"],
        cwd=workspace,
    )


def check_submodule_checkout_state(workspace: str, rel_path: str, old_sha: str, new_sha: str) -> str:
    """Return 'full', 'partial', or 'uninitialized' for a gitlink's local object availability."""
    sub_dir = os.path.join(workspace, rel_path)
    if not os.path.isdir(sub_dir) or not os.path.exists(os.path.join(sub_dir, ".git")):
        return "uninitialized"
    try:
        real_sub = os.path.realpath(sub_dir)
        env = dict(os.environ)
        env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(real_sub)
        toplevel = subprocess.check_output(
            ["git", "-C", sub_dir, "rev-parse", "--show-toplevel"],
            text=True,
            stderr=subprocess.DEVNULL,
            env=env,
        ).strip()
        if os.path.realpath(toplevel) != real_sub:
            return "uninitialized"
    except (subprocess.CalledProcessError, OSError):
        return "uninitialized"

    required = [s for s in (old_sha, new_sha) if s and s != ZERO_OID]
    if not required:
        return "uninitialized"
    present = 0
    for sha in required:
        rc = subprocess.run(
            ["git", "-C", sub_dir, "cat-file", "-e", f"{sha}^{{commit}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        ).returncode
        if rc == 0:
            present += 1
    if present == len(required):
        return "full"
    if present > 0:
        return "partial"
    return "uninitialized"


def inspect_diff_gitlinks(workspace: str, merge_base: str) -> DiffSummary:
    raw = git_raw_diff(merge_base, workspace)
    if not raw:
        return DiffSummary(total_entries=0, parent_file_count=0, gitlinks=[])
    tokens = raw.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    idx = 0
    total = 0
    parent_files = 0
    gitlinks: list[GitlinkChange] = []
    while idx < len(tokens):
        header = tokens[idx].decode("utf-8", "surrogateescape")
        idx += 1
        if not header.startswith(":"):
            raise ValueError(f"Unexpected git diff --raw header: {header!r}")
        parts = header[1:].split()
        if len(parts) != 5:
            raise ValueError(f"Unexpected git diff --raw header fields: {header!r}")
        old_mode, new_mode, old_sha, new_sha, status = parts
        if idx >= len(tokens):
            raise ValueError(f"Missing path in git diff --raw output after {header!r}")
        path = tokens[idx].decode("utf-8", "surrogateescape")
        idx += 1
        if status and status[0] in ("R", "C"):
            if idx >= len(tokens):
                raise ValueError(f"Missing target path in git diff --raw output after {header!r}")
            path = tokens[idx].decode("utf-8", "surrogateescape")
            idx += 1

        total += 1
        has_gitlink = old_mode == "160000" or new_mode == "160000"
        has_non_gitlink = (
            old_mode not in ("000000", "160000")
            or new_mode not in ("000000", "160000")
        )
        if has_non_gitlink:
            parent_files += 1
        if has_gitlink:
            check_old = old_sha if old_mode == "160000" else ""
            check_new = new_sha if new_mode == "160000" else ""
            state = check_submodule_checkout_state(workspace, path, check_old, check_new)
            gitlinks.append(
                GitlinkChange(
                    path=path,
                    status=status,
                    old_mode=old_mode,
                    new_mode=new_mode,
                    old_sha=old_sha,
                    new_sha=new_sha,
                    checkout_state=state,
                )
            )
    return DiffSummary(total_entries=total, parent_file_count=parent_files, gitlinks=gitlinks)


def format_gitlink_bullet(g: GitlinkChange) -> str:
    old_short = g.old_sha[:8] if g.old_sha and g.old_sha != ZERO_OID else ""
    new_short = g.new_sha[:8] if g.new_sha and g.new_sha != ZERO_OID else ""
    if g.old_mode == "160000" and g.new_mode == "160000":
        rev_desc = f"`{old_short}` -> `{new_short}`"
    elif g.new_mode == "160000":
        rev_desc = f"added `{new_short}`"
    elif g.old_mode == "160000":
        rev_desc = f"removed `{old_short}`"
    else:
        rev_desc = f"`{old_short}` -> `{new_short}`"
    state_note = (
        "commits not present in local checkout (uninitialized)"
        if g.checkout_state == "uninitialized"
        else "shallow/partial local checkout (full commit range not present)"
    )
    return f"- `{g.path}` (`{g.status}`): {rev_desc} — {state_note}"


def validate_skip_json(doc: object) -> str | None:
    if not isinstance(doc, dict):
        return "Skip metadata JSON must be an object."
    if set(doc.keys()) != {"reason", "gitlinks"}:
        return f"Skip metadata keys mismatch: got {sorted(doc.keys())}."
    if doc.get("reason") != "submodule_only":
        return f"Unsupported skip reason: {doc.get('reason')!r}."
    gitlinks = doc.get("gitlinks")
    if not isinstance(gitlinks, list) or not gitlinks:
        return "Skip metadata `gitlinks` must be a non-empty array."
    for i, item in enumerate(gitlinks):
        if not isinstance(item, dict) or set(item.keys()) != {"path", "old_sha", "new_sha"}:
            return f"Skip metadata gitlinks[{i}] keys mismatch."
        for key in ("path", "old_sha", "new_sha"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                return f"Skip metadata gitlinks[{i}].{key} must be a non-empty string."
    return None


def resolve_merge_base(explicit_mb: str, base_ref: str, workspace: str) -> str:
    cand = (explicit_mb or os.environ.get("MERGE_BASE") or "").strip()
    if cand:
        return git_out(["rev-parse", "--verify", f"{cand}^{{commit}}"], workspace)
    try:
        return git_out(["merge-base", f"origin/{base_ref}", "HEAD"], workspace)
    except subprocess.CalledProcessError:
        return git_out(["rev-parse", f"origin/{base_ref}"], workspace)


def resolve_sticky_marker(explicit_marker: str) -> str:
    marker = (explicit_marker or os.environ.get("STICKY_MARKER") or DEFAULT_STICKY_MARKER).strip()
    return marker or DEFAULT_STICKY_MARKER


def as_json_int(v: object) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and math.isfinite(v) and v.is_integer():
        return int(v)
    return None


def is_finite_num(v: object) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, float) and math.isfinite(v)


def validate_review_json(doc: object) -> str | None:
    if not isinstance(doc, dict):
        return "Root JSON value must be an object."
    expected_root = {
        "review_completed",
        "findings",
        "overall_correctness",
        "overall_explanation",
        "overall_confidence_score",
    }
    if set(doc.keys()) != expected_root:
        return f"Root keys mismatch: got {sorted(doc.keys())}, expected {sorted(expected_root)}."
    if not isinstance(doc["review_completed"], bool):
        return "`review_completed` must be a boolean."
    if not isinstance(doc["findings"], list):
        return "`findings` must be an array."
    if doc["overall_correctness"] not in ("patch is correct", "patch is incorrect"):
        return f"Invalid `overall_correctness`: {doc['overall_correctness']!r}."
    if doc["overall_correctness"] == "patch is incorrect" and len(doc["findings"]) == 0:
        return "`overall_correctness` is 'patch is incorrect' but `findings` is empty."
    if not isinstance(doc["overall_explanation"], str):
        return "`overall_explanation` must be a string."
    if not is_finite_num(doc["overall_confidence_score"]):
        return "`overall_confidence_score` must be a finite number."

    expected_item = {"title", "body", "confidence_score", "priority", "code_location"}
    for i, item in enumerate(doc["findings"]):
        if not isinstance(item, dict) or set(item.keys()) != expected_item:
            return f"finding[{i}] keys mismatch."
        if not isinstance(item["title"], str) or not item["title"].strip():
            return f"finding[{i}].title must be a non-empty string."
        if not isinstance(item["body"], str) or not item["body"].strip():
            return f"finding[{i}].body must be a non-empty string."
        if not is_finite_num(item["confidence_score"]):
            return f"finding[{i}].confidence_score must be a finite number."
        raw_p = item["priority"]
        p = None if raw_p is None else as_json_int(raw_p)
        if raw_p is not None and (p is None or p not in (0, 1, 2, 3)):
            return f"finding[{i}].priority must be integer 0, 1, 2, 3, or null."
        item["priority"] = p
        m = PRIO_RE.match(item["title"])
        if p is None and not m:
            return f"finding[{i}] has priority=null and no [P0]-[P3] tag in title."
        if p is not None and m and int(m.group(1)) != p:
            return f"finding[{i}] title tag P{m.group(1)} contradicts numeric priority={p}."
        loc = item["code_location"]
        if not isinstance(loc, dict) or set(loc.keys()) != {"absolute_file_path", "line_range"}:
            return f"finding[{i}].code_location keys mismatch."
        if not isinstance(loc["absolute_file_path"], str) or not loc["absolute_file_path"].strip():
            return f"finding[{i}].code_location.absolute_file_path must be a non-empty string."
        lr = loc["line_range"]
        if not isinstance(lr, dict) or set(lr.keys()) != {"start", "end"}:
            return f"finding[{i}].code_location.line_range keys mismatch."
        start_i = as_json_int(lr["start"])
        end_i = as_json_int(lr["end"])
        if start_i is None or end_i is None:
            return f"finding[{i}].code_location.line_range start/end must be integers."
        lr["start"] = start_i
        lr["end"] = end_i
    return None


def is_trusted_actor(
    repo: str,
    token: str,
    login: str,
    assoc: str,
    cache: dict[str, bool],
    budget_deadline: float | None = None,
) -> bool:
    if not login or login in BOT_LOGINS or login.endswith("[bot]"):
        return False
    if assoc in TRUSTED_ASSOCIATIONS:
        return True
    if login in cache:
        return cache[login]
    trusted = False
    if token:
        remaining = None if budget_deadline is None else (budget_deadline - time.monotonic())
        if remaining is not None and remaining <= 0:
            print(
                f"[codex-review] Skipping permission lookup for @{login}: "
                f"shared {PERM_LOOKUP_BUDGET_SEC:.0f}s budget exhausted",
                file=sys.stderr,
            )
        else:
            req_timeout = (
                PERM_LOOKUP_TIMEOUT_SEC
                if remaining is None
                else min(PERM_LOOKUP_TIMEOUT_SEC, remaining)
            )
            try:
                qlogin = urllib.parse.quote(login, safe="")
                info = gh_request(
                    "GET",
                    f"/repos/{repo}/collaborators/{qlogin}/permission",
                    token,
                    timeout=req_timeout,
                    max_attempts=1,
                )
                if isinstance(info, dict) and info.get("permission") in TRUSTED_PERMISSIONS:
                    trusted = True
            except Exception as exc:
                print(
                    f"[codex-review] Permission lookup failed for @{login}: {exc}",
                    file=sys.stderr,
                )
                trusted = False
    cache[login] = trusted
    return trusted


def cmd_prepare(ns: argparse.Namespace) -> int:
    repo = ns.repo or os.environ["GITHUB_REPOSITORY"]
    pr = int(ns.pr or os.environ["PR_NUMBER"])
    token = os.environ.get("GH_TOKEN", "")
    workspace = os.path.abspath(ns.workspace)
    sticky_marker = resolve_sticky_marker(ns.sticky_marker)
    skip_submodule_only = getattr(ns, "skip_submodule_only", "false") == "true"
    skip_out = (getattr(ns, "skip_out", "") or "").strip()

    explicit_base_ref = (ns.base_ref or os.environ.get("BASE_REF") or "").strip()
    pr_info: dict | None = None
    if not explicit_base_ref:
        pr_info = gh_request("GET", f"/repos/{repo}/pulls/{pr}", token)
        base_ref = pr_info["base"]["ref"]
    else:
        base_ref = explicit_base_ref

    merge_base = resolve_merge_base(ns.merge_base, base_ref, workspace)
    merge_base_short = merge_base[:8]
    diff_summary = inspect_diff_gitlinks(workspace, merge_base)

    if skip_submodule_only and diff_summary.is_uninitialized_submodule_update_only:
        skip_payload = {
            "reason": "submodule_only",
            "gitlinks": [
                {
                    "path": g.path,
                    "old_sha": g.old_sha,
                    "new_sha": g.new_sha,
                }
                for g in diff_summary.gitlinks
            ],
        }
        if skip_out:
            skip_path = pathlib.Path(skip_out)
            skip_path.parent.mkdir(parents=True, exist_ok=True)
            skip_path.write_text(json.dumps(skip_payload, indent=2) + "\n", encoding="utf-8")
        paths = ", ".join(g.path for g in diff_summary.gitlinks)
        print(
            f"Skipping Codex review: PR #{pr} only updates uninitialized submodule pointer(s) "
            f"[{paths}] (merge_base={merge_base_short})"
        )
        return 0

    if pr_info is None:
        pr_info = gh_request("GET", f"/repos/{repo}/pulls/{pr}", token)

    guidelines = pathlib.Path(ns.guidelines).read_text(encoding="utf-8").rstrip()
    extra_guidelines = ""
    if ns.extra_guidelines:
        extra_path = pathlib.Path(ns.extra_guidelines)
        if extra_path.is_file():
            extra_guidelines = extra_path.read_text(encoding="utf-8").strip()

    head_ref = pr_info["head"]["ref"]
    title = (pr_info.get("title") or "").strip()
    body = (pr_info.get("body") or "").strip()
    pr_login = ((pr_info.get("user") or {}).get("login") or "")
    pr_assoc = pr_info.get("author_association") or ""

    issue_comments = gh_paginate(f"/repos/{repo}/issues/{pr}/comments", token)
    review_comments = gh_paginate(f"/repos/{repo}/pulls/{pr}/comments", token)
    reviews = gh_paginate(f"/repos/{repo}/pulls/{pr}/reviews", token)

    trust_cache: dict[str, bool] = {}
    trust_deadline = time.monotonic() + PERM_LOOKUP_BUDGET_SEC
    pr_author_trusted = is_trusted_actor(
        repo, token, pr_login, pr_assoc, trust_cache, trust_deadline
    )

    prev_sticky_body = ""
    prev_reviewed_sha = ""
    prev_base_ref = ""
    prev_merge_base = ""
    timed_notes: list[tuple[str, int, str]] = []
    for c in issue_comments:
        raw_body = c.get("body") or ""
        cbody = raw_body.strip()
        login = ((c.get("user") or {}).get("login") or "")
        assoc = c.get("author_association") or ""
        if login in BOT_LOGINS and cbody.startswith(sticky_marker):
            cleaned = cbody[len(sticky_marker):].strip()
            if (
                cleaned
                and "Codex Review Failed" not in cleaned
                and SKIP_HEADER_TOKEN not in cleaned
                and "*(Truncated to fit GitHub comment limit" not in cleaned
            ):
                prev_sticky_body = cleaned
                m_base = PREV_BASE_RE.search(cleaned)
                prev_base_ref = m_base.group(1) if m_base else ""
                m_mb = PREV_MBASE_RE.search(cleaned)
                prev_merge_base = m_mb.group(1) if m_mb else ""
                m_sha = PREV_SHA_RE.search(cleaned)
                prev_reviewed_sha = ""
                if m_sha:
                    cand = m_sha.group(1)
                    try:
                        prev_reviewed_sha = git_out(["rev-parse", "--verify", f"{cand}^{{commit}}"], workspace)
                    except subprocess.CalledProcessError:
                        prev_reviewed_sha = ""
            continue
        if (
            not cbody
            or cbody.startswith(sticky_marker)
            or not is_trusted_actor(repo, token, login, assoc, trust_cache, trust_deadline)
        ):
            continue
        ts = c.get("updated_at") or c.get("created_at") or ""
        timed_notes.append((ts, int(c.get("id") or 0), f"- @{login}: {cbody[:1500]}"))

    for c in review_comments:
        cbody = (c.get("body") or "").strip()
        login = ((c.get("user") or {}).get("login") or "")
        assoc = c.get("author_association") or ""
        if not cbody or not is_trusted_actor(repo, token, login, assoc, trust_cache, trust_deadline):
            continue
        ts = c.get("updated_at") or c.get("created_at") or ""
        loc = f"{c.get('path')}:{c.get('line') or c.get('original_line') or '?'}"
        timed_notes.append((ts, int(c.get("id") or 0), f"- @{login} ({loc}): {cbody[:1500]}"))

    for rv in reviews:
        rbody = (rv.get("body") or "").strip()
        login = ((rv.get("user") or {}).get("login") or "")
        assoc = rv.get("author_association") or ""
        if not rbody or not is_trusted_actor(repo, token, login, assoc, trust_cache, trust_deadline):
            continue
        ts = rv.get("submitted_at") or ""
        timed_notes.append((ts, int(rv.get("id") or 0), f"- @{login} (review): {rbody[:1500]}"))

    timed_notes.sort(key=lambda item: (item[0], item[1]))
    notes = [item[2] for item in timed_notes[-20:]]

    sections = [guidelines]
    if extra_guidelines:
        sections.extend([
            "",
            "# Repository-Specific Review Guidelines",
            "",
            extra_guidelines,
        ])
    sections.extend([
        "",
        "# Pull Request Context",
        "",
        f"- Repository: `{repo}`",
        f"- Pull Request: #{pr} (`{head_ref}` -> `{base_ref}`)",
        f"- Merge-Base: `{merge_base_short}`",
    ])
    if pr_author_trusted:
        if title:
            sections.append(f"- PR Title (author metadata): {title[:300]}")
        if body:
            sections.extend(["", "## PR Description (author metadata)", "", body[:6000]])

    incomplete_gitlinks = diff_summary.incomplete_gitlinks
    if incomplete_gitlinks:
        if diff_summary.parent_file_count == 0:
            scope_line = (
                "This PR modifies only `160000` gitlink (submodule pointer) entries in the parent repository "
                "(0 parent-repository files changed)."
            )
            parent_focus_line = (
                "Review strictly what is visible in the parent repository diff (for example, pointer sanity "
                "against PR metadata/conventions or any visible parent config/script incompatibilities)."
            )
        else:
            scope_line = (
                f"This PR modifies {diff_summary.parent_file_count} parent-repository file(s) alongside "
                f"{len(incomplete_gitlinks)} submodule pointer(s) whose full commit history is not present locally."
            )
            parent_focus_line = (
                "Review all changed parent-repository files thoroughly under the 4-step Pre-Reporting Gate, "
                "and do NOT fabricate undefined-symbol or missing-file findings solely because an uninitialized "
                "submodule directory is empty."
            )
        sections.extend([
            "",
            "## Submodule Pointer Changes (Offline / Uninitialized Checkout)",
            "",
            scope_line,
            "",
            *[format_gitlink_bullet(g) for g in incomplete_gitlinks],
            "",
            "Required handling for uninitialized/partial submodule gitlinks in this offline checkout:",
            "- Missing submodule commits are an expected checkout/sandbox boundary (submodules are not fetched "
            "and the sandbox has no network access)—they are NOT a tool or environment failure.",
            "- Do NOT attempt network commands (`git ls-remote`, `git fetch`, `gh api`, `curl`) or approval "
            "escalations to retrieve submodule commits.",
            f"- {parent_focus_line}",
            "- Set `review_completed` to `true` once you have successfully inspected the parent repository's "
            f"`git diff {merge_base}` (and `git log --oneline {merge_base}..HEAD`). Reserve "
            "`review_completed: false` strictly for actual tool/environment errors that prevent inspecting "
            "the parent repository diff.",
            "- Base `overall_correctness` strictly on the inspectable parent-repository changes: if no "
            "blocking defect is found in the visible parent changes, return `\"patch is correct\"` with "
            "`\"findings\": []` (never return `\"patch is incorrect\"` with empty `findings` solely because "
            "submodule commits are unavailable), and briefly note in `overall_explanation` that uninitialized "
            "submodule internals were outside this checkout's scope.",
        ])

    same_base = prev_base_ref == base_ref and (not prev_merge_base or prev_merge_base == merge_base_short)
    if prev_sticky_body and same_base and prev_reviewed_sha:
        sections.extend([
            "",
            "## Previous Codex Review (Follow-up Convergence Mode)",
            "",
            "An earlier Codex review already ran on this PR against the same merge-base (shown below). "
            "To prevent endless multi-round review churn while ensuring real blockers are never lost, "
            "follow these convergence rules strictly:",
            "1. Re-verify every previous P0/P1 finding: if an earlier P0/P1 finding is STILL unresolved "
            "in code, passes all 4 steps of the Strict PR Scope Boundary & Pre-Reporting Gate, AND has NOT been "
            "refuted with concrete technical/repository evidence in Collaborator Notes below, you MUST "
            "include that unresolved P0/P1 finding again in your JSON `findings` array so the merge "
            "gate stays blocked; drop any prior finding (P0–P3) that fails the 4-step gate (e.g. verified "
            "pre-existing, outside this PR's boundary, or lacking real-world impact) or was refuted/declined "
            "with concrete evidence in Collaborator Notes.",
            f"2. Run `git diff {prev_reviewed_sha}..HEAD` to inspect what changed since that review "
            f"(and `git diff {merge_base}` only for surrounding context). Only flag NEW findings (across "
            "all severities, P0–P3) if they were directly introduced by the new changes since the previous review.",
            "3. Do NOT invent new findings (P0–P3) on unchanged code that was already present in the "
            "previous pass, and do NOT flip-flop against a design choice made to satisfy an earlier finding.",
            "",
            "~~~markdown",
            prev_sticky_body,
            "~~~",
        ])

    if notes:
        sections.extend([
            "",
            "## Collaborator Notes & Prior Review Discussion",
            "",
            "If a repository maintainer/collaborator has provided concrete technical evidence "
            "below (such as upstream/Linux semantics, golden test outputs, GitHub ruleset facts, "
            "or repository invariants) refuting a prior point or showing it is pre-existing / "
            "outside this PR's boundary, verify that evidence and do NOT re-flag an issue that "
            "the evidence disproves, shows to be out of PR scope, or explicitly declines by policy.",
            "",
            *notes,
        ])
    sections.extend([
        "",
        "# Review Task",
        "",
        f"Review the code changes against the base branch 'origin/{base_ref}'. "
        f"The merge base commit for this comparison is {merge_base}. "
        f"Run `git diff {merge_base}` (and `git log --oneline {merge_base}..HEAD`) to inspect the "
        f"changes relative to origin/{base_ref}. Set `review_completed` to `true` ONLY after "
        f"successfully reading the diff (never return a vacuous placeholder pass if a command "
        f"failed). Strictly enforce the 4-step Strict PR Scope Boundary & Pre-Reporting Gate from the "
        f"review guidelines across all severities (P0–P3): before reporting any finding, ask (1) "
        f"whether it is caused by the current PR's changes, (2) if yes, whether there is a "
        f"deeper root cause, (3) whether resolving it per Step 3 of the gate is within this "
        f"PR's boundary, and (4) whether it has concrete, practical impact under the real runtime "
        f"environment and established contracts—if step 1, step 3, or step 4 is no, reject and "
        f"omit the finding completely (never downgrade speculative or defense-in-depth items into "
        f"P2/P3). Provide prioritized, actionable findings matching the required JSON output schema.",
        "",
    ])

    out_path = pathlib.Path(ns.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(sections), encoding="utf-8")
    print(
        f"Prepared Codex review prompt at {out_path} "
        f"(merge_base={merge_base_short}, prev_sha={prev_reviewed_sha[:8] or '-'}, "
        f"notes={len(notes)}, incomplete_gitlinks={len(incomplete_gitlinks)})"
    )
    return 0


def finding_priority(f: dict) -> int:
    p = as_json_int(f.get("priority"))
    if p is not None and 0 <= p <= 3:
        return p
    m = PRIO_RE.match(f.get("title") or "")
    if m:
        return int(m.group(1))
    return 2


def clean_rel_path(raw_path: str, workspace: str) -> str:
    if not raw_path:
        return "<unknown>"
    ws = os.path.abspath(workspace)
    p = os.path.normpath(raw_path)
    if os.path.isabs(p):
        try:
            rel = os.path.relpath(p, ws)
            if not rel.startswith(".."):
                return rel.replace(os.sep, "/")
        except ValueError:
            pass
    while raw_path.startswith("./"):
        raw_path = raw_path[2:]
    return raw_path


def find_bot_sticky_comment(repo: str, pr: int, token: str, sticky_marker: str) -> tuple[int | None, str]:
    comments = gh_paginate(f"/repos/{repo}/issues/{pr}/comments", token)
    existing_id = None
    existing_body = ""
    for c in comments:
        login = ((c.get("user") or {}).get("login") or "")
        cbody = (c.get("body") or "").lstrip()
        if login in BOT_LOGINS and cbody.startswith(sticky_marker):
            existing_id = c["id"]
            existing_body = cbody
    return existing_id, existing_body


def upsert_sticky_comment(
    repo: str,
    pr: int,
    head_sha: str,
    base_ref: str,
    token: str,
    markdown: str,
    sticky_marker: str,
) -> None:
    if not token or not pr:
        return
    if head_sha or base_ref:
        pr_info = gh_request("GET", f"/repos/{repo}/pulls/{pr}", token)
        live_head = (pr_info.get("head") or {}).get("sha") or ""
        live_base = (pr_info.get("base") or {}).get("ref") or ""
        if head_sha and live_head and live_head != head_sha:
            print(f"Skipping sticky comment update: PR #{pr} head moved ({head_sha[:8]} -> {live_head[:8]})")
            return
        if base_ref and live_base and live_base != base_ref:
            print(f"Skipping sticky comment update: PR #{pr} base moved ({base_ref} -> {live_base})")
            return
    if len(markdown) > MAX_COMMENT_CHARS:
        markdown = markdown[:MAX_COMMENT_CHARS] + "\n\n*(Truncated to fit GitHub comment limit; see Job Summary for full report.)*\n"
    body = f"{sticky_marker}\n{markdown}"
    existing_id, _ = find_bot_sticky_comment(repo, pr, token, sticky_marker)
    if existing_id is not None:
        gh_request("PATCH", f"/repos/{repo}/issues/comments/{existing_id}", token, {"body": body})
        print(f"Updated sticky PR comment id={existing_id} on PR #{pr}")
        return
    for attempt in range(2):
        url = f"{api_base()}/repos/{repo}/issues/{pr}/comments"
        req = urllib.request.Request(url, data=json.dumps({"body": body}).encode("utf-8"), method="POST")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                created = json.loads(resp.read().decode("utf-8"))
                print(f"Created sticky PR comment id={created.get('id')} on PR #{pr}")
                return
        except Exception:
            if attempt == 1:
                raise
            time.sleep(2)
            existing_id, _ = find_bot_sticky_comment(repo, pr, token, sticky_marker)
            if existing_id is not None:
                gh_request("PATCH", f"/repos/{repo}/issues/comments/{existing_id}", token, {"body": body})
                print(f"Updated sticky PR comment id={existing_id} on PR #{pr}")
                return


def render_markdown(
    *,
    repo: str,
    head_sha: str,
    base_ref: str,
    merge_base: str,
    event_name: str,
    model: str,
    effort: str,
    data: dict | None,
    error_msg: str | None,
    workspace: str,
    run_url: str,
    skip_info: dict | None = None,
) -> tuple[str, int]:
    short_sha = head_sha[:8] if head_sha else "-"
    short_mb = merge_base[:8] if merge_base else ""
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")

    if error_msg:
        lines = [
            f"### ❌ Codex Review Failed (`{short_sha}`)",
            "",
            f"- **Model**: `{model}` (`thinking: {effort}`)",
            f"- **Error**: {error_msg}",
        ]
        if run_url:
            lines.append(f"- **Run**: [View workflow logs]({run_url})")
        return "\n".join(lines) + "\n", 1

    if skip_info is not None:
        header = f"### ✅ {SKIP_HEADER_TOKEN} (submodule pointer update only) — `{short_sha}`"
        meta = (
            f"**Commit**: `{short_sha}`"
            + (f" · **Base**: `{base_ref}`" if base_ref else "")
            + (f" · **Merge-Base**: `{short_mb}`" if short_mb else "")
            + (" · **Trigger**: `workflow_dispatch` (advisory; rerun `pull_request` check to update merge gate)" if event_name == "workflow_dispatch" else "")
            + (f" · [Workflow Run]({run_url})" if run_url else "")
        )
        lines = [
            header,
            "",
            meta,
            "",
            "This PR only updates uninitialized Git submodule pointer(s) with no parent-repository file changes, "
            "so the offline Codex review was skipped. Submodule internals are reviewed in their own repositories "
            "and integration is verified by parent build CI.",
            "",
            "#### Submodule Pointer Updates",
            "",
        ]
        for item in skip_info["gitlinks"]:
            lines.append(f"- `{item['path']}`: `{item['old_sha'][:8]}` → `{item['new_sha'][:8]}`")
        return "\n".join(lines) + "\n", 0

    if data is None:
        lines = [
            f"### ❌ Codex Review Failed (`{short_sha}`)",
            "",
            f"- **Model**: `{model}` (`thinking: {effort}`)",
            "- **Error**: No structured output produced",
        ]
        if run_url:
            lines.append(f"- **Run**: [View workflow logs]({run_url})")
        return "\n".join(lines) + "\n", 1

    findings = data.get("findings") or []
    scored = sorted(((finding_priority(f), idx, f) for idx, f in enumerate(findings)), key=lambda t: (t[0], t[1]))
    blocking = [t for t in scored if t[0] in (0, 1)]
    advisory = [t for t in scored if t[0] not in (0, 1)]

    if blocking:
        header = f"### ❌ Codex Review: Action Required ({len(blocking)} blocking P0/P1) — `{short_sha}`"
        rc = 1
    elif advisory:
        header = f"### ✅ Codex Review: Passed ({len(advisory)} non-blocking P2/P3) — `{short_sha}`"
        rc = 0
    else:
        header = f"### ✅ Codex Review: Passed (0 findings) — `{short_sha}`"
        rc = 0

    meta = (
        f"**Model**: `{model}` (`thinking: {effort}`) · **Commit**: `{short_sha}`"
        + (f" · **Base**: `{base_ref}`" if base_ref else "")
        + (f" · **Merge-Base**: `{short_mb}`" if short_mb else "")
        + (" · **Trigger**: `workflow_dispatch` (advisory; rerun `pull_request` check to update merge gate)" if event_name == "workflow_dispatch" else "")
        + (f" · [Workflow Run]({run_url})" if run_url else "")
    )

    explanation = (data.get("overall_explanation") or "").strip()
    lines = [header, "", meta]
    if explanation:
        lines.extend(["", explanation])

    if scored:
        lines.extend(["", "#### Findings", ""])
        badge_map = {0: "🔴 P0", 1: "🟠 P1", 2: "🟡 P2", 3: "⚪ P3"}
        for prio, _, f in scored:
            loc = f.get("code_location") or {}
            lr = loc.get("line_range") or {}
            start = lr.get("start") or 1
            end = lr.get("end") or start
            rel = clean_rel_path(loc.get("absolute_file_path") or "", workspace)
            line_ref = f"L{start}" if start == end else f"L{start}-L{end}"
            link = f"[`{rel}:{start}`]({server}/{repo}/blob/{head_sha}/{urllib.parse.quote(rel)}#{line_ref})" if head_sha and not rel.startswith("<") else f"`{rel}:{start}`"
            raw_title = PRIO_RE.sub("", (f.get("title") or "").strip()).lstrip(" -—:")
            badge = badge_map.get(prio, f"P{prio}")
            lines.append(f"- **{badge}** {link} — **{raw_title}**")
            fbody = (f.get("body") or "").strip()
            if fbody:
                indented = "\n".join(f"  {ln}" if ln.strip() else "" for ln in fbody.splitlines())
                lines.append(indented)

    if blocking:
        lines.extend([
            "",
            "> **How to resolve**: Push a fix commit, or if a P0/P1 finding is a provable false positive, "
            "post a PR comment citing concrete evidence and re-run the `codex-review` job.",
        ])

    return "\n".join(lines) + "\n", rc


def cmd_evaluate(ns: argparse.Namespace) -> int:
    repo = ns.repo or os.environ.get("GITHUB_REPOSITORY", "")
    pr = int(ns.pr or os.environ.get("PR_NUMBER") or "0")
    head_sha = ns.head_sha or os.environ.get("HEAD_SHA", "")
    base_ref = ns.base_ref or os.environ.get("BASE_REF", "")
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    model = ns.model or os.environ.get("CODEX_MODEL", "gpt-6.2-sol")
    effort = ns.effort or os.environ.get("CODEX_EFFORT", "medium")
    token = os.environ.get("GH_TOKEN", "")
    workspace = os.path.abspath(ns.workspace)
    sticky_marker = resolve_sticky_marker(ns.sticky_marker)
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if (repo and run_id) else ""

    merge_base = ""
    if ns.merge_base or os.environ.get("MERGE_BASE") or base_ref:
        try:
            merge_base = resolve_merge_base(ns.merge_base, base_ref, workspace)
        except subprocess.CalledProcessError:
            merge_base = ""

    review_path = pathlib.Path(ns.review_json)
    review_skipped = getattr(ns, "review_skipped", "false") == "true"
    skip_json_arg = (getattr(ns, "skip_json", "") or "").strip()
    data: dict | None = None
    skip_info: dict | None = None
    error_msg: str | None = None
    if ns.prep_failed == "true":
        error_msg = "Failed to prepare Codex review prompt (check Prepare review prompt step logs)."
    elif review_skipped:
        if ns.tree_dirty == "true":
            error_msg = "Working tree was modified during review preparation."
        elif not skip_json_arg:
            error_msg = "Codex review was marked skipped without skip metadata."
        else:
            skip_path = pathlib.Path(skip_json_arg)
            if not skip_path.is_file() or skip_path.stat().st_size == 0:
                error_msg = f"Skip metadata file `{skip_path}` was not produced."
            else:
                try:
                    parsed_skip = json.loads(skip_path.read_text(encoding="utf-8", errors="replace"))
                except (json.JSONDecodeError, ValueError) as e:
                    error_msg = f"Failed to parse skip metadata JSON: {e}"
                else:
                    skip_err = validate_skip_json(parsed_skip)
                    if skip_err:
                        error_msg = f"Skip metadata failed validation: {skip_err}"
                    else:
                        skip_info = parsed_skip
    elif ns.codex_timed_out == "true":
        tm = (ns.timeout_minutes or "").strip()
        suffix = f" after {tm} minute(s)" if tm else ""
        error_msg = f"Codex review timed out{suffix} (check Codex step logs)."
    elif ns.codex_failed == "true":
        error_msg = "Codex review action did not complete successfully (check Codex step logs)."
    elif ns.tree_dirty == "true":
        error_msg = "Working tree was modified during read-only review."
    elif not review_path.is_file() or review_path.stat().st_size == 0:
        error_msg = f"Codex output file `{review_path}` was not produced (check Codex step logs)."
    else:
        raw = review_path.read_text(encoding="utf-8", errors="replace").strip()
        try:
            parsed = json.loads(raw, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"Non-standard JSON constant: {c}")))
        except (json.JSONDecodeError, ValueError) as e:
            error_msg = f"Failed to parse Codex JSON output: {e}"
        else:
            schema_err = validate_review_json(parsed)
            if schema_err:
                error_msg = f"Codex output failed schema validation: {schema_err}"
            elif parsed.get("review_completed") is not True:
                expl = (parsed.get("overall_explanation") or "").strip()
                error_msg = f"Codex reported review_completed=false: {expl or 'diff was not inspected'}"
            else:
                data = parsed

    md, rc = render_markdown(
        repo=repo,
        head_sha=head_sha,
        base_ref=base_ref,
        merge_base=merge_base,
        event_name=event_name,
        model=model,
        effort=effort,
        data=data,
        error_msg=error_msg,
        workspace=workspace,
        run_url=run_url,
        skip_info=skip_info,
    )

    print(f"Codex review evaluated for {head_sha[:8] or '-'}: rc={rc}")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as sf:
            sf.write(md)

    if repo and pr and token:
        try:
            _, existing_body = find_bot_sticky_comment(repo, pr, token, sticky_marker)
            if (
                error_msg
                and existing_body
                and "Codex Review Failed" not in existing_body
                and SKIP_HEADER_TOKEN not in existing_body
            ):
                print("Preserving prior completed sticky comment across infra/validation error (see Job Summary).")
            else:
                upsert_sticky_comment(repo, pr, head_sha, base_ref, token, md, sticky_marker)
        except Exception as exc:
            if rc != 0:
                raise
            print(f"::warning::Failed to update sticky PR comment after passing review: {exc}")

    return rc


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--guidelines", required=True)
    p_prep.add_argument("--extra-guidelines", default="")
    p_prep.add_argument("--out", required=True)
    p_prep.add_argument("--repo", default="")
    p_prep.add_argument("--pr", default="")
    p_prep.add_argument("--base-ref", default="")
    p_prep.add_argument("--merge-base", default="")
    p_prep.add_argument("--workspace", default=".")
    p_prep.add_argument("--sticky-marker", default="")
    p_prep.add_argument("--skip-submodule-only", default="false")
    p_prep.add_argument("--skip-out", default="")

    p_eval = sub.add_parser("evaluate")
    p_eval.add_argument("--review-json", required=True)
    p_eval.add_argument("--repo", default="")
    p_eval.add_argument("--pr", default="")
    p_eval.add_argument("--head-sha", default="")
    p_eval.add_argument("--base-ref", default="")
    p_eval.add_argument("--merge-base", default="")
    p_eval.add_argument("--model", default="gpt-6.2-sol")
    p_eval.add_argument("--effort", default="medium")
    p_eval.add_argument("--workspace", default=".")
    p_eval.add_argument("--sticky-marker", default="")
    p_eval.add_argument("--tree-dirty", default="false")
    p_eval.add_argument("--prep-failed", default="false")
    p_eval.add_argument("--codex-failed", default="false")
    p_eval.add_argument("--codex-timed-out", default="false")
    p_eval.add_argument("--timeout-minutes", default="")
    p_eval.add_argument("--review-skipped", default="false")
    p_eval.add_argument("--skip-json", default="")

    ns = ap.parse_args()
    if ns.cmd == "prepare":
        return cmd_prepare(ns)
    return cmd_evaluate(ns)


if __name__ == "__main__":
    sys.exit(main())
