from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Failure:
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass
class Score:
    value: float
    metrics: dict[str, float | int | bool | str | None] = field(default_factory=dict)
    failures: list[Failure] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.failures

    def require(self, condition: bool, code: str, message: str) -> None:
        if not condition:
            self.failures.append(Failure(code, message))

    def as_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "passed": self.passed,
            "metrics": self.metrics,
            "failures": [failure.as_dict() for failure in self.failures],
            "details": self.details,
        }
