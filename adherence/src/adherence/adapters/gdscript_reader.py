"""adapters/gdscript_reader.py -- CodeModelPort for GDScript, read in Python.

Each file is lexed and walked into its blocks (adapters/gdscript_syntax.py),
and every script's declarations are gathered first, so a name written in
one resolves against all of them (adapters/gdscript_names.py). Each file,
its class, each inner class and each func is a unit, with its signature
and body; with the imports (a script loaded or extended by its path, and
any class another source declares by `class_name`), the calls, names and
string literals each definition holds, the module-level names bound to a
loaded script or another name, each type's fields and methods, and each
GUT test with the assertions it makes (ARCHITECTURE.ARCH-ADHERENCE.md,
Module map: adapters/gdscript_reader.py). Nothing is imported or run, and
no tool is spawned. A file the lexer cannot read -- not UTF-8, a string
never closed, a bracket never matched -- is Unparsed, for the use case to
report as coverage. Only the facts the checks that read GDScript need are
read (domain/checks/run.py, READ_BY).
"""

from __future__ import annotations

import bisect
import functools
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from adherence.adapters.astgrep import by_path, passed, readable_sources
from adherence.adapters.gdscript_names import SELF, Names, Script, resolved
from adherence.adapters.gdscript_syntax import (
    ANNOTATIONS,
    CALLEE,
    CLOSERS,
    EXTENDS_PATH,
    IDENTIFIER,
    OPENERS,
    Block,
    Lexed,
    blocks,
    body,
    class_name,
    lex,
    line_offsets,
    script_block,
    statements,
)
from adherence.domain.deadline import Deadline, TimedOut
from adherence.domain.declaration import Declaration, layer_of, marker_regions
from adherence.domain.model import (
    Assertion,
    Binding,
    Call,
    CodeModel,
    Definition,
    ImportEdge,
    Member,
    MemberKind,
    Reference,
    ReferenceKind,
    Target,
    TestCase,
    Unit,
    UnitKind,
    Unparsed,
    merged,
)
from adherence.domain.parameters import Vocabulary
from adherence.domain.source import LINE_BREAK, source_lines

# --- Constants ---------------------------------------------------------------

OPERATION = "model the GDScript sources"
# The deadline is read once per file and once per this many sites or names
# within one; the declaration a name may be part of is looked for at most
# this far back in its statement.
DEADLINE_EVERY = 256
DECLARING_WINDOW = 64
SCRIPT_SUFFIX = ".gd"
# A script loaded by a literal path: `preload("...")`, `load("...")` and
# `ResourceLoader.load("...")`; the lookahead stops at the opening quote.
LOADS = re.compile(r"(?<![\w$%])(?:preload|load)\s*\(\s*(?=[\"'])")
LOAD_VALUE = re.compile(r"(?:preload|load)\s*\(\s*(?=[\"'])")
# A name standing alone: not a member (`.x`), a node path (`$x`, `%x`)
# or an annotation (`@x`); a chain of them, dotted.
NAME = re.compile(rf"(?<![\w.$%@])(?P<name>{IDENTIFIER})")
CHAIN = re.compile(rf"(?<![\w.$%@])(?P<chain>{IDENTIFIER}(?:\.{IDENTIFIER})*)")
DOTTED = re.compile(rf"{IDENTIFIER}(?:\.{IDENTIFIER})*")
# A call on the script a load returns: `load(PATH).f(` or `preload("...").f(`.
LOADED_CALL = re.compile(
    rf"(?<![\w.$%@])(?:preload|load)\s*\(\s*(?P<argument>{IDENTIFIER}|[\"'])"
    rf"[^()]*\)\s*\.\s*(?P<member>{IDENTIFIER})\s*\("
)
QUOTE_CHARS = "\"'"
# The words that name nothing a script defines; a declared name follows
# one of DECLARING's.
KEYWORDS = frozenset(
    {
        "if",
        "elif",
        "else",
        "for",
        "while",
        "match",
        "when",
        "break",
        "continue",
        "pass",
        "return",
        "class",
        "class_name",
        "extends",
        "is",
        "in",
        "as",
        "signal",
        "func",
        "static",
        "const",
        "enum",
        "var",
        "breakpoint",
        "await",
        "yield",
        "assert",
        "not",
        "and",
        "or",
        "true",
        "false",
        "null",
        "void",
        "PI",
        "TAU",
        "INF",
        "NAN",
    }
)
DECLARING = re.compile(r"\b(?:func|class|class_name|signal|enum|extends)\s+$")
MEMBER = re.compile(
    rf"^\s*{ANNOTATIONS}(?:static\s+)?(?P<kind>var|const|signal|enum)\s+"
    rf"(?P<name>{IDENTIFIER})"
)
BINDING = re.compile(
    rf"^{ANNOTATIONS}(?:static\s+)?(?:var|const)\s+(?P<name>{IDENTIFIER})\s*"
    r"(?::[^=]*)?=\s*(?P<value>.*?)\s*$",
    re.DOTALL,
)
# GUT: a test is a func named test_* of a type that extends GutTest; it
# asserts by calling assert_* and fails by calling fail_test.
TEST_PREFIX = "test_"
ASSERT_PREFIX = "assert_"
FAIL = "fail_test"
TRUTH_ASSERTS = {"assert_true": True, "assert_false": False}
LITERALS = {"true": True, "false": False}

# --- Values ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Known:
    """What the other sources handed over let one file's paths and names
    resolve to: every source's path, each global class by its
    `class_name` to the file that declares it, and every script's
    declarations."""

    paths: frozenset[str]
    classes: Mapping[str, str]
    names: Names


@dataclass(frozen=True, slots=True)
class Read:
    """One lexed file: its text, its lexing, its own class and its blocks."""

    text: str
    lexed: Lexed
    own: Block
    found: tuple[Block, ...]
    # The offset each line starts at, and the symbol of the innermost class
    # or func holding each line (index 0 is line 1).
    offsets: tuple[int, ...] = ()
    holders: tuple[str | None, ...] = ()

    def line_of(self, offset: int) -> int:
        """The 1-based line an offset of the masked text is on."""
        return bisect.bisect_right(self.offsets, offset)

    def holder(self, line: int) -> str | None:
        """The symbol of the innermost class or func holding the line."""
        return self.holders[line - 1] if 0 < line <= len(self.holders) else None

    def declaring(self, line: int, offset: int) -> bool:
        """Whether the name at `offset` is one its statement declares: the
        text back to the statement's start, a `;` or a bounded window."""
        masked = self.lexed.masked
        start = max(self.offsets[line - 1], offset - DECLARING_WINDOW)
        start = max(start, masked.rfind(";", start, offset) + 1)
        return DECLARING.search(masked[start:offset]) is not None


@dataclass(frozen=True, slots=True)
class _Site:
    """One call as read, and the offset of its opening bracket."""

    call: Call
    opened: int


# A var a statement types: by annotation (`var flow: GamePort`) or by the
# construction it is inferred from (`var flow := PlaythroughFlow.new()`).
TYPED_VAR = re.compile(
    rf"^\s*{ANNOTATIONS}(?:static\s+)?var\s+(?P<name>{IDENTIFIER})\s*"
    r"(?::\s*(?P<annotated>[A-Za-z_][\w.]*)\b(?!\s*\()"
    r"|:=\s*(?P<built>[A-Za-z_][\w.]*)\.new\s*\()"
)


def _line_of(offsets: Sequence[int], offset: int) -> int:
    return bisect.bisect_right(offsets, offset)


def _holders(found: Sequence[Block], lines: int) -> tuple[str | None, ...]:
    """The innermost class or func holding each line: blocks filled widest
    first, so a nested one overwrites its parent."""
    holders: list[str | None] = [None] * lines
    for b in sorted(found, key=lambda b: b.end - b.start, reverse=True):
        for line in range(max(b.start, 1), min(b.end, lines) + 1):
            holders[line - 1] = b.symbol
    return tuple(holders)


def _short(symbol: str) -> str:
    return symbol.rpartition(".")[2]


def _edge(
    path: str, lines: Sequence[str], line: int, imported: str, target: str | None
) -> ImportEdge:
    return ImportEdge(path, imported, line, lines[line - 1].strip(), target)


def _by_path(
    path: str, lines: Sequence[str], lexed: Lexed, known: Known
) -> list[ImportEdge]:
    """Every script the file loads or extends by a literal path; a string
    or comment that names one only mentions it."""
    edges: list[ImportEdge] = []
    offsets = line_offsets(lexed.masked)
    for pattern in (LOADS, EXTENDS_PATH):
        for found in pattern.finditer(lexed.masked):
            target = lexed.literals.get(found.end())
            if target is None or not target.endswith(SCRIPT_SUFFIX):
                continue
            line = _line_of(offsets, found.end())
            to = resolved(target, path, known.paths)
            edges.append(_edge(path, lines, line, target, to))
    return edges


def _by_class(
    path: str, lines: Sequence[str], lexed: Lexed, known: Known
) -> list[ImportEdge]:
    """Every global class of another file the script names in code --
    extending it, typing with it, calling it -- once per line; a member, a
    node path or an annotation of that name is not the class."""
    seen: dict[tuple[int, str], ImportEdge] = {}
    offsets = line_offsets(lexed.masked)
    for found in NAME.finditer(lexed.masked):
        name = found["name"]
        declared = known.classes.get(name)
        if declared is None or declared == path:
            continue
        line = _line_of(offsets, found.start())
        if (line, name) not in seen:
            seen[(line, name)] = _edge(path, lines, line, name, declared)
    return list(seen.values())


def imports(
    path: str, lines: Sequence[str], lexed: Lexed, known: Known
) -> list[ImportEdge]:
    """Every dependency of the file on another script, in line order."""
    edges = _by_path(path, lines, lexed, known) + _by_class(path, lines, lexed, known)
    return sorted(edges, key=lambda e: (e.line, e.imported))


def class_names(lexed: Mapping[str, Lexed]) -> dict[str, str]:
    """Each global class by its `class_name`, to the file declaring it; a
    name two files declare names neither."""
    declared: dict[str, list[str]] = {}
    for path, read in lexed.items():
        named = class_name(read.masked.split("\n"))
        if named is not None:
            declared.setdefault(named, []).append(path)
    return {name: paths[0] for name, paths in declared.items() if len(paths) == 1}


LOADED = "loaded"
ALIAS = "alias"
PATH = "path"


def _top_bindings(read: Read) -> list[tuple[int, str, str, str]]:
    """Each name the script binds at its top level to a loaded script, a
    script's path or a dotted name, as written: its line, the name, the
    value, and which of the three it is."""
    masked = read.lexed.masked.split("\n")
    offsets = read.offsets
    bound: list[tuple[int, str, str, str]] = []
    for first, last in statements(read.lexed):
        if read.holder(first + 1) is not None:
            continue
        found = BINDING.match("\n".join(masked[first : last + 1]))
        if found is None:
            continue
        value, at = found["value"], offsets[first] + found.start("value")
        loaded = LOAD_VALUE.match(value)
        literal = read.lexed.literals.get(at + loaded.end() if loaded else at)
        if literal is not None and literal.endswith(SCRIPT_SUFFIX):
            bound.append(
                (first + 1, found["name"], literal, LOADED if loaded else PATH)
            )
        elif DOTTED.fullmatch(value):
            bound.append((first + 1, found["name"], value, ALIAS))
    return bound


def _methods(read: Read) -> dict[str, frozenset[str]]:
    """Each type's methods, by their short names."""
    methods: dict[str, set[str]] = {}
    for b in read.found:
        if b.kind is UnitKind.FUNCTION and b.parent is not None:
            methods.setdefault(b.parent, set()).add(_short(b.symbol))
    return {owner: frozenset(names) for owner, names in methods.items()}


def _inner(read: Read) -> dict[str, str | None]:
    """Each inner type and the base it extends, if any."""
    return {
        b.symbol: (b.bases[0] if b.bases else None)
        for b in read.found
        if b.kind is UnitKind.TYPE
    }


def _static(read: Read) -> frozenset[str]:
    """The script's module-level funcs."""
    return frozenset(
        b.symbol for b in read.found if b.kind is UnitKind.FUNCTION and b.parent is None
    )


def _bound_as(
    bound: Sequence[tuple[int, str, str, str]], wanted: str
) -> dict[str, str]:
    """The top-level bindings of one kind, name to value."""
    return {name: value for _, name, value, kind in bound if kind == wanted}


def declared(path: str, read: Read) -> Script:
    """What a script declares, for the others to resolve against."""
    bound = _top_bindings(read)
    return Script(
        path=path,
        type=read.own.symbol,
        base=read.own.bases[0] if read.own.bases else None,
        inner=_inner(read),
        static=_static(read),
        methods=_methods(read),
        loads=_bound_as(bound, LOADED),
        aliases=_bound_as(bound, ALIAS),
        paths=_bound_as(bound, PATH),
    )


def _bindings(path: str, read: Read, names: Names) -> list[Binding]:
    """Each top-level name bound to a loaded script -- as the class it
    loads, when the script is handed over -- or to a dotted name."""
    found: list[Binding] = []
    for line, name, value, kind in _top_bindings(read):
        if kind == PATH:
            continue
        loaded = names.type_named(path, name) if kind == LOADED else None
        found.append(Binding(path, line, None, name, loaded[1] if loaded else value))
    return found


def _sites(
    path: str, read: Read, names: Names, tick: Callable[[], None]
) -> list[_Site]:
    """Every call in the script: a construction (`X.new()`) as a call of
    the class it builds, any other by its callee as written; neither a
    keyword nor a name being declared is one."""
    masked = read.lexed.masked
    typed = _typed(read)
    parents = {b.symbol: b.parent for b in read.found}
    sites: list[_Site] = []
    for index, found in enumerate(CALLEE.finditer(masked)):
        if index % DEADLINE_EVERY == 0:
            tick()
        parts = found["callee"].split(".")
        if parts[0] in KEYWORDS:
            continue
        line = read.line_of(found.start())
        if read.declaring(line, found.start()):
            continue
        within = read.holder(line)
        if len(parts) > 1 and parts[-1] == "new":
            callee = ".".join(parts[:-1])
            target = names.constructed(path, parts[:-1])
        else:
            callee = ".".join(parts)
            target = names.target(path, within, parts) or _on_typed(
                path, names, typed, _scopes(parents, read.own.symbol, within), parts
            )
        sites.append(_Site(Call(path, line, within, callee, target), found.end() - 1))
    sites.extend(_loaded_sites(path, read, names))
    return sorted(sites, key=lambda s: s.opened)


def _typed(read: Read) -> dict[str, dict[str, str]]:
    """The type written for each name a scope types, by the scope's symbol:
    a func's typed parameters and the vars it types, and a class's typed
    fields (TYPED_VAR); an untyped name is absent."""
    typed: dict[str, dict[str, str]] = {}
    for b in read.found:
        if b.signature is not None:
            for p in b.signature.parameters:
                if p.annotation:
                    typed.setdefault(b.symbol, {})[p.name] = p.annotation
    masked = read.lexed.masked.split("\n")
    for first, _last in statements(read.lexed):
        found = TYPED_VAR.match(masked[first])
        if found is None:
            continue
        scope = read.holder(first + 1) or read.own.symbol
        written = found["annotated"] or found["built"]
        typed.setdefault(scope, {})[found["name"]] = written
    return typed


def _scopes(
    parents: Mapping[str, str | None], own: str, within: str | None
) -> list[str]:
    """The scopes a name used in a definition may be typed in, nearest
    first: the definition, the class holding it (by `parents`, indexed once
    per file), the script's class."""
    scopes = [s for s in (within, parents.get(within or "")) if s]
    return [*scopes, own]


def _on_typed(
    path: str,
    names: Names,
    typed: Mapping[str, Mapping[str, str]],
    scopes: Sequence[str],
    parts: Sequence[str],
) -> Target | None:
    """What a method called on a typed receiver (`flow.submit`) stands for,
    by the type the nearest scope writes for it; None for an untyped or
    unknown receiver."""
    if len(parts) != 2:
        return None
    written = next(
        (typed[s][parts[0]] for s in scopes if parts[0] in typed.get(s, {})), None
    )
    return names.typed_member(path, written, parts[1]) if written else None


def _loaded_sites(path: str, read: Read, names: Names) -> list[_Site]:
    """Every call on the script a load returns -- of a literal path, or of
    a top-level const naming one -- resolved to what that script defines."""
    masked = read.lexed.masked
    sites: list[_Site] = []
    for found in LOADED_CALL.finditer(masked):
        argument = found["argument"]
        written = (
            read.lexed.literals.get(found.start("argument"))
            if argument in QUOTE_CHARS
            else names.path_named(path, argument)
        )
        loaded = names.script_at(written, path) if written else None
        target = names.member_of_script(loaded, found["member"]) if loaded else None
        line = read.line_of(found.start())
        callee = " ".join(read.text[found.start() : found.end() - 1].split())
        call = Call(path, line, read.holder(line), callee, target)
        sites.append(_Site(call, found.end() - 1))
    return sites


def _references(path: str, read: Read, tick: Callable[[], None]) -> list[Reference]:
    """Every dotted name the script's code writes -- but a keyword and a
    name being declared -- and every string literal, each with the
    definition it sits in."""
    masked = read.lexed.masked
    found: list[Reference] = []
    for index, chain in enumerate(CHAIN.finditer(masked)):
        if index % DEADLINE_EVERY == 0:
            tick()
        text = chain["chain"]
        if text.split(".")[0] in KEYWORDS:
            continue
        line = read.line_of(chain.start())
        if read.declaring(line, chain.start()):
            continue
        within = read.holder(line)
        found.append(Reference(path, line, within, ReferenceKind.NAME, text))
    for offset, value in read.lexed.literals.items():
        line = read.line_of(offset)
        within = read.holder(line)
        found.append(Reference(path, line, within, ReferenceKind.STRING, value))
    return sorted(found, key=lambda r: r.line)


def _members(path: str, read: Read) -> list[Member]:
    """Each type's fields -- its vars, consts, signals and enums -- and its
    methods, each name once, at its first line; a script's static funcs are
    module-level functions, no member."""
    masked = read.lexed.masked.split("\n")
    types = {b.symbol for b in read.found if b.kind is UnitKind.TYPE}
    found: list[Member] = []
    for first, _last in statements(read.lexed):
        within = read.holder(first + 1)
        if within is not None and within not in types:
            continue
        field = MEMBER.match(masked[first])
        if field is not None:
            owner = within or read.own.symbol
            found.append(
                Member(path, owner, field["name"], MemberKind.FIELD, first + 1)
            )
    found.extend(
        Member(path, b.parent, _short(b.symbol), MemberKind.METHOD, b.start)
        for b in read.found
        if b.kind is UnitKind.FUNCTION and b.parent is not None
    )
    first_of: dict[tuple[str, str], Member] = {}
    for member in sorted(found, key=lambda m: m.line):
        first_of.setdefault((member.owner, member.name), member)
    return list(first_of.values())


def _closing(masked: str, opened: int) -> int:
    """The offset of the bracket that closes the one at `opened`."""
    depth = 0
    for index in range(opened, len(masked)):
        if masked[index] in OPENERS:
            depth += 1
        elif masked[index] in CLOSERS:
            depth -= 1
            if depth == 0:
                return index
    return len(masked)


def _arguments(text: str, masked: str, opened: int, closed: int) -> list[str]:
    """A call's arguments as written, split at its commas outside any
    bracket or string."""
    cuts = [opened]
    depth = 0
    for index in range(opened + 1, closed):
        if masked[index] in OPENERS:
            depth += 1
        elif masked[index] in CLOSERS:
            depth -= 1
        elif masked[index] == "," and depth == 0:
            cuts.append(index)
    cuts.append(closed)
    parts = [text[a + 1 : b].strip() for a, b in zip(cuts, cuts[1:], strict=False)]
    return [p for p in parts if p]


def _assertion(site: _Site, read: Read) -> Assertion | None:
    """The assertion a call makes in a test: an `assert_*` call, with the
    literal it asserts true or false and whether it carries a message, or
    `fail_test`, which always fails, with its message; None for any other
    call."""
    name = site.call.callee.removeprefix(f"{SELF}.")
    if not (name.startswith(ASSERT_PREFIX) or name == FAIL):
        return None
    masked, text = read.lexed.masked, read.text
    closed = _closing(masked, site.opened)
    start = text.rfind(site.call.callee, 0, site.opened)
    written = " ".join(text[start : closed + 1].split())
    if name == FAIL:
        return Assertion(written, truth=False, message=True)
    arguments = _arguments(text, masked, site.opened, closed)
    if name not in TRUTH_ASSERTS or not arguments:
        return Assertion(written)
    literal = LITERALS.get(arguments[0])
    truth = None if literal is None else literal == TRUTH_ASSERTS[name]
    return Assertion(written, truth=truth, message=len(arguments) > 1)


def _asserting(
    test: Block, by_func: Mapping[str | None, Sequence[_Site]], read: Read
) -> list[_Site]:
    """The calls a GUT test makes, then those of each same-file func it
    calls, through any depth, each func read once: a test that asserts
    through its own helper asserts (Issue#959)."""
    funcs = {
        _short(b.symbol): b.symbol
        for b in read.found
        if b.kind is UnitKind.FUNCTION and b.parent in (test.parent, None)
    }
    seen, queue = {test.symbol}, [test.symbol]
    found: list[_Site] = []
    while queue:
        symbol = queue.pop(0)
        for site in by_func.get(symbol, ()):
            found.append(site)
            helper = funcs.get(site.call.callee.removeprefix(f"{SELF}."))
            if helper is not None and helper not in seen:
                seen.add(helper)
                queue.append(helper)
    return found


def _test_cases(
    path: str, read: Read, sites: Sequence[_Site], names: Names
) -> list[TestCase]:
    """Each GUT test of the script: a `test_` func of a type that extends
    GutTest, directly or through the repository's scripts, with the
    callees it calls and the assertions it makes."""
    cases: list[TestCase] = []
    by_func: dict[str | None, list[_Site]] = {}
    for site in sites:
        by_func.setdefault(site.call.within, []).append(site)
    for b in read.found:
        if (
            b.kind is not UnitKind.FUNCTION
            or b.parent is None
            or not _short(b.symbol).startswith(TEST_PREFIX)
            or not names.is_test_type(path, b.parent)
        ):
            continue
        own = by_func.get(b.symbol, [])
        asserted = (_assertion(s, read) for s in _asserting(b, by_func, read))
        cases.append(
            TestCase(
                path,
                b.symbol,
                b.start,
                tuple(s.call.callee for s in own),
                tuple(a for a in asserted if a is not None),
            )
        )
    return cases


def file_model(
    path: str,
    read: Read,
    declaration: Declaration,
    vocabulary: Vocabulary,
    known: Known,
    tick: Callable[[], None] = lambda: None,
) -> CodeModel:
    """Every fact of one lexed file, as a CodeModel of that file alone;
    `known` is what its paths and names may resolve to. `tick` raises
    _Expired once the deadline has passed."""
    lines = read.text.split("\n")
    masked = read.lexed.masked.split("\n")
    total = len(source_lines(read.text))
    found = (
        marker_regions(path, read.text, vocabulary)
        if path in declaration.layers.marker_files
        else ()
    )
    declared_regions = tuple(r for r in declaration.layers.regions if r.path == path)
    names = known.names
    definitions = tuple(
        Definition(
            unit=Unit(
                path,
                b.kind,
                b.symbol,
                b.start,
                b.end,
                layer_of(path, b.start, declaration, found),
            ),
            signature=b.signature,
            body=body(b, lines, masked, vocabulary),
            bases=_bases(path, b, names),
            decorators=(),
            parent=b.parent,
            nested=False,
        )
        for b in (read.own, *read.found)
    )
    file_unit = Unit(
        path, UnitKind.FILE, None, 1, total, layer_of(path, None, declaration)
    )
    sites = _sites(path, read, names, tick)
    return CodeModel(
        units=(file_unit, *(d.unit for d in definitions)),
        definitions=definitions,
        imports=tuple(imports(path, lines, read.lexed, known)),
        references=tuple(_references(path, read, tick)),
        calls=tuple(s.call for s in sites),
        bindings=tuple(_bindings(path, read, names)),
        members=tuple(_members(path, read)),
        test_cases=tuple(_test_cases(path, read, sites, names)),
        regions=declared_regions + found,
    )


def _bases(path: str, block: Block, names: Names) -> tuple[str, ...]:
    """A type's base: the repository's type it extends, by name, else the
    base as written; a func has none."""
    if block.kind is not UnitKind.TYPE:
        return ()
    base = names.base_name(path, block.symbol)
    return (base,) if base else ()


def _read(path: str, text: str, lexed: Lexed) -> Read:
    total = len(source_lines(text))
    own = script_block(path, lexed, total)
    found = tuple(blocks(lexed, own.symbol))
    offsets = tuple(line_offsets(lexed.masked))
    return Read(text, lexed, own, found, offsets, _holders(found, len(offsets)))


class _Expired(Exception):
    """The deadline passed while a file was read."""


# --- Adapter -----------------------------------------------------------------


class GDScriptCodeModel:
    """CodeModelPort over GDScript sources. The clock is the edge's own,
    read before the sources are."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock

    def _tick(self, deadline: Deadline | None) -> None:
        """Raise _Expired once the deadline has passed."""
        if passed(deadline, self._clock()):
            raise _Expired

    def model(
        self,
        sources: Mapping[str, bytes],
        declaration: Declaration,
        vocabulary: Vocabulary,
        deadline: Deadline | None,
    ) -> CodeModel | TimedOut:
        if passed(deadline, self._clock()):
            return TimedOut(OPERATION)
        decoded, unparsed = readable_sources(sources)
        texts = {p: LINE_BREAK.sub("\n", d.decode("utf-8")) for p, d in decoded.items()}
        reads: dict[str, Read] = {}
        for path, text in texts.items():
            lexed = lex(text)
            if isinstance(lexed, str):
                unparsed.append(Unparsed(path, f"not read as GDScript: {lexed}"))
            else:
                reads[path] = _read(path, text, lexed)
        classes = class_names({p: r.lexed for p, r in reads.items()})
        names = Names(
            layers={p: layer_of(p, None, declaration) for p in reads},
            scripts={p: declared(p, r) for p, r in reads.items()},
            classes=classes,
            paths=frozenset(decoded),
        )
        known = Known(frozenset(decoded), classes, names)

        tick = functools.partial(self._tick, deadline)
        try:
            files: list[CodeModel] = []
            for path, read in reads.items():
                tick()
                files.append(
                    file_model(path, read, declaration, vocabulary, known, tick)
                )
        except _Expired:
            return TimedOut(OPERATION)
        return merged([*files, CodeModel(unparsed=by_path(unparsed))])
