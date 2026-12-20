"""
Aggregate clinician feedback into false-positive rates.

Pure functions: they take the rows already read from the audit log, so they are easy to
test and cannot touch the database. Nothing here changes scoring; it only summarises what
clinicians recorded so a person can decide whether thresholds need tuning.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Iterable, Optional

UNASSIGNED_WARD = "(unassigned)"
NO_SYNDROME = "(none)"


class _Counts:
    __slots__ = ("escalations", "true_positive", "false_positive", "uncertain")

    def __init__(self) -> None:
        self.escalations = 0
        self.true_positive = 0
        self.false_positive = 0
        self.uncertain = 0

    def add(self, label: Optional[str]) -> None:
        self.escalations += 1
        if label == "TRUE_POSITIVE":
            self.true_positive += 1
        elif label == "FALSE_POSITIVE":
            self.false_positive += 1
        elif label == "UNCERTAIN":
            self.uncertain += 1

    def as_dict(self, key: Optional[str] = None) -> dict:
        reviewed = self.true_positive + self.false_positive + self.uncertain
        decided = self.true_positive + self.false_positive
        out = {
            "escalations": self.escalations,
            "reviewed": reviewed,
            "true_positive": self.true_positive,
            "false_positive": self.false_positive,
            "uncertain": self.uncertain,
            # False positives among reviews that made a call; UNCERTAIN is left out.
            "false_positive_rate": round(self.false_positive / decided, 4) if decided else None,
        }
        return {"key": key, **out} if key is not None else out


def _syndromes(raw: Optional[str]) -> list[str]:
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    names = [s for s in parsed if isinstance(s, str)] if isinstance(parsed, list) else []
    return names or [NO_SYNDROME]


def summarize_feedback(
    rows: Iterable[tuple[str, Optional[str], Optional[str]]],
    ward_of_patient: dict[str, str],
) -> dict:
    """
    rows: (patient_id, syndromes_fired JSON, feedback_label) for each original escalation.

    A reading that fired several syndromes counts once in each of them, so the by_syndrome
    figures add up to more than the overall total.
    """
    overall = _Counts()
    by_patient: dict[str, _Counts] = defaultdict(_Counts)
    by_ward: dict[str, _Counts] = defaultdict(_Counts)
    by_syndrome: dict[str, _Counts] = defaultdict(_Counts)

    for patient_id, syndromes_json, label in rows:
        overall.add(label)
        by_patient[patient_id].add(label)
        by_ward[ward_of_patient.get(patient_id, UNASSIGNED_WARD)].add(label)
        for name in _syndromes(syndromes_json):
            by_syndrome[name].add(label)

    def table(groups: dict[str, _Counts]) -> list[dict]:
        rows_out = [c.as_dict(k) for k, c in groups.items()]
        rows_out.sort(key=lambda r: (-r["reviewed"], -(r["false_positive_rate"] or 0), r["key"]))
        return rows_out

    return {
        "overall": overall.as_dict(),
        "by_patient": table(by_patient),
        "by_ward": table(by_ward),
        "by_syndrome": table(by_syndrome),
        "notes": [
            "false_positive_rate = false_positive / (true_positive + false_positive); "
            "UNCERTAIN reviews are excluded, and it is null until a group has a decided review.",
            "Only original escalations count; suppressed repeats and late EMS follow-up rows do not.",
            "Wards are each patient's current assignment, not the ward at the time of the alert.",
            "A reading that fired several syndromes counts once in each, so by_syndrome totals "
            "exceed the overall total.",
            "Small samples are noisy: check 'reviewed' before acting on a rate.",
        ],
    }
