# Project instructions

Read [README.md](README.md) and [CONTRIBUTING.md](CONTRIBUTING.md) before changing this repository. Follow the workflow for UI changes in CONTRIBUTING.md.

Keep application data and integration credentials in local storage. Use synthetic fixtures in all tests and in GitHub Actions. The bootstrap check covers the Git index and outgoing history. Read its findings before sending a branch.

| From | Command | Purpose |
|---|---|---|
| Repository root | `python -m unittest discover -s tests -p test_public.py` | Run publication tests with Python 3.12 |
| Repository root | `python tools/check_public.py` | Check staged paths, contents and Markdown link targets |
| Repository root | `python tools/check_public.py --history` | Check all commits on the current branch |
| Repository root | `python tools/check_cases.py fixtures/demo.jsonl` | Check the synthetic cases and their split |
| Repository root | `uv sync --frozen` | Install the locked Python environment |
| Repository root | `uv run --frozen pytest -q` | Run the suite with a disposable PostgreSQL test DB |
| Repository root | `uv run --frozen ruff check .` and `uv run --frozen mypy src` | Check Python source |
