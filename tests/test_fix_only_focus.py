"""Slice 3a: checker fails only on confirmed necessary defects; supervisor routes only those to must_fix."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(name):
    return (ROOT / "bin" / name).read_text()


def test_checker_prompt_fail_rule():
    text = _read("checker-prompt.md")
    assert "FAIL RULE" in text
    assert "ONLY on a CONFIRMED defect" in text
    assert "## NON-BLOCKING" in text
    for word in ("correctness", "security", "data loss", "regression", "vacuous", "wrong-expectation"):
        assert word in text, word


def test_checker_output_section_lists_non_blocking_before_spec_ambiguities():
    text = _read("checker-prompt.md")
    out = text.split("OUTPUT — write markdown with exactly these sections:")[1]
    assert "## NON-BLOCKING" in out
    assert out.index("## NON-BLOCKING") < out.index("## SPEC AMBIGUITIES")


def test_supervisor_prompt_must_fix_gate():
    text = _read("supervisor-prompt.md")
    assert "must_fix" in text
    assert "only if the checker marked it CONFIRMED" in text


def test_envelope_pass_means_no_confirmed_defects():
    assert "no CONFIRMED defects" in _read("checker-envelope.md")


def test_envelope_findings_are_confirmed_defects_only():
    assert "CONFIRMED defects only" in _read("checker-envelope.md")
    assert "Never place a NON-BLOCKING item in the envelope findings array" in _read("checker-prompt.md")
