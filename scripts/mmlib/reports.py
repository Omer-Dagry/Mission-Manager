"""Final worker report format (reports/<KEY>.md)."""
import re

FIELDS = ["STATUS", "PR", "ROUNDS", "COMMITS", "FILES", "AREAS", "TESTS", "SUMMARY", "QUESTION", "NOTES"]
LIST_FIELDS = {"COMMITS", "FILES", "AREAS"}
STATUSES = {"merged", "failed", "needs_decision", "partial", "awaiting_tests"}
_HDR = re.compile(r"^(%s):[ \t]?(.*)$" % "|".join(FIELDS))
_PR_NUM = re.compile(r"/pull/(\d+)")


class ReportError(ValueError):
    pass


def parse(text):
    """Return dict of fields. List fields → list[str]; others → str. Raises ReportError."""
    raw, cur = {}, None
    for line in text.splitlines():
        if line.strip().startswith("```"):
            continue
        m = _HDR.match(line)
        if m and m.group(1) not in raw:
            cur = m.group(1)
            raw[cur] = [m.group(2)] if m.group(2).strip() else []
        elif cur:
            raw[cur].append(line)
    out = {}
    for key, lines in raw.items():
        if key in LIST_FIELDS:
            items = [l.strip().lstrip("-*•").strip() for l in lines if l.strip()]
            if key == "AREAS" and len(items) == 1 and "," in items[0]:
                items = [a.strip() for a in items[0].split(",") if a.strip()]
            out[key] = items
        else:
            out[key] = "\n".join(l.rstrip() for l in lines).strip()
    status = out.get("STATUS", "").strip().lower()
    if status not in STATUSES:
        raise ReportError(f"STATUS {out.get('STATUS', '<missing>')!r} not one of {sorted(STATUSES)}")
    out["STATUS"] = status
    return out


def pr_info(fields):
    """(number|None, url|None) from the PR field."""
    val = (fields.get("PR") or "").strip()
    if not val or val.lower() in {"none", "-", "n/a"}:
        return None, None
    m = _PR_NUM.search(val)
    if m:
        return int(m.group(1)), val.split()[0]
    m = re.search(r"#?(\d+)", val)
    return (int(m.group(1)), None) if m else (None, None)


def rounds(fields):
    m = re.search(r"\d+", fields.get("ROUNDS") or "")
    return int(m.group(0)) if m else 0
