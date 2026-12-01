"""Lane readiness and area overlap (Phase 1 rules)."""
from . import state as S


def norm_area(a):
    return str(a).strip().replace("\\", "/").strip("/").lower()


def areas_overlap(a, b):
    """Shared areas: equal, or one is a path prefix of the other."""
    hits = []
    for x in {norm_area(v) for v in a if str(v).strip()}:
        for y in {norm_area(v) for v in b if str(v).strip()}:
            if x == y or x.startswith(y + "/") or y.startswith(x + "/"):
                hits.append(x if len(x) <= len(y) else y)
    return sorted(set(hits))


def hold_active(st, ln):
    hold = ln.get("hold")
    if not hold:
        return False
    m = S.mission(st, hold.get("mission"))
    return bool(m) and m.get("status") in S.IN_FLIGHT and hold.get("mission") not in S.done_keys(st)


def lane_next(st, ln):
    """(state, key, detail). state: busy | ready | blocked | held | failed | waiting | missing | empty."""
    done = S.done_keys(st)
    cur = ln.get("current")
    if cur and cur not in done:
        m = S.mission(st, cur)
        if m is None:
            return "missing", cur, "current mission not in state"
        if m.get("status") in S.IN_FLIGHT:
            return "busy", cur, m["status"]
        if m.get("status") == "failed":
            return "failed", cur, m.get("lastError") or "failed"
    for key in ln.get("queue", []):
        if key in done:
            continue
        m = S.mission(st, key)
        if m is None:
            return "missing", key, "queued mission not in state"
        status = m.get("status")
        if status == S.AWAITING_TESTS:  # parked (tests paused): the lane moves on; dependents wait via blockedBy
            continue
        if status == "failed":
            return "failed", key, m.get("lastError") or "failed"
        if status in S.IN_FLIGHT:
            return "busy", key, status
        missing = [b for b in m.get("blockedBy", []) if b not in done]
        if missing:
            return "blocked", key, ",".join(missing)
        if status == "blocked":
            return "blocked", key, "marked blocked"
        if hold_active(st, ln):
            h = ln["hold"]
            return "held", key, f"{h.get('lane')} ({h.get('mission')})"
        return "ready", key, ""
    return "empty", None, ""


def overlap_holds(st, ln, areas):
    """Lanes whose in-flight mission shares areas with this lane's known areas → hold info, or None."""
    if st.get("config", {}).get("ignoreOverlap"):  # owner switch: run overlapping lanes, resolve conflicts later
        return None
    for other in st.get("lanes", []):
        if other is ln or not other.get("current"):
            continue
        om = S.mission(st, other["current"])
        if not om or om.get("status") not in S.IN_FLIGHT:
            continue
        hits = areas_overlap(areas, om.get("areas", []))
        if hits:
            return {"lane": other["id"], "mission": om["id"], "areas": hits}
    return None
