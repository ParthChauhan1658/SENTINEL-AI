"""Clinician feedback on a past escalation."""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class FeedbackLabel(str, Enum):
    TRUE_POSITIVE = "TRUE_POSITIVE"      # the alert was warranted
    FALSE_POSITIVE = "FALSE_POSITIVE"    # the alert was not warranted
    UNCERTAIN = "UNCERTAIN"              # the reviewer cannot tell


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: FeedbackLabel
    # Free text. Do not put identifying details in it: it is exported with the audit log.
    note: Optional[str] = Field(default=None, max_length=2000)
