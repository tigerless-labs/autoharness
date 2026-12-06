"""Codex hook entry point: set Codex's skill roots before importing shared configuration."""
import os
from pathlib import Path


def configure_environment():
    os.environ.setdefault("AUTOHARNESS_RUNTIME", "codex")
    os.environ.setdefault("AUTOHARNESS_GLOBAL_ROOT", str(Path.home() / ".agents"))
    os.environ.setdefault("AUTOHARNESS_PROJECT_DIR", ".agents")
    os.environ.setdefault("AUTOHARNESS_GRADUATION_SUSPENDED", "1")
    os.environ.setdefault("AUTOHARNESS_CHILD_ISOLATION", "1")


def main():
    configure_environment()
    from autoharness.hook.dispatch import main as dispatch_main
    return dispatch_main()


if __name__ == "__main__":
    raise SystemExit(main())
