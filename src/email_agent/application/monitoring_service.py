"""Orchestrate alert evaluation, durable delivery, and monitoring queries."""

import json
import uuid
from datetime import datetime


class MonitoringService:
    KIND_LABELS = {
        "triggered": "触发",
        "reminder": "提醒",
        "recovered": "恢复",
        "test": "测试",
    }

    def __init__(self, engine, store, notifier, config=None, clock=None, worker_id=None):
        self.engine = engine
        self.store = store
        self.notifier = notifier
        source = config or {}
        if isinstance(source.get("monitoring"), dict):
            source = source["monitoring"]
        self.config = source
        self.enabled = bool(source.get("enabled", True))
        self.clock = clock or datetime.now
        self.worker_id = worker_id or f"monitor-{uuid.uuid4().hex[:12]}"

    def _message(self, item) -> dict:
        payload = item.payload or {}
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
        result = self.notifier.send(self._message(item))
        self.store.complete_notification(
            item.id,
            ok=result.ok,
            response_code=result.response_code,
            error_code=result.error_code,
            safe_summary=result.safe_summary,
            retry_delays_seconds=self.config.get(
                "notification_retry_delays_seconds", [60, 300, 1800]
            ),
        )
        return result

    def run_once(self) -> dict:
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
        claimed = []
        evaluation_results = []
        try:
            # 先持久化告警，再尝试通知。未配置钉钉时，工作台仍可以查看告警。
            evaluation_results = self.engine.evaluate_and_persist(now=self.clock())
            if self.notifier.configured:
                # 按租约领取待发通知，避免手动检查和计划任务同时发送同一条提醒。
                claimed = self.store.claim_notifications(
                    self.worker_id,
                    limit=int(self.config.get("notification_batch_size", 20)),
                    lease_seconds=int(self.config.get("notification_lease_seconds", 60)),
                )
                for item in claimed:
                    result = self._deliver(item)
                    if result.ok:
                        sent += 1
                    else:
                        failed += 1
            cleanup = self.store.cleanup(
                int(self.config.get("event_retention_days", 90)),
                int(self.config.get("notification_retention_days", 90)),
            )
            # 心跳表示监控流程执行完成，通知投递失败次数由 failed 单独统计。
            self.store.finish_heartbeat("monitor", success=True)
            return {
                "ok": True,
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
        return {
            "enabled": self.enabled,
            "alerts": self.store.alert_counts(),
            "heartbeats": {
                "mail_poll": self.store.get_heartbeat("mail_poll"),
                "monitor": self.store.get_heartbeat("monitor"),
            },
            "dingtalk": {
                "configured": self.enabled and self.notifier.configured,
                "channel": self.store.notification_channel_status(),
            },
        }

    def list_alerts(self, statuses, page=1, page_size=20):
        return self.store.list_alerts(statuses, page, page_size)

    def alert_detail(self, alert_id):
        return self.store.get_alert_detail(alert_id)

    def acknowledge(self, alert_id, actor, reason):
        return self.store.acknowledge_alert(alert_id, actor, reason)

    def send_test_notification(self) -> dict:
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
        notification_id = self.store.queue_test_notification(
            {
                "title": "运行监控测试通知",
                "severity": "info",
                "summary": "钉钉告警通道测试成功",
                "current_value": {},
                "threshold": {},
            }
        )
        # 只领取本次创建的测试通知，避免测试通道时顺带发送队列中的业务告警。
        test_item = self.store.claim_notification(
            notification_id,
            self.worker_id,
            lease_seconds=int(self.config.get("notification_lease_seconds", 60)),
        )
        if test_item is None:
            return {
                "ok": False,
                "error_code": "notification_busy",
                "safe_summary": "测试通知暂时无法发送",
            }
        result = self._deliver(test_item)
        return {
            "ok": result.ok,
            "response_code": result.response_code,
            "error_code": result.error_code,
            "safe_summary": result.safe_summary,
        }
