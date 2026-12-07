"""REF launch vehicle: deterministically assemble the reflector input → detached spawn a child session → connect to promoter.drain.

architecture line 29 / [reflector-subagent] / [cap]: at trigger time CAP gives "redacted episode window +
trigger cadence"; this step assembles the three pieces (window + the existing skill description index
(compare-first dedupe source, skips archived) + the single-source format_spec) and feeds them via
stdin to the cross-process reflector — nothing is persisted; the bundle lives only in the pipe. spawn sets CHILD_SESSION_ENV (recursion guard) +
injects run_id/root via env (stage_skill uses these to append back to the queue), then drains the intent
queue to disk after the child session ends. Authoring and landing are fully split across processes from
here: the reflector only appends intents, the promoter exclusively validates and lands.

ponytail: run() is the body of the "detached background job" (synchronous spawn→wait→drain); the "do not block the host Stop" detach is started in the background at the hook top level by the Phase 7 dispatch calling run(). spawn_fn is injectable (system tests use a fake reflector script in place of the real claude). Precise handling of the transcript upper-bound race (cap.md open) is still tolerated at v0.
"""
import functools
import json
import logging
import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path
from types import SimpleNamespace

from autoharness import config
from autoharness.hook import capture, dedupe_index, on_session_start, promoter, recovery
from autoharness.lib import (
    atomic,
    counters,
    intent_queue,
    layer,
    redact,
    sidecar,
    skill_store,
    validate,
)

log = logging.getLogger(__name__)

BODY_PATH_INSTRUCTION = (
    "Before modifying or merging a skill, or claiming it is already covered, Read its listed "
    "SKILL.md. For an UNREADABLE entry, explain that in the staged reason and do not claim you "
    "compared against it."
)


def _body_paths_enabled():
    return config.INDEX_BODY_PATHS or config.CHILD_ISOLATION


def _absolute_unresolved(path):
    return Path(os.path.abspath(os.fspath(path)))


def _safe_body_path(lyr, symbol, root):
    skills = _absolute_unresolved(layer.skills_dir(lyr, root))
    try:
        layer._check_name(symbol)
        body = _absolute_unresolved(skill_store.skill_path(lyr, symbol, root))
        body.relative_to(skills)
    except ValueError:
        return None, "unsafe skill directory name"
    if layer.is_link_or_junction(body.parent) or layer.is_link_or_junction(body):
        try:
            escaped = not body.resolve(strict=False).is_relative_to(skills.resolve(strict=False))
        except OSError:
            escaped = True
        reason = "symlink target is outside the skill store" if escaped else "symlinked skill bodies are not followed"
        return None, reason
    try:
        if not body.resolve(strict=False).is_relative_to(skills.resolve(strict=False)):
            return None, "SKILL.md resolves outside the skill store"
    except OSError:
        return None, "SKILL.md path cannot be resolved safely"
    return body, None


def _unreadable_reason(exc):
    if isinstance(exc, FileNotFoundError):
        return "SKILL.md is missing"
    if isinstance(exc, PermissionError):
        return "permission denied"
    if isinstance(exc, UnicodeError):
        return "SKILL.md is not valid UTF-8"
    return "SKILL.md could not be read"


def _one_line(value):
    text = str(value)
    return on_session_start._sanitize(text, max(1, len(text)))


def _body_index_entry(lyr, symbol, root):
    body_path, unsafe = _safe_body_path(lyr, symbol, root)
    entry = {"name": _one_line(symbol), "layer": lyr}
    if unsafe:
        entry.update(status="UNREADABLE", reason=unsafe)
        return f"- {json.dumps(entry, ensure_ascii=False)}"
    try:
        text = body_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        entry.update(status="UNREADABLE", reason=_unreadable_reason(exc), skill_md=str(body_path))
        return f"- {json.dumps(entry, ensure_ascii=False)}"
    fm = validate._frontmatter(text) or {}
    entry.update(
        name=_one_line(fm.get("name") or symbol),
        description=_one_line(fm.get("description") or "(no description)"),
        skill_md=str(body_path),
    )
    return f"- {json.dumps(entry, ensure_ascii=False)}"


def description_index(roots=None, *, agent_only=False, include_body_paths=None):
    roots = roots or {}
    include_body_paths = _body_paths_enabled() if include_body_paths is None else include_body_paths
    lines = []
    for lyr in config.active_layers():
        root = roots.get(lyr)
        skills = layer.skills_dir(lyr, root)
        if not skills.exists():
            continue
        for path in sorted(skills.glob(f"*/{skill_store.SKILL_FILE}")):
            symbol = path.parent.name
            if agent_only:
                try:
                    layer._check_name(symbol)
                except ValueError:
                    continue  # handwritten skills cannot belong to the managed pool
            if agent_only and not sidecar.is_agent_created_safe(lyr, symbol, root):
                continue  # curator only ever sees its own skills; native/user stay out of the pool
            if include_body_paths:
                lines.append(_body_index_entry(lyr, symbol, root))
                continue
            # anyone's skill can sit here; a latin-1 SKILL.md must not take the whole reflection down
            fm = validate._frontmatter(path.read_text(encoding="utf-8", errors="replace")) or {}
            name = fm.get("name") or symbol
            desc = fm.get("description") or "(no description)"
            lines.append(f"- {name} [{lyr}]: {desc}")
    if not lines:
        return "(no live skills yet)"
    index = "\n".join(lines)
    return f"{BODY_PATH_INSTRUCTION}\n\n{index}" if include_body_paths else index


def reflector_index(roots=None, *, transcript_path=None):
    """Writable live skills plus separately tagged owners used only for compare-first dedupe."""
    # Only agent-created skills are writable; hand-written ones are listed with the read-only owners.
    writable = description_index(roots, agent_only=True)
    read_only = dedupe_index.read_only_index(roots or {}, transcript_path=transcript_path)
    return writable + "\n\n" + read_only if read_only else writable


def build_bundle(window, index, spec, digest=""):
    preamble = (
        "# Prior context digest (older exchanges, tool outputs omitted — background only,"
        " never an evidence source)\n\n" + digest + "\n\n"
    ) if digest else ""
    return (
        preamble
        + "# Episode window (redacted)\n\n" + window
        + "\n\n# Existing skills (compare-first: dedupe / patch / where)\n\n" + index
        + "\n\n# Authoring + format spec (write to satisfy this)\n\n" + spec + "\n"
    )


def build_curator_bundle(index, spec):
    # The curator consolidates the whole agent-authored library, not one episode — so no window.
    return (
        "# Agent-authored skills (consolidate: merge narrow siblings into class-level umbrellas)\n\n"
        + index
        + "\n\n# Authoring + format spec (merged skills must satisfy this)\n\n" + spec + "\n"
    )


# Fork-carrier reflect instruction (direction G): arrives as the -p prompt (a fresh user turn on the
# forked conversation) — never as --agent/--system-prompt, which would invalidate the parent prefix.
# Carries the F1 reconcile duty: a new rule must supersede contradicting old statements.
FORK_INSTRUCTION = (
    "Autoharness reflection pass (forked session: the conversation above is your evidence source).\n"
    "Compare-first against the skill index below: prefer patching an existing skill over creating a\n"
    "new one; distill only class-level reusable lessons, never session narratives. When you distill\n"
    "a new rule or preference, search the managed skill trees for overlapping or contradicting\n"
    "statements and stage updates so the new supersedes the old. Propose every change exclusively\n"
    "via the stage_skill tool — never write files directly. Evidence must quote this session\n"
    "verbatim. If nothing is worth keeping, stage nothing.\n"
)


def isolation_args():
    if not config.CHILD_ISOLATION:
        return []
    return ["--setting-sources", "", "--plugin-dir", str(config.PLUGIN_ROOT), "--no-session-persistence"]


def _model_args(model):
    return ["--model", model] if model else []


def build_fork_command(*, session_id, claude_bin, model=None):
    return [claude_bin, "-p", "--resume", str(session_id), "--fork-session",
            "--dangerously-skip-permissions", *_model_args(model), *isolation_args()]


def build_fork_prompt(index, spec):
    return (FORK_INSTRUCTION
            + "\n# Existing skills (compare-first: dedupe / patch / where)\n\n" + index
            + "\n\n# Authoring + format spec (write to satisfy this)\n\n" + spec + "\n")


def build_command(*, agent, claude_bin, model=None):
    # Reflection is an unattended background job — nobody is there to approve tool calls, so skip the
    # permission prompt. The security boundary is held by the agent's tools allowlist
    # (Read/Grep/Glob/stage_skill) + the top-level PreToolUse write backstop, not by the prompt.
    # (live e2e: a reflector's real stage_skill call gets blocked by the permission gate and can only
    # "narrate"; only with this flag does it land.)
    return [claude_bin, "-p", "--agent", agent, "--dangerously-skip-permissions",
            *_model_args(model), *isolation_args()]


def _codex_isolation_args():
    if not config.CHILD_ISOLATION:
        return []
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    try:
        settings = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings = {}
    servers = set(settings.get("mcp_servers", {})) - {"autoharness_stage_skill"}
    namespace = config.REFLECTOR_AGENT.split(":", 1)[0]
    plugins = {"_default"} | {
        name for name in settings.get("plugins", {}) if name.split("@", 1)[0] != namespace
    }
    args = []
    for section, names in (("mcp_servers", servers), ("plugins", plugins)):
        if names:
            # Keep model/auth settings and quote integration names, which may contain dots.
            entries = ", ".join(f"{json.dumps(name)} = {{enabled = false}}" for name in sorted(names))
            if section == "plugins":
                staging = ('{mcp_servers = {autoharness_stage_skill = {tools = '
                           '{stage_skill = {approval_mode = "approve"}}}}}')
                for name in sorted(settings.get("plugins", {})):
                    if name.split("@", 1)[0] == namespace:
                        entries += f", {json.dumps(name)} = {staging}"
            args.extend(["-c", f"{section} = {{{entries}}}"])
    return args


def build_codex_command(*, codex_bin=None, model=None):
    return [codex_bin or config.CODEX_BIN, "exec", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "read-only",
            "-c", 'approval_policy="never"', *_codex_isolation_args(), *_model_args(model), "-"]


def build_codex_prompt(agent, bundle):
    name = str(agent or "reflector").rsplit(":", 1)[-1]
    path = config.PLUGIN_ROOT / "agents" / f"{name}.md"
    instructions = path.read_text(encoding="utf-8")
    if instructions.startswith("---\n") and "\n---\n" in instructions[4:]:
        instructions = instructions.split("\n---\n", 1)[1]
    return instructions.strip() + "\n\n" + bundle


def child_env(run_id, root, *, base_env=None):
    env = dict(os.environ if base_env is None else base_env)
    if config.RUNTIME == "codex":
        env.setdefault("AUTOHARNESS_RUNTIME", "codex")
    env[config.CHILD_SESSION_ENV] = "1"
    env[config.RUN_ID_ENV] = run_id
    env[config.PROJECT_ROOT_ENV] = str(root)
    return env


def _spawn_error(proc, argv):
    """Return bounded, redacted child diagnostics safe for the run account."""
    stderr = redact.redact(str(proc.stderr or "")).strip()[-2000:]
    return {
        "argv0": redact.redact(str(argv[0])) if argv else None,
        "returncode": proc.returncode,
        "stderr_tail": stderr,
    }


def _detached_spawn(argv, env, bundle, cwd=None):
    """Run the reflector child to completion; report a crash on stderr instead of discarding it."""
    proc = subprocess.run(argv, input=bundle, text=True, encoding="utf-8", errors="replace",
                          env=env, cwd=cwd, capture_output=True, check=False)
    if proc.returncode != 0:
        error = _spawn_error(proc, argv)
        print(f"reflector child {error['argv0']} exited {proc.returncode}: "
              f"{error['stderr_tail']}", file=sys.stderr)
    return proc


def _isolated_cwd(proot):
    project = Path(proot).resolve().parent
    key = layer._state_key(proot)
    candidates = (
        layer.state_dir(layer.PROJECT, proot),
        Path(tempfile.gettempdir()) / "autoharness-child" / key,
        Path.home() / ".cache" / "autoharness-child" / key,
    )
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_relative_to(project):
            continue
        resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
        return resolved
    raise OSError(f"no isolated child working directory outside {project}")


def _launcher(spawn_fn, proot, *, keep_cwd=False):
    """Run isolated bundle children from state; forks retain the cwd used to find the session."""
    if spawn_fn or keep_cwd or not config.CHILD_ISOLATION:
        return spawn_fn or _detached_spawn
    return functools.partial(_detached_spawn, cwd=str(_isolated_cwd(proot)))


def _record_spawn_failure(run_id, roots, proc, argv):
    """Persist a crashed reflector in the run account (#160).

    The detached launch DEVNULLs this whole process (dispatch.py), so neither the print above nor
    the exit code reaches an operator. The runs/ account is where landed runs already live; verdicts
    (if the child staged intents before dying) are preserved alongside the crash record.
    """
    if proc is None or getattr(proc, "returncode", 0) == 0:
        return
    state = layer.state_dir(layer.PROJECT, roots.get(layer.PROJECT))
    runs = state / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    account = runs / f"{run_id}.json"
    record = json.loads(account.read_text(encoding="utf-8")) if account.exists() else {"run_id": run_id}
    record["spawn_error"] = _spawn_error(proc, argv)
    atomic.write_text(account, json.dumps(record, ensure_ascii=False, indent=2))


def _invoke_spawn(spawn_fn, argv, env, payload, run_id, roots):
    try:
        return spawn_fn(argv, env, payload)
    except OSError as exc:
        proc = SimpleNamespace(returncode=None, stderr=f"{type(exc).__name__}: {exc}")
        _record_spawn_failure(run_id, roots, proc, argv)
        raise


def run(window_text, run_id, *, roots, repo_name=None, agent=None, claude_bin=None,
        spec_path=None, digest="", session_id=None, transcript_path=None, carrier=None,
        spawn_fn=None):
    roots = roots or {}
    proot = roots.get(layer.PROJECT)
    spec = (spec_path or config.FORMAT_SPEC).read_text(encoding="utf-8")

    carrier = carrier or config.REFLECTOR_CARRIER
    is_codex = config.RUNTIME == "codex"
    forked = not is_codex and carrier == "fork" and bool(session_id)
    if forked:  # no session to fork -> bundle chain (fail-safe)
        argv = build_fork_command(
            session_id=session_id,
            claude_bin=claude_bin or config.CLAUDE_BIN,
            model=config.REFLECTOR_MODEL,
        )
        payload = build_fork_prompt(
            reflector_index(roots, transcript_path=transcript_path), spec
        )  # -p reads the prompt from stdin
    else:
        agent_name = agent or config.REFLECTOR_AGENT
        bundle = build_bundle(
            window_text,
            reflector_index(roots, transcript_path=transcript_path),
            spec,
            digest=digest,
        )
        if is_codex:
            argv = build_codex_command(model=config.REFLECTOR_MODEL)
            payload = build_codex_prompt(agent_name, bundle)
        else:
            argv = build_command(agent=agent_name,
                                 claude_bin=claude_bin or config.CLAUDE_BIN,
                                 model=config.REFLECTOR_MODEL)
            payload = bundle

    env = child_env(run_id, proot)
    # the live lock marks the run as having a spawn parent: between here and the own drain below,
    # a foreign drain (the main session's Stop) leaves this queue alone instead of landing the
    # child's intents mid-flight or racing its appends
    with intent_queue.live_lock(run_id, proot):
        proc = _invoke_spawn(_launcher(spawn_fn, proot, keep_cwd=forked),
                             argv, env, payload, run_id, roots)
        verdicts = promoter.drain(run_id, roots=roots, repo_name=repo_name)
        _record_spawn_failure(run_id, roots, proc, argv)
    return verdicts


def _snapshot_skills(run_id, roots):
    """Pre-run library snapshot (direction E, mirrors Hermes): covers the one risk atomic landing
    and reversible archiving cannot — a whole curator run writing the library wrong. Recovery is a
    manual unpack; rotation keeps SNAPSHOT_KEEP per layer."""
    snapdir = layer.state_dir(layer.PROJECT, roots.get(layer.PROJECT)) / "snapshots"
    snapdir.mkdir(parents=True, exist_ok=True)
    for lyr in config.active_layers():
        skills = layer.skills_dir(lyr, roots.get(lyr))
        if not skills.exists():
            continue
        with tarfile.open(snapdir / f"{run_id}-{lyr}.tar.gz", "w:gz") as tar:
            tar.add(skills, arcname="skills")
        kept = sorted(snapdir.glob(f"*-{lyr}.tar.gz"), key=lambda p: p.stat().st_mtime)
        for old in kept[: max(0, len(kept) - config.SNAPSHOT_KEEP)]:
            old.unlink()


def run_curator(run_id, *, roots, repo_name=None, agent=None, claude_bin=None,
                spec_path=None, spawn_fn=None):
    roots = roots or {}
    try:
        _snapshot_skills(run_id, roots)
    except OSError:
        pass  # a transient disk issue must not silently disable curation
    except Exception:
        log.exception('unexpected snapshot error; curator running without safety net')
    spec = (spec_path or config.FORMAT_SPEC).read_text(encoding="utf-8")
    bundle = build_curator_bundle(description_index(roots, agent_only=True), spec)

    agent_name = agent or config.CURATOR_AGENT
    if config.RUNTIME == "codex":
        argv = build_codex_command(model=config.CURATOR_MODEL)
        bundle = build_codex_prompt(agent_name, bundle)
    else:
        argv = build_command(agent=agent_name,
                             claude_bin=claude_bin or config.CLAUDE_BIN,
                             model=config.CURATOR_MODEL)
    env = child_env(run_id, roots.get(layer.PROJECT))
    with intent_queue.live_lock(run_id, roots.get(layer.PROJECT)):  # same liveness marker as reflection
        proc = _invoke_spawn(_launcher(spawn_fn, roots.get(layer.PROJECT)),
                             argv, env, bundle, run_id, roots)
        verdicts = promoter.drain(run_id, roots=roots, repo_name=repo_name)
        _record_spawn_failure(run_id, roots, proc, argv)
    return verdicts


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--curate":
        run_id, proot, groot = argv[1:]
        owner = recovery.track(run_id, Path(proot))
        result = run_curator(run_id, roots={layer.PROJECT: Path(proot), layer.GLOBAL: Path(groot)})
        recovery.complete(owner)
        return result
    transcript_path, session_id, run_id, proot, groot = argv
    roots = {layer.PROJECT: Path(proot), layer.GLOBAL: Path(groot)}
    owner = recovery.track(run_id, roots[layer.PROJECT])
    offset = counters.session_offset(session_id, roots[layer.PROJECT])
    window_text, new_offset = capture.window(transcript_path, offset)
    result = run(window_text, run_id, roots=roots, session_id=session_id,
                 transcript_path=transcript_path,
                 digest=capture.digest(transcript_path, offset))
    counters.write_session_offset(session_id, new_offset, roots[layer.PROJECT])
    recovery.complete(owner)
    return result


if __name__ == "__main__":
    main()
