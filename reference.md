# Mission Manager — Reference

## State: `.missions/state.json`
Written only by `mm` (atomic, locked). Never read into context; use `mm status`.

```json
{
  "schemaVersion": 2,
  "source": {"type": "jira", "jql": "…"},
  "doneKeys": ["ABC-11"],
  "config": {
    "baseBranch": "<confirmed at start, never assume main>", "draining": false,
    "envFiles": ["api/.env.development"], "worktreeRoot": "../<repo>-worktrees",
    "testCommand": "<run from worktree>", "analyzeCommand": "<optional, run by mm rebase, e.g. flutter analyze>",
    "maxTests": 2, "maxSessions": 3, "workerPermissionMode": "auto",
    "workerModelDefault": "claude-sonnet-5-5",
    "reuse": {"maxContextTokens": 80000, "requireSameModel": true, "requireConnected": true},
    "delivery": "pr | push",
    "review": {"hookUrl": "<t3code hook, see scripts/defaults.json>", "approvalMarker": "Approved", "requireHeadSha": true,
               "selfTag": "🤖 Claude:", "maxRounds": 4, "timeoutMin": 30, "mergeMethod": "rebase"},
    "jira": {"cloudId": "…", "siteUrl": "https://<site>.atlassian.net", "doneOnMerge": "worker | manager | automation",
             "label": "mission-manager", "statuses": {"start": "In Progress", "review": "In Review", "done": "Done"}}
  },
  "missions": [{"id": "ABC-12", "jira": "ABC-12", "title": "…", "goal": "AC, testable", "areas": ["src/api/logic"],
                "blockedBy": [], "links": ["ABC-14"], "base": null, "model": "claude-sonnet-5-5", "lane": "L1",
                "status": "pending", "branch": null, "attempts": 0, "summary": null, "pr": null}],
  "lanes": [{"id": "L1", "queue": ["ABC-12", "ABC-14"], "current": null, "worktree": null,
             "eventsDir": "<repo>/.missions/events/L1", "session": {"short": null, "uuid": null, "model": null},
             "sessionsUsed": [], "missionsDone": [{"key": "ABC-11", "pr": 11, "summary": "…", "areas": ["…"]}], "hold": null}]
}
```
- Status: `pending → running → merged`. Side: `failed`, `blocked`, `orphaned`, `waiting_user` (+`question`), `waiting_limit` (+`resumeAt`/`resumeHint`; `partial` report only with usage-limit evidence in NOTES or session log), `partial_retry` (other `partial`: memory kill, lock, env down; keeps slot, `mm resume K --kind retry`), `abandoned` (via `mm set`), `awaiting_tests` (tests-paused mode, below). `mm` adds `dispatchedAt`, `lastError`, `decisions`, `mergedAt`.
- **Tests paused** (owner switch: file `.missions/tests-paused` exists; delete it to re-enable): `mm test` runs nothing, prints `SKIP …` + the rules, exit 0, no baseline written · `mm rebase` rebases (+ l10n resolve), `SKIP analyze + tests`, then push/comment/re-trigger as usual · `mm pr` `--tests` optional, appends "Tests not run: paused by the repo owner; the full test run is deferred." to body + tests comment · `mm review merge` / `mm push` refuse (even approved) · `mm review check` tags `[tests-not-run?]` threads/comments, `PAUSED` line (worker judges; tests-only remainder = done, also past `maxRounds`), `APPROVED` points to `awaiting_tests`, never merge · worker template `{{#paused}}` block + every resume prompt carry the rules (`state.paused_rules`). Worker ends with `mm report K --status awaiting_tests --notes …` (needs paused + recorded PR). Ingest: session stopped (kept on mission `session` for the resume), branch/PR/lane queue kept, Jira untouched, not in `doneKeys` (blockedBy dependents wait), no slot, no area hold; clean lane worktree → `git switch --detach origin/<base>` (dirty → kept + `TODO`, next dispatch refuses); lane goes on. Scrub/prune/drain keep it; `mm status` → `AWAITING n …`, `SLOTS … tests=PAUSED`. Back after un-pause: `mm resume K --kind decision --answer "…"` (refuses while paused, slots full or lane running another mission; switches lane worktree to the branch, restores the session, retires the lane's other one, prompt says tests are back).
- `doneKeys` = merged (or abandoned `--unblock-dependents`); blockers resolve against it, archived still count.
- `hold` = `{lane, mission, areas}` when real AREAS overlap another lane's in-flight mission. PR progress lives in heartbeat + PR, not state.
- `pr`: `{"number", "url", "branch", "rounds"}` (from final report).
- `sessionsUsed[]` on retire: `{"short", "uuid", "model", "missions": [...], "retiredReason": "unconnected|model|context|failed|lane-done|drain|awaiting_tests|awaiting-resume"}`.
- `testTimeoutNoEmulatorMin` (25): wall-clock limit of one `mm test` run without the emulator stage (lock/port queue time not counted); expiry kills the process tree → `TIMEOUT`.
- `testTimeoutEmulatorMin` (40): same for emulator runs = `run_all_tests` without `-SkipUiTests`/`-ServicesOnly`; force with `mm test --emulator|--no-emulator`, override with `--timeout-min N` (0 = none).
- `testTimeoutMin` (legacy, null): if set and the two keys above are not, applies to both kinds; `0` = no limit.
- `minFreeRamGb` (3.0): `mm test` waits (after the test lock, before the run; `QUEUED`, polls 30 s, heartbeat `testing`) while free physical RAM is below this; `0` = off; unknown RAM = no wait. Not counted in the run timeout.
- `ramWaitMaxMin` (20): cap on that RAM wait; then the run starts anyway (`QUEUED … started anyway`).
- Emulator policy: ONE Android emulator machine-wide, booted only by `mm` (`mm emulator ensure`, or automatically by `mm test` for an emulator run); nobody else starts/stops/kills one. Keys: `emulatorAvd` ("Test_Phone"), `emulatorSerial` ("emulator-5554"), `androidSdk` ("X:\Android\Sdk": `emulator/emulator.exe`, `platform-tools/adb.exe`), `emulatorHeadless` (false → true adds `-no-window`), `emulatorBootMaxMin` (4: wait for `sys.boot_completed`, then `ERR`; nothing killed), `emulatorIdleCloseMin` (5; 0 = off). Idle close: after `ensure` boots an emulator it records it (`locks/emulator-owned.json`) and starts a detached `mm emulator reap` (internal; singleton `locks/emulator-reaper.lock`, restarted by any later `ensure`; log `logs/emulator-reaper.log`). Every 30 s: takes the emulator + boot locks (held = in use), checks for host processes driving the device (flutter run/drive, `integration_test/`, `emulator-NNNN`, adb shell/install/logcat…; unreadable = in use); unused that long since the last gate end / `ensure` / busy pass → `adb emu kill`. Never closes an emulator it did not boot. Boot flags `-avd <emulatorAvd> -no-snapshot-save -no-audio`, detached (outlives mm), output `logs/emulator-<stamp>.log`.
- Frontend waiver: mission `frontend` (true|false; absent = derived): any area under `frontend`/`flutter`/`lib` dir or `*.dart` → frontend; areas without one → not; no areas → title/goal mentions flutter/frontend/dart. Non-frontend + emulator gate → `mm test` appends `-SkipUiTests` before emulator detection (no emulator lock/boot; `NOTE non-frontend ticket: emulator lane skipped (owner waiver) …`); PR body + `--tests` must say "Emulator integration skipped with the repo owner's explicit permission (non-frontend ticket)". `--emulator` overrides; `mm set K frontend=true|false|auto`. `mm status`/`next`/`dispatch` show `fe=yes|no`; `mm intake` writes `frontend` from areas.
- `mm test` command rewrite: a leading `.ps1` path → `pwsh -NoProfile -File <fwd/slash/path> …`; `run_all_tests` without `-PortOffset`/`-ProjectName` gets the leased offset + `app-test-<lane>` appended (`NOTE`; `--no-isolate` disables).
- Staleness uses last activity = newest of heartbeat, session transcript mtime (`~/.claude/projects/*/<uuid>.jsonl`, written every model step), and a running tool shell of the session process (counts as now, up to `liveToolMaxMin` after it started); `mm status` prints `hb=Nm act=Mm via hb|transcript|tool|dispatch`.
- `stuckIdleMin` (20): idle/stopped session + last activity older → `STUCK` (status) and early `mm watch` wake-up (`STUCK <keys>`, checked each minute, once per staleness).
- `staleBusyMin` (15; null = legacy `review.timeoutMin + 15`): busy session + last activity older → `STALE busy` (status + `mm watch` wake-up).
- `liveToolMaxMin` (60): cap on how long one running tool shell (e.g. a background non-`mm` command) keeps a silent worker alive.

### Plan (`mm init --plan` / `mm add --plan`; `mm intake` writes it)
Defaults (review, reuse, maxSessions, hookUrl, selfTag, jira…) from `scripts/defaults.json`.
```json
{"source": {"type": "jira", "jql": "…"},
 "config": {"baseBranch": "staging", "delivery": "pr", "maxSessions": 3, "testCommand": "…", "envFiles": ["…"],
            "jira": {"siteUrl": "https://<site>.atlassian.net"}},
 "doneKeys": ["<merged keys that missions are blockedBy>"],
 "missions": [{"id": "ABC-12", "title": "…", "goal": "<description + AC, in full>", "areas": ["…"],
               "blockedBy": [], "links": ["ABC-14"], "model": "claude-sonnet-5-5", "lane": "L1", "frontend": false}],
 "lanes": [{"id": "L1", "queue": ["ABC-12", "ABC-14"]}]}
```
`lanes` optional (default: mission order grouped by `lane`). Blockers earlier in same lane or in `doneKeys`. Every mission needs non-empty `goal`.

## `.missions/` folders
| Path | Writer → reader |
|---|---|
| `state.json` | `mm` |
| `plan.draft.json` | `mm intake` → `mm init/add` |
| `reports/<KEY>.md` | worker (final only) → `mm watch/ingest`; present = not ingested |
| `reports/ingested/<KEY>.<n>.<status>.md` | `mm ingest` → manager (resume context) |
| `status/<KEY>.txt` (heartbeat), `status/<KEY>.review.json`, `status/<KEY>.baseline.json` | worker |
| `events/<lane>/`, `events/<lane>/done/` | t3code (reviews), `mm nudge` (rebase) → worker watcher (consumed → `done/`) |
| `locks/tests[-k].lock`, `locks/state.lock` | worker / `mm` |
| `archived/archive-<date>.json` (append-merged), `archived/{reports,status,events}/` | `ingest`/`scrub`/`drain finish` |
| `logs/`, `prompts/` | `mm` |

`mm init` creates all. Old layout → `mm migrate`.

## `mm` commands (manager)
Works in Bash and PowerShell (`& "…python.exe" "…mm.py" …`). Global: `--dry-run`, `--repo <path>`. Exit `0` ok, `1` handled failure, `2` bad call. Refused inside a lane worktree. Crash → `ERR internal …` + `.missions/logs/` traceback.

| Need | Command |
|---|---|
| One wake-up | `mm tick [--no-dispatch]` = scrub + reconcile + ingest + dispatch all ready |
| Watcher (bg) | `mm watch [--ingest \| --tick] [--timeout S]` → `REPORT <keys>` / `STUCK <keys>` (idle lane's heartbeat just passed `stuckIdleMin`) / `TIMEOUT`; flag then ingests / ticks |
| Jira → draft plan | `mm intake (--project K \| --jql Q \| --keys A-1,A-2) [--base b] [--delivery pr\|push] [--max-sessions N] [--test-command c] [--out f] [--no-review]` → `.missions/plan.draft.json`; lines `SKIP`/`REVIEW`/`SOFT`/`WARN`/`TODO` |
| Init / append plan | `mm init --plan f` · `mm add --plan f` (config ignored; cross-lane blockers OK; no in-flight touch) |
| Overview | `mm status [--reconcile]` (reconcile marks lost sessions `orphaned`) |
| Piecewise | `mm scrub` · `mm ingest` · `mm nudge [--merged K]` · `mm next` (`DISPATCH`/`HELD`/`WAIT`/`NONE`) · `mm reuse K [--lane id]` (`REUSE`/`NEW`/`DIRTY`/`BUSY`) |
| Dispatch | `mm dispatch K [--branch b] [--force]` |
| Resume | `mm resume K --kind retry\|decision\|limit\|stuck [--answer "…"]` (decision also brings back `awaiting_tests` once tests un-paused) |
| Prompt only | `mm prompt K --kind new\|lane-new\|reuse\|retry\|retry-new\|decision\|limit\|stuck [--answer …]` → `.missions/prompts/` |
| Manual bookkeeping | `mm record K --session s --uuid u --model m --branch b [--worktree w] [--retired r]` · `mm record K --resumed` |
| Change mission | `mm set K goal="…" model=… areas=a,b blockedBy=… resumeAt=<iso> frontend=true\|false\|auto status=pending\|blocked\|abandoned [--unblock-dependents]` |
| Change config | `mm config review.maxRounds=5 delivery=push maxSessions=N maxTests=N` (`null` = unlimited) · `--unset key` |
| Ignore file-overlap holds | `mm config ignoreOverlap=true` (expect merge conflicts; `--unset ignoreOverlap` to restore) |
| Re-lane | `mm move K... --lane id [--new] [--first \| --after K]` (pending/blocked; checks blocker order) |
| Branch sweep | `mm prune [--local-only \| --remote-only] [--limit N]`: mission-shaped branches whose tip == merged PR head; skips base, checked-out, live-mission; `--dry-run` first |
| Goodnight | `mm drain on\|status\|finish\|off` |

## claude CLI cheat-sheet
| Need | Command |
|---|---|
| Start worker | `mm dispatch` (argv list, no shell quoting) |
| Worker's model | not in `claude agents`; dispatch counts `message.model` in transcript (`~/.claude/projects/*/<uuid>.jsonl`; stray other model = side call) |
| List | `claude agents --json --all` (`id` = first 8 of `sessionId`; `status` busy/idle = alive; `state` done/stopped w/o `status` = not running; `failed`) |
| Peek / takeover | `claude logs <id>` (raw TUI, strip ANSI) · `claude attach <id>` |
| Finished session | alive+idle → `claude stop <id>` (conversation kept) |
| More work | `mm dispatch`/`mm resume`: `claude --bg --resume <uuid> <prompt>`, **no flags**. Only after agent drops `status` (stop async), else "started a copy as <id>". Good = "woke session <id>", same id |
| Context (reuse) | last usage `input+cache_read+cache_creation` vs `reuse.maxContextTokens` |
| Retire | `claude stop <id>` → `claude rm <id>` (keeps external worktree) |
| Intake reviewer | `claude -p --model claude-sonnet-5-5 --effort high --tools Read,Grep,Glob --allowedTools Read Grep Glob --disable-slash-commands --strict-mcp-config --setting-sources project --no-session-persistence --output-format json --json-schema <schema>`, prompt on stdin, cwd = repo; result in `structured_output`. `--bare` needs an API key |

Gotchas: `--bg` refuses untrusted dirs (trusted repo's worktrees OK) · bg session ending its turn with a `run_in_background` cmd running is re-invoked on exit (how worker waits on t3code) · options frozen at launch · cmd.exe-quoted user hooks may throw harmless `ParserError` in bg sessions.

### Deny list (built by `mm dispatch`, each as `Bash(...)` + `PowerShell(...)`)
`git push --force *`, `git push -f *` (`--force-with-lease` allowed) · `git push origin HEAD:<base>*`, `git push origin <base>*` (pr only) · `git reset --hard*` · `git clean *` · `git worktree *` · `git rebase -i*` · `gh pr merge * --admin*`. Manager cmds refuse in a lane worktree.

## `mm` commands (worker)
Full `MM` call is in the prompt (PowerShell: prefix `&`; bg sessions have PowerShell, maybe not Bash). Workers read state, never write it. Review state: `status/<KEY>.review.json` (`pr, url, sha, triggeredAt, round, handled[], declined{}, firstComment{}, jiraComment`).

| Need | Command → output |
|---|---|
| Jira | `mm jira K start\|review\|done [--pr url]` → `OK jira K <stage>: …` / `SKIP` / `ERR` |
| Commit | `mm commit K -m "type(scope): desc" [-b body] [--trailer "…"]… [-- paths]` → `OK <sha> <subject> (N files)`; rejects non-conventional; adds `Refs: K` + trailers |
| Tests | `mm test K [--baseline\|--compare] [--emulator\|--no-emulator] [--timeout-min N] [-- cmd]` → `PASS (Nm[, queued Qm])` / `FAIL exit=N log=…` + failing names + excerpt / `TIMEOUT run exceeded Nm … log=…` (tree killed, no baseline stored; rerun once, again → report failed); `BASELINE SAME…`/`NEW failures…`; `LOCK took stale…`. FAIL/TIMEOUT keep log until scrub. Emulator run → `EMULATOR <serial> (online\|waited\|booted)` first, or `ERR` (gate not started) |
| Emulator | `mm emulator ensure [--key K]` (worker or manager; idempotent) → `OK emulator <serial> (online\|waited\|booted)` / `WAIT …` / `BOOT started <avd> (pid N)` / `ERR refusing to boot … another emulator is running (pid … AVD … started …)` / `ERR … not booted after Nm` |
| Rebase | `mm rebase K [--reason …] [--no-push]` → `OK rebased onto origin/<base> (a → b)`, `PASS analyze`, tests vs baseline (SAME passes; `NEW failures` → `FAIL`, stop); PR open + head moved → force-with-lease push, comment, re-trigger. Non-mechanical conflict → abort + `ESCALATE` |
| Open PR | `mm pr K --title … (--body … \| --body-file f) --tests "<status>" [--wait]` → push, `gh pr create` (reuses open PR; key into title; `Jira: [K](url)` first line, project keys linked), tests-status PR comment (`--tests` required; failure = `WARN`), trigger, `mm jira review` (fail = `WARN`) |
| Trigger | `mm review trigger K N [--wait]` → `OK triggered pr= sha= round=` / `ERR … → escalate` |
| Watcher (bg) | `mm review wait K` → `EVENT …` / `REARM` / `DEADLINE` |
| Judge PR | `mm review check K` → `APPROVED` / `CHANGES` + `THREAD <id> path:line` / `CONFLICT` / `PENDING` / `BLOCKED` / `RETURNED` / `OVER` / `MERGED` / `NONE <why>` |
| Reply | `mm review reply K <thread>... --fixed "t"` \| `--declined "t"` \| `--batch f.json` (`[{"thread": id, "fixed"\|"declined": text}]`) |
| Comment | `mm review comment K "text"` |
| Merge | `mm review merge K [--summary … --areas … --tests … --notes …]` (refuses unless `APPROVED`; merges, deletes remote branch; `--summary` also writes final report) |
| l10n conflict | `mm l10n-resolve K` → `OK resolved N files (+K keys)` / `NOT-MECHANICAL … → escalate` / `ERR` (used by `mm rebase`) |
| Push mode | `mm push K` → `OK pushed` / `REFUSED … → escalate` |
| Report | `mm report K --status merged\|failed\|needs_decision\|partial\|awaiting_tests --summary … --areas a,b --tests … [--notes …] [--question …] [--base-sha s]` (`merged` also moves Jira) |
| Heartbeat (auto; manual fallback) | `mm hb K <implementing\|testing\|committing\|in_review\|fixing\|merging> [pr]` |

Heartbeat `.missions/status/<KEY>.txt`: `<phase> <utc ISO> <pr|->`, overwritten. Auto from: jira start (implementing), commit/rebase/pr (committing), test (testing), review cmds.
Test semaphore (if `maxTests` set, or legacy `serializeTests` = 1): slots `locks/tests.lock`, `locks/tests-2.lock`… up to N (`<KEY> <utc> <pid> <start>`, touched every 60 s), all busy → waits 30 s; takes over at once when holder pid is dead, else (old `<KEY> <utc>` line) after 20 min untouched, 3 min if same KEY (`LOCK` → NOTES); freed in `finally` only if still owned. `locks/ports-<offset>.lock` same pid rule.
Emulator lock `locks/emulator.lock` (same class + rules, 1 slot): taken by every emulator run (detection as for `testTimeoutEmulatorMin`, or `--emulator`) for the whole gate; waiting = heartbeat `testing`, not in the run timeout. Order: emulator lock → `ensure` → test slot → RAM wait → port lease; non-emulator runs never take it, so no deadlock and a lane queued for the emulator holds no test slot. `ensure` runs under `locks/emulator-boot.lock` (polls 5 s): `adb devices` online + `sys.boot_completed=1` → OK (prefers `emulatorSerial`); emulator/qemu process of `emulatorAvd` (or unknown AVD) already starting → wait; any other emulator/qemu-system* process → refuse; none → boot. Gate env gets `ANDROID_SERIAL=<serial>`. Kills only through idle close above. `mm status`/`mm tick`: >1 qemu-system* → `WARN N emulators running` + one line per process (AVD, pid, start, parent session if resolvable); user decides which to keep.

## Worker prompt
`scripts/templates/worker.txt`: `{{placeholders}}` from state/config; `{{#pr}}…{{/pr}}`/`{{#push}}…{{/push}}` by delivery. Rendered by `mm prompt/dispatch/resume` → `.missions/prompts/<KEY>.<kind>.txt`. Short resume prompts live in `mmlib/dispatch.py`. Edit template, not rendered files. Final report format (`STATUS / PR / ROUNDS / COMMITS / FILES / AREAS / TESTS / SUMMARY / QUESTION / NOTES`) is at the template's end.

## Jira
Intake JQL (default of `mm intake --project`): `project = <KEY> AND statusCategory = "To Do" AND issuetype != Epic AND (assignee is EMPTY OR assignee = currentUser()) ORDER BY priority DESC, created ASC`. Manager read-only: acli (`search/view --json`) or Atlassian MCP (`getAccessibleAtlassianResources`, `searchJiraIssuesUsingJql`, `getJiraIssue`); unknown op → `discover`, never invent names.

**Writes = `mm jira K <stage>`** (acli, oauth, `acli` on PATH). Stage reads ticket first (`view --fields key,status,assignee,labels --json`), skips what's already true → retry-safe. Status names from `config.jira.statuses`; `null` = no transition.

| Stage | When | acli |
|---|---|---|
| label | `mm dispatch` (`jira.tag`; `start` re-checks) | `edit --labels <existing>,mission-manager` if missing (full list: safe if acli replaces or appends) |
| `start` | worker step 0 | `assign --assignee @me` if unassigned · label · `transition --status <statuses.start>` |
| `review` | `mm pr` | `comment create --body "PR: <url>"` (once per PR, `jiraComment`) · `transition --status <statuses.review>` |
| `done` | `mm report --status merged` if `doneOnMerge: "worker"` | `transition --status <statuses.done>`; fail → `WARN` + NOTES, report still written |

acli bulk cmds (`assign edit transition comment create`) **exit 0 on failure**: `mm jira` uses `--json --yes`, needs `successCount ≥ 1`, else `ERR`. Disallowed transition → same `ERR`.
`doneOnMerge`: `worker` (default) · `manager` (`mm ingest` prints `TODO jira K: transition Done`) · `automation`.

PR ↔ ticket: key in branch, title, body. GitHub bare `ABC-12` = plain text → body needs `[ABC-12](<siteUrl>/browse/ABC-12)` (`mm pr` does it, own project's keys only). First line: `Jira: [ABC-12](https://<site>.atlassian.net/browse/ABC-12) (subtask of [ABC-10](…))`. Edit PR body without `gh`: GitHub MCP `update_issue` with `issue_number` = PR number + full `body`.

## Review loop (t3code)
`gh` = `gh` (PATH; full path if stale session).

**Trigger:** POST `{"pr": N, "eventsDir": "<repo>/.missions/events/<lane>"}` to `config.review.hookUrl`; non-2xx → retry once → `ERR` → escalate. t3code writes to whatever `eventsDir` says.
**Events** (`events/<lane>/`, written `.tmp` then renamed): t3code `review-<pr>-<stamp>.json` `{"type":"review","pr":12,"result":"approved"|"changes","sha":"<head>"}` · `mm nudge` `rebase-<stamp>.json` `{"type":"rebase","reason":"ABC-11 merged"}`.

**Manual fallback** (what `mm review *` runs):
| Need | Command |
|---|---|
| PR state | `gh pr view N --json comments,reviews,headRefOid,statusCheckRollup,mergeable` |
| Threads | `gh api graphql` `reviewThreads(first:100){nodes{id isResolved path line comments(first:20){nodes{databaseId author{login} body createdAt}}}}` (`-F o= -F r= -F n=`), keep `isResolved == false` |
| Reply / resolve | `gh api repos/<o>/<r>/pulls/N/comments/<first databaseId>/replies -f body="🤖 Claude: …"` · mutation `resolveReviewThread(input:{threadId:$t})` |
| Comment | `gh pr comment N --body "🤖 Claude: …"` |
| Merge | `gh pr merge N --rebase` (no `--admin`; no `--delete-branch`: gh would try deleting the local branch checked out in the lane worktree; `mm review merge` deletes the remote ref, `mm ingest` the local) |

Approval (all): comment/`COMMENTED` review body after last trigger, not starting `selfTag`, first line (trimmed) matches `^Approved [0-9a-f]{7,40}$` case-sensitive; sha prefix of `headRefOid`; zero unresolved threads; checks pass or none.

## Report parsing
`mm ingest` does it. First `FIELD:` header per name wins; `COMMITS`/`FILES`/`AREAS` multi-line or comma list; ``` fences ignored; unknown `STATUS` → `ERR`, nothing changed.

## Goodnight handoff (printed by `mm drain finish`)
```
Drained. State scrubbed, `draining` reset.

Needs attention:
- ABC-15: <decision needed>

Queued:
- L1: ABC-16, ABC-17
```
