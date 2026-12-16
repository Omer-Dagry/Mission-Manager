# Mission Manager: Reference

## Config: `<repo>/.missions/config.json`
The only source of repo-specific settings. **Every key must be present**; `null` means "off". There are no hidden defaults: `mm config-init` writes the template (`scripts/config.template.json`), `mm config-check` validates. `.missions/` is added to `.git/info/exclude`. Change values with `mm config dotted.key=value` (refused if the result is invalid) or by editing the file.

| Key | Meaning |
|---|---|
| `version` | `1` |
| `baseBranch`, `delivery` | branch missions start from and merge into; `pr` or `push` |
| `maxSessions`, `maxTests` | parallel workers; simultaneous `mm test` runs (`null` = unlimited) |
| `checkInSeconds` | how often `mm watch` looks for stopped threads (default 30, at least 10; a look is one or two t3 CLI calls and no model); `null` = no watcher and no check-in. The scheduled-task fallback always uses 15 minutes |
| `ignoreOverlap` | `true` = run lanes with overlapping areas anyway (expect conflicts) |
| `worktreeRoot` | folder for lane worktrees (relative = from the repo root). `mm config-init` fills `<home>/<repo>/worktrees`; home = `$MM_HOME`, else `<system drive>/mission-manager` (Windows) or `~/mission-manager`. Keep everything mm creates outside the repo under `<home>/<repo>/` (for example `CI` for `testIsolation.env` and `sweepDir` folders). Never a temp folder: `config-check` warns, because cleaners empty those |
| `envFiles` | untracked files copied into each new worktree (never read) |
| `cleanDirs` | build output folders, relative to the worktree (e.g. `app/build`), deleted when a mission merges or is parked and the lane worktree is kept. Only git-ignored folders with no tracked files; `[]` = keep everything |
| `dedupe` | `true` = after each `mm test` run, `duperemove` makes identical blocks across lane worktrees share disk space. Needs Linux, `duperemove` and `worktreeRoot` on btrfs or XFS; a failure is a `WARN` only |
| `tools` | full paths for `gh`, `acli`, `bash`, `t3`; `null` = on PATH (`t3`: then the desktop app's `~/.t3/bin`). For `bash` on Windows, `null` = the one that ships with git (never the WSL launcher) |
| `providers` | providers the user chose, by `providerInstanceId`. Asked on every new run; this is the last answer. Every `models.*` and `review.levels.*` entry must use one of them |
| `models.tiers.<name>` | `{provider, model, options}` for each worker tier; values from `orchestrator_capabilities` (`provider` = `providerInstanceId`) |
| `models.default`, `models.tierGuide` | tier used when unspecified; one line per tier on what it is for |
| `models.intake` | agent that checks the draft plan |
| `review.instructions` | repo file with review rules that add to the built-in criteria (and win where they differ), or `null` |
| `review.skills` | `{always, folders, auto}`. Paths: `~` expands; relative = from the main checkout; they must exist. `always` = SKILL.md files every reviewer reads and applies (name files, not skill names, so any provider can follow them). `auto: true` = the reviewer also applies the skills that fit the changed files (infrastructure, cloud, database, security, framework): those of its own session, plus those in `folders` (each a directory of `<skill>/SKILL.md`). `mm` writes the `folders` skills to `prompts/skill-catalog.md` (each folder once, then each skill's directory with the first sentence of its description; the first folder wins a name; `always` skills and the rules file are left out). Use `folders` for skill directories git ignores: a reviewer's own worktree does not contain them. Skills that want sub-agents run as separate passes in the one reviewer thread; the verdict protocol overrides a skill's report format; each review names the skills it used |
| companion skills (not config) | optional sibling folders of this skill's folder. `ponytail/SKILL.md` installed: every new worker prompt applies it (level full; ticket, repo rules and worker steps win). `ponytail-review/SKILL.md` installed: every reviewer reads it, added to `review.skills.always`. Not installed: prompts omit them |
| `codebase-memory-mcp` (not config) | on PATH: each new lane worktree is indexed, gets `.mcp.json` and `.claude/settings.local.json` (both added to `.git/info/exclude`), and the worker is told to use it. Not installed: nothing is written |
| `review.levels.<name>`, `review.default`, `review.levelGuide` | reviewer agents, the default, and how a worker chooses |
| `review.isolation` | `worktree` = the reviewer thread gets its own t3code worktree; `shared` = it runs in the project root and reviews from the diff |
| `review.maxRounds`, `review.selfTag` | rounds before escalating; prefix on every worker comment |
| `jira` | `null` = not ticket-backed, else `{siteUrl, jql, label, doneOnMerge, statuses}`. `jql` uses `{project}`. `doneOnMerge`: `worker`, `manager` or `automation`. `statuses.{start,review,done}`; `null` = no transition |
| `testCommand`, `analyzeCommand` | run from the worktree; analyze runs during `mm rebase` (`null` = none) |
| `testTimeoutMin` | wall-clock limit of one test run (queue time excluded); `0` = none |
| `minFreeRamGb`, `ramWaitMaxMin` | wait for free RAM before a run; `0` = off |
| `testIsolation` | `null`, or the block below: keeps parallel runs from sharing ports and stack names |
| `suiteSelection` | `null`, or `{script, alwaysFull, neutral, suites: [{skipArg, paths}], waiver}`: on a full non-baseline `mm test`, a suite whose `paths` regex matches no changed file (diff against `origin/<base>`) gets its `skipArg`, if `script` declares that switch. Nothing is skipped when a changed path matches `alwaysFull`. A path matching neither a suite nor `neutral` runs every suite except those with `ownPathsOnly: true` (frontend, emulator). Override: `--all-suites` |
| `testStoppedEarlyRegex` | optional, `null` = off. A line of test output matching it (multiline regex) means the script gave up before running every stage: a baseline then excuses nothing |
| `emulator` | `null`, or the block below: one Android emulator machine-wide, owned by `mm` |
| `conflictResolver` | `null`, or `flutter-l10n` (auto-resolves translation-file-only rebase conflicts) |
| `compileCheckHint` | the compile-only command workers may run while tests are paused |
| `workerInstructions` | repo files every worker must read |
| `workerNotes` | short free-text rules added to every worker prompt |
| `removeBindMountContainers` | `true` = remove containers mounting a worktree before deleting it |

```json
"testIsolation": {
  "match": "<substring of commands that need isolation>",
  "args": [{"flag": "--port-offset", "value": "{portOffset}"}, {"flag": "--project", "value": "{project}"}],
  "project": "myapp-test-{lane}",
  "ports": [3000, 5432], "portStep": 100,
  "env": {"MYAPP_CI_ROOT": "X:\\myapp-ci"},
  "sweepDir": null
}
```
A flag already in the command is not added again. `mm` runs `docker compose -p <project> down -v` (containers and volumes) when it kills a run on timeout (unless the command has `testIsolation.keepStackArg`, an optional switch such as `--keep-stack`) and when it removes a lane's worktree. `ports` are the base ports the test stack binds; each run leases an offset where all are free (`[]` = no leasing). An `env` value already exported wins, except `PATH` (configured entries go first) and `JAVA_HOME` (configured value wins). `sweepDir` (may use `{project}`): processes running from it are killed after a run.

```json
"emulator": {
  "avd": "<AVD name>", "serial": "emulator-5554", "androidSdk": "<SDK folder>",
  "headless": false, "memoryMb": null, "noSnapshot": false, "gpu": null, "logOutput": true,
  "bootMaxMin": 4, "idleCloseMin": 5, "timeoutMin": 40,
  "match": "<substring of commands that may use it>", "unlessArgs": ["<flags meaning it is not used>"],
  "skipArg": "<flag added when the mission does not need it>",
  "waiver": "<sentence the PR must then contain>",
  "areaRegex": "<areas that need it>", "textRegex": "<ticket text that needs it, when areas are unknown>"
}
```
Launch flags: `mm` always boots with `-avd <avd> -no-audio`, plus these:

| Key | Effect | To save host RAM |
|---|---|---|
| `memoryMb` | `-memory <n>`: guest RAM, overriding the AVD's `config.ini` (`null` = leave it) | `2048`; `3072` if the system UI or tests get flaky |
| `noSnapshot` | `true` → `-no-snapshot` (no Quick Boot load or save, so every boot is a cold boot; allow for it in `bootMaxMin`); `false` → `-no-snapshot-save` | `true` |
| `gpu` | `-gpu <mode>` (`null` = the AVD's own); see `emulator -help-gpu`. A software renderer trades CPU time for host GPU buffers | `swiftshader_indirect` or `swiftshader` |
| `headless` | `true` → `-no-window`, for automated runs that need no screen | `true` |
| `logOutput` | `false` → the emulator's stdout and stderr go to the null device; `true` → to `logs/emulator-<stamp>.log`. Turn on to diagnose a failed boot | `false` |

A mission needs the emulator when `areaRegex` matches an area (`textRegex` on title and goal if it has no areas). Override: `mm set <KEY> emulator=true|false|auto`.

## State: `.missions/state.json` (schema 3)
Written only by `mm` (atomic, locked). Never read into context; use `mm status`. Holds `source`, `draining`, `doneKeys`, `missions`, `lanes`.
- Mission: `id, jira, title, goal, areas, blockedBy, links, base, tier, lane, status, branch, attempts, summary, pr` (+ `emulator` override).
- Lane: `id, queue, current, worktree, worker{threadId, tier, mission}, workersUsed, missionsDone, hold`.
- Status: `pending → running → merged`. Side: `failed`, `blocked`, `orphaned`, `waiting_user`, `waiting_limit`, `partial_retry`, `awaiting_tests`, `abandoned` (via `mm set`).
- `doneKeys` = merged (or abandoned with `--unblock-dependents`); blockers resolve against it.

## Plan (`mm init --plan` / `mm add --plan`)
```json
{"source": {"type": "doc"},
 "config": {"providers": ["<providerInstanceId>"], "baseBranch": "develop", "delivery": "pr", "maxSessions": 3},
 "doneKeys": [],
 "missions": [{"id": "ABC-12", "title": "…", "goal": "<description + acceptance criteria in full>", "areas": ["src/api"],
               "blockedBy": [], "links": [], "tier": "medium", "lane": "L1"}],
 "lanes": [{"id": "L1", "queue": ["ABC-12"]}]}
```
`config` = per-run choices laid over `config.json` by `init` (ignored by `add`). `config.providers` is required by `init`. `lanes` optional. Blockers must be earlier in the same lane or in `doneKeys`. Every mission needs a non-empty `goal`. No `tier` → `models.default`.

## `.missions/` folders
| Path | Use |
|---|---|
| `config.json` | repo config |
| `manager-thread` | the t3code thread managing the run (`mm manager`) |
| `state.json` | run state |
| `plan.draft.json`, `intake-tickets.json`, `intake-review.json` | intake |
| `prompts/` | rendered worker, resume, reviewer and intake prompts |
| `reports/<KEY>.md` → `reports/ingested/` | worker's final report; waiting to be ingested, then history |
| `status/` | heartbeat, review state, test baseline per mission |
| `tested/<sha>` | test proof: the full test command passed on that commit (see Delivery gate) |
| `hooks/<lane>/` | the lane worktree's git hooks (guard + shims for the repo's own hooks) |
| `locks/`, `logs/`, `archived/` | test and emulator locks, logs, archive |

## Manager commands
Global: `--dry-run`, `--repo <path>`. Exit `0` ok, `1` handled failure, `2` bad call. Manager commands refuse inside a lane worktree.

| Need | Command |
|---|---|
| Config | `mm config-init` · `mm config-check` · `mm config key=value … [--unset key]` |
| Intake | `mm intake (--project K \| --jql Q \| --keys A-1,A-2) --providers p,q [--base b] [--delivery d] [--max-sessions N] [--test-command c] [--out f] [--no-review]` → `mm intake-apply` |
| Init / append | `mm init --plan f` · `mm add --plan f` |
| Managing thread | `mm manager [--thread id]` |
| A worker reported, or its thread failed | `mm done KEY [--error "…"]` |
| Watcher | `mm watch start\|stop\|status` (`mm` starts it itself; `run` is the process) |
| Find stopped threads | `mm sync` (looks statuses up and continues what it can) → `mm sync threadId=status …` only for `CHECK` lines |
| One full pass | `mm tick [--no-dispatch]` |
| Overview | `mm status` |
| Piecewise | `mm scrub` · `mm ingest` · `mm next` · `mm dispatch K [--branch b] [--force]` |
| After a call | `mm record K --thread t` (after a launch) · `mm record K --failed "…"` |
| Resume | `mm resume K --kind retry\|decision\|limit\|stuck [--answer "…"] [--fresh]` |
| Prompt only | `mm prompt K --kind new\|retry\|retry-new\|decision\|limit\|stuck [--answer …]` |
| Change mission | `mm set K goal="…" tier=… areas=a,b blockedBy=… resumeAt=<iso> emulator=true\|false\|auto status=pending\|blocked\|abandoned [--unblock-dependents]` |
| Re-lane | `mm move K... --lane id [--new] [--first \| --after K]` |
| Branch sweep | `mm prune [--local-only \| --remote-only] [--limit N]` |
| Goodnight | `mm drain on\|status\|finish\|off` |
| Upgrade old state | `mm migrate` (schema 2 → 3; refuses while missions are in flight; backs up first) |

## Worker commands
Run inside the lane worktree (refused elsewhere). Full call is in the worker prompt.

| Need | Command → output |
|---|---|
| Ticket | `mm jira K start\|review\|done [--pr url]` → `OK` / `SKIP` / `ERR` |
| Commit | `mm commit K -m "type(scope): desc" [-b body] [--trailer "…"]… [-- paths]` |
| Tests | `mm test K [--baseline\|--compare] [--emulator\|--no-emulator] [--all-suites] [--timeout-min N] [--no-isolate] [-- cmd]` → `PASS` / `FAIL` / `TIMEOUT` / `BASELINE …` / `QUEUED` / `LOCK` |
| Emulator | `mm emulator ensure [--key K]` |
| Rebase | `mm rebase K [--reason …] [--no-push]` → rebase, resolver, analyze, tests vs baseline; PR open and head moved → force-with-lease push, comment, new review request. `ESCALATE` on an unresolved conflict |
| Open PR | `mm pr K --title … (--body … \| --body-file f) --tests "…" [--level L]` → push, PR, tests comment, ticket to review, review request |
| Ask for review | `mm review request K [N] [--level L] [--new-reviewer]` (refused while the current reviewer thread is still running) → launches the reviewer or messages the same one; else `LAUNCH REVIEW {json}` / `SEND REVIEW {json}` + `mm review record K --thread t` after a launch |
| Judge PR | `mm review check K` → `APPROVED` / `CHANGES` + `THREAD …` / `CONFLICT` / `PENDING` / `BLOCKED` / `RETURNED` / `OVER` / `MERGED` / `NONE` |
| Reply / comment | `mm review reply K <thread>... --fixed "t" \| --declined "t" \| --batch f.json` · `mm review comment K "text"` |
| Merge | `mm review merge K [--summary … --areas … --tests … --notes …]` (refuses unless `APPROVED` and the PR head is proven) |
| Translation conflict | `mm l10n-resolve K` (only with `conflictResolver: "flutter-l10n"`) |
| Push mode | `mm push K` (refuses unless HEAD is proven) |
| Report | `mm report K --status merged\|failed\|needs_decision\|partial\|awaiting_tests --summary … --areas a,b --tests … [--notes …] [--question …]` → writes the report and messages the manager (else prints `SEND MANAGER {json}`) |
| Heartbeat | automatic (`mm hb K <phase> [pr]` as a fallback) |

## Delivery gate
A commit reaches the base branch only with a test proof. `mm test` writes it when the full `testCommand` ran on a clean tree (untracked files included), HEAD and tracked files did not change during the run, and it passed. A failing run still counts when it only fails the way the base branch does: the `--baseline` was taken on a clean commit of `origin/<base>`, the exit code is the same, the run names failing tests and none is new; it prints `PASS only failures the base branch already has` and exits 0. A focused command never counts; a later failed full run on the same commit withdraws the proof.

Required by `mm push`, `mm review merge` (the PR head, pinned with `--match-head-commit`), `mm report --status merged`, and in push delivery by the lane's `pre-push` hook. Tests paused → merging and pushing are refused even with an earlier proof. Limits: the hook cannot see `gh pr merge` or `git push --no-verify` (both forbidden to workers), and a PR that is behind its base is proven on its own head, not on the rebased result.

## Threads
Every worker, reviewer and intake reviewer is a top-level t3code thread (`t3_thread_launch`), never a delegated subagent. Workers bind to their lane worktree (`existing_worktree`). A top-level thread wakes nobody when it ends, so:
- workers and the intake reviewer message the manager thread; reviewers message their worker thread;
- `mm watch` (or a manual `mm sync`, which also takes `threadId=status` pairs) finds stopped ones. Active: `preparing queued starting running waiting`; a thread with background work counts as `waiting`. Stopped: `idle completed interrupted failed cancelled rolled_back`. A worker is fine while its reviewer is active. After 3 stops in a row it asks the user (the watcher ends a run of stops only after 10 minutes of healthy looks; a manual `sync` that finds the mission working ends it at once).
A stopped thread is continued with a message (`mm resume`, or `mm sync` itself) and keeps its context.

### t3code CLI
`mm` runs `t3 thread send`, `t3 thread show` and, for `review.isolation: "worktree"`, `t3 thread start --worktree origin/<base> --branch mm/review-…` (after `git fetch`). The CLI signs in to the running t3code server; no model is involved. Message text goes on stdin, and any other argument containing shell characters is refused (on Windows the CLI is a batch file). It cannot start a thread in an existing folder, so the other launches stay `LAUNCH` lines. Failure → `WARN` plus the `LAUNCH`/`SEND` line. A timeout may mean it worked: a send says to read the thread first, and a reviewer launch asks to look for the thread by title instead of printing a second launch. `--dry-run` never calls it.

### Watcher
One detached Python process per repo (hidden console on Windows; record `.missions/watch.json`, log `.missions/logs/watch.log`). Each look: nothing live (no mission `running` or `waiting_limit`, no pending report) → it exits. Otherwise it reads the statuses through the t3 CLI and judges them like `mm sync`. Statuses come from one `t3 thread list` of the repo's project, plus a `t3 thread show` per thread outside it. A finding counts only if still there on the next look, 90s later at most. A stopped reviewer, or a worker its reviewer did not wake, gets a message directly; anything else is one message to the manager thread, held back while that thread is busy. Each finding is told once, repeated hourly, 3 times at most (a thread that ran again is a new finding). Unreadable statuses and failed sends are tried again on later looks. If `.missions/state.json` disappears while it runs (the repo or folder deleted, a temp folder cleaned), that is an alarm, not a stop: it messages the manager thread, whose id it read at start, once, and exits. Only `mm watch stop` and a finished run end it quietly. A worker prompt carries the manager thread id too, for the case where mm itself can no longer run. It loses nothing when killed: `dispatch`, `resume`, `tick`, `done` and `sync` start a new one when the old one is dead. It runs the skill code it started with, so stop it after updating the skill.

## Review verdict
All of: a PR comment or `COMMENTED` review body newer than the review request, not starting with `selfTag`, whose first line is exactly `Approved <sha>` (case-sensitive, 7+ hex) matching the current head; zero unresolved threads; checks green or none. A changed head voids an approval.

## Safety limits
The lane worktree's `pre-push` guard refuses: pushing to the base branch (PR delivery), deleting a remote branch, and non-fast-forward pushes to anything but the checked-out branch. Existing repo hooks still run. It enables `extensions.worktreeConfig` in the repo; the main checkout's hooks are unchanged.
**It is not a sandbox.** It cannot stop local commands such as `git reset --hard` or `git clean`, and `git push --no-verify` skips it. Workers run with the manager's t3code permissions. Branch protection on the remote is the real backstop for the base branch.

## Locks
`mm test` takes up to `maxTests` slots (`locks/tests[-k].lock`); a dead holder's lock is taken over at once. Emulator runs take a test slot and one device lock together or neither (`locks/emulator.lock` for the emulator or the first of `emulator.device.serials`, `locks/device-<serial>.lock` for each further one; `device.only: true` forbids the emulator). A physical device does not count to `maxTests`: the slot is freed once the output matches `emulator.device.localDoneRegex` (only the device stage left), and a command without `emulator.match` takes none, so a queued run holds nothing; then they boot the emulator, wait for RAM and lease ports. An emulator `mm` booted is closed after `idleCloseMin` idle; one it did not boot is never closed.
