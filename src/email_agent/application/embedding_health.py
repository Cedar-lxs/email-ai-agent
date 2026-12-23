"""区分向量服务连通性和当前知识片段的索引覆盖率。"""


def embedding_status(retriever, *, probe: bool = False) -> dict:
    """读取设置时只检查本地索引，用户主动检测时才调用一次模型。"""
    client = getattr(retriever, "embedding_client", None)
    index = getattr(retriever, "vector_index", None)
    report = {
        # True 表示连接和索引均正常，None 表示索引完整但未主动探测。
        "ok": False,
        "status": "disabled",
        "message": "当前使用关键词检索",
        # 当前检索客户端配置的嵌入模型及单条向量维度。
        "model": "",
        "dimensions": None,
        # 当前知识片段中可复用的向量数，与片段总数比较得到覆盖情况。
        "vectors": 0,
        "chunks": 0,
        # 主动探测的耗时，单位为毫秒，未取得探测结果时留空。
        "latency_ms": None,
        # 向量服务建议的重试等待秒数，默认无需等待。
        "retry_after_seconds": 0,
    }
    if not client or not index:
        return report

    report.update(model=client.model, dimensions=client.dimensions)
    try:
        if probe:
            retriever.refresh_local()
        chunks = retriever.store.chunks
        report["chunks"] = len(chunks)
        report["vectors"] = index.matching_count(chunks)
        if retriever.load_errors or not chunks:
            return dict(report, status="index_incomplete", message="请检查知识库文件及解析结果")
    except Exception:
        return dict(report, status="index_error", message="无法读取本地向量索引，请检查索引文件")

    if probe:
        try:
            result = client.health_check()
            report["latency_ms"] = result["latency_ms"]
            report["retry_after_seconds"] = result.get("retry_after_seconds", 0)
            if not result["ok"]:
                return dict(report, status="degraded", message=result["message"])
        except Exception:
            # 不把原始异常、地址、凭据或上游响应发送到工作台。
            return dict(report, status="degraded", message="向量服务检测失败，请检查服务后重试")
    elif client.disabled_reason or not client.available:
        return dict(
            report,
            status="degraded",
            message=client.disabled_reason or "向量服务未配置",
            retry_after_seconds=getattr(client, "retry_after_seconds", 0),
        )

    if report["vectors"] != report["chunks"]:
        return dict(
            report, status="index_incomplete", message="向量索引与知识库不一致，请核对模型后重建索引"
        )
    if not probe:
        return dict(report, status="unchecked", message="索引完整，尚未检测模型连接", ok=None)
    return dict(report, ok=True, status="healthy", message="向量服务正常，索引与知识库一致")
