"""按 IMAP 游标接收新邮件并补拉失败的原件。"""

import imaplib
import uuid
from datetime import datetime, timedelta
from email.errors import MessageError

from email_agent.domain.models import IngestionResult
from email_agent.infrastructure.mail_fetcher import MailFetcher


class MailIngestionService:
    """从 IMAP 文件夹增量收件，保存原件并登记处理任务。"""

    def __init__(
        self,
        store,
        spool,
        account: str,
        folder: str = "INBOX",
        batch_size: int = 20,
        lookback_days: int = 30,
        clock=None,
    ):
        """绑定收件来源、原件暂存区和每轮扫描的范围。"""
        # 管理各邮箱文件夹的扫描游标、补拉计划和新任务。
        self.store = store
        # 在任务入库前保存原始字节，提供文件路径和校验摘要。
        self.spool = spool
        # 收件账号，与文件夹共同限定游标归属。
        self.account = account
        # 当前扫描的 IMAP 文件夹，切换文件夹后 UID 不能混用。
        self.folder = folder
        # 每轮拉取新 UID 的上限，失败补拉另计名额。
        self.batch_size = max(1, int(batch_size))
        # 按 IMAP 收件日期回溯的天数，最少一天。
        self.lookback_days = max(1, int(lookback_days))
        # 用于计算本轮收件起始日期的本地时钟。
        self.clock = clock or datetime.now

    def ingest(self, fetcher) -> IngestionResult:
        """扫描新 UID 并补拉到期邮件，返回新任务、已扫描和延期的 UID。"""
        uid_validity = str(fetcher.select_folder(self.folder))
        if not uid_validity.isdigit():
            raise RuntimeError("IMAP 未返回有效 UIDVALIDITY")

        cursor = self.store.get_cursor(self.account, self.folder)
        if cursor and cursor.uid_validity != uid_validity:
            # 邮箱重建后，同一个 UID 可能对应另一封邮件，沿用旧游标会漏收。
            self.store.reset_cursor(self.account, self.folder, uid_validity)
            after_uid = 0
        else:
            after_uid = cursor.last_scanned_uid if cursor else 0

        discovered = []
        scanned = []
        deferred = []
        # IMAP 的 SINCE 条件按日期筛选，工作进程再根据邮件时间判断是否超过回溯期限。
        cutoff_date = (self.clock() - timedelta(days=self.lookback_days)).date()
        # 按 UID 从小到大分批扫描，避免游标推进后跳过本批未处理的较小 UID。
        uids = sorted(
            {
                int(uid)
                for uid in fetcher.search_uids(after_uid, since_date=cutoff_date)
                if int(uid) > after_uid
            }
        )
        # 补拉独立限额，即使批次大小为 1，坏邮件也不能耗尽新邮件的名额。
        retries = self.store.due_fetch_uids(
            self.account, self.folder, uid_validity, max(1, self.batch_size // 4)
        )
        fetch_with_date = getattr(fetcher, "fetch_uid_with_date", None)
        for uid in uids[: self.batch_size] + retries:
            try:
                if fetch_with_date is None:
                    raw, received_at = fetcher.fetch_uid(uid), ""
                else:
                    raw, received_at = fetch_with_date(uid)
            except Exception as exc:
                self.store.defer_uid(self.account, self.folder, uid_validity, uid, "fetch")
                deferred.append(uid)
                # 已断线时只登记正在拉取的 UID。其余邮件在下次连接时优先处理。
                if isinstance(exc, (imaplib.IMAP4.abort, OSError, EOFError)):
                    break
                continue
            job_id = uuid.uuid4().hex
            # 先保存原文，再登记任务。写入失败时游标留在原处，下轮仍能拉取这封邮件。
            stored = self.spool.store(job_id, raw)
            # 缺少 Message-ID 时使用原文摘要生成稳定标识，重复拉取同一原文仍能识别。
            try:
                message_id = MailFetcher.extract_message_id(raw, stored.sha256)
            except (MessageError, ValueError, TypeError, RecursionError):
                # 原文已落盘，畸形头也需留下可追踪的任务，不能堵住同一批后续邮件。
                message_id = f"generated-{stored.sha256[:32]}@local"
            row, created = self.store.record_discovery(
                job_id=job_id,
                account=self.account,
                folder=self.folder,
                uid_validity=uid_validity,
                imap_uid=uid,
                message_id=message_id,
                raw_path=stored.path,
                raw_sha256=stored.sha256,
                received_at=received_at,
            )
            if created:
                discovered.append(row["id"])
            else:
                # 同一 UID 已登记，只清理本轮新写的副本，保留已有任务引用的原文。
                self.spool.discard(stored.path)
            scanned.append(uid)
        return IngestionResult(tuple(discovered), tuple(scanned), uid_validity, tuple(deferred))
