"""adapters/gdscript_syntax.py -- a GDScript file's statements and blocks.

GDScript is indentation-based, like Python, and its structure is plain
enough to read without a parser: a lexer blanks every comment and string
(keeping each string's value by where it opened), and a walk over the
statements that start a logical line opens a block at each `class` or
`func` header and closes it where the indentation returns. Every script is
a class -- its `class_name`, or the name its file gives it -- whose static
funcs are module-level functions and whose other funcs are its methods.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from adherence.adapters.gdscript_names import script_type
from adherence.domain.model import Body, Parameter, Signature, UnitKind
from adherence.domain.parameters import Vocabulary

# --- Constants ---------------------------------------------------------------

OPENERS = "([{"
CLOSERS = ")]}"
QUOTES = "\"'"
IDENTIFIER = r"[A-Za-z_]\w*"
# Annotations before a header on its own line (`@rpc func`, `@tool`).
ANNOTATIONS = r"(?:@[\w.]+(?:\([^)]*\))?\s+)*"
FUNC = re.compile(
    rf"^(?P<indent>\s*){ANNOTATIONS}(?P<static>static\s+)?func\s+"
    rf"(?P<name>{IDENTIFIER})\s*\("
)
CLASS = re.compile(rf"^(?P<indent>\s*){ANNOTATIONS}class\s+(?P<name>{IDENTIFIER})\b")
CLASS_NAME = re.compile(rf"^{ANNOTATIONS}class_name\s+(?P<name>{IDENTIFIER})")
TOP_EXTENDS = re.compile(rf"^{ANNOTATIONS}(?:class_name\s+{IDENTIFIER}\s+)?extends\b")
EXTENDS = re.compile(rf"\bextends\s+(?P<base>{IDENTIFIER}(?:\.{IDENTIFIER})*)")
RETURNS = re.compile(r"\s*(?:->\s*(?P<returns>[^:]*?))?\s*:(?P<rest>.*)$", re.DOTALL)
# A script extended by its path: `extends "res://..."`.
EXTENDS_PATH = re.compile(r"(?<![\w])extends\s+(?=[\"'])")
# A call: a dotted name standing alone -- not a member of a call's result
# (`.x(`), a node path (`$x(`, `%x(`) or an annotation (`@x(`) -- before
# its opening bracket.
CALLEE = re.compile(rf"(?<![\w.$%@])(?P<callee>{IDENTIFIER}(?:\.{IDENTIFIER})*)\s*\(")

# --- Values ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Lexed:
    """A file's text with every comment and every string's content blanked
    (quotes and line breaks kept, so offsets and lines hold), each string's
    value by the offset of its opening quote, and, per line, whether it
    starts a statement: outside any bracket, string or `\\` continuation."""

    masked: str
    literals: dict[int, str]
    starts: tuple[bool, ...]


@dataclass(slots=True)
class Block:
    """A class or func being read: its kind, qualified symbol, parent,
    header indentation and first line, the line its header ends on, its
    signature for a func and whether it is static, and its base as written
    for a class (a class name, or a script's path)."""

    kind: UnitKind
    symbol: str
    parent: str | None
    indent: int
    start: int
    header_end: int
    signature: Signature | None = None
    bases: tuple[str, ...] = ()
    end: int = 0
    one_line_body: str | None = None
    static: bool = False


# --- Lexer -------------------------------------------------------------------


def _string_end(text: str, start: int, quote: str, raw: bool) -> int | None:
    """The offset of the closing quote of a string opened at `start` (its
    opening quote's length past it), or None when it never closes: a
    one-quote string at the end of its line, any string at the end of the
    text."""
    index = start + len(quote)
    while index < len(text):
        if not raw and text[index] == "\\":
            index += 2
            continue
        if text.startswith(quote, index):
            return index
        if len(quote) == 1 and text[index] == "\n":
            return None
        index += 1
    return None


def _is_raw(text: str, index: int) -> bool:
    """Whether the quote at `index` opens a raw string (`r"..."`)."""
    return (
        index > 0
        and text[index - 1] == "r"
        and (index < 2 or not (text[index - 2].isalnum() or text[index - 2] == "_"))
    )


def _blank(chars: list[str], start: int, end: int) -> None:
    """Every character of the span made a space, line breaks kept."""
    for index in range(start, end):
        if chars[index] != "\n":
            chars[index] = " "


def lex(text: str) -> Lexed | str:
    """The text lexed, or why it cannot be: a string never closed or a
    bracket never matched, naming the line."""
    chars = list(text)
    literals: dict[int, str] = {}
    starts = [True]
    depth, line, index, continued = 0, 1, 0, False
    while index < len(text):
        char = text[index]
        if char == "\n":
            line += 1
            starts.append(depth == 0 and not continued)
            continued = False
        elif char == "#":
            end = text.find("\n", index)
            end = len(text) if end < 0 else end
            _blank(chars, index, end)
            index = end
            continue
        elif char == "\\" and text.startswith("\n", index + 1):
            continued = True
        elif char in QUOTES:
            quote = char * 3 if text.startswith(char * 3, index) else char
            close = _string_end(text, index, quote, _is_raw(text, index))
            if close is None:
                return f"a string from line {line} is never closed"
            literals[index] = text[index + len(quote) : close]
            _blank(chars, index + len(quote), close)
            breaks = text.count("\n", index, close)
            starts.extend([False] * breaks)
            line += breaks
            index = close + len(quote)
            continue
        elif char in OPENERS:
            depth += 1
        elif char in CLOSERS:
            depth -= 1
            if depth < 0:
                return f"an unmatched {char!r} on line {line}"
        index += 1
    if depth > 0:
        return "a bracket opened is never closed"
    return Lexed("".join(chars), literals, tuple(starts))


# --- Pure helpers ------------------------------------------------------------


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _closing(text: str, opened: int) -> int:
    """The offset of the bracket that closes the one at `opened`."""
    depth = 0
    for index in range(opened, len(text)):
        if text[index] in OPENERS:
            depth += 1
        elif text[index] in CLOSERS:
            depth -= 1
            if depth == 0:
                return index
    return len(text)


def _split_top(text: str) -> list[str]:
    """The text split at its commas outside any bracket."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for char in text:
        if char in OPENERS:
            depth += 1
        elif char in CLOSERS:
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


def parameter(text: str) -> Parameter:
    """One parameter as written: `name`, `name: Type`, `name := value` or
    `name: Type = value`."""
    head, equals, _ = text.partition("=")
    name, colon, annotation = head.partition(":")
    return Parameter(
        name=name.strip(),
        annotation=annotation.strip() or None if colon else None,
        keyword_only=False,
        has_default=bool(equals),
    )


def header(statement: str) -> tuple[str, Signature, str | None] | None:
    """A func header's name, its signature, and the body on the header's
    own line (None when the body is indented below it, or the func has
    none); None when the statement is no func header."""
    found = FUNC.match(statement)
    if found is None:
        return None
    opened = found.end() - 1
    closed = _closing(statement, opened)
    tail = RETURNS.match(statement, closed + 1)
    signature = Signature(
        tuple(parameter(p) for p in _split_top(statement[opened + 1 : closed])),
        (tail["returns"] or None) if tail else None,
    )
    rest = tail["rest"].strip() if tail else ""
    return found["name"], signature, (rest or None)


def _statement(starts: Sequence[bool], first: int) -> int:
    """The last line (0-based) of the statement that starts at `first`."""
    last = first
    while last + 1 < len(starts) and not starts[last + 1]:
        last += 1
    return last


def _last_code(masked: Sequence[str], first: int, last: int) -> int:
    """The last line (1-based) from `first` to `last` holding code."""
    return max(n + 1 for n in range(first, last + 1) if masked[n].strip())


def _qualified(
    stack: Sequence[Block], name: str, script: str | None
) -> tuple[str, str | None]:
    """A name's symbol and parent: qualified by the class it sits in, or,
    at the top level, by the script's class when `script` names it."""
    owner = next((b for b in reversed(stack) if b.kind is UnitKind.TYPE), None)
    if owner is not None:
        return f"{owner.symbol}.{name}", owner.symbol
    if script is not None:
        return f"{script}.{name}", script
    return name, None


def _opened(
    stack: Sequence[Block], statement: str, first: int, last: int, script: str
) -> Block | None:
    """The class or func block a statement opens, or None."""
    indent = _indent(statement)
    found = CLASS.match(statement)
    if found is not None:
        symbol, parent = _qualified(stack, found["name"], None)
        base = EXTENDS.search(statement)
        return Block(
            UnitKind.TYPE,
            symbol,
            parent,
            indent,
            first,
            last,
            bases=(base["base"],) if base else (),
        )
    read = header(statement)
    if read is None:
        return None
    name, signature, rest = read
    static = FUNC.match(statement)
    is_static = bool(static and static["static"])
    symbol, parent = _qualified(stack, name, None if is_static else script)
    return Block(
        UnitKind.FUNCTION,
        symbol,
        parent,
        indent,
        first,
        last,
        signature=signature,
        end=last if rest is not None else 0,
        one_line_body=rest,
        static=is_static,
    )


def blocks(lexed: Lexed, script: str) -> list[Block]:
    """Every class and func of a file, each to the last line its body holds
    code on; a func inside a func's body (a lambda) opens none. A func at
    the top level that is not static is a method of the script's class,
    `script`."""
    masked = lexed.masked.split("\n")
    found: list[Block] = []
    stack: list[Block] = []
    last_code = 0
    index = 0
    while index < len(masked):
        last = _statement(lexed.starts, index)
        if masked[index].strip():
            while stack and _indent(masked[index]) <= stack[-1].indent:
                stack.pop().end = last_code
            if not (stack and stack[-1].kind is UnitKind.FUNCTION):
                statement = "\n".join(masked[index : last + 1])
                block = _opened(stack, statement, index + 1, last + 1, script)
                if block is not None:
                    found.append(block)
                    if block.one_line_body is None:
                        stack.append(block)
            last_code = _last_code(masked, index, last)
        index = last + 1
    for block in stack:
        block.end = last_code
    return found


def body(
    block: Block, lines: Sequence[str], masked: Sequence[str], vocabulary: Vocabulary
) -> Body:
    """A block's body: its text, the placeholder it is nothing but, and the
    lines where it sleeps."""
    if block.one_line_body is not None:
        text = block.one_line_body
        code = [(block.start, text)]
    else:
        text = "\n".join(lines[block.header_end : block.end])
        code = [(n + 1, masked[n]) for n in range(block.header_end, block.end)]
    if block.kind is not UnitKind.FUNCTION:
        return Body(text, (), ())
    only = " ".join(c for _, c in code).strip()
    sleeps = tuple(
        number
        for number, line in code
        if any(vocabulary.is_sleep(m["callee"]) for m in CALLEE.finditer(line))
    )
    return Body(text, (only,) if only in vocabulary.stubs else (), sleeps)


def statements(lexed: Lexed) -> Iterator[tuple[int, int]]:
    """Each statement holding code: its first and last line, 0-based."""
    masked = lexed.masked.split("\n")
    index = 0
    while index < len(masked):
        last = _statement(lexed.starts, index)
        if masked[index].strip():
            yield index, last
        index = last + 1


def class_name(masked: Sequence[str]) -> str | None:
    """The global class a script declares by its `class_name`."""
    return next((m["name"] for line in masked if (m := CLASS_NAME.match(line))), None)


def line_offsets(text: str) -> list[int]:
    """The offset each line (0-based) starts at."""
    offsets = [0]
    offsets.extend(index + 1 for index, char in enumerate(text) if char == "\n")
    return offsets


def top_base(lexed: Lexed) -> str | None:
    """The base the script's top-level `extends` names, as written: a class
    name, or a script's path."""
    masked = lexed.masked.split("\n")
    offsets = line_offsets(lexed.masked)
    for number, line in enumerate(masked):
        if not TOP_EXTENDS.match(line):
            continue
        by_path = EXTENDS_PATH.search(line)
        if by_path is not None:
            return lexed.literals.get(offsets[number] + by_path.end())
        named = EXTENDS.search(line)
        return named["base"] if named else None
    return None


def script_block(path: str, lexed: Lexed, total: int) -> Block:
    """The script's own class, spanning the file: its class_name, else the
    name its file gives it, with the base its top-level `extends` names."""
    named = class_name(lexed.masked.split("\n")) or script_type(path)
    base = top_base(lexed)
    return Block(
        UnitKind.TYPE, named, None, 0, 1, 1, bases=(base,) if base else (), end=total
    )
