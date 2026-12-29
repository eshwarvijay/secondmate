#!/usr/bin/env python3
"""Create and validate the small, versioned record that proves a Secondmate review.

  review-attestation.py create --task ID --jira-key KEY --base-sha SHA --checked-sha SHA \
    --checker-harness HARNESS --checker-provider PROVIDER --checker-model MODEL \
    --round-output N:FILE [--round-output N:FILE ...] \
    [--test CMD ...] [--flow PATH] [--decision PATH] [--out PATH] [--allow-empty-lenses]
  review-attestation.py validate [--strict-lenses] FILE
  review-attestation.py selfcheck

The attestation deliberately stores checker conclusions, not raw model transcripts.  It is small
and safe to commit at audit/reviews/<jira-key>--<task>.json; raw outputs stay local or as CI artifacts.
"""
import argparse, datetime as dt, importlib.util, json, pathlib, re, sys, tempfile

sys.dont_write_bytecode = True

SHA = re.compile(r"^[0-9a-f]{7,64}$")
KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
VALID = {"pass", "fail", "error", "refused"}
FENCED = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)


def _ledger_lock():
    spec = importlib.util.spec_from_file_location("ledger_lock", pathlib.Path(__file__).resolve().with_name("ledger-lock.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _has_location(text):
    if "[NOLOC]" in text:
        return True
    for m in re.finditer(r"[^\s:]+:\d+(?:,\d+)*", text):
        cand = m.group(0)
        if cand.startswith("//") or not any(c.isalpha() for c in cand):
            continue
        return True
    return False


def _valid_owner_decisions_list(od):
    if not isinstance(od, list) or len(od) > 20:
        return False
    for item in od:
        if not isinstance(item, str) or not item.strip() or len(item) > 500 or "```" in item:
            return False
        for ch in item:
            code = ord(ch)
            if code < 0x20 or code == 0x7F or (0x80 <= code <= 0x9F) or ch in ("\u2028", "\u2029") or ("\ud800" <= ch <= "\udfff"):
                return False
        if not _has_location(item):
            return False
    return True


def envelope(path):
    text = pathlib.Path(path).read_text(encoding="utf-8")
    matches = FENCED.findall(text)
    if not matches:
        raise ValueError(f"{path}: no fenced JSON verdict envelope")
    try:
        value = json.loads(matches[-1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: malformed final verdict envelope: {exc.msg}") from exc
    if not isinstance(value, dict) or value.get("verdict") not in VALID:
        raise ValueError(f"{path}: envelope has no valid verdict")
    findings = value.get("findings", [])
    if not isinstance(findings, list) or not all(isinstance(x, str) for x in findings):
        raise ValueError(f"{path}: findings must be a list of strings")
    lenses = value.get("lens_coverage", {})
    if not isinstance(lenses, dict) or not all(isinstance(k, str) and v is True for k, v in lenses.items()):
        raise ValueError(f"{path}: lens_coverage must map lens names to true")
    out = {"verdict": value["verdict"], "findings": findings,
           "diagnostic": value.get("diagnostic", ""), "lens_coverage": lenses}
    if "owner_decisions" in value:
        od = value["owner_decisions"]
        if not _valid_owner_decisions_list(od):
            raise ValueError(f"{path}: owner_decisions must be <=20 single-line located strings (<=500 chars)")
        if od:
            out["owner_decisions"] = od
    return out


def _known_lenses(lenses_dir=None):
    root = pathlib.Path(lenses_dir) if lenses_dir is not None else pathlib.Path(__file__).resolve().with_name("lenses")
    if not root.is_dir():
        return set()
    return {
        p.relative_to(root).with_suffix("").as_posix()
        for p in root.rglob("*.md")
        if p.name != "ROUTER.md"
    }


def validate(value, strict_lenses=False, known_lenses=None):
    errors = []
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    for name in ("task_id", "jira_key"):
        if not isinstance(value.get(name), str) or not value[name]: errors.append(f"{name} is required")
    if isinstance(value.get("jira_key"), str) and not KEY.fullmatch(value["jira_key"]): errors.append("jira_key has invalid format")
    for name in ("base_sha", "checked_sha"):
        if not isinstance(value.get(name), str) or not SHA.fullmatch(value[name]): errors.append(f"{name} must be a git SHA")
    checker = value.get("checker")
    if not isinstance(checker, dict) or not all(isinstance(checker.get(k), str) and checker[k] for k in ("harness", "provider", "model")):
        errors.append("checker.harness, checker.provider, and checker.model are required")
    rounds = value.get("review_rounds")
    if not isinstance(rounds, list) or not rounds: errors.append("review_rounds must be a non-empty list")
    else:
        for expected, row in enumerate(rounds, 1):
            if not isinstance(row, dict) or row.get("number") != expected or row.get("verdict") not in VALID:
                errors.append("review_rounds must be consecutively numbered with valid verdicts"); break
            if not isinstance(row.get("findings"), list): errors.append("every round needs findings"); break
            od = row.get("owner_decisions")
            if od is not None and not _valid_owner_decisions_list(od):
                errors.append("owner_decisions must be <=20 single-line located strings (<=500 chars)"); break
            lc = row.get("lens_coverage")
            if lc is not None and (not isinstance(lc, dict) or not all(isinstance(k, str) and k.strip() and isinstance(v, bool) for k, v in lc.items())):
                errors.append("lens_coverage must map non-empty lens names to booleans"); break
        if rounds[-1].get("verdict") != "pass": errors.append("final review round must pass")
        if strict_lenses:
            last_lc = rounds[-1].get("lens_coverage") if isinstance(rounds[-1], dict) else None
            if not isinstance(last_lc, dict) or not last_lc:
                errors.append("final review round must have non-empty lens_coverage")
            elif not all(isinstance(k, str) and v is True for k, v in last_lc.items()):
                errors.append("final review round lens_coverage values must all be true")
            else:
                known = _known_lenses() if known_lenses is None else set(known_lenses)
                unknown = sorted(k for k in last_lc if k not in known)
                if unknown:
                    errors.append(f"unknown lens name(s) in lens_coverage: {', '.join(unknown)}")
    if value.get("verdict") != "pass": errors.append("attestation verdict must pass")
    if not isinstance(value.get("tests"), list) or not all(isinstance(x, str) for x in value["tests"]): errors.append("tests must be a string list")
    if not isinstance(value.get("reviewed_at"), str): errors.append("reviewed_at is required")
    return errors


def create(args):
    parsed = []
    for item in args.round_output:
        try: number, path = item.split(":", 1); number = int(number)
        except ValueError: raise ValueError(f"invalid --round-output {item!r}; use N:FILE")
        row = envelope(path); row["number"] = number; parsed.append(row)
    parsed.sort(key=lambda r: r["number"])
    attestation = {
        "schema_version": 1, "task_id": args.task, "jira_key": args.jira_key,
        "base_sha": args.base_sha, "checked_sha": args.checked_sha, "verdict": parsed[-1]["verdict"],
        "checker": {"harness": args.checker_harness, "provider": args.checker_provider, "model": args.checker_model},
        "review_rounds": parsed, "tests": args.test,
        "audit": {k: v for k, v in (("flow", args.flow), ("decision", args.decision)) if v},
        "reviewed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    }
    strict = not getattr(args, "allow_empty_lenses", False)
    errors = validate(attestation, strict_lenses=strict)
    if errors: raise ValueError("; ".join(errors))
    out = pathlib.Path(args.out or f"audit/reviews/{args.jira_key.lower()}--{args.task}.json")
    # Same writer lock as audit-log.py (<audit dir>/INDEX.md.lock, bounded wait) + atomic temp/os.replace write.
    ll = _ledger_lock()
    out_dir = out.resolve().parent
    fd = ll.acquire(str((out_dir.parent if out_dir.name == "reviews" else out_dir) / "INDEX.md.lock"))
    try:
        if out.exists() and not args.force: raise ValueError(f"{out} exists (use --force to replace)")
        ll.atomic_write(str(out), json.dumps(attestation, indent=2) + "\n")
    finally:
        ll.release(fd)
    print(out)


def main(argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create")
    for flag in ("task", "jira_key", "base_sha", "checked_sha", "checker_harness", "checker_provider", "checker_model"):
        c.add_argument("--" + flag.replace("_", "-"), required=True)
    c.add_argument("--round-output", action="append", required=True)
    c.add_argument("--test", action="append", default=[]); c.add_argument("--flow"); c.add_argument("--decision")
    c.add_argument("--out"); c.add_argument("--force", action="store_true")
    c.add_argument("--allow-empty-lenses", action="store_true")
    v = sub.add_parser("validate"); v.add_argument("--strict-lenses", action="store_true"); v.add_argument("file")
    sub.add_parser("selfcheck")
    args = parser.parse_args(argv)
    try:
        if args.command == "create": create(args)
        elif args.command == "validate":
            errors = validate(json.loads(pathlib.Path(args.file).read_text(encoding="utf-8")), strict_lenses=args.strict_lenses)
            if errors: raise ValueError("; ".join(errors))
            print("valid")
        else:
            with tempfile.TemporaryDirectory() as d:
                d = pathlib.Path(d); report = d / "round.md"
                report.write_text('report\n```json\n{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"qa/coverage":true}}\n```\n')
                out = d / "audit/reviews/EAD-1--demo.json"
                create(argparse.Namespace(task="demo", jira_key="EAD-1", base_sha="a" * 40, checked_sha="b" * 40, checker_harness="pi", checker_provider="amazon-bedrock", checker_model="model", round_output=["1:" + str(report)], test=["pytest -q"], flow=None, decision=None, out=str(out), force=False))
                loaded = json.loads(out.read_text())
                errors = validate(loaded, strict_lenses=True)
                if errors: raise ValueError("; ".join(errors))
                # empty lens_coverage: rejected by create by default and by validate --strict-lenses, allowed with --allow-empty-lenses / default validate
                empty_rep = d / "empty.md"
                empty_rep.write_text('report\n```json\n{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{}}\n```\n')
                empty_out = d / "audit/reviews/EAD-3--empty.json"
                try:
                    create(argparse.Namespace(task="empty", jira_key="EAD-3", base_sha="a" * 40, checked_sha="b" * 40, checker_harness="pi", checker_provider="p", checker_model="m", round_output=["1:" + str(empty_rep)], test=[], flow=None, decision=None, out=str(empty_out), force=False))
                    raise AssertionError("create accepted empty lens_coverage without --allow-empty-lenses")
                except ValueError as exc:
                    assert "non-empty lens_coverage" in str(exc), exc
                create(argparse.Namespace(task="empty", jira_key="EAD-3", base_sha="a" * 40, checked_sha="b" * 40, checker_harness="pi", checker_provider="p", checker_model="m", round_output=["1:" + str(empty_rep)], test=[], flow=None, decision=None, out=str(empty_out), force=False, allow_empty_lenses=True))
                empty_att = json.loads(empty_out.read_text())
                assert validate(empty_att) == [] and validate(empty_att, strict_lenses=True) != []
                # unknown lens name rejected under strict_lenses
                bad_lens = d / "badlens.md"
                bad_lens.write_text('report\n```json\n{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"happy_path":true}}\n```\n')
                try:
                    create(argparse.Namespace(task="bad", jira_key="EAD-4", base_sha="a" * 40, checked_sha="b" * 40, checker_harness="pi", checker_provider="p", checker_model="m", round_output=["1:" + str(bad_lens)], test=[], flow=None, decision=None, out=str(d / "audit/reviews/EAD-4--bad.json"), force=False))
                    raise AssertionError("create accepted unknown lens name")
                except ValueError as exc:
                    assert "unknown lens name" in str(exc), exc
                # written atomically under audit/INDEX.md.lock: no temp leftovers; a held lock blocks (bounded) and writes nothing
                assert (d / "audit/INDEX.md.lock").exists() and not list(out.parent.glob(".tmp-*")), "lock/temp state wrong"
                import os
                ll = _ledger_lock(); held = ll.acquire(str(d / "audit/INDEX.md.lock")); os.environ["SM_LEDGER_LOCK_TIMEOUT"] = "0.3"
                try:
                    try: create(argparse.Namespace(task="demo2", jira_key="EAD-2", base_sha="a" * 40, checked_sha="b" * 40, checker_harness="pi", checker_provider="p", checker_model="m", round_output=["1:" + str(report)], test=[], flow=None, decision=None, out=str(d / "audit/reviews/EAD-2--demo2.json"), force=False)); raise AssertionError("held lock did not block create")
                    except TimeoutError: pass
                finally:
                    ll.release(held); os.environ.pop("SM_LEDGER_LOCK_TIMEOUT")
                assert not (d / "audit/reviews/EAD-2--demo2.json").exists()
                # owner_decisions preserved when valid and rejected when unlocated or multiline
                od_rep = d / "od.md"
                od_rep.write_text('report\n```json\n{"verdict":"pass","findings":[],"owner_decisions":["src/x.py:9 spec silent on rounding"],"diagnostic":"","lens_coverage":{"qa/coverage":true}}\n```\n')
                od_out = d / "audit/reviews/EAD-5--od.json"
                create(argparse.Namespace(task="od", jira_key="EAD-5", base_sha="a" * 40, checked_sha="b" * 40, checker_harness="pi", checker_provider="p", checker_model="m", round_output=["1:" + str(od_rep)], test=[], flow=None, decision=None, out=str(od_out), force=False))
                od_att = json.loads(od_out.read_text())
                assert od_att["review_rounds"][0]["owner_decisions"] == ["src/x.py:9 spec silent on rounding"]
                assert validate(od_att, strict_lenses=True) == []
                od_att_bad = json.loads(od_out.read_text())
                od_att_bad["review_rounds"][0]["owner_decisions"] = ["unlocated decision"]
                assert validate(od_att_bad, strict_lenses=True) != []
                bad_od_rep = d / "badod.md"
                bad_od_rep.write_text('report\n```json\n{"verdict":"pass","findings":[],"owner_decisions":["unlocated"],"diagnostic":"","lens_coverage":{"qa/coverage":true}}\n```\n')
                try:
                    create(argparse.Namespace(task="badod", jira_key="EAD-6", base_sha="a" * 40, checked_sha="b" * 40, checker_harness="pi", checker_provider="p", checker_model="m", round_output=["1:" + str(bad_od_rep)], test=[], flow=None, decision=None, out=str(d / "audit/reviews/EAD-6--badod.json"), force=False))
                    raise AssertionError("create accepted unlocated owner_decisions")
                except ValueError as exc:
                    assert "owner_decisions" in str(exc), exc
            print("ok")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr); return 2
    return 0

if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
