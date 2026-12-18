"""知识文件管理、结构化条目编辑和索引重建。"""

from flask import current_app, jsonify, request

from email_agent.web.auth import token_required

from .blueprint import bp


@bp.get("/knowledge")
@token_required
def get_knowledge():
    """获取知识文件和索引状态。"""
    service = current_app.extensions["services"].knowledge
    files = [
        {
            # 操作文件时用相对路径区分不同目录下的同名文件，filename 只用于显示。
            "name": service.relative_name(path),
            "filename": path.name,
            "directory": path.relative_to(service.knowledge_dir).parent.as_posix() or "root",
            "suffix": path.suffix.upper().lstrip("."),
            "size": path.stat().st_size,
            "editable": service.is_editable_article(path),
        }
        for path in service.list_files()
    ]
    try:
        stats = service.retriever.get_stats()
    except Exception as exc:
        # 索引暂时不可用时，仍允许用户浏览和维护源文件。
        stats = {
            "entries": 0,
            "sources": len(files),
            "mode": "degraded",
            "vector": {},
            "errors": [f"索引状态读取失败：{exc}"],
        }
    return jsonify({"files": files, "index": stats})


@bp.post("/knowledge/upload")
@token_required
def upload_knowledge():
    """上传知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        count = service.upload(request.files.getlist("files"))
        return jsonify(
            {
                "message": f"成功上传 {count} 个知识文件",
                "count": count,
                "index": service.retriever.get_stats(),
            }
        )
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"知识文件上传失败：{exc}"}), 500


@bp.post("/knowledge/articles/preview")
@token_required
def preview_knowledge_article():
    """校验结构化知识并生成规范 Markdown。"""
    service = current_app.extensions["services"].knowledge
    try:
        # 预览和保存共用同一套校验与渲染逻辑，预览期间不写文件、不重建索引。
        article, filename, markdown = service.render_article(request.get_json(silent=True) or {})
        return jsonify({"filename": filename, "article": article, "markdown": markdown})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@bp.post("/knowledge/articles")
@token_required
def create_knowledge_article():
    """创建结构化知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        result = service.save_article(request.get_json(silent=True) or {})
        return jsonify({"message": "知识条目已保存", **result}), 201
    except (ValueError, FileNotFoundError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"知识条目保存失败：{exc}"}), 500


@bp.get("/knowledge/articles/<path:filename>")
@token_required
def get_knowledge_article(filename):
    """读取由知识表单生成的文档。"""
    service = current_app.extensions["services"].knowledge
    try:
        return jsonify(service.read_article(filename))
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400


@bp.put("/knowledge/articles/<path:filename>")
@token_required
def update_knowledge_article(filename):
    """更新结构化知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        # 编辑标题可能改变生成的文件名。URL 中的原文件名用于定位旧条目并检查是否允许覆盖。
        result = service.save_article(request.get_json(silent=True) or {}, filename)
        return jsonify({"message": "知识条目已更新", **result})
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"知识条目更新失败：{exc}"}), 500


@bp.post("/knowledge/delete")
@token_required
def delete_knowledge():
    """删除知识文件并重建索引。"""
    service = current_app.extensions["services"].knowledge
    names = (request.get_json(silent=True) or {}).get("names", [])
    if not isinstance(names, list) or not names:
        return jsonify({"error": "请选择至少一个知识文件"}), 400
    try:
        count = service.delete(names)
        return jsonify(
            {
                "message": f"已删除 {count} 个知识文件",
                "count": count,
                "index": service.retriever.get_stats(),
            }
        )
    except Exception as exc:
        return jsonify({"error": f"知识文件删除失败：{exc}"}), 500


@bp.post("/knowledge/rebuild")
@token_required
def rebuild_knowledge():
    """手动重建知识索引。"""
    service = current_app.extensions["services"].knowledge
    try:
        result = service.rebuild()
        stats = service.retriever.get_stats()
        # 重建完成后仍可能有个别文件解析失败，连同当前索引统计一起返回，方便定位。
        if result.errors:
            return jsonify(
                {"error": "索引重建存在错误：" + "；".join(result.errors), "index": stats}
            ), 400
        return jsonify({"message": "知识索引重建完成", "index": stats})
    except Exception as exc:
        return jsonify({"error": f"索引重建失败：{exc}"}), 500
