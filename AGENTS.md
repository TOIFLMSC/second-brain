# Project instructions

Read [README.md](README.md) and [CONTRIBUTING.md](CONTRIBUTING.md) before changing this repository. Follow the workflow for UI changes in CONTRIBUTING.md.

Keep application data and integration credentials in local storage. Use synthetic fixtures in all tests and in GitHub Actions. The bootstrap check covers the Git index and outgoing history. Read its findings before sending a branch.

| From | Command | Purpose |
|---|---|---|
| Repository root | `python -m unittest discover -s tests -p "test_public[._]*py"` | Run publication tests with Python 3.12 |
| Repository root | `python -m tools.check_daily origin/main` | During development, check the index and commits since a confirmed published ancestor |
| Repository root | `python tools/check_public.py --release` | Before publication, scan the index and all reachable commits together, once per final revision |
| Repository root | `python tools/check_public.py` | Check staged paths, contents and Markdown link targets |
| Repository root | `python tools/check_public.py --history` | Check all commits on the current branch |
| Repository root | `python tools/check_cases.py fixtures/demo.jsonl` | Check the synthetic cases and their split |
| Repository root | `uv sync --frozen` | Install the locked Python environment |
| Repository root | `uv run --frozen pytest -q` | Run the suite with a disposable PostgreSQL test DB |
| Repository root | `uv run --frozen ruff check .` and `uv run --frozen mypy src` | Check Python source |

## Second Brain release workflow

Use one combined release scan for an unchanged index and HEAD. The separate index and history commands above are for diagnostics. If staging or HEAD changes, repeat the combined check. Daily results never replace a release check.

The owner has authorized the standard release workflow for completed changes to this project. Start from the current main of TOIFLMSC/second-brain and isolate unfinished work. Check the working version, pending files, dependencies, migrations, and actual launch paths before editing. Record a recoverable source snapshot before reconciling copies. Account for untracked files explicitly. Keep local profiles, live data, private configuration, credentials, sessions, generated bundles and machine-specific launchers outside public Git.

Use a feature branch and a pull request to main. Run the tests in this file and README, including isolated PostgreSQL, the client build and browser scenarios where applicable. Check the staged content and outgoing history with tools/check_public.py. Request an independent review in a separate project chat. Address findings and repeat affected checks and review on the final SHA. When the current PR head has passed review and all required CI checks, merge that exact head without another routine confirmation. Verify the resulting main and its push CI.

A merge alone does not update the running services. Use the established release procedure, preserve the previous working packages and current data, rehearse rollback, and verify the active versions and affected workflows after deployment. Record the commit, package identities, checks and any pending component. Do not release from a dirty checkout or treat uncommitted changes as the permanent release record. A code release does not authorize real test deliveries, use of private material, new external processing or changes in access. Honor narrower owner instructions.
