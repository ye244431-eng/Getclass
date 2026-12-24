from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re
import math
import json

_CAPACITY = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")


@dataclass(frozen=True)
class CourseRow:
    course_serial: str
    course_code: str
    course_name: str
    selected: int
    capacity: int
    lesson_id: str = ""
    elected: bool | None = None
    credits: float | None = None
    time_slots: tuple[tuple[int, int, int, int], ...] = ()
    counts_known: bool = True

    @property
    def available(self) -> bool:
        return self.counts_known and self.selected < self.capacity


def parse_course_rows(raw_rows: Iterable[Mapping[str, object]]) -> list[CourseRow]:
    """Validate normalized table rows extracted from the rendered EAMS DOM."""
    rows: list[CourseRow] = []
    for raw in raw_rows:
        course_serial = str(raw.get("course_serial", "")).strip()
        course_code = str(raw.get("course_code", "")).strip()
        course_name = str(raw.get("course_name", "")).strip()
        capacity_match = _CAPACITY.match(str(raw.get("selected_limit", "")))
        if not course_serial or not capacity_match:
            continue
        rows.append(
            CourseRow(
                course_serial=course_serial,
                course_code=course_code,
                course_name=course_name,
                selected=int(capacity_match.group(1)),
                capacity=int(capacity_match.group(2)),
                lesson_id=str(raw.get("lesson_id", "")).strip(),
                elected=raw.get("elected") if isinstance(raw.get("elected"), bool) else None,
                credits=_credits(raw.get("credits")),
                time_slots=_time_slots(raw.get("time_slots")),
                counts_known=raw.get("counts_known", True) is True,
            )
        )
    return rows


def _credits(value: object) -> float | None:
    try:
        credits = float(value)
        return credits if math.isfinite(credits) and credits >= 0 else None
    except (TypeError, ValueError):
        return None


def _time_slots(value: object) -> tuple[tuple[int, int, int, int], ...]:
    """Accept only an explicit [week, weekday, first_period, last_period] schema."""
    try:
        slots = json.loads(value) if isinstance(value, str) else value
        if not isinstance(slots, (list, tuple)):
            return ()
        normalized = []
        for slot in slots:
            if len(slot) != 4 or any(isinstance(item, bool) or not isinstance(item, int) for item in slot):
                return ()
            week, day, first, last = slot
            if not (1 <= week <= 60 and 1 <= day <= 7 and 1 <= first <= last <= 30):
                return ()
            normalized.append(tuple(slot))
        return tuple(normalized)
    except (TypeError, ValueError):
        return ()
