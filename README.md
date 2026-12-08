# codex-review-action

Reusable GitHub Composite Action for pre-merge AI code review powered by [`openai/codex-action@v1`](https://github.com/openai/codex-action).

Centralizes the review prompt guidelines, structured JSON schema, PR diff fetching, incremental convergence, sticky PR comment management, timeout watchdog, and P0/P1 merge-blocking gate so multiple repositories stay in sync automatically.

## Usage

Create `.github/workflows/codex-review.yml` in your repository:

```yaml
name: codex-review
on:
  pull_request:
  workflow_dispatch:
    inputs:
      pr:
        description: "Pull request number to review (dispatch on the PR head ref)"
        required: true
        type: number
      effort:
        description: "Reasoning effort"
        required: false
        default: medium
        type: choice
        options:
          - medium
          - high
          - low

permissions:
  contents: read

concurrency:
  group: codex-review-${{ github.event.pull_request.number || inputs.pr || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' && github.run_attempt == 1 }}

jobs:
  codex-review:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    permissions:
      contents: read
      issues: write
      pull-requests: write
    steps:
      - uses: ITJesse/codex-review-action@v1
        with:
          api-key: ${{ secrets.CLI_PROXY_SECRET }}
          base-url: ${{ vars.CLIPROXY_BASE_URL }}
          pr: ${{ github.event.pull_request.number || inputs.pr }}
          effort: ${{ inputs.effort || 'medium' }}
          timeout-minutes: 10
```

> **Direct OpenAI API**: Pass `api-key: ${{ secrets.OPENAI_API_KEY }}` and omit `base-url`.

## Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `api-key` | Yes | — | API key for OpenAI or a compatible Responses API proxy. |
| `base-url` | No | `""` | Optional Responses API base URL (e.g. `https://proxy.example.com`). Empty uses OpenAI's default endpoint. |
| `require-base-url` | No | `"false"` | Fail closed if `base-url` is empty (recommended when `api-key` is a proxy secret). |
| `model` | No | `gpt-6.2-sol` | Codex model name. |
| `effort` | No | `medium` | Reasoning effort (`low`, `medium`, `high`). |
| `timeout-minutes` | No | `10` | Timeout in minutes for the Codex review run (`0` disables the timeout). |
| `pr` | No | `""` | Pull request number. Defaults to `github.event.pull_request.number`. |
| `token` | No | `${{ github.token }}` | GitHub token with `contents: read`, `issues: write`, `pull-requests: write`. |
| `sticky-marker` | No | `<!-- codex-pr-review -->` | HTML comment marker used to upsert the single sticky PR review comment. |
| `extra-guidelines` | No | `""` | Optional repo-relative path to extra review guidelines (loaded from `origin/<base-ref>`). |
| `codex-args` | No | `'["--ephemeral", "-c", "project_doc_max_bytes=131072"]'` | Extra arguments forwarded to `openai/codex-action`. |
| `install-bubblewrap` | No | `"true"` | Install `bubblewrap` if missing and configure Linux userns sysctls for read-only sandboxing. |
| `checkout` | No | `"true"` | Perform a shallow checkout automatically before fetching PR refs. |
| `skip-submodule-only` | No | `"true"` | Skip invoking Codex and pass when the PR diff only updates existing uninitialized gitlink (submodule) pointers. |

## Updating Rules Across All Repositories

Update `codex/review-guidelines.md`, `codex/review-schema.json`, `scripts/codex-pr-review.py`, or `action.yml` in this repository, tag a new release, and move the floating `v1` tag:

```bash
git tag -a v1.1.0 -m "Update review guidelines"
git tag -f v1 v1.1.0
git push origin main v1.1.0
git push -f origin v1
```
