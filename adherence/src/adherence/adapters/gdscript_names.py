"""adapters/gdscript_names.py -- what a name in a GDScript source stands for.

Every GDScript script is a class: its `class_name`, or, with none, the
name its file's stem gives it (`list_venues.gd` is ListVenues). A name
written in a script reaches another script through a global `class_name`
or through a module-level const or var bound to a `preload` or `load` of
the script's path (`const RULES = preload("res://rules.gd")`), and a
type's method through `self`, `super`, the type's own name or a base it
extends. A script's static funcs are module-level functions; its other
funcs are its class's methods. Everything is read from the lexed text
alone: nothing is imported or run.
"""

from __future__ import annotations

import posixpath
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from adherence.domain.model import Layer, Target

# --- Constants ---------------------------------------------------------------

SELF = "self"
SUPER = "super"
RESOURCE = "res://"
SCRIPT_SUFFIX = ".gd"
# How many bases, or aliases of an alias, one resolution follows at most.
HOPS = 8
# GUT's base for a test script, by its class_name and by its script's path.
GUT_TEST = "GutTest"
GUT_SCRIPT = "addons/gut/test.gd"

# --- Values ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Script:
    """What one script declares, for the others to resolve against: its
    class, the base it extends as written (a class name, or a script's
    path), each inner class and its base as written, its static funcs,
    each type's methods by the type's symbol, and its module-level names
    bound to a loaded script's path, to a dotted name, or to a script's
    path as a string, as written."""

    path: str
    type: str
    base: str | None = None
    inner: Mapping[str, str | None] = field(default_factory=dict)
    static: frozenset[str] = frozenset()
    methods: Mapping[str, frozenset[str]] = field(default_factory=dict)
    loads: Mapping[str, str] = field(default_factory=dict)
    aliases: Mapping[str, str] = field(default_factory=dict)
    paths: Mapping[str, str] = field(default_factory=dict)


# --- Pure helpers ------------------------------------------------------------


def script_type(path: str) -> str:
    """The class a script with no class_name is, named by its file's stem
    in the engine's convention (`list_venues.gd` is ListVenues)."""
    stem = posixpath.basename(path).rpartition(".")[0]
    return "".join(part[:1].upper() + part[1:] for part in stem.split("_") if part)


def is_path(written: str) -> bool:
    """Whether a base or a binding as written names a script by its path."""
    return "/" in written or written.endswith(SCRIPT_SUFFIX)


def resolved(target: str, importer: str, known: frozenset[str]) -> str | None:
    """The source a script path names: a `res://` path from the project
    root, which is the repository's root or the one directory above the
    single source it names; any other path from the importing file's
    directory. None when it names no source handed over."""
    if target.startswith(RESOURCE):
        candidate = target[len(RESOURCE) :]
    elif "://" in target:
        return None
    else:
        candidate = posixpath.normpath(
            posixpath.join(posixpath.dirname(importer), target)
        )
    if candidate in known:
        return candidate
    under = [p for p in known if p.endswith(f"/{candidate}")]
    return under[0] if len(under) == 1 else None


def owner_of(script: Script, within: str | None) -> str:
    """The type a definition sits in: the inner class or the script's class
    its symbol names; a static func, or module level, sits in the script's
    class."""
    if within is None:
        return script.type
    if within in script.inner:
        return within
    head = within.rpartition(".")[0]
    return head if head in script.inner else script.type


# --- The resolver ------------------------------------------------------------


TypeRef = tuple[str, str]


class Names:
    """Resolves names written in one script against every script handed
    over: each by path, and each global class by its class_name."""

    def __init__(
        self,
        *,
        scripts: Mapping[str, Script],
        classes: Mapping[str, str],
        paths: frozenset[str],
        layers: Mapping[str, Layer | None] | None = None,
    ) -> None:
        self._scripts = scripts
        self._classes = classes
        self._paths = paths
        self._layers = layers or {}

    def script_at(self, written: str, importer: str) -> str | None:
        """The script a path written in a file names, when handed over."""
        found = resolved(written, importer, self._paths)
        return found if found in self._scripts else None

    def path_named(self, path: str, name: str) -> str | None:
        """The script path a top-level const of a script names."""
        script = self._scripts.get(path)
        return script.paths.get(name) if script else None

    def member_of_script(self, path: str, name: str) -> Target | None:
        """What a name reaches on a script's class; its `new` builds it."""
        script = self._scripts[path]
        if name == "new":
            return Target(name=script.type, path=path, symbol=script.type)
        return self.member(path, script.type, name)

    def type_named(self, path: str, name: str, hops: int = HOPS) -> TypeRef | None:
        """The type a bare name written in a script stands for: the
        script's own class, an inner class, a module-level name bound to a
        loaded script or to another name, or a global class_name."""
        script = self._scripts.get(path)
        if script is None or hops <= 0:
            return None
        if name == script.type or name in script.inner:
            return (path, name)
        if name in script.loads:
            loaded = self.script_at(script.loads[name], path)
            return (loaded, self._scripts[loaded].type) if loaded else None
        if name in script.aliases:
            return self.type_chain(path, script.aliases[name].split("."), hops - 1)
        declared = self._classes.get(name)
        if declared is not None and declared in self._scripts:
            return (declared, self._scripts[declared].type)
        return None

    def type_chain(
        self, path: str, parts: Sequence[str], hops: int = HOPS
    ) -> TypeRef | None:
        """The type a dotted name stands for: its head's type, then each
        inner class the rest names."""
        found = self.type_named(path, parts[0], hops)
        for part in parts[1:]:
            if found is None:
                return None
            inner = self._scripts[found[0]].inner
            found = (found[0], part) if part in inner else None
        return found

    def base_of(self, path: str, symbol: str, hops: int = HOPS) -> TypeRef | None:
        """The type a type extends, when the repository defines it."""
        written = self.base_written(path, symbol)
        if written is None:
            return None
        if is_path(written):
            loaded = self.script_at(written, path)
            return (loaded, self._scripts[loaded].type) if loaded else None
        return self.type_chain(path, written.split("."), hops)

    def base_written(self, path: str, symbol: str) -> str | None:
        """The base a type extends, as written."""
        script = self._scripts[path]
        return script.base if symbol == script.type else script.inner.get(symbol)

    def base_name(self, path: str, symbol: str) -> str | None:
        """The base a type extends: the name of the repository's type it
        resolves to, else as written."""
        found = self.base_of(path, symbol)
        return found[1] if found else self.base_written(path, symbol)

    def member(
        self, path: str, owner: str, name: str, hops: int = HOPS
    ) -> Target | None:
        """What a name reaches on a type: its method, or, on a script's
        class, its static func or inner class; else what a base gives it."""
        script = self._scripts[path]
        if owner == script.type and (name in script.static or name in script.inner):
            return Target(name=f"{owner}.{name}", path=path, symbol=name)
        if name in script.methods.get(owner, frozenset()):
            symbol = f"{owner}.{name}"
            return Target(name=symbol, path=path, symbol=symbol)
        base = self.base_of(path, owner) if hops > 0 else None
        return self.member(*base, name, hops - 1) if base else None

    def target(
        self, path: str, within: str | None, parts: Sequence[str]
    ) -> Target | None:
        """What a dotted name called in a definition of a script stands for;
        None when it is a local's, a parameter's or the engine's."""
        script = self._scripts.get(path)
        if script is None:
            return None
        owner = owner_of(script, within)
        head, rest = parts[0], list(parts[1:])
        if head == SELF and len(rest) == 1:
            return self.member(path, owner, rest[0])
        if head == SUPER and len(rest) == 1:
            base = self.base_of(path, owner)
            return self.member(*base, rest[0]) if base else None
        if not rest:
            return self.member(path, owner, head)
        found = self.type_named(path, head)
        reached: Target | None = None
        for index, part in enumerate(rest):
            if found is None:
                return None
            reached = self.member(*found, part)
            if reached is None or reached.path is None or reached.symbol is None:
                return None
            more = index < len(rest) - 1
            inner = self._scripts[reached.path].inner
            found = (
                (reached.path, reached.symbol)
                if more and reached.symbol in inner
                else None
            )
        return reached

    def typed_member(self, path: str, written: str, name: str) -> Target | None:
        """What a method called on a receiver of a type written in a script
        stands for: that type's method; on a port type, the method of its
        one implementer outside the ports and the tests, when exactly one
        extends it. None when the type or the method is not the
        repository's."""
        found = self.type_chain(path, written.split("."))
        reached = self.member(*found, name) if found else None
        if reached is None or reached.path is None or reached.symbol is None:
            return None
        if self._layers.get(reached.path) is not Layer.PORTS:
            return reached
        owner = reached.symbol.rpartition(".")[0] or self._scripts[reached.path].type
        implementers = [
            target
            for at in self._implementers((reached.path, owner))
            if (target := self.member(*at, name)) is not None and target.path == at[0]
        ]
        return implementers[0] if len(implementers) == 1 else reached

    def _implementers(self, port: TypeRef) -> list[TypeRef]:
        """Every script class outside the ports and the tests that extends
        the type, directly or through the repository's types."""
        found: list[TypeRef] = []
        for path, script in self._scripts.items():
            if self._layers.get(path) in (None, Layer.PORTS, Layer.TEST):
                continue
            at: TypeRef | None = (path, script.type)
            for _ in range(HOPS):
                at = self.base_of(*at) if at else None
                if at == port:
                    found.append((path, script.type))
                    break
        return found

    def constructed(self, path: str, parts: Sequence[str]) -> Target | None:
        """The type a construction (`X.new()`) builds, when the repository
        defines it."""
        found = self.type_chain(path, parts)
        if found is None:
            return None
        return Target(name=found[1], path=found[0], symbol=found[1])

    def is_test_type(self, path: str, symbol: str) -> bool:
        """Whether a type extends GUT's test, directly or through a type the
        repository defines."""
        seen: set[TypeRef] = set()
        at: TypeRef | None = (path, symbol)
        while at is not None and at not in seen and len(seen) < HOPS:
            seen.add(at)
            written = self.base_written(*at)
            if written is None:
                return False
            if written == GUT_TEST or written.endswith(GUT_SCRIPT):
                return True
            at = self.base_of(*at)
            if at is not None and (at[1] == GUT_TEST or at[0].endswith(GUT_SCRIPT)):
                return True
        return False
