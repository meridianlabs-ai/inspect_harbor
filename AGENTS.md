# AGENTS.md

## Pull Requests

- Title PRs as Conventional Commits (`<type>: <description>`)—we squash-merge, so the PR title becomes the commit message that drives releases; `pr-title-lint` enforces it
- `feat:`/`fix:`/`security:` are for user-facing changes only: they headline the release notes. `security:` is for a fix to a vulnerability and is listed under Security, ahead of Features. `perf:`/`revert:` also appear in the notes. `feat:` bumps the minor version; each of the others bumps the patch version, even on its own. `docs:`, `refactor:`, `chore:`, `build:`, `ci:`, `test:`, `style:` are hidden
- Body lines starting with `<type>:` are parsed as extra changelog entries—don't begin description lines with a conventional-commit prefix unless that's intended
- Never edit `CHANGELOG.md`, version numbers, or `.release-please-manifest.json`—Release Please owns them. The GitHub release page may be edited by hand after publication (Release Please does not rewrite it)
- GitHub hard-wraps the squash commit body at 72 columns and Release Please keeps only the first paragraph of a `BREAKING CHANGE:` footer. Keep the footer to one sentence and each `<type>:` body line under 72 characters; put multi-bullet migration notes in the docs and paste them into the release page after publishing (see the 1.0.0 release)
- **Tests run.** Before opening any PR, run the tests that cover your change. `make test` skips the opt-in suite in `tests/manual`; when it covers your change, run `uv run pytest tests/manual/test_all_registry_tasks.py` (needs network: builds every registry task against live Harbor) and the parity test (needs a separate venv with `harbor`; see "Parity is tested, not assumed" below). For scorer or converter changes, also do the oracle runs in "Never assume the Docker sandbox" below. The PR description must state that you ran them, name them, and give their results. A PR without that statement is not ready for review.
- See [CONTRIBUTING.md](CONTRIBUTING.md) for full guidelines

## Harbor adapter (`src/inspect_harbor/_harbor/`)

inspect_harbor does not depend on the `harbor` package. It reads Harbor's task format itself and runs tasks on Inspect. Keep the two authorities apart:

- **Harbor is the spec for the task format**: `task.toml` (`models.py`), task directories (`task_dir.py`, `paths.py`), dataset filters (`local.py`), `reward.txt`/`reward.json` semantics (`scorer.py`), and the hub and registry protocols (`hub.py`, `registry.py`). When Harbor's behaviour here differs from ours, honour Harbor unless the design notes in the module docstring say otherwise—check the Harbor source at the release we track (`SUPPORTED_SCHEMA_VERSION` in `models.py` names the task.toml schema; the nightly `Harbor parity` workflow compares against the latest harbor release and records the version in its job summary)
- **Inspect is the runtime**: use `sandbox().exec/read_file/write_file`, `Sample` metadata, Python `logging` (Inspect surfaces it in the console and eval logs), and `run_coroutine` for async work at task-construction time. Do not copy Harbor's execution mechanics (login shells, output files, root user switches) when Inspect has a native equivalent
- **Never assume the Docker sandbox.** Tasks must run on any Inspect sandbox provider. `exec(user=...)` costs `sudo` or `su` in the image on remote providers, so only switch user when the task requires it. Test changes to the scorer or converter on Docker plus at least one remote provider (`inspect_sandboxes`, `-T sandbox_env_name=modal|daytona`, `--model mockllm/model`, and `--solver inspect_harbor/oracle` to prove a 1.0 score)
- **Do not add `harbor` (or anything that pulls in LiteLLM) as a dependency.** That is the constraint this adapter exists to remove (#166)
- **Parity is tested, not assumed.** `tests/manual/test_harbor_parity.py` loads every cached hub task with both our loader and the real `harbor` package; its docstring has the venv recipe. Run it after touching `models.py` or `task_dir.py`. Unknown `task.toml` keys are logged as warnings on purpose: they are the drift signal
- **Module layout**: classes first, then public functions, then private helpers; Google docstrings; lenient models (`extra="allow"`) with strict types on the fields we read
- **Tests**: few and meaningful, parametrised where cases are siblings, real fixtures (a git repo, `httpx.MockTransport`, tar archives) over mocks of our own functions
- **Environment variables**: `INSPECT_HARBOR_CACHE_DIR` (task cache root), `INSPECT_HARBOR_NO_TELEMETRY=1` (skip hub download counters; set it in stress tests), `INSPECT_HARBOR_ALLOW_EXPOSED_VERIFIER_ENV=1` (pass host-resolved `[verifier.env]` values to a multi-service Daytona or E2B sandbox; see `_host_env_route` in `scorer.py`), `HARBOR_SUPABASE_URL` / `HARBOR_SUPABASE_PUBLISHABLE_KEY` (hub backend, same names as Harbor), `INSPECT_HARBOR_ALLOW_UNENFORCED_ALLOWLIST=1` (load a separate verifier that asks for a network allowlist and receives host values; the allowlist is not enforced)

## Dependencies

- After you change dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`; CI fails on a stale lock. Don't override the cooldown. Every other dependency procedure is in [DEPENDENCIES.md](https://github.com/meridianlabs-ai/actions/blob/main/DEPENDENCIES.md) in meridianlabs-ai/actions; read it before you change dependencies, `[tool.uv]` or `.github/dependabot.yml`

## Reviewing other people's pull requests

Unless a maintainer asked for your review, submit any review on someone else's pull request as a **Comment**, never **Approve** or **Request changes**. In this repository those are maintainer decisions: a non-maintainer's verdict doesn't count toward merging and misleads the author about where their PR stands. Put any confirmation or concern in the comment text, and say that you are an AI agent and not a maintainer. This does not apply to agents acting for project maintainers.
