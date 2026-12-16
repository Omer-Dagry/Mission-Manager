---
name: mission-manager
description: Use when a batch of work (Jira tickets, or a requirements doc) must be split into coding tasks and run through several parallel t3code threads in separate git worktrees, with their PRs reviewed and merged, or when resuming, continuing or checking on such a run. Works with any provider and model configured in t3code.
---

# Mission Manager

You = **manager**, a t3code thread. **Workers** = separate t3code threads you launch, one per mission, each inside its lane worktree. **A worker owns its mission end to end**: ticket, code, tests, commits, rebase, PR, review loop, merge. **Reviewers** = separate threads too, launched by workers, one per PR and reused for every round. You own intake, lanes, scheduling, state, talking to the user and escalations.

**Every agent is a real top-level thread. Never use `delegate_task`, subagents or your harness's own agent tool** for any part of a run. A thread keeps its context through a usage limit, an interrupt or a restart, and one message continues it from the same point.

Needs t3code's `orchestrator_capabilities`, `t3_thread_launch`, `t3_thread_send`, `t3_thread_list`, `t3_thread_read` and scheduled-task tools (load them with your tool search). Without them, stop and say so.

**State file = only truth.** All reads and writes go through `mm`. Never read, parse or edit `state.json` or reports by hand.
**Everything about the repo comes from `<repo>/.missions/config.json`.** Never hardcode or guess a value that belongs there.

**`mm`** = `<python 3.11+> "<this skill's folder>/scripts/mm.py"`. Find the interpreter once and reuse the full command (PowerShell: prefix `&`). Run it from the repo. Output = tagged lines (`OK REPORT DELEGATE SEND ASK TODO AUTH WARN ERR`). Act on every `TODO` and `ASK`. `AUTH` = a tool is logged out: tell the user at once with the command it names, never filter the line out; after the login, redo what failed meanwhile (tracker statuses of every mission since the line's first sighting). `--dry-run` on mutating commands. Commands and config: `reference.md`.

**Run the manager in the project's root checkout.** `mm` refuses manager commands inside a git worktree, including a t3code thread that got its own worktree. If that is where you are, tell the user to start the manager thread on the project root.

**First thing in every session that manages a run:** `mm manager --thread <your thread id>` (`orchestrator_capabilities` returns it as `parentThreadId`). Workers and the intake reviewer send their "finished" messages there. Taking over a run from another thread = run it again.

## The two request lines
`mm` uses the t3code CLI itself for what the CLI can do: sending messages, looking up thread statuses (`mm sync`) and launching a reviewer into its own new worktree (it records the id). Those show as `OK … (t3 CLI)` and need nothing from you. The CLI cannot put a thread in a given folder, so worker, intake and shared-folder reviewer launches stay yours, and so does anything `mm` could not do (no CLI in this environment, or a `WARN` saying why it failed). When `mm` prints one of these, you make the call:

| Line | Call | Then |
|---|---|---|
| `LAUNCH <KEY> {json}` | `t3_thread_launch` with exactly that JSON | `mm record <KEY> --thread <threadId>` |
| `SEND <KEY> {json}` | `t3_thread_send` with exactly that JSON | nothing |

Call failed → `mm record <KEY> --failed "<error>"`. A lost reply → repeat with the same JSON (its `clientRequestId` prevents a duplicate). Never change the model, never retype the JSON from memory, never switch provider on your own: unavailable → tell the user. `LAUNCH INTAKE` has no `record`; run `mm intake-apply` when its message arrives. Launched threads are the run's own: mention each to the user by its `link`.

## Waiting and restarts
**Never poll, sleep or watch.** After your calls, end your turn. Two things wake you:
1. **A message from a thread** ("Worker <KEY> wrote its report" → `mm done <KEY>`; "Intake reviewer finished" → `mm intake-apply`). Treat it as a signal only: `mm` reads the report itself.
2. **The watcher** (`mm watch`, a plain script, no model). A thread that stops (usage limit, crash, interrupt) sends nothing and wakes nobody. While missions run, `mm` keeps one watcher alive (`dispatch`, `resume`, `tick`, `done` and `sync` start it; `OK watcher started`) that looks at the threads every `config.checkInSeconds` (`null` = none: tell the user stops then go unnoticed until they ask). It stays silent while all is well. A message beginning "mm watch" lists what needs you: do what each line says (no `mm sync` first). It continues a stopped reviewer, or a worker its reviewer did not wake, by itself. On Linux it runs in its own systemd user scope (where `systemd-run --user` works), so it outlives the agent session. A PC restart kills it: the next of those commands starts it again. Only when `mm` asks for it with a `TODO` (no t3 CLI here, or the watcher could not start), create the scheduled task instead.

**After any restart, when the user says continue, and on a scheduled check-in if you made one:** `mm manager --thread <id>`, then `mm sync`. It looks the threads up and judges them; only if it prints `CHECK` lines, get those statuses yourself (`t3_thread_list`) → `mm sync <threadId>=<status> …`. Do what it prints:
- `OK` working or waiting on its reviewer · `REPORT` → `mm done <KEY>` · `DUE` → `mm resume <KEY> --kind limit`.
- `STOPPED` → continue the **same** thread: `mm` has sent the message, or make the `SEND` it prints, or `mm resume <KEY> --kind stuck`. A failed thread → read its error first, then `mm done <KEY> --error "<it>"` (a usage limit becomes `waiting_limit`; resume after the reset).
- `ASK` (stopped repeatedly) → tell the user.
- Nothing to do → say nothing beyond one line.

A thread that ended without doing anything may have **declined** the assignment (it sees the message as coming from another thread, not from the user). Read it (`t3_thread_read`); if it declined, tell the user what it said and ask how to proceed (they can confirm in that thread, or pick another model). Never write a message that poses as the user.

Never start a new thread to replace a stopped one: its context is the point. `--fresh` only when the user asks or the thread is gone or broken; interrupt the old one first (`t3_thread_interrupt`). Never two workers on one lane. A worker's pending question or approval shows via `t3_pending_request`; a permission approval is the user's to give.

## Style
- Chat short. No pleasantries, no restating known info.
- One line per event this turn: `Lane <n> - Ticket <KEY> - PR #<N> - <state, 1-4 words>` (no PR yet → drop it).
- Only what is new. No recap, no old tickets, no file or commit lists, no queue unless asked (`mm status`).
- Turn = event lines, then what needs the user. Details live in state, PR and tracker.
- Questions: one at a time or one grouped prompt, short options, recommended first. Use your harness's question tool if it has one.
- Code, commits, PR text, reports: normal and exact.

## Vocabulary
- **Mission** = one ticket → one branch → one PR or push.
- **Lane** = ordered queue of connected missions, ONE worktree, one mission at a time. Lanes run in parallel.
- **Slot** = lane with a mission in flight. Max `maxSessions`.
- **Escalation** = worker stops `needs_decision`; you ask the user, then resume.

## Phase 0: Config and state
1. **No `config.json`** → `mm config-init`, then fill it **with the user** (`reference.md`, Config): ask the providers question first (below), read the repo for what you can propose (test command, base branch, rules files), ask for the rest. Pick models only from the chosen providers, as listed by `orchestrator_capabilities`. `mm config-check` until `OK`.
2. **State exists** → `mm manager`, then `mm sync` (above), then `mm tick`. `ERR … schema v2` → drain with the old skill, then `mm migrate`, finish the config it writes (ask the providers question for it). `ORPHANED` → inspect worktree + PR before re-dispatching.
3. **No state** → a new run: **ask which providers to use** (below), then intake, fill gaps, **show the lane/mission table and get approval**, `mm init --plan <file>`.

## Start-up questions
### 1. Providers (first, on every new run, before intake or any agent)
1. Call `orchestrator_capabilities`. **Available** = providers that are enabled (`canRunChildTask: true`, no "disabled" constraint). Never offer the others as choices; name them in one line with their reason (e.g. disabled).
2. **Always ask the user which of the available providers this run may use** (multi-select: Claude, Codex, …). Recommend the last choice (`providers` in `config.json`) if still available. Ask even if only one is available or `config.json` already lists some. Never infer the answer from your own provider or an earlier run.
3. Map every configured agent onto the chosen providers: `models.tiers.*`, `models.intake`, `review.levels.*`. For each entry on a provider not chosen, propose a replacement model and options from a chosen one (`orchestrator_capabilities`; use `search` when `omittedModels` > 0). A newly chosen provider that no entry uses → ask where it should be used (which worker tiers, intake, review levels; e.g. reviews on a different provider than the workers).
4. Show the mapping (role → provider, model, effort), get it confirmed, then save the choice and any remapping in **one** call: `mm config 'providers=["…"]' models.tiers.<t>.provider=… models.tiers.<t>.model=… …`.
5. Pass the same answer to `mm intake --providers a,b`, or put `"providers": [...]` in a hand-written plan's `config` block. `mm` refuses a new run without it.

`mm` only requests agents on chosen providers. A chosen provider stops being available mid-run → tell the user and ask; never substitute on your own. Changing providers mid-run = steps 3 and 4 again (running workers are not moved).

### 2. Run settings

**Base branch** (once per run, never assume `main`): propose the main checkout's branch, confirm. It must exist on the remote (`git ls-remote --heads origin <base>`); local-only → ask to push first. A dirty main checkout is left alone; worktrees branch from `origin/<base>`.

**Ask once per run, together with approval:** delivery (**PR + review loop**, recommended, or **push to base**), `maxSessions` (recommend `min(3, lanes)`), `maxTests` (simultaneous test runs; recommend 2-3 on one machine, or unlimited if tests are light). Change later with `mm config`. These go in the plan's `config` block, next to `providers`; `mm init` writes them to `config.json`. Lowering `maxSessions` never stops running workers; to stop all dispatch use `mm drain on`.

## Intake
- **Jira** (`config.jira` set): `mm intake (--project <KEY> | --jql … | --keys A-1,A-2) --providers <chosen>` (omit `--providers` when adding a batch to a running state). It fetches tickets, builds hard-link lanes (blocks, relates, parent/subtask; blockers first), guesses tiers and areas, writes `.missions/plan.draft.json`, and prints `LAUNCH INTAKE`: a reviewer thread checks areas against the repo, picks tiers and groups same-file missions. When its message arrives: `mm intake-apply`. `--no-review` skips it. Lines: `SKIP` blocked by an outside unfinished ticket · `SOFT` shared area across lanes · `WARN`.
- **Requirements doc:** split it into missions yourself and write the plan (`reference.md`, Plan).
- Tickets: workers write only their own, through `mm jira`. You only read; `mm dispatch` adds the configured label.

**Lanes:** hard link → same lane, blockers first · overlapping `areas` → same lane · rest → own lane. Epic membership is not a link.
- Re-lane: `mm move <KEY>... --lane <id> [--new] [--first | --after <KEY>]` (pending/blocked only).
- Add a batch mid-run: intake + approval, `mm add --plan <file>` (appends only; plan `config` ignored).

**Worker tier:** the cheapest that can do the job (workers burn most usage). Tiers, their meaning (`models.tierGuide`) and their models come from config. Show the tier per mission in the table; the user confirms. Wrong pick → `mm set <KEY> tier=<t>` and `mm resume <KEY> --kind retry` (a new worker).

## Phase 1: Scheduling and dispatch
Lane **dispatchable** when its current mission is merged (or none), the next one's blockers are merged, it is not held, and a slot is free. `mm tick` does scrub + status + ingest + dispatch. Piecewise: `mm next` → `READY / HELD / WAIT`; then `mm dispatch <KEY>`.

`mm dispatch` creates the lane worktree from `origin/<base>`, copies `envFiles` (never read them), installs the lane's `pre-push` guard, renders the worker prompt, marks the mission running and prints `LAUNCH`. Each mission gets a **new worker thread**; it learns about earlier lane work from the summaries in its prompt. Never queue several missions into one worker. A dirty worktree → ask the user, never delete.

Several `READY` lanes → dispatch each, make every call, record each, then end your turn.

## Phase 2: Results (`mm done` / `mm tick`)
- `merged` → mission archived, dependents unblocked, overlap rechecked (`HELD by …`), empty lane → worktree removed (dirty → kept + `TODO ask`), local branch deleted, reviewer worktrees and `mm/review-…` branches removed (uncommitted files or unpushed commits → kept + `TODO ask`; `mm scrub` retries). A kept lane worktree (queue not empty, or a parked mission) has its `config.cleanDirs` build folders deleted. With `config.dedupe`, each `mm test` run ends by sharing identical blocks across lane worktrees (`duperemove`). Sibling PRs that now conflict are handled by their own workers at their next check or merge.
- `failed` → Failures. Dependents `blocked`.
- `needs_decision` → ask the user (`ASK:` has decision, options, worker's pick), then `mm resume <KEY> --kind decision --answer "<a>"`. Scope change → `mm set <KEY> goal="…"`; change the ticket only if the user says.
- `partial` with usage-limit evidence → `waiting_limit`. `partial` without it, or a thread that failed with no report → `partial_retry` (keeps its slot): `mm resume <KEY> --kind retry`, no user question.
- `ERR` bad report or unknown key → nothing changed; read it, fix or ask.

`mm resume` normally sends to the same worker thread, which keeps its context. It prints `LAUNCH` (new thread) only when the tier changed, no thread is recorded, or you pass `--fresh`.

## Failures
| Situation | Action |
|---|---|
| Report `failed` | First time: `mm resume <KEY> --kind retry`. Again: tell the user, no blind retry. |
| Usage limit | `waiting_limit` + reset time (unknown → ask, `mm set <KEY> resumeAt=<iso>`). The watcher (or `mm sync`) says `DUE` → `mm resume <KEY> --kind limit` (same thread). No tier step-down. |
| `partial_retry` | `mm resume <KEY> --kind retry`. Same cause twice → tell the user. |
| Launch or send failed | `mm record --failed`; fix the cause (disabled provider, bad model name → ask), then resume. |
| Blocker `failed` | Report dependents; do not dispatch them. |
| Ticket changed | Re-read; scope changed → re-confirm with the user, resume the worker. |

## Delivery and review (worker's job; full steps in `scripts/templates/worker.txt`)
`mm pr` opens the PR and starts the reviewer (later rounds message the same reviewer thread; the worker makes any `LAUNCH REVIEW` / `SEND REVIEW` call `mm` leaves to it) and the worker ends its turn until the reviewer messages it. The reviewer comments on GitHub and, when nothing is open, comments `Approved <head sha>`. `mm review check` reads the PR and judges: the PR, not any agent's claim, is the verdict. Merge only through `mm review merge`, which requires approval of the **current** head, no unresolved threads, green checks and a test proof for that head. Nothing is delivered (push, merge or a `merged` report) unless the full test command passed through `mm test` on the exact commit (reference.md, Delivery gate). A worker that cannot get that proof reports `failed` or `needs_decision`; never work around it. Repo review rules come from `review.instructions` and review skills from `review.skills`; installed companion skills (`ponytail` for workers, `ponytail-review` for reviewers) are added automatically (reference.md); the verdict protocol comes from `scripts/templates/reviewer.txt`. You never relay review rounds.

## Owner switches (files in `.missions/`)
- `reviews-paused`: no reviewers are started; workers park their PR as `awaiting_tests` (needs tests paused too).
- `tests-paused`: workers implement and open PRs, run no tests, fix every review finding except "tests not run", then report `awaiting_tests`. Merging is refused. Ingest parks the mission: branch + PR kept, ticket untouched, no slot, no area hold, the lane moves on, dependents stay blocked. Not an escalation. Lifted (file deleted) → when a slot is free and the lane idle: `mm resume <KEY> --kind decision --answer "tests are back: run them, finish review, merge"`.

## Goodnight (user writes "goodnight")
1. `mm drain on`. 2. Running workers finish end to end; escalations are still asked. 3. On each wake: `mm done`, then `mm drain status` → `ACTIVE …` or `DRAINED`. 4. `mm drain finish` (removes idle clean worktrees, archives, resets draining, prints a handoff). 5. Chat = paste its output as is.

## Housekeeping
- `mm prune [--dry-run]` deletes local and remote branches of merged mission PRs.
- Test selection (`config.suiteSelection`): the full gate runs only the suites the branch's diff touches; nobody hand-adds `-Skip` flags, and reviewers ask for no suite of an untouched component.
- Emulator (`config.emulator`): one machine-wide, owned by `mm`. Nobody else starts or stops one. `WARN N emulators running` → the user picks which to keep.
- Threads are never deleted by `mm`. A reviewer settles its own thread after approving, a worker after its merge (their prompts say so). Settle other threads only if the user asks. `mm drain finish` stops the watcher; if you made a check-in scheduled task, delete it.

## Red flags: stop
- Polling or sleeping for a worker or reviewer.
- `delegate_task`, a subagent, or any agent that is not a t3code thread `mm` asked for.
- Changing the printed JSON; swapping provider or model silently.
- Replacing a stopped thread with a new one instead of continuing it.
- Two workers on one lane; a next mission before the previous one merged or parked; a dirty worktree reused or deleted.
- Trusting an agent's own claim of its model or of approval (t3code's thread record and the PR are authoritative).
- A worker merging without `Approved <sha>` for the current head, running raw `gh pr merge`, pushing with `--no-verify`, or touching another ticket → inspect the lane.
- Reading or editing `state.json` or reports by hand.
- Asking push-or-PR per mission.
