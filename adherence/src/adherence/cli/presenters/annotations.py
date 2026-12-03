"""cli/presenters/annotations.py -- an inconclusive Report as PR warnings.

Inconclusive passes the gate (the design's Key Decisions, Inconclusive at
the gate), so a judge that is down or a declaration judged undeclared
would pass unseen if its reasons were only in the job log and summary
(tds-utils Issue#884). This presenter writes each reason of an
inconclusive verdict as a GitHub workflow `::warning` command, which the
workflow prints after the judgement, so the pull request shows it. Every
other verdict writes nothing: lowered and not run already fail the job.
A reason can carry author-controlled text, so it is stripped of control
characters (one command per line, never a second) and its percent signs
are escaped, as GitHub decodes the message's percent escapes (Security
mitigations).
"""

from __future__ import annotations

from adherence.cli.presenters.plain import without_controls
from adherence.domain.report import Recorded, Report, Verdict

# --- Constants ---------------------------------------------------------------

WARNING = "::warning title=Adherence inconclusive::"

# --- Helpers -----------------------------------------------------------------


def _message(reason: str) -> str:
    """A reason as one workflow command's message: on one line, and with
    no percent escape GitHub would decode."""
    return without_controls(reason).replace("%", "%25")


# --- Presenter ---------------------------------------------------------------


def report_annotations(report: Report, recorded: Recorded | None = None) -> str:
    """One warning line per reason of an inconclusive verdict; nothing for
    any other verdict or for a measurement."""
    del recorded  # a presenter's signature; the warning is the verdict's alone
    if report.verdict is not Verdict.INCONCLUSIVE:
        return ""
    return "".join(f"{WARNING}{_message(reason)}\n" for reason in report.reasons)
