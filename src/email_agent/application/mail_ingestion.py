"""Durably ingest IMAP messages by UID before business processing."""

import uuid
from datetime import datetime, timedelta

from email_agent.domain.models import IngestionResult
from email_agent.infrastructure.mail_fetcher import MailFetcher


class MailIngestionService:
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
        self.store = store
        self.spool = spool
        self.account = account
        self.folder = folder
        self.batch_size = max(1, int(batch_size))
        self.lookback_days = max(1, int(lookback_days))
        self.clock = clock or datetime.now

    def ingest(self, fetcher) -> IngestionResult:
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
        # IMAP 的 SINCE 条件按日期筛选，工作进程再根据邮件时间判断是否超过回溯期限。
        cutoff_date = (self.clock() - timedelta(days=self.lookback_days)).date()
        # 按 UID 从小到大分批扫描，避免游标推进后跳过本批未处理的较小 UID。
        uids = sorted(int(uid) for uid in fetcher.search_uids(after_uid, since_date=cutoff_date))
        for uid in uids[: self.batch_size]:
            raw = fetcher.fetch_uid(uid)
            job_id = uuid.uuid4().hex
            # 先保存原文，再登记任务。写入失败时游标留在原处，下轮仍能拉取这封邮件。
            stored = self.spool.store(job_id, raw)
            # 缺少 Message-ID 时使用原文摘要生成稳定标识，重复拉取同一原文仍能识别。
            message_id = MailFetcher.extract_message_id(raw, stored.sha256)
            row, created = self.store.record_discovery(
                job_id=job_id,
                account=self.account,
                folder=self.folder,
                uid_validity=uid_validity,
                imap_uid=uid,
                message_id=message_id,
                raw_path=stored.path,
                raw_sha256=stored.sha256,
            )
            if created:
                discovered.append(row["id"])
            else:
                # 同一 UID 已登记，只清理本轮新写的副本，保留已有任务引用的原文。
                self.spool.discard(stored.path)
            scanned.append(uid)
        return IngestionResult(tuple(discovered), tuple(scanned), uid_validity)
