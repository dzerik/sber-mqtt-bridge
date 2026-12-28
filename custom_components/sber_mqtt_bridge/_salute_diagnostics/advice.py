"""Evaluate integration-specific rules on an already sanitized fact snapshot."""

from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from typing import Any, Literal

Severity = Literal["error", "warning", "info", "ok"]
Verdict = Literal["ok", "warning", "broken"]


@dataclass(frozen=True)
class Finding:
    """One observation in the diagnostic panel."""

    code: str
    severity: Severity
    title: str
    detail: str
    action: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


type Rule = Callable[[dict[str, Any]], Finding | None]


def evaluate(
    summary: dict[str, Any],
    rules: Iterable[Rule],
    *,
    clean_detail: str,
) -> tuple[Verdict, list[Finding]]:
    """Preserve rule order and distinguish informative findings from a clean report."""
    findings = [finding for rule in rules if (finding := rule(summary)) is not None]
    severity = {finding.severity for finding in findings}
    if "error" in severity:
        return "broken", findings
    if "warning" in severity:
        return "warning", findings
    if not findings:
        findings.append(Finding("clean", "ok", "No issues detected", clean_detail))
    return "ok", findings
