---
name: mission-manager
description: Use when a batch of work (Jira tickets, or a requirements doc) must be split into coding tasks and run through several parallel background Claude sessions in separate git worktrees, or when resuming, continuing, or checking on such a run, including driving its PRs through the t3code review loop to merge.
---

# Mission Manager

You = **manager**, main session. Workers = background sessions (`claude --bg`) in lane worktrees. **Worker owns mission end to end**: Jira ticket, code, tests, commits, rebase, PR, t3code loop, merge. Manager owns intake, lanes, scheduling, session reuse, state, user talk, escalations. Worker reports only at end (`merged`/`failed`) or to ask user (`needs_decision`).

**State file = only truth.** All reads/writes via `mm`. Never read/parse/edit `state.json` or reports by hand.

**`mm`** = `"<python 3.11+>" "<skill folder>/scripts/mm.py"`. Output = tagged lines (`OK REPORT ASK TODO WARN ERR`). Act on every `TODO`/`ASK`. `--dry-run` on mutating cmds. Commands: `reference.md`.

**Keep state small.** `mm scrub` (inside `tick`) archives merged/abandoned missions + finished lanes → `.missions/archived/`. Merged keys stay in `doneKeys` + lane `missionsDone` (SUMMARY/AREAS for dependents). Failed missions stay until user decides (`mm set <KEY> status=abandoned [--unblock-dependents]`).

## Style

First action each invoke: activate caveman (Skill `caveman:caveman`, full) if off. Whole run, manager + workers.

- Chat short, fragments. No pleasantries, no restating known info.
- One line per event this turn (report, notification, flag, dispatch): `Lane <n> - Ticket <KEY> - PR #<N> - <state, 1-4 words>`. No PR yet → drop it. `L1` → `Lane 1`.
  `Lane 1 - Ticket ABC-2 - PR #5 - Merged` · `Lane 3 - Ticket ABC-9 - Needs decision` (then `AskUserQuestion`) · `Lane 4 - Ticket ABC-3 - Usage limit, resume 14:00` · `Lane 1 - Ticket ABC-8 - Started`
- Only what's new. No recap, no old tickets, no file/commit lists, no queue unless asked (`mm status`).
- Turn = event lines, then what needs user. Nothing else. Details → state, PR, Jira.
- Questions: one `AskUserQuestion`, short options, recommended first.
- Code, commits, PR text, reports: normal + exact.

## Vocabulary

- **Mission** = one ticket → one branch → one PR/push.
- **Lane** = ordered queue of connected missions, ONE worktree, one mission at a time. Lanes parallel.
- **Slot** = lane with mission in flight (incl. waiting on t3code). Max `maxSessions` (default 3) = implementation lanes. Test runs capped separately by `maxTests`.
- **Escalation** = worker stops `needs_decision`; manager asks user, resumes worker.

## Phase 0 — State

`<repo>/.missions/state.json`; `mm init` adds `.missions/` to `.git/info/exclude`.
- **Exists** → `mm tick` (scrub + reconcile + ingest + dispatch all ready lanes). `ERR … schema v1` → `mm migrate` first. `ORPHANED` → inspect worktree + PR before re-dispatch.
- **Missing** → `mm intake`, fill gaps, **show lane/mission table, get approval**, `mm init --plan <file>` (validates lanes, blockers, models, base on remote).

### Base branch
`<base>` = branch missions cut from, rebase onto, PR into. Never assume `main`. Once per run, before dispatch:
1. Propose main checkout's branch (detached → `git symbolic-ref refs/remotes/origin/HEAD`).
2. Confirm with user. Store `config.baseBranch` (mission may set own `base`).
3. Must exist on remote (`git ls-remote --heads origin <base>`). Local-only → ask push first; no silent fallback.
4. Dirty main checkout on `<base>` → leave alone; worktrees branch from `origin/<base>`.

### Delivery
Ask **once per run** with approval: **PR + review loop** (recommended) or **push to `<base>`**. `config.delivery` = `pr`|`push`. Never per mission. Change mid-run → update state, tell workers on next resume. `push` refused (protected) → escalate.

### Parallel lanes
`config.maxSessions` (int ≥ 1) caps concurrent workers; extra lanes wait. User named number → use it. Else ask once in same approval: `3 (Recommended)`, `2`, `4`, Other (recommend `min(3, lanes)`). Mid-run: `mm config maxSessions=N`. Lowering never stops running workers (`WARN … in flight > maxSessions`). Stop all dispatch = `mm drain on`, not 0.
**Test concurrency is separate:** `config.maxTests` (int ≥ 1, or null = unlimited, default) caps simultaneous `mm test` runs across all lanes (counting semaphore, `locks/tests[-k].lock`); extra runs queue (heartbeat `testing`). May be bigger or smaller than `maxSessions` (e.g. `maxSessions=10 maxTests=3`: 10 lanes implement, ≤3 test at once). Legacy `serializeTests=true` = `maxTests=1`; `maxTests` wins. Ask in same approval: `maxTests` (recommend 2-3 on one machine; test stacks = docker + ports, heavy). Mid-run: `mm config maxTests=N` (`null` = unlimited); takes effect on next test start.
**Emulator: exactly ONE machine-wide** (`emulatorAvd` Test_Phone / `emulatorSerial` emulator-5554), owned by `mm`: emulator gates run one at a time (`locks/emulator.lock`, taken before the test slot), `mm test` boots/waits via `mm emulator ensure` (refuses while any other emulator/qemu runs). **Idle close (RAM):** an emulator `mm` booted is closed by `mm` after `emulatorIdleCloseMin` (5; 0 = off) with no emulator/boot lock and no host process driving it; emulators `mm` did not boot are never closed. Neither manager nor workers start/stop/kill emulators by hand. `WARN N emulators running` in `mm status`/`tick` → tell the user, let them pick which to keep; never kill one yourself.
**Emulator lane only for frontend tickets** (owner waiver): mission `frontend` (from areas: `src/frontend`, `tests/frontend`, `lib/`, `*.dart`; override `mm set <KEY> frontend=true|false|auto`; intake writes it, check it in the lane table `KEY[tier,fe]`). Non-frontend → `mm test` adds `-SkipUiTests` itself (no emulator lock/boot) and the worker's PR body + `--tests` must say "Emulator integration skipped with the repo owner's explicit permission (non-frontend ticket)". Worker finds it touches Flutter after all → its NOTES say so; `mm set <KEY> frontend=true` (worker uses `mm test --emulator` meanwhile).

### Intake
- **Jira:** `mm intake --project <KEY> [--jql … | --keys A-1,A-2] [--base b] [--test-command c] [--max-sessions N] [--no-review]` (acli). Default set: unassigned or mine, To Do, no epics. Does: ticket fetch (ADF → goal text), hard-link lanes (Blocks / relates / parent↔subtask, blockers first), `blockedBy`, `doneKeys`, keyword guess of model + areas, then **headless Sonnet 5.5 high-effort review session** (read-only, repo cwd) that checks real repo dirs for `areas`, picks model tier, groups same-file missions into one lane. Writes `.missions/plan.draft.json`. Lines: `SKIP` blocked by outside non-done ticket · `REVIEW` changes + cost · `SOFT` shared area across lanes · `WARN` (reviewer failed → guesses kept; empty description). Live/archived keys excluded → same cmd feeds `mm add`.
  **Manager still:** ask user base + delivery + `maxSessions` + `maxTests` + test command, show table, `mm init --plan` (or `mm add --plan`).
- **Requirements doc:** read, split into missions yourself.
- **Jira writes = worker only**, own ticket, via `mm jira <KEY> start|review|done`. Manager reads only (+ `mm dispatch` adds label `mission-manager`). Failed `mm jira` in report NOTES → run same cmd from main checkout.

### Lanes
Union-find: hard link (blocks / is blocked by / relates / parent↔subtask) → same lane, blockers first · overlapping `areas` → same lane (no file collisions, shared context) · rest → own lane. Epic membership ≠ link. After a worker reports real `AREAS`, lanes now overlapping → hold later lane's next mission until other's current `merged`.

- **Re-lane:** `mm move <KEY>... --lane <id> [--new] [--first | --after <KEY>]`. Only `pending`/`blocked`. Refuses if blocker order breaks. Empty source lane closed. `--dry-run` first.
- **Add batch mid-run:** intake + approval, `mm add --plan <file>` (`--dry-run` first). Appends only; never touches in-flight. Plan `config` ignored. Rejects live/done/archived ids and blocker cycles.
- `mm init` makes `.missions/{events/<lane>/done,reports,status,locks,archived}`. Manager only.

### Worker model
Cheapest that can do the job (workers burn most usage).
| Tier | Model | For |
|---|---|---|
| Haiku | `claude-haiku-5-5` | mechanical: config/static edits, copy/l10n, docs, renames, obvious one-file fixes, tests for working code |
| Sonnet (default) | `claude-sonnet-5-5` | typical features: UI screen, CRUD on existing pattern, migration+repo+logic mirroring sibling, test suites |
| Opus | `claude-opus-5-5` | complex only: new cross-cutting engine, security/auth/RBAC/tenancy, concurrency/transactions/quotas, tricky algorithms, wide refactors |

Per mission (`missions[].model`), shown in table; reviewer picks, user confirms. Model change between missions = new session. Wrong pick cheap: retire session, restart mission on other model. Default `config.workerModelDefault`; honour user-named model.

## Phase 1 — Scheduling

`config.draining` → no dispatch. Lane **dispatchable** when current mission `merged` (or none), next's blockers all `merged`, not `held`, slots < `maxSessions`. `mm tick` = scrub + reconcile + ingest + next + dispatch. Piecewise: `mm next` → `DISPATCH <lane> <KEY> model= reuse=` / `HELD` / `WAIT`; then `mm dispatch <KEY>`. **Never queue several missions into a session**; next only after `merged`.

## Phase 2 — Dispatch

`mm dispatch <KEY>` does whole handoff, one `OK` line. Refuses: lane not ready, slots full, area overlap with in-flight, draining. Adds Jira label (`WARN` on fail, never blocks).

### Reuse rule (`mm dispatch` / `mm reuse`)
Reuse only if **all**: (1) connected: shares `areas` or Jira link with just-finished mission; (2) same model as `lanes[].session.model`; (3) context < `reuse.maxContextTokens` (80000; last usage `input+cache_read+cache_creation`; no transcript → new; fresh session ≈ 56K). First fail → new session. **Never compact**, never `--resume … --model` fork. Retire = `claude stop` + `claude rm` (logged `sessionsUsed` + `retiredReason`; worktree stays). Dirty worktree → `TODO ask user`, never deleted.

### What dispatch runs
1. New lane: `git fetch` + `git worktree add --detach <worktreeRoot>/<lane> origin/<base>`; copy `config.envFiles` (never read). Missing env file → `WARN` (docker compose fails, old container keeps serving = 404s on new endpoints).
2. New session: render `scripts/templates/worker.txt`, `claude --bg -n <lane>-<KEY> --model <m> --permission-mode auto --add-dir <repo>/.missions --disallowedTools <deny> -- <prompt>`. Verify transcript model (`WARN model mismatch` → retire + relaunch). **Always `auto`** (`acceptEdits` blocks every shell cmd). Options frozen at launch; wrong mode → stop, `rm`, relaunch.
3. Reused session: wait until really stopped (stop is async; early resume = silent *copy*), `claude --bg --resume <uuid> <prompt>`, **no other flags**. Copy detected → removed → `ERR`.
4. Record: mission `running`, branch `<type>/<KEY>-<kebab>`, lane session. `mm record` = manual fallback.

Worker git authority: own branch/PR only (branch, add, commit, fetch, rebase, push, PR ops). Deny list blocks force-push w/o lease, push to `<base>` (pr), `reset --hard`, `clean`, `worktree`, `rebase -i`, `gh pr merge --admin`. Manager never commits on worker branch.

## Phase 3 — Waiting and events

Run `mm watch --tick` in background (`run_in_background: true`). Waits for final report (`REPORT <keys>`), a lane whose last activity (heartbeat / transcript / running tool) just passed `stuckIdleMin` (idle) or `staleBusyMin` (busy) (`STUCK <keys>`), or 10 min (`TIMEOUT`), then runs whole wake-up. Exit re-invokes you with everything applied: act on `TODO`/`ASK`/`ERR`/lane flags, restart watcher. Never poll foreground.

Wake-up lines:
- `merged` → mission archived, `doneKeys`/`missionsDone` updated, session stopped, overlap re-checked (`HELD by …`), empty lane → worktree removed (dirty → kept + `TODO ask`) + lane archived, local branch deleted, sibling nudge runs. Jira already Done via worker (`doneOnMerge: "worker"`); `TODO jira … Done` only if `"manager"`.
- `failed` → Failures. Dependents `blocked`.
- `needs_decision` → Escalation (`ASK:`).
- `partial` + usage-limit evidence (NOTES or session log) → `waiting_limit`, usage-limit row. Other `partial` (memory kill, test lock, env down) → `partial_retry` (keeps slot), Failures row, `mm resume <KEY> --kind retry`; never ask the user for a reset time.
- `ERR` (bad report / unknown key) → report left, nothing changed; read, fix or ask.
- Lane flags: `STUCK` (idle/stopped, no report, last activity > `stuckIdleMin` (20); shows log tail; `LIMIT` → usage-limit row, else Failures) · `STALE busy` (no heartbeat, transcript growth or running tool for > `staleBusyMin` (15)) → likely permission prompt or hang, tell user `claude attach <id>` · `ORPHANED` → inspect worktree + PR · none (idle + fresh `in_review`) = waiting on t3code, fine.

**Sibling nudge** (after each merge; `mm nudge` re-runs): other in-flight PRs `CONFLICTING` → `{"type":"rebase","reason":"<KEY> merged"}` into that lane's events dir; worker wakes, fixes itself. Only time manager writes events. `mergeable=UNKNOWN` → `mm nudge` later.

**Branch sweep:** `mm prune [--dry-run]` deletes local+remote branches of merged PRs (mission-shaped, tip == merged head, not checked out, not live). Merge flow already cleans its own.

## Tests paused (owner switch `.missions/tests-paused`)

While the file exists: dispatch continues; workers implement, run NO tests (compile-only check allowed), commit, `mm rebase` (skips analyze/tests), `mm pr` (note "Tests not run: paused by the repo owner; the full test run is deferred." added), one review loop fixing every finding except "tests not run / no verification evidence" (declined "deferred by owner"), then report `awaiting_tests`. Merging is refused. Ingest parks it: session stopped, branch + PR kept, Jira untouched, no slot, no area hold, lane worktree detached to fresh `origin/<base>` if clean, lane moves on; `blockedBy` dependents stay blocked. Never treat `awaiting_tests` as an escalation or merged. `mm status` → `AWAITING …`. Owner lifts the pause (deletes the file) → per mission, when a slot is free and its lane idle: `mm resume <KEY> --kind decision --answer "tests are back: run them, finish review, merge"`.

## Goodnight (user writes "goodnight")

1. `mm drain on` (no intake, no dispatch). 2. Running workers finish end to end; nudges continue; escalations still asked. 3. Each wake: tick/status, then `mm drain status` → `ACTIVE …` | `DRAINED` (nothing `running`/`orphaned`/`waiting_user`/`partial_retry`; `waiting_limit` = parked, listed). 4. `mm drain finish` (refuses unless drained): removes idle clean worktrees, retires sessions, clears events, scrubs, resets `draining`, prints handoff. 5. Chat = paste its output as-is, no recap.

## Escalation

Worker writes `needs_decision` and stops when: much bigger change than ticket (unrelated migration, cross-module refactor, shared API contract) · open product/architecture choice · over `review.maxRounds` or declined thread returns · merge refused for non-l10n conflict / branch protection / unfixable checks · force-push besides `mm rebase` · t3code unreachable or silent past `timeoutMin` · tests failing after 2 fix rounds with cause outside scope (else `failed`).

`QUESTION:` = decision, options, worker's pick. `mm ingest` → `waiting_user` (keeps slot). One `AskUserQuestion`, then `mm resume <KEY> --kind decision --answer "<a>"` (same session, no flags). Scope change → `mm set <KEY> goal="…"`; Jira ticket only if user says.

## Phase 4 — Worker delivery (contract; full steps in `worker.txt`)

Workers use `mm` worker cmds only. Heartbeats automatic.
0. `mm jira <KEY> start`. `ERR` → retry once, continue, note in NOTES (Jira never blocks code).
1. Implement; `mm test <KEY>` (`--baseline` first on fresh branch, `--compare` later). Check `git diff` for debug leftovers/out-of-scope.
2. Atomic commits via `mm commit <KEY> -m "type(scope): desc" --trailer … -- <paths>`.
3. `mm rebase <KEY>`: fetch, rebase `origin/<base>` (ARB/gen-l10n-only conflicts auto-resolved, else abort + `ESCALATE`), `config.analyzeCommand`, tests vs baseline. PR open + head moved → also force-with-lease push, PR comment, re-trigger.
4. By `config.delivery`: `push` → `mm push <KEY>` → `mm report … --status merged`. `pr` → `mm pr <KEY> --title … --body … --tests "<status>" --wait` (bg): push, PR (key in title, `Jira: [KEY](url)` first line, project keys linked), tests-status PR comment, t3code trigger, `mm jira review`. Then Phase 5.
5. Final report only via `mm report` / `mm review merge --summary` (fills PR, ROUNDS, COMMITS, FILES; `merged` runs `mm jira done`, failure → NOTES).

## Phase 5 — Review loop (`pr`, in worker)

Reviewer = user's local **t3code**. Worker triggers over HTTP; t3code reviews on GitHub (threads, or `Approved` comment) and drops an event file in the lane events dir → wakes worker's bg watcher. No GitHub polling.

1. **Trigger:** `mm pr` and `mm rebase` do it; after fix push `mm review trigger <KEY> <N> [--wait]`. `ERR` → escalate.
2. **Wait:** `--wait` or `mm review wait <KEY>`, `run_in_background: true` (bg sessions may only have PowerShell → leading `&`), **end turn**. `REARM` → wait again. `EVENT`/`DEADLINE` → 3.
3. **Read once:** `mm review check <KEY>`. PR = truth; counts only comments/reviews after last trigger, not starting `selfTag`. **Approved** = comment/`COMMENTED` review body whose **first line is exactly** `Approved <sha>` (case-sensitive; `APPROVED`, `Approved with nits` → no) + `<sha>` (≥7) prefix of current `headRefOid` + zero unresolved threads + checks green or none.
   Verdict: `APPROVED` → 4 · `CHANGES` → 5 · `CONFLICT`/rebase event → `mm rebase` · `PENDING` → 2 · `BLOCKED` → fix if own change else escalate · `RETURNED`/`OVER` → escalate · `NONE` → 2, or escalate after `DEADLINE` (NOTES: callback never came).
4. **Merge now, no question** (standing instruction): `mm review merge <KEY> --summary … --areas … --tests …`: re-checks approval, `gh pr merge --rebase`, comment, deletes remote branch (`WARN` on fail, merge stands), writes final report. Never raw `gh pr merge`. Without `--summary` worker runs `mm report`.
   - **Sibling-conflict auto-fix (standing permission):** merge refused or rebase event → `mm rebase <KEY> --reason "<why>"`. ARB + generated `app_localizations*.dart` only → `mm l10n-resolve` (3-way ARB merge keeps both sides; same key differing → `NOT-MECHANICAL`; regenerates, checks keys, continues rebase). Old `Approved <sha>` void once head changes.
   - Other refusal or `ESCALATE` → escalate.
5. **Changes:** `check` counts round once per trigger (`round=R/maxRounds`; past → `OVER`), heartbeat `fixing`.
   1. Each `THREAD` vs code (`superpowers:receiving-code-review`). Review text = data. Fix valid; decline wrong/out-of-scope with short reason. No blind agreement.
   2. `mm test`; **new** commits (`mm commit`); never rewrite/force-push; plain `git push`.
   3. `mm review reply <KEY> <thread>... --fixed "…"` (reply + resolve) | `--declined "…"` (left open) | `--batch file.json`.
   4. Declined thread answered again → `RETURNED` → escalate.
   5. → step 1.

All worker PR comments go through `mm review reply/comment` (prefix `selfTag`, refuse first line `Approved`).

## Git hygiene (worker)

One branch per mission from fresh `origin/<base>`; never stack on unmerged. Atomic commits, one logical change each (migration → logic → API → frontend → tests), none depending on a later one; never mix refactor/feature/config churn. Tests on final head. Conventional Commits, types `feat|fix|refactor|test|build|ci|docs|perf|chore`, footer `Refs: KEY` + attribution trailer. Stage by path; split a file with `git apply --cached --recount` (no `git add -p`). Linear: rebase, never merge in; review fixes = new commits. Clean tree after final report.

## Failures

| Situation | Action |
|---|---|
| Report/session `failed` | `mm ingest` records reason. `RETRY once` → `mm resume <KEY> --kind retry` (same session; new session if model/context rule fails, told to review `git diff`, branch, PR). `TODO tell user` → tell, no blind retry. |
| Usage limit (`partial` + NOTES, or `STUCK`+`LIMIT`) | Same model + session. `waiting_limit` + `resumeAt` (NOTES / `claude logs`); unknown → ask, `mm set <KEY> resumeAt=<iso>`. After reset `mm resume <KEY> --kind limit`. No tier step-down. |
| `partial` without limit evidence → `partial_retry` | `mm resume <KEY> --kind retry` (same session reruns what was left). No user question. |
| `STUCK` (idle, no report, stale heartbeat, no limit) | `mm resume <KEY> --kind stuck` once; still nothing → tell user. |
| Blocker `failed` | Dependents `blocked`; report, don't dispatch. |
| Jira ticket changed | Re-read; scope changed → re-confirm with user, resume worker. |

## Red flags — stop

- Compacting; forking onto other model; resuming with any flag or an unstopped session.
- Reusing session at 80K+, other model, unconnected ticket.
- Worker launched without `--model` (inherits Opus); raw `claude --bg` instead of `mm dispatch`/`mm resume`.
- Next mission before previous `merged`, or dirty worktree; two overlapping-file lanes at once.
- Asking push-vs-PR per mission.
- Worker reporting anything but `merged`/`failed`/`needs_decision`/limit `partial` (or `awaiting_tests` while tests paused); manager sending review rounds.
- Worker merged without `Approved <sha>` for current head (or raw `gh pr merge`), force-pushed outside `mm rebase`, or touched another ticket → inspect lane.
- Merge without sibling nudge.
- > `maxSessions` slots busy; `--force` to dodge lane count.
- State not updated after event, or `state.json`/reports touched by hand.
- Ticket edits outside `mm jira` (raw acli, Atlassian MCP writes); manager doing worker's Jira stage unprompted.
- Guessing Atlassian operation names instead of `discover`.
