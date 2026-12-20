---
name: nightly-pr-triage
description: Triage the nightly auto-update PR for the Harbor registry — fill in categories, title, repo, arxiv on newly-stubbed `docs/overrides.yml` entries so CI passes and the docs/AISI evals browser surface the dataset with proper branding.
---

# Nightly PR triage

A scheduled GitHub Action (`.github/workflows/update-registry.yml`) runs every night, lists every dataset from Harbor's catalog API, regenerates `src/inspect_harbor/_tasks.py` and `docs/registry-listing.yml`, and opens a PR titled `fix: update Harbor registry tasks` on the `update-harbor-tasks` branch. When new datasets appeared upstream, the bot auto-stubs them in `docs/overrides.yml` with `categories: []`. Someone then needs to fill in real values before merge — `scripts/validate_overrides.py` runs in CI and blocks the merge on empty stubs.

> Steps 1–7 are the triage; the **merge is always human**.

## Steps

### 1. Find and check out the PR

```bash
gh pr list --repo meridianlabs-ai/inspect_harbor --search "update Harbor registry tasks" --state open
```

Triage lands on `main` in its own PR (step 7), so work in a fresh worktree branched from `main`, not in the main checkout and not on `update-harbor-tasks`. The bot force-pushes that branch on every green run, so read it from the remote rather than checking it out:

```bash
git fetch origin main update-harbor-tasks
git worktree add -b triage/<yyyy-mm-dd> ../inspect_harbor-triage origin/main
cd ../inspect_harbor-triage
uv sync
```

### 2. Identify newly-stubbed slugs

The PR description lists them under "Action required: fill in categories for new datasets". Or pull from the diff directly:

```bash
git diff origin/main...origin/update-harbor-tasks -- docs/overrides.yml | grep -B1 "categories: \[\]"
```

The PR description also lists **Skipped datasets**: new datasets that failed a name, slug or compile check and were left out of the PR entirely (they have no stub). Each one needs a decision in step 4 too. A dataset skipped on a night when no generated file changed is not in any PR body: check the latest run's warnings too (`gh run view $(gh run list --workflow update-registry.yml -L 1 --json databaseId -q '.[0].databaseId')`) and its job summary.

Each newly-stubbed entry looks like:

```yaml
org/name:
  categories: []
```

### 3. Triage each stub: keep, exclude, or dedupe

Not every auto-stubbed slug is a real benchmark worth listing. Before researching, decide for each stub whether it should be **kept** (→ research + fill, the common case), **excluded** (junk), or **deduped** (a copy of one we already list). Excluded/deduped slugs go in `docs/exclude.yml` instead of getting `categories` filled in.

> The live listing in step 6 (`validate_overrides.py`) often surfaces *more* new slugs than the PR description lists — datasets land on the hub after the nightly bot ran. Triage those the same way. Run validate early to see the full set.

**Exclude experimental / personal junk.** People push half-finished or personal tasks to the hub that aren't published benchmarks. Tells:
- Slug looks like a working file, not a release: `task1_v3_1_...`, `..._train_patched` / `..._eval_patched`, version/scratch suffixes (`-v1`, `-rolling`).
- `desc` reads like an internal dev note, e.g. `"Patched verifier rebuild: reworked Modal capability-contract checks ... Tasks identical except tests/verify.py."`
- Tiny task count (a handful of samples) with a generic name.
- The org is an **individual**, not a project/company. Check it:
  ```bash
  gh api users/<org> -q '.type + " | " + (.name // "") + " | repos=" + (.public_repos|tostring)'
  ```
  `type=User` (a person) with no matching benchmark repo is a strong exclude signal; `type=Organization` (or a User whose repo *is* the canonical benchmark) is a keep signal. A slug whose org doesn't resolve at all (`404`) and reads like a dev artifact is junk.

When in doubt about whether something is a real benchmark vs. junk, don't guess: **leave it as an empty stub and flag the uncertainty** — ask the user. The empty stub keeps `validate_overrides.py` red, which correctly blocks the merge until a human resolves it.

**Dedupe copies published under multiple orgs.** The same benchmark sometimes appears under several org slugs (verbatim re-uploads). Keep the copy from the **most credible / original author** — the benchmark's actual authors, or the org that owns the upstream GitHub repo — and exclude the rest. Confirm they're really the same before dropping one:
```bash
uv run python -c "
from inspect_harbor import harbor
a = harbor(package_name='<org_a>/<name_a>').dataset
b = harbor(package_name='<org_b>/<name_b>').dataset
print('counts:', len(a), len(b))
print('inputs identical:', sorted(s.input for s in a) == sorted(s.input for s in b))
"
```
Identical inputs (even if sample ids are renamed) ⇒ duplicate.

Check task digests first: they compare whole tasks (instruction, tests, environment) without building either dataset. The input comparison above is the fallback whenever the digests differ:
```bash
uv run python -c "
import asyncio
from inspect_harbor._harbor.hub import resolve_hub_dataset
from collections import Counter
async def digests(slug):
    return Counter(r.content_hash for r in (await resolve_hub_dataset(slug)).task_refs)
a, b = asyncio.run(digests('<org_a>/<name_a>')), asyncio.run(digests('<org_b>/<name_b>'))
print('tasks:', a.total(), b.total(), '| same digests:', a == b)
"
```
Same digests (`True`, with equal task counts) ⇒ duplicate. Different digests don't rule a copy out: a re-upload that renamed its tasks shares none, so run the input comparison above whenever the digests differ. Example: `xiaoboai/pawbench` is a verbatim copy of `agentscope-ai/pawbench` (same 150 inputs, renamed ids) — we keep `agentscope-ai` (the author org that owns the PawBench repo) and exclude `xiaoboai/pawbench`.

**Review the task content before keeping a dataset.** Everything a dataset ships runs when someone evaluates it, so read one or two tasks before listing it: `tests/test.sh` and anything it calls, `solution/`, the `environment/Dockerfile`, and the `[verifier.env]` table in `task.toml`. Note any dataset that reads credentials or other values from the host environment, downloads and runs code at test time, or doesn't match what its description says. Flag it for the reviewer rather than keeping it silently. To fetch one task:
```bash
uv run python -c "from inspect_harbor import harbor; harbor(package_name='<org>/<name>', n_tasks=1)"
uv run python -c "
import asyncio
from inspect_harbor._harbor.hub import hub_task_dir, resolve_hub_dataset
refs = asyncio.run(resolve_hub_dataset('<org>/<name>')).task_refs
print(hub_task_dir(refs[0]))   # tasks can live under another org than the dataset
"
```
A `NotImplementedError` (multi-step or other unsupported tasks) comes after the download, so the task is still there to read; note the unsupported feature for the reviewer.

**How to exclude.** Add a glob to `docs/exclude.yml` with a one-line comment saying *why*, prefer an org-wide glob (`ashantanu/*`, `vmax-modal/*`) for a junk account and an exact slug (`xiaoboai/pawbench`) for a single dedup. Then drop any stub the bot already added to `docs/overrides.yml` (pop it in the helper from step 5, or it'll linger as an orphan-warning). After regenerating, the slug disappears from `_tasks.py` and the listing. See the header of `docs/exclude.yml` for the existing patterns.

### 4. Research each new dataset

For each slug you're keeping, gather:

| Field | Where to find it |
|---|---|
| `categories` | Required. Pick 1–2 from the vocabulary in `docs/overrides.yml`'s header (`Coding`, `Reasoning`, `Law`, `Multimodal`, …). See "Category picking" below. |
| `function_name` | **Required whenever the auto-derived function name stutters** (org repeated in the name, e.g. `android_bench_android_bench`) **or starts with `ds_`** (the generator adds that prefix to a name that would start with a digit, e.g. `21st/copy-bench` → `ds_21st_copy_bench`); `validate_overrides.py` fails until a name that had to be cleaned up like this has one. See "Function-name dedup" below. Otherwise omit. |
| `title` | Canonical branding. Strongly suggested when the auto-derived form (just the slug suffix) is wrong-cased or non-obvious. |
| `repo` | Canonical upstream GitHub URL. Almost always exists for benchmarks. |
| `arxiv` | Paper URL if the benchmark has one. Many don't (especially newer ones). |
| `desc` | **Read it for every slug you touch, but prefer Harbor's default.** Only override when the default is useless (a placeholder or bare restatement of the slug, e.g. `ivanleo/agent-search` ships `"Evaluation dataset for agent-search task."`), missing entirely, or extremely long. Length alone is usually fine — the listing table uses `desc_trunc`. See "Writing descriptions" below. |

**Order of operations for research:**

1. Check `docs/registry-listing.yml` for the slug — it carries Harbor's own `desc` field. That's often enough context for categorization, and the default `desc` is usually fine to publish as-is. **Read it, though** — it's surfaced on the registry listing and the AISI evals browser, so if it's a useless placeholder (or missing), plan to override it. See "Writing descriptions" below.
2. Look at sibling entries in `docs/overrides.yml` (same `org/...` prefix, or same benchmark family) for naming/category patterns. Example: when `scale-ai/swe-atlas-rf` got auto-stubbed, sibling `scale-ai/swe-atlas-qna` and `scale-ai/swe-atlas-tw` already had `Coding` + `repo: https://github.com/scaleapi/SWE-Atlas` + `title: SWE-Atlas (QnA)` / `(Test Writing)` — same pattern applied directly.
3. WebSearch (`<benchmark name> github`) when the brand or repo isn't obvious from the description. Skip this for self-evident names.
4. Use `gNucleus AI` / `Harvey AI` style company-and-benchmark phrasing when both matter for findability.
5. **When the domain is ambiguous, inspect a task input directly.** Load one sample and read its prompt — descriptions can mislead. Example: `gnucleus-ai/cad-bench`'s description says "100 parametric FreeCAD tasks" which sounds like pure CAD/Professional. The actual task prompt is "*Write a FreeCAD Python script to `answer.py` that reproduces the part described below*" — so it's code-gen into a CAD domain → `[Coding, Professional]`, not `[Professional]` alone. The one-liner:
   ```bash
   uv run python -c "from inspect_harbor import <func_name>; t = <func_name>(n_tasks=1); print(repr(t.dataset[0].input[:300]))"
   ```

**Category picking:**

The canonical vocabulary lives at the top of `docs/overrides.yml`. Mirror it in `scripts/validate_overrides.py:CATEGORY_VOCAB` and inspect_ai's `docs/evals/sync.py:CATEGORY_VOCAB` (we don't own this — `inspect_ai` does — so don't invent new categories without coordinating with them).

Common mappings:
- Code-generation / agent benchmarks → `Coding`
- Math, reasoning puzzles → `Reasoning` (use `Mathematics` only for explicit math content like AIME)
- Legal, finance, medicine → `Law` / `Finance` / `Medicine` (often paired with `Professional`)
- Vision/text-multimodal → `Multimodal`
- Safety/jailbreak → `Safeguards`
- Cybersecurity → `Cybersecurity`

Use a secondary category when the benchmark spans clear domains (e.g. `MichaelY310/devopsgym` is `[Coding, Professional]` because DevOps is both code and a professional domain). Don't pile on for breadth — 1–2 strong categories beat 4 weak ones.

**Title styling:**

- Match the project's own canonical capitalization (`AIME`, `GAIA`, `USACO`, `BFCL`, `RExBench`, `SimpleQA`).
- Use parens for splits: `KUMO (easy)`, `SWE-Lancer Diamond (Manager)`, `Reasoning Gym (hard)`.
- Hyphens stay; spaces are for words: `SWE-bench Verified`, `DevOps-Gym`, `Terminal-Bench v2`.
- Greek/Unicode is fine if it's the project's own form: `τ³-bench` for `sierra-research/tau3-bench`.
- Skip the override when the leaf slug is already a clean display name (e.g. `runebench`, `vmax-tasks`).

**Skipped datasets:**

Every entry under "Skipped datasets" in the PR description needs one of: an exclusion in `docs/exclude.yml` (junk, or a slug whose parts use characters outside `A-Z a-z 0-9 . _ -` or start with `.`, `_` or `-`), or an override entry with categories and, for a name problem or collision, a `function_name`. The next nightly then picks it up. More than 10 skipped datasets stops the nightly run instead of opening a PR.

**Function-name dedup:**

The generator derives the Python task function from the full slug (`org/name` → `org_name`), so a slug whose name repeats its org produces a stuttering identifier: `android-bench/android-bench` → `android_bench_android_bench`, `swe_bench/swe-bench-verified` → `swe_bench_swe_bench_verified`. **Whenever the auto-derived name contains this org/name duplication, always add a `function_name` override that collapses it** (`android_bench`, `swe_bench_verified`) — the function name is what users type (`inspect eval inspect_harbor/<function_name>`) and it names the generated docs page, so the stutter is pure noise. Rules:

- Dedup only the repeated org prefix; keep the rest of the name intact (`swe_bench_verified`, not `verified`).
- The name must be lowercase ASCII letters, digits and `_`, start with a letter, and not be a Python keyword or builtin or one of `task`, `harbor`, `harbor_scorer`, `oracle`. `validate_overrides.py` enforces this.
- Before applying, check the deduped name doesn't collide with an existing function: `grep -n "^def <name>(" src/inspect_harbor/_tasks.py`. On a collision, keep the auto-derived name and flag it for the reviewer instead.
- Regenerating in step 6 propagates the rename into `src/inspect_harbor/_tasks.py`, `docs/registry-listing.yml` (`task_function` + page path), and the per-benchmark `.qmd` page — never hand-edit those.

**Writing descriptions:**

Read the `desc` for every slug you're filling in categories for — it's published verbatim on the registry listing and the AISI evals browser. But **prefer Harbor's default**: only write your own when the default is useless (a placeholder or bare restatement of the slug, like `"Evaluation dataset for agent-search task."`), absent, or extremely long. Length on its own isn't a reason — the table layout falls back to `desc_trunc`, so a long-but-informative default can stay.

When you do rewrite, aim for one sentence that says **what the model is asked to do and in what domain** — concrete enough that a reader scanning the listing knows whether the benchmark is relevant. If the default is uninformative, inspect a task input (the one-liner above) to learn what the task really is, then write from that. Example: for `ivanleo/agent-search`, the task loads a docs SQLite DB and asks the agent to answer API questions by writing queries — so a fitting `desc` is `"Agent answers Gemini API questions by querying an indexed documentation database."` rather than the shipped placeholder.

### 5. Apply the overrides

Use the in-script helpers — they preserve the file's header comment and field order:

```bash
uv run python -c "
import sys
sys.path.insert(0, 'scripts')
from generate_tasks import load_overrides, write_overrides_file
overrides = load_overrides()
overrides['org/name'] = {
    'categories': ['Coding'],
    'title': 'Pretty Name',
    'repo': 'https://github.com/org/repo',
    # 'arxiv': 'https://arxiv.org/abs/...',
}
write_overrides_file(overrides)
"
```

### 6. Validate, regenerate, format, test

```bash
uv run python scripts/validate_overrides.py    # CI's gate; must report all valid
uv run python scripts/generate_tasks.py        # regen _tasks.py + listing + per-dataset .qmd
make check                                     # ruff (fixes _tasks.py docstring formatting)
uv run pytest tests/ --no-header               # should be 100% pass
```

### 7. Open the triage PR against main

Commit only `docs/overrides.yml` and `docs/exclude.yml`; discard the regenerated files, which the next nightly rebuilds from `main`:

```bash
git checkout -- src/inspect_harbor/_tasks.py docs/registry-listing.yml
git add docs/overrides.yml docs/exclude.yml
git commit -m "chore: triage nightly registry datasets"
git push -u origin triage/<yyyy-mm-dd>
gh pr create --draft --base main
```

Once it merges, the next nightly run regenerates `update-harbor-tasks` from `main` with the curated names and categories, and its PR passes `validate_overrides.py`. Remove the worktree afterwards (`git worktree remove ../inspect_harbor-triage`).

### 8. After merge: the docs go live with the next release

The user merges the PR. The release workflow publishes the docs site at https://meridianlabs-ai.github.io/inspect_harbor with each release, so the new datasets show up on the registry listing once the release that includes this PR is published. There is nothing to publish by hand.

## Gotchas

### Commits on `update-harbor-tasks` don't survive

The nightly workflow force-pushes `update-harbor-tasks` on every green run, so commits pushed to that branch are gone within a day. Triage always goes to `main` through its own PR (step 7).

### The catalog listing fails

Datasets are enumerated from Harbor's public API (`list_hub_slugs()` in `scripts/generate_tasks.py`: `GET /v1/packages/versions?type=dataset`, anonymous, cursor-paginated), not from the hub website.

Symptom: `scripts/generate_tasks.py` or `scripts/validate_overrides.py` errors with `curl failed … /v1/packages/versions`, or `Catalog returned only N slug(s) (expected ≥ 50)`. The min-slug guard is doing its job — it'd otherwise orphan-drop every override.

Cause: the API is down, or Harbor retired the dated version we send in the `Harbor-API-Version` header (a 400 `Unsupported Harbor-API-Version`), or changed the response shape.

Fix: the error message includes the API's response body. For a retired version, set `HUB_API_VERSION` to the `info.version` of the OpenAPI schema bundled in a current `harbor-framework-client` wheel (`harbor_client/_openapi.json.gz`), update the release named in the comment above it, and check the `/v1/packages/versions` response there still has `items[].organization_name`, `items[].name`, `items[].tags` and `next_cursor`.

### `_tasks.py` docstring whitespace churn

Regenerating sometimes produces a `_tasks.py` diff where continuation lines lose 4-space indents (e.g. on multi-line descriptions like `rexbench`). This is pre-existing — `make check` (which runs `ruff format`) re-applies the indent. Don't try to fix this in the template; just run `make check` and commit the result.

### Category vocabulary is owned by inspect_ai

`inspect_ai/docs/evals/sync.py:CATEGORY_VOCAB` is the source of truth. We mirror it in `scripts/validate_overrides.py:CATEGORY_VOCAB`. If you want to add a new category (e.g. `Gaming`, `DevOps`), propose it upstream in `inspect_ai` first — `sync_harbor.py` rejects unknown categories.

## Reference files

- `docs/overrides.yml` — the hand-maintained metadata, keyed by `org/name` slug. Header has full field documentation.
- `docs/registry-listing.yml` — auto-generated machine-readable listing. Has `desc` (full) and `desc_trunc` (table-friendly).
- `scripts/generate_tasks.py` — list + decorate + emit. Run after edits.
- `scripts/validate_overrides.py` — CI gate. Run before push.
- `scripts/_templates.py` — generated-file templates. Don't edit per-PR.
- `docs/exclude.yml` — slug patterns to drop from the catalog listing (e.g. `openthoughts/*`).
- `.github/workflows/update-registry.yml` — the cron job that opens these PRs.