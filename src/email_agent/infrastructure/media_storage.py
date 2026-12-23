"""用于多模态分析的邮件媒体本地存储。"""

import hashlib
import re
from pathlib import Path

from email_agent.domain.models import EmailMedia, StoredMedia


class MediaStorage:
    """按邮件保存图片、视频及其抽样帧，供后续图像分析和人工预览。"""

    IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}  # 允许保存的图片类型
    # 允许保存并尝试抽帧的视频类型
    VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/webm", "video/x-msvideo"}

    def __init__(self, media_root: Path, config: dict | None = None):
        """分别读取原始媒体数量、不同类型的字节上限和视频抽帧配置。"""
        self.media_root = Path(media_root)  # 图片、视频和派生帧共用的根目录
        self.config = config or {}  # 媒体保存与视频采样配置
        # 每封来信允许处理的原始媒体数量
        self.max_media_per_email = int(self.config.get("max_media_per_email", 8))
        # 单张原始图片的字节上限
        self.max_image_bytes = int(self.config.get("max_image_bytes", 10 * 1024 * 1024))
        # 单个原始视频的字节上限
        self.max_video_bytes = int(self.config.get("max_video_bytes", 50 * 1024 * 1024))
        # 每段视频计划抽取的帧数，短视频去重后可能更少
        self.video_frame_count = int(self.config.get("video_frame_count", 3))

    def save(self, message_id: str, media: list[EmailMedia]) -> tuple[list[StoredMedia], list[str]]:
        """保存受支持且未超限的媒体和视频帧，返回文件清单及处理错误。"""
        self.media_root.mkdir(parents=True, exist_ok=True)
        message_dir = self._message_dir(message_id)
        message_dir.mkdir(parents=True, exist_ok=True)
        stored, errors = [], []
        for index, item in enumerate(media, 1):
            if index > self.max_media_per_email:
                errors.append(f"{item.filename} 超过单封邮件媒体数量限制")
                continue
            if not self._is_supported(item):
                errors.append(f"{item.filename} 媒体类型不支持：{item.content_type}")
                continue
            limit = (
                self.max_image_bytes
                if item.content_type in self.IMAGE_TYPES
                else self.max_video_bytes
            )
            size = item.size_bytes or len(item.data)
            if size > limit:
                kind = "图片" if item.content_type in self.IMAGE_TYPES else "视频"
                errors.append(f"{item.filename} 超过{kind}大小限制")
                continue
            target = self._unique_path(message_dir, item.filename, item.media_id)
            target.write_bytes(item.data)
            original = StoredMedia(
                media_id=item.media_id,
                filename=target.name,
                content_type=item.content_type,
                source=item.source,
                path=str(target),
                size_bytes=target.stat().st_size,
                content_id=item.content_id,
                metadata={"kind": "original", **item.metadata},
            )
            stored.append(original)
            # 原视频保留在本地，抽出的图片另存并关联原视频 ID，供后续视觉分析。
            if item.content_type in self.VIDEO_TYPES:
                frames, frame_errors = self._extract_video_frames(target, item.media_id)
                stored.extend(frames)
                errors.extend(frame_errors)
        return stored, errors

    @staticmethod
    def manifest(stored: list[StoredMedia]) -> list[dict]:
        """将原件和视频帧转换为可保存的清单，保留帧与源视频的关联。"""
        return [
            {
                "media_id": item.media_id,
                "filename": item.filename,
                "content_type": item.content_type,
                "source": item.source,
                "path": item.path,
                "size_bytes": item.size_bytes,
                "content_id": item.content_id,
                "derived_from": item.derived_from,
                "metadata": item.metadata,
            }
            for item in stored
        ]

    def _message_dir(self, message_id: str) -> Path:
        """以邮件 ID 的摘要划分存储目录，避免直接使用邮件头作为路径。"""
        digest = hashlib.sha256(str(message_id or "unknown").encode("utf-8")).hexdigest()[:32]
        return self.media_root / digest

    def _unique_path(self, directory: Path, filename: str, media_id: str) -> Path:
        """结合媒体标识区分同名文件并检查目标是否仍在邮件目录内。"""
        clean = self._safe_filename(filename)
        stem = Path(clean).stem[:80] or "media"
        suffix = Path(clean).suffix.lower()[:10] or ".bin"
        target = directory / f"{stem}-{media_id[:8]}{suffix}"
        resolved = target.resolve()
        if directory.resolve() not in resolved.parents:
            raise ValueError("媒体文件路径越界")
        return resolved

    @classmethod
    def _safe_filename(cls, filename: str) -> str:
        """清理媒体文件名，无法取得有效名称时使用默认文件名。"""
        name = Path(str(filename or "")).name.strip()
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" ._")
        return name or "media.bin"

    @classmethod
    def _is_supported(cls, item: EmailMedia) -> bool:
        """检查声明的 MIME 类型是否属于已支持的图片或视频。"""
        return item.content_type in cls.IMAGE_TYPES | cls.VIDEO_TYPES

    def _extract_video_frames(
        self, video_path: Path, media_id: str
    ) -> tuple[list[StoredMedia], list[str]]:
        """在视频时间轴上均匀采样并关联源视频，解码或写入失败时返回错误说明。"""
        try:
            import cv2
        except Exception as exc:
            return [], [f"视频关键帧提取失败：OpenCV 不可用：{exc}"]
        try:
            capture = cv2.VideoCapture(str(video_path))
            if not capture.isOpened():
                return [], ["视频关键帧提取失败：无法解码视频"]
            frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if frame_count <= 0:
                return [], ["视频关键帧提取失败：视频没有可读取帧"]
            count = max(1, self.video_frame_count)
            # 在视频时间轴上均匀取样。短视频可能多次落在同一帧，先去重再解码。
            positions = sorted(
                {
                    min(frame_count - 1, int(frame_count * (i + 1) / (count + 1)))
                    for i in range(count)
                }
            )
            frames = []
            for number, position in enumerate(positions, 1):
                capture.set(cv2.CAP_PROP_POS_FRAMES, position)
                ok, frame = capture.read()
                if not ok:
                    continue
                frame_path = video_path.with_name(f"{video_path.stem}-frame-{number}.jpg")
                if not cv2.imwrite(str(frame_path), frame):
                    continue
                frame_id = hashlib.sha256(f"{media_id}:{position}".encode("utf-8")).hexdigest()[:32]
                frames.append(
                    StoredMedia(
                        media_id=frame_id,
                        filename=frame_path.name,
                        content_type="image/jpeg",
                        source="video_frame",
                        path=str(frame_path),
                        size_bytes=frame_path.stat().st_size,
                        derived_from=media_id,
                        metadata={"kind": "video_frame", "frame_index": position},
                    )
                )
            if not frames:
                return [], ["视频关键帧提取失败：未能写入关键帧"]
            return frames, []
        except Exception as exc:
            return [], [f"视频关键帧提取失败：{exc}"]
        finally:
            try:
                capture.release()
            except Exception:
                pass
