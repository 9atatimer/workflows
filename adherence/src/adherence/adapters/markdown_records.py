"""adapters/markdown_records.py -- RecordsPort over markdown-it-py.

Reads the design and architecture records the declaration names, through
RepositoryPort at the target, and parses them as markdown shaped like
DESIGN.ARCH-ADHERENCE.md: the Behaviors table and the Domain Language of
the design; the use-case surface, with the signatures it gives, and the
seam list of the architecture record (ARCHITECTURE.ARCH-ADHERENCE.md,
Module map); and the tech radar the declaration's [radar] table names,
each entry under the ring heading it sits in. A record is data: it is
parsed, never rendered or followed. The adapter compares the Deadline to
its own clock and answers TimedOut rather than overrun it.
"""

from __future__ import annotations

import posixpath
import re
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace

from markdown_it import MarkdownIt
from markdown_it.token import Token

from adherence.domain.deadline import Deadline, TimedOut
from adherence.domain.declaration import Declaration
from adherence.domain.model import Parameter, Signature
from adherence.domain.records import (
    Behavior,
    DesignRecords,
    Radar,
    RadarEntry,
    RecordsUnavailable,
    Ring,
    Seam,
    SeamKind,
    SurfaceRow,
    Term,
    UseCase,
)
from adherence.domain.target import Base, Head
from adherence.ports.repository import Absent, Refused, RepositoryPort

# --- Constants ---------------------------------------------------------------

BEHAVIORS = "Behaviors"
DOMAIN_LANGUAGE = "Domain Language"
SURFACE = "Use-case surface"
SEAMS = "Seams"
SECTIONS = (BEHAVIORS, DOMAIN_LANGUAGE, SURFACE, SEAMS)
# A heading names a section when its first words, markup dropped and case
# folded, are the section's: `### **Behaviors** (v2)` is the Behaviors.
HEADING_WORD = re.compile(r"[\w-]+")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
SIGNATURE = re.compile(
    r"(?P<name>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\((?P<parameters>.*)\)"
    r"\s*(?:->\s*(?P<returns>.+))?",
    re.DOTALL,
)
# A Kind cell names a seam's kind first; any other cell is no seam.
SEAM_KINDS = (
    ("port", SeamKind.PORT),
    ("policy", SeamKind.POLICY),
    ("parameter", SeamKind.PARAMETER),
)
# A surface row's behavior cell may name design behaviors by id: "AL1,
# AL2", "MD1 A Hook vetoes a sale"; each id is a row of its own.
BEHAVIOR_ID = re.compile(r"[A-Z]{1,4}\d+[a-z]?(?![\w-])")
# A use-case cell that says the row is the use case of the row above.
SAME_USE_CASE = re.compile(r"\(?\s*same\b", re.IGNORECASE)
# A use-case cell naming another row's: "(EV5's function)", "(RR1's use
# case; ...)"; a behavior cell ending in its id: "Borrow at the House (B3)".
# A use-case cell that leads with another row's id names that row's use
# case: "(EV5's function)", "(RR4 and RR5's use case)", "(RR1 on the new
# Journey)", "(same as RR2)"; the first id named is the one taken.
ROW_REFERENCE = re.compile(r"\(?\s*(?:same\s+as\s+)?([A-Z]{1,4}\d+[a-z]?)(?![\w-])")
# A dotted name on a capitalized owner, `Owner.name`, names a use case
# qualified by its owner, as a span or called in plain text
# (ExecuteTrip.arrive(); a lower-case `os.path` or `config.toml` never does.
OWNED = re.compile(r"[A-Z]\w*\.[A-Za-z_]\w*")
PLAIN_CALL = re.compile(r"\b([A-Z]\w*\.[A-Za-z_]\w*)\(")
TRAILING_ID = re.compile(r"\(\s*([A-Z]{1,4}\d+[a-z]?)\s*\)\s*$")
# The columns a Behaviors table may give a row's scenario in.
CLAUSES = ("given", "when", "then")
OPENERS = "([{"
CLOSERS = ")]}"
KEYWORD_ONLY_MARKER = "*"
POSITIONAL_ONLY_MARKER = "/"
NAMES_NONE = "the declaration names no design record"
NAMES_NO_RADAR = "the declaration names no radar"
# A heading opens a ring when its first word, case folded, is the ring's.
RINGS = {ring.value.casefold(): ring for ring in Ring}

# --- Pure helpers ------------------------------------------------------------


def _passed(deadline: Deadline | None, now: float) -> bool:
    return deadline is not None and deadline.epoch_seconds <= now


def _line(token: Token) -> int:
    """The 1-based line a block token starts on."""
    return token.map[0] + 1 if token.map else 0


def _section_named(heading: str) -> str | None:
    """The section a heading's plain text names, or None."""
    words = HEADING_WORD.findall(heading.casefold())
    return next(
        (
            section
            for section in SECTIONS
            if (wanted := HEADING_WORD.findall(section.casefold()))
            == words[: len(wanted)]
        ),
        None,
    )


def _level(heading_open: Token) -> int:
    return int(heading_open.tag[1:])


def _sections(tokens: Sequence[Token]) -> dict[str, list[Token]]:
    """Each section's tokens, by the section its heading names at any level:
    a section runs to the next heading as high as its own, and holds the
    deeper headings inside it."""
    sections: dict[str, list[Token]] = {}
    current: list[Token] | None = None
    level = 0
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            named = _section_named(_plain(tokens[index + 1]))
            if named is not None:
                current, level = sections.setdefault(named, []), _level(token)
                continue
            if _level(token) <= level:
                current, level = None, 0
        if current is not None:
            current.append(token)
    return sections


def _plain(inline: Token) -> str:
    """An inline token's text as read: code spans by their content, breaks
    as spaces, markup dropped, whitespace collapsed."""
    parts = [
        child.content if child.type in {"text", "code_inline"} else " "
        for child in inline.children or []
        if child.type in {"text", "code_inline", "softbreak", "hardbreak"}
    ]
    return " ".join("".join(parts).split())


def _code_spans(inline: Token) -> list[str]:
    return [c.content for c in inline.children or [] if c.type == "code_inline"]


def _rows(tokens: Sequence[Token]) -> list[tuple[int, list[Token]]]:
    """Every body row of every table among the tokens: its line and its
    cells' inline tokens."""
    rows: list[tuple[int, list[Token]]] = []
    in_body = False
    for token in tokens:
        if token.type in {"tbody_open", "tbody_close"}:
            in_body = token.type == "tbody_open"
        elif in_body and token.type == "tr_open":
            rows.append((_line(token), []))
        elif in_body and token.type == "inline" and rows:
            rows[-1][1].append(token)
    return rows


def _headed_rows(
    tokens: Sequence[Token],
) -> list[tuple[tuple[str, ...], int, list[Token]]]:
    """Every body row of every table, as `_rows` reads it, with its table's
    header cells, plain and case folded."""
    rows: list[tuple[tuple[str, ...], int, list[Token]]] = []
    header: list[str] = []
    part = ""
    for token in tokens:
        if token.type in {"thead_open", "tbody_open"}:
            part = token.type
            if part == "thead_open":
                header = []
        elif token.type in {"thead_close", "tbody_close"}:
            part = ""
        elif part == "thead_open" and token.type == "inline":
            header.append(_plain(token).casefold())
        elif part == "tbody_open" and token.type == "tr_open":
            rows.append((tuple(header), _line(token), []))
        elif part == "tbody_open" and token.type == "inline" and rows:
            rows[-1][2].append(token)
    return rows


def _split_top_level(text: str) -> list[str]:
    """The text split at every comma outside brackets."""
    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char in OPENERS:
            depth += 1
        elif char in CLOSERS:
            depth = max(depth - 1, 0)
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def _parameter(text: str, keyword_only: bool) -> Parameter:
    """One parameter as a signature writes it: `name: annotation = default`."""
    head, equals, _default = text.partition("=")
    name, colon, annotation = head.partition(":")
    return Parameter(
        name.strip(),
        annotation.strip() if colon else None,
        keyword_only,
        bool(equals),
    )


def signature_of(code: str) -> tuple[str, Signature] | None:
    """The use case's name and signature a code span states, or None when it
    states none."""
    match = SIGNATURE.fullmatch(code.strip())
    if match is None:
        return None
    parameters: list[Parameter] = []
    keyword_only = False
    for part in _split_top_level(match.group("parameters")):
        if part == KEYWORD_ONLY_MARKER:
            keyword_only = True
        elif part != POSITIONAL_ONLY_MARKER:
            parameters.append(_parameter(part, keyword_only))
    returns = match.group("returns")
    return match.group("name"), Signature(
        tuple(parameters), returns.strip() if returns else None
    )


def _use_case_in(spans: Sequence[str], text: str, known: Collection[str]) -> str | None:
    """The use case a use-case cell names: the first span that is a
    signature or a use case the surface gives one; else the first bare
    name; else, only as a fallback, a dotted name on a capitalized owner,
    in a span or called in the text (`AlleyRules.destination`); a file
    name or a module path (`config.toml`, `os.path`) is never one."""
    for code in spans:
        stated = signature_of(code)
        if stated is not None:
            return stated[0]
        if code.strip() in known:
            return code.strip()
    bare = next((c.strip() for c in spans if IDENTIFIER.fullmatch(c.strip())), None)
    if bare is not None:
        return bare
    dotted = next((c.strip() for c in spans if OWNED.fullmatch(c.strip())), None)
    if dotted is not None:
        return dotted
    call = PLAIN_CALL.search(text)
    return call.group(1) if call else None


def _scenario(header: Sequence[str], cells: Sequence[Token]) -> str:
    """A behavior row's Given / When / Then: its Given, When and Then
    columns joined as one sentence when the table has them, else its second
    cell as written."""
    columns = [header.index(c) if c in header else len(cells) for c in CLAUSES]
    if all(index < len(cells) for index in columns):
        return ", ".join(
            f"{c.capitalize()} {_plain(cells[i])}"
            for c, i in zip(CLAUSES, columns, strict=True)
        )
    return _plain(cells[1])


def _behaviors(path: str, tokens: Sequence[Token]) -> tuple[Behavior, ...]:
    """Each Behaviors row: named by its first cell (a title or an id), its
    scenario as `_scenario` reads it."""
    return tuple(
        Behavior(_plain(cells[0]), _scenario(header, cells), path, line)
        for header, line, cells in _headed_rows(tokens)
        if len(cells) >= 2
    )


def _term(inline: Token) -> str | None:
    """The term a Domain Language item defines: its leading strong text."""
    children = [c for c in inline.children or [] if c.type != "text" or c.content]
    if len(children) < 3 or children[0].type != "strong_open":
        return None
    name = children[1].content.strip().rstrip(".").strip()
    return name or None


def _terms(path: str, tokens: Sequence[Token]) -> tuple[Term, ...]:
    return tuple(
        Term(name, path, _line(token))
        for token in tokens
        if token.type == "inline" and (name := _term(token)) is not None
    )


def _ids_of(name: str) -> tuple[str, ...]:
    """The ids a behavior's name or a row's cell carries: a leading "MD1",
    a trailing "(B3)"."""
    leading = BEHAVIOR_ID.match(name)
    trailing = TRAILING_ID.search(name)
    return tuple(
        dict.fromkeys(
            found
            for found in (
                leading.group() if leading else None,
                trailing.group(1) if trailing else None,
            )
            if found
        )
    )


def _behavior_ids(cell: str) -> list[tuple[str, tuple[str, ...]]]:
    """The behaviors a surface row's behavior cell names, each with its ids:
    a cell leading with two or more ids ("AL1, AL2", "S1 ...; S6 ...",
    split at a comma or a semicolon outside brackets) names each id alone;
    any other names the one behavior of its full text, its ids kept as keys
    (Issue#960)."""
    parts = _split_top_level(cell.replace(";", ","))
    ids = [m.group() for part in parts if (m := BEHAVIOR_ID.match(part))]
    if len(ids) > 1 and BEHAVIOR_ID.match(parts[0]):
        return [(i, (i,)) for i in ids]
    return [(cell, _ids_of(cell))]


_ReadRow = tuple[int, list[tuple[str, tuple[str, ...]]], str, str | None]


def _read_rows(path: str, tokens: Sequence[Token]) -> list[_ReadRow]:
    """Each surface row as read: its line, the behaviors its cell names with
    their ids, its use-case cell's text, and the use case that cell names."""
    known = {u.name for u in _use_cases(path, tokens)}
    return [
        (
            line,
            _behavior_ids(_plain(cells[0])),
            _plain(cells[1]),
            _use_case_in(_code_spans(cells[1]), _plain(cells[1]), known),
        )
        for line, cells in _rows(tokens)
        if len(cells) >= 2
    ]


def _by_id(read: Sequence[_ReadRow], use_cases: Sequence[str | None]) -> dict[str, str]:
    """Each behavior id a row names, to that row's use case, where it has one."""
    return {
        i: u
        for (_, names, _, _), u in zip(read, use_cases, strict=True)
        if u
        for _, ids in names
        for i in ids
    }


def _surface(path: str, tokens: Sequence[Token]) -> tuple[SurfaceRow, ...]:
    """Each surface row, one per behavior its cell names; a row whose
    use-case cell says it is the same use case names that of the nearest
    row above that names one, and a row naming another row's function or
    use case ("(EV5's function)") names that row's, through any chain of
    such references."""
    read = _read_rows(path, tokens)
    named = _by_id(read, [use_case for *_, use_case in read])
    resolved: list[str | None] = []
    for _ in range(len(read)):  # a reference may name a referring row
        resolved = _resolved(read, named)
        grown = _by_id(read, resolved)
        if grown == named:
            break
        named = grown
    return tuple(
        SurfaceRow(name, use_case, path, line, ids=ids)
        for (line, names, _, _), use_case in zip(read, resolved, strict=True)
        for name, ids in names
    )


def _resolved(
    read: Sequence[_ReadRow],
    named: dict[str, str],
) -> list[str | None]:
    """Each read row's use case: the row it names by id, the nearest row
    above naming one when it says it is the same, else its own."""
    found: list[str | None] = []
    above: str | None = None
    for _, _, text, stated in read:
        referred = ROW_REFERENCE.match(text)
        if referred is not None:
            use_case = named.get(referred.group(1))
        elif SAME_USE_CASE.match(text):
            use_case = above
        else:
            use_case = stated
        above = use_case or above
        found.append(use_case)
    return found


def _use_cases(path: str, tokens: Sequence[Token]) -> tuple[UseCase, ...]:
    """Every signature the surface states, in its table or its prose; the
    first stated for a name is that use case's."""
    found: dict[str, UseCase] = {}
    for token in tokens:
        if token.type != "inline":
            continue
        for code in _code_spans(token):
            stated = signature_of(code)
            if stated is not None and stated[0] not in found:
                name, signature = stated
                found[name] = UseCase(name, signature, path, _line(token))
    return tuple(found.values())


def _seam_kind(cell: Token) -> SeamKind | None:
    kind = _plain(cell).lower()
    return next((k for word, k in SEAM_KINDS if kind.startswith(word)), None)


def _seams(path: str, tokens: Sequence[Token]) -> tuple[Seam, ...]:
    seams: list[Seam] = []
    for line, cells in _rows(tokens):
        if len(cells) < 3:
            continue
        names = _code_spans(cells[1])
        kind = _seam_kind(cells[2])
        if names and kind is not None:
            seams.append(Seam(names[0].strip(), kind, path, line))
    return tuple(seams)


def parse_records(
    *, design_path: str, design: str, architecture_path: str, architecture: str
) -> DesignRecords:
    """The DesignRecords two records' markdown states."""
    parser = MarkdownIt("commonmark").enable("table")
    stated = _sections(parser.parse(design))
    surfaced = _sections(parser.parse(architecture))
    return DesignRecords(
        seams=_seams(architecture_path, surfaced.get(SEAMS, [])),
        behaviors=_behaviors(design_path, stated.get(BEHAVIORS, [])),
        domain_language=_terms(design_path, stated.get(DOMAIN_LANGUAGE, [])),
        use_cases=_use_cases(architecture_path, surfaced.get(SURFACE, [])),
        surface=_surface(architecture_path, surfaced.get(SURFACE, [])),
    )


def _kin(path: str) -> tuple[str, str]:
    """A record's directory and its name past the kind:
    `docs/DESIGN.shop.md` and `docs/ARCHITECTURE.shop.md` are kin."""
    directory, base = posixpath.split(path)
    return directory, base.partition(".")[2]


def _paired(
    rows: Sequence[SurfaceRow], behaviors: Sequence[Behavior]
) -> tuple[SurfaceRow, ...]:
    """Each row with the behavior it carries: a behavior of its record of the
    row's exact name; else, by an id the row carries, the one behavior of its
    record with that id ("R8" pairs with "R8 The wrong engine refuses a
    release"); else the one behavior of the whole union with that id. An id
    two behaviors carry pairs with neither. The behavior's name is unchanged;
    a row pairing with none is left as read."""
    names = {(b.record, b.name) for b in behaviors}
    by_id: dict[str, list[tuple[str, str]]] = {}
    for b in behaviors:
        for found in _ids_of(b.name):
            by_id.setdefault(found, []).append((b.record, b.name))
    paired: list[SurfaceRow] = []
    for row in rows:
        if (row.record, row.behavior) in names:
            paired.append(row)
            continue
        keys = row.ids or (row.behavior,)
        within = [
            owners[0]
            for k in keys
            if len(owners := [o for o in by_id.get(k, []) if o[0] == row.record]) == 1
        ]
        anywhere = [owners[0] for k in keys if len(owners := by_id.get(k, [])) == 1]
        matches = within or anywhere
        if not matches:
            paired.append(row)
        else:
            record, name = matches[0]
            paired.append(replace(row, record=record, behavior=name))
    return tuple(paired)


def _stated(designs: Sequence[tuple[str, str]], qualify: bool) -> DesignRecords:
    """What the design records state: their behaviors and terms, each
    qualified by its record when there is more than one."""
    behaviors: list[Behavior] = []
    terms: list[Term] = []
    for path, text in designs:
        read = parse_records(
            design_path=path, design=text, architecture_path="", architecture=""
        )
        record = path if qualify else ""
        behaviors.extend(replace(b, record=record) for b in read.behaviors)
        terms.extend(replace(t, record=record) for t in read.domain_language)
    return DesignRecords(behaviors=tuple(behaviors), domain_language=tuple(terms))


def _surfaced(
    architectures: Sequence[tuple[str, str]],
    designs: Sequence[tuple[str, str]],
    qualify: bool,
) -> DesignRecords:
    """What the architecture records state: their seams, use cases and
    surface rows, each row qualified by the design record its architecture
    record is kin to (by its own path when kin to none), when there is more
    than one design record."""
    kin = {_kin(path): path for path, _ in designs}
    seams: list[Seam] = []
    use_cases: list[UseCase] = []
    rows: list[SurfaceRow] = []
    for path, text in architectures:
        read = parse_records(
            design_path="", design="", architecture_path=path, architecture=text
        )
        record = kin.get(_kin(path), path) if qualify else ""
        seams.extend(read.seams)
        use_cases.extend(read.use_cases)
        rows.extend(replace(row, record=record) for row in read.surface)
    return DesignRecords(
        seams=tuple(seams), use_cases=tuple(use_cases), surface=tuple(rows)
    )


def union_records(
    designs: Sequence[tuple[str, str]], architectures: Sequence[tuple[str, str]]
) -> DesignRecords:
    """The union of the DesignRecords each (path, markdown) record states.
    With more than one design record each behavior and term is qualified by
    the design record it is in, and each surface row by the design record
    its architecture record is kin to (an architecture record kin to none
    qualifies its rows by its own path, so they carry no behavior); with
    one, nothing is qualified, and the findings keep their identities. A
    row is then paired with the behavior it carries (`_paired`)."""
    qualify = len(designs) > 1
    stated = _stated(designs, qualify)
    surfaced = _surfaced(architectures, designs, qualify)
    return replace(
        surfaced,
        behaviors=stated.behaviors,
        domain_language=stated.domain_language,
        surface=_paired(surfaced.surface, stated.behaviors),
    )


def _ring_sections(tokens: Sequence[Token]) -> list[tuple[Ring, list[Token]]]:
    """Each ring heading's tokens: a ring runs to the next heading as high
    as its own, and holds the deeper headings inside it."""
    sections: list[tuple[Ring, list[Token]]] = []
    current: list[Token] | None = None
    level = 0
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            words = HEADING_WORD.findall(_plain(tokens[index + 1]).casefold())
            ring = RINGS.get(words[0]) if words else None
            if ring is not None:
                current, level = [], _level(token)
                sections.append((ring, current))
                continue
            if _level(token) <= level:
                current, level = None, 0
        if current is not None:
            current.append(token)
    return sections


def _bullet_names(tokens: Sequence[Token]) -> list[tuple[int, str]]:
    """Each list item led by a bold name: its line and the name."""
    return [
        (_line(token), name)
        for index, token in enumerate(tokens)
        if token.type == "inline"
        and index >= 2
        and tokens[index - 1].type == "paragraph_open"
        and tokens[index - 2].type == "list_item_open"
        and (name := _term(token)) is not None
    ]


def _row_names(tokens: Sequence[Token]) -> list[tuple[int, str]]:
    """Each table row's first cell: its line and the name it holds, by its
    first code span or else its plain text."""
    named: list[tuple[int, str]] = []
    for line, cells in _rows(tokens):
        if not cells:
            continue
        spans = _code_spans(cells[0])
        name = (spans[0] if spans else _plain(cells[0])).strip()
        if name:
            named.append((line, name))
    return named


def parse_radar(path: str, text: str) -> Radar:
    """The Radar a tech radar's markdown states: every bold-led list item
    and table row under a ring heading, in the order written."""
    parser = MarkdownIt("commonmark").enable("table")
    entries = [
        RadarEntry(name, ring, path, line)
        for ring, tokens in _ring_sections(parser.parse(text))
        for line, name in sorted(_bullet_names(tokens) + _row_names(tokens))
    ]
    return Radar(tuple(entries))


# --- Adapter -----------------------------------------------------------------


class MarkdownRecords:
    """RecordsPort over markdown records read through a RepositoryPort."""

    def __init__(
        self, repository: RepositoryPort, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._repository = repository
        self._clock = clock

    def _text(
        self, path: str, at: Base | Head, deadline: Deadline | None
    ) -> str | RecordsUnavailable | TimedOut:
        data = self._repository.read(path, at, deadline)
        if isinstance(data, Absent):
            return RecordsUnavailable(f"{path}: no such record at this target")
        if isinstance(data, Refused):
            return RecordsUnavailable(f"{path}: refused: {data.reason}", unread=True)
        if isinstance(data, TimedOut):
            return data
        return data.decode("utf-8", "replace")

    def records(
        self, at: Base | Head, declaration: Declaration, deadline: Deadline | None
    ) -> DesignRecords | RecordsUnavailable | TimedOut:
        if _passed(deadline, self._clock()):
            return TimedOut("read the design records")
        paths = declaration.records
        if paths is None:
            return RecordsUnavailable(NAMES_NONE)
        texts: dict[str, str] = {}
        for path in (*paths.designs, *paths.architectures):
            text = self._text(path, at, deadline)
            if not isinstance(text, str):
                return text
            texts[path] = text
        return union_records(
            [(p, texts[p]) for p in paths.designs],
            [(p, texts[p]) for p in paths.architectures],
        )

    def radar(
        self, at: Base | Head, declaration: Declaration, deadline: Deadline | None
    ) -> Radar | RecordsUnavailable | TimedOut:
        if _passed(deadline, self._clock()):
            return TimedOut("read the radar")
        if declaration.radar is None:
            return RecordsUnavailable(NAMES_NO_RADAR)
        text = self._text(declaration.radar, at, deadline)
        if not isinstance(text, str):
            return text
        return parse_radar(declaration.radar, text)
