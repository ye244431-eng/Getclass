from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from .config import CourseTarget, MonitorConfig
from .eams import CourseRow
from .http_client import CoursePageNotReadyError, EamsHttpSession, LoginRequiredError, SelectionResult, SubmissionStoppedError, classify_failure_reason
from .notifications import NotificationEvent, Notifier
from .storage import INCOMPLETE_SELECTION_STATUSES, SelectionAttempt, StatusRecord, StatusStore
from .performance import Performance


class CourseMonitor:
    def __init__(
        self,
        config: MonitorConfig,
        browser: EamsHttpSession,
        store: StatusStore,
        notifier: Notifier | None = None,
        interactive: bool = False,
        verification_delays: tuple[float, ...] | None = None,
    ) -> None:
        self._config = config
        self._browser = browser
        self._store = store
        self._notifier = notifier or Notifier(config.notifications)
        self._owns_notifier = notifier is None
        self._interactive = interactive
        self._verification_delays = config.verification_delays if verification_delays is None else verification_delays
        self._verification_override = verification_delays is not None
        self._selection_locks: dict[str, asyncio.Lock] = {}
        self._submission_gate = asyncio.Lock()
        self._automatic_submissions_enabled = True
        self._camping = False
        self._manual_retry_serials: set[str] = set()
        self._seen_open: set[str] = set()  # Notification deduplication only.
        self.waiting: dict[str, str] = {}
        self._verifications: dict[str, asyncio.Task] = {}
        self.performance = getattr(browser, "performance", None) or Performance()
        self._last_unavailable_status = ""
        self._consecutive_failures = 0
        self.last_rows: list[CourseRow] = []
        self.last_records: list[StatusRecord] = []
        self.next_check_at: str | None = None
        self._background_task: asyncio.Task | None = None
        self._reconcile_counts: dict[int, int] = {}
        self._success_due: dict[str, tuple[float, int]] = {}
        self._hot_until = 0.0
        self._burst_until = 0.0
        self._burst_started = 0.0
        self._burst_count = 0
        self._burst_request_baseline = 0
        self._observed_request_errors = 0
        self._open_observed_at: dict[str, float] = {}
        self._unknown_count = 0
        self._apply_quota_policy()
        if isinstance(browser, EamsHttpSession):
            browser.submission_allowed = self._submission_allowed
        self._store.cleanup_history(config.history_retention_days)

    @property
    def metrics(self) -> dict:
        return {"dispatch_latency_ms": self.performance.latest("dispatch"),
                "verify_latency_ms": self.performance.latest("verify"),
                "unknown_count": self._unknown_count}

    def _submission_allowed(self, serial: str) -> bool:
        return (self._automatic_submissions_enabled or serial in self._manual_retry_serials) and not self._last_unavailable_status and any(target.course_serial == serial and target.enabled and target.auto_click for target in self._config.courses)

    def _apply_quota_policy(self) -> None:
        self._store.quota_policy = self._config.quota_policy
        self._store.quota_grace_seconds = self._config.unverified_quota_grace_seconds

    @property
    def burst_active(self) -> bool:
        return self._config.burst_enabled and time.monotonic() < self._burst_until and not self._consecutive_failures

    @property
    def fast_polling(self) -> bool:
        return self._config.is_fast_polling(datetime.now(timezone.utc))

    @property
    def effective_poll_interval_seconds(self) -> float:
        """Monitor cadence, independent of per-operation request pacing."""
        base = self._config.poll_delay(datetime.now(timezone.utc))
        if self._camping and self._config.camping_poll_interval_seconds is not None:
            base = min(base, self._config.camping_poll_interval_seconds)
        if self.burst_active:
            base = min(base, self._config.burst_poll_interval_seconds)
        if self._consecutive_failures:
            base = min(300.0, base * (2 ** min(self._consecutive_failures, 4)))
        return base

    def update_config(self, config: MonitorConfig) -> None:
        previous = self._config
        self._config = config
        self._apply_quota_policy()
        if not self._verification_override:
            self._verification_delays = config.verification_delays
        self._notifier.update_config(config.notifications)
        if previous.history_retention_days != config.history_retention_days:
            self._store.cleanup_history(config.history_retention_days)

    def pause_automatic_submissions(self) -> None:
        self._automatic_submissions_enabled = False
        self._camping = False
        self._manual_retry_serials.clear()
        self.waiting.clear()

    def resume_automatic_submissions(self) -> None:
        self._automatic_submissions_enabled = True

    def clear_unavailable_status(self) -> None:
        self._last_unavailable_status = ""
        self._consecutive_failures = 0

    def arm_camping(self) -> None:
        """Treat every currently open target as a fresh camping observation."""
        self._seen_open.clear()
        self.waiting.clear()
        self._camping = True
        self.resume_automatic_submissions()
        self.start_background_tasks()

    def start_background_tasks(self) -> None:
        if self._background_task is None or self._background_task.done():
            self._background_task = asyncio.create_task(self._background_loop(), name="selection-reconciliation")

    async def _background_loop(self) -> None:
        while True:
            await asyncio.sleep(self._config.reconcile_interval_seconds)
            try:
                now = datetime.now(timezone.utc)
                incomplete = self._store.incomplete_selection_attempts()
                active_ids = {attempt.id for attempt in incomplete}
                for stale_id in list(self._reconcile_counts):
                    if stale_id not in active_ids:
                        self._reconcile_counts.pop(stale_id, None)
                for attempt in incomplete:
                    age = (now - datetime.fromisoformat(attempt.attempted_at)).total_seconds()
                    count = self._reconcile_counts.get(attempt.id, 0)
                    if age < self._config.unverified_reconcile_delay_seconds or count >= self._config.unverified_max_reconcile_attempts:
                        continue
                    if self._selection_lock(attempt.course_serial).locked():
                        continue
                    checked = await self._reconcile_attempt(attempt)
                    if not checked:
                        continue
                    self._reconcile_counts[attempt.id] = count + 1
                    latest = self._store.latest_selection_attempt(attempt.course_serial)
                    if latest and latest.status in INCOMPLETE_SELECTION_STATUSES and count + 1 == self._config.unverified_max_reconcile_attempts:
                        await self._emit("selection_stuck", attempt.course_serial, latest.status, "Automatic verification is exhausted; review this result in EAMS.")
                await self._reverify_successes()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                await self._emit("monitor_error", "", "ERROR", f"Background verification failed: {error}")

    async def _reverify_successes(self) -> None:
        for serial, (due, index) in list(self._success_due.items()):
            if time.monotonic() < due or self._selection_lock(serial).locked():
                continue
            selected = await self._browser.verify_course_selected(serial)
            if selected is False:
                await self._emit("selection_rolled_back", serial, "SELECTION_UNVERIFIED", "A previously selected course disappeared; verify before submitting again.")
            delays = self._config.reverify_after_seconds
            if index + 1 < len(delays):
                self._success_due[serial] = (time.monotonic() + max(0, delays[index + 1] - delays[index]), index + 1)
            else:
                self._success_due.pop(serial, None)

    def _eligible_course_serials(self) -> tuple[str, ...]:
        return tuple(course.course_serial for course in self._config.courses if course.enabled)

    async def _reconcile_attempt(self, attempt: SelectionAttempt) -> bool:
        async with self._selection_lock(attempt.course_serial):
            latest = self._store.latest_selection_attempt(attempt.course_serial)
            if latest is None or latest.id != attempt.id or latest.status not in INCOMPLETE_SELECTION_STATUSES:
                return False
            try:
                selected = await self._browser.verify_course_selected(attempt.course_serial)
            except Exception:
                return False
            if selected is True:
                await self._finish_attempt(
                    latest,
                    "SELECTION_SUCCESS",
                    f"EAMS confirmed that {attempt.course_serial} is in the selected course list.",
                    "selection_reconciled",
                )
            elif selected is False and latest.failure_code != "OUTCOME_UNKNOWN":
                await self._finish_attempt(
                    latest,
                    "SELECTION_FAILED",
                    f"EAMS confirmed that {attempt.course_serial} is not selected.",
                    "selection_reconciled",
                )
            return True

    async def reconcile_incomplete_attempts(self, course_serials: tuple[str, ...] | None = None) -> None:
        allowed = set(course_serials) if course_serials is not None else None
        for attempt in self._store.incomplete_selection_attempts():
            if allowed is not None and attempt.course_serial not in allowed:
                continue
            await self._reconcile_attempt(attempt)

    def _build_status_records(self, rows: list[CourseRow]) -> list[StatusRecord]:
        return self._store.build_records(self._config.courses, rows)

    def preflight_targets(self, rows: list[CourseRow]) -> list[dict]:
        """Use the same snapshot for preflight and the first scheduled conflict check."""
        self.last_rows = rows
        self._last_unavailable_status = ""
        by_serial = {row.course_serial: row for row in rows}
        results = []
        for target in self._config.courses:
            serial = target.course_serial
            row = by_serial.get(serial)
            action = bool(row) and (not isinstance(self._browser, EamsHttpSession)
                                    or self._browser.has_cached_action(serial))
            previous = self._store.latest_selection_attempt(serial)
            constraint = self._business_constraint(serial) if row else None
            reasons = []
            if not target.enabled or not target.auto_click:
                reasons.append("未授权" if target.enabled else "已停用")
            if not row:
                reasons.append("目录中未找到")
            elif not action:
                reasons.append("缺少选课动作")
            if constraint:
                reasons.append(constraint.status)
            if self._store.auto_decision(serial) != "new" and previous:
                reasons.append(previous.status)
            elected = bool(constraint and constraint.status == "ALREADY_ELECTED")
            known = getattr(self._browser, "selected_list_known", False) or (row and row.elected is not None)
            results.append({
                "course_serial": serial, "authorized": target.enabled and target.auto_click,
                "lesson_id": row.lesson_id if row else "", "action": action,
                "elected": elected if known or elected else None,
                "seats": row.capacity - row.selected if row and row.counts_known else None,
                "credits": row.credits if row else None, "slots_known": bool(row and row.time_slots),
                "ready": not reasons, "reasons": reasons,
            })
        return results

    async def check_once(self, trigger_actions: bool = False, *, background_verify: bool = False) -> list[StatusRecord]:
        previous_unavailable = self._last_unavailable_status
        rows: list[CourseRow] | None = None
        try:
            rows = await self._browser.read_course_rows()
            self.last_rows = rows
            observed_at = time.monotonic()
            targets = self._browser.target_rows(rows) if isinstance(self._browser, EamsHttpSession) else rows
            records = self._build_status_records(targets)
            self._open_observed_at = {record.course_serial: observed_at for record in records if record.status == "OPEN"}
            self._last_unavailable_status = ""
            self._consecutive_failures = 0
            self._update_burst(targets)
        except LoginRequiredError as error:
            records = await self._record_unavailable("LOGIN_REQUIRED", str(error), "session_lost")
        except CoursePageNotReadyError as error:
            records = await self._record_unavailable("PAGE_CHANGED", str(error), "monitor_error")
        except Exception as error:
            records = await self._record_unavailable("ERROR", f"Read-only EAMS poll failed: {error}", "monitor_error")
        self.last_records = records
        if rows is not None and not self._last_unavailable_status:
            await self._handle_open_records(
                records,
                allow_submissions=trigger_actions,
                background_verify=background_verify,
            )
            self._store.record_observations(records)
            if previous_unavailable:
                await self._emit("session_recovered", "", "SESSION_RECOVERED", "The EAMS HTTP session recovered.")
        return records

    def _update_burst(self, rows: list[CourseRow]) -> None:
        if not self._config.burst_enabled:
            return
        now = time.monotonic()
        if isinstance(self._browser, EamsHttpSession):
            metrics = self._browser.request_metrics()
            if metrics["request_errors"] > self._observed_request_errors:
                self._observed_request_errors = metrics["request_errors"]
                self._burst_until = now
                return
        authorized = {target.course_serial for target in self._config.courses if target.enabled and target.auto_click}
        if any(row.course_serial in authorized and 0 < row.capacity - row.selected <= self._config.hot_seat_margin for row in rows):
            self._hot_until = now + self._config.hot_window_seconds
        scheduled = self._config.scheduled_start_at
        near_start = bool(scheduled and 0 <= (scheduled - datetime.now(timezone.utc)).total_seconds() <= self._config.hot_lead_seconds)
        if authorized and (now < self._hot_until or near_start) and now >= self._burst_until + self._config.circuit_open_seconds:
            self._burst_until = now + self._config.burst_duration_seconds
            self._burst_count = 0
            if isinstance(self._browser, EamsHttpSession):
                self._burst_request_baseline = self._browser.request_metrics()["total_requests"]
        if self.burst_active:
            if isinstance(self._browser, EamsHttpSession):
                self._burst_count = self._browser.request_metrics()["total_requests"] - self._burst_request_baseline
            else:
                self._burst_count += 1
            if self._burst_count >= self._config.max_burst_requests:
                self._burst_until = now

    async def _record_unavailable(self, status: str, detail: str, event: str) -> list[StatusRecord]:
        records = self._store.record_unavailable(self._config.courses, status, detail)
        self._consecutive_failures += 1
        if self._last_unavailable_status != status:
            self._last_unavailable_status = status
            await self._emit(event, "", status, detail)
        return records

    async def _handle_open_records(
        self,
        records: list[StatusRecord],
        *,
        allow_submissions: bool = True,
        background_verify: bool = False,
    ) -> None:
        targets = {t.course_serial: t for t in self._config.courses if t.enabled}
        self._seen_open.difference_update(r.course_serial for r in records if r.status in {"FULL", "NOT_FOUND"})
        candidates = [r for r in records if r.status == "OPEN" and r.course_serial in targets]
        candidates.sort(key=lambda r: targets[r.course_serial].priority)
        if allow_submissions:
            self.waiting.clear()
        dispatched = False
        for record in candidates:
            serial = record.course_serial
            target = targets[serial]
            if target not in self._config.courses:
                continue
            first = serial not in self._seen_open
            if allow_submissions and self._automatic_submissions_enabled and target.auto_click:
                if not self._store.auto_attempt_blocked(serial):
                    if self._config.queue_mode and dispatched:
                        self.waiting[serial] = "WAITING_TURN"
                        continue
                    result = await self.select_and_verify(serial, background_verify=background_verify)
                    if result.status in {"SELECTION_LIMIT_REACHED", "CREDIT_LIMIT", "TIME_CONFLICT_LOCAL", "NO_ACTION"}:
                        self.waiting[serial] = result.status
                    elif result.status not in {"ALREADY_ELECTED", "SELECTION_STOPPED"}:
                        dispatched = True
            if not first:
                continue
            self._seen_open.add(serial)
            await self._emit("course_available", serial, record.status, record.detail, record.selected, record.capacity)
            if not target.auto_click and (allow_submissions or self._interactive):
                try:
                    await self._browser.focus_course(serial)
                    self._store.record_event(serial, "ROW_OPENED", "Opened the EAMS course list for manual review.")
                    if self._interactive:
                        await asyncio.to_thread(input, "Review the EAMS course page. Press Enter here when finished: ")
                except Exception as error:
                    self._store.record_event(serial, "ACTION_FAILED", str(error))

    async def trigger_direct_submissions(
        self, *, eligible: set[str] | None = None, background_verify: bool = False,
    ) -> list[SelectionResult]:
        """Only the scheduled path may skip a first OPEN poll."""
        order = {target.course_serial: index for index, target in enumerate(self._config.courses)}
        targets = sorted(
            (target for target in self._config.courses if target.enabled and target.auto_click),
            key=lambda target: (target.priority, order[target.course_serial]),
        )
        results: list[SelectionResult] = []
        now = time.monotonic()
        for target in targets:
            if not self._automatic_submissions_enabled:
                break
            if target not in self._config.courses:
                continue
            if eligible is not None and target.course_serial not in eligible:
                continue
            if self._store.auto_decision(target.course_serial) != "new":
                continue
            self._open_observed_at[target.course_serial] = now
            result = await self.select_and_verify(target.course_serial, skip_open_check=True, background_verify=background_verify)
            results.append(result)
            if result.status == "SELECTION_LIMIT_REACHED":
                break
        return results

    async def select_and_verify(
        self, course_serial: str, force: bool = False, skip_open_check: bool = False, *, background_verify: bool = False,
    ) -> SelectionResult:
        async with self._selection_lock(course_serial):
            return await self._select_and_verify(course_serial, force, skip_open_check, background_verify)

    async def _select_and_verify(
        self, course_serial: str, force: bool = False, skip_open_check: bool = False, background_verify: bool = False,
    ) -> SelectionResult:
        if skip_open_check:
            self._require_target(course_serial)
        else:
            self._require_selectable_target(course_serial)
        blocked = self._business_constraint(course_serial)
        if blocked is not None:
            return blocked
        if not self._automatic_submissions_enabled and not force:
            return SelectionResult("SELECTION_STOPPED", "Automatic selection is stopping; no new request was submitted.")
        if isinstance(self._browser, EamsHttpSession) and not self._browser.has_cached_action(course_serial):
            if force:
                try:
                    await self._browser.read_course_rows()
                except Exception:
                    pass
            if not self._browser.has_cached_action(course_serial):
                return SelectionResult("NO_ACTION", "缺少有效选课动作，等待刷新课程目录。")
        decision = "new" if force else self._store.auto_decision(course_serial)
        if decision == "blocked" or (skip_open_check and decision == "recover"):
            attempt = self._store.latest_selection_attempt(course_serial)
            detail = attempt.detail if attempt is not None else "A previous selection attempt is still blocking automatic submission."
            return SelectionResult("SELECTION_UNVERIFIED", detail)

        async with self._submission_gate:
            attempt = self._store.reserve_selection_attempt(
                course_serial,
                self._config.max_successful_selections,
                eligible_course_serials=self._eligible_course_serials(),
            )
        if attempt is None:
            return SelectionResult(
                "SELECTION_LIMIT_REACHED",
                f"Selection capacity is reserved or confirmed for {self._config.max_successful_selections} course(s).",
            )

        try:
            if isinstance(self._browser, EamsHttpSession):
                self._browser.note_observation(course_serial, self._open_observed_at.get(course_serial, time.monotonic()))
            submitted = await self._submit_with_retries(attempt, skip_open_check=skip_open_check, recovery=decision == "recover")
        except asyncio.CancelledError:
            self._store.set_attempt_metadata(attempt.id, failure_code="OUTCOME_UNKNOWN")
            await self._finish_attempt(attempt, "SELECTION_UNVERIFIED", "Submission or retry was interrupted; verify its outcome.", "selection_unverified")
            raise
        except Exception as error:
            self._store.set_attempt_metadata(attempt.id, failure_code="OUTCOME_UNKNOWN")
            submitted = SelectionResult("SELECTION_OUTCOME_UNKNOWN", f"Selection interrupted: {error}")
        code = submitted.failure_code or classify_failure_reason(submitted.detail)
        if (decision != "recover" and submitted.status == "SELECTION_FAILED"
                and code in {"NOT_OPEN_YET", "RATE_LIMITED", "TRANSIENT"}):
            self._store.set_attempt_metadata(
                attempt.id, failure_code=code,
                cooldown_seconds=max(self._config.submission_interval_seconds, submitted.retry_after_seconds or 0),
            )
        if submitted.status in {"VERIFICATION_REQUIRED", "SELECTION_STOPPED"}:
            return await self._finish_attempt(attempt, submitted.status, submitted.detail, "verification_required" if submitted.status == "VERIFICATION_REQUIRED" else "selection_stopped")
        if self._config.trust_selection_response and submitted.status in {"SELECTION_SUCCESS", "SELECTION_FAILED"}:
            if code == "ALREADY_ELECTED":
                return await self._finish_attempt(attempt, "SELECTION_SUCCESS", submitted.detail, "selection_success")
            return await self._finish_attempt(attempt, submitted.status, submitted.detail, "selection_success" if submitted.status == "SELECTION_SUCCESS" else "selection_failed")
        if submitted.status == "SELECTION_FAILED" and code in {
            "SEAT_FULL",
            "WINDOW_CLOSED",
            "TIME_CONFLICT",
            "CREDIT_LIMIT",
            "NOT_ELIGIBLE",
            "NOT_OPEN_YET",
            "RATE_LIMITED",
        }:
            return await self._finish_attempt(attempt, "SELECTION_FAILED", submitted.detail, "selection_failed")

        self._store.update_selection_attempt(attempt.id, "SELECTION_SUBMITTED", submitted.detail)
        if background_verify:
            task = asyncio.create_task(self._background_verify(attempt, submitted), name=f"verify-{course_serial}")
            self._verifications[course_serial] = task
            return SelectionResult("SELECTION_SUBMITTED", submitted.detail)
        return await self._verify_submitted(attempt, submitted)

    async def wait_for_verifications(self) -> None:
        if self._verifications:
            await asyncio.gather(*tuple(self._verifications.values()))

    async def _background_verify(self, attempt: SelectionAttempt, submitted: SelectionResult) -> None:
        serial = attempt.course_serial
        try:
            async with self._selection_lock(serial):
                latest = self._store.latest_selection_attempt(serial)
                if latest and latest.id == attempt.id and latest.status == "SELECTION_SUBMITTED":
                    await self._verify_submitted(attempt, submitted)
        except Exception as error:
            await self._emit("monitor_error", serial, "ERROR", f"Verification failed: {error}")
        finally:
            if self._verifications.get(serial) is asyncio.current_task():
                self._verifications.pop(serial, None)

    async def _verify_submitted(self, attempt: SelectionAttempt, submitted: SelectionResult) -> SelectionResult:
        started = time.monotonic()
        try:
            return await self._verify_until_deadline(attempt, submitted, started)
        except asyncio.CancelledError:
            self._store.set_attempt_metadata(attempt.id, failure_code="OUTCOME_UNKNOWN")
            await self._finish_attempt(attempt, "SELECTION_UNVERIFIED", "Verification interrupted; verify before retrying.", "selection_unverified")
            raise
        finally:
            self.performance.elapsed("verify", started)

    async def _verify_until_deadline(self, attempt: SelectionAttempt, submitted: SelectionResult, started: float) -> SelectionResult:
        course_serial = attempt.course_serial
        saw_explicit_not_selected = False
        verification_error = ""
        deadline = started + self._config.verification_deadline_seconds
        for delay in self._verification_delays:
            if time.monotonic() + delay >= deadline:
                break
            if delay:
                await asyncio.sleep(delay)
            try:
                selected = await asyncio.wait_for(self._browser.verify_course_selected(course_serial), max(0, deadline - time.monotonic()))
            except Exception as error:
                verification_error = str(error)
                continue
            if selected is True:
                return await self._finish_attempt(attempt, "SELECTION_SUCCESS", f"EAMS confirmed that {course_serial} is in the selected course list.", "selection_success")
            if selected is False:
                saw_explicit_not_selected = True
        if saw_explicit_not_selected and submitted.status not in {"SELECTION_OUTCOME_UNKNOWN", "SELECTION_SUBMITTED"}:
            return await self._finish_attempt(attempt, "SELECTION_FAILED", submitted.detail, "selection_failed")
        detail = f"Submitted {course_serial}, but its selected state is unresolved; background verification will continue."
        if verification_error:
            detail += f" Last error: {verification_error}"
        self._unknown_count += 1
        return await self._finish_attempt(attempt, "SELECTION_UNVERIFIED", detail, "selection_unverified")

    async def _submit_once(self, attempt: SelectionAttempt, dual_allowed: bool = True) -> SelectionResult:
        self._store.update_selection_attempt(attempt.id, "SELECTION_SUBMITTING", "Sending an EAMS selection request.")
        try:
            if not self._config.optimistic_dual_shot or not dual_allowed:
                return await self._browser.select_course(attempt.course_serial)
            if not self._config.idempotency_verified:
                raise ValueError("Dual shot requires validated endpoint idempotency.")
            first = asyncio.create_task(self._browser.select_course(attempt.course_serial))
            tasks = [first]
            try:
                done, _ = await asyncio.wait(tasks, timeout=self._config.optimistic_dual_shot_delay_ms / 1000)
                if done:
                    return first.result()
                if self._submission_allowed(attempt.course_serial):
                    tasks.append(asyncio.create_task(self._browser.select_course(attempt.course_serial)))
                results = await asyncio.gather(*tasks, return_exceptions=True)
                resolved = [result for result in results if isinstance(result, SelectionResult)]
                preferred = next((result for result in resolved if result.status == "SELECTION_SUCCESS"), None)
                preferred = preferred or next((result for result in resolved if result.status == "VERIFICATION_REQUIRED"), None)
                if preferred is None:
                    preferred = next((result for result in resolved if result.status == "SELECTION_OUTCOME_UNKNOWN"), None)
                if preferred is None and len(resolved) < len(results):
                    preferred = SelectionResult("SELECTION_OUTCOME_UNKNOWN", "A dual-shot request outcome is unknown.", failure_code="TRANSPORT")
                preferred = preferred or resolved[0]
                return SelectionResult(preferred.status, preferred.detail, preferred.http_status, preferred.retry_after_seconds, preferred.failure_code, len(tasks))
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except SubmissionStoppedError as error:
            return SelectionResult("SELECTION_STOPPED", str(error))
        except Exception as error:
            return SelectionResult("SELECTION_OUTCOME_UNKNOWN", f"Transport outcome unknown: {error}", failure_code="TRANSPORT")

    async def _submit_with_retries(self, attempt: SelectionAttempt, skip_open_check: bool = False, *, recovery: bool = False) -> SelectionResult:
        config = self._config
        limit = 1 if recovery else max(config.submission_attempts, config.submission_max_attempts)
        sent_count = 0
        for number in range(limit):
            self._require_target(attempt.course_serial)
            if not self._submission_allowed(attempt.course_serial):
                return SelectionResult("SELECTION_STOPPED", "Submission was stopped or target authorization was removed.")
            submitted = await self._submit_once(attempt, dual_allowed=limit - sent_count >= 2)
            sent_count += submitted.request_count
            code = submitted.failure_code or classify_failure_reason(submitted.detail)
            stored_code = "OUTCOME_UNKNOWN" if submitted.status in {"SELECTION_OUTCOME_UNKNOWN", "SELECTION_SUBMITTED"} else code
            if submitted.status == "SELECTION_SUCCESS":
                stored_code = ""
            self._store.set_attempt_metadata(attempt.id, failure_code=stored_code, attempt_count=sent_count)
            if submitted.status in {"SELECTION_SUCCESS", "SELECTION_STOPPED"} or sent_count >= limit:
                return submitted
            if submitted.status == "VERIFICATION_REQUIRED" or code in {"SEAT_FULL", "TIME_CONFLICT", "CREDIT_LIMIT", "NOT_ELIGIBLE"}:
                return submitted
            # An explicit "not open yet" can retry within this operation. Throttling must cool down.
            direct_timing_retry = submitted.status == "SELECTION_FAILED" and code == "NOT_OPEN_YET"
            # Unknown requests may be replayed only after explicit endpoint validation.
            unknown_retry = config.idempotency_verified and (
                (submitted.failure_code == "TRANSPORT" and config.submission_retry_on_transport_error) or
                (submitted.http_status in {500, 502, 503, 504} and config.submission_retry_on_5xx) or
                (submitted.http_status == 429 and submitted.retry_after_seconds is not None and submitted.retry_after_seconds <= config.throttle_retry_cap_seconds) or
                (submitted.status == "SELECTION_SUBMITTED" and number < config.submission_retry_on_unparsed_response))
            if not direct_timing_retry and not unknown_retry and not (submitted.status == "SELECTION_FAILED" and code == "TRANSIENT"):
                return submitted
            if not direct_timing_retry:
                try:
                    selected = await self._browser.verify_course_selected(attempt.course_serial)
                except Exception:
                    return submitted
                if selected is True:
                    return SelectionResult("SELECTION_SUCCESS", "EAMS confirmed success before retry.")
                if selected is None:
                    return submitted
            delays = config.submission_retry_backoff_seconds
            delay = delays[min(number, len(delays) - 1)] if delays else config.submission_interval_seconds
            delay = max(delay, submitted.retry_after_seconds or 0)
            self._store.set_attempt_metadata(attempt.id, failure_code=stored_code, attempt_count=sent_count, cooldown_seconds=delay)
            await asyncio.sleep(delay)
            if not self._submission_allowed(attempt.course_serial):
                return submitted
            if not skip_open_check and not direct_timing_retry:
                rows = await self._browser.read_course_rows()
                if not any(row.course_serial == attempt.course_serial and row.available for row in rows):
                    return submitted
        return submitted

    def _business_constraint(self, serial: str) -> SelectionResult | None:
        target = next((row for row in self.last_rows if row.course_serial == serial), None)
        if target is None:
            return None
        if target.elected is True or serial in getattr(self._browser, "known_selected_serials", set()):
            return SelectionResult("ALREADY_ELECTED", "当前已选列表中已有这门课。", failure_code="ALREADY_ELECTED")
        reserved = self._store.reserved_serials()
        reserved.update(getattr(self._browser, "known_selected_serials", set()))
        selected = [row for row in self.last_rows if row.elected is True or row.course_serial in reserved]
        if self._config.max_credits and target.credits is not None:
            known_credits = sum(row.credits or 0 for row in selected if row.course_serial != serial)
            if known_credits + target.credits > self._config.max_credits:
                return SelectionResult("CREDIT_LIMIT", "Configured credit limit would be exceeded.", failure_code="CREDIT_LIMIT")
        if self._config.conflict_check_enabled:
            for row in selected:
                if row.course_serial == serial:
                    continue
                for week, day, start, end in target.time_slots:
                    if any(other_week == week and other_day == day and start <= other_end and other_start <= end for other_week, other_day, other_start, other_end in row.time_slots):
                        return SelectionResult("TIME_CONFLICT_LOCAL", f"Time conflict with {row.course_serial}.", failure_code="TIME_CONFLICT")
        return None

    async def verify_selection(self, course_serial: str) -> SelectionResult:
        async with self._selection_lock(course_serial):
            return await self._verify_selection(course_serial)

    async def _verify_selection(self, course_serial: str) -> SelectionResult:
        self._require_target(course_serial)
        attempt = self._store.latest_selection_attempt(course_serial)
        if attempt is None:
            raise ValueError(f"No selection attempt exists for {course_serial}.")
        try:
            selected = await self._browser.verify_course_selected(course_serial)
        except Exception as error:
            detail = f"Could not verify {course_serial}: {error}"
            return await self._finish_attempt(attempt, "SELECTION_UNVERIFIED", detail, "selection_unverified")
        if selected is True:
            detail = f"EAMS confirmed that {course_serial} is in the selected course list."
            return await self._finish_attempt(attempt, "SELECTION_SUCCESS", detail, "selection_success")
        if selected is False:
            detail = f"EAMS confirmed that {course_serial} is not selected."
            return await self._finish_attempt(attempt, "SELECTION_FAILED", detail, "selection_failed")
        detail = f"The EAMS page does not expose a definitive selected state for {course_serial}."
        return await self._finish_attempt(attempt, "SELECTION_UNVERIFIED", detail, "selection_unverified")

    async def retry_selection(self, course_serial: str) -> SelectionResult:
        async with self._selection_lock(course_serial):
            target = self._require_target(course_serial)
            if not target.auto_click:
                raise ValueError("该课程未开启「允许自动选课」，请先授权后再重试。")
            attempt = self._store.latest_selection_attempt(course_serial)
            if attempt is not None and attempt.status == "SELECTION_SUCCESS":
                raise ValueError("A confirmed successful course cannot be submitted again.")
            if attempt is not None and attempt.status in INCOMPLETE_SELECTION_STATUSES:
                verified = await self._verify_selection(course_serial)
                if verified.status != "SELECTION_FAILED":
                    return verified
            self._manual_retry_serials.add(course_serial)
            try:
                return await self._select_and_verify(course_serial, force=True)
            finally:
                self._manual_retry_serials.discard(course_serial)

    def _selection_lock(self, course_serial: str) -> asyncio.Lock:
        return self._selection_locks.setdefault(course_serial, asyncio.Lock())

    async def _finish_attempt(self, attempt: SelectionAttempt, status: str, detail: str, event: str) -> SelectionResult:
        finished = self._store.update_selection_attempt(attempt.id, status, detail)
        if event in {"selection_success", "selection_failed", "selection_unverified", "verification_required"}:
            self.performance.outcomes.append(
                (finished.failure_code or "UNKNOWN") if status == "SELECTION_FAILED" else status
            )
        self._store.record_event(attempt.course_serial, status, detail)
        await self._emit(event, attempt.course_serial, status, detail)
        if status == "SELECTION_SUCCESS" and self._config.reverify_after_seconds:
            self._success_due[attempt.course_serial] = (time.monotonic() + self._config.reverify_after_seconds[0], 0)
        return SelectionResult(status, detail)

    def _require_target(self, course_serial: str) -> CourseTarget:
        target = next(
            (course for course in self._config.courses if course.course_serial == course_serial and course.enabled),
            None,
        )
        if target is None:
            raise ValueError("The course must be an enabled monitoring target.")
        return target

    def _require_selectable_target(self, course_serial: str) -> CourseTarget:
        target = self._require_target(course_serial)
        current = next((record for record in self.last_records if record.course_serial == course_serial), None)
        if current is None or current.status != "OPEN":
            raise ValueError("The course must have a current OPEN status before selection.")
        return target

    async def _emit(
        self,
        event: str,
        course_serial: str,
        status: str,
        detail: str,
        selected: int | None = None,
        capacity: int | None = None,
    ) -> None:
        if event == "course_available" and not self._store.notification_due(event, course_serial, self._config.notifications.event_dedup_window_seconds):
            return
        await self._notifier.emit(NotificationEvent(event, course_serial, status, detail, selected, capacity))
        if event == "verification_required":
            try:
                await self._browser.focus_course(course_serial)
            except Exception:
                pass

    @staticmethod
    def print_records(records: list[StatusRecord]) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        for record in records:
            capacity = "-" if record.selected is None else f"{record.selected}/{record.capacity}"
            print(f"[{stamp}] {record.status:<16} {record.course_serial:<18} {capacity:<8} {record.detail}")

    async def run(self, once: bool = False) -> None:
        while True:
            records = await self.check_once(trigger_actions=False)
            self.print_records(records)
            if once:
                return
            delay = self.effective_poll_interval_seconds
            self.next_check_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            await asyncio.sleep(delay)

    async def close(self) -> None:
        self.pause_automatic_submissions()
        if self._verifications:
            await asyncio.sleep(0)  # Let newly created tasks enter their cancellation handlers.
            pending = tuple(self._verifications.values())
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self._background_task is not None:
            self._background_task.cancel()
            await asyncio.gather(self._background_task, return_exceptions=True)
        if self._owns_notifier:
            await self._notifier.close()
