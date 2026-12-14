"""Docs must describe the tier model config, bin/models.py and the removed hard-coded defaults."""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
ARCH = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")


def test_readme_documents_the_tier_model_config():
    for needle in ("`SM_MODELS_CONFIG`", "`SM_MAKER_MODEL`", "`SM_MODEL_OVERRIDE_LOG`",
                   "bin/models.py", "Model tiers", "--allow-light-checker"):
        assert needle in README, needle


def test_readme_has_no_hardcoded_checker_or_maker_defaults():
    assert "global.zai.glm-5.3" not in README
    assert "gpt-5.6-terra" not in README.lower()
    assert not [l for l in README.splitlines() if "SM_CHECKER_MODEL" in l and "global.openai" in l]


def test_architecture_names_the_tier_resolver():
    assert "gpt-terra" not in ARCH.lower() and "gpt-5.6-terra" not in ARCH.lower()
    assert "models.py" in ARCH
