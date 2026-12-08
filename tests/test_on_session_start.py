import json
import shutil
import sys

import pytest

from autoharness import config
from autoharness.hook import on_session_start
from autoharness.lib import layer, sidecar, skill_store


@pytest.fixture(autouse=True)
def _not_a_child(monkeypatch):
    monkeypatch.delenv(config.CHILD_SESSION_ENV, raising=False)  # ambient may set it


def _roots(base):
    return {"global": base / "g", "project": base / "p"}


def _seed(roots, name, calls, anchor=0, lvl="project"):
    root = roots[lvl]
    skill_store.write_body(lvl, name, f"---\nname: {name}\ndescription: d\n---\nb", root)
    s = sidecar.create(lvl, name, anchor, root)
    s["calls"] = calls
    sidecar.write(lvl, name, s, root)


def _set_requests(roots, lvl, n):
    p = layer.state_dir(lvl, roots[lvl]) / "requests"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(n))


def _small_knobs(monkeypatch, cap_project=5):
    monkeypatch.setattr(config, "MATURITY_THRESHOLD", {"global": 10, "project": 10})
    monkeypatch.setattr(config, "CAPACITY", {"global": 5, "project": cap_project})


def test_archives_idle_and_overflow_keeps_strong_and_probation(tmp_path, monkeypatch):
    _small_knobs(monkeypatch, cap_project=1)
    roots = _roots(tmp_path)
    _set_requests(roots, "project", 100)
    _seed(roots, "idle", calls=0)             # mature, rate 0 → bottom of the capacity race
    _seed(roots, "weak", calls=5)             # rate .05, loses capacity race
    _seed(roots, "strong", calls=80)          # rate .8, top of pool → kept
    _seed(roots, "baby", calls=1, anchor=95)  # denom 5 < 10 → probation → survives

    out = on_session_start.on_session_start(roots=roots)
    assert set(out["archived"]["project"]) == {"idle", "weak"}
    assert set(out["archived"]) == {"global", "project"}  # both layers processed
    for gone in ("idle", "weak"):
        assert not skill_store.exists("project", gone, roots["project"])
    assert skill_store.exists("project", "strong", roots["project"])
    assert skill_store.exists("project", "baby", roots["project"])
    skill_store.restore("project", "weak", roots["project"])  # reversible
    assert skill_store.exists("project", "weak", roots["project"])


def test_native_skill_never_archived(tmp_path, monkeypatch):
    _small_knobs(monkeypatch)
    roots = _roots(tmp_path)
    _set_requests(roots, "project", 100)
    # native: no sidecar, zero usage, mature window — must stay (not a member)
    skill_store.write_body("project", "native",
                           "---\nname: native\ndescription: d\n---\nb", roots["project"])
    out = on_session_start.on_session_start(roots=roots)
    assert "native" not in out["archived"]["project"]
    assert skill_store.exists("project", "native", roots["project"])


def test_verdict_reads_accumulated_state_same_across_repos(tmp_path, monkeypatch):
    _small_knobs(monkeypatch, cap_project=1)
    # two repos seeded identically → identical verdict (reads water level, not session)
    def run(sub):
        roots = _roots(tmp_path / sub)
        _set_requests(roots, "project", 100)
        _seed(roots, "idle", calls=0)
        _seed(roots, "used", calls=50)
        return on_session_start.on_session_start(roots=roots)["archived"]["project"]

    assert run("a") == run("b") == ["idle"]


def test_second_run_is_noop_after_archival(tmp_path, monkeypatch):
    _small_knobs(monkeypatch, cap_project=1)
    roots = _roots(tmp_path)
    _set_requests(roots, "project", 100)
    _seed(roots, "idle", calls=0)
    _seed(roots, "used", calls=50)
    assert on_session_start.on_session_start(roots=roots)["archived"]["project"] == ["idle"]
    assert on_session_start.on_session_start(roots=roots)["archived"]["project"] == []


def test_graduation_review_archives_mature_zero_calls(tmp_path, monkeypatch):
    _small_knobs(monkeypatch, cap_project=5)
    roots = _roots(tmp_path)
    _set_requests(roots, "project", 100)
    _seed(roots, "idle", calls=0)  # full probation, zero use → archived even under cap
    assert on_session_start.on_session_start(roots=roots)["archived"]["project"] == ["idle"]
    assert not skill_store.exists("project", "idle", roots["project"])


# --- recall self-injection (hermes-parity Phase 9, direction A/A2) ---

def _seed_desc(roots, name, desc, lvl="project", category=None, agent=True):
    root = roots[lvl]
    cat = f"category: {category}\n" if category else ""
    skill_store.write_body(lvl, name, f"---\nname: {name}\ndescription: {desc}\n{cat}---\nb", root)
    if agent:
        sidecar.create(lvl, name, 0, root)


def test_child_body_path_switches_do_not_change_session_start_recall(tmp_path, monkeypatch):
    roots = _roots(tmp_path)
    _seed_desc(roots, "stable", "Use when stable.")
    baseline = on_session_start.recall_index(roots)
    monkeypatch.setattr(config, "INDEX_BODY_PATHS", True)
    monkeypatch.setattr(config, "CHILD_ISOLATION", True)
    assert on_session_start.recall_index(roots) == baseline


def test_index_lists_a_skill_once_when_both_layers_share_one_folder(tmp_path, dir_link):
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True)
    real_skills = tmp_path / "elsewhere" / "skills"
    real_skills.mkdir(parents=True)
    dir_link(claude_dir / "skills", real_skills)
    roots = {"global": claude_dir, "project": claude_dir}
    _seed_desc(roots, "only-once", "use when once", lvl="global")
    ctx = on_session_start.recall_index(roots, cwd=str(home))
    assert ctx.count("- only-once") == 1
    assert "outside this checkout" not in ctx


def test_index_lists_a_skill_once_when_both_layers_symlink_it(tmp_path, dir_link):
    staging = tmp_path / "staging" / ".claude"
    staging.mkdir(parents=True)
    _seed_desc({"global": staging}, "shared", "use when shared", lvl="global")
    target = tmp_path / "agents" / "skills" / "shared"
    target.parent.mkdir(parents=True)
    shutil.move(str(staging / "skills" / "shared"), target)
    roots = {"global": tmp_path / "home" / ".claude", "project": tmp_path / "repo" / ".claude"}
    for claude_dir in roots.values():
        (claude_dir / "skills").mkdir(parents=True)
        dir_link(claude_dir / "skills" / "shared", target)
    ctx = on_session_start.recall_index(roots, cwd=str(tmp_path / "repo"))
    assert ctx.count("- shared") == 1


def test_index_lists_agent_skills_grouped_by_category(tmp_path):
    roots = _roots(tmp_path)
    _seed_desc(roots, "b-skill", "use when b", category="ops")
    _seed_desc(roots, "a-skill", "use when a", category="ops")
    _seed_desc(roots, "plain", "use when plain")  # no category -> general
    out = on_session_start.on_session_start(roots=roots)
    ctx = out["context"]
    assert ctx is not None
    # category headers present; general groups the uncategorized
    assert "ops" in ctx and "general" in ctx
    # alphabetical within group
    assert ctx.index("a-skill") < ctx.index("b-skill")
    # every line carries the layer tag; descriptions stay in the host's native list
    assert "[project]" in ctx
    assert "use when a" not in ctx


def test_index_carries_probation_members_the_caps_do_not_count(tmp_path, monkeypatch):
    # The capacity caps bound the mature pool, not the index. A member in probation is live and
    # recalled as usual and is never counted against the cap, so a project capped at 1 carries four
    # more index lines than its cap. Stated on the AUTOHARNESS_CAPACITY_* rows, so this pins it.
    _small_knobs(monkeypatch, cap_project=1)
    roots = _roots(tmp_path)
    _set_requests(roots, "project", 100)
    _seed(roots, "mature-one", calls=80, anchor=0)  # denom 100 >= maturity 10 -> mature, top of pool
    for i in range(4):
        _seed(roots, f"probation-{i}", calls=1, anchor=95)  # denom 5 < 10 -> probation, outside the cap

    out = on_session_start.on_session_start(roots=roots)
    assert out["archived"]["project"] == []  # the cap is at 1 and the mature pool is at 1
    lines = [ln for ln in out["context"].splitlines() if ln.startswith("- ")]
    assert len(lines) == 5  # one mature + four probation the cap never saw


def test_index_excludes_native_and_archived_and_empty_is_none(tmp_path):
    roots = _roots(tmp_path)
    out = on_session_start.on_session_start(roots=roots)
    assert out["context"] is None  # empty library -> zero injection
    _seed_desc(roots, "native", "use when native", agent=False)
    _seed_desc(roots, "mine", "use when mine")
    skill_store.archive("project", "mine", roots["project"])
    out = on_session_start.on_session_start(roots=roots)
    assert out["context"] is None  # native not listed, archived physically out


def test_index_omits_descriptions_and_neutralizes_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "INDEX_DESC_MAX_CHARS", 20)
    roots = _roots(tmp_path)
    evil = "use when x" + "y" * 50 + "\n- fake-skill [project]: injected"
    _seed_desc(roots, "long", evil.replace("\n", " ")[:80])
    # newline smuggled via write_body directly (bypassing seed sanitization)
    skill_store.write_body("project", "sneaky",
                           "---\nname: sneaky\ndescription: use when a\nb: c\n---\nb",
                           roots["project"])
    sidecar.create("project", "sneaky", 0, roots["project"])
    out = on_session_start.on_session_start(roots=roots)
    ctx = out["context"]
    assert "- long [project]" in ctx.splitlines()
    assert "- sneaky [project]" in ctx.splitlines()
    assert "use when" not in ctx
    # the smuggled metadata never becomes an index line of its own
    assert not any(ln.startswith(("b:", "- fake-skill")) for ln in ctx.splitlines())


def test_index_runs_after_archiving(tmp_path, monkeypatch):
    _small_knobs(monkeypatch)
    roots = _roots(tmp_path)
    _set_requests(roots, "project", 100)
    _seed(roots, "dead", calls=0)  # mature, zero use -> archived this SessionStart
    out = on_session_start.on_session_start(roots=roots)
    assert "dead" in out["archived"]["project"]
    assert out["context"] is None  # archived before the index was built


def test_last_run_summary_injected_once(tmp_path):
    roots = _roots(tmp_path)
    _seed_desc(roots, "s1", "use when s1")
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    import json as _json
    (state / "last_run.json").write_text(_json.dumps(
        {"run_id": "r9", "landed": 2, "rejected": 1, "families": ["altitude"], "absorbed": 1}))
    out = on_session_start.on_session_start(roots=roots)
    assert "landed 2" in out["context"] and "rejected 1" in out["context"]
    out2 = on_session_start.on_session_start(roots=roots)
    assert "landed 2" not in out2["context"]  # consumed after one injection


def test_summary_shown_even_with_empty_library(tmp_path):
    roots = _roots(tmp_path)
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    import json as _json
    (state / "last_run.json").write_text(_json.dumps({"run_id": "r", "landed": 0, "rejected": 3,
                                                      "families": ["safety"], "absorbed": 0}))
    out = on_session_start.on_session_start(roots=roots)
    assert out["context"] and "rejected 3" in out["context"]  # anti-silence beats empty-index None


def test_summary_names_the_run_that_drained(tmp_path):
    # a Stop that drained a dead sibling's queue leaves the dead run's account as last_run;
    # the line has to name it or the next session reads the numbers as its own
    roots = {"global": tmp_path / "g", "project": tmp_path / "p"}
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    (state / "last_run.json").write_text(json.dumps(
        {"run_id": "deadrun", "landed": 1, "rejected": 0, "absorbed": 0, "families": []}))
    line = on_session_start.last_run_summary(roots)
    assert "deadrun" in line and "landed 1" in line


def test_summary_surfaces_read_only_owner_suggestions(tmp_path):
    roots = {"global": tmp_path / "g", "project": tmp_path / "p"}
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    (state / "last_run.json").write_text(json.dumps({
        "run_id": "suggest-run", "landed": 0, "rejected": 0, "suggested": 1,
        "suggestions": [{"owner": "plugin:deploy@market",
                         "suggestion": "Replace deploy-old with deploy-new"}],
    }))

    line = on_session_start.last_run_summary(roots)

    assert "recorded 1 read-only owner suggestion" in line
    assert "plugin:deploy@market" in line
    assert "Replace deploy-old with deploy-new" in line


def test_summary_line_reports_uncategorized_landings(tmp_path):
    # fail-open still has to be visible: a run that landed skills without a category says so
    roots = {"global": tmp_path / "g", "project": tmp_path / "p"}
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    (state / "last_run.json").write_text(json.dumps(
        {"run_id": "r1", "landed": 2, "rejected": 0, "absorbed": 0, "families": [], "uncategorized": 2}))
    line = on_session_start.last_run_summary(roots)
    assert "2" in line and "categor" in line.lower()


def test_summary_line_silent_when_all_categorized(tmp_path):
    roots = {"global": tmp_path / "g", "project": tmp_path / "p"}
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    (state / "last_run.json").write_text(json.dumps(
        {"run_id": "r1", "landed": 2, "rejected": 0, "absorbed": 0, "families": [], "uncategorized": 0}))
    assert "categor" not in on_session_start.last_run_summary(roots).lower()


def test_index_does_not_repeat_a_long_description(tmp_path):
    roots = _roots(tmp_path)
    long = "Use when auditing " + "x" * config.INDEX_DESC_MAX_CHARS
    _seed_desc(roots, "legacy", long)
    ctx = on_session_start.recall_index(roots)
    line = next(ln for ln in ctx.splitlines() if "legacy" in ln)
    assert line == "- legacy [project]"
    assert long not in ctx


def test_index_does_not_repeat_a_fitting_description(tmp_path):
    roots = _roots(tmp_path)
    _seed_desc(roots, "modern", "Use when auditing a repo.")
    ctx = on_session_start.recall_index(roots)
    assert "- modern [project]" in ctx
    assert "Use when auditing a repo." not in ctx


def test_index_leaves_trigger_recall_to_the_native_skill_list(tmp_path):
    roots = _roots(tmp_path)
    trigger = "Use when tracing Claude session JSONL archaeology."
    long = ("Indexes session history and recovery artifacts with a detailed workflow for "
            f"investigation. {trigger}")
    assert len(long) > config.INDEX_DESC_MAX_CHARS
    assert trigger not in long[:config.INDEX_DESC_MAX_CHARS]

    _seed_desc(roots, "legacy-session-history", long)
    ctx = on_session_start.recall_index(roots)
    entries = [line for line in ctx.splitlines() if line.startswith("- ")]

    assert len(entries) == 1
    assert entries[0] == "- legacy-session-history [project]"
    assert trigger not in ctx


def test_index_retention_keeps_layers_distinct_and_counters_unchanged(tmp_path):
    roots = _roots(tmp_path)
    late = ("Deploys a prepared knowledge bundle after checking every prerequisite. "
            "Use when running a deployment pre-sync.")
    _seed_desc(roots, "deployment-pre-sync", late, lvl="project")
    _seed_desc(roots, "iso-date", "Use when formatting an ISO date.", lvl="global")
    for lvl, name in (("project", "deployment-pre-sync"), ("global", "iso-date")):
        data = sidecar.read(lvl, name, roots[lvl])
        data.update(use=3, view=2, patch=1)
        sidecar.write(lvl, name, data, roots[lvl])
    before = {lvl: sidecar.read(lvl, name, roots[lvl])
              for lvl, name in (("project", "deployment-pre-sync"), ("global", "iso-date"))}

    ctx = on_session_start.recall_index(roots)

    assert ctx.count("- deployment-pre-sync [project]") == 1
    assert ctx.count("- iso-date [global]") == 1
    assert "deployment-pre-sync [global]" not in ctx
    assert "iso-date [project]" not in ctx
    after = {lvl: sidecar.read(lvl, name, roots[lvl])
             for lvl, name in (("project", "deployment-pre-sync"), ("global", "iso-date"))}
    assert after == before


def test_index_omits_description_boundaries_and_special_characters(tmp_path):
    roots = _roots(tmp_path)
    exact = "x" * config.INDEX_DESC_MAX_CHARS
    over = "y" * (config.INDEX_DESC_MAX_CHARS + 1)
    special = "Use when handling <xml> & Unicode 雪."
    _seed_desc(roots, "empty", "")
    _seed_desc(roots, "exact", exact)
    _seed_desc(roots, "over", over)
    _seed_desc(roots, "special", special)

    ctx = on_session_start.recall_index(roots)
    entries = {line for line in ctx.splitlines() if line.startswith("- ")}

    assert entries == {
        "- empty [project]",
        "- exact [project]",
        "- over [project]",
        "- special [project]",
    }
    assert exact not in ctx and over not in ctx and special not in ctx


def test_large_index_is_compact_bounded_and_points_to_the_native_list(tmp_path):
    roots = _roots(tmp_path)
    for index in range(150):
        _seed_desc(
            roots,
            f"skill-{index:03d}",
            f"CANARY-D-{index:04d} Use when handling a unique generated task.",
            category="generated",
        )

    ctx = on_session_start.recall_index(roots)

    assert "CANARY-D" not in ctx
    assert "native skill list" in ctx
    assert "more managed skills" in ctx
    assert len(ctx.encode("utf-8")) <= config.SESSION_INDEX_MAX_BYTES


def test_unreadable_skill_metadata_does_not_suppress_valid_entries(tmp_path):
    roots = _roots(tmp_path)
    _seed_desc(roots, "valid", "Use when the other metadata entry is unreadable.")
    bad = skill_store.skill_path("project", "bad-utf8", roots["project"])
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"---\nname: bad-utf8\ndescription: " + bytes([255]) + b"\n---\nRule.\n")
    sidecar.create("project", "bad-utf8", 0, roots["project"])
    skill_store.write_body("project", "bad-sidecar",
                           "---\nname: bad-sidecar\ndescription: Use when broken.\n---\nRule.\n",
                           roots["project"])
    sidecar.path("project", "bad-sidecar", roots["project"]).write_text("[]")

    ctx = on_session_start.recall_index(roots)

    assert "- valid [project]" in ctx
    assert "bad-utf8" not in ctx
    assert "bad-sidecar" not in ctx


def test_unreadable_sidecar_does_not_fail_the_session_start_hook(tmp_path, caplog):
    roots = _roots(tmp_path)
    _seed_desc(roots, "valid", "Use when the other sidecars are unreadable.")
    for name, raw in (("list-sidecar", "[]"), ("brace-sidecar", "{")):
        skill_store.write_body("project", name,
                               f"---\nname: {name}\ndescription: Use when broken.\n---\nRule.\n",
                               roots["project"])
        sidecar.path("project", name, roots["project"]).write_text(raw)

    out = on_session_start.on_session_start(roots=roots)

    assert "project" in out["archived"]
    assert "- valid [project]" in out["context"]
    assert "list-sidecar" not in out["context"]
    assert "brace-sidecar" not in out["context"]
    warnings = [r for r in caplog.records if "skipping skill with unreadable sidecar" in r.getMessage()]
    for name in ("list-sidecar", "brace-sidecar"):
        assert any(r.getMessage().endswith(f"/{name}") for r in warnings)


@pytest.mark.parametrize("override", [
    {"anchor": "5"},
    {"anchor": True},
    {"anchor": 1.5},
    {"use": None},
    {"use": "3"},
    {"use": True},
    {"view": "2"},
    {"view": None},
    {"view": False},
], ids=repr)
def test_wrong_typed_sidecar_counter_does_not_fail_the_session_start_hook(tmp_path, monkeypatch, caplog,
                                                                         override):
    roots = _roots(tmp_path)
    _small_knobs(monkeypatch)
    _set_requests(roots, "project", 20)
    _seed(roots, "a-good-sibling", 0)
    _seed(roots, "bad-counter", 0)
    _seed(roots, "z-good-sibling", 0)
    data = {"created_by": "agent", "anchor": 0, "use": 0, "view": 0}
    data.update(override)
    sidecar.path("project", "bad-counter", roots["project"]).write_text(json.dumps(data))

    out = on_session_start.on_session_start(roots=roots)

    assert sorted(out["archived"]["project"]) == ["a-good-sibling", "z-good-sibling"]
    for name in ("a-good-sibling", "z-good-sibling"):
        assert not layer.symbol_dir("project", name, roots["project"]).exists()
    assert layer.symbol_dir("project", "bad-counter", roots["project"]).exists()
    warnings = [r for r in caplog.records if "skipping skill with unreadable sidecar" in r.getMessage()]
    assert [r.getMessage().endswith("/bad-counter") for r in warnings] == [True]


def test_missing_sidecar_counters_default_to_zero(tmp_path, monkeypatch, caplog):
    roots = _roots(tmp_path)
    _small_knobs(monkeypatch)
    _set_requests(roots, "project", 20)
    _seed(roots, "bare", 0)
    sidecar.path("project", "bare", roots["project"]).write_text(json.dumps({"created_by": "agent"}))

    out = on_session_start.on_session_start(roots=roots)

    assert out["archived"]["project"] == ["bare"]
    assert not [r for r in caplog.records if "unreadable sidecar" in r.getMessage()]


def test_index_suspended_injects_nothing_but_keeps_counting(tmp_path, monkeypatch):
    # the A/B arm E9 needs: the recall index off while every other part of the pipeline — the
    # lifecycle pass, the use/view counters, the last-run summary — behaves identically. Without it
    # the only way to get a no-index arm is to run without the plugin, which also removes the
    # instrument measuring the result.
    roots = _roots(tmp_path)
    _seed_desc(roots, "a-skill", "use when a", category="ops")
    monkeypatch.setattr(config, "INDEX_SUSPENDED", True)
    assert on_session_start.recall_index(roots) is None
    out = on_session_start.on_session_start(roots=roots)
    assert out["context"] is None
    assert "project" in out["archived"]  # lifecycle still ran


def test_index_suspended_still_lets_the_summary_through(tmp_path, monkeypatch):
    # suspending the index must not suppress the anti-silence line: they are separate obligations
    roots = _roots(tmp_path)
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    (state / "last_run.json").write_text(json.dumps(
        {"run_id": "r1", "landed": 1, "rejected": 0, "absorbed": 0, "families": []}))
    monkeypatch.setattr(config, "INDEX_SUSPENDED", True)
    assert "landed 1" in on_session_start.on_session_start(roots=roots)["context"]


def test_index_points_worktree_session_at_remapped_project_skills(tmp_path):
    # a linked worktree's project layer lives in the main checkout, which the host does not scan:
    # the index must say where the skills are, or they are listed but unloadable
    roots = _roots(tmp_path / "main")  # project dir = tmp/main; the worktree sits beside it
    _seed_desc(roots, "a-skill", "use when a")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    ctx = on_session_start.on_session_start({"cwd": str(worktree)}, roots=roots)["context"]
    skills = layer.skills_dir("project", roots["project"]).resolve()
    assert f"open {skills}/<name>/SKILL.md directly when one matches" in ctx


def test_index_no_read_hint_when_session_runs_inside_the_project(tmp_path):
    roots = _roots(tmp_path)
    _seed_desc(roots, "a-skill", "use when a")
    inside = roots["project"].parent / "sub"
    inside.mkdir(parents=True)
    ctx = on_session_start.on_session_start({"cwd": str(inside)}, roots=roots)["context"]
    assert "a-skill" in ctx and "Read " not in ctx


def test_index_no_read_hint_without_project_skills(tmp_path):
    roots = _roots(tmp_path / "main")
    _seed_desc(roots, "g-skill", "use when g", lvl="global")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    ctx = on_session_start.on_session_start({"cwd": str(worktree)}, roots=roots)["context"]
    assert "g-skill" in ctx and "Read " not in ctx


@pytest.mark.skipif(sys.platform == "win32", reason="Windows refuses to create a directory named con")
def test_a_users_skill_with_a_windows_reserved_name_does_not_break_session_start(tmp_path):
    roots = _roots(tmp_path)
    _seed_desc(roots, "foo", "use when testing the index")
    user = roots["project"] / "skills" / "con"
    user.mkdir(parents=True)
    (user / "SKILL.md").write_text("---\nname: con\ndescription: mine\n---\nb")
    out = on_session_start.on_session_start(roots=roots)
    assert "- foo [project]" in out["context"]


def test_child_session_start_touches_nothing(tmp_path, monkeypatch):
    # spawn marks reflector/curator children; their SessionStart fires against the parent's root
    _small_knobs(monkeypatch)
    roots = _roots(tmp_path)
    state = layer.state_dir("project", roots["project"])
    state.mkdir(parents=True, exist_ok=True)
    (state / "last_run.json").write_text(json.dumps({"run_id": "s1-50", "landed": 1, "rejected": 0}))
    _set_requests(roots, "project", 100)
    _seed(roots, "dead", calls=0)  # mature, zero use: a parent SessionStart would archive it
    monkeypatch.setenv(config.CHILD_SESSION_ENV, "1")
    out = on_session_start.on_session_start(roots=roots)
    assert out["context"] is None and out["archived"] == {}
    assert (state / "last_run.json").exists()  # the user still gets the summary
    assert skill_store.exists("project", "dead", roots["project"])
