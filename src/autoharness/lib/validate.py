"""Six deterministic linter classes, run over the in-memory shaped result (final full text + intent), no LLM call (fast, precise, injection-proof).

The six classes (validate-store §Validate): safety skills_guard / structure #416 / LED present /
content complete / global repo-agnostic / self-produced tag (only touch self-produced). Produces a
verdict {ok, findings:[(family, detail)]}; non-empty findings = reject. create is exempt from the
"self-produced" check (its tag is stamped after all six classes pass, by promoter).

When base_dir is given, the #416 "referenced .py syntax" check is added (a referenced, existing .py
must parse), plus the subfile-reference check: a whitelisted-dir path mentioned in the body must be
carried in the intent's `files` or already live under base_dir. target_is_agent_created is passed in
by promoter after reading the sidecar; on create it is None and exempt. When body=None (delete /
remove_file shape to no body change), the four body-dependent classes (safety/structure/complete/
global) are skipped, leaving the LED + self-produced checks — remove_file adds its path gate
(check_remove_path: subfile whitelist + evidence-slice deny).

folder-skill `files` (relative path → content) gets its own `files` family (check_files: shape, path
gate via layer.check_subfile, count/size caps) + the pointer rule (every carried subfile must be
referenced in the body) + per-subfile safety and global scans — otherwise subfiles would be a trivial
bypass of both gates. Promoter-materialized `references/evidence-*` slices are off-limits to intents
in both directions: carrying one in `files` and removing one via remove_file are rejected.

When base_dir is present, `_skill_ptr_findings` also resolves backticked cross-skill pointers (cue
see/per/follow or an .archive/ name) against the two-layer store (`skill_store.find`), so a
misremembered skill name is rejected at the gate instead of dangling in a landed skill. The promoter
retries a same-run dependent only after its target actually lands, so a rejected target cannot create
a false exemption.
"""
import ast
import os
import re

from autoharness import config
from autoharness.lib import layer, redact, skill_store, skills_guard

# A malformed first closing delimiter must not be skipped in favor of a later body rule.
_FRONTMATTER = re.compile(r"\A---\r?\n((?:(?!^---).)*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
_PLACEHOLDER = re.compile(r"\b(TODO|FIXME|XXX):|<(?:TODO|FIXME|XXX|TBD|PLACEHOLDER|REPLACE[_ ]?ME|INSERT[_ ]?HERE|FILL[_ ]?IN)>")
_ABS_PATH = re.compile(r"(?:/home/|/Users/|/root/)[^\s`)\]]+|[A-Za-z]:\\[^\s`)\]]+")
# not after ":" -- a URL (https://host/tool.py) names a remote file, not a path under the skill dir
_PY_REF = re.compile(r"(?<![\w./:-])[\w./-]+\.py")
_SUBFILE_REF = re.compile(r"(?<![A-Za-z0-9_./-])(?:\./)?(?:{})/[A-Za-z0-9._/-]+".format("|".join(layer.SUBFILE_DIRS)))
_MODIFY = ("update", "patch", "remove_file", "delete")
# description-as-trigger proxy: a firing description names WHEN to use it ("use when …") or lists a
# literal phrase the user would type (quoted). A bare topic-label has neither and never fires.
_QUOTED_PHRASE = re.compile(r'"[^"]+"|\'[^\']+\'|`[^`]+`')
_WHEN = re.compile(r"(?i)\bwhen")
# cross-skill pointers: a kebab-case name (`regression-test-proves-the-bug`) the reflector wrote back.
# Recall only loads skills, so "see `some-name`" into a nonexistent one is a dangling pointer a
# session follows to nothing. The cue (see/per/follow within a few words) keeps ordinary code spans
# (`docker-compose`, `gh-cli`) out; when no cue is present, an .archive/ name is enough signal — it
# names a skill that once existed, the exact mark of a reflector referencing history it misremembers.
_SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)+")
_SKILL_CUE = re.compile(r"(?i)\b(?:see|per|follow)\b[^\n`]{0,40}$")
_USE_WHEN = re.compile(r"(?i)\buse\s+when\b")


def trigger_cue_start(text):
    """Return the first cue boundary, using the same proxy as description validation."""
    matches = [match for pattern in (_USE_WHEN, _WHEN, _QUOTED_PHRASE)
               if (match := pattern.search(text))]
    return min((match.start() for match in matches), default=None)


def _has_cue(text):
    return trigger_cue_start(text) is not None


def _block_scalar(lines, start, parent_indent, header):
    """Decode a flat string field's YAML literal/folded scalar, not a general YAML document."""
    modifiers = header.split("#", 1)[0].strip()[1:]
    explicit = next((int(ch) for ch in modifiers if ch.isdigit()), None)
    end = start
    while end < len(lines) and (not lines[end].strip(" ")
                                or len(lines[end]) - len(lines[end].lstrip(" ")) > parent_indent):
        end += 1
    raw = lines[start:end]
    first = next((i for i, line in enumerate(raw) if line.strip(" ")), None)
    indent = parent_indent + explicit if explicit else (
        len(raw[first]) - len(raw[first].lstrip(" ")) if first is not None else max([parent_indent + 1, *(len(line) for line in raw)])
    )
    if explicit is None and first is not None and any(len(line) > indent for line in raw[:first]):
        raise ValueError("leading empty scalar line exceeds detected indentation")
    for offset, line in enumerate(raw):
        if (line.lstrip(" ").startswith("#")
                and len(line) - len(line.lstrip(" ")) < indent):
            raw, end = raw[:offset], start + offset
            break  # a dedented trailing comment is outside the scalar
    content = []
    for line in raw:
        if line.strip(" ") and len(line) - len(line.lstrip(" ")) < indent:
            raise ValueError("block scalar line is less indented than its content")
        content.append(line[indent:] if len(line) >= indent else "")
    chunks, index = [], 0
    while index < len(content):
        line = content[index]
        if not line:
            chunks.append("\n")
            index += 1
            continue
        chunks.append(line)
        following = index + 1
        while following < len(content) and not content[following]:
            following += 1
        if (header[0] == ">" and following < len(content)
                and not line.startswith((" ", "\t"))
                and not content[following].startswith((" ", "\t"))):
            chunks.append(" " if following == index + 1 else "\n" * (following - index - 1))
        else:
            chunks.append("\n" * (following - index))
        index = following
    value = "".join(chunks)
    if "-" in modifiers:
        value = value.rstrip("\n")
    elif "+" not in modifiers:
        value = value.rstrip("\n")
        if value:
            value += "\n"
    return value, end


def _frontmatter(body):
    """Read flat string fields: plain/quoted values and YAML literal/folded block scalars."""
    m = _FRONTMATTER.match(body)
    if not m:
        return None
    fm = {}
    lines = (m.group(1) + "\n").splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        s = line.strip()
        if not s or s.startswith("#") or ":" not in line:
            continue
        if line[0] in " \t":
            continue  # nested mapping or wrapped scalar line: not a top-level field of the skill
        key, value = line.split(":", 1)
        v = value.strip()
        if re.fullmatch(r"[>|](?:[1-9][-+]?|[-+][1-9]?)?(?:[ \t]+#.*)?", v):
            try:
                v, index = _block_scalar(lines, index, len(line) - len(line.lstrip(" ")), v)
            except ValueError:
                return None
        elif len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        fm[key.strip()] = v
    return fm


def _body_lines(body):
    """Non-blank body lines, frontmatter excluded — the altitude proxy."""
    m = _FRONTMATTER.match(body)
    rest = body[m.end():] if m else body
    return sum(1 for ln in rest.splitlines() if ln.strip())


def description_findings(desc):
    """Description is the host's recall key. Over-length truncates; a cue-less label never fires."""
    findings = []
    if len(desc) > config.INDEX_DESC_MAX_CHARS:
        findings.append(("description",
                         f"description is {len(desc)} chars — a new skill must fit the "
                         f"{config.INDEX_DESC_MAX_CHARS}-char index budget (one sentence, trigger "
                         f"first, ends with a period). The session-start index truncates longer "
                         f"descriptions to {config.INDEX_DESC_MAX_CHARS - 3} chars + '...', which "
                         "destroys the routing signal. Move the detail into the body"))
    if not _has_cue(desc):
        findings.append(("trigger",
                         "description has no trigger cue: add 'use when …' and/or a literal phrase "
                         "the user would type — an abstract topic-label never fires"))
    return findings


def name_findings(action, name, body):
    """Keep the filesystem identity, frontmatter identity, and configured prefix aligned."""
    findings = []
    if action == "create" and config.SKILL_PREFIX and not str(name or "").startswith(config.SKILL_PREFIX):
        findings.append(("prefix", f"skill name must start with {config.SKILL_PREFIX!r}, e.g. "
                                   f"{config.SKILL_PREFIX}{name}"))
    if action in ("create", "update") and isinstance(body, str):
        declared = (_frontmatter(body) or {}).get("name")
        if declared and declared != name:
            findings.append(("structure", f"frontmatter name {declared!r} must equal the skill name {name!r}"))
    return findings


def _evidence_slice_denied(rel):
    if rel.startswith(layer.EVIDENCE_PREFIX):
        return [("files", f"{rel}: promoter-materialized evidence slices are off-limits to intents")]
    return []


def check_remove_path(rel):
    try:
        layer.check_subfile(rel)
    except ValueError as exc:
        return [("files", str(exc))]
    return _evidence_slice_denied(rel)


def check_files(files, *, base_dir=None, creating=False):
    """Carried subfiles. Only a name being created (a create, or a file not yet in base_dir) is held to
    the new-name limits; an existing legacy file must stay updatable."""
    if files is None:
        return []
    if not isinstance(files, dict):
        return [("files", "files must be a map of relative path -> content")]
    findings = []
    if len(files) > config.STAGE_MAX_FILES:
        findings.append(("files", f"more than {config.STAGE_MAX_FILES} subfiles"))
    total = 0
    for rel, content in files.items():
        try:
            layer.check_subfile(rel, new=creating or (base_dir is not None and not (base_dir / rel).exists()))
        except ValueError as exc:
            findings.append(("files", str(exc)))
            continue
        if not isinstance(content, str):
            findings.append(("files", f"{rel}: content must be a string"))
            continue
        findings += _evidence_slice_denied(rel)
        size = len(content.encode("utf-8"))
        total += size
        if size > config.STAGE_MAX_FILE_BYTES:
            findings.append(("files", f"{rel} exceeds {config.STAGE_MAX_FILE_BYTES} bytes"))
    if total > config.STAGE_MAX_FILES_TOTAL_BYTES:
        findings.append(("files", f"subfiles exceed {config.STAGE_MAX_FILES_TOTAL_BYTES} bytes total"))
    return findings


def _backtick_spans(text):
    """Balanced backtick code spans; an unmatched/escaped opener is ordinary prose."""
    ticks = list(re.finditer(r"`+", text))
    spans, index = [], 0
    while index < len(ticks):
        opener = ticks[index]
        prefix = text[:opener.start()]
        if (len(prefix) - len(prefix.rstrip("\\"))) % 2:
            index += 1
            continue
        closer = next((i for i in range(index + 1, len(ticks))
                       if ticks[i].group() == opener.group()), None)
        if closer is None:
            index += 1
            continue
        spans.append((opener.end(), ticks[closer].start()))
        index = closer + 1
    return spans


def _archived_name(name, roots):
    return any((layer.archive_dir(lyr, roots.get(lyr)) / name).is_dir()
               for lyr in config.active_layers())


def _skill_ptr_findings(body, roots, exempt_names):
    """Backticked pointers into the handoff graph (issue #305: a reflector-typoed skill name lands
    and stays, ten days eighty requests, until a human reads it). Name-shaped spans carrying the
    cross-skill cue, or matching an .archive/ name, must resolve with the same cross-layer find the
    promoter routes updates through; ambiguity (live in both layers) is a real pointer. Names the
    caller explicitly exempts only the skill's own name; same-run dependencies are retried by the
    promoter after their targets actually land."""
    findings = []
    cue_room = 49  # chars before the opening tick (excluded here): a few words, not a paragraph scan
    for start, end in _backtick_spans(body):
        name = body[start:end]
        if not _SKILL_NAME.fullmatch(name):
            continue
        text = body[max(0, start - cue_room):start - 1]
        if not _SKILL_CUE.search(text) and not _archived_name(name, roots):
            continue
        if name in exempt_names:
            continue
        try:
            live = skill_store.find(name, roots)
        except ValueError:
            live = "ambiguous"  # same name live in both layers: it exists, routing is find's error
        if live is None:
            findings.append(("structure", f"referenced skill {name} does not exist"))
    return findings


def subfile_references(body, *, base_dir, files=None):
    """Resolve terminal prose punctuation against contextual paths for all consumers."""
    base = base_dir.resolve()
    code_spans, seen_refs = _backtick_spans(body), set()
    for match in _SUBFILE_REF.finditer(body):
        ref = match.group().removeprefix("./")
        in_code = any(start <= match.start() < end for start, end in code_spans)
        if not (base_dir / ref).resolve().is_relative_to(base):
            continue
        if (not in_code and ref.endswith(".") and ref not in (files or {})
                and (os.name == "nt" or not (base_dir / ref).is_file())):
            plain = ref.rstrip(".")
            candidate = base_dir / plain
            if candidate.resolve().is_relative_to(base) \
                    and (plain in (files or {}) or candidate.is_file()):
                ref = plain
        if ref not in seen_refs:
            seen_refs.add(ref)
            yield ref


def _structure(body, base_dir, files=None, roots=None, exempt_names=()):
    findings = []
    fm = _frontmatter(body)
    if fm is None:
        findings.append(("structure", "missing/invalid frontmatter"))
        return findings
    if not fm.get("name"):
        findings.append(("structure", "missing name"))
    if not fm.get("description"):
        findings.append(("structure", "missing description"))
    if "category" in fm:  # open set; single safe segment; grouping key for the self-injected index only
        cat = fm["category"]
        if "/" in cat or not layer._SAFE_NAME.match(cat or ""):
            findings.append(("category",
                             f"category {cat!r} must be a single safe segment (letters/digits/._-)"))
    if base_dir is not None:
        base = base_dir.resolve()
        for ref in set(_PY_REF.findall(body)):
            f = base_dir / ref
            if not f.resolve().is_relative_to(base):
                findings.append(("structure", f"referenced {ref} escapes the skill directory"))
                continue
            source = (files or {}).get(ref)
            if isinstance(source, str) or f.is_file():
                try:
                    ast.parse(
                        source if isinstance(source, str) else f.read_text(encoding="utf-8")
                    )
                except SyntaxError as exc:
                    findings.append(("structure", f"referenced {ref} has syntax error: {exc}"))
                except UnicodeError as exc:
                    findings.append(("structure", f"referenced {ref} could not be read: {exc}"))
                except OSError as exc:
                    # A live referenced file can become temporarily unreadable after is_file().
                    # Preserve the original exception type for callers, but distinguish this read
                    # failure from a permanently unlandable intent (bad name/path/permissions).
                    exc._autoharness_retryable_read = True
                    raise
        for ref in subfile_references(body, base_dir=base_dir, files=files):
            if ref not in (files or {}) and not (base_dir / ref).is_file():
                findings.append(("structure", f"referenced {ref} neither carried in intent nor live"))
        findings += _skill_ptr_findings(body, roots or {}, exempt_names)
    for rel in files or {}:
        if isinstance(rel, str):
            pointer = re.compile(r"(?<![A-Za-z0-9_./-])(?:\./|\$\{CLAUDE_SKILL_DIR\}/)?" + re.escape(rel) + r"(?![A-Za-z0-9_/-])(?!\.[A-Za-z0-9_])")
            if not pointer.search(body):
                findings.append(("structure", f"carried subfile {rel} not referenced in SKILL.md body"))
    return findings


def structure(body, files=None):
    return _structure(body, None, files)


def validate(intent, body, *, target_is_agent_created=None, repo_name=None, base_dir=None,
             skill_roots=None):
    findings = name_findings(intent.get("action"), intent.get("name"), body)
    files = intent.get("files")
    if files is not None and not isinstance(files, dict):
        findings += check_files(files)
        files = None
    if body is not None and not isinstance(body, str):
        findings.append(("structure", "body must be a string"))
        body = None

    if body is not None:
        guard = skills_guard.scan(body)
        if guard:
            findings.append(("safety", guard))
        secrets = redact.secret_hits(body)
        if secrets:
            findings.append(("secret", secrets))

        findings += _structure(body, base_dir, files, roots=skill_roots,
                               exempt_names={intent.get("name")})
        findings += check_files(files, base_dir=base_dir, creating=intent.get("action") == "create")

        if _PLACEHOLDER.search(body):
            findings.append(("completeness", "contains TODO/placeholder"))
        if _body_lines(body) == 0:
            findings.append(("completeness", "skill body is empty"))

        # altitude: create/update author the full body, so this is where rule-level is set. patch is a
        # delta to a live skill -- capping it would strand existing over-long skills (can't even fix them).
        if intent.get("action") in ("create", "update"):
            n = _body_lines(body)
            if n > config.SKILL_BODY_MAX_LINES:
                findings.append(("altitude",
                                 f"body is {n} non-blank lines (> {config.SKILL_BODY_MAX_LINES}); "
                                 "state the rule, move detail to references/"))
            desc = (_frontmatter(body) or {}).get("description")
            if desc:  # absence is already caught by the structure check
                findings += description_findings(desc)

        contents = [v for v in (files or {}).values() if isinstance(v, str)]
        for content in contents:
            guard = skills_guard.scan(content)
            if guard:
                findings.append(("safety", guard))
            secrets = redact.secret_hits(content)
            if secrets:
                findings.append(("secret", secrets))

        if intent.get("level") == "global":
            markers = _ABS_PATH.findall(body)
            for content in contents:
                markers += _ABS_PATH.findall(content)
            if repo_name and (repo_name in body or any(repo_name in c for c in contents)):
                markers.append(repo_name)
            if markers:
                findings.append(("global_repo_agnostic", markers))

    if intent.get("action") == "remove_file":
        findings += check_remove_path(intent.get("path"))

    if any(not isinstance(intent.get(field), str) or not intent[field].strip()
           for field in ("reason", "evidence")):
        findings.append(("led", "intent missing reason/evidence"))

    if intent.get("action") in _MODIFY and target_is_agent_created is not True:
        findings.append(("self_produced", "target live skill not created_by:agent"))
    elif intent.get("action") == "create" and target_is_agent_created is False:
        findings.append(("self_produced", "create would overwrite a skill not created_by:agent"))

    return {"ok": not findings, "findings": findings}
