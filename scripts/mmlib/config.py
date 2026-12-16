"""<repo>/.missions/config.json: everything repo-specific. No hidden defaults: every key must be present
(null = feature off). `mm config-init` writes the template; `mm config-check` validates."""
import os
import re
from pathlib import Path

from . import run
from .fsio import dump_json, load_json
from .out import UsageError

VERSION = 1
TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "config.template.json"
# Where mission-manager is installed: the optional companion skills are its sibling folders.
SKILLS_DIR = Path(__file__).resolve().parents[3]
RESOLVERS = ("flutter-l10n",)
ISOLATION_KEYS = ("match", "args", "project", "ports", "portStep", "env", "sweepDir")
EMULATOR_KEYS = ("avd", "serial", "androidSdk", "headless", "memoryMb", "noSnapshot", "gpu", "logOutput",
                 "bootMaxMin", "idleCloseMin", "timeoutMin", "match", "unlessArgs", "skipArg", "waiver", "areaRegex",
                 "textRegex",
                 "device")
SELECTION_KEYS = ("script", "alwaysFull", "neutral", "suites", "waiver")
JIRA_KEYS = ("siteUrl", "jql", "label", "doneOnMerge", "statuses")


def home():
    """Where everything mm creates outside a repo lives, one folder per project below it: lane worktrees,
    test-isolation folders and the like. $MM_HOME, else <system drive>/mission-manager (Windows) or
    ~/mission-manager. Never a temp folder: cleaners empty those."""
    if os.environ.get("MM_HOME"):
        return Path(os.environ["MM_HOME"])
    if os.name == "nt":
        return Path(os.environ.get("SystemDrive", "C:") + "/") / "mission-manager"
    return Path.home() / "mission-manager"


def path(ctx):
    return ctx.p("config.json")


def template():
    return load_json(TEMPLATE_PATH)


def load(ctx):
    """Read config.json (not validated) and point run.tool() at any configured tool paths."""
    if not path(ctx).exists():
        raise UsageError("no .missions/config.json: run mm config-init, fill it in, then mm config-check")
    cfg = load_json(path(ctx))
    run.set_tools(cfg.get("tools"))
    return cfg


def save(ctx, cfg):
    dump_json(path(ctx), cfg)
    run.set_tools(cfg.get("tools"))


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _target(errs, where, t):
    if not isinstance(t, dict) or not t.get("provider") or not t.get("model"):
        errs.append(f"{where}: needs provider + model")
    elif not isinstance(t.get("options", {}), dict):
        errs.append(f"{where}.options must be an object")


def _selected(errs, where, t, providers):
    provider = t.get("provider") if isinstance(t, dict) else None
    if providers and provider and provider not in providers:
        errs.append(f"{where}: provider {provider} is not in providers ({', '.join(providers)}) → remap it to a "
                    f"selected provider, or ask the user to add {provider}")


def skill_path(repo, entry):
    """A review.skills.always or .folders entry: `~` and absolute paths as they are, anything else relative to the repo."""
    p = Path(os.path.expanduser(entry))
    return p if p.is_absolute() else Path(repo) / p


def companion_skill(name):
    """SKILL.md of a companion skill installed next to mission-manager, or None (not installed: prompts omit it)."""
    p = SKILLS_DIR / name / "SKILL.md"
    return p.resolve() if p.is_file() else None


def _skills(errs, value, repo):
    def paths(key):
        return isinstance(value.get(key), list) and all(isinstance(s, str) and s for s in value[key])

    if not (isinstance(value, dict) and isinstance(value.get("auto"), bool) and paths("always") and paths("folders")):
        errs.append('review.skills must be {"always": [skill file paths], "folders": [skill folder paths], '
                    '"auto": true | false}')
        return
    if repo is not None:
        errs.extend(f"review.skills.always: no such file: {s}" for s in value["always"]
                    if not skill_path(repo, s).is_file())
        errs.extend(f"review.skills.folders: no such folder: {s}" for s in value["folders"]
                    if not skill_path(repo, s).is_dir())


def require_selected(cfg, where, spec):
    """Last gate before a thread request: never launch an agent on a provider the user did not choose."""
    errs = []
    _selected(errs, where, spec, cfg.get("providers"))
    if errs or not cfg.get("providers"):
        raise UsageError(errs[0] if errs else "config.providers is empty: ask the user which providers to use")


def _section(errs, name, value, keys):
    if value is None:
        return False
    if not isinstance(value, dict):
        errs.append(f"{name} must be an object or null")
        return False
    errs.extend(f"{name}.{k} missing" for k in keys if k not in value)
    return all(k in value for k in keys)


def validate(cfg, repo=None):
    """Return a list of problems; empty = usable."""
    cfg = {"suiteSelection": None, "testStoppedEarlyRegex": None, **cfg}  # optional: configs written before it stay valid
    if isinstance(cfg.get("emulator"), dict):
        cfg["emulator"] = {"device": None, **cfg["emulator"]}  # optional too
    errs = [f"{k} missing" for k in template() if k not in cfg]
    if errs:
        return errs
    if cfg["version"] != VERSION:
        errs.append(f"version must be {VERSION}")
    for k in ("baseBranch", "worktreeRoot", "testCommand"):
        if not cfg[k]:
            errs.append(f"{k} is empty")
    if cfg["delivery"] not in ("pr", "push"):
        errs.append("delivery must be pr | push")
    if not whole(cfg["maxSessions"]):
        errs.append("maxSessions must be a whole number >= 1")
    if cfg["checkInSeconds"] is not None and not (whole(cfg["checkInSeconds"]) and cfg["checkInSeconds"] >= 10):
        errs.append("checkInSeconds must be null (no check-in) or a whole number >= 10")
    if cfg["maxTests"] is not None and not whole(cfg["maxTests"]):
        errs.append("maxTests must be null (unlimited) or a whole number >= 1")
    if not isinstance(cfg["envFiles"], list) or not isinstance(cfg["workerInstructions"], list):
        errs.append("envFiles and workerInstructions must be lists")
    if not isinstance(cfg.get("dedupe", False), bool):
        errs.append("dedupe must be true or false")
    dirs = cfg.get("cleanDirs", [])
    if not isinstance(dirs, list) or not all(
            isinstance(d, str) and d.strip("./") and not os.path.isabs(d)
            and not {"..", ".git"} & set(d.replace("\\", "/").split("/")) for d in dirs):
        errs.append("cleanDirs must be a list of folders relative to the worktree (no '..' or .git)")

    providers = cfg["providers"]
    if not isinstance(providers, list) or not providers or not all(isinstance(p, str) and p for p in providers):
        errs.append("providers is empty: ask the user which t3code providers to use (providerInstanceId list)")
        providers = None

    models = cfg["models"] or {}
    tiers = models.get("tiers") or {}
    if not tiers:
        errs.append("models.tiers is empty")
    for name, t in tiers.items():
        _target(errs, f"models.tiers.{name}", t)
        _selected(errs, f"models.tiers.{name}", t, providers)
    if models.get("default") not in tiers:
        errs.append("models.default must name a tier")
    _target(errs, "models.intake", models.get("intake"))
    _selected(errs, "models.intake", models.get("intake"), providers)

    if cfg["delivery"] == "pr":
        review = cfg["review"] or {}
        levels = review.get("levels") or {}
        for name, t in levels.items():
            _target(errs, f"review.levels.{name}", t)
            _selected(errs, f"review.levels.{name}", t, providers)
        if review.get("default") not in levels:
            errs.append("review.default must name a level in review.levels")
        if not whole(review.get("maxRounds")):
            errs.append("review.maxRounds must be a whole number >= 1")
        if not review.get("selfTag"):
            errs.append("review.selfTag is empty")
        if review.get("isolation") not in ("worktree", "shared"):
            errs.append("review.isolation must be worktree | shared")
        _skills(errs, review.get("skills"), repo)
        rules = review.get("instructions")
        if rules and repo is not None and not (Path(repo) / rules).is_file():
            errs.append(f"review.instructions: no such file in repo: {rules}")

    if _section(errs, "jira", cfg["jira"], JIRA_KEYS):
        if cfg["jira"]["doneOnMerge"] not in ("worker", "manager", "automation"):
            errs.append("jira.doneOnMerge must be worker | manager | automation")
    _section(errs, "testIsolation", cfg["testIsolation"], ISOLATION_KEYS)
    keep = (cfg["testIsolation"] or {}).get("keepStackArg") if isinstance(cfg["testIsolation"], dict) else None
    if keep is not None and not (isinstance(keep, str) and keep):
        errs.append("testIsolation.keepStackArg must be null or the test command's switch that keeps the stack up")
    try:
        re.compile(cfg["testStoppedEarlyRegex"] or "")
    except (re.error, TypeError) as e:
        errs.append(f"testStoppedEarlyRegex: bad regex: {e}")
    if _section(errs, "emulator", cfg["emulator"], EMULATOR_KEYS):
        emu = cfg["emulator"]
        if emu["memoryMb"] is not None and not whole(emu["memoryMb"]):
            errs.append("emulator.memoryMb must be null (use the AVD's own) or a whole number of MB")
        if emu["gpu"] is not None and not (isinstance(emu["gpu"], str) and emu["gpu"]):
            errs.append("emulator.gpu must be null (use the AVD's own) or a -gpu mode name")
        errs += [f"emulator.{k} must be true or false" for k in ("headless", "noSnapshot", "logOutput")
                 if not isinstance(emu[k], bool)]
        dev = emu["device"]
        if dev is not None and not (isinstance(dev, dict) and (dev.get("serial") or dev.get("serials")) and dev.get("supportFile")
                                    and isinstance(dev.get("serials", []), list)
                                    and all(isinstance(s, str) and s for s in dev.get("serials", []))):
            errs.append("emulator.device must be null or {serial | serials, supportFile}")
        if isinstance(dev, dict) and dev.get("localDoneRegex") is not None:
            try:
                re.compile(dev["localDoneRegex"])
            except (re.error, TypeError) as e:
                errs.append(f"emulator.device.localDoneRegex: bad regex: {e}")
    if _section(errs, "suiteSelection", cfg["suiteSelection"], SELECTION_KEYS):
        sel = cfg["suiteSelection"]
        suites = sel["suites"] if isinstance(sel["suites"], list) else []
        if not suites or not all(isinstance(s, dict) and s.get("skipArg") and s.get("paths") for s in suites):
            errs.append("suiteSelection.suites must be a list of {skipArg, paths}")
            suites = []
        for p in [sel["alwaysFull"], sel["neutral"]] + [s["paths"] for s in suites]:
            try:
                re.compile(p or "")
            except re.error as e:
                errs.append(f"suiteSelection: bad regex {p!r}: {e}")
    if cfg["conflictResolver"] is not None and cfg["conflictResolver"] not in RESOLVERS:
        errs.append(f"conflictResolver must be null or one of {', '.join(RESOLVERS)}")
    if repo is not None:
        errs += [f"workerInstructions: no such file in repo: {f}" for f in cfg["workerInstructions"]
                 if not (Path(repo) / f).is_file()]
    return errs


def require_valid(cfg, repo=None):
    errs = validate(cfg, repo)
    if errs:
        raise UsageError(".missions/config.json invalid:\n  " + "\n  ".join(errs))
