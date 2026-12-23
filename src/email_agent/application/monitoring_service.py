"""统筹告警评估、可靠投递以及监控查询。"""

import json
import uuid
from datetime import datetime

from email_agent.infrastructure.dingtalk import DingTalkResult


class MonitoringService:
    """协调监控检查、钉钉通知和工作台上的告警处置。"""

    # 告警生命周期对应的钉钉标题标签。
    KIND_LABELS = {
        "triggered": "触发",
        "reminder": "提醒",
        "recovered": "恢复",
    }

    def __init__(self, engine, store, notifier, config=None, clock=None, worker_id=None):
        """载入监控配置，根据通知超时和重试次数为发送任务预留租期。"""
        # 按当前运行信号计算告警并登记待发通知。
        self.engine = engine
        # 保存心跳、告警、邮件订阅和通知投递状态。
        self.store = store
        # 负责向已配置的钉钉通道发送消息。
        self.notifier = notifier
        source = config or {}
        if isinstance(source.get("monitoring"), dict):
            source = source["monitoring"]
        # 当前监控配置，包含工作台链接、通知批量和数据保留策略。
        self.config = source
        # 监控总开关，关闭时跳过定期检查和测试通知。
        self.enabled = bool(source.get("enabled", True))
        # 告警评估和通知显示时间使用的本地时钟。
        self.clock = clock or datetime.now
        # 领取通知的执行者标识，用于核验发送权限。
        self.worker_id = worker_id or f"monitor-{uuid.uuid4().hex[:12]}"
        # 恢复通知的有效时长，沿用重复提醒间隔，单位为分钟。
        self.recovery_window_minutes = max(1, int(source.get("reminder_cooldown_minutes", 60)))
        # 当前执行者持有单条通知的租期，单位为秒。
        self.lease_seconds = max(1, int(source.get("notification_lease_seconds", 60)))
        timeout = getattr(notifier, "timeout_seconds", None)
        retries = getattr(notifier, "retries", None)
        if isinstance(timeout, int) and isinstance(retries, int):
            # 预留连接、读写和重试所需时间，避免一次正常的慢请求耗尽租约。
            self.lease_seconds = max(self.lease_seconds, 4 * timeout * (retries + 1) + 5)

    def _message(self, item) -> dict:
        """根据通知类型组装钉钉标题和正文，邮件动态只展示计数及统计时间。"""
        payload = item.payload or {}
        if item.kind == "test":
            return {
                "title": "AI 邮件助手 · 接入测试",
                "text": "### AI 邮件助手 · 接入测试\n\n这是一条钉钉通知测试，无需处理。",
            }
        if item.kind == "mail_activity":
            # 仅允许预定义名称和非负整数。即使队列里多了其他字段，也不向群里转发。
            lines = ["### AI 邮件助手 · 邮件动态"]
            for key, label in (
                ("new_count", "新邮件"),
                ("draft_count", "待审核"),
                ("escalated_count", "转人工"),
                ("overdue_count", "跟进超时"),
            ):
                count = payload.get(key)
                if type(count) is int and count > 0:
                    lines.append(f"- {label} {count} 封")
            # 重试时保留最初汇总的时间，不能将旧统计误当成目前的待办数量。
            try:
                collected = datetime.fromisoformat(getattr(item, "created_at", ""))
            except (TypeError, ValueError):
                collected = None
            if collected:
                lines.append(f"统计时间 {collected:%Y-%m-%d %H:%M}")
            lines.append("同一封邮件可能计入多项。当前状态请查看邮件工作台。")
            return {"title": "AI 邮件助手 · 邮件动态", "text": "\n\n".join(lines)}

        title = str(payload.get("title") or "运行监控通知")[:100]
        severity = str(payload.get("severity") or "info")[:20]
        summary = str(payload.get("summary") or "运行监控测试通知")[:300]
        current = payload.get("current_value")
        threshold = payload.get("threshold")
        current_text = json.dumps(
            current if isinstance(current, dict) else {},
            ensure_ascii=False,
            sort_keys=True,
        )[:1000]
        threshold_text = json.dumps(
            threshold if isinstance(threshold, dict) else {},
            ensure_ascii=False,
            sort_keys=True,
        )[:1000]
        base_url = str(self.config.get("dashboard_base_url") or "http://127.0.0.1:8765")
        dashboard_url = f"{base_url.rstrip('/')}/monitoring"
        label = self.KIND_LABELS.get(item.kind, "通知")
        text = "\n\n".join(
            (
                f"### [{label}] {title}",
                f"**严重程度**：{severity}",
                f"**摘要**：{summary}",
                f"**当前值**：`{current_text}`",
                f"**阈值**：`{threshold_text}`",
                f"**时间**：{self.clock().strftime('%Y-%m-%d %H:%M:%S')}",
                f"[查看运行监控]({dashboard_url})",
            )
        )
        return {"title": title, "text": text}

    def _deliver(self, item):
        """复核领取凭证后发送并登记结果，失去处理权时返回 None。"""
        message = self._message(item)
        if item.lease_owner != self.worker_id or not self.store.begin_dispatch(
            item, recovery_window_minutes=self.recovery_window_minutes
        ):
            return None
        try:
            send = self.notifier.send
            if item.kind == "test":
                send = getattr(self.notifier, "send_once", send)
            result = send(message)
        except Exception:
            # 单条通知失败不能影响后续通知，不保存可能含地址及密钥的异常原文。
            result = DingTalkResult(False, None, "transport_error", "钉钉通知发送失败")
        recorded = self.store.complete_notification(
            item.id,
            lease_owner=item.lease_owner,
            lease_token=item.lease_token,
            ok=result.ok,
            response_code=result.response_code,
            error_code=result.error_code,
            safe_summary=result.safe_summary,
            retry_delays_seconds=[]
            if item.kind == "test"
            else self.config.get("notification_retry_delays_seconds", [60, 300, 1800]),
        )
        return result if recorded else None

    def run_once(self) -> dict:
        """评估告警、汇总邮件动态、发送到期通知并清理超过保留期的记录。"""
        if not self.enabled:
            return {
                "ok": True,
                "enabled": False,
                "configured": False,
                "evaluated": 0,
                "claimed": 0,
                "sent": 0,
                "failed": 0,
                "cleanup": {"health_events": 0, "notifications": 0},
            }
        self.store.start_heartbeat("monitor")
        sent = 0
        failed = 0
        claimed = set()
        evaluation_results = []
        collection_error = ""
        try:
            # 先持久化告警，再尝试通知。未配置钉钉时，工作台仍可以查看告警。
            evaluation_results = self.engine.evaluate_and_persist(now=self.clock())
            if self.notifier.configured:
                try:
                    self.store.collect_mail_notifications()
                except Exception:
                    # 汇总失败会回滚计数，下轮可重新统计，先继续投递独立的运行告警。
                    collection_error = "mail_notification_collection_failed"
                # 每次只领取马上要发的那条。慢请求不消耗后续通知的租约。
                limit = min(100, max(1, int(self.config.get("notification_batch_size", 20))))
                while len(claimed) < limit:
                    items = self.store.claim_notifications(
                        self.worker_id,
                        limit=1,
                        lease_seconds=self.lease_seconds,
                        recovery_window_minutes=self.recovery_window_minutes,
                        exclude_ids=claimed,
                        include_tests=False,
                    )
                    if not items:
                        break
                    item = items[0]
                    claimed.add(item.id)
                    result = self._deliver(item)
                    if result is None:
                        continue
                    if result.ok:
                        sent += 1
                    else:
                        failed += 1
            cleanup = self.store.cleanup(
                int(self.config.get("event_retention_days", 90)),
                int(self.config.get("notification_retention_days", 90)),
            )
            # 心跳表示监控流程执行完成，通知投递失败次数由 failed 单独统计。
            self.store.finish_heartbeat(
                "monitor", success=not collection_error, error_code=collection_error
            )
            return {
                "ok": not collection_error,
                "enabled": True,
                "configured": self.notifier.configured,
                "evaluated": len(evaluation_results),
                "claimed": len(claimed),
                "sent": sent,
                "failed": failed,
                "cleanup": cleanup,
            }
        except Exception:
            self.store.finish_heartbeat("monitor", success=False, error_code="monitor_run_failed")
            raise

    def summary(self) -> dict:
        """汇总告警数量、收信和监控心跳以及钉钉通道状态。"""
        return {
            "enabled": self.enabled,
            "alerts": self.store.alert_counts(),
            "heartbeats": {
                "mail_poll": self.store.get_heartbeat("mail_poll"),
                "monitor": self.store.get_heartbeat("monitor"),
            },
            "dingtalk": {
                "configured": self.enabled and self.notifier.configured,
                "mail_notifications_enabled": (
                    self.enabled
                    and self.notifier.configured
                    and self.store.mail_notifications_enabled()
                ),
                "channel": self.store.notification_channel_status(),
            },
        }

    def list_alerts(self, statuses, page=1, page_size=20):
        """按告警状态筛选并分页返回结果。"""
        return self.store.list_alerts(statuses, page, page_size)

    def alert_detail(self, alert_id):
        """按告警编号查询详情，供工作台核实异常。"""
        return self.store.get_alert_detail(alert_id)

    def acknowledge(self, alert_id, actor, reason):
        """记录确认人和处理原因，故障是否恢复仍由规则判断。"""
        return self.store.acknowledge_alert(alert_id, actor, reason)

    def disable_mail_notifications(self) -> None:
        """关闭新增邮件提醒，重新启用时不补发停用期间的记录。"""
        self.store.disable_mail_notifications()

    def send_test_notification(self, *, enable_mail: bool = False) -> dict:
        """默认只验证通道，显式要求启用时再为新邮件建立起点。"""
        if not self.enabled:
            return {
                "ok": False,
                "error_code": "monitoring_disabled",
                "safe_summary": "运行监控尚未启用",
            }
        if not self.notifier.configured:
            return {
                "ok": False,
                "error_code": "not_configured",
                "safe_summary": "钉钉通知尚未配置",
            }
        if enable_mail and self.store.mail_notifications_enabled():
            return {"ok": True, "safe_summary": "新增邮件提醒已启用，未重复发送测试通知"}
        notification_id = self.store.queue_test_notification({"title": "AI 邮件助手 · 接入测试"})
        # 只领取本次创建的测试通知，避免测试通道时顺带发送队列中的业务告警。
        test_item = self.store.claim_notification(
            notification_id,
            self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if test_item is None:
            return {
                "ok": False,
                "error_code": "notification_busy",
                "safe_summary": "测试通知暂时无法发送",
            }
        result = self._deliver(test_item)
        if result is None:
            return {
                "ok": False,
                "error_code": "notification_lease_lost",
                "safe_summary": "测试通知已失去领取凭证，请核对状态",
            }
        if enable_mail and result.ok:
            try:
                enabled = self.store.enable_mail_notifications()
            except Exception:
                enabled = False
            if not enabled:
                return {
                    "ok": False,
                    "test_sent": True,
                    "error_code": "mail_activation_failed",
                    "safe_summary": "测试已发送，建立邮件提醒起点失败。请先检查收件库，勿重复测试。",
                }
        return {
            "ok": result.ok,
            "response_code": result.response_code,
            "error_code": result.error_code,
            "safe_summary": "测试已发送，新增邮件提醒已启用"
            if enable_mail and result.ok
            else result.safe_summary,
        }
