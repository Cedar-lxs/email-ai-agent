"""根据健康事件、队列状态及监控阈值评估运行告警。"""

import logging
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta

from email_agent.domain.monitoring import RuleEvaluation


class AlertEngine:
    """根据收件、投递和外部服务的运行记录判断是否需要告警。"""

    # 告警触发阈值及恢复策略。失败率用 0 到 1 的比例表示，时长均以分钟计。
    DEFAULTS = {
        "imap_consecutive_failures": 3,
        "mail_poll_stale_minutes": 15,
        "llm_window_minutes": 30,
        "llm_min_requests": 5,
        "llm_failure_rate": 0.50,
        "smtp_awaiting_count": 1,
        "smtp_awaiting_age_minutes": 10,
        "dead_letter_count": 3,
        "reminder_cooldown_minutes": 60,
        "recovery_consecutive_checks": 2,
    }
    # 这些错误按服务商独立告警，不必等待整体失败率超限。
    ACCESS_OR_QUOTA_CODES = {"authentication_failed", "access_denied", "quota_exhausted"}
    # 监控记录保存到微秒，便于判定同一秒内的故障和恢复顺序。
    TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S.%f"

    def __init__(self, monitoring_store, mail_job_store, config, clock=None, logger=None):
        """合并运行配置，优先采用 monitoring.rules 中的阈值。"""
        # 读取心跳和健康事件，保存告警状态及通知任务。
        self.monitoring_store = monitoring_store
        # 提供待确认投递和未处置死信的实时数量。
        self.mail_job_store = mail_job_store
        # 同一轮规则共用一个检查时刻。
        self.clock = clock or datetime.now
        # 记录评估失败的规则名和异常类型。
        self.logger = logger or logging.getLogger("email_agent")
        source = config or {}
        if isinstance(source.get("monitoring"), dict):
            source = source["monitoring"]
        rules = source.get("rules", {}) if isinstance(source.get("rules"), dict) else {}
        # 合并后的阈值，缺失项沿用默认值。
        self.config = {**self.DEFAULTS, **source, **rules}

    @classmethod
    def _parse_time(cls, value):
        """解析监控时间，缺失或格式错误时返回 None。"""
        if not value:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.strptime(str(value), cls.TIMESTAMP_FORMAT)
        except ValueError:
            return None

    def _events(self, *, now, component=None, operation=None, since=None):
        """取起点之后、检查时刻及以前的有效事件，按时间和编号升序排列。"""
        events = self.monitoring_store.recent_events(
            component=component, operation=operation, since=since
        )
        result = []
        for event in events:
            occurred_at = self._parse_time(event.get("occurred_at"))
            if occurred_at is None or occurred_at > now:
                continue
            if since is not None and occurred_at <= since:
                continue
            item = dict(event)
            item["_occurred_at"] = occurred_at
            result.append(item)
        return sorted(result, key=lambda item: (item["_occurred_at"], item.get("id", 0)))

    def _imap(self, now):
        """从最后一次收信结果回溯，判断连续失败次数是否超限。"""
        events = self._events(now=now, component="imap", operation="ingest")
        failures = []
        # 从最新事件向前统计，遇到非失败结果即结束本轮连续失败计数。
        for event in reversed(events):
            if event.get("outcome") != "failure":
                break
            failures.append(event)
        failures.reverse()
        count = len(failures)
        threshold = int(self.config["imap_consecutive_failures"])
        first_at = failures[0]["occurred_at"] if failures else None
        error_code = failures[-1].get("error_code", "") if failures else ""
        return RuleEvaluation(
            rule_key="imap.consecutive_failures",
            active=count >= threshold,
            severity="critical",
            title="连续收信失败",
            summary=f"最近连续收信失败 {count} 次",
            current_value={
                "consecutive_failures": count,
                "first_failure_at": first_at,
                "error_code": error_code,
            },
            threshold={"consecutive_failures": threshold},
        )

    def _mail_poll_stale(self, now):
        """按上次轮询成功时间判断超时，尚未成功时使用首次监控时间。"""
        threshold = int(self.config["mail_poll_stale_minutes"])
        poll = self.monitoring_store.get_heartbeat("mail_poll") or {}
        succeeded_at = self._parse_time(poll.get("succeeded_at"))
        reference = succeeded_at
        source = "last_success"
        if reference is None:
            # 首次收信成功前，从监控首次启动开始计算宽限时间，避免刚部署就触发超时告警。
            monitor = self.monitoring_store.get_heartbeat("monitor") or {}
            reference = self._parse_time(
                monitor.get("first_started_at") or monitor.get("started_at")
            )
            source = "initial_grace"
        if reference is None:
            age_minutes = 0
            active = False
        else:
            age_minutes = max(0, int((now - reference).total_seconds() // 60))
            active = reference <= now and age_minutes >= threshold
        return RuleEvaluation(
            rule_key="mail_poll.stale",
            active=active,
            severity="critical",
            title="邮件轮询长时间未成功",
            summary=f"距最近成功邮件轮询 {age_minutes} 分钟",
            current_value={
                "minutes_since_success": age_minutes,
                "last_success_at": poll.get("succeeded_at"),
                "reference": source,
            },
            threshold={"stale_minutes": threshold},
        )

    def _llm_failure_rate(self, now):
        """仅在窗口内请求量达到下限时判断模型失败率是否超限。"""
        window = int(self.config["llm_window_minutes"])
        events = self._events(now=now, component="llm", since=now - timedelta(minutes=window))
        total = len(events)
        failures = [event for event in events if event.get("outcome") == "failure"]
        failure_rate = len(failures) / total if total else 0.0
        # 同时检查请求量和失败比例，避免低流量时一次偶发失败就触发告警。
        min_requests = int(self.config["llm_min_requests"])
        threshold = float(self.config["llm_failure_rate"])
        error_counts = Counter(event.get("error_code") or "unexpected_error" for event in failures)
        primary_error = error_counts.most_common(1)[0][0] if error_counts else ""
        return RuleEvaluation(
            rule_key="llm.failure_rate",
            active=total >= min_requests and failure_rate >= threshold,
            severity="warning",
            title="AI 服务失败率升高",
            summary=f"最近 {window} 分钟 AI 调用失败率为 {failure_rate:.0%}",
            current_value={
                "total": total,
                "successes": total - len(failures),
                "failures": len(failures),
                "failure_rate": round(failure_rate, 4),
                "primary_error_code": primary_error,
            },
            threshold={
                "window_minutes": window,
                "min_requests": min_requests,
                "failure_rate": threshold,
            },
        )

    def _api_access_or_quota(self, now):
        """逐个服务商检查最近一次鉴权、权限或额度故障之后是否已有成功记录。"""
        events = self._events(now=now)
        providers = sorted({event.get("provider", "") for event in events if event.get("provider")})
        evaluations = []
        for provider in providers:
            provider_events = [event for event in events if event.get("provider") == provider]
            latest = provider_events[-1]
            access_events = [
                event
                for event in provider_events
                if event.get("outcome") == "failure"
                and event.get("error_code") in self.ACCESS_OR_QUOTA_CODES
            ]
            success_events = [
                event for event in provider_events if event.get("outcome") == "success"
            ]
            # 按服务商分别判断恢复情况，后续超时等其他故障不能证明鉴权或额度问题已解决。
            last_access = access_events[-1] if access_events else None
            last_success = success_events[-1] if success_events else None
            active = bool(
                last_access
                and (
                    last_success is None
                    or last_access["_occurred_at"] > last_success["_occurred_at"]
                )
            )
            display_event = last_access if active else latest
            evaluations.append(
                RuleEvaluation(
                    rule_key=f"api.access_or_quota.{provider}",
                    active=active,
                    severity="critical",
                    title=f"{provider} API 鉴权或额度异常",
                    summary=(
                        f"{provider} API 需要检查鉴权或额度"
                        if active
                        else f"{provider} API 鉴权及额度状态正常"
                    ),
                    current_value={
                        "provider": provider,
                        "error_code": display_event.get("error_code", ""),
                        "http_status": display_event.get("http_status"),
                        "last_outcome": latest.get("outcome", ""),
                    },
                    threshold={"access_or_quota_error": True},
                )
            )
        return evaluations

    def _mail_counts(self, now):
        """分别检查待确认投递的积压程度和死信数量。"""
        counts = self.mail_job_store.get_monitoring_counts(now=now)
        awaiting_count = int(counts.get("awaiting_confirmation_count", 0))
        oldest_minutes = counts.get("oldest_awaiting_minutes")
        count_threshold = int(self.config["smtp_awaiting_count"])
        age_threshold = int(self.config["smtp_awaiting_age_minutes"])
        # 待确认数量和最久等待时间都达到阈值才告警，给管理员留出核实时间。
        smtp = RuleEvaluation(
            rule_key="smtp.awaiting_confirmation",
            active=(
                awaiting_count >= count_threshold
                and oldest_minutes is not None
                and int(oldest_minutes) >= age_threshold
            ),
            severity="critical",
            title="SMTP 待确认邮件堆积",
            summary=f"当前有 {awaiting_count} 封邮件等待发送结果确认",
            current_value={
                "count": awaiting_count,
                "oldest_minutes": oldest_minutes,
            },
            threshold={"count": count_threshold, "age_minutes": age_threshold},
        )
        dead_count = int(counts.get("dead_letter_count", 0))
        dead_threshold = int(self.config["dead_letter_count"])
        dead = RuleEvaluation(
            rule_key="mail_jobs.dead_letter_count",
            active=dead_count >= dead_threshold,
            severity="warning",
            title="邮件死信数量超阈值",
            summary=f"当前有 {dead_count} 条未处置死信",
            current_value={"count": dead_count},
            threshold={"count": dead_threshold},
        )
        return [smtp, dead]

    def _knowledge_rebuild(self, now):
        """以最近一次重建结果判断知识库故障是否仍存在。"""
        events = self._events(now=now, component="knowledge", operation="rebuild")
        latest = events[-1] if events else {}
        active = latest.get("outcome") == "failure"
        return RuleEvaluation(
            rule_key="knowledge.rebuild_failed",
            active=active,
            severity="warning",
            title="知识库重建失败",
            summary="最近一次知识库重建失败" if active else "知识库重建状态正常",
            current_value={
                "last_outcome": latest.get("outcome", ""),
                "error_code": latest.get("error_code", ""),
                "occurred_at": latest.get("occurred_at"),
            },
            threshold={"latest_outcome": "success"},
        )

    def evaluate_all(self, now=None):
        """评估全部规则并跳过出错的规则，此步骤不写入告警。"""
        now_value = now or self.clock()
        evaluations = []
        for name, evaluator in (
            ("imap", self._imap),
            ("mail_poll", self._mail_poll_stale),
            ("llm", self._llm_failure_rate),
            ("api", self._api_access_or_quota),
            ("mail_jobs", self._mail_counts),
            ("knowledge", self._knowledge_rebuild),
        ):
            try:
                result = evaluator(now_value)
                evaluations.extend(result if isinstance(result, list) else [result])
            except Exception as exc:
                # 单条规则异常时跳过本次判断，其他规则仍可触发告警或确认恢复。
                self.logger.warning(
                    "Alert rule evaluation failed for %s: %s",
                    name,
                    exc.__class__.__name__,
                )
        return evaluations

    def evaluate_and_persist(self, now=None):
        """按恢复次数和提醒间隔更新告警，返回各规则结果和新建通知编号。"""
        recovery_checks = int(self.config["recovery_consecutive_checks"])
        cooldown = int(self.config["reminder_cooldown_minutes"])
        results = []
        for evaluation in self.evaluate_all(now=now):
            notification_ids = self.monitoring_store.apply_evaluation(
                evaluation,
                recovery_checks=recovery_checks,
                reminder_cooldown_minutes=cooldown,
            )
            results.append(
                {
                    "evaluation": asdict(evaluation),
                    "notification_ids": notification_ids,
                }
            )
        return results
