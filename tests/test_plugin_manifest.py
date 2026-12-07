import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(rel):
    return json.loads((ROOT / rel).read_text())


def test_plugin_json_has_identity():
    m = _load(".claude-plugin/plugin.json")
    assert m["name"] == "autoharness"
    assert m["version"]


def test_hooks_route_all_events_to_dispatch():
    h = _load("hooks/hooks.json")["hooks"]
    assert set(h) == {"SessionStart", "Stop", "PreToolUse", "SessionEnd"}
    for groups in h.values():
        for group in groups:
            for hook in group["hooks"]:
                assert "autoharness.hook.dispatch" in hook["command"]
    assert (ROOT / "src/autoharness/hook/dispatch.py").exists()


def test_codex_manifest_registers_hooks_skills_and_stage_server():
    manifest = _load(".codex-plugin/plugin.json")
    assert manifest["name"] == "autoharness"
    assert manifest["skills"] == "./skills"
    assert manifest["mcpServers"] == "./.codex-plugin/mcp.json"
    assert manifest["hooks"] == "./hooks/codex-hooks.json"
    mcp = _load(".codex-plugin/mcp.json")["mcpServers"]["autoharness_stage_skill"]
    assert mcp["command"] == "python"
    assert "autoharness.stage_skill.codex_server" in mcp["args"]
    assert mcp["env"]["AUTOHARNESS_RUNTIME"] == "codex"
    assert {"AUTOHARNESS_RUN_ID", "AUTOHARNESS_PROJECT_ROOT", "AUTOHARNESS_STATE_HOME"} <= set(mcp["env_vars"])


def test_codex_manifest_starts_without_placeholder_expansion_and_targets_each_project(tmp_path):
    from autoharness.lib import intent_queue

    mcp = _load(".codex-plugin/mcp.json")["mcpServers"]["autoharness_stage_skill"]
    projects = [(tmp_path / name).resolve() for name in ("first project", "second project")]
    for project in projects:
        project.mkdir()
    env = dict(os.environ)
    for name in ("AUTOHARNESS_PROJECT_ROOT", "AUTOHARNESS_RUN_ID", "AUTOHARNESS_STATE_HOME"):
        env.pop(name, None)
    env.update(mcp["env"])
    env["AUTOHARNESS_GLOBAL_ROOT"] = str(tmp_path / "global")
    args = {"action": "create", "name": "loader-smoke",
            "body": "---\nname: loader-smoke\ndescription: Use when testing Codex plugin startup.\n---\nKeep the queue in the active project.\n",
            "reason": "synthetic loader regression", "evidence": "synthetic startup fixture"}
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "manifest-regression", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        *[{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
            "name": "stage_skill", "arguments": {**args, "project_dir": str(project)}}}
          for i, project in enumerate(projects, 3)],
    ]
    cwd = ROOT / mcp["cwd"] if mcp.get("cwd") else projects[0]
    proc = subprocess.run(
        [mcp["command"], *mcp["args"]], cwd=cwd, env=env,
        input="".join(json.dumps(request) + "\n" for request in requests),
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    responses = {response["id"]: response for response in map(json.loads, proc.stdout.splitlines())}
    tool = responses[2]["result"]["tools"][0]
    assert tool["name"] == "stage_skill"
    assert "project_dir" in tool["inputSchema"]["properties"]
    for i, project in enumerate(projects, 3):
        assert not responses[i]["result"]["isError"], responses[i]
        intents = intent_queue.read("interactive", project / ".agents")
        assert len(intents) == 1 and intents[0]["name"] == "loader-smoke"


def test_codex_mcp_forwards_background_root_run_and_state_overrides(tmp_path, monkeypatch):
    from autoharness.lib import intent_queue, layer

    mcp = _load(".codex-plugin/mcp.json")["mcpServers"]["autoharness_stage_skill"]
    pinned = tmp_path / "pinned project" / ".agents"
    state = tmp_path / "state"
    inherited = {
        "AUTOHARNESS_PROJECT_ROOT": str(pinned), "AUTOHARNESS_RUN_ID": "reflection-test",
        "AUTOHARNESS_STATE_HOME": str(state), "AUTOHARNESS_GLOBAL_ROOT": str(tmp_path / "global"),
        "AUTOHARNESS_DISABLE_GLOBAL": "1",
    }
    env = {key: value for key, value in os.environ.items() if not key.startswith("AUTOHARNESS_")}
    env.update({key: inherited[key] for key in mcp.get("env_vars", []) if key in inherited})
    env.update(mcp["env"])
    arguments = {"action": "patch", "name": "example", "old_string": "before", "new_string": "after",
                 "reason": "synthetic run", "evidence": "synthetic fixture", "project_dir": str(tmp_path)}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "stage_skill", "arguments": arguments}}
    proc = subprocess.run(
        [mcp["command"], *mcp["args"]], cwd=ROOT / mcp["cwd"], env=env,
        input=json.dumps(request) + "\n", capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert not json.loads(proc.stdout)["result"]["isError"], proc.stdout
    monkeypatch.setenv("AUTOHARNESS_STATE_HOME", str(state))
    assert len(intent_queue.read("reflection-test", pinned)) == 1
    assert not (tmp_path / ".agents").exists()
    assert (state / "project" / layer._state_key(pinned) / "intents" / "reflection-test.jsonl").exists()


def test_codex_hooks_use_windows_override_for_every_supported_event():
    hooks = _load("hooks/codex-hooks.json")["hooks"]
    assert set(hooks) == {"SessionStart", "Stop", "PreToolUse", "SessionEnd"}
    for groups in hooks.values():
        for group in groups:
            for hook in group["hooks"]:
                assert "autoharness.hook.codex_dispatch" in hook["command"]
                assert "codex-dispatch.ps1" in hook["commandWindows"]


def test_pretooluse_reaches_dispatch_for_every_tool_exactly_once():
    # direction H: the activity numerator is *every* main-session tool call, so a tool-name
    # matcher would silently drop Bash/Grep/Task from the count. One catch-all group, not
    # several: two matching groups would invoke dispatch twice for the same call and double-bump.
    pre = _load("hooks/hooks.json")["hooks"]["PreToolUse"]
    assert len(pre) == 1
    assert pre[0].get("matcher", "*") in ("*", "")


def test_pretooluse_backstops_reflector_writes():
    # S1/S3: the reflector write deny is a top-level PreToolUse backstop (not agent frontmatter),
    # so the catch-all group must be the one carrying dispatch — routing is dispatch's job.
    pre = _load("hooks/hooks.json")["hooks"]["PreToolUse"]
    assert any("autoharness.hook.dispatch" in hook["command"]
               for group in pre for hook in group["hooks"])


def test_mcp_registers_existing_stage_skill():
    m = _load(".claude-plugin/plugin.json")["mcpServers"]["stage_skill"]
    assert "autoharness.stage_skill.server" in m["args"]
    assert (ROOT / "src/autoharness/stage_skill/server.py").exists()


def test_mcp_ships_only_this_plugin_servers():
    # the plugin's MCP servers are installed into every user's session: a dev-only server left
    # here would launch third-party code on their machine. Least privilege at the ship boundary.
    assert set(_load(".claude-plugin/plugin.json")["mcpServers"]) == {"stage_skill"}


def test_no_project_mcp_json_at_repo_root():
    # the plugin root is the repo root: a .mcp.json here is also this checkout's project-scope config,
    # which outranks the plugin's same-command server, so a session inside the repo gets the tool as
    # mcp__stage_skill__stage_skill and the reflector/curator allowlists find nothing to stage with
    assert not (ROOT / ".mcp.json").exists()


def test_marketplace_lists_this_plugin():
    mk = _load(".claude-plugin/marketplace.json")
    assert "autoharness" in [p["name"] for p in mk["plugins"]]


def test_agents_reflector_present():
    assert (ROOT / "agents/reflector.md").exists()


def test_agents_curator_present():
    assert (ROOT / "agents/curator.md").exists()  # the periodic consolidation pass agent


def test_learn_skill_ships_with_the_plugin():
    # user-invocable entry (direction B1): must live in the plugin's skills/ tree to be offered
    assert (ROOT / "skills" / "learn" / "SKILL.md").is_file()
