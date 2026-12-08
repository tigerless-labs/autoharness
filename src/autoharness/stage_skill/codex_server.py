"""Apply Codex defaults before shared configuration is imported by the MCP server."""
from autoharness.hook.codex_dispatch import configure_environment

if __name__ == "__main__":
    configure_environment()
    from autoharness.stage_skill.server import serve

    serve()
