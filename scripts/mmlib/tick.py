"""mm tick: one manager wake-up in a single call.

scrub → status --reconcile → ingest (pending reports) → dispatch every dispatchable lane.
Each step prints its usual tagged lines; a dispatch failure is reported and the rest carry on.
"""
from argparse import Namespace

from . import dispatch, manager
from . import state as S
from .out import MMError, emit


def cmd_tick(ctx, args):
    ctx.require_manager("tick")
    manager.cmd_scrub(ctx, args)
    manager.cmd_status(ctx, Namespace(reconcile=True))
    code = manager.cmd_ingest(ctx, args) or 0
    if args.no_dispatch:
        return code
    plan = dispatch.dispatch_plan(ctx, S.load(ctx))
    for tag, msg, key in plan:
        if key is None:
            emit(tag, msg)
            continue
        try:
            dispatch.cmd_dispatch(ctx, Namespace(key=key, branch=None, force=False, dry_run=ctx.dry))
        except MMError as e:
            emit("ERR", f"dispatch {key}: {e}")
            code = 1
    return code
