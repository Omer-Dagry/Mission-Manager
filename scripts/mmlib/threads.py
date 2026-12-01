"""t3code thread requests. Every agent mm uses is its own top-level t3code thread (never a delegated subagent),
so its context survives a usage limit, an interrupt or a restart and a later message continues it.

mm does what the t3code CLI can do itself (t3.py): sending messages, reading statuses, and starting a thread that
gets its own new worktree. For the rest (a launch into a given folder), and whenever the CLI is missing or fails, it
prints `LAUNCH <who> {t3_thread_launch arguments}` or `SEND <who> {t3_thread_send arguments}` and the agent reading
the output makes that exact call.

A standalone thread does not wake anyone when it ends, so whoever waits on it is told by a message: workers and
the intake reviewer message the manager thread, reviewers message their worker thread. A thread that stops
without sending one is found by `mm sync`.
"""
import json

from . import clock, t3
from .fsio import read_text, write_atomic
from .out import UsageError, emit

# t3code shows a launched thread that its first message came from another thread, not from the user, and a careful
# model may decline to act on it. So every assignment says plainly where it comes from. It never claims to be the user.
ORIGIN = ("This is your assignment in a Mission Manager run that the user started. Mission Manager works by having its "
          "manager thread launch a separate t3code thread for each piece of work, so this message comes from the "
          "manager side rather than being typed by the user. This thread exists only for this assignment. ")

# Thread statuses as t3code lists them.
ACTIVE = ("preparing", "queued", "starting", "running", "waiting")
STOPPED = ("idle", "completed", "interrupted", "failed", "cancelled", "rolled_back")


def manager_file(ctx):
    return ctx.p("manager-thread")


def manager_id(ctx):
    path = manager_file(ctx)
    value = read_text(path).strip() if path.exists() else ""
    if not value:
        raise UsageError("manager thread unknown: run mm manager --thread <your own t3code thread id> "
                         "(orchestrator_capabilities returns it as parentThreadId)")
    return value


def set_manager(ctx, thread):
    ctx.missions.mkdir(parents=True, exist_ok=True)
    write_atomic(manager_file(ctx), thread.strip() + "\n")


def model_selection(spec):
    """Config target {provider, model, options} -> t3_thread_launch modelSelection."""
    out = {"instanceId": spec["provider"], "model": spec["model"]}
    if spec.get("options"):
        out["options"] = [{"id": k, "value": v} for k, v in spec["options"].items()]
    return out


def launch_request(who, title, spec, workspace, message):
    return {"title": title, "modelSelection": model_selection(spec), "workspaceStrategy": workspace,
            "message": ORIGIN + message, "clientRequestId": f"mm-{who}-launch-{clock.stamp()}"}


def send_request(who, thread, message):
    # auto: starts an idle or stopped thread, steers or queues on a running one
    return {"threadId": thread, "message": message, "mode": "auto", "clientRequestId": f"mm-{who}-send-{clock.stamp()}"}


def line(kind, who, request):
    emit(kind, f"{who} {json.dumps(request, ensure_ascii=False)}")


def deliver(ctx, who, thread, message, tag=None):
    """Send `message` to a thread. True = mm sent it. False = it printed a `SEND <who>` line the agent has to
    make (`tag` names its clientRequestId when `who` is not unique enough)."""
    if not ctx.dry:
        try:
            t3.send(thread, message)
            emit("OK", f"{who} message sent to thread {thread} (t3 CLI)")
            return True
        except t3.Failed as e:
            if not e.missing:
                note = " It may have arrived anyway: t3_thread_read that thread before sending." if e.maybe_done else ""
                emit("WARN", f"t3 CLI could not send: {e}.{note}")
    line("SEND", who, send_request(tag or who, thread, message))
    return False


def notify_call(who, thread, message):
    """The exact t3_thread_send arguments an agent is told to use to report back."""
    return json.dumps(send_request(who, thread, message), ensure_ascii=False)
