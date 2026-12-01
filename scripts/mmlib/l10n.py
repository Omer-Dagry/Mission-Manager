"""Sibling-conflict auto-fix for Flutter l10n during a stopped `git rebase`.

ARB files are merged semantically from git's index stages (1 base, 2 ours, 3 theirs), so
"keep both sides" never depends on where the conflict markers fell. Mechanical = no key was
changed differently on both sides. Output keeps our side's raw text byte-for-byte and splices in only
the entries that differ (ARBs mix inline/expanded metadata; re-serialising would churn the whole file). Generated app_localizations*.dart take a side, then
`flutter gen-l10n` rebuilds them and every merged key is checked in the generated class.
"""
import json
import re
from pathlib import Path

from . import run
from . import config as C
from .fsio import read_text, write_atomic
from .out import MMError, UsageError, emit, short, sub

ARB_RE = re.compile(r"(^|/)app_[A-Za-z0-9_]+\.arb$")
GEN_RE = re.compile(r"(^|/)app_localizations[A-Za-z0-9_]*\.dart$")
MAX_STEPS = 30


def git(*args, timeout=120):
    return run.run(["git", *args], timeout=timeout)


def rebase_in_progress():
    for name in ("rebase-merge", "rebase-apply"):
        r = git("rev-parse", "--git-path", name)
        if r.ok and r.out.strip() and Path(r.out.strip()).exists():
            return True
    return False


def conflicted():
    r = git("diff", "--name-only", "--diff-filter=U")
    return [l.strip() for l in r.out.splitlines() if l.strip()] if r.ok else []


def stage(path, n):
    r = git("show", f":{n}:{path}")
    return r.out if r.ok else None


def merge_arb(base, ours, theirs):
    """(merged dict, problem keys). Ours order first, then keys new in theirs (keeps @key next to key)."""
    out, problems = {}, []
    for k in list(ours) + [k for k in theirs if k not in ours]:
        in_b, in_o, in_t = k in base, k in ours, k in theirs
        b, o, t = base.get(k), ours.get(k), theirs.get(k)
        if in_o and in_t:
            if o == t:
                out[k] = o
            elif in_b and o == b:
                out[k] = t
            elif in_b and t == b:
                out[k] = o
            else:
                problems.append(k)
        elif in_o:
            if not in_b:
                out[k] = o           # added on our side
            elif o != b:
                problems.append(k)   # they deleted, we changed
        else:
            if not in_b:
                out[k] = t           # added on their side
            elif t != b:
                problems.append(k)   # we deleted, they changed
    return out, problems


def indent_of(text):
    m = re.search(r"^([ \t]+)\"", text or "", re.M)
    return m.group(1) if m else "  "


def serialize(obj, like):
    text = json.dumps(obj, ensure_ascii=False, indent=indent_of(like))
    return text + ("\n" if (like or "").endswith("\n") else "")


def entries(text):
    """[(key, start, end)] raw spans of the top-level object's members."""
    dec = json.JSONDecoder()
    n = len(text)

    def ws(j):
        while j < n and text[j] in " \t\r\n":
            j += 1
        return j
    j = ws(text.index("{") + 1)
    out = []
    if text[j] == "}":
        return out
    while True:
        start = j
        if text[j] != '"':
            raise ValueError(f"expected key at {j}")
        key, j = json.decoder.scanstring(text, j + 1)
        j = ws(j)
        if text[j] != ":":
            raise ValueError(f"expected ':' at {j}")
        _, j = dec.raw_decode(text, ws(j + 1))
        out.append((key, start, j))
        j = ws(j)
        if text[j] == ",":
            j = ws(j + 1)
            continue
        if text[j] == "}":
            return out
        raise ValueError(f"expected ',' or '}}' at {j}")


def splice(obj, ours, ours_text, theirs_text):
    """Our raw text untouched; only entries that differ come from their raw text. None if unsure."""
    try:
        oe = entries(ours_text)
        te = {k: theirs_text[s:e] for k, s, e in entries(theirs_text)}
    except (ValueError, json.JSONDecodeError):
        return None
    if not oe:
        return None
    o_raw = {k: ours_text[s:e] for k, s, e in oe}
    o_idx = {k: i for i, (k, _, _) in enumerate(oe)}
    gaps = [ours_text[oe[i][2]:oe[i + 1][1]] for i in range(len(oe) - 1)]
    default_gap = max(set(gaps), key=gaps.count) if gaps else ",\n  "
    out, prev = [ours_text[:oe[0][1]]], None
    for k, v in obj.items():
        raw = o_raw[k] if k in ours and ours[k] == v else te.get(k)
        if raw is None:
            return None
        if prev is not None:
            pi, ki = o_idx.get(prev), o_idx.get(k)
            out.append(gaps[pi] if pi is not None and ki == pi + 1 else default_gap)
        out.append(raw)
        prev = k
    out.append(ours_text[oe[-1][2]:])
    text = "".join(out)
    try:
        return text if json.loads(text) == obj else None
    except json.JSONDecodeError:
        return None


def project_dir(path):
    """Nearest dir above `path` holding l10n.yaml (else pubspec.yaml)."""
    p = Path(path).resolve().parent
    fallback = None
    for d in [p, *p.parents]:
        if (d / "l10n.yaml").exists():
            return d
        if fallback is None and (d / "pubspec.yaml").exists():
            fallback = d
    return fallback


def generated_file(project):
    hits = [f for f in project.rglob("app_localizations.dart") if "build" not in f.relative_to(project).parts[:1]]
    return hits[0] if hits else None


def keys_of(obj):
    return {k for k in obj if not k.startswith("@")}


def resolve_step(ctx, conf):
    """Resolve one stopped commit. Returns (files, added keys) or raises/returns None when not mechanical."""
    other = [p for p in conf if not ARB_RE.search(p) and not GEN_RE.search(p)]
    if other:
        emit("NOT-MECHANICAL", f"{', '.join(other[:8])} → escalate")
        return None
    arbs = [p for p in conf if ARB_RE.search(p)]
    gens = [p for p in conf if GEN_RE.search(p)]
    merged, expected, added = {}, set(), 0
    for p in arbs:
        texts = [stage(p, n) for n in (1, 2, 3)]
        if texts[1] is None or texts[2] is None:
            emit("NOT-MECHANICAL", f"{p} deleted on one side → escalate")
            return None
        try:
            b, o, t = (json.loads(x) if x else {} for x in texts)
        except json.JSONDecodeError as e:
            emit("NOT-MECHANICAL", f"{p} side is not valid JSON ({e}) → escalate")
            return None
        obj, problems = merge_arb(b, o, t)
        if problems:
            emit("NOT-MECHANICAL", f"{p} keys changed differently on both sides: {', '.join(problems[:10])} → escalate")
            return None
        text = splice(obj, o, texts[1], texts[2])
        if text is None:
            emit("WARN", f"{p}: could not keep original formatting; re-serialised")
            text = serialize(obj, texts[1])
        merged[p] = text
        expected |= keys_of(obj)
        added += len(keys_of(obj) - keys_of(o))
    if ctx.dry:
        emit("DRY", f"merge {len(arbs)} ARB (+{added} keys), take ours for {len(gens)} generated, flutter gen-l10n, rebase --continue")
        return [], 0
    for p, text in merged.items():
        write_atomic(p, text)
        json.loads(read_text(p))
    for p in gens:
        r = git("checkout", "--ours", "--", p)
        if not r.ok:
            raise MMError(f"git checkout --ours {p}: {short(r.err, 160)}")
    project = project_dir(arbs[0] if arbs else gens[0])
    if project is None:
        raise MMError("no l10n.yaml / pubspec.yaml above the ARB files; cannot regenerate")
    if arbs:
        r = run.run(["flutter", "gen-l10n"], cwd=project, timeout=600)
        if not r.ok:
            raise MMError(f"flutter gen-l10n failed: {short(r.err or r.out, 240)} (files merged, not staged; "
                          "fix or `git rebase --abort` + escalate)")
        gen = generated_file(project)
        if gen is None:
            raise MMError("generated app_localizations.dart not found after gen-l10n")
        code = read_text(gen)
        missing = sorted(k for k in expected if not re.search(rf"\b{re.escape(k)}\b", code))
        if missing:
            raise MMError(f"keys missing from generated class: {', '.join(missing[:10])} → escalate")
    regen = [l.strip() for l in git("diff", "--name-only").out.splitlines() if GEN_RE.search(l.strip())]
    files = sorted(set(arbs) | set(gens) | set(regen))
    r = git("add", "--", *files)
    if not r.ok:
        raise MMError(f"git add failed: {short(r.err, 160)}")
    return files, added


def cmd_l10n_resolve(ctx, args):
    if C.load(ctx).get("conflictResolver") != "flutter-l10n":
        raise UsageError("config.conflictResolver is not flutter-l10n")
    if not rebase_in_progress():
        raise UsageError("no rebase in progress (run during a stopped `git rebase origin/<base>`)")
    all_files, total_added, steps = set(), 0, 0
    while rebase_in_progress():
        steps += 1
        if steps > MAX_STEPS:
            raise MMError(f"rebase still running after {MAX_STEPS} steps")
        conf = conflicted()
        if conf:
            res = resolve_step(ctx, conf)
            if res is None:
                return 1
            if ctx.dry:
                return 0
            files, added = res
            all_files |= set(files)
            total_added += added
        r = git("-c", "core.editor=true", "rebase", "--continue", timeout=300)
        if not r.ok and not conflicted():
            raise MMError(f"rebase --continue stopped: {short(r.err or r.out, 240)}")
    emit("OK", f"{args.key}: resolved {len(all_files)} files (+{total_added} keys) in {steps} step(s), rebase done")
    sub(f"files: {', '.join(sorted(all_files)) or '-'}")
    if not getattr(args, "quiet", False):
        emit("NEXT", f"flutter analyze (no new issues in touched files) → mm test {args.key} --compare → "
                     f"git push --force-with-lease → mm review comment {args.key} \"<why>\" → mm review request {args.key}")
    return 0
