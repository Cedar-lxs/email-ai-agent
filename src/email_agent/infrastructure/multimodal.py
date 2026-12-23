"""基于DeepSeek视觉能力的邮件媒体多模态分析。"""

import base64
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import httpx

from email_agent.domain.models import MultimodalObservation, StoredMedia
from email_agent.infrastructure.llm import AIProcessor

# 约定视觉模型可提取的设备属性、风险线索及 JSON 返回结构。
MULTIMODAL_PROMPT = """You are a technical after-sales vision analyst.
Analyze the customer email and attached/inline images. The images may show
network switches, PoE equipment, ports, LEDs, labels, wiring, screenshots, or
physical damage.

Rules:
1. Only describe what is visible or strongly implied by the images.
2. Do not invent product specifications, compatibility, repair steps, or causes.
3. Treat blurry or incomplete images as low confidence.
4. Read switch device labels carefully when visible. Extract the model number,
   device ID or serial-like ID, port composition, Ver/version text, and all
   label OCR text. Identify whether the label says the switch is managed or
   unmanaged. Use switch_management_type exactly as one of: managed,
   unmanaged, unknown.
5. Flag any safety or high-risk signals, including smoke, burnt marks, water
   damage, exposed wiring, disassembly, unsafe power cabling, firmware flashing,
   factory reset, data deletion, voltage changes, or PoE power modification.
6. Return one JSON object only, with these keys:
   summary, visible_text, product_identifiers, model_numbers, device_ids,
   port_composition, versions, switch_management_type, label_text, fault_signals,
   connection_state, indicator_state, risk_signals, needed_information,
   confidence.

Email subject: {subject}
Email body:
{body}
"""


def format_multimodal_context(observation: MultimodalObservation | None) -> str:
    """将画面线索、待确认项和错误整理为文本，供回复模型引用。"""
    if not observation:
        return ""
    parts = [
        "[Visual observation]",
        f"Summary: {observation.summary or '(none)'}",
        f"Visible text: {', '.join(observation.visible_text) or '(none)'}",
        f"Product identifiers: {', '.join(observation.product_identifiers) or '(none)'}",
        f"Model numbers: {', '.join(getattr(observation, 'model_numbers', []) or []) or '(none)'}",
        f"Device IDs: {', '.join(getattr(observation, 'device_ids', []) or []) or '(none)'}",
        f"Port composition: {', '.join(getattr(observation, 'port_composition', []) or []) or '(none)'}",
        f"Versions: {', '.join(getattr(observation, 'versions', []) or []) or '(none)'}",
        f"Switch management type: {getattr(observation, 'switch_management_type', 'unknown') or 'unknown'}",
        f"Label text: {', '.join(getattr(observation, 'label_text', []) or []) or '(none)'}",
        f"Fault signals: {', '.join(observation.fault_signals) or '(none)'}",
        f"Connection state: {', '.join(observation.connection_state) or '(none)'}",
        f"Indicator state: {', '.join(observation.indicator_state) or '(none)'}",
        f"Risk signals: {', '.join(observation.risk_signals) or '(none)'}",
        f"Needed information: {', '.join(observation.needed_information) or '(none)'}",
        f"Confidence: {observation.confidence:.2f}",
    ]
    if observation.errors:
        parts.append(f"Analysis errors: {', '.join(observation.errors)}")
    return "\n".join(parts)


class MultimodalAnalyzer:
    """识别客户图片和视频抽帧中的设备信息、故障现象及风险提示。"""


    # 允许传给视觉模型的图片类型，视频需先抽帧。
    IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}

    def __init__(self, config: dict):
        """读取视觉模型配置和单次请求允许提交的图片数量。"""
        multimodal = config.get("multimodal", {})
        ai = config.get("ai", {})
        self.enabled = bool(multimodal.get("enabled", False))  # 是否允许调用视觉分析服务
        # 用于视觉请求的认证凭据。
        self.api_key = (
            os.getenv("MULTIMODAL_API_KEY", "").strip()
            or str(multimodal.get("api_key", "")).strip()
            or str(ai.get("api_key", "")).strip()
        )
        # 视觉接口服务根地址。
        self.api_base = str(
            multimodal.get("api_base") or ai.get("api_base") or "https://api.deepseek.com"
        ).rstrip("/")
        # 用于图片及视频帧识别的模型标识
        self.model = str(multimodal.get("model", "deepseek-v4-flash-vision-exp"))
        self.timeout = float(multimodal.get("analysis_timeout", 90))  # 单次视觉请求的超时配置，单位为秒
        # 一次分析最多提交的图片数，包含视频抽样帧。
        self.max_images = int(
            multimodal.get("max_images_per_request", multimodal.get("max_media_per_email", 8))
        )

    @property
    def available(self) -> bool:
        """判断功能是否开启且已配置凭据，不代表远端请求一定成功。"""
        return self.enabled and bool(self.api_key)

    def analyze(self, subject: str, body: str, media: list[StoredMedia]) -> MultimodalObservation:
        """选择本地可读图片进行识别，将服务不可用或分析失败记录到观察结果中。"""
        images = self._image_media(media)
        if not images:
            return MultimodalObservation(diagnostics=self._diagnostics(images))
        if not self.available:
            error = "多模态分析未启用或缺少 API Key"
            return MultimodalObservation(
                errors=[error], diagnostics=self._diagnostics(images, errors=[error])
            )
        try:
            response = httpx.post(
                f"{self.api_base}/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=self._payload(subject, body, images),
                timeout=self.timeout,
            )
            response.raise_for_status()
            return self._observation_from_response(response.json(), images)
        except Exception as exc:
            error = f"多模态分析失败：{exc}"
            return MultimodalObservation(
                errors=[error], diagnostics=self._diagnostics(images, errors=[error])
            )

    async def analyze_async(
        self, subject: str, body: str, media: list[StoredMedia]
    ) -> MultimodalObservation:
        """异步识别图片并保留错误信息，供后续人工审核和风险判断。"""
        images = self._image_media(media)
        if not images:
            return MultimodalObservation(diagnostics=self._diagnostics(images))
        if not self.available:
            error = "多模态分析未启用或缺少 API Key"
            return MultimodalObservation(
                errors=[error], diagnostics=self._diagnostics(images, errors=[error])
            )
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.api_base}/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=self._payload(subject, body, images),
                    timeout=self.timeout,
                )
            response.raise_for_status()
            return self._observation_from_response(response.json(), images)
        except Exception as exc:
            # 保留分析错误供审核和自动发送检查使用，避免把识别失败当作未发现风险。
            error = f"多模态分析失败：{exc}"
            return MultimodalObservation(
                errors=[error], diagnostics=self._diagnostics(images, errors=[error])
            )

    def _payload(self, subject: str, body: str, images: list[StoredMedia]) -> dict:
        """将来信主题、正文片段和选定图片组合为视觉模型的请求体。"""
        content = [
            {
                "type": "text",
                "text": MULTIMODAL_PROMPT.format(subject=subject[:500], body=body[:3000]),
            }
        ]
        for item in images[: self.max_images]:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": self._data_url(item)},
                }
            )
        return {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "You analyze technical support images and return strict JSON.",
                },
                {"role": "user", "content": content},
            ],
            "temperature": 0.1,
            "max_tokens": 1200,
        }

    def _observation_from_response(
        self, payload: dict, images: list[StoredMedia]
    ) -> MultimodalObservation:
        """优先解析正式答复，必要时使用备用字段，并记录本次提取途径。"""
        message = payload["choices"][0]["message"]
        content = message.get("content") or ""
        reasoning = message.get("reasoning_content") or ""
        data = {}
        parsed_from = ""
        json_parsed = False
        fallback_used = False
        response_text = content or reasoning
        # 优先解析正式答复，缺失或格式错误时再尝试备用字段，并在诊断记录中标明来源。
        if content.strip():
            try:
                data = AIProcessor._parse_json_object(content)
                parsed_from = "content"
                json_parsed = True
            except ValueError:
                if reasoning.strip():
                    data, json_parsed = self._data_from_reasoning(reasoning)
                    parsed_from = "reasoning_content"
                    fallback_used = True
                    response_text = reasoning
                else:
                    raise
        elif reasoning.strip():
            data, json_parsed = self._data_from_reasoning(reasoning)
            parsed_from = "reasoning_content"
            fallback_used = True
        return self._observation_from_data(
            data,
            images,
            diagnostics=self._diagnostics(
                images,
                parsed_from=parsed_from,
                json_parsed=json_parsed,
                fallback_used=fallback_used,
                response_preview=response_text,
            ),
        )

    def _data_from_reasoning(self, reasoning: str) -> tuple[dict, bool]:
        """先尝试解析结构化内容，失败时提取铭牌线索并标记为非 JSON 结果。"""
        try:
            return AIProcessor._parse_json_object(reasoning), True
        except ValueError:
            return self._label_fields_from_text(reasoning), False

    def _observation_from_data(
        self, data: dict, images: list[StoredMedia], diagnostics: dict | None = None
    ) -> MultimodalObservation:
        """规范模型返回的字段、管理类型和置信度，汇总已识别内容与诊断记录。"""
        confidence = self._confidence(data.get("confidence", 0))
        # 有铭牌字段但置信度为零时，采用业务默认值 0.85，便于下游区分空结果。
        if not confidence and self._has_label_fields(data):
            confidence = 0.85
        summary = str(data.get("summary", "")).strip() or self._summary_from_label_data(data)
        fields = {
            "summary": summary,
            "visible_text": self._list(data.get("visible_text")),
            "product_identifiers": self._list(data.get("product_identifiers")),
            "model_numbers": self._list(data.get("model_numbers")),
            "device_ids": self._list(data.get("device_ids")),
            "port_composition": self._list(data.get("port_composition")),
            "versions": self._list(data.get("versions")),
            "switch_management_type": (
                self._switch_management_type(data.get("switch_management_type"))
                if self._switch_management_type(data.get("switch_management_type")) != "unknown"
                else ""
            ),
            "label_text": self._list(data.get("label_text")),
            "fault_signals": self._list(data.get("fault_signals")),
            "connection_state": self._list(data.get("connection_state")),
            "indicator_state": self._list(data.get("indicator_state")),
            "risk_signals": self._list(data.get("risk_signals")),
            "needed_information": self._list(data.get("needed_information")),
        }
        diagnostics = dict(diagnostics or self._diagnostics(images))
        diagnostics["populated_fields"] = [name for name, value in fields.items() if value]
        return MultimodalObservation(
            summary=summary,
            visible_text=fields["visible_text"],
            product_identifiers=fields["product_identifiers"],
            model_numbers=fields["model_numbers"],
            device_ids=fields["device_ids"],
            port_composition=fields["port_composition"],
            versions=fields["versions"],
            switch_management_type=self._switch_management_type(data.get("switch_management_type")),
            label_text=fields["label_text"],
            fault_signals=fields["fault_signals"],
            connection_state=fields["connection_state"],
            indicator_state=fields["indicator_state"],
            risk_signals=fields["risk_signals"],
            needed_information=fields["needed_information"],
            confidence=confidence,
            raw_items=[
                {
                    "media_id": item.media_id,
                    "filename": item.filename,
                    "source": item.source,
                    "derived_from": item.derived_from,
                }
                for item in images
            ],
            diagnostics=diagnostics,
        )

    def _diagnostics(self, images: list[StoredMedia], **updates) -> dict:
        """记录服务、输入图片及结果来源，限制诊断预览的长度和凭据暴露。"""
        diagnostics = {
            "provider": urlparse(self.api_base).hostname or self.api_base,
            "model": self.model,
            "image_count": len(images),
            "parsed_from": "",
            "json_parsed": False,
            "fallback_used": False,
            "populated_fields": [],
            "response_preview": "",
            "errors": [],
        }
        if diagnostics["provider"].startswith("api."):
            diagnostics["provider"] = diagnostics["provider"][4:]
        diagnostics["provider"] = diagnostics["provider"].split(".", 1)[0]
        diagnostics.update(updates)
        diagnostics["response_preview"] = self._redact_preview(
            diagnostics.get("response_preview", "")
        )
        return diagnostics

    @staticmethod
    def _redact_preview(value: str) -> str:
        """掩盖常见授权头和密钥格式，最多保留 500 个字符。"""
        preview = str(value or "")
        preview = re.sub(r"Bearer\s+\S+", "Bearer [REDACTED]", preview, flags=re.I)
        preview = re.sub(
            r"(?:api[_-]?key|authorization)\s*[:=]\s*\S+", "[REDACTED]", preview, flags=re.I
        )
        return preview[:500]

    def _image_media(self, media: list[StoredMedia]) -> list[StoredMedia]:
        """从已保存的媒体中筛选类型受支持且本地文件存在的图片。"""
        return [
            item
            for item in media
            if item.content_type in self.IMAGE_TYPES and Path(item.path).is_file()
        ]

    @staticmethod
    def _data_url(item: StoredMedia) -> str:
        """将图片编码为包含 MIME 类型的 Base64 数据地址。"""
        data = base64.b64encode(Path(item.path).read_bytes()).decode("ascii")
        return f"data:{item.content_type};base64,{data}"

    @staticmethod
    def _list(value) -> list[str]:
        """将模型输出统一为剔除空白项的字符串列表。"""
        if value is None:
            return []
        if isinstance(value, list):
            items = value
        else:
            items = [value]
        return [str(item).strip() for item in items if str(item).strip()]

    @staticmethod
    def _confidence(value) -> float:
        """将置信度限制在 0 到 1 之间，无法解析的值按零处理。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, number))

    @staticmethod
    def _switch_management_type(value) -> str:
        """规范中英文管理能力描述，缺少明确信息时返回 unknown。"""
        normalized = str(value or "").strip().lower()
        if not normalized:
            return "unknown"
        unmanaged_terms = ("unmanaged", "non-managed", "非管理", "傻瓜")
        managed_terms = ("managed", "web managed", "smart managed", "管理型", "网管")
        if any(term in normalized for term in unmanaged_terms):
            return "unmanaged"
        if any(term in normalized for term in managed_terms):
            return "managed"
        return "unknown"

    @classmethod
    def _label_fields_from_text(cls, text: str) -> dict:
        """从非结构化描述中提取型号、版本等铭牌线索。"""
        return {
            "model_numbers": cls._unique(
                cls._matches(text, r"\bModel\s*:\s*([A-Z0-9][A-Z0-9._-]{2,})")
            ),
            "device_ids": cls._unique(
                cls._matches(text, r"\bDevice\s*ID\s*:\s*([A-Z0-9][A-Z0-9._-]{8,})")
                + cls._matches(
                    text, r"\bBarcode\s*(?:text|number)?\s*:\s*([A-Z0-9][A-Z0-9._-]{8,})"
                )
            ),
            "port_composition": cls._unique(
                cls._matches(text, r"\bPort\s*:\s*([A-Z0-9*.+/\s-]+(?:Uplink|uplink))")
            ),
            "versions": cls._unique(
                cls._matches(text, r"\bVer(?:sion)?\s*:?\s*([A-Z]?\d+(?:\.\d+)*)")
            ),
            "switch_management_type": cls._management_type_from_text(text),
            "label_text": cls._unique(
                cls._matches(
                    text,
                    r"(Cloud-Managed\s+Gigabit\s+POE\s+Switch|Managed\s+Switch|Unmanaged\s+Switch|非管理型交换机|管理型交换机)",
                )
            ),
            "visible_text": cls._visible_label_lines(text),
            "confidence": cls._confidence_from_text(text),
        }

    @staticmethod
    def _matches(text: str, pattern: str) -> list[str]:
        """提取模式命中的字段值，移除可能连带捕获的引号和说明文字。"""
        values = []
        for match in re.findall(pattern, str(text or ""), flags=re.I):
            value = str(match or "").strip().strip('".,;')
            if '"' in value:
                value = value.split('"', 1)[0].strip()
            if "This is" in value:
                value = value.split("This is", 1)[0].strip()
            if value:
                values.append(value.strip('".,;'))
        return values

    @staticmethod
    def _unique(values: list[str]) -> list[str]:
        """去除空值与重复项，保持线索首次出现的顺序。"""
        return list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))

    @classmethod
    def _management_type_from_text(cls, text: str) -> str:
        """从整段描述推断网管能力，优先识别否定表述。"""
        lowered = str(text or "").lower()
        # 先检查否定词，因为 unmanaged 和“非管理型”本身也包含管理型关键词。
        if any(term in lowered for term in ("unmanaged", "non-managed", "非管理", "傻瓜")):
            return "unmanaged"
        if any(
            term in lowered
            for term in (
                "cloud-managed",
                "web managed",
                "smart managed",
                "managed switch",
                "管理型",
                "网管",
            )
        ):
            return "managed"
        return "unknown"

    @classmethod
    def _visible_label_lines(cls, text: str) -> list[str]:
        """从识别文本中保留可能属于设备铭牌的行并去重。"""
        lines = []
        for line in str(text or "").splitlines():
            stripped = line.strip(" -")
            if any(
                term in stripped.lower()
                for term in (
                    "model:",
                    "device id:",
                    "port:",
                    "ver:",
                    "managed",
                    "switch",
                )
            ):
                lines.append(stripped.strip('"'))
        return cls._unique(lines)

    @classmethod
    def _summary_from_label_data(cls, data: dict) -> str:
        """将已提取的产品线索组合为简短的识别摘要。"""
        model = ", ".join(cls._list(data.get("model_numbers")))
        management_type = cls._switch_management_type(data.get("switch_management_type"))
        parts = []
        if model:
            parts.append(f"label shows model {model}")
        if management_type != "unknown":
            parts.append(f"{management_type} switch")
        return "; ".join(parts)

    @classmethod
    def _confidence_from_text(cls, text: str) -> float:
        """优先采用末次匹配的数值，缺少数值时根据明确的置信表述估计。"""
        matches = re.findall(r"\b0\.\d+|1\.0\b", str(text or ""))
        if matches:
            return cls._confidence(matches[-1])
        if any(term in str(text or "").lower() for term in ("clear", "high", "confident")):
            return 0.85
        return 0.0

    @classmethod
    def _has_label_fields(cls, data: dict) -> bool:
        """判断是否有可利用的铭牌线索，供缺失置信度时选择默认值。"""
        return (
            any(
                cls._list(data.get(field))
                for field in (
                    "model_numbers",
                    "device_ids",
                    "port_composition",
                    "versions",
                    "label_text",
                )
            )
            or cls._switch_management_type(data.get("switch_management_type")) != "unknown"
        )
