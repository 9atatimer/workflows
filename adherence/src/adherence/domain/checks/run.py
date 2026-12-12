"""domain/checks/run.py -- every target-level check over one CodeModel.

The checks implemented so far, by catalog name; measure calls run_checks
once per target.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from adherence.domain.checks import (
    behavior,
    complete,
    composable,
    ddd,
    hexagonal,
    injectable,
    law,
    layered,
    radar,
)
from adherence.domain.checks.outcome import (
    CheckFunction,
    CheckOutcome,
    RadarCheckFunction,
)
from adherence.domain.coverage import Coverage
from adherence.domain.declaration import Declaration
from adherence.domain.finding import Finding
from adherence.domain.model import (
    CodeLanguage,
    CodeModel,
    Layer,
    UnitKind,
    language_of,
    within,
    without,
)
from adherence.domain.parameters import Parameters
from adherence.domain.qualities import CATALOG, Check, Quality
from adherence.domain.questions import Ask
from adherence.domain.records import DesignRecords, Radar, RecordsUnavailable
from adherence.domain.report import FinishedCheck

# --- Constants ---------------------------------------------------------------

TARGET_CHECKS: Mapping[str, CheckFunction] = {
    "Grep": hexagonal.grep,
    "Arrow": layered.arrow,
    "Swap": hexagonal.swap,
    "Change": hexagonal.change,
    "Stub": complete.stub,
    "Complexity": complete.complexity,
    "Duplication": complete.duplication,
    "Done": complete.done,
    "Real assertion": behavior.real_assertion,
    "Public surface": behavior.public_surface,
    "Kept test": behavior.kept_test,
    "Then asserted": behavior.then_asserted,
    "No nesting": composable.no_nesting,
    "Helpers take values": composable.helpers_take_values,
    "Values in and out": composable.values_in_and_out,
    "Ports as keywords": injectable.ports_as_keywords,
    "No self-wiring": injectable.no_self_wiring,
    "No reach": injectable.no_reach,
    "Language": ddd.language,
    "Boundary": ddd.boundary,
    "Anemic": ddd.anemic,
    "Decision": ddd.decision,
    "Trace": ddd.trace,
    "Purity": law.purity,
    "Wiring": layered.wiring,
    "Anatomy": law.anatomy,
    "Kind": law.kind,
}
RADAR_CHECKS: Mapping[str, RadarCheckFunction] = {
    "Dependency": radar.dependency,
    "Edge only": radar.edge_only,
    "Hand-rolled": complete.hand_rolled,
}
NO_RADAR = RecordsUnavailable("no radar was read")
CHANGE_LEVEL = "a change-level check: it runs when a change is judged"
NOT_IN_SUITE = "not implemented in this suite version"
# The checks each language's model is complete enough for, for a language
# whose model holds only some facts (task-070); a language not named here
# is read by every check. Any other check runs without that language's
# files and reports each file it skipped (DESIGN.ARCH-ADHERENCE.md, G11).
# Complexity is absent for shell until a complexity adapter shows it
# covers shell (task-070: "only where lizard covers the language").
# GDScript's model holds imports, regions, bodies, types and signatures,
# calls and what they resolve to, and GUT's tests and assertions, and
# lizard and jscpd both read it. It is read by no check that needs a port
# told by its interface (GDScript has none: a port is a base class with
# default bodies, so Swap, Wiring, Purity, Ports as keywords, No
# self-wiring, Helpers take values and Values in and out cannot tell one),
# the vocabulary's names for its own types, environment, globals or
# mechanisms (Language, Grep, No reach), a nested func (No nesting), a
# write (Boundary), or a package's name (a GDScript import names a script).
# The checks that read the design records or the radar: under nested
# declarations each runs once per records scope, over that scope's units
# against that scope's records and radar.
RECORD_READING = frozenset(
    {
        "Change",
        "Trace",
        "Public surface",
        "Kept test",
        "Then asserted",
        "Language",
        *RADAR_CHECKS,
    }
)
READ_BY: Mapping[str, frozenset[str]] = {
    CodeLanguage.SHELL.value: frozenset({"Anatomy", "Stub", "Dependency"}),
    CodeLanguage.GDSCRIPT.value: frozenset(
        {
            "Arrow",
            "Anatomy",
            "Stub",
            "Complexity",
            "Duplication",
            "Trace",
            "Change",
            "Kept test",
            "Public surface",
            "Then asserted",
            "Real assertion",
        }
    ),
}

# --- Values ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Checked:
    """What the target-level checks did: the checks that ran, their
    findings, the questions they put to the judge, and every check that did
    not run, with why."""

    ran: tuple[Check, ...]
    findings: tuple[Finding, ...]
    coverage: tuple[Coverage, ...]
    questions: tuple[Ask, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordScope:
    """The files whose nearest governing declarations name one design
    record and one radar, the declaration as that scope reads it, and the
    records and radar read for it."""

    paths: frozenset[str]
    declaration: Declaration
    records: DesignRecords | RecordsUnavailable
    radar: Radar | RecordsUnavailable


# --- Pure helpers ------------------------------------------------------------


def _not_run(check: Check) -> Coverage:
    """Why a check the suite has no function for did not run."""
    if check.quality is Quality.DECLARED:
        return Coverage(CHANGE_LEVEL, check=check.name)
    return Coverage(NOT_IN_SUITE, check=check.name)


def reads_language(check: Check, language: str | None) -> bool:
    """Whether the check reads a language (None: a file in none)."""
    if language is None or language not in READ_BY:
        return True
    return check.name in READ_BY[language]


def reads(check: Check, path: str) -> bool:
    """Whether the check reads the language a file is written in."""
    return reads_language(check, language_of(path))


def unread_by(check: Check, model: CodeModel) -> tuple[str, ...]:
    """Every file whose language the check does not read: the language its
    unit was measured in, else the one its extension names."""
    return tuple(
        u.path
        for u in model.units
        if u.kind is UnitKind.FILE
        and not reads_language(check, u.language or language_of(u.path))
    )


def judged_without(
    findings: Sequence[Finding], skipped: frozenset[Layer], unread: Sequence[str]
) -> tuple[tuple[Finding, ...], tuple[Coverage, ...]]:
    """A check's findings when it skipped files of the `unread` languages
    lying in the `skipped` layers: an absence it claims of the code, marked
    with the layers that could answer it, is coverage when a skipped file
    lies in one of them, since that file may hold what it found missing
    (DESIGN.ARCH-ADHERENCE.md, G11: what is not measured is reported as
    uncovered); every other finding stands (Issue#958)."""
    demoted = [f for f in findings if f.answerable_in & skipped]
    if not demoted:
        return tuple(findings), ()
    why = f"not judged: the check does not read {', '.join(unread)}"
    return (
        tuple(f for f in findings if not f.answerable_in & skipped),
        tuple(Coverage(f"{f.subject}: {why}", check=f.check.name) for f in demoted),
    )


@dataclass(frozen=True, slots=True)
class _Inputs:
    """What every target-level check is given."""

    model: CodeModel
    declaration: Declaration
    records: DesignRecords | RecordsUnavailable
    parameters: Parameters
    radar: Radar | RecordsUnavailable
    checks: Mapping[str, CheckFunction]

    def over(self, model: CodeModel) -> _Inputs:
        return replace(self, model=model)


def _outcome(check: Check, given: _Inputs) -> CheckOutcome | None:
    """The check's outcome, or None when the suite has no function for it."""
    run = given.checks.get(check.name)
    if run is not None:
        return run(given.model, given.declaration, given.records, given.parameters)
    on_radar = RADAR_CHECKS.get(check.name)
    if on_radar is not None:
        return on_radar(given.model, given.declaration, given.radar, given.parameters)
    return None


def _scoped_outcome(
    check: Check, given: _Inputs, scopes: Sequence[RecordScope]
) -> CheckOutcome | None:
    """A record-reading check run once per records scope, over that scope's
    files against its records and radar, the outcomes together: it ran if
    it ran in any scope."""
    files = frozenset(u.path for u in given.model.units)
    outcomes: list[CheckOutcome] = []
    for scope in scopes:
        outcome = _outcome(
            check,
            replace(
                given,
                model=without(given.model, files - scope.paths),
                declaration=scope.declaration,
                records=scope.records,
                radar=scope.radar,
            ),
        )
        if outcome is None:
            return None
        outcomes.append(outcome)
    return CheckOutcome(
        tuple(f for o in outcomes for f in o.findings),
        tuple(c for o in outcomes for c in o.coverage),
        any(o.ran for o in outcomes),
        tuple(q for o in outcomes for q in o.questions),
    )


def _raises(check: Check, given: _Inputs) -> bool:
    """Whether the check raises over the inputs."""
    try:
        _outcome(check, given)
    except Exception:  # the check boundary: any error a check raises
        return True
    return False


def _errored(check: Check, error: Exception, given: _Inputs) -> CheckOutcome:
    """The coverage of a check that raised: naming each file it raises on
    when run over that file alone, or the whole check when it raises on
    none alone, with the error."""
    reason = f"the check failed: {type(error).__name__}: {error}"
    files = sorted({u.path for u in given.model.units if u.kind is UnitKind.FILE})
    named = [p for p in files if _raises(check, given.over(within(given.model, {p})))]
    return CheckOutcome(
        coverage=tuple(Coverage(reason, check=check.name, path=p) for p in named)
        or (Coverage(reason, check=check.name),),
        ran=False,
    )


def each_check(
    model: CodeModel,
    declaration: Declaration,
    records: DesignRecords | RecordsUnavailable,
    parameters: Parameters,
    *,
    radar: Radar | RecordsUnavailable = NO_RADAR,
    checks: Mapping[str, CheckFunction] = TARGET_CHECKS,
    scopes: Sequence[RecordScope] = (),
) -> Iterator[FinishedCheck]:
    """Every check over the model, in catalog order, each as it finishes: an
    implemented one by its outcome, with the questions a judged one puts to
    the judge, any other as coverage. The Radar-true
    checks read the radar. Given two or more records `scopes`, each check
    that reads the records or the radar runs once per scope. A check that
    raises is caught here, once, and is coverage naming the error."""
    given = _Inputs(model, declaration, records, parameters, radar, checks)
    layered = _layers_by_path(model)
    languages = {
        u.path: u.language or language_of(u.path)
        for u in model.units
        if u.kind is UnitKind.FILE
    }
    for check in CATALOG:
        unread = unread_by(check, model)
        scoped = given.over(without(model, unread))
        outcome = _caught_outcome(check, scoped, scopes)
        if outcome is None:
            yield FinishedCheck(check, coverage=(_not_run(check),), ran=False)
            continue
        yield _finished(check, outcome, unread, layered, languages)


def _layers_by_path(model: CodeModel) -> dict[str, set[Layer]]:
    """The layers each file's units are in; a file in no layer is absent,
    since it is already coverage (domain/coverage, UNASSIGNED)."""
    layered: dict[str, set[Layer]] = {}
    for u in model.units:
        if u.layer is not None:
            layered.setdefault(u.path, set()).add(u.layer)
    return layered


def _caught_outcome(
    check: Check, scoped: _Inputs, scopes: Sequence[RecordScope]
) -> CheckOutcome | None:
    """The check's outcome, once per records scope when there are two or
    more and it reads the records; a check that raises is coverage naming
    the error."""
    try:
        if len(scopes) > 1 and check.name in RECORD_READING:
            return _scoped_outcome(check, scoped, scopes)
        return _outcome(check, scoped)
    except Exception as error:  # the check boundary (Use-case surface)
        return _errored(check, error, scoped)


def _finished(
    check: Check,
    outcome: CheckOutcome,
    unread: Sequence[str],
    layered: Mapping[str, set[Layer]],
    languages: Mapping[str, str | None],
) -> FinishedCheck:
    """The check finished: each layered file it skipped as coverage, and
    the absences such a file could answer demoted to coverage too
    (judged_without)."""
    skipped = tuple(
        Coverage(f"does not read {languages[path]}", check=check.name, path=path)
        for path in unread
        if path in layered and outcome.ran
    )
    findings, unjudged = judged_without(
        outcome.findings,
        frozenset(layer for c in skipped if c.path for layer in layered[c.path]),
        sorted({str(languages[c.path]) for c in skipped if c.path}),
    )
    return FinishedCheck(
        check,
        findings,
        (*skipped, *unjudged, *outcome.coverage),
        ran=outcome.ran,
        questions=outcome.questions,
    )


def gathered(finished: Iterator[FinishedCheck] | tuple[FinishedCheck, ...]) -> Checked:
    """What the finished checks did, together."""
    done = tuple(finished)
    return Checked(
        ran=tuple(f.check for f in done if f.ran),
        findings=tuple(finding for f in done for finding in f.findings),
        coverage=tuple(c for f in done for c in f.coverage),
        questions=tuple(q for f in done for q in f.questions),
    )


def run_checks(
    model: CodeModel,
    declaration: Declaration,
    records: DesignRecords | RecordsUnavailable,
    parameters: Parameters,
    *,
    radar: Radar | RecordsUnavailable = NO_RADAR,
    checks: Mapping[str, CheckFunction] = TARGET_CHECKS,
) -> Checked:
    """Every implemented check over the model, in catalog order; every
    other check is coverage, and the questions the judged ones put to the
    judge (each_check, gathered)."""
    return gathered(
        each_check(model, declaration, records, parameters, radar=radar, checks=checks)
    )
