#!/usr/bin/env python3
# ponytail: one stdlib-only resolver, fail closed everywhere -- a refused run beats a silently wrong model.
"""models.py -- tier-aware maker/checker/planner/reason model resolution for secondmate.

Config: SM_MODELS_CONFIG (default ~/.config/secondmate/models.json; copy bin/models.example.json and fill
in its REPLACE- placeholders). "models" maps KEYs to {"profile", "family", "class"}; "tiers" maps
critical/normal/light to a maker/checker KEY pair; optional "planners" and "reason" map slot labels to
KEYs or profile ARNs. Per role: --model flag > SM_*_MODEL env > the config tier entry; a value is a
config KEY, a profile ARN, or a raw id.
Fail closed, exit 2 + one-line stderr reason:
  R1  maker and checker must differ in family (unknown==unknown too); NO override
  R2  tier critical needs a frontier-class checker, unless BOTH --allow-light-checker and --reason are
      given (then: stderr warning + one JSON line appended to $SM_MODEL_OVERRIDE_LOG, default
      ${SM_LOOP_STATE:-.secondmate}/model-overrides.jsonl)
Exit codes: 0 ok, 2 refused (usage/config/rule), 1 only from --selfcheck failures.
"""
import argparse, contextlib, io, json, os, sys
sys.dont_write_bytecode = True
from datetime import datetime, timezone

PONYTAIL_FULL_MAX_ROUND = 2  # rounds <= this run ponytail "full" -- the ONLY place this rule lives
CLASSES = ("frontier", "open", "light")
TIERS = ("critical", "normal", "light")
DEFAULT_TIER = "normal"
PLACEHOLDER_MARKS = ("REPLACE", "ACCOUNT_ID", "<")  # unfilled example values are refused, never resolved
ROLE_ENV = {"maker": "SM_MAKER_MODEL", "checker": "SM_CHECKER_MODEL"}
ENV_KEYS = (
    "SM_MODELS_CONFIG",
    "SM_MAKER_MODEL",
    "SM_CHECKER_MODEL",
    "SM_MODEL_OVERRIDE_LOG",
    "SM_LOOP_STATE",
)
FAKE_ARN = "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/selfcheck-{}"

DEFAULT_PLANNER_MODELS = {
    "deepseek-r1": "us.deepseek.r1-v1:0",
    "qwen3-80b": "qwen.qwen3-next-80b-a3b",
    "qwen3-coder": "qwen.qwen3-coder-next",
    "kimi-k3": "global.moonshotai.kimi-k3",
    "mistral-large3": "mistral.mistral-large-3-675b-instruct",
    "glm5": "zai.glm-5",
    # Plan-of-3 orthogonal lens slots
    "minimalist": "qwen.qwen3-coder-next",
    "adversarial": "mistral.mistral-large-3-675b-instruct",
    "boundary": "qwen.qwen3-next-80b-a3b",
}

DEFAULT_REASON_MODELS = {
    "r1": "us.deepseek.r1-v1:0",
    "gpt": "global.openai.gpt-5.6-terra",
    "sonnet": "us.anthropic.claude-sonnet-5",
    "judge": "us.deepseek.r1-v1:0",
}

SLOT_KEY_ALIASES = {
    "deepseek-r1": ("deepseek-r1", "r1"),
    "qwen3-80b": ("qwen3-80b", "qwen3-next-80b"),
    "qwen3-coder": ("qwen3-coder", "qwen3-coder-next"),
    "kimi-k3": ("kimi-k3", "kimi"),
    "mistral-large3": ("mistral-large3", "mistral-large-3"),
    "glm5": ("glm5", "glm-5", "glm-5.3"),
    "minimalist": ("minimalist", "qwen3-coder", "qwen3-coder-next"),
    "adversarial": ("adversarial", "mistral-large3", "mistral-large-3"),
    "boundary": ("boundary", "qwen3-80b", "qwen3-next-80b"),
    "r1": ("r1", "deepseek-r1"),
    "gpt": ("gpt", "gpt-6.1-sol", "gpt-5.6-terra"),
    "sonnet": ("sonnet", "sonnet-5.5", "sonnet-5"),
    "judge": ("judge", "r1", "deepseek-r1"),
}

_FAMILY_HINTS = (
    ("anthropic", ("anthropic", "claude", "sonnet", "opus", "haiku")),
    ("openai", ("openai", "gpt-", ".gpt", "/gpt", "o1-", "o3-", "o4-")),
    ("google", ("google", "gemini")),
    ("deepseek", ("deepseek",)),
    ("qwen", ("qwen",)),
    ("mistral", ("mistral", "codestral")),
    ("kimi", ("moonshot", "kimi")),
    ("zai", ("zai", "glm", "zhipu")),
)


class Refused(Exception):
    """Any fail-closed refusal: bad usage/config or a rule violation (exit 2)."""


def infer_family(raw_value):
    """Infer canonical vendor family from well-known model identifiers; 'unknown' otherwise."""
    if not isinstance(raw_value, str):
        return "unknown"
    low = raw_value.strip().casefold()
    if not low or low.startswith("arn:aws:bedrock:") and "/selfcheck-" in low:
        return "unknown"
    for fam, needles in _FAMILY_HINTS:
        if any(n in low for n in needles):
            return fam
    return "unknown"


def infer_class(raw_value):
    """Infer capability class only for unmistakable frontier identifiers; 'unknown' otherwise."""
    if not isinstance(raw_value, str):
        return "unknown"
    low = raw_value.strip().casefold()
    if any(tok in low for tok in ("opus", "sonnet", "gpt-5", "gpt-6", "gemini-2.5-pro", "gemini-3")):
        return "frontier"
    if "haiku" in low or "flash-lite" in low:
        return "light"
    return "unknown"


def config_path():
    return os.environ.get("SM_MODELS_CONFIG") or os.path.expanduser("~/.config/secondmate/models.json")


def load_config(path=None):
    path = path or config_path()
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        raise Refused(f"no models config at {path}; create one from bin/models.example.json")
    except OSError as e:
        raise Refused(f"cannot read models config {path}: {e}")
    except json.JSONDecodeError as e:
        raise Refused(f"models config {path} is not valid JSON: {e}")
    validate_config(cfg, path)
    return cfg


def _validate_slot_map(cfg, section_name, path):
    sec = cfg.get(section_name)
    if sec is None:
        return
    if not isinstance(sec, dict):
        raise Refused(f"{path}: '{section_name}' must be an object mapping slot names to model KEYs or ARNs")
    for slot, target in sec.items():
        if not isinstance(slot, str) or not slot.strip():
            raise Refused(f"{path}: '{section_name}' keys must be non-empty strings")
        if not isinstance(target, str) or not target.strip():
            raise Refused(f"{path}: {section_name}.{slot} must be a non-empty string")
        if any(mark in target for mark in PLACEHOLDER_MARKS):
            raise Refused(f"{path}: {section_name}.{slot} is a placeholder; fill it in from bin/models.example.json")


def validate_config(cfg, path):
    if not isinstance(cfg, dict) or not isinstance(cfg.get("models"), dict):
        raise Refused(f"{path}: 'models' must be an object of model entries")
    models = cfg["models"]
    for key, entry in models.items():
        if not isinstance(entry, dict):
            raise Refused(f"{path}: model '{key}' must be an object")
        for field in ("profile", "family"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise Refused(f"{path}: model '{key}' needs a non-empty string '{field}'")
        if entry.get("class") not in CLASSES:
            raise Refused(f"{path}: model '{key}' class must be one of {', '.join(CLASSES)}")
        if any(mark in entry["profile"] for mark in PLACEHOLDER_MARKS):
            raise Refused(f"{path}: model '{key}' profile is a placeholder; fill it in from bin/models.example.json")
    tiers = cfg.get("tiers")
    if not isinstance(tiers, dict):
        raise Refused(f"{path}: 'tiers' must be an object")
    for tier in TIERS:
        slot = tiers.get(tier)
        if not isinstance(slot, dict):
            raise Refused(f"{path}: tiers.{tier} is missing or not an object")
        for role in ("maker", "checker"):
            if slot.get(role) not in models:
                raise Refused(f"{path}: tiers.{tier}.{role} must name a KEY from 'models'")
    _validate_slot_map(cfg, "planners", path)
    _validate_slot_map(cfg, "reason", path)


def lookup_model(cfg, value):
    """A config KEY, a configured profile ARN, or a raw model id -> resolved entry.
    Family is normalised here, once, so R1 compares like with like."""
    if any(mark in str(value) for mark in PLACEHOLDER_MARKS):
        raise Refused(f"model value {value!r} contains an unfilled placeholder; see bin/models.example.json")
    models = (cfg or {}).get("models", {})
    if value in models:
        entry = models[value]
        return {"key": value, **entry, "family": entry["family"].strip().casefold()}
    for _key, entry in models.items():
        if entry["profile"] == value:
            return {"key": None, **entry, "family": entry["family"].strip().casefold()}
    return {
        "key": None,
        "profile": value,
        "family": infer_family(value),
        "class": infer_class(value),
    }


def resolve_role(cfg, tier, role, explicit):
    """Per role: explicit flag value > SM_*_MODEL env > the config tier entry."""
    for value in (explicit, os.environ.get(ROLE_ENV[role])):
        if value:
            return lookup_model(cfg, value)
    return lookup_model(cfg, cfg["tiers"][tier][role])


def check_rules(tier, maker, checker, allow_light, reason):
    """R1 (family diversity, no override) and R2 (critical needs a frontier checker)."""
    if allow_light and not reason:
        raise Refused("--allow-light-checker requires a non-empty --reason")
    if maker["family"] == checker["family"]:
        raise Refused(f"maker and checker are the same family ({maker['family']}); R1 has no override")
    if tier == "critical" and checker["class"] != "frontier":
        if not allow_light:
            raise Refused(
                f"tier critical needs a frontier-class checker, got {checker['class']!r}; "
                "override with --allow-light-checker --reason"
            )
        log_override(tier, maker, checker, reason)
        print(f"warning: critical checker override class={checker['class']} reason={reason}", file=sys.stderr)


def override_log_path():
    return os.environ.get("SM_MODEL_OVERRIDE_LOG") or os.path.join(
        os.environ.get("SM_LOOP_STATE") or ".secondmate", "model-overrides.jsonl"
    )


def log_override(tier, maker, checker, reason):
    path = override_log_path()
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    line = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tier": tier,
        "checker": checker["profile"],
        "class": checker["class"],
        "reason": reason,
        "maker": maker["profile"],
    }
    # ponytail: plain append, no cross-process lock -- one CLI invocation owns one round's log line
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def ponytail_level(round_):
    """Loop round -> 'full' (1..PONYTAIL_FULL_MAX_ROUND) or 'ultra' (above it); None if out of range."""
    if isinstance(round_, bool) or not isinstance(round_, int) or round_ < 1:
        return None
    return "full" if round_ <= PONYTAIL_FULL_MAX_ROUND else "ultra"


def parse_round(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _refuse(msg):
    print(f"models: {msg}", file=sys.stderr)
    return 2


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


def _load_optional_config_for_slot():
    """Load SM_MODELS_CONFIG strictly when set non-empty; load default ~/.config/secondmate/models.json
    if it exists when SM_MODELS_CONFIG is unset; return None when SM_MODELS_CONFIG=='' (hermetic mode)
    or default config file is absent."""
    env_val = os.environ.get("SM_MODELS_CONFIG")
    if env_val is not None:
        if env_val == "":
            return None
        return load_config(env_val)
    default_p = os.path.expanduser("~/.config/secondmate/models.json")
    if os.path.exists(default_p):
        return load_config(default_p)
    return None


def resolve_slot(kind, slot, default_id=None, cfg=None):
    """Resolve a planner or reason slot to a profile ARN (when configured in models.json) or default model ID."""
    if kind not in ("planner", "reason"):
        raise Refused(f"invalid --kind {kind!r}; expected planner or reason")
    if not isinstance(slot, str) or not slot.strip():
        raise Refused("--slot must be a non-empty string")
    slot = slot.strip()
    if any(mark in slot for mark in PLACEHOLDER_MARKS):
        raise Refused(f"--slot {slot!r} contains an unfilled placeholder")
    if default_id is not None and any(mark in str(default_id) for mark in PLACEHOLDER_MARKS):
        raise Refused(f"--default-id {default_id!r} contains an unfilled placeholder")

    loaded_cfg = cfg if cfg is not None else _load_optional_config_for_slot()
    if loaded_cfg is not None:
        sec_name = "planners" if kind == "planner" else "reason"
        sec = loaded_cfg.get(sec_name) or {}
        if slot in sec:
            return lookup_model(loaded_cfg, sec[slot])["profile"]
        for cand in SLOT_KEY_ALIASES.get(slot, (slot,)):
            if cand in loaded_cfg["models"]:
                return loaded_cfg["models"][cand]["profile"]
        if kind == "reason" and slot == "judge":
            crit_checker = loaded_cfg.get("tiers", {}).get("critical", {}).get("checker")
            if crit_checker and crit_checker in loaded_cfg["models"]:
                return loaded_cfg["models"][crit_checker]["profile"]
        if default_id:
            return lookup_model(loaded_cfg, default_id)["profile"]

    defaults = DEFAULT_PLANNER_MODELS if kind == "planner" else DEFAULT_REASON_MODELS
    if slot in defaults:
        return defaults[slot]
    if default_id:
        return default_id
    if kind == "reason":
        return slot
    raise Refused(f"unknown planner slot {slot!r} and no --default-id provided")


def cmd_resolve(args):
    try:
        tier = args.tier or DEFAULT_TIER  # the tier default lives here, not in argparse
        maker, checker = resolve_pair(
            load_config(), tier, *split_explicit(args), args.allow_light_checker, args.reason
        )
    except Refused as e:
        return _refuse(str(e))
    print((maker if args.role == "maker" else checker)["profile"])
    return 0


def cmd_resolve_slot(args):
    try:
        resolved = resolve_slot(args.kind, args.slot, default_id=args.default_id)
    except Refused as e:
        return _refuse(str(e))
    print(resolved)
    return 0


def cmd_check_fallback(args):
    tier = args.tier or DEFAULT_TIER
    try:
        fb_raw = (args.fallback_model or "").strip()
        if not fb_raw:
            raise Refused("--fallback-model must be a non-empty model KEY, ARN, or id")
        cfg = _load_optional_config_for_slot()
        if cfg is not None:
            maker, checker = resolve_pair(
                cfg,
                tier,
                args.maker_model,
                fb_raw,
                allow_light=args.allow_light_checker,
                reason=args.reason,
            )
        else:
            maker_raw = (args.maker_model or os.environ.get("SM_MAKER_MODEL") or "").strip()
            if not maker_raw:
                raise Refused("no models config loaded and no --maker-model/SM_MAKER_MODEL supplied")
            maker = lookup_model(None, maker_raw)
            checker = lookup_model(None, fb_raw)
            check_rules(tier, maker, checker, args.allow_light_checker, args.reason)
        if maker["family"] == "unknown" or checker["family"] == "unknown":
            raise Refused(
                f"cannot verify R1 family diversity when family is unknown "
                f"(maker={maker['family']!r}, checker={checker['family']!r})"
            )
    except Refused as e:
        msg = str(e)
        if "same family" in msg or "unknown" in msg:
            print(f"SM_STUCK_NEED_HUMAN:provider-cutoff-r1-conflict ({msg})", file=sys.stderr)
            return 2
        return _refuse(msg)
    print(checker["profile"])
    return 0


def cmd_show(args):
    round_ = parse_round(args.round)
    try:
        if ponytail_level(round_) is None:
            raise Refused(f"--round must be an integer >= 1, got {args.round!r}")
        maker, checker = resolve_pair(load_config(), args.tier, args.maker_model, args.checker_model)
    except Refused as e:
        return _refuse(str(e))
    # config KEYs in the disclosure line when the value resolved from a KEY, else the raw value
    print(
        f"[tier={args.tier} maker={maker['key'] or maker['profile']} "
        f"checker={checker['key'] or checker['profile']} ponytail={ponytail_level(round_)} round={round_}]"
    )
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="models.py", description=__doc__.splitlines()[0])
    parser.add_argument("--selfcheck", action="store_true", help="run built-in checks (exit 0 ok / 1 fail)")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("resolve", help="print the resolved profile or model id for one role")
    p.add_argument("--tier", choices=TIERS, help=f"tier to resolve from (default: {DEFAULT_TIER})")
    p.add_argument("--role", choices=("maker", "checker"), required=True)
    p.add_argument("--model", help="explicit model for --role: a config KEY, profile ARN, or raw id")
    p.add_argument("--maker-model", help="explicit model for the maker role, regardless of --role")
    p.add_argument(
        "--allow-light-checker",
        action="store_true",
        help="critical tier only: allow a non-frontier checker (requires --reason)",
    )
    p.add_argument("--reason", help="why the critical-checker override is safe (required with --allow-light-checker)")

    p = sub.add_parser("resolve-slot", help="resolve a planner or reason slot to a profile ARN or default model id")
    p.add_argument("--kind", choices=("planner", "reason"), required=True)
    p.add_argument("--slot", required=True, help="planner label, reason alias, or raw reason model id")
    p.add_argument("--default-id", help="fallback raw model id when slot is not mapped in config")

    p = sub.add_parser(
        "check-fallback",
        help="verify a fallback checker preserves R1 (maker.family != checker.family) and R2 (critical -> frontier)",
    )
    p.add_argument("--tier", choices=TIERS, help=f"tier to check against (default: {DEFAULT_TIER})")
    p.add_argument("--maker-model", help="maker model KEY, ARN, or raw id (e.g. claude)")
    p.add_argument("--fallback-model", required=True, help="candidate fallback checker KEY, ARN, or raw id")
    p.add_argument("--allow-light-checker", action="store_true")
    p.add_argument("--reason")

    p = sub.add_parser("show", help="print the one-line disclosure tag for a round")
    p.add_argument("--tier", choices=TIERS, required=True)
    p.add_argument("--round", required=True, help="loop round number (integer >= 1)")
    p.add_argument("--maker-model")
    p.add_argument("--checker-model")

    p = sub.add_parser("ponytail-level", help="print the ponytail level for a loop round")
    p.add_argument("--round", required=True, help="loop round number (integer >= 1)")
    return parser


def main(argv):
    args = build_parser().parse_args(argv)
    if args.selfcheck:
        return selfcheck()
    if args.cmd is None:
        build_parser().print_usage(sys.stderr)
        return _refuse(
            "choose a subcommand (resolve, resolve-slot, check-fallback, show, ponytail-level) or pass --selfcheck"
        )
    try:
        if args.cmd == "resolve":
            return cmd_resolve(args)
        if args.cmd == "resolve-slot":
            return cmd_resolve_slot(args)
        if args.cmd == "check-fallback":
            return cmd_check_fallback(args)
        if args.cmd == "show":
            return cmd_show(args)
        level = ponytail_level(parse_round(args.round))  # ponytail-level
        if level is None:
            raise Refused(f"--round must be an integer >= 1, got {args.round!r}")
        print(level)
        return 0
    except Refused as e:
        return _refuse(str(e))


def _selfcheck_config(critical_checker="c-front", normal_checker="open-2"):
    models = {
        k: {"profile": FAKE_ARN.format(k), "family": f, "class": c}
        for k, f, c in (
            ("m-front", "openai", "frontier"),
            ("c-front", "anthropic", "frontier"),
            ("open-maker", "zai", "open"),
            ("open-2", "qwen", "open"),
            ("same-open", "zai", "open"),
            ("light-1", "anthropic", "light"),
        )
    }
    return {
        "version": 1,
        "models": models,
        "tiers": {
            "critical": {"maker": "m-front", "checker": critical_checker},
            "normal": {"maker": "open-maker", "checker": normal_checker},
            "light": {"maker": "open-maker", "checker": "light-1"},
        },
    }


def selfcheck():
    """Real checks against tempfile configs (fake ARNs only; never the real ~/.config)."""
    import tempfile

    fails = 0

    def check(label, cond):
        nonlocal fails
        if not cond:
            print(f"FAIL: {label}")
            fails += 1

    def cli(argv, cfg=None, env=None):
        """main() in-process with a scrubbed env; cfg -> tempfile config. Returns (code, out, err)."""
        saved = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        tmp = ""
        try:
            if cfg is not None:
                fd, tmp = tempfile.mkstemp(prefix="models-selfcheck-", suffix=".json")
                with os.fdopen(fd, "w") as f:
                    json.dump(cfg, f)
                os.environ["SM_MODELS_CONFIG"] = tmp
            elif env is None or "SM_MODELS_CONFIG" not in env:
                os.environ["SM_MODELS_CONFIG"] = os.path.join(
                    tempfile.mkdtemp(prefix="models-selfcheck-miss-"), "m.json"
                )
            if env:
                os.environ.update(env)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(list(argv))
            return code, out.getvalue(), err.getvalue()
        finally:
            for k in ENV_KEYS:
                os.environ.pop(k, None)
            os.environ.update(saved)
            if tmp:
                os.remove(tmp)

    good = _selfcheck_config()
    with_slots = _selfcheck_config()
    with_slots["planners"] = {"deepseek-r1": FAKE_ARN.format("plan-r1"), "qwen3-coder": "open-2"}
    with_slots["reason"] = {"r1": FAKE_ARN.format("reason-r1"), "gpt": "m-front"}
    light = _selfcheck_config(critical_checker="light-1")  # critical checker is class light
    same = _selfcheck_config(normal_checker="same-open")  # normal maker+checker both family zai
    cosmetic = _selfcheck_config()  # same family, but case/whitespace differ
    cosmetic["models"]["open-maker"]["family"] = "OpenAI"
    cosmetic["models"]["open-2"]["family"] = "openai "
    placeholder = _selfcheck_config()
    placeholder["models"]["m-front"]["profile"] = FAKE_ARN.format("REPLACE-m-front")
    missing = os.path.join(tempfile.mkdtemp(prefix="models-selfcheck-miss-"), "models.json")
    A = FAKE_ARN.format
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
        (
            "show prints the exact disclosure line",
            ["show", "--tier", "critical", "--round", "1"],
            good,
            None,
            0,
            "[tier=critical maker=m-front checker=c-front ponytail=full round=1]",
            None,
        ),
        # v2: resolve-slot + check-fallback R1/R2 enforcement
        ("resolve-slot planner ARN from planners map", ["resolve-slot", "--kind", "planner", "--slot", "deepseek-r1"], with_slots, None, 0, A("plan-r1"), None),
        ("resolve-slot planner KEY reference", ["resolve-slot", "--kind", "planner", "--slot", "qwen3-coder"], with_slots, None, 0, A("open-2"), None),
        ("resolve-slot reason alias KEY reference", ["resolve-slot", "--kind", "reason", "--slot", "gpt"], with_slots, None, 0, A("m-front"), None),
        ("resolve-slot hermetic default when SM_MODELS_CONFIG empty", ["resolve-slot", "--kind", "planner", "--slot", "deepseek-r1"], None, {"SM_MODELS_CONFIG": ""}, 0, "us.deepseek.r1-v1:0", None),
        ("resolve-slot custom raw reason id passthrough", ["resolve-slot", "--kind", "reason", "--slot", "custom.reason.v1"], None, {"SM_MODELS_CONFIG": ""}, 0, "custom.reason.v1", None),
        (
            "check-fallback blocks Claude maker + Claude fallback checker (R1)",
            ["check-fallback", "--tier", "normal", "--maker-model", "claude-sonnet-4-6", "--fallback-model", "claude-opus-4-6"],
            good,
            None,
            2,
            "",
            "SM_STUCK_NEED_HUMAN:provider-cutoff-r1-conflict",
        ),
        (
            "check-fallback allows Claude maker + Gemini fallback checker",
            ["check-fallback", "--tier", "critical", "--maker-model", "c-front", "--fallback-model", "gemini-2.5-pro"],
            good,
            None,
            0,
            "gemini-2.5-pro",
            None,
        ),
    ]
    for label, argv, cfg, env, want_code, want_out, err_has in cases:
        code, out, err = cli(argv, cfg, env)
        check(label, code == want_code and out.strip() == want_out and (err_has is None or err_has in err))
    logdir = tempfile.mkdtemp(prefix="models-selfcheck-log-")
    logpath = os.path.join(logdir, "model-overrides.jsonl")
    code, out, err = cli(
        ["resolve", "--tier", "critical", "--role", "checker", "--allow-light-checker", "--reason", "selfcheck: paired eval"],
        light,
        {"SM_MODEL_OVERRIDE_LOG": logpath},
    )
    lines = open(logpath).read().strip().splitlines() if os.path.exists(logpath) else []
    rec = json.loads(lines[0]) if len(lines) == 1 else {}
    check(
        "override logs exactly one JSON line with the fixed keys",
        code == 0
        and "warning" in err.lower()
        and len(lines) == 1
        and list(rec) == ["ts", "tier", "checker", "class", "reason", "maker"]
        and rec["tier"] == "critical"
        and rec["class"] == "light"
        and rec["reason"] == "selfcheck: paired eval",
    )
    check(
        "ponytail-level: 1/2 full, 3/7 ultra, 0/-1/x refused",
        [ponytail_level(n) for n in (1, 2, 3, 7)] == ["full", "full", "ultra", "ultra"]
        and ponytail_level(0) is None
        and ponytail_level(-1) is None
        and parse_round("x") is None,
    )
    if fails == 0:
        print("ok")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
