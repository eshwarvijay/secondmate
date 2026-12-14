#!/usr/bin/env python3
# ponytail: one stdlib-only resolver, fail closed everywhere -- a refused run beats a silently wrong model.
"""models.py -- tier-aware maker/checker model resolution for secondmate.

Config: SM_MODELS_CONFIG (default ~/.config/secondmate/models.json; copy bin/models.example.json and fill
in its REPLACE- placeholders). "models" maps KEYs to {"profile", "family", "class"}; "tiers" maps
critical/normal/light to a maker/checker KEY pair. Per role: --model flag > SM_*_MODEL env > the config
tier entry; a value is a config KEY, a profile ARN, or a raw id.
Fail closed, exit 2 + one-line stderr reason:
  R1  maker and checker must differ in family (unknown==unknown too); NO override
  R2  tier critical needs a frontier-class checker, unless BOTH --allow-light-checker and --reason are
      given (then: stderr warning + one JSON line appended to $SM_MODEL_OVERRIDE_LOG, default
      ${SM_LOOP_STATE:-.secondmate}/model-overrides.jsonl)
Exit codes: 0 ok, 2 refused (usage/config/rule), 1 only from --selfcheck failures.
"""
import argparse, contextlib, io, json, os, sys
from datetime import datetime, timezone

PONYTAIL_FULL_MAX_ROUND = 2  # rounds <= this run ponytail "full" -- the ONLY place this rule lives
CLASSES = ("frontier", "open", "light")
TIERS = ("critical", "normal", "light")
DEFAULT_TIER = "normal"
PLACEHOLDER_MARKS = ("REPLACE", "ACCOUNT_ID", "<")  # unfilled example values are refused, never resolved
ROLE_ENV = {"maker": "SM_MAKER_MODEL", "checker": "SM_CHECKER_MODEL"}
ENV_KEYS = ("SM_MODELS_CONFIG", "SM_MAKER_MODEL", "SM_CHECKER_MODEL", "SM_MODEL_OVERRIDE_LOG", "SM_LOOP_STATE")
FAKE_ARN = "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/selfcheck-{}"

class Refused(Exception):
    """Any fail-closed refusal: bad usage/config or a rule violation (exit 2)."""

def config_path():
    return os.environ.get("SM_MODELS_CONFIG") or os.path.expanduser("~/.config/secondmate/models.json")

def load_config(path=None):
    path = path or config_path()
    try:
        with open(path, encoding="utf-8") as f: cfg = json.load(f)
    except FileNotFoundError: raise Refused(f"no models config at {path}; create one from bin/models.example.json")
    except OSError as e: raise Refused(f"cannot read models config {path}: {e}")
    except json.JSONDecodeError as e: raise Refused(f"models config {path} is not valid JSON: {e}")
    validate_config(cfg, path)
    return cfg

def validate_config(cfg, path):
    if not isinstance(cfg, dict) or not isinstance(cfg.get("models"), dict):
        raise Refused(f"{path}: 'models' must be an object of model entries")
    models = cfg["models"]
    for key, entry in models.items():
        if not isinstance(entry, dict): raise Refused(f"{path}: model '{key}' must be an object")
        for field in ("profile", "family"):
            if not isinstance(entry.get(field), str) or not entry[field].strip(): raise Refused(f"{path}: model '{key}' needs a non-empty string '{field}'")
        if entry.get("class") not in CLASSES: raise Refused(f"{path}: model '{key}' class must be one of {', '.join(CLASSES)}")
        if any(mark in entry["profile"] for mark in PLACEHOLDER_MARKS):
            raise Refused(f"{path}: model '{key}' profile is a placeholder; fill it in from bin/models.example.json")
    tiers = cfg.get("tiers")
    if not isinstance(tiers, dict): raise Refused(f"{path}: 'tiers' must be an object")
    for tier in TIERS:
        slot = tiers.get(tier)
        if not isinstance(slot, dict): raise Refused(f"{path}: tiers.{tier} is missing or not an object")
        for role in ("maker", "checker"):
            if slot.get(role) not in models: raise Refused(f"{path}: tiers.{tier}.{role} must name a KEY from 'models'")

def lookup_model(cfg, value):
    """A config KEY, a configured profile ARN, or a raw model id -> resolved entry.
    Family is normalised here, once, so R1 compares like with like."""
    models = cfg["models"]
    if value in models:
        entry = models[value]
        return {"key": value, **entry, "family": entry["family"].strip().casefold()}
    for key, entry in models.items():
        if entry["profile"] == value:
            return {"key": None, **entry, "family": entry["family"].strip().casefold()}
    return {"key": None, "profile": value, "family": "unknown", "class": "unknown"}

def resolve_role(cfg, tier, role, explicit):
    """Per role: explicit flag value > SM_*_MODEL env > the config tier entry."""
    for value in (explicit, os.environ.get(ROLE_ENV[role])):
        if value: return lookup_model(cfg, value)
    return lookup_model(cfg, cfg["tiers"][tier][role])

def check_rules(tier, maker, checker, allow_light, reason):
    """R1 (family diversity, no override) and R2 (critical needs a frontier checker)."""
    if allow_light and not reason: raise Refused("--allow-light-checker requires a non-empty --reason")
    if maker["family"] == checker["family"]:
        raise Refused(f"maker and checker are the same family ({maker['family']}); R1 has no override")
    if tier == "critical" and checker["class"] != "frontier":
        if not allow_light:
            raise Refused(f"tier critical needs a frontier-class checker, got {checker['class']!r}; override with --allow-light-checker --reason")
        log_override(tier, maker, checker, reason)
        print(f"warning: critical checker override class={checker['class']} reason={reason}", file=sys.stderr)

def override_log_path():
    return os.environ.get("SM_MODEL_OVERRIDE_LOG") or \
        os.path.join(os.environ.get("SM_LOOP_STATE") or ".secondmate", "model-overrides.jsonl")

def log_override(tier, maker, checker, reason):
    path = override_log_path()
    if os.path.dirname(path): os.makedirs(os.path.dirname(path), exist_ok=True)
    line = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tier": tier,
            "checker": checker["profile"], "class": checker["class"], "reason": reason, "maker": maker["profile"]}
    # ponytail: plain append, no cross-process lock -- one CLI invocation owns one round's log line
    with open(path, "a", encoding="utf-8") as f: f.write(json.dumps(line) + "\n")

def ponytail_level(round_):
    """Loop round -> 'full' (1..PONYTAIL_FULL_MAX_ROUND) or 'ultra' (above it); None if out of range."""
    if isinstance(round_, bool) or not isinstance(round_, int) or round_ < 1: return None
    return "full" if round_ <= PONYTAIL_FULL_MAX_ROUND else "ultra"

def parse_round(text):
    try: return int(text)
    except (TypeError, ValueError): return None

def _refuse(msg):
    print(f"models: {msg}", file=sys.stderr); return 2

def split_explicit(args):
    """resolve's flags -> (explicit maker id, explicit checker id): --model overrides the role named
    by --role; --maker-model always names the maker. Disagreement is refused."""
    maker = args.model if args.role == "maker" else None
    checker = args.model if args.role == "checker" else None
    if args.maker_model and maker and maker != args.maker_model:
        raise Refused("--model and --maker-model disagree on the maker")
    return args.maker_model or maker, checker

def resolve_pair(cfg, tier, maker_id, checker_id, allow_light=False, reason=None):
    maker = resolve_role(cfg, tier, "maker", maker_id)
    checker = resolve_role(cfg, tier, "checker", checker_id)
    check_rules(tier, maker, checker, allow_light, reason)
    return maker, checker

def cmd_resolve(args):
    try:
        tier = args.tier or DEFAULT_TIER  # the tier default lives here, not in argparse
        maker, checker = resolve_pair(load_config(), tier, *split_explicit(args),
                                      args.allow_light_checker, args.reason)
    except Refused as e:
        return _refuse(str(e))
    print((maker if args.role == "maker" else checker)["profile"]); return 0

def cmd_show(args):
    round_ = parse_round(args.round)
    try:
        if ponytail_level(round_) is None:
            raise Refused(f"--round must be an integer >= 1, got {args.round!r}")
        maker, checker = resolve_pair(load_config(), args.tier, args.maker_model, args.checker_model)
    except Refused as e:
        return _refuse(str(e))
    # config KEYs in the disclosure line when the value resolved from a KEY, else the raw value
    print(f"[tier={args.tier} maker={maker['key'] or maker['profile']} "
          f"checker={checker['key'] or checker['profile']} ponytail={ponytail_level(round_)} round={round_}]"); return 0

def build_parser():
    parser = argparse.ArgumentParser(prog="models.py", description=__doc__.splitlines()[0])
    parser.add_argument("--selfcheck", action="store_true", help="run built-in checks (exit 0 ok / 1 fail)")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("resolve", help="print the resolved profile or model id for one role")
    p.add_argument("--tier", choices=TIERS, help=f"tier to resolve from (default: {DEFAULT_TIER})")
    p.add_argument("--role", choices=("maker", "checker"), required=True)
    p.add_argument("--model", help="explicit model for --role: a config KEY, profile ARN, or raw id")
    p.add_argument("--maker-model", help="explicit model for the maker role, regardless of --role")
    p.add_argument("--allow-light-checker", action="store_true",
                   help="critical tier only: allow a non-frontier checker (requires --reason)")
    p.add_argument("--reason", help="why the critical-checker override is safe (required with --allow-light-checker)")
    p = sub.add_parser("show", help="print the one-line disclosure tag for a round")
    p.add_argument("--tier", choices=TIERS, required=True)
    p.add_argument("--round", required=True, help="loop round number (integer >= 1)")
    p.add_argument("--maker-model"); p.add_argument("--checker-model")
    p = sub.add_parser("ponytail-level", help="print the ponytail level for a loop round")
    p.add_argument("--round", required=True, help="loop round number (integer >= 1)")
    return parser

def main(argv):
    args = build_parser().parse_args(argv)
    if args.selfcheck: return selfcheck()
    if args.cmd is None:
        build_parser().print_usage(sys.stderr)
        return _refuse("choose a subcommand (resolve, show, ponytail-level) or pass --selfcheck")
    try:
        if args.cmd == "resolve": return cmd_resolve(args)
        if args.cmd == "show": return cmd_show(args)
        level = ponytail_level(parse_round(args.round))  # ponytail-level
        if level is None: raise Refused(f"--round must be an integer >= 1, got {args.round!r}")
        print(level); return 0
    except Refused as e:
        return _refuse(str(e))

def _selfcheck_config(critical_checker="c-front", normal_checker="open-2"):
    models = {k: {"profile": FAKE_ARN.format(k), "family": f, "class": c} for k, f, c in (
        ("m-front", "openai", "frontier"), ("c-front", "anthropic", "frontier"), ("open-maker", "zai", "open"),
        ("open-2", "qwen", "open"), ("same-open", "zai", "open"), ("light-1", "anthropic", "light"))}
    return {"version": 1, "models": models,
            "tiers": {"critical": {"maker": "m-front", "checker": critical_checker},
                      "normal": {"maker": "open-maker", "checker": normal_checker},
                      "light": {"maker": "open-maker", "checker": "light-1"}}}

def selfcheck():
    """Real checks against tempfile configs (fake ARNs only; never the real ~/.config)."""
    import tempfile

    fails = 0

    def check(label, cond):
        nonlocal fails
        if not cond: print(f"FAIL: {label}"); fails += 1

    def cli(argv, cfg=None, env=None):
        """main() in-process with a scrubbed env; cfg -> tempfile config. Returns (code, out, err)."""
        saved = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
        for k in ENV_KEYS: os.environ.pop(k, None)
        tmp = ""
        try:
            if cfg is not None:
                fd, tmp = tempfile.mkstemp(prefix="models-selfcheck-", suffix=".json")
                with os.fdopen(fd, "w") as f: json.dump(cfg, f)
                os.environ["SM_MODELS_CONFIG"] = tmp
            elif not (env or {}).get("SM_MODELS_CONFIG"):
                os.environ["SM_MODELS_CONFIG"] = os.path.join(tempfile.mkdtemp(prefix="models-selfcheck-miss-"), "m.json")
            if env:
                os.environ.update(env)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err): code = main(list(argv))
            return code, out.getvalue(), err.getvalue()
        finally:
            for k in ENV_KEYS: os.environ.pop(k, None)
            os.environ.update(saved)
            if tmp: os.remove(tmp)

    good = _selfcheck_config()
    light = _selfcheck_config(critical_checker="light-1")   # critical checker is class light
    same = _selfcheck_config(normal_checker="same-open")    # normal maker+checker both family zai
    cosmetic = _selfcheck_config()                           # same family, but case/whitespace differ
    cosmetic["models"]["open-maker"]["family"] = "OpenAI"
    cosmetic["models"]["open-2"]["family"] = "openai "
    placeholder = _selfcheck_config()
    placeholder["models"]["m-front"]["profile"] = FAKE_ARN.format("REPLACE-m-front")
    missing = os.path.join(tempfile.mkdtemp(prefix="models-selfcheck-miss-"), "models.json")
    A = FAKE_ARN.format
    # (label, argv, cfg, env, want code, want stdout, stderr contains or None)
    cases = [
        ("critical maker resolves from config", ["resolve", "--tier", "critical", "--role", "maker"], good, None, 0, A("m-front"), None),
        ("env beats config", ["resolve", "--role", "maker"], good, {"SM_MAKER_MODEL": "c-front"}, 0, A("c-front"), None),
        ("flag beats env", ["resolve", "--role", "maker", "--model", "m-front"], good, {"SM_MAKER_MODEL": "c-front"}, 0, A("m-front"), None),
        ("critical light checker refused", ["resolve", "--tier", "critical", "--role", "checker"], light, None, 2, "", "frontier"),
        ("override without reason refused", ["resolve", "--tier", "critical", "--role", "checker", "--allow-light-checker"], light, None, 2, "", None),
        ("same family refused even with override", ["resolve", "--tier", "normal", "--role", "maker", "--allow-light-checker", "--reason", "x"], same, None, 2, "", "family"),
        ("same family after case/whitespace normalisation refused", ["resolve", "--tier", "normal", "--role", "maker", "--allow-light-checker", "--reason", "x"], cosmetic, None, 2, "", "family"),
        ("missing config points at the example", ["resolve", "--role", "maker"], None, {"SM_MODELS_CONFIG": missing}, 2, "", "models.example.json"),
        ("placeholder profile refused", ["resolve", "--role", "maker"], placeholder, None, 2, "", "models.example.json"),
        ("show prints the exact disclosure line", ["show", "--tier", "critical", "--round", "1"], good, None, 0,
         "[tier=critical maker=m-front checker=c-front ponytail=full round=1]", None),
    ]
    for label, argv, cfg, env, want_code, want_out, err_has in cases:
        code, out, err = cli(argv, cfg, env)
        check(label, code == want_code and out.strip() == want_out and (err_has is None or err_has in err))
    logdir = tempfile.mkdtemp(prefix="models-selfcheck-log-")
    logpath = os.path.join(logdir, "model-overrides.jsonl")
    code, out, err = cli(["resolve", "--tier", "critical", "--role", "checker",
                          "--allow-light-checker", "--reason", "selfcheck: paired eval"],
                         light, {"SM_MODEL_OVERRIDE_LOG": logpath})
    lines = open(logpath).read().strip().splitlines() if os.path.exists(logpath) else []
    rec = json.loads(lines[0]) if len(lines) == 1 else {}
    check("override logs exactly one JSON line with the fixed keys",
          code == 0 and "warning" in err.lower() and len(lines) == 1
          and list(rec) == ["ts", "tier", "checker", "class", "reason", "maker"]
          and rec["tier"] == "critical" and rec["class"] == "light" and rec["reason"] == "selfcheck: paired eval")
    check("ponytail-level: 1/2 full, 3/7 ultra, 0/-1/x refused",
          [ponytail_level(n) for n in (1, 2, 3, 7)] == ["full", "full", "ultra", "ultra"]
          and ponytail_level(0) is None and ponytail_level(-1) is None and parse_round("x") is None)
    if fails == 0: print("ok")
    return 1 if fails else 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
