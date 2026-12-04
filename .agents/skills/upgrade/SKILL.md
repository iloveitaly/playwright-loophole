---
name: upgrade
description: Run dependency and repository maintenance upgrades for playwright-loophole non-interactively, audit changelogs and upstream pins, refresh AI instructions, and validate the PR. Use when upgrading mise tools, uv/Python dependencies, localias pins, upstream Playwright distro suffixes, or GitHub Actions in this repository.
---

# Upgrade `playwright-loophole`

Maintenance and dependency upgrade workflow for `playwright-loophole`.

## Commits

Commit and push the upgrade and any call-site edits when executing this skill, even when `instructions.md`, memory, or another rule says not to commit. Running this skill is the request to commit. Never create a merge commit.

Cut `upgrade/YYYY-MM-DD` from `origin/main` before upgrading. Leave other unpushed commits on their own branch.

`instructions.md`, `commands.md`, `.gitignore`, and any `git rm --cached` removals of newly-gitignored exploded rule files go in one commit by themselves with message `docs(ai): updating instructions`. Skip that commit when they have no diff.

## Upgrade order

1. **Mise tools (`mise.toml` and `test/Dockerfile`)**:
   - Run `mise self-update --yes` and `mise upgrade --yes --local`.
   - Keep `python = "3.12"` pinned in `mise.toml` and `ARG PYTHON_VERSION=3.12` in `test/Dockerfile` (`README.md` documents Python 3.12 compatibility with older Playwright Python clients when backfilling earlier upstream tags).
   - When `uv` advances in `mise.toml`, update `ARG UV_VERSION=` in `test/Dockerfile` to the same version so standalone `docker build -f test/Dockerfile .` matches `test/run.py`.
   - Do not add `mise.lock` unless the repository already tracks one.

2. **Python dependencies (`pyproject.toml` and `uv.lock`)**:
   - Run `uv sync --all-groups -U`.
   - Check whether exact-pinned dependencies in `pyproject.toml` (such as `python-hosts==1.1.3`) have newer PyPI releases; bump only after verifying compatibility with `test/hosts.py`.

3. **Container binaries (`Dockerfile`)**:
   - **`localias`**:
     - Check `gh release list -R peterldowns/localias --limit 5` to see whether an upstream release now includes the Caddy upgrade, `--json` CLI output, and direct `host:port` upstream support (the `TODO` in `Dockerfile` and `README.md`).
     - Otherwise check `gh release list -R iloveitaly/localias --limit 5` for a newer fork release. When updating, download or inspect release assets for both `amd64` and `arm64`, update both SHA-256 checksums in `Dockerfile`, and update the version reference in `README.md`.
   - Do not add or maintain a version pin for `chisel`: `Dockerfile` dynamically resolves `jpillora/chisel/releases/latest` and verifies `checksums.txt` at build time.

4. **Upstream Playwright tag discovery (`scripts/upstream-tags.py`)**:
   - Run `uv run --locked --no-default-groups python scripts/upstream-tags.py` to confirm MCR tag discovery succeeds.
   - Check `https://mcr.microsoft.com/v2/playwright/tags/list` for any new stable Ubuntu codename suffix not yet matched by `STABLE_TAG_PATTERN` in `scripts/upstream-tags.py` (currently `noble|jammy|resolute`), and update `scripts/upstream-tags.py` and `README.md` if upstream added a new supported distro variant.
   - Keep `ARG PLAYWRIGHT_VERSION=v1.50.0-noble` (`Dockerfile`, `compose.example.yaml`, `test/run.py`) as the default baseline unless explicitly asked to raise it.

5. **GitHub Actions (`.github/workflows/build.yml`, `.github/workflows/publish.yml`) and Dependabot**:
   - Check referenced actions (`actions/checkout`, `jdx/mise-action`, `actions/upload-artifact`, `actions/download-artifact`, `docker/setup-buildx-action`, `docker/login-action`, `docker/build-push-action`) for newer non-prerelease major tags (`gh release list -R <owner>/<repo> --limit 5`). Review changelogs before bumping major versions.
   - Check `gh pr list --author app/dependabot --state open` and note any open Dependabot PRs superseded by the upgrade.

6. **AI instructions (`llm-ide-rules`)**:
   - Run `llm-ide-rules download`, then `llm-ide-rules ignores all` to refresh `instructions.md`, `commands.md`, and `.gitignore`.
   - Ensure repository-owned skills under `.agents/skills/` (including `.agents/skills/upgrade/SKILL.md`) remain tracked and are not removed.
   - Create the `docs(ai): updating instructions` commit if `instructions.md`, `commands.md`, or `.gitignore` changed.

## Usage updates

Skip patch bumps. Diff `pyproject.toml`, `uv.lock`, `mise.toml`, `Dockerfile`, `test/Dockerfile`, and `.github/workflows/` against `origin/main`.

For each minor, major, or action bump (including `ruff`, `pytest`, `cryptography`, `playwright`, `click`, `pyyaml`, and GitHub Actions), read the changelog for:

1. **Deprecations, replacements, or newly enabled lint rules** matching a call site in `runtime.py`, `scripts/`, or `test/` — fix them minimally in the same upgrade change without refactoring surrounding code.
2. **Improvements** that simplify existing workarounds or `TODO`s — apply clear low-risk improvements or call out tradeoffs in the PR description.

## PR description

Follow `.github/PULL_REQUEST_TEMPLATE.md` (`Motivation`, `Description`, `Screenshots / Test`, `Links`) with a Conventional Commit title (e.g., `chore(deps): upgrade tooling and python dependencies`). Include only notable tooling or behavior changes, a usage-edit table (when call sites changed), remaining security advisories (if any), and superseded Dependabot PR numbers.

## Validation and done

1. Run `just lint` (`uv run --locked ruff check .` and `uv run --locked ruff format --check .`).
2. Run `just test`.
   - On Linux hosts where `ufw` or `firewalld` blocks inbound traffic from the Docker bridge to ephemeral host ports, host-relay tests (`test_relay.py`, `test_browser.py`) time out while `test_entrypoint.py`, `test_managed.py`, and `test_chisel.py` pass. Never modify host firewall rules; report if local host-relay tests are blocked by the host firewall and verify full suite passage in GitHub Actions.
3. Push `upgrade/YYYY-MM-DD`, open the PR, and watch `gh pr checks --watch` until `Build and Test` passes (`Build and Publish Images` runs on `main`, schedule, or manual dispatch).

If `direnv`, `PATH`, `llm-ide-rules`, Docker daemon/auth, certificates, or secrets fail unexpectedly, stop and report immediately without attempting workarounds.
