import os
from pathlib import Path

from autoharness.hook import codex_dispatch


def test_codex_environment_uses_native_skill_roots_and_safe_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    names = (
        "AUTOHARNESS_RUNTIME", "AUTOHARNESS_GLOBAL_ROOT", "AUTOHARNESS_PROJECT_DIR",
        "AUTOHARNESS_GRADUATION_SUSPENDED", "AUTOHARNESS_CHILD_ISOLATION",
    )
    original = {name: os.environ.get(name) for name in names}
    for name in names:
        monkeypatch.delenv(name, raising=False)
    try:
        codex_dispatch.configure_environment()
        assert os.environ["AUTOHARNESS_RUNTIME"] == "codex"
        assert os.environ["AUTOHARNESS_GLOBAL_ROOT"] == str(tmp_path / ".agents")
        assert os.environ["AUTOHARNESS_PROJECT_DIR"] == ".agents"
        assert os.environ["AUTOHARNESS_GRADUATION_SUSPENDED"] == "1"
        assert os.environ["AUTOHARNESS_CHILD_ISOLATION"] == "1"
    finally:
        for name, value in original.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_codex_environment_preserves_explicit_operator_overrides(monkeypatch):
    monkeypatch.setenv("AUTOHARNESS_GLOBAL_ROOT", "D:/skills")
    monkeypatch.setenv("AUTOHARNESS_RUNTIME", "codex")
    monkeypatch.setenv("AUTOHARNESS_PROJECT_DIR", ".custom-skills")
    monkeypatch.setenv("AUTOHARNESS_GRADUATION_SUSPENDED", "0")
    monkeypatch.setenv("AUTOHARNESS_CHILD_ISOLATION", "0")

    codex_dispatch.configure_environment()

    assert os.environ["AUTOHARNESS_GLOBAL_ROOT"] == "D:/skills"
    assert os.environ["AUTOHARNESS_PROJECT_DIR"] == ".custom-skills"
    assert os.environ["AUTOHARNESS_GRADUATION_SUSPENDED"] == "0"
    assert os.environ["AUTOHARNESS_CHILD_ISOLATION"] == "0"
