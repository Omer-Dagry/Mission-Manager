# Mission-Manager

An agent skill that splits a batch of work into missions and runs them through parallel [t3code](https://t3.codes) threads: one worker thread per mission in its own git worktree, with an independent reviewer thread per pull request. Threads keep their context across usage limits and restarts. Works with any provider and model configured in t3code.

- Manager instructions: [SKILL.md](SKILL.md)
- Config, commands and safety limits: [reference.md](reference.md)
- Worker and reviewer prompts: [scripts/templates](scripts/templates)

## Requirements
Python 3.11+, git, GitHub CLI (`gh`), and `acli` for Jira-backed runs.

## Install
Put this folder where your agents look for skills, as `mission-manager`. For example `~/.agents/skills/mission-manager`, with a junction or symlink from `~/.claude/skills/mission-manager` for Claude. Workers and reviewers only need to read files from this folder; the manager is the one that loads the skill.

Each repository needs its own `.missions/config.json` (`mm config-init`).

Optional: install [ponytail](https://github.com/DietrichGebert/ponytail)'s `skills/ponytail` and `skills/ponytail-review` folders next to this one. Workers then code with the first, reviewers review with the second.

## Tests
```
cd scripts
python -m unittest discover -s tests
```
