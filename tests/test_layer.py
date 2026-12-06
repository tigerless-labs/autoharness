import hashlib
import subprocess
from pathlib import Path

import pytest

from autoharness.lib import layer


def test_layers_are_the_two_known():
    assert set(layer.LAYERS) == {"global", "project"}


@pytest.mark.parametrize("lyr", layer.LAYERS)
def test_paths_nest_under_root(tmp_path, lyr):
    skills = layer.skills_dir(lyr, tmp_path)
    assert skills == tmp_path / "skills"
    assert layer.archive_dir(lyr, tmp_path) == skills / ".archive"
    assert layer.symbol_dir(lyr, "foo", tmp_path) == skills / "foo"
    assert layer.state_dir(lyr, tmp_path) == tmp_path / "autoharness"
    # state area is disjoint from live skills (counters/queues never enter the live skills tree)
    assert layer.state_dir(lyr, tmp_path) != skills
    assert layer.archive_dir(lyr, tmp_path) != layer.symbol_dir(lyr, "foo", tmp_path)


def test_default_roots_differ_between_layers():
    assert layer.default_root("global") != layer.default_root("project")


def test_link_or_junction_fallback_detects_windows_reparse_points(tmp_path, dir_link, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    junction = tmp_path / "junction"
    dir_link(junction, target)
    monkeypatch.setattr(type(junction), "is_junction", None, raising=False)
    assert layer.is_link_or_junction(junction)


# --- global root env override (sandboxed installs never reach the real ~/.claude) ---

def test_global_root_env_overrides_home(monkeypatch, tmp_path):
    monkeypatch.setenv(layer.GLOBAL_ROOT_ENV, str(tmp_path))
    assert layer.default_root("global") == tmp_path
    # every global path is derived from it, and none of them escape back to the real home
    assert layer.skills_dir("global") == tmp_path / "skills"
    assert layer.state_dir("global") == tmp_path / "autoharness"
    assert layer.symbol_dir("global", "foo") == tmp_path / "skills" / "foo"


def test_global_root_env_unset_keeps_home(monkeypatch):
    monkeypatch.delenv(layer.GLOBAL_ROOT_ENV, raising=False)
    assert layer.default_root("global") == Path.home() / ".claude"


@pytest.mark.parametrize("value", ["", "   "])
def test_global_root_env_blank_falls_back_to_home(monkeypatch, value):
    # an empty value must not resolve to the cwd, or a stray `AUTOHARNESS_GLOBAL_ROOT=` in a settings
    # block would silently re-root the global layer on whatever project the session happens to be in
    monkeypatch.setenv(layer.GLOBAL_ROOT_ENV, value)
    assert layer.default_root("global") == Path.home() / ".claude"


def test_global_root_env_expands_tilde(monkeypatch):
    monkeypatch.setenv(layer.GLOBAL_ROOT_ENV, "~/sandbox-claude")
    assert layer.default_root("global") == Path.home() / "sandbox-claude"


def test_global_root_env_leaves_project_layer_alone(monkeypatch, tmp_path):
    # the project layer is keyed to the session cwd; an override for the global one must not shift it
    monkeypatch.setenv(layer.GLOBAL_ROOT_ENV, str(tmp_path))
    assert layer.default_root("project") != tmp_path
    assert layer.default_root("project").name == ".claude"


@pytest.mark.parametrize("fn", [layer.skills_dir, layer.archive_dir, layer.state_dir])
def test_unknown_layer_rejected(fn):
    with pytest.raises(ValueError):
        fn("staging", "/tmp/whatever")


@pytest.mark.parametrize("bad", ["../evil", "a/b", "a\\b", "..", ".", ".archive", ""])
def test_symbol_name_traversal_rejected(tmp_path, bad):
    with pytest.raises(ValueError):
        layer.symbol_dir("project", bad, tmp_path)


@pytest.mark.parametrize("bad", ["a" * 101, "notes.", "con", "CON", "aux.md", "com1", "lpt9.txt", "nul"])
def test_new_name_the_filesystem_would_refuse_is_rejected(bad):
    # past NAME_MAX once mkstemp adds its suffix, or unusable on Windows: reject before creating it
    with pytest.raises(ValueError):
        layer.check_new_name(bad)


@pytest.mark.parametrize("existing", ["a" * 101, "con", "notes."])
def test_existing_names_still_resolve(tmp_path, existing):
    # a user's skills/con/ or a long legacy name must not break reading the library
    assert layer.symbol_dir("project", existing, tmp_path).name == existing


def test_new_subfile_segment_the_filesystem_would_refuse_is_rejected():
    for bad in ["references/" + "b" * 250 + ".md", "references/aux.md", "scripts/run."]:
        with pytest.raises(ValueError):
            layer.check_subfile(bad, new=True)
        layer.check_subfile(bad)  # an existing file of that name can still be addressed


def test_ordinary_new_names_near_the_limit_pass():
    for ok in ["a" * 100, "console", "auxiliary-notes", "com10", "my.skill.v2"]:
        layer.check_new_name(ok)


def test_valid_symbol_name_ok(tmp_path):
    assert layer.symbol_dir("project", "my_skill-2.v1", tmp_path).name == "my_skill-2.v1"


# --- subfile path gate (folder-skill) ---

@pytest.mark.parametrize("rel", ["scripts/run.sh", "references/notes.md",
                                 "templates/py/starter.py", "assets/logo.svg"])
def test_subfile_path_accepted_and_nests_under_symbol(tmp_path, rel):
    layer.check_subfile(rel)
    p = layer.subfile_path("project", "foo", rel, tmp_path)
    assert p == layer.symbol_dir("project", "foo", tmp_path) / rel


@pytest.mark.parametrize("bad", [
    "../x", "/etc/passwd", "scripts/../SKILL.md",      # traversal / absolute
    "bin/x.sh",                                         # non-whitelist top dir
    "notes.md", "SKILL.md", ".sidecar.json", ".ledger.jsonl",  # <2 segments: no top-level files
    "references/.hidden", "references//x",              # dot segment / empty segment
    "scripts/a\\b", "", None, 7,                        # backslash / empty / non-str
])
def test_subfile_gate_rejects(bad):
    with pytest.raises(ValueError):
        layer.check_subfile(bad)


def test_subfile_dirs_whitelist_is_the_four():
    assert set(layer.SUBFILE_DIRS) == {"scripts", "templates", "assets", "references"}


# --- project root: linked-worktree remap ---

def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


@pytest.fixture
def main_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f.txt").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


@pytest.fixture
def linked_worktree(main_repo):
    wt = main_repo / ".claude" / "worktrees" / "br"
    _git(main_repo, "worktree", "add", "-q", "-b", "br", str(wt))
    return wt


def _project_root_at(monkeypatch, cwd):
    monkeypatch.chdir(cwd)
    return layer.default_root(layer.PROJECT)


def test_project_root_non_git_is_cwd(tmp_path, monkeypatch):
    assert _project_root_at(monkeypatch, tmp_path) == tmp_path / ".claude"


def test_project_root_main_repo_is_cwd(main_repo, monkeypatch):
    assert _project_root_at(monkeypatch, main_repo) == main_repo / ".claude"


def test_project_root_repo_subdir_stays_cwd_no_jump_to_repo_root(main_repo, monkeypatch):
    sub = main_repo / "nested_project"
    sub.mkdir()
    assert _project_root_at(monkeypatch, sub) == sub / ".claude"


def test_project_root_follows_host_project_dir_not_shell_cwd(main_repo, monkeypatch):
    # the shell cwd persists across Bash calls: after `cd sub`, hooks must still land at the project
    sub = main_repo / "sub"
    sub.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(main_repo))
    assert _project_root_at(monkeypatch, sub) == main_repo / ".claude"


def test_project_root_host_project_dir_in_worktree_maps_to_main_root(linked_worktree, main_repo,
                                                                      monkeypatch):
    sub = linked_worktree / "src"
    sub.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(linked_worktree))
    assert _project_root_at(monkeypatch, sub) == main_repo / ".claude"


def test_project_root_child_session_uses_spawn_pinned_root(main_repo, tmp_path, monkeypatch):
    # a reflector child starts in the parent's shell cwd; its hooks must reuse the parent's root
    sub = main_repo / "sub"
    sub.mkdir()
    pinned = tmp_path / "pinned" / ".claude"
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(sub))
    monkeypatch.setenv(layer.PROJECT_ROOT_ENV, str(pinned))
    assert _project_root_at(monkeypatch, sub) == pinned


def test_project_root_linked_worktree_maps_to_main_root(linked_worktree, main_repo, monkeypatch):
    assert _project_root_at(monkeypatch, linked_worktree) == main_repo / ".claude"


def test_project_root_worktree_and_main_resolve_same_path(linked_worktree, main_repo, monkeypatch):
    from_wt = _project_root_at(monkeypatch, linked_worktree)
    from_main = _project_root_at(monkeypatch, main_repo)
    assert from_wt == from_main


def test_project_root_worktree_subdir_maps_to_main_root(linked_worktree, main_repo, monkeypatch):
    sub = linked_worktree / "src"
    sub.mkdir()
    assert _project_root_at(monkeypatch, sub) == main_repo / ".claude"


def test_project_root_worktree_outside_repo_maps_to_main_root(main_repo, tmp_path, monkeypatch):
    wt = tmp_path / "outside-wt"
    _git(main_repo, "worktree", "add", "-q", "-b", "out", str(wt))
    assert _project_root_at(monkeypatch, wt) == main_repo / ".claude"


def test_worktree_root_cache_normalizes_symlink(linked_worktree, main_repo, tmp_path, dir_link):
    alias = tmp_path / "worktree-alias"
    dir_link(alias, linked_worktree)
    layer._main_worktree_root_resolved.cache_clear()

    assert layer._main_worktree_root(str(alias)) == main_repo
    after_alias = layer._main_worktree_root_resolved.cache_info()
    assert layer._main_worktree_root(str(linked_worktree)) == main_repo
    after_real_path = layer._main_worktree_root_resolved.cache_info()

    assert after_alias.misses == 1
    assert after_real_path.hits == after_alias.hits + 1
    assert after_real_path.misses == after_alias.misses


def test_project_root_git_failure_falls_back_to_cwd(linked_worktree, monkeypatch):
    def boom(*args, **kwargs):
        raise FileNotFoundError("git not installed")
    monkeypatch.setattr(layer.subprocess, "run", boom)
    layer._main_worktree_root_resolved.cache_clear()
    assert _project_root_at(monkeypatch, linked_worktree) == linked_worktree / ".claude"


def test_project_root_global_layer_unaffected(linked_worktree, monkeypatch):
    monkeypatch.chdir(linked_worktree)
    assert layer.default_root(layer.GLOBAL) == layer.default_root(layer.GLOBAL)
    assert ".claude/worktrees" not in str(layer.default_root(layer.GLOBAL))


def test_project_dir_knob_renames_the_layer_root(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOHARNESS_PROJECT_DIR", ".agents")
    assert _project_root_at(monkeypatch, tmp_path) == tmp_path / ".agents"


def test_global_root_follows_claude_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "profile"))
    assert layer.default_root(layer.GLOBAL) == tmp_path / "profile"


def test_global_root_override_wins_over_claude_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv(layer.GLOBAL_ROOT_ENV, str(tmp_path / "sandbox"))
    assert layer.default_root(layer.GLOBAL) == tmp_path / "sandbox"


@pytest.mark.parametrize("lyr", layer.LAYERS)
def test_state_home_moves_state_and_archive_out_of_the_root(tmp_path, monkeypatch, lyr):
    monkeypatch.setenv("AUTOHARNESS_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "repo" / ".agents"
    state = layer.state_dir(lyr, root)
    assert state.is_relative_to(tmp_path / "state")
    assert not state.is_relative_to(root)
    assert layer.archive_dir(lyr, root).is_relative_to(state)
    assert layer.skills_dir(lyr, root) == root / "skills"


def test_state_home_keeps_roots_and_layers_apart(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOHARNESS_STATE_HOME", str(tmp_path / "state"))
    a, b = tmp_path / "a" / ".agents", tmp_path / "b" / ".agents"
    assert layer.state_dir("project", a) != layer.state_dir("project", b)
    assert layer.state_dir("project", a) != layer.state_dir("global", a)


def test_state_home_hashes_resolved_root_paths(tmp_path, monkeypatch, dir_link):
    monkeypatch.setenv("AUTOHARNESS_STATE_HOME", str(tmp_path / "state"))
    first = tmp_path / "a" / "b-c"
    second = tmp_path / "a-b" / "c"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    first_state = layer.state_dir("project", first)
    second_state = layer.state_dir("project", second)
    assert first_state.name == hashlib.sha256(str(first.resolve()).encode("utf-8")).hexdigest()
    assert first_state.name != second_state.name

    alias = tmp_path / "alias"
    dir_link(alias, first)
    assert layer.state_dir("project", alias) == first_state


# --- project root: a session started inside the project's .claude dir ---

def test_project_root_inside_claude_dir_maps_to_its_owner(main_repo, monkeypatch):
    skills = main_repo / ".claude" / "skills"
    skills.mkdir(parents=True)
    assert _project_root_at(monkeypatch, skills) == main_repo / ".claude"


def test_project_root_inside_agents_dir_maps_to_its_owner(main_repo, monkeypatch):
    monkeypatch.setenv("AUTOHARNESS_PROJECT_DIR", ".agents")
    skills = main_repo / ".agents" / "skills"
    skills.mkdir(parents=True)
    assert _project_root_at(monkeypatch, skills) == main_repo / ".agents"


def test_project_root_claude_dir_itself_maps_to_its_owner(main_repo, monkeypatch):
    (main_repo / ".claude").mkdir()
    assert _project_root_at(monkeypatch, main_repo / ".claude") == main_repo / ".claude"


def test_project_root_claude_dir_as_its_own_repo_maps_to_its_owner(main_repo, monkeypatch):
    config = main_repo / ".claude"
    config.mkdir()
    _git(config, "init", "-q")
    skills = config / "skills"
    skills.mkdir()
    assert _project_root_at(monkeypatch, skills) == main_repo / ".claude"


def test_project_root_separate_repo_inside_claude_dir_stays_cwd(main_repo, monkeypatch):
    nested = main_repo / ".claude" / "plugins" / "tool"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q")
    assert _project_root_at(monkeypatch, nested) == nested / ".claude"


def test_project_root_under_home_claude_dir_stays_cwd(main_repo, monkeypatch):
    # the home .claude is the global layer: mapping to its owner would merge the two layers
    monkeypatch.setenv("HOME", str(main_repo))
    monkeypatch.setenv("USERPROFILE", str(main_repo))
    skills = main_repo / ".claude" / "skills"
    skills.mkdir(parents=True)
    layer._main_worktree_root_resolved.cache_clear()
    assert _project_root_at(monkeypatch, skills) == skills / ".claude"


def test_project_root_non_git_claude_dir_stays_cwd(tmp_path, monkeypatch):
    skills = tmp_path / "proj" / ".claude" / "skills"
    skills.mkdir(parents=True)
    assert _project_root_at(monkeypatch, skills) == skills / ".claude"


def test_project_root_inside_claude_dir_without_toplevel_stays_cwd(main_repo, monkeypatch):
    skills = main_repo / ".claude" / "skills"
    skills.mkdir(parents=True)
    real_run = subprocess.run

    def no_toplevel(cmd, *args, **kwargs):
        if "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: not a work tree")
        return real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(layer.subprocess, "run", no_toplevel)
    layer._main_worktree_root_resolved.cache_clear()
    assert layer._main_worktree_root(str(skills)) == skills
