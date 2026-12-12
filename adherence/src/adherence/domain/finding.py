"""domain/finding.py -- one check failing on one unit.

A Notice is what a reviewer should see that is not a finding: a refused
exemption, a declaration edit, a report not kept; it never moves a
verdict. A Finding names the quality and check (and so its kind), the unit, the
layer at the offending location, what it names, and the evidence: the
location and at most the offending line (DESIGN.ARCH-ADHERENCE.md,
Findings and explanations; ARCHITECTURE.ARCH-ADHERENCE.md, Module map).
"""

from __future__ import annotations

import enum
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from adherence.domain.model import Layer, Unit
from adherence.domain.qualities import Check, CheckKind
from adherence.domain.source import source_lines

# --- Values ------------------------------------------------------------------


class Provenance(enum.Enum):
    """Of a finding, at judging: absent from the base's report, or present."""

    INTRODUCED = "introduced"
    EXISTING = "existing"


@dataclass(frozen=True, slots=True)
class Evidence:
    """The location of a flaw and at most its offending line. `digest` is
    the digest of the whole offending line, whitespace collapsed, kept when
    `text` is cut at the evidence bound; empty when `text` is the line."""

    path: str
    line: int
    text: str
    digest: str = ""


@dataclass(frozen=True, slots=True)
class Finding:
    """One check failing on one unit. `subject` is what the finding names
    (the vendor, the cycle, the port, the seam); `reached` is the layer a
    layer finding reached, when it reached one; `exempt` is the reason of
    the exemption that silences it, when one does. A judged finding carries
    the confidence its threshold policy read; a rule finding carries none.
    `answerable_in` marks an absence finding (see the field)."""

    check: Check
    unit: Unit
    layer: Layer | None
    subject: str
    evidence: Evidence
    reached: Layer | None = None
    kind: CheckKind = CheckKind.RULE
    provenance: Provenance | None = None
    exempt: str | None = None
    confidence: float | None = None
    # An absence the check claims of the code is marked with the layers a
    # file it did not read could answer it from; any other finding is not.
    # Run-time only: no part of its identity, never stored (Issue#958).
    answerable_in: frozenset[Layer] = field(default=frozenset(), compare=False)

    def unquoted(self) -> Finding:
        """The finding as the ledger keeps it: its location and identity,
        and no quoted code. The evidence keeps the digest of the whole
        offending line, which is what the identity reads, so it is
        unchanged."""
        digest = self.evidence.digest or line_digest(self.evidence.text)
        return replace(self, evidence=replace(self.evidence, text="", digest=digest))

    @property
    def identity(self) -> str:
        """The finding's stable identity: a digest of the quality, the check,
        the layer and kind of its unit, and the whole offending line with
        its whitespace collapsed, however much of it the evidence quotes.
        No path, symbol or line number is in it, so a
        moved file, a renamed function or an edit above leaves it alone; the
        path is joined at judging, through the renames. A judged finding's
        kind is digested too, so it never shares an identity with the rule
        finding of its check on the same line; a rule finding's digest is
        as it always was."""
        judged = (CheckKind.JUDGED.value,) if self.kind is CheckKind.JUDGED else ()
        parts = (
            self.check.quality.value,
            self.check.name,
            self.layer.value if self.layer is not None else "",
            self.unit.kind.value,
            self.evidence.digest or line_digest(self.evidence.text),
            *judged,
        )
        return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Notice:
    """Something a reviewer should see that is not a finding."""

    message: str


# --- Pure helpers ------------------------------------------------------------


def normalised(line: str) -> str:
    """An offending line as identity reads it: every run of whitespace one
    space, none at either end."""
    return " ".join(line.split())


def line_digest(line: str) -> str:
    """The digest of an offending line as identity reads it."""
    return hashlib.sha256(normalised(line).encode("utf-8")).hexdigest()


def _offending_line(evidence: Evidence, sources: Mapping[str, bytes]) -> str:
    """The source line the evidence locates, or the first line of the check's
    own text when the location is not a source line (a record's row)."""
    data = sources.get(evidence.path)
    lines = source_lines(data.decode("utf-8", "replace")) if data is not None else []
    if not 1 <= evidence.line <= len(lines):
        return next(iter(source_lines(evidence.text)), "")
    return lines[evidence.line - 1]


def quoted(
    findings: tuple[Finding, ...], sources: Mapping[str, bytes], bound: int
) -> tuple[Finding, ...]:
    """Each finding with its evidence set to the offending line, stripped and
    cut at the evidence bound: never more of the unit than that one line.
    The whole line's digest is kept, so the cut never reaches identity."""
    return tuple(
        replace(f, evidence=_quote(f.evidence, sources, bound)) for f in findings
    )


def _quote(evidence: Evidence, sources: Mapping[str, bytes], bound: int) -> Evidence:
    line = _offending_line(evidence, sources)
    return replace(evidence, text=line.strip()[:bound], digest=line_digest(line))
