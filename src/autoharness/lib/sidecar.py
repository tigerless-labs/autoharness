"""per-symbol sidecar: created_by / three-way counters (use / view / patch) / creation anchor / verification.

Single implementation, travels with the symbol directory across layers (promote/archive's mv carries
it, counters included, atomically). Operational metadata goes in the sidecar, not in SKILL.md
frontmatter (protects recall, does not pollute the user's work). created_by:agent is MNG's
membership key + the basis for promoter's "only touch self-produced" check.

Counter split (mng.md, hermes-parity direction C — mirrors Hermes use/view/patch): `use` = real load
via the Skill tool, the only lifecycle-rate numerator; `view` = main-session Read into the managed
dir, observation-only (mixes real consumption with curation browsing, so it only pardons at
graduation review); `patch` = promoter landed an update/patch. `reused_gen` marks the first use
after a patch (Hermes patch_generation pair) — the closest available "the skill helped" signal,
consumed by metrics only. Legacy single-numerator `calls` migrates into `use` on read, once.

Counter bumps hold an exclusive per-symbol lock across the whole read-modify-write, so concurrent
hooks preserve independent use/view/patch increments and the reuse generation.
"""
import json
import logging

from autoharness.lib import atomic, layer, lock

log = logging.getLogger(__name__)

FILENAME = ".sidecar.json"


def path(lyr, name, root=None):
    return layer.symbol_dir(lyr, name, root) / FILENAME


def _migrate(data):
    if "calls" in data:
        data["use"] = data.get("use", 0) + data.pop("calls")
    return data


def read(lyr, name, root=None):
    p = path(lyr, name, root)
    if not p.exists():
        return {}
    return _migrate(json.loads(p.read_text(encoding="utf-8")))


def write(lyr, name, data, root=None):
    atomic.write_text(path(lyr, name, root), json.dumps(data, ensure_ascii=False, indent=2))


def create(lyr, name, anchor, root=None):
    data = {"created_by": "agent", "use": 0, "view": 0, "patch": 0,
            "anchor": int(anchor), "verification": None}
    write(lyr, name, data, root)
    return data


def _bump(lyr, name, key, root=None):
    lock_path = layer.symbol_lock_path(lyr, name, root)
    with lock.file_lock(lock_path):
        data = read(lyr, name, root)
        if not data:
            raise FileNotFoundError(path(lyr, name, root))
        data[key] = data.get(key, 0) + 1
        if key == "use" and data.get("patch", 0) > data.get("reused_gen", 0):
            data["reused_gen"] = data["patch"]  # first use after a patch = reuse-after-improvement
        write(lyr, name, data, root)
    return data[key]


def bump_use(lyr, name, root=None):
    return _bump(lyr, name, "use", root)


def bump_view(lyr, name, root=None):
    return _bump(lyr, name, "view", root)


def bump_patch(lyr, name, root=None):
    return _bump(lyr, name, "patch", root)


def credit(lyr, name, *, use=0, view=0, root=None):
    """Add counts earned elsewhere to a live symbol, under the same lock the bumps take."""
    if not (use or view):
        return
    lock_path = layer.symbol_lock_path(lyr, name, root)
    with lock.file_lock(lock_path):
        data = read(lyr, name, root)
        if not data:
            return
        data["use"] = data.get("use", 0) + use
        data["view"] = data.get("view", 0) + view
        write(lyr, name, data, root)


def is_agent_created(lyr, name, root=None):
    return read(lyr, name, root).get("created_by") == "agent"


# A sidecar that is missing pieces, truncated, or not a JSON object must not take a hook down.
UNREADABLE_ERRORS = (OSError, UnicodeError, ValueError, TypeError, AttributeError)


def is_agent_created_safe(lyr, name, root=None):
    """is_agent_created, but an unreadable or malformed sidecar counts as "not agent-created".

    Callers that only sort skills into writable (agent-created) and read-only (hand-written) share
    this one predicate, so a skill lands in exactly one of the two lists. Treating a broken sidecar
    as hand-written is the safe side: the promoter refuses to modify such a skill anyway.
    """
    try:
        return is_agent_created(lyr, name, root)
    except UNREADABLE_ERRORS:
        log.warning("treating skill with unreadable sidecar as hand-written: %s/%s", lyr, name)
        return False
