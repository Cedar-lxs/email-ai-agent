# Runtime Monitoring and DingTalk Alerting Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add persistent runtime health monitoring, configurable alert rules, DingTalk trigger/reminder/recovery notifications, an independent monitor schedule, and an authenticated Web monitoring page.

**Architecture:** Existing business flows report sanitized health events into SQLite. A separate alert engine evaluates those events together with the durable mail-job ledger, persists one alert lifecycle per rule occurrence, and queues notifications for a DingTalk transport. `python main.py monitor` runs the engine independently of mail polling, while authenticated APIs and a Vue page expose health and alert history.

**Tech Stack:** Python 3.10+, SQLite/WAL, `httpx`, Flask, Vue 3, Vite, Element Plus, Windows Task Scheduler, `unittest`/`pytest`

**Spec:** `docs/superpowers/specs/2026-09-29-runtime-monitoring-alerting-design.md`

## Global Constraints

- Preserve the existing SQLite file and migrate in place with `CREATE TABLE IF NOT EXISTS`; no destructive migration.
- Keep Webhook URLs, signing secrets, API keys, customer content, attachment content, prompts, and raw provider responses out of SQLite, logs, API responses, and DingTalk messages.
- Read `DINGTALK_WEBHOOK_URL` and optional `DINGTALK_SECRET` only from environment variables loaded through the existing `.env` mechanism.
- Use existing `httpx`; add no monitoring framework, queue, background scheduler, or new Python dependency.
- Keep external HTTP calls outside SQLite transactions and preserve WAL plus `busy_timeout` behavior.
- DingTalk failures must never fail mail ingestion, AI processing, draft creation, SMTP delivery, or knowledge management.
- All monitoring write APIs require existing authentication and CSRF protection; acknowledgment requires an actor and a 3-500 character reason.
- Default rules are exactly: IMAP 3 consecutive failures, stale mail poll 15 minutes, LLM 30-minute window with 5 samples and 50% failures, SMTP 1 item older than 10 minutes, dead letters 3, reminders 60 minutes, and recovery after 2 healthy checks.
- Health and notification detail retention defaults to 90 days; alert lifecycle records remain.
- Work with the repository's existing uncommitted changes and never discard or overwrite them.

## Review Focus

- A DingTalk HTTP 200 response with malformed JSON or nonzero `errcode` must be a failed delivery, covered in Task 4 transport tests.
- Missing Webhook configuration must keep monitoring functional and visibly report `configured: false`, covered in Task 4 service tests and Task 7 API tests.
- Window boundaries, future timestamps, and an empty event history during the initial grace period must not trigger false positives, covered in Task 3 rule tests.
- Overlapping monitor processes must not claim the same notification twice; an expired claim must become retryable, covered in Task 1 store tests.
- Huge or hostile provider errors containing URLs, tokens, email addresses, or customer text must reduce to a bounded error code/summary, covered in Task 2 classifier tests.

---

## File Map

**New backend files**

- `src/email_agent/domain/monitoring.py`: enums and immutable data transferred across monitoring boundaries.
- `src/email_agent/infrastructure/monitoring_store.py`: monitoring schema, event/heartbeat CRUD, alert lifecycle persistence, and notification leases.
- `src/email_agent/application/health_reporting.py`: safe error classification and low-impact health reporting.
- `src/email_agent/application/alert_engine.py`: configured rule evaluation and alert state transitions.
- `src/email_agent/infrastructure/dingtalk.py`: signed DingTalk HTTP transport.
- `src/email_agent/application/monitoring_service.py`: monitor run, delivery, cleanup, summaries, acknowledgment, and test notification orchestration.
- `src/email_agent/infrastructure/windows_tasks.py`: create/delete the paired mail and monitor scheduled tasks.

**New frontend files**

- `frontend/src/api/monitoring.js`: monitoring API client.
- `frontend/src/views/Monitoring.vue`: health summary, current alerts, detail timeline, history, acknowledgment, run-now, and test-notification UI.

**New tests**

- `tests/test_monitoring_store.py`
- `tests/test_health_reporting.py`
- `tests/test_alert_engine.py`
- `tests/test_dingtalk.py`
- `tests/test_monitoring_service.py`
- `tests/test_monitoring_integration.py`
- `tests/test_monitoring_api.py`
- `tests/test_monitoring_scheduler.py`
- `tests/test_monitoring_frontend.py`

**Existing files modified**

- `src/email_agent/application/email_service.py`: initialize monitoring dependencies, report IMAP/LLM/multimodal outcomes and mail-poll heartbeats, and delegate task management.
- `src/email_agent/application/knowledge_service.py`: report every rebuild success/failure through one helper.
- `src/email_agent/infrastructure/mail_job_store.py`: expose read-only status/age aggregates for rules.
- `src/email_agent/bootstrap.py`: share the agent's reporter and monitoring service with Web services.
- `src/email_agent/cli.py`: add `monitor`, `monitor-status`, and `test-alert`; route `rag-build` through the monitored knowledge service.
- `src/email_agent/web/app.py`: add monitoring service to `WebServices`.
- `src/email_agent/web/routes/api.py`: add monitoring endpoints and public nonsecret status fields.
- `frontend/src/router/index.js`: register `/monitoring`.
- `frontend/src/views/Layout.vue`: add navigation and active-alert badge.
- `config.yaml`, `.env.example`, `README.md`: document thresholds, secrets, commands, tasks, and operating behavior.

---

### Task 1: Monitoring Domain and SQLite Store

**Files:**
- Create: `src/email_agent/domain/monitoring.py`
- Create: `src/email_agent/infrastructure/monitoring_store.py`
- Test: `tests/test_monitoring_store.py`

**Interfaces:**
- Produces: `AlertStatus`, `NotificationKind`, `NotificationStatus`, `RuleEvaluation`, `PendingNotification`, and `MonitoringStore`.
- Produces store methods used later: `record_event`, `start_heartbeat`, `finish_heartbeat`, `recent_events`, `get_heartbeat`, `apply_evaluation`, `claim_notifications`, `complete_notification`, `acknowledge_alert`, `list_alerts`, `get_alert_detail`, `notification_channel_status`, and `cleanup`.

- [ ] **Step 1: Write migration and event tests**

Add tests proving that constructing `MonitoringStore(db, clock=...)` creates `health_events`, `monitor_heartbeats`, `monitor_alerts`, and `alert_notifications` without changing an existing `processed_emails` row; `record_event(...)` stores only accepted metadata scalar keys and rejects secret/content keys.

- [ ] **Step 2: Run the migration/event tests and verify failure**

Run: `python -m unittest tests.test_monitoring_store.MonitoringStoreSchemaTests -v`

Expected: FAIL because `MonitoringStore` and monitoring tables do not exist.

- [ ] **Step 3: Add domain types and minimal schema/event persistence**

Implement in `domain/monitoring.py`:

```python
class AlertStatus(str, Enum): OPEN = "open"; ACKNOWLEDGED = "acknowledged"; RESOLVED = "resolved"
class NotificationKind(str, Enum): TRIGGERED = "triggered"; REMINDER = "reminder"; RECOVERED = "recovered"; TEST = "test"
class NotificationStatus(str, Enum): PENDING = "pending"; SENDING = "sending"; SENT = "sent"; FAILED = "failed"

@dataclass(frozen=True)
class RuleEvaluation:
    rule_key: str
    active: bool
    severity: str
    title: str
    summary: str
    current_value: dict
    threshold: dict

@dataclass(frozen=True)
class PendingNotification:
    id: str
    alert_id: str | None
    kind: str
    payload: dict
```

Implement `MonitoringStore.__init__(db, clock=None)` and:

```python
def record_event(self, component: str, operation: str, outcome: str,
                 provider: str = "", error_code: str = "",
                 http_status: int | None = None, metadata: dict | None = None) -> int
```

Allow metadata keys only from a constant set of aggregate fields such as `attempts`, `duration_ms`, `item_count`, and `error_class`; cap serialized metadata at 2 KB.

- [ ] **Step 4: Run migration/event tests**

Run: `python -m unittest tests.test_monitoring_store.MonitoringStoreSchemaTests -v`

Expected: PASS.

- [ ] **Step 5: Write heartbeat, lifecycle, acknowledgment, and lease tests**

Cover:

- `start_heartbeat("mail_poll")` then `finish_heartbeat(..., success=False)` preserves start/failure facts.
- one active alert per `rule_key` even when the same evaluation is applied twice;
- first active evaluation queues one `triggered` notification;
- repeat active evaluation before 60 minutes queues none, after 60 minutes queues one `reminder`;
- acknowledgment requires actor and a 3-500 character reason and suppresses reminders;
- two healthy checks resolve and queue one `recovered` notification;
- `claim_notifications(worker_id, limit, lease_seconds)` cannot double-claim, while an expired lease can be reclaimed;
- a failed delivery receives bounded `next_attempt_at` backoff and becomes claimable only when due;
- test notification allows `alert_id=None`.

- [ ] **Step 6: Run lifecycle tests and verify failure**

Run: `python -m unittest tests.test_monitoring_store.MonitoringStoreLifecycleTests -v`

Expected: FAIL on missing lifecycle methods.

- [ ] **Step 7: Implement heartbeat, alert transition, notification lease, listing, and cleanup methods**

Use `BEGIN IMMEDIATE` only around short state changes. `apply_evaluation(evaluation, recovery_checks, reminder_cooldown_minutes)` returns notification IDs created by the transition. `complete_notification(notification_id, result, retry_delays_seconds)` marks success terminal or schedules a bounded failed retry. Keep external delivery out of this class.

- [ ] **Step 8: Run store tests**

Run: `python -m unittest tests.test_monitoring_store -v`

Expected: PASS.

- [ ] **Step 9: Commit Task 1**

```powershell
git add src/email_agent/domain/monitoring.py src/email_agent/infrastructure/monitoring_store.py tests/test_monitoring_store.py
git commit -m "feat: add persistent monitoring store"
```

---

### Task 2: Safe Health Reporting and Error Classification

**Files:**
- Create: `src/email_agent/application/health_reporting.py`
- Test: `tests/test_health_reporting.py`

**Interfaces:**
- Consumes: `MonitoringStore.record_event(...)` from Task 1.
- Produces: `ClassifiedError`, `classify_error(exc)`, and `HealthReporter` methods `success`, `failure`, and `track`/`track_async` for logical operations.

- [ ] **Step 1: Write classifier tests**

Test exact classifications for timeout, connection error, HTTP `401`, `402`, `403`, ordinary `429`, quota-text `429`, `5xx`, malformed response, and generic exception. Include a 100 KB hostile body containing `sk-...`, a DingTalk URL, an email address, and customer text; assert the result contains only a bounded code, integer status, and safe summary under 300 characters with none of those values.

- [ ] **Step 2: Run classifier tests and verify failure**

Run: `python -m unittest tests.test_health_reporting.ErrorClassifierTests -v`

Expected: FAIL because `classify_error` is missing.

- [ ] **Step 3: Implement bounded error classification**

Define:

```python
@dataclass(frozen=True)
class ClassifiedError:
    code: str
    http_status: int | None
    access_or_quota: bool
    safe_summary: str

def classify_error(exc: Exception) -> ClassifiedError
```

Inspect `httpx.HTTPStatusError.response` in memory, distinguish ordinary rate limit from explicit quota/balance/insufficient responses, and never return raw response text.

- [ ] **Step 4: Run classifier tests**

Run: `python -m unittest tests.test_health_reporting.ErrorClassifierTests -v`

Expected: PASS.

- [ ] **Step 5: Write reporter logical-call tests**

Assert that `track_async("llm", "intent", operation, provider="deepseek")` records one success after the caller's retry wrapper succeeds, one failure after retries are exhausted, and never raises when the store itself fails. Add the same assertions for synchronous `track`.

- [ ] **Step 6: Implement `HealthReporter`**

Define:

```python
class HealthReporter:
    def __init__(self, store: MonitoringStore, logger=None): ...
    def success(self, component: str, operation: str, *, provider: str = "", metadata: dict | None = None) -> None: ...
    def failure(self, component: str, operation: str, exc: Exception, *, provider: str = "", metadata: dict | None = None) -> ClassifiedError: ...
    def track(self, component: str, operation: str, callback: Callable[[], T], *, provider: str = "") -> T: ...
    async def track_async(self, component: str, operation: str, callback: Callable[[], Awaitable[T]], *, provider: str = "") -> T: ...
```

Reporter persistence failures log a bounded warning and preserve the callback's original result or exception.

- [ ] **Step 7: Run health reporting tests**

Run: `python -m unittest tests.test_health_reporting -v`

Expected: PASS.

- [ ] **Step 8: Commit Task 2**

```powershell
git add src/email_agent/application/health_reporting.py tests/test_health_reporting.py
git commit -m "feat: add safe health event reporting"
```

---

### Task 3: Alert Rule Engine

**Files:**
- Create: `src/email_agent/application/alert_engine.py`
- Modify: `src/email_agent/infrastructure/mail_job_store.py`
- Test: `tests/test_alert_engine.py`
- Test: `tests/test_mail_job_store.py`

**Interfaces:**
- Consumes: Task 1 store queries and `MailJobStore.get_monitoring_counts(now=None)`.
- Produces: `AlertEngine.evaluate_all(now=None) -> list[RuleEvaluation]` and one `RuleEvaluation` per configured rule.

- [ ] **Step 1: Write mail-job aggregate tests**

Create dead-letter and awaiting-confirmation jobs at boundary ages. Assert:

```python
counts = store.get_monitoring_counts(now=fixed_now)
self.assertEqual(counts["dead_letter_count"], 3)
self.assertEqual(counts["awaiting_confirmation_count"], 1)
self.assertEqual(counts["oldest_awaiting_minutes"], 10)
```

- [ ] **Step 2: Implement `MailJobStore.get_monitoring_counts` and run its test**

Run: `python -m unittest tests.test_mail_job_store -v`

Expected: PASS, including existing mail-job tests.

- [ ] **Step 3: Write rule boundary tests**

Use a fixed clock and cover:

- exactly 3 consecutive IMAP failures is active; 2 is inactive; a later success resets the sequence;
- no heartbeat during the first 15-minute grace window is inactive, at exactly 15 minutes is active, and a future timestamp is ignored rather than producing a negative age;
- 2 failures from 4 LLM calls is inactive due to minimum sample; 3 failures from 6 is active at exactly 50%; events exactly outside the 30-minute window are excluded;
- explicit provider quota/access event is immediately active and ordinary `429` is not;
- one SMTP uncertain item at exactly 10 minutes is active;
- exactly 3 dead letters is active;
- latest knowledge rebuild failure is active and a newer success is inactive.

- [ ] **Step 4: Run rule tests and verify failure**

Run: `python -m unittest tests.test_alert_engine -v`

Expected: FAIL because `AlertEngine` is missing.

- [ ] **Step 5: Implement configured pure rule evaluators**

Define `AlertEngine.__init__(monitoring_store, mail_job_store, config, clock=None)` and private evaluators for each rule. `evaluate_all` must isolate a single rule exception, log it, and continue returning remaining evaluations. Summaries must use fixed templates and aggregate values only.

- [ ] **Step 6: Apply evaluations through the store**

Add:

```python
def evaluate_and_persist(self, now: datetime | None = None) -> list[dict]
```

It calls `MonitoringStore.apply_evaluation` with configured recovery checks and cooldown for every successful rule evaluation.

- [ ] **Step 7: Run rule-engine and mail-job tests**

Run: `python -m unittest tests.test_alert_engine tests.test_mail_job_store -v`

Expected: PASS.

- [ ] **Step 8: Commit Task 3**

```powershell
git add src/email_agent/application/alert_engine.py src/email_agent/infrastructure/mail_job_store.py tests/test_alert_engine.py tests/test_mail_job_store.py
git commit -m "feat: evaluate runtime alert rules"
```

---

### Task 4: DingTalk Transport and Monitoring Service

**Files:**
- Create: `src/email_agent/infrastructure/dingtalk.py`
- Create: `src/email_agent/application/monitoring_service.py`
- Test: `tests/test_dingtalk.py`
- Test: `tests/test_monitoring_service.py`

**Interfaces:**
- Consumes: Task 1 notification leases and Task 3 `AlertEngine.evaluate_and_persist`.
- Produces: `DingTalkNotifier.send(message) -> DingTalkResult` and `MonitoringService.run_once`, `summary`, `list_alerts`, `alert_detail`, `acknowledge`, `send_test_notification`.

- [ ] **Step 1: Write DingTalk signing and payload tests**

Freeze timestamp and assert the optional secret produces the documented HMAC-SHA256 signature parameters without mutating/logging the base URL. Assert Markdown payload contains rule title, severity, values, timestamp, and monitoring link but not customer or secret fields.

- [ ] **Step 2: Write transport result tests**

Mock `httpx.Client.post` and cover 2xx with `errcode: 0`, HTTP failure, timeout, malformed JSON, HTTP 200 with nonzero `errcode`, and bounded retry count. Verify every failure returns `DingTalkResult(ok=False, error_code=...)` rather than leaking the URL or raising to the caller.

- [ ] **Step 3: Implement DingTalk transport and run tests**

Define:

```python
@dataclass(frozen=True)
class DingTalkResult:
    ok: bool
    response_code: int | None
    error_code: str
    safe_summary: str

class DingTalkNotifier:
    def __init__(self, webhook_url: str, secret: str = "", timeout_seconds: int = 10,
                 retries: int = 2, clock_ms=None, client=None): ...
    @property
    def configured(self) -> bool: ...
    def send(self, message: dict) -> DingTalkResult: ...
```

Run: `python -m unittest tests.test_dingtalk -v`

Expected: PASS.

- [ ] **Step 4: Write monitoring service tests**

Cover normal run, unconfigured notifier, triggered/reminder/recovered delivery, failed delivery persisted for later retry, test notification with `alert_id=None`, channel status, 90-day cleanup, and a second worker being unable to claim the first worker's active notification lease.

- [ ] **Step 5: Run service tests and verify failure**

Run: `python -m unittest tests.test_monitoring_service -v`

Expected: FAIL because `MonitoringService` is missing.

- [ ] **Step 6: Implement service orchestration**

Define:

```python
class MonitoringService:
    def run_once(self) -> dict: ...
    def summary(self) -> dict: ...
    def list_alerts(self, statuses: list[str], page: int, page_size: int) -> dict: ...
    def alert_detail(self, alert_id: str) -> dict | None: ...
    def acknowledge(self, alert_id: str, actor: str, reason: str) -> dict: ...
    def send_test_notification(self) -> dict: ...
```

Build a DingTalk message only from stored safe fields. If notifier is unconfigured, leave regular notifications pending and return `configured: false`; test notification returns a clear validation error without creating an alert.

- [ ] **Step 7: Run transport and service tests**

Run: `python -m unittest tests.test_dingtalk tests.test_monitoring_service -v`

Expected: PASS.

- [ ] **Step 8: Commit Task 4**

```powershell
git add src/email_agent/infrastructure/dingtalk.py src/email_agent/application/monitoring_service.py tests/test_dingtalk.py tests/test_monitoring_service.py
git commit -m "feat: deliver deduplicated DingTalk alerts"
```

---

### Task 5: Instrument Mail, LLM, Multimodal, and Knowledge Operations

**Files:**
- Modify: `src/email_agent/application/email_service.py`
- Modify: `src/email_agent/application/knowledge_service.py`
- Modify: `src/email_agent/bootstrap.py`
- Modify: `src/email_agent/web/app.py`
- Test: `tests/test_monitoring_integration.py`
- Test: `tests/test_email_service.py`
- Test: `tests/test_multimodal_email_service.py`
- Test: `tests/test_knowledge.py`

**Interfaces:**
- Consumes: `MonitoringStore`, `HealthReporter`, `AlertEngine`, `DingTalkNotifier`, and `MonitoringService` from Tasks 1-4.
- Produces: `EmailAgent.health_reporter`, `EmailAgent.monitoring`, monitored logical operations, and `KnowledgeService.rebuild()`.

- [ ] **Step 1: Write IMAP and heartbeat integration tests**

With fake fetchers and a temporary SQLite database, assert one successful poll writes a successful `mail_poll` heartbeat and `imap/ingest/success`; an IMAP exception writes `imap/ingest/failure`, marks the heartbeat failed, and still processes a preexisting spool job.

- [ ] **Step 2: Write LLM logical-operation tests**

Assert an intent operation that fails twice and succeeds on the third retry creates exactly one `llm/intent/success`; retries exhausted creates exactly one `failure`. Add translation, reply, and multimodal final-outcome checks. Verify no subject/body appears in `health_events`.

- [ ] **Step 3: Run integration tests and verify failure**

Run: `python -m unittest tests.test_monitoring_integration -v`

Expected: FAIL because existing flows do not report health.

- [ ] **Step 4: Initialize monitoring dependencies in `EmailAgent`**

After `EmailDB` and `MailJobStore` creation, create one shared `MonitoringStore`, `HealthReporter`, `AlertEngine`, `DingTalkNotifier` from environment/config, and `MonitoringService`. Keep constructors injectable in tests.

- [ ] **Step 5: Instrument mail poll and logical AI outcomes**

Update `_retry` and `_retry_async` to accept `health_operation: str | None` and report only the final logical result. Record `intent`, `translation`, and `reply` explicitly. Report multimodal once from its final `MultimodalObservation`, mapping observation errors to one safe exception without storing diagnostic text.

- [ ] **Step 6: Implement monitored knowledge rebuild**

Extend `KnowledgeService.__init__(..., health_reporter=None)` and add:

```python
def rebuild(self): ...
```

Add a private unreported raw rebuild helper for rollback only. Route upload, delete, article save, Web rebuild, and CLI rebuild through a monitored helper so each user operation that actually attempts a rebuild emits exactly one final success/failure event after parsing and source-validation checks. A compensating rollback rebuild emits no second health event. Preserve existing file rollback behavior and API error semantics.

- [ ] **Step 7: Share services through bootstrap/Web app**

Pass `agent.health_reporter` into `KnowledgeService`; add `monitoring` to `WebServices` without changing test injection behavior for existing `create_app(...)` callers.

- [ ] **Step 8: Run focused integration and regression tests**

Run: `python -m unittest tests.test_monitoring_integration tests.test_email_service tests.test_multimodal_email_service tests.test_knowledge tests.test_web -v`

Expected: PASS.

- [ ] **Step 9: Commit Task 5**

```powershell
git add src/email_agent/application/email_service.py src/email_agent/application/knowledge_service.py src/email_agent/bootstrap.py src/email_agent/web/app.py tests/test_monitoring_integration.py tests/test_email_service.py tests/test_multimodal_email_service.py tests/test_knowledge.py
git commit -m "feat: report service health outcomes"
```

---

### Task 6: Configuration, CLI, and Paired Windows Tasks

**Files:**
- Create: `src/email_agent/infrastructure/windows_tasks.py`
- Modify: `src/email_agent/application/email_service.py`
- Modify: `src/email_agent/cli.py`
- Modify: `config.yaml`
- Modify: `.env.example`
- Test: `tests/test_monitoring_scheduler.py`
- Test: `tests/test_start_script.py`

**Interfaces:**
- Consumes: `EmailAgent.monitoring` from Task 5.
- Produces: CLI commands `monitor`, `monitor-status`, `test-alert` and `WindowsTaskManager.install_pair/remove_pair`.

- [ ] **Step 1: Write config/default and CLI dispatch tests**

Assert exact defaults from Global Constraints; secrets are absent from `config.yaml`; `.env.example` contains blank `DINGTALK_WEBHOOK_URL` and `DINGTALK_SECRET`; CLI commands call the matching monitoring service method and return nonzero on validation/transport failure.

- [ ] **Step 2: Write paired-task command tests**

Mock process execution and assert installation creates `EmailAIAgentSemiAuto` for `main.py once` and `EmailAIAgentMonitor` for `main.py monitor`, both every five minutes, with project working directory, hidden execution, start-when-available, and `MultipleInstances=IgnoreNew`. Assert removal attempts both names even if one is missing.

- [ ] **Step 3: Run scheduler tests and verify failure**

Run: `python -m unittest tests.test_monitoring_scheduler -v`

Expected: FAIL because `WindowsTaskManager` and monitor commands are missing.

- [ ] **Step 4: Implement `WindowsTaskManager` and delegate existing methods**

Define:

```python
class WindowsTaskManager:
    MAIL_TASK = "EmailAIAgentSemiAuto"
    MONITOR_TASK = "EmailAIAgentMonitor"
    def install_pair(self, pythonw: Path, script: Path) -> dict: ...
    def remove_pair(self) -> dict: ...
```

Keep all Windows-only command composition in this file; `EmailAgent.install_task/remove_task` resolve paths and delegate.

- [ ] **Step 5: Add CLI commands and config**

`monitor` prints the run summary, `monitor-status` prints JSON-safe nonsecret summary, and `test-alert` reports DingTalk's safe result. Update `usage()` and route `rag-build` through the shared monitored `KnowledgeService`.

- [ ] **Step 6: Run scheduler, CLI, and startup tests**

Run: `python -m unittest tests.test_monitoring_scheduler tests.test_start_script -v`

Expected: PASS.

- [ ] **Step 7: Commit Task 6**

```powershell
git add src/email_agent/infrastructure/windows_tasks.py src/email_agent/application/email_service.py src/email_agent/cli.py config.yaml .env.example tests/test_monitoring_scheduler.py tests/test_start_script.py
git commit -m "feat: schedule independent monitoring checks"
```

---

### Task 7: Authenticated Monitoring API

**Files:**
- Modify: `src/email_agent/web/routes/api.py`
- Modify: `src/email_agent/web/app.py`
- Test: `tests/test_monitoring_api.py`
- Test: `tests/test_auth_security.py`

**Interfaces:**
- Consumes: `WebServices.monitoring` and Task 4 service methods.
- Produces: `/api/monitoring/summary`, alert list/detail, acknowledge, run, and test-notification endpoints.

- [ ] **Step 1: Write read endpoint tests**

Assert anonymous requests receive `401`; authenticated summary reports component state, last monitor time, counts, and `dingtalk.configured` only; alert list validates status/page/page_size; detail returns `404` for unknown ID and never contains secret fields.

- [ ] **Step 2: Write mutation endpoint tests**

Assert cookie-authenticated acknowledge/run/test requests require CSRF; acknowledgment validates 3-500 character reason and records current admin; acknowledged alerts remain active; run returns a safe result; unconfigured test notification returns `400`; configured test returns success without creating a business alert.

- [ ] **Step 3: Run API tests and verify failure**

Run: `python -m unittest tests.test_monitoring_api -v`

Expected: FAIL with missing routes.

- [ ] **Step 4: Implement monitoring routes**

Follow existing helpers and `token_required`. Add a small parser for allowed alert statuses (`open`, `acknowledged`, `resolved`) and bounded pagination. Catch `KeyError` as `404`, validation errors as `400`, and return safe service errors without stack traces.

- [ ] **Step 5: Add current-alert count to existing mail stats**

Extend `/api/mails/stats` with `monitoring: {open, critical, warning}` for the sidebar badge while preserving existing keys.

- [ ] **Step 6: Run API and auth regressions**

Run: `python -m unittest tests.test_monitoring_api tests.test_auth_security tests.test_operations_api tests.test_web -v`

Expected: PASS.

- [ ] **Step 7: Commit Task 7**

```powershell
git add src/email_agent/web/routes/api.py src/email_agent/web/app.py tests/test_monitoring_api.py tests/test_auth_security.py
git commit -m "feat: expose monitoring alerts in web api"
```

---

### Task 8: Vue Monitoring Page

**Files:**
- Create: `frontend/src/api/monitoring.js`
- Create: `frontend/src/views/Monitoring.vue`
- Modify: `frontend/src/router/index.js`
- Modify: `frontend/src/views/Layout.vue`
- Test: `tests/test_monitoring_frontend.py`
- Build output: `src/email_agent/web/dist/**`

**Interfaces:**
- Consumes: Task 7 monitoring API.
- Produces: `/monitoring` route, sidebar entry/badge, health summary, active/history views, detail, acknowledge, run-now, and test controls.

- [ ] **Step 1: Write frontend source contract tests**

Assert the router has `/monitoring`, `Layout.vue` has a “运行监控” menu with the monitoring count, the API client exposes every Task 7 endpoint, and the page includes current alerts, recovered history, acknowledgment reason, immediate check, and test notification controls. Assert no Webhook/secret input or display exists.

- [ ] **Step 2: Run source contract tests and verify failure**

Run: `python -m unittest tests.test_monitoring_frontend -v`

Expected: FAIL because frontend monitoring files are missing.

- [ ] **Step 3: Implement API client and route/navigation**

Use the existing request wrapper. Extend `Layout.vue` stats refresh to read `data.monitoring` and display a danger badge only when `open > 0`; active-menu logic maps `/monitoring` exactly.

- [ ] **Step 4: Implement the monitoring page**

Use a full-width operational layout with:

- a compact responsive component-status row;
- tabs or segmented control for current and resolved alerts;
- a table with severity, title, value/threshold, duration, notification time, and status;
- a detail drawer with lifecycle and notification timeline;
- reason dialog for acknowledgment;
- icon buttons with tooltips for refresh/run/test where familiar icons exist;
- explicit empty, loading, error, and unconfigured-DingTalk states.

Do not nest cards or expose secret configuration. Link SMTP/dead-letter alerts to `/operations`.

- [ ] **Step 5: Run frontend source tests**

Run: `python -m unittest tests.test_monitoring_frontend -v`

Expected: PASS.

- [ ] **Step 6: Build the frontend production bundle**

Run from `frontend/`: `node node_modules/vite/bin/vite.js build`

Expected: exit `0`, regenerated `src/email_agent/web/dist/index.html` and hashed assets.

- [ ] **Step 7: Inspect desktop and narrow layouts**

Start the local Web app with temporary test data, open `/monitoring` at approximately 1440x900 and 390x844, and verify no overlapping text/buttons, tables scroll horizontally on narrow screens, dialogs fit, and loading/empty/error states remain legible. Record any visual issue as a failing source/behavior test before fixing it.

- [ ] **Step 8: Commit Task 8**

```powershell
git add frontend/src/api/monitoring.js frontend/src/views/Monitoring.vue frontend/src/router/index.js frontend/src/views/Layout.vue tests/test_monitoring_frontend.py src/email_agent/web/dist
git commit -m "feat: add runtime monitoring dashboard"
```

---

### Task 9: Documentation, Security Audit, and Full Verification

**Files:**
- Modify: `README.md`
- Modify: `.env.example` if final variable wording changed
- Modify: relevant tests only when verification exposes a real defect

**Interfaces:**
- Consumes: all previous tasks.
- Produces: operator instructions and release evidence.

- [ ] **Step 1: Update operator documentation**

Document DingTalk robot setup, optional signing, test command, monitor/status commands, two Windows tasks, default thresholds, alert acknowledgment versus recovery, data retention, troubleshooting, and the same-host outage limitation. Never include a real Webhook example.

- [ ] **Step 2: Run a repository secret and sensitive-data scan**

Run targeted searches for `oapi.dingtalk.com/robot/send?access_token=` values, `DINGTALK_SECRET=` with nonempty content, API keys, and monitoring JSON fields named `body`, `prompt`, `attachment`, `webhook`, or `secret`.

Expected: only placeholders, test fixtures with unmistakably fake values, and explicit deny-list assertions.

- [ ] **Step 3: Run monitoring tests**

Run: `python -m unittest tests.test_monitoring_store tests.test_health_reporting tests.test_alert_engine tests.test_dingtalk tests.test_monitoring_service tests.test_monitoring_integration tests.test_monitoring_scheduler tests.test_monitoring_api tests.test_monitoring_frontend -v`

Expected: all monitoring tests pass.

- [ ] **Step 4: Run the complete Python suite**

Run: `python -m unittest discover -s tests -v`

Expected: all tests pass with zero failures or errors.

- [ ] **Step 5: Run compilation and diff checks**

Run:

```powershell
python -m compileall -q src main.py web_app.py tests
git diff --check
```

Expected: both commands exit `0` with no whitespace errors.

- [ ] **Step 6: Rebuild the frontend from a clean command invocation**

Run from `frontend/`: `node node_modules/vite/bin/vite.js build`

Expected: exit `0`; production assets are present and Flask SPA tests pass.

- [ ] **Step 7: Exercise a trigger-to-recovery scenario**

Using a temporary database and fake DingTalk transport: record three IMAP failures, run monitor, acknowledge the alert, record a successful IMAP event, run two healthy checks, and assert exactly one trigger plus one recovery notification, no reminder after acknowledgment, and a resolved Web/API record.

- [ ] **Step 8: Commit Task 9**

```powershell
git add README.md .env.example
git commit -m "docs: document runtime monitoring alerts"
```

- [ ] **Step 9: Request final code review**

Use `superpowers:requesting-code-review` to review the complete branch against the design spec, this plan, security boundaries, migration safety, frontend behavior, and test evidence. Resolve all blocking findings, rerun affected tests, then rerun the complete suite before integration.
