# Contributing

Use an isolated branch and synthetic fixtures. For each change, capture the expected behavior and a check that proves it. Run the commands in [README.md](README.md) from the repository root and include the actual results in the pull request.

Before pushing, inspect the staged diff and all outgoing commits. For an existing branch, use `python tools/check_public.py --history --since <published-ancestor>`. Use `--history` for the first publication. Keep private plans, datasets, session files, working notes and tool accounts outside Git.

For changes to any user interface, including Web, Telegram and Dot, first write the requirements. Use `ui-research` to compare relevant interfaces, document sources and choose a direction before preparing versioned design mockups. Include empty and error states, the intended screen sizes and the keyboard path where applicable. Review the mockups with `unslop-anything review`, revise the designs and run `unslop-anything follow-up`. Repeat until the design review has no open findings. Implement from the reviewed mockups and exercise the route in the running interface. A substantial design change goes through the mockup review again.
