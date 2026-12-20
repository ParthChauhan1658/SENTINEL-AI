"""
EscalationEngine — post-assessment action orchestrator.

CRITICAL  hard_override_active OR shal_band == CRITICAL
          → EMS + SMS + email + FCM + voice call in parallel
            (notifications: 10 s; EMS: its own 40 s budget)

HIGH      shal_band == HIGH
          → appointment booking + SMS + email

FALL      POSSIBLE_FALL or CONFIRMED_FALL event (at any band below CRITICAL/HIGH)
          → FallProtocol two-stage state machine

All escalation paths write an immutable audit log entry, including escalations
suppressed by the cooldown (see cooldown.py), which are marked SUPPRESSED_COOLDOWN.
NONE path (NOMINAL/ELEVATED/WARNING without fall) → no audit entry.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from app.core.constants import (
    EMERGENCY_DISPATCHED_EVENT,
    EMS_DISPATCHED_AT_KEY,
    EMS_DISPATCHED_AT_TTL_SECONDS,
    ESCALATION_CRITICAL_TIMEOUT_SECONDS,
    ESCALATION_EMS_TIMEOUT_SECONDS,
)
from app.core.metrics import metrics
from app.core.redis_client import RedisClient
from app.db.audit_repository import AuditRepository
from app.models.assessment import RiskAssessment, SHALBand
from app.models.escalation import ActionResult, ActionStatus, EscalationPath, EscalationResult
from app.models.reasoning import (
    DecisionSource,
    DifferentialDiagnosis,
    LLMReasoning,
    RecommendedAction,
)
from app.models.vitals import FallEvent, ProcessedReading
from app.services.appointment_service import AppointmentService
from app.services.cooldown import AlertCooldown, CooldownClaim
from app.services.ems_service import EMSService
from app.services.fall_protocol import FallProtocol
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)


class EscalationEngine:
    """Decides escalation path and coordinates all downstream actions."""

    def __init__(
        self,
        redis_client: RedisClient,
        notification_service: NotificationService,
        ems_service: EMSService,
        appointment_service: AppointmentService,
        fall_protocol: FallProtocol,
        audit_repo: AuditRepository,
        rule_fallback=None,  # RuleFallback — used when no LLM reasoning available
        cooldown: Optional[AlertCooldown] = None,
        notify_timeout: float = ESCALATION_CRITICAL_TIMEOUT_SECONDS,
        ems_timeout: float = ESCALATION_EMS_TIMEOUT_SECONDS,
    ) -> None:
        self.notify_timeout = notify_timeout
        self.ems_timeout    = ems_timeout
        self.cooldown      = cooldown or AlertCooldown(redis_client)
        self._tasks: set[asyncio.Task] = set()
        self._active_falls: dict[str, asyncio.Task] = {}
        self.redis         = redis_client
        self.notify        = notification_service
        self.ems           = ems_service
        self.appointment   = appointment_service
        self.fall_proto    = fall_protocol
        self.audit_repo    = audit_repo
        self.rule_fallback = rule_fallback

    # ── Public entry ──────────────────────────────────────────────────────────

    async def escalate(
        self,
        processed: ProcessedReading,
        assessment: RiskAssessment,
        reasoning: Optional[LLMReasoning] = None,
    ) -> EscalationResult:
        """
        Determine escalation path, execute all actions, write audit log.
        Never raises — exceptions are caught and logged.
        """
        start = time.monotonic()
        pid   = processed.original.patient_id
        fall_event = processed.original.fall_event

        # Ensure we always have a reasoning object for the audit log
        if reasoning is None:
            reasoning = self._generate_fallback_reasoning(processed, assessment)

        # ── Determine escalation path ─────────────────────────────────────────
        if assessment.hard_override_active or assessment.shal_band == SHALBand.CRITICAL:
            path = EscalationPath.CRITICAL
        elif assessment.shal_band == SHALBand.HIGH:
            path = EscalationPath.HIGH
        elif fall_event in (FallEvent.POSSIBLE_FALL, FallEvent.CONFIRMED_FALL):
            path = EscalationPath.FALL
        else:
            path = EscalationPath.NONE

        logger.info(
            "ESCALATION — patient %s band %s path %s score %.1f",
            pid,
            assessment.shal_band.value,
            path.value,
            assessment.final_score,
        )

        # ── Cooldown / de-duplication ─────────────────────────────────────────
        claim: Optional[CooldownClaim] = None
        if path != EscalationPath.NONE:
            path, claim = await self._claim_path(path, processed, assessment)
            if claim is None:
                logger.info("ESCALATION suppressed by cooldown — patient %s path %s", pid, path.value)
                suppressed = ActionResult(
                    action_type="ESCALATION",
                    status=ActionStatus.SUPPRESSED_COOLDOWN,
                    latency_ms=0,
                    detail=(
                        f"{path.value} escalation already sent within the last "
                        f"{self.cooldown.window_seconds}s"
                    ),
                )
                return await self._finish(
                    processed, assessment, reasoning, path, [suppressed], start
                )

        if path == EscalationPath.FALL:
            return self._start_fall(processed, assessment, reasoning, claim, start)
        return await self._execute(processed, assessment, reasoning, path, claim, start)

    # ── Background work ───────────────────────────────────────────────────────

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)                      # keep a strong reference
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self) -> None:
        """Wait for all background escalation work to finish."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def shutdown(self, grace_seconds: Optional[float] = None) -> None:
        """
        Stop background work. Fall countdowns are cancelled immediately; in-flight
        EMS dispatches get up to `grace_seconds` (default: the EMS budget) to finish.
        Anything interrupted is audited as FAILED.
        """
        for task in self._active_falls.values():
            task.cancel()
        if self._tasks:
            await asyncio.wait(
                list(self._tasks),
                timeout=self.ems_timeout if grace_seconds is None else grace_seconds,
            )
        for task in list(self._tasks):
            task.cancel()
        await self.drain()

    def _start_fall(
        self,
        processed: ProcessedReading,
        assessment: RiskAssessment,
        reasoning: LLMReasoning,
        claim: Optional[CooldownClaim],
        start: float,
    ) -> EscalationResult:
        """
        Run the fall protocol (30 s monitoring + 60 s countdown) in the background
        so ingestion keeps flowing. At most one protocol runs per patient; its audit
        entry is written when it finishes.
        """
        pid = processed.original.patient_id
        running = self._active_falls.get(pid)
        if running is not None and not running.done():
            detail = "Fall protocol already running for this patient"
        else:
            detail = "Fall protocol started in the background"
            task = self._spawn(
                self._fall_task(processed, assessment, reasoning, claim, start),
                name=f"fall-{pid}",
            )
            self._active_falls[pid] = task
        return EscalationResult(
            patient_id=pid,
            escalation_path=EscalationPath.FALL,
            actions=[ActionResult(
                action_type="FALL", status=ActionStatus.PENDING, latency_ms=0, detail=detail,
            )],
            total_latency_ms=(time.monotonic() - start) * 1000,
            all_succeeded=False,
            escalated_at=datetime.now(timezone.utc),
        )

    async def _fall_task(self, processed, assessment, reasoning, claim, start) -> None:
        try:
            await self._execute(processed, assessment, reasoning, EscalationPath.FALL, claim, start)
        except asyncio.CancelledError:
            pid = processed.original.patient_id
            logger.error("Fall protocol for %s interrupted before completion", pid)
            if claim is not None:
                await self.cooldown.release(claim)
            await self._finish(
                processed, assessment, reasoning, EscalationPath.FALL,
                [ActionResult(
                    action_type="FALL", status=ActionStatus.FAILED, latency_ms=0,
                    detail="Fall protocol interrupted by shutdown",
                )],
                start,
            )
            raise

    # ── Execution ─────────────────────────────────────────────────────────────

    async def _claim_path(
        self,
        path: EscalationPath,
        processed: ProcessedReading,
        assessment: RiskAssessment,
    ) -> tuple[EscalationPath, Optional[CooldownClaim]]:
        pid = processed.original.patient_id
        has_fall = processed.original.fall_event != FallEvent.NONE
        claim = await self.cooldown.claim(
            pid,
            path.value,
            override_type=assessment.hard_override_type,
            covers_fall=has_fall and path == EscalationPath.CRITICAL,
        )
        # A suppressed band escalation must not swallow a fall that nothing has handled.
        if claim is None and has_fall and path != EscalationPath.FALL:
            fall_claim = await self.cooldown.claim(pid, EscalationPath.FALL.value)
            if fall_claim is not None:
                return EscalationPath.FALL, fall_claim
        return path, claim

    async def _execute(
        self,
        processed: ProcessedReading,
        assessment: RiskAssessment,
        reasoning: LLMReasoning,
        path: EscalationPath,
        claim: Optional[CooldownClaim],
        start: float,
    ) -> EscalationResult:
        pid = processed.original.patient_id
        actions: list[ActionResult] = []
        late_ems: list[asyncio.Task] = []
        raised = False
        try:
            if path == EscalationPath.CRITICAL:
                actions = await self._critical_path(processed, assessment, reasoning, late_ems)
            elif path == EscalationPath.HIGH:
                actions = await self._high_path(processed, assessment, reasoning)
            elif path == EscalationPath.FALL:
                actions = await self.fall_proto.handle(processed, assessment, reasoning)
            # NONE: no actions
        except Exception as exc:
            raised = True
            logger.error(
                "Escalation path %s raised for patient %s: %s", path.value, pid, exc
            )

        if any(a.action_type == "EMS" and a.status == ActionStatus.SUCCESS for a in actions):
            await self._mark_ems_dispatched(pid)

        if claim is not None and (raised or self._should_release(actions)):
            await self.cooldown.release(claim)

        if path != EscalationPath.NONE and actions and all(
            a.status == ActionStatus.SKIPPED and "disabled by configuration" in (a.detail or "")
            for a in actions
        ):
            logger.error(
                "ESCALATION %s for patient %s reached NOBODY — every channel is disabled",
                path.value, pid,
            )

        result = await self._finish(processed, assessment, reasoning, path, actions, start)
        for ems_task in late_ems:
            self._spawn(
                self._ems_follow_up(
                    ems_task, processed, assessment, reasoning, claim, actions, start,
                    result.escalation_id,
                ),
                name=f"ems-follow-up-{pid}",
            )
        return result

    async def _ems_follow_up(
        self, ems_task, processed, assessment, reasoning, claim, earlier, start,
        escalation_id: str,
    ) -> None:
        """Record the outcome of an EMS dispatch that outlived the notification window."""
        pid = processed.original.patient_id
        try:
            outcome = await ems_task
        except asyncio.CancelledError:
            logger.error("EMS dispatch for %s interrupted before completion", pid)
            await self._finish(
                processed, assessment, reasoning, EscalationPath.CRITICAL,
                [ActionResult(
                    action_type="EMS", status=ActionStatus.FAILED, latency_ms=0,
                    detail="EMS dispatch interrupted by shutdown",
                )],
                start, follow_up=True, escalation_id=escalation_id,
            )
            raise
        if outcome.status == ActionStatus.SUCCESS:
            await self._mark_ems_dispatched(pid)
        elif claim is not None:
            others = [a for a in earlier if a.action_type != "EMS"]
            if self._should_release(others + [outcome]):
                await self.cooldown.release(claim)
        await self._finish(
            processed, assessment, reasoning, EscalationPath.CRITICAL,
            [outcome], start, follow_up=True, escalation_id=escalation_id,
        )

    async def _mark_ems_dispatched(self, patient_id: str) -> None:
        try:
            client = await self.redis.get_client()
            await client.set(
                EMS_DISPATCHED_AT_KEY.format(patient_id=patient_id),
                str(time.time()),
                ex=EMS_DISPATCHED_AT_TTL_SECONDS,
            )
        except Exception as exc:
            logger.warning("Could not record EMS dispatch for %s: %s", patient_id, exc)

    @staticmethod
    def _should_release(actions: list[ActionResult]) -> bool:
        """Release the cooldown when nobody was reached, or a fall was a false alarm."""
        if any(a.action_type == "FALL" and a.status == ActionStatus.SKIPPED for a in actions):
            return True
        statuses = {a.status for a in actions}
        return ActionStatus.FAILED in statuses and not (
            statuses & {ActionStatus.SUCCESS, ActionStatus.PENDING}
        )

    async def _finish(
        self,
        processed: ProcessedReading,
        assessment: RiskAssessment,
        reasoning: LLMReasoning,
        path: EscalationPath,
        actions: list[ActionResult],
        start: float,
        follow_up: bool = False,
        escalation_id: Optional[str] = None,
    ) -> EscalationResult:
        pid = processed.original.patient_id
        total_latency = (time.monotonic() - start) * 1000
        all_succeeded = all(
            a.status in (
                ActionStatus.SUCCESS, ActionStatus.SKIPPED, ActionStatus.SUPPRESSED_COOLDOWN
            )
            for a in actions
        )

        result = EscalationResult(
            patient_id=pid,
            escalation_path=path,
            actions=actions,
            total_latency_ms=total_latency,
            all_succeeded=all_succeeded,
            follow_up=follow_up,
            **({"escalation_id": escalation_id} if escalation_id else {}),
            escalated_at=datetime.now(timezone.utc),
        )

        metrics.record_escalation(result)

        # Write audit log for every non-NONE escalation
        if path != EscalationPath.NONE:
            try:
                entry = await self.audit_repo.build_entry(
                    reasoning=reasoning,
                    assessment=assessment,
                    processed=processed,
                    escalation_result=result,
                )
                await self.audit_repo.insert(entry)
                logger.info(
                    "Audit log written — patient %s path %s latency %.0fms",
                    pid,
                    path.value,
                    total_latency,
                )
            except Exception as exc:
                logger.error(
                    "Failed to write audit log for patient %s: %s", pid, exc
                )

        return result

    # ── Escalation paths ──────────────────────────────────────────────────────

    async def _critical_path(
        self,
        processed: ProcessedReading,
        assessment: RiskAssessment,
        reasoning: LLMReasoning,
        late_ems: list[asyncio.Task],
    ) -> list[ActionResult]:
        """
        CRITICAL: EMS + SMS + email + FCM + voice call dispatched in parallel.

        SMS / email / FCM / voice share `notify_timeout`; each is failed on its
        own if it overruns. EMS has a separate budget (`ems_timeout`). If it is
        still retrying when the notification window closes it is reported as
        PENDING and moved to `late_ems`, so it neither starves the other actions
        nor holds up ingestion.
        """
        pid = processed.original.patient_id
        logger.info("ESCALATION CRITICAL path — patient %s", pid)
        started = time.monotonic()

        ems_task = self._spawn(
            self._dispatch_ems(processed, assessment, reasoning), name=f"ems-{pid}"
        )
        others = {
            "SMS": self.notify.send_critical_sms(processed, assessment, reasoning),
            "EMAIL": self.notify.send_critical_email(processed, assessment, reasoning),
            "FCM": self.notify.send_fcm_push(processed, assessment),
            "CALL": self.notify.send_critical_call(processed, assessment),
        }
        tasks = {label: asyncio.ensure_future(coro) for label, coro in others.items()}
        try:
            _, overdue = await asyncio.wait(tasks.values(), timeout=self.notify_timeout)
        finally:
            for task in tasks.values():
                if not task.done():
                    task.cancel()

        results = [self._collect(label, task, task in overdue) for label, task in tasks.items()]

        remaining = max(0.0, self.notify_timeout - (time.monotonic() - started))
        await asyncio.wait({ems_task}, timeout=remaining)
        if ems_task.done():
            ems_result = ems_task.result()
        else:
            late_ems.append(ems_task)
            ems_result = ActionResult(
                action_type="EMS",
                status=ActionStatus.PENDING,
                latency_ms=(time.monotonic() - started) * 1000,
                detail="EMS dispatch still in progress — result will be audited separately",
            )
        actions = [ems_result, *results]

        await self.redis.publish_event(
            f"actions:{pid}",
            {
                "event": EMERGENCY_DISPATCHED_EVENT,
                "patient_id": pid,
                "shal_band": assessment.shal_band.value,
                "final_score": assessment.final_score,
            },
        )
        return actions

    def _collect(self, label: str, task: asyncio.Future, timed_out: bool) -> ActionResult:
        if timed_out:
            logger.error("CRITICAL action %s timed out after %.0fs", label, self.notify_timeout)
            return ActionResult(
                action_type=label, status=ActionStatus.FAILED,
                latency_ms=self.notify_timeout * 1000, detail="Timed out",
            )
        error = task.exception()
        if error is not None:
            logger.warning("CRITICAL action %s raised: %s", label, error)
            return ActionResult(
                action_type=label, status=ActionStatus.FAILED,
                latency_ms=0, detail=str(error),
            )
        return task.result()

    async def _dispatch_ems(self, processed, assessment, reasoning) -> ActionResult:
        """EMS dispatch bounded by its own budget. Only cancellation escapes."""
        try:
            return await asyncio.wait_for(
                self.ems.dispatch(processed, assessment, reasoning), timeout=self.ems_timeout
            )
        except asyncio.TimeoutError:
            detail = f"EMS dispatch exceeded its {self.ems_timeout:.0f}s budget"
        except Exception as exc:
            detail = str(exc)
        logger.error("EMS dispatch failed for %s: %s", processed.original.patient_id, detail)
        return ActionResult(
            action_type="EMS", status=ActionStatus.FAILED, latency_ms=0, detail=detail,
        )

    async def _high_path(
        self,
        processed: ProcessedReading,
        assessment: RiskAssessment,
        reasoning: LLMReasoning,
    ) -> list[ActionResult]:
        """HIGH: appointment booking (priority), then SMS + email in parallel."""
        pid = processed.original.patient_id
        logger.info("ESCALATION HIGH path — patient %s", pid)

        actions: list[ActionResult] = []

        # Appointment first — most important for HIGH escalation
        appt_result = await self.appointment.book_urgent_appointment(
            processed, assessment, reasoning
        )
        actions.append(appt_result)

        # SMS and email in parallel
        raw = await asyncio.gather(
            self.notify.send_critical_sms(processed, assessment, reasoning),
            self.notify.send_critical_email(processed, assessment, reasoning),
            return_exceptions=True,
        )
        for label, item in zip(["SMS", "EMAIL"], raw):
            if isinstance(item, Exception):
                logger.warning("HIGH action %s raised: %s", label, item)
                actions.append(
                    ActionResult(
                        action_type=label,
                        status=ActionStatus.FAILED,
                        latency_ms=0,
                        detail=str(item),
                    )
                )
            else:
                actions.append(item)

        return actions

    # ── Fallback reasoning builder ────────────────────────────────────────────

    def _generate_fallback_reasoning(
        self,
        processed: ProcessedReading,
        assessment: RiskAssessment,
    ) -> LLMReasoning:
        """Generate minimal rule-based reasoning for FALL events without LLM output."""
        if self.rule_fallback is not None:
            try:
                return self.rule_fallback.reason(processed, assessment)
            except Exception as exc:
                logger.warning(
                    "Rule fallback failed in escalation engine: %s", exc
                )

        # Absolute floor — never fails
        orig = processed.original
        now  = datetime.now(timezone.utc)
        return LLMReasoning(
            patient_id=orig.patient_id,
            session_id=orig.session_id,
            reading_id=orig.reading_id,
            timestamp=orig.timestamp,
            decision_source=DecisionSource.RULE_BASED,
            shal_band=assessment.shal_band.value,
            final_score=assessment.final_score,
            reasoning_summary=(
                f"Fall event detected — score {assessment.final_score}/100."
            ),
            differential_diagnoses=[
                DifferentialDiagnosis(
                    diagnosis="Fall with potential injury",
                    probability=0.70,
                    supporting_evidence=["Fall event reported by wearable"],
                    against_evidence=[],
                    clinical_source="SENTINEL fall protocol",
                )
            ],
            recommended_actions=[
                RecommendedAction(
                    action="Assess patient for fall-related injury",
                    urgency="IMMEDIATE",
                    rationale="Fall event confirmed",
                )
            ],
            confidence=0.65,
            considered_and_discarded=[],
            vitals_snapshot=dict(processed.validated_vitals),
            syndromes_fired=list(assessment.sl3.syndromes_fired),
            trends_fired=list(assessment.sl4.trends_fired),
            hard_override_type=assessment.hard_override_type,
            model_used=None,
            latency_ms=0.0,
            reasoned_at=now,
        )
