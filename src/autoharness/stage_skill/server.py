"""stage_skill: the reflector's sole write surface (emit-intent proposal tool).

The model's only path to change a skill — instead of the generic Write/Edit. This tool **only appends to
the per-run intent queue, never touches any skill tree**: shaping / content cross-reference / security /
landing all live in the deterministic promoter (admission model, untouchable by the model). The tool only
front-checks "structure"; the promoter covers "shaping + content + security + landing" (defense in depth —
the deterministic side does not fully trust the tool surface).

- Schema enforcement: action enum; per-action body|delta|path required-and-mutually-exclusive; LED
  reason/evidence required; create's level enum (default project; the layer for update/patch/
  remove_file/delete is resolved by the promoter via a two-layer find). A suggest intent records an
  actionable note for a read-only owner without touching any skill tree.
- Instant feedback on args: create/update run a structure check (frontmatter + name/description, reusing
  validate.structure) + body size, so the model can fix it on the spot within the subagent session
  instead of redoing a whole turn.
- The appended intent's shape matches what promoter.promote consumes (patch uses top-level
  old_string/new_string).

ponytail: the MCP stdio process shell (serve) + .mcp.json registration is deferred to Phase 7 — the zero-dependency rule forbids pulling in an mcp SDK, and the wire form depends on the Phase 0 MCP-scope spike's conclusion. This module currently delivers the deterministic handler: TOOL_SCHEMA (the advertised surface) + stage (the enforced authority; the conditional body|delta structure lives here, not cleanly expressible in JSON Schema). run_id/root are injected via env by spawn (Phase 5) and received here as args.
"""
import json
import os
import re
import sys
from pathlib import Path

from autoharness import config
from autoharness.lib import intent_queue, layer, validate

_ACTIONS = ("create", "update", "patch", "remove_file", "delete", "suggest")
_BODY_ACTIONS = ("create", "update")
TOOL_NAME = "stage_skill"
_PROTOCOL_VERSION = "2024-11-05"

TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(_ACTIONS),
                   "description": "create=new (with level) / update=replace whole file / patch=small edit (delta) / "
                                  "remove_file=drop one subfile / delete=remove the whole skill / "
                                  "suggest=record a proposed change for a read-only owner"},
        "name": {"type": "string", "description": "skill symbol name; for suggest, the exact read-only owner label"},
        "level": {"type": "string", "enum": list(layer.LAYERS),
                  "description": "create only; defaults to project, global has a high bar"},
        "project_dir": {"type": "string",
                        "description": "Codex interactive calls: absolute existing project working directory; "
                                       "required unless the host pinned a project root. Never overrides a pinned root."},
        "body": {"type": "string", "description": "create/update: full SKILL.md text"},
        "old_string": {"type": "string", "description": "patch: text to replace (must match the live copy uniquely)"},
        "new_string": {"type": "string", "description": "patch: replacement text"},
        "reason": {"type": "string", "description": "LED: why the change (required)"},
        "evidence": {"type": "string", "description": "LED: triggering evidence slice (required)"},
        "files": {"type": "object", "additionalProperties": {"type": "string"},
                  "description": "create/update only: subfiles as relative path -> content, under "
                                 "scripts/|templates/|assets/|references/; each must be referenced "
                                 "by its relative path in the SKILL.md body"},
        "path": {"type": "string",
                 "description": "remove_file only: relative path of the subfile to remove; the live "
                                "SKILL.md must no longer reference it (patch the pointer out first)"},
        "absorbed_into": {"type": "string",
                          "description": "delete only: the umbrella skill that absorbed this one's "
                                         "content (empty/omitted = pure retirement). The promoter "
                                         "verifies the umbrella actually exists — a hallucinated "
                                         "name rejects the whole intent"},
    },
    "required": ["action", "name", "reason", "evidence"],
}


def _nonempty(params, key):
    v = params.get(key)
    return isinstance(v, str) and bool(v.strip())


# Only absorbed_into gets checked against the library, so a fold stated in prose alone would pass as a
# plain retirement and archive the skill even if its umbrella never landed.
_FOLD_CLAIM = re.compile(r"\b(?:absorbed|folded|merged|consolidated)\s+(?:into|to|by)\b|合并到|并入|吸收到", re.IGNORECASE)


def _claims_a_fold(reason):
    return isinstance(reason, str) and _FOLD_CLAIM.search(reason) is not None


def _schema_errors(params):
    action = params.get("action")
    if action not in _ACTIONS:
        return [("schema", f"action must be one of {_ACTIONS}, got {action!r}")]
    errors = []
    if not _nonempty(params, "name"):
        errors.append(("schema", "name required (non-empty)"))
    elif action != "suggest":
        try:  # the promoter would refuse it after the session is gone
            (layer.check_new_name if action == "create" else layer._check_name)(params["name"])
        except ValueError as exc:
            errors.append(("schema", str(exc)))
    if not _nonempty(params, "reason") or not _nonempty(params, "evidence"):
        errors.append(("schema", "LED reason+evidence required"))

    # a non-string here would pass every `is not None` check below and crash the drain later
    mistyped = [("schema", f"{key} must be a string")
                for key in ("body", "old_string", "new_string", "path", "level", "absorbed_into", "project_dir")
                if params.get(key) is not None and not isinstance(params[key], str)]
    if mistyped:
        return errors + mistyped

    has_body = params.get("body") is not None
    has_delta = params.get("old_string") is not None or params.get("new_string") is not None
    has_files = params.get("files") is not None
    if action != "remove_file" and params.get("path") is not None:
        errors.append(("schema", f"{action} takes no path (path is remove_file only)"))
    if action != "delete" and params.get("absorbed_into") is not None:
        errors.append(("schema", f"{action} takes no absorbed_into (delete only)"))
    if action == "delete" and not params.get("absorbed_into") and _claims_a_fold(params.get("reason")):
        errors.append(("schema", "reason says this skill was folded into another: name it in absorbed_into"))
    if action in _BODY_ACTIONS:
        if not has_body:
            errors.append(("schema", f"{action} requires body"))
        if has_delta:
            errors.append(("schema", f"{action} takes body, not old_string/new_string"))
        if has_files and not isinstance(params["files"], dict):
            errors.append(("schema", "files must be an object of relative path -> content"))
        if action == "create":
            level = params.get("level", layer.PROJECT)
            if level not in layer.LAYERS:
                errors.append(("schema", f"level must be one of {layer.LAYERS}, got {level!r}"))
            elif level == layer.GLOBAL and config.DISABLE_GLOBAL:
                errors.append(("routing", "global layer is disabled by AUTOHARNESS_DISABLE_GLOBAL"))
    elif action == "patch":
        if has_body:
            errors.append(("schema", "patch takes old_string/new_string, not body"))
        if params.get("old_string") is None or params.get("new_string") is None:
            errors.append(("schema", "patch requires both old_string and new_string"))
        if has_files:
            errors.append(("schema", "patch takes no files (use update to change subfiles)"))
    elif action == "remove_file":
        if not _nonempty(params, "path"):
            errors.append(("schema", "remove_file requires path"))
        if has_body or has_delta or has_files:
            errors.append(("schema", "remove_file takes only path, no body/delta/files"))
    elif action == "delete":
        if has_body or has_delta:
            errors.append(("schema", "delete takes no body/delta"))
        if has_files:
            errors.append(("schema", "delete takes no files"))
    elif action == "suggest":
        if has_body or has_delta or has_files:
            errors.append(("schema", "suggest takes no body/delta/files"))
        if params.get("level") is not None:
            errors.append(("schema", "suggest takes no level"))
    return errors


def _content_errors(params):
    if params["action"] == "suggest":
        return []
    if params["action"] == "remove_file":
        return validate.check_remove_path(params["path"])
    body = params.get("body")
    errors = validate.name_findings(params["action"], params.get("name"), body)
    if body is None:
        return errors
    if len(body.encode("utf-8")) > config.STAGE_MAX_BODY_BYTES:
        errors.append(("size", f"body exceeds {config.STAGE_MAX_BODY_BYTES} bytes"))
    files = params.get("files")
    errors += validate.check_files(files, creating=params["action"] == "create")
    errors += validate.structure(body, files)
    if params.get("action") in ("create", "update"):
        if not validate._body_lines(body):
            errors.append(("completeness", "skill body is empty after frontmatter"))
        # The promoter is the authority, but it runs after this session is gone: a description gate
        # enforced only there is one the model can never learn from — it stages, exits, and the
        # verdict lands in a file nobody reads back to it. Checking here hands the error to the
        # author while it can still rewrite (hermes validates inside skill_manage for the same reason).
        desc = (validate._frontmatter(body) or {}).get("description")
        if desc:
            errors += validate.description_findings(desc)
    return errors


def _intent(params):
    action = params["action"]
    intent = {"action": action, "name": params["name"],
              "reason": params["reason"], "evidence": params["evidence"]}
    if action == "create":
        intent["level"] = params.get("level", layer.PROJECT)
    if action in _BODY_ACTIONS:
        intent["body"] = params["body"]
        if params.get("files"):
            intent["files"] = params["files"]
    elif action == "patch":
        intent["old_string"] = params["old_string"]
        intent["new_string"] = params["new_string"]
    elif action == "remove_file":
        intent["path"] = params["path"]
    if action == "delete" and params.get("absorbed_into"):
        intent["absorbed_into"] = params["absorbed_into"]
    return intent


def stage(params, *, run_id, root=None):
    errors = _schema_errors(params)
    if not errors and config.RUNTIME == "codex" and root is None:
        directory = params.get("project_dir")
        if run_id != config.INTERACTIVE_RUN_ID:
            errors.append(("schema", "Codex background runs require a host-pinned project root"))
        elif (not _nonempty(params, "project_dir") or "\x00" in directory
                or not Path(directory).is_absolute() or not Path(directory).is_dir()):
            errors.append(("schema", "project_dir must be an absolute existing project directory for Codex"))
        else:
            # MCP starts in the plugin package; hook queues belong to the caller's project.
            root = layer._main_worktree_root(directory) / (os.environ.get("AUTOHARNESS_PROJECT_DIR") or ".agents")
    if not errors:
        errors += _content_errors(params)
    if errors:
        return {"ok": False, "errors": errors, "intent": None}
    intent = _intent(params)
    try:
        intent_queue.append(run_id, intent, root)
    except ValueError as exc:
        return {"ok": False, "errors": [("queue", str(exc))], "intent": None}
    except OSError:
        return {"ok": False, "errors": [("queue", "unable to persist intent")], "intent": None}
    return {"ok": True, "errors": [], "intent": intent}


def _ok(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle(request, *, run_id, root=None):
    method = request.get("method")
    req_id = request.get("id")
    if method == "initialize":
        return _ok(req_id, {"protocolVersion": _PROTOCOL_VERSION,
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": TOOL_NAME, "version": "0.2.0"}})
    if method == "tools/list":
        return _ok(req_id, {"tools": [{"name": TOOL_NAME,
                                       "description": "the reflector's sole write surface: emit-intent, only appends "
                                                      "to the per-run intent queue, never touches the skill tree",
                                       "inputSchema": TOOL_SCHEMA}]})
    if method == "tools/call":
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _err(req_id, -32602, "invalid params: expected an object")
        if not isinstance(params.get("arguments", {}), dict):
            return _err(req_id, -32602, "arguments must be an object")
        if params.get("name") != TOOL_NAME:
            return _err(req_id, -32602, f"unknown tool: {params.get('name')}")
        out = stage(params.get("arguments") or {}, run_id=run_id, root=root)
        return _ok(req_id, {"content": [{"type": "text",
                                         "text": json.dumps(out, ensure_ascii=False, default=list)}],
                            "isError": not out["ok"]})
    if req_id is None:
        return None
    return _err(req_id, -32601, f"method not found: {method}")


def serve(stdin=None, stdout=None):
    if stdin is None and hasattr(sys.stdin, "reconfigure"):
        # JSON-RPC arrives as UTF-8 whatever the locale codec is; responses are ASCII JSON
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    run_id = os.environ.get(config.RUN_ID_ENV) or config.INTERACTIVE_RUN_ID
    root = os.environ.get(config.PROJECT_ROOT_ENV) or None
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            response = _err(None, -32700, "parse error")
        else:
            if not isinstance(request, dict):
                response = _err(None, -32600, "invalid request")
            else:
                try:
                    response = handle(request, run_id=run_id, root=root)
                except Exception:  # last resort: one bad request must not end the session's server
                    req_id = request.get("id")
                    response = None if req_id is None else _err(req_id, -32603, "internal error")
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve()
