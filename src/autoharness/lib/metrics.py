"""Runtime health metrics: read-only derivation over the accounts the pipeline already keeps.

metrics.md: continuously answers "is this maintenance layer doing anything" — the lara post-mortem's
core failure was that `calls≈0` went unnoticed for weeks because nothing reported it. Distinct from
eval (offline judgement with a budget): this is per-session bookkeeping already on disk, re-read.

**Observation only.** Nothing here may feed a lifecycle decision — eviction stays with mng's rate
criterion. Changing a metric definition must never change system behavior.

Derived, never newly instrumented: sidecar three-way counters (use/view/patch + reused_gen), the
per-symbol append-only ledger (delete entries carry absorbed_into), the run-level verdict accounts
promoter writes, and the layer request counters. Death causes partition the archived set: absorbed
(merged into an umbrella) / pruned (deliberate retirement) / lifecycle (MNG rate or capacity, which
leaves no delete entry) — merging is shape convergence, not mortality, so the split is load-bearing.

ponytail: window granularity is cumulative-since-creation (mirrors the rate denominator); a rolling
window is deferred with the same open question in mng.md.
"""
import json

from autoharness import config
from autoharness.lib import layer, ledger, sidecar, skill_store, validate


def _live_symbols(lyr, root):
    skills = layer.skills_dir(lyr, root)
    if not skills.exists():
        return []
    names = []
    for path in skills.glob(f"*/{skill_store.SKILL_FILE}"):
        try:
            layer._check_name(path.parent.name)
        except ValueError:
            continue
        if not sidecar.is_agent_created_safe(lyr, path.parent.name, root):
            continue
        card = sidecar.read(lyr, path.parent.name, root)
        if all(type(card.get(key, 0)) is int for key in ("use", "view", "patch", "reused_gen")):
            names.append(path.parent.name)
    return names


def _archived_symbols(lyr, root):
    adir = layer.archive_dir(lyr, root)
    if not adir.exists():
        return []
    names = []
    for path in adir.glob(f"*/{skill_store.SKILL_FILE}"):
        try:
            layer._check_name(path.parent.name)
        except ValueError:
            continue  # unmanaged archive entries must not reach guarded ledger paths
        names.append(path.parent.name)
    return names


def _deaths(lyr, root, names):
    causes = {"absorbed": 0, "pruned": 0, "lifecycle": 0}
    for name in names:
        entries = ledger.read(lyr, name, root, archived=True)
        deletes = [e for e in entries if e.get("action") == "delete"]
        if not deletes:
            causes["lifecycle"] += 1  # archived by MNG: rate/capacity, no intent behind it
        elif deletes[-1].get("absorbed_into"):
            causes["absorbed"] += 1
        else:
            causes["pruned"] += 1
    return causes


def _funnel(lyr, root):
    runs = layer.state_dir(lyr, root) / "runs"
    proposed = landed = 0
    families = {}
    if runs.exists():
        for path in runs.glob("*.json"):
            try:
                run = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue  # a corrupt account never breaks reporting
            if not isinstance(run, dict) or not isinstance(run.get("verdicts", []), list):
                continue
            for v in run.get("verdicts", []):
                if not isinstance(v, dict):
                    continue
                proposed += 1
                if v.get("ok"):
                    landed += 1
                findings = v.get("findings", [])
                if not isinstance(findings, list):
                    continue
                for family in findings:
                    if not isinstance(family, str):
                        continue
                    families[family] = families.get(family, 0) + 1
    return {"proposed": proposed, "landed": landed, "rejected": proposed - landed}, families


def _category(lyr, name, root):
    body = skill_store.read_body(lyr, name, root) or ""
    return (validate._frontmatter(body) or {}).get("category") or "general"


def _by_category(lyr, root, live, cards, requests):
    """Per-category recall, on the layer's own denominator.

    Answers the one question the library-level number cannot: which classes of work are actually
    being pulled and which are dead weight — the only evidence that says whether to keep depositing
    into a category. A category with no uses stays in the report at zero; dropping it would read as
    "no such category" rather than "this one is dead".

    Not the same statistic as the index's demotion ranking (mng.md), which divides by entries rather
    than requests: that one asks what a category earns for the lines it costs, this one asks how
    often it is reached for.
    """
    groups = {}
    for name, card in zip(live, cards, strict=True):
        g = groups.setdefault(_category(lyr, name, root), {"live_symbols": 0, "use_total": 0, "view_total": 0})
        g["live_symbols"] += 1
        g["use_total"] += card.get("use", 0)
        g["view_total"] += card.get("view", 0)
    for g in groups.values():
        g["recall_rate"] = g["use_total"] / requests if requests else 0
        g["view_rate"] = g["view_total"] / requests if requests else 0
    return dict(sorted(groups.items()))


def _layer_metrics(lyr, root):
    from autoharness.lib import counters

    live = _live_symbols(lyr, root)
    cards = [sidecar.read(lyr, name, root) for name in live]
    use_total = sum(c.get("use", 0) for c in cards)
    view_total = sum(c.get("view", 0) for c in cards)
    requests = counters.request_count(lyr, root)
    patched = [c for c in cards if c.get("patch", 0) > 0]
    reused = [c for c in patched if c.get("reused_gen", 0) >= c.get("patch", 0)]
    archived = _archived_symbols(lyr, root)
    funnel, families = _funnel(lyr, root)
    return {
        "live_symbols": len(live),
        "use_total": use_total,
        "view_total": view_total,
        "requests": requests,
        "recall_rate": use_total / requests if requests else 0,
        "view_rate": view_total / requests if requests else 0,
        "used_symbol_share": sum(1 for c in cards if c.get("use", 0)) / len(cards) if cards else 0,
        "archived_total": len(archived),
        "deaths": _deaths(lyr, root, archived),
        "funnel": funnel,
        "reject_families": families,
        "reuse_after_patch": len(reused) / len(patched) if patched else 0,
        "by_category": _by_category(lyr, root, live, cards, requests),
    }


def collect(roots=None):
    roots = roots or {}
    return {lyr: _layer_metrics(lyr, roots.get(lyr)) for lyr in config.active_layers()}
