"""Tier-resolver tests for bin/models.py -- hermetic: never reads the real ~/.config file."""
import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODELS_PY = ROOT / "bin" / "models.py"
EXAMPLE = ROOT / "bin" / "models.example.json"

_spec = importlib.util.spec_from_file_location("models", MODELS_PY)
models = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(models)

# fake ARNs only -- no real account id anywhere in this repo's own files
ARN = "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/test-{}"


def make_config(**over):
    """Good config; overrides like critical_checker='light-1' patch one tier slot."""
    cfg = {
        "version": 1,
        "models": {
            "m-front": {"profile": ARN.format("m-front"), "family": "openai", "class": "frontier"},
            "c-front": {"profile": ARN.format("c-front"), "family": "anthropic", "class": "frontier"},
            "open-1": {"profile": ARN.format("open-1"), "family": "zai", "class": "open"},
            "open-2": {"profile": ARN.format("open-2"), "family": "qwen", "class": "open"},
            "open-3": {"profile": ARN.format("open-3"), "family": "zai", "class": "open"},
            "light-1": {"profile": ARN.format("light-1"), "family": "anthropic", "class": "light"},
        },
        "tiers": {
            "critical": {"maker": "m-front", "checker": "c-front"},
            "normal": {"maker": "open-1", "checker": "open-2"},
            "light": {"maker": "open-1", "checker": "light-1"},
        },
    }
    for name, value in over.items():
        tier, _, role = name.rpartition("_")
        cfg["tiers"][tier][role] = value
    return cfg


def use_config(monkeypatch, tmp_path, cfg=None, path=None):
    """Delenv the override vars first, then point SM_MODELS_CONFIG at a config file."""
    for var in ("SM_MAKER_MODEL", "SM_CHECKER_MODEL", "SM_MODEL_OVERRIDE_LOG"):
        monkeypatch.delenv(var, raising=False)
    if path is None:
        path = tmp_path / "models.json"
        path.write_text(json.dumps(cfg or make_config()), encoding="utf-8")
    monkeypatch.setenv("SM_MODELS_CONFIG", str(path))
    return path


def cli(*args):
    return subprocess.run([sys.executable, str(MODELS_PY), *args], capture_output=True, text=True)


# ------------------------------------------------------------ resolution

def test_resolve_from_config(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path)
    r = cli("resolve", "--tier", "critical", "--role", "maker")
    assert (r.returncode, r.stdout.strip()) == (0, ARN.format("m-front"))
    r = cli("resolve", "--tier", "critical", "--role", "checker")
    assert (r.returncode, r.stdout.strip()) == (0, ARN.format("c-front"))


def test_default_tier_is_normal(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path)
    r = cli("resolve", "--role", "maker")
    # argparse's --tier default is None, so open-1 (the normal maker) proves the
    # default holds inside the resolver, not only in argparse
    assert (r.returncode, r.stdout.strip()) == (0, ARN.format("open-1"))
    assert models.DEFAULT_TIER == "normal"


def test_env_beats_config_and_flag_beats_env(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path)
    monkeypatch.setenv("SM_CHECKER_MODEL", "raw-checker-x")
    r = cli("resolve", "--role", "checker")
    assert (r.returncode, r.stdout.strip()) == (0, "raw-checker-x")
    monkeypatch.setenv("SM_MAKER_MODEL", "light-1")  # a config KEY also wins over the tier entry
    r = cli("resolve", "--role", "maker")
    assert (r.returncode, r.stdout.strip()) == (0, ARN.format("light-1"))
    r = cli("resolve", "--role", "maker", "--model", "c-front")
    assert (r.returncode, r.stdout.strip()) == (0, ARN.format("c-front"))


# ------------------------------------------------------------ rules (R1/R2)

@pytest.mark.parametrize("bad_checker", ["open-1", "light-1"])
def test_critical_non_frontier_checker_refused(monkeypatch, tmp_path, bad_checker):
    use_config(monkeypatch, tmp_path, make_config(critical_checker=bad_checker))
    r = cli("resolve", "--tier", "critical", "--role", "checker")
    assert r.returncode == 2 and r.stdout == ""
    assert len(r.stderr.strip().splitlines()) == 1 and "frontier" in r.stderr


def test_critical_override_allowed_logged_and_warned(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path, make_config(critical_checker="light-1"))
    log = tmp_path / "logdir" / "model-overrides.jsonl"
    monkeypatch.setenv("SM_MODEL_OVERRIDE_LOG", str(log))
    r = cli("resolve", "--tier", "critical", "--role", "checker",
            "--allow-light-checker", "--reason", "paired eval, human approved")
    assert r.returncode == 0
    assert "warning" in r.stderr.lower()
    lines = log.read_text().strip().splitlines()
    assert len(lines) == 1  # exactly one JSON line
    rec = json.loads(lines[0])
    assert list(rec) == ["ts", "tier", "checker", "class", "reason", "maker"]
    assert (rec["tier"], rec["checker"], rec["class"], rec["reason"]) == \
        ("critical", ARN.format("light-1"), "light", "paired eval, human approved")
    assert rec["maker"] == ARN.format("m-front")


def test_allow_light_checker_without_reason_refused(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path, make_config(critical_checker="light-1"))
    log = tmp_path / "model-overrides.jsonl"
    monkeypatch.setenv("SM_MODEL_OVERRIDE_LOG", str(log))
    r = cli("resolve", "--tier", "critical", "--role", "checker", "--allow-light-checker")
    assert r.returncode == 2 and not log.exists()


def test_allow_light_checker_writes_nothing_on_normal_tier(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path)
    log = tmp_path / "model-overrides.jsonl"
    monkeypatch.setenv("SM_MODEL_OVERRIDE_LOG", str(log))
    r = cli("resolve", "--tier", "normal", "--role", "maker",
            "--allow-light-checker", "--reason", "spurious")
    assert r.returncode == 0 and not log.exists()


def test_same_family_refused_even_with_override(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path, make_config(normal_checker="open-3"))  # both zai
    r = cli("resolve", "--tier", "normal", "--role", "maker",
            "--allow-light-checker", "--reason", "please?")
    assert r.returncode == 2 and "family" in r.stderr
    r = cli("resolve", "--tier", "normal", "--role", "maker")
    assert r.returncode == 2  # R1 has no override at all


def test_same_family_after_normalisation_refused(monkeypatch, tmp_path):
    # "OpenAI" vs "openai " are one family once normalised; R1 must refuse it
    cfg = make_config()
    cfg["models"]["open-1"]["family"] = "OpenAI"
    cfg["models"]["open-2"]["family"] = "openai "
    use_config(monkeypatch, tmp_path, cfg)
    r = cli("resolve", "--tier", "normal", "--role", "maker",
            "--allow-light-checker", "--reason", "x")
    assert r.returncode == 2 and "family" in r.stderr


# ------------------------------------------------------------ config hygiene

def test_example_file_is_refused_as_placeholder(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path, path=EXAMPLE)
    r = cli("resolve", "--tier", "critical", "--role", "maker")
    assert r.returncode == 2 and "models.example.json" in r.stderr


def test_missing_config_points_at_example(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path, path=tmp_path / "nope.json")
    r = cli("resolve", "--role", "maker")
    assert r.returncode == 2 and "models.example.json" in r.stderr


# ------------------------------------------------------------ ponytail level + show

@pytest.mark.parametrize("round_,level", [(1, "full"), (2, "full"), (3, "ultra"), (7, "ultra")])
def test_ponytail_level_rounds(monkeypatch, tmp_path, round_, level):
    use_config(monkeypatch, tmp_path)
    assert models.ponytail_level(round_) == level
    assert models.PONYTAIL_FULL_MAX_ROUND == 2  # the only home of the rule
    r = cli("ponytail-level", "--round", str(round_))
    assert (r.returncode, r.stdout.strip()) == (0, level)


@pytest.mark.parametrize("bad", ["0", "x", "-1"])
def test_ponytail_level_refused(monkeypatch, tmp_path, bad):
    use_config(monkeypatch, tmp_path)
    r = cli("ponytail-level", "--round", bad)
    assert r.returncode == 2


def test_show_disclosure_line(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path)
    r = cli("show", "--tier", "critical", "--round", "2")
    assert (r.returncode, r.stdout.strip()) == \
        (0, "[tier=critical maker=m-front checker=c-front ponytail=full round=2]")
    r = cli("show", "--tier", "critical", "--round", "3")
    assert r.returncode == 0 and "ponytail=ultra" in r.stdout
    # a raw id that matches nothing in the config prints as the raw value
    r = cli("show", "--tier", "normal", "--round", "1", "--checker-model", "raw-checker-x")
    assert r.returncode == 0 and "checker=raw-checker-x" in r.stdout


# ------------------------------------------------------------ selfcheck + guard

def test_selfcheck_exits_zero(monkeypatch, tmp_path):
    use_config(monkeypatch, tmp_path)
    r = cli("--selfcheck")
    assert r.returncode == 0 and "ok" in r.stdout


def test_guard_no_real_aws_ids_in_bin_or_skills():
    """No real AWS account id or inference-profile id in bin/ or skills/.

    bin/models.example.json is the one blessed placeholder file; all-zero account
    ids and REPLACE-/ACCOUNT_ID/selfcheck- profile ids count as fakes, not reals.
    """
    offenders = []
    for sub in ("bin", "skills"):
        for p in sorted((ROOT / sub).rglob("*")):
            rel = str(p.relative_to(ROOT))
            if not p.is_file() or rel == "bin/models.example.json":
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (ValueError, OSError):
                continue  # scan text files only
            for m in re.finditer(r"(?<!\d)\d{12}(?!\d)", text):
                if m.group(0) != "000000000000":
                    offenders.append(f"{rel}: 12-digit account number {m.group(0)}")
            for m in re.finditer(r"application-inference-profile/([A-Za-z0-9._-]+)", text):
                pid = m.group(1)
                if not pid.startswith(("REPLACE", "ACCOUNT_ID", "selfcheck-")):
                    offenders.append(f"{rel}: real-looking profile id {pid}")
    assert not offenders, offenders
