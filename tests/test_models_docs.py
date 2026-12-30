"""Docs must describe the tier model config, bin/models.py and the removed hard-coded defaults."""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
REFERENCE = (ROOT / "docs" / "REFERENCE.md").read_text(encoding="utf-8")
ARCH = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")


def test_readme_documents_the_tier_model_config():
    assert "docs/REFERENCE.md" in README and "docs/TEAM-SETUP.md" in README
    for needle in ("`SM_MODELS_CONFIG`", "`SM_MAKER_MODEL`", "`SM_MODEL_OVERRIDE_LOG`",
                   "bin/models.py", "Model tiers", "--allow-light-checker"):
        assert needle in REFERENCE, needle


def test_readme_has_no_hardcoded_checker_or_maker_defaults():
    for name, doc in (("README.md", README), ("docs/REFERENCE.md", REFERENCE)):
        assert "global.zai.glm-5.3" not in doc, name
        assert "gpt-5.6-terra" not in doc.lower(), name
        assert not [l for l in doc.splitlines() if "SM_CHECKER_MODEL" in l and "global.openai" in l], name


def test_architecture_names_the_tier_resolver():
    assert "gpt-terra" not in ARCH.lower() and "gpt-5.6-terra" not in ARCH.lower()
    assert "models.py" in ARCH
