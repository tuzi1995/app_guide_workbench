"""Flask 入口：全部 HTTP 路由。

约定：
- 所有 JSON 响应带 success 布尔字段；失败时 message 是面向零基础用户的中文说明。
- 参数问题 400、资源不存在 404、知识库拒绝 502。
"""
from __future__ import annotations

import io
import os
import hashlib
import re
import shutil
import threading
import traceback
from pathlib import Path

from flask import Flask, g, jsonify, request, send_from_directory
from flask_cors import CORS

import config
import graph as graph_mod
import imaging
import render as render_mod
import storage
from kb_client import HubError, get_client
from modeling import (
    client_path,
    configured_models,
    mark_models_stale,
    normalize_model_ids,
    output_state,
    path_model,
)

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}}, expose_headers=["*"])
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 单个上传上限 32MB

# 原子写文件只能防止文件损坏；整个「读→改→写」也必须串行，避免同时编辑丢数据。
_graph_lock = threading.RLock()


@app.before_request
def lock_graph_request():
    pid = project_id()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", pid):
        return fail("画布 ID 无效")
    if (request.path == "/api/graph" or request.path.startswith(
            ("/api/graph/", "/api/nodes", "/api/edges", "/api/paths"))
            or (request.method == "DELETE" and request.path.startswith("/api/media/"))):
        _graph_lock.acquire()
        g.graph_locked = True


@app.teardown_request
def unlock_graph_request(_error):
    if g.pop("graph_locked", False):
        _graph_lock.release()


def ok(data=None, message: str = ""):
    payload = {"success": True}
    if message:
        payload["message"] = message
    if data is not None:
        payload["data"] = data
    return jsonify(payload)


def fail(message: str, status: int = 400, **extra):
    payload = {"success": False, "message": message}
    payload.update(extra)
    return jsonify(payload), status


def project_id() -> str:
    """从查询参数拿项目 ID，默认 app_guide。"""
    pid = (request.args.get("project_id") or "").strip()
    return pid or config.DEFAULT_PROJECT_ID


def _mark_path_outputs_stale(path: dict) -> None:
    """Shared path edits affect the default and every configured model."""
    path["stale"] = True
    states = path.get("model_states") or {}
    if isinstance(states, dict):
        for state in states.values():
            if isinstance(state, dict):
                state["stale"] = True


# ================================================================ 健康检查

@app.get("/api/health")
def api_health():
    if config.STRICT:
        storage.load_graph()
    return ok({
        "version": "1.0.0",
        **({"one_binding": hashlib.sha256((os.environ['ONE_CODE_COMMIT'] + '|' + str(storage.flow_path().resolve())).encode()).hexdigest()}
           if os.getenv('ONE_STRICT_DATA') == '1' else {}),
        "hub_url": config.HUB_URL,
        "public_base_url": config.PUBLIC_BASE_URL,
        "backend_time": storage.now_iso(),
        "diff_ratio_threshold": config.DIFF_RATIO_THRESHOLD,
    })


# ================================================================ 图文档

@app.get("/api/graph")
def api_get_graph():
    graph = storage.load_graph(project_id())
    graph["paths"] = [client_path(path) for path in graph.get("paths", [])]
    return ok(graph)


@app.patch("/api/graph/history")
def api_patch_graph_history():
    """原子应用一组画布编辑，供撤销/重做使用，同时保留路径发布元数据。"""
    payload = request.get_json(silent=True) or {}
    graph = storage.load_graph(project_id())
    nodes = {item.get("id"): item for item in graph.get("nodes", [])}
    edges = {item.get("id"): item for item in graph.get("edges", [])}
    paths = {item.get("id"): item for item in graph.get("paths", [])}
    targets = {"nodes": nodes, "edges": edges, "paths": paths}
    replacements = {}
    for kind, edits in payload.items():
        if kind not in targets or not isinstance(edits, list):
            return fail("历史记录格式无效")
        items = list(targets[kind].values())
        for edit in edits:
            if not isinstance(edit, dict) or not edit.get("id"):
                return fail("历史记录包含无效项目")
            item_id = edit["id"]
            current = targets[kind].get(item_id)
            expected = edit.get("from")
            replacement = edit.get("to")
            if kind == "paths":
                current = dict(current) if current else None
                expected = dict(expected) if expected else None
            if current != expected:
                return fail("画布已被其他操作修改，撤销已取消，请刷新后重试", 409)
            if replacement is not None and replacement.get("id") != item_id:
                return fail("历史记录项目 ID 不匹配")
            items = [item for item in items if item.get("id") != item_id]
            if replacement is not None:
                if kind == "paths" and item_id in targets[kind]:
                    replacement = {**targets[kind][item_id], **replacement}
                items.insert(max(0, min(int(edit.get("index", len(items))), len(items))), replacement)
        replacements[kind] = items
    candidate = {**graph, **replacements}
    changed_content_nodes = set()
    for edit in payload.get("nodes", []):
        before, after = edit.get("from") or {}, edit.get("to") or {}
        if any(before.get(field) != after.get(field) for field in ("title", "action", "screenshot", "variants")):
            changed_content_nodes.add(edit["id"])
    changed_path_ids = set()
    for edit in payload.get("paths", []):
        before, after = edit.get("from") or {}, edit.get("to") or {}
        if (before.get("node_ids") != after.get("node_ids")
                or before.get("annotations") != after.get("annotations")
                or before.get("model_states") != after.get("model_states")):
            changed_path_ids.add(edit["id"])
    for path in candidate.get("paths", []):
        if path.get("id") in changed_path_ids or changed_content_nodes.intersection(path.get("node_ids") or []):
            _mark_path_outputs_stale(path)
    problems = graph_mod.validate_graph(candidate)
    if problems:
        return fail("撤销将造成不完整路径，操作已取消，请检查路径后重试", 409)
    storage.save_graph(candidate, project_id())
    items = [render_mod.path_state(candidate, path) for path in candidate.get("paths", [])]
    return ok({"graph": {**candidate, "paths": items}, "paths": items}, "画布操作已恢复")


@app.put("/api/graph")
def api_put_graph():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return fail("请求体必须是 JSON 对象")
    graph = storage.load_graph(project_id())
    for key in ("title", "nodes", "edges", "paths"):
        if key in payload:
            graph[key] = payload[key]
    problems = graph_mod.validate_graph(graph)
    storage.save_graph(graph, project_id())
    result = {"saved_at": graph["updated_at"]}
    if problems:
        result["warnings"] = problems
        result["warning_text"] = "画布已保存，但有路径的连线不完整：" + "；".join(
            f"{pid} → {'；'.join(items)}" for pid, items in problems.items()
        )
    return ok(result, "画布已保存")


# ================================================================ 节点

def _find_node(graph: dict, node_id: str):
    for node in graph.get("nodes", []):
        if node.get("id") == node_id:
            return node
    return None


@app.post("/api/nodes")
def api_create_node():
    payload = request.get_json(silent=True) or {}
    graph = storage.load_graph(project_id())
    node_id = (payload.get("id") or "").strip() or graph_mod.next_id(
        (n.get("id") for n in graph["nodes"]), "n")
    if _find_node(graph, node_id):
        return fail(f"节点 ID {node_id} 已存在", 400)
    # 没指定坐标时自动错开摆放，避免新节点全叠在一起看不见
    if payload.get("x") is None or payload.get("y") is None:
        pos_x, pos_y = _auto_position(graph)
    else:
        pos_x = int(payload.get("x") or 120)
        pos_y = int(payload.get("y") or 120)
    node = {
        "id": node_id,
        "title": payload.get("title") or "新节点",
        "action": payload.get("action") or "",
        "description": payload.get("description") or "",
        "screenshot": payload.get("screenshot") or "",
        "screenshot_prev": "",
        "screenshot_version": 1,
        "changed": False,
        "diff_ratio": 0.0,
        "x": pos_x,
        "y": pos_y,
    }
    graph["nodes"].append(node)
    storage.save_graph(graph, project_id())
    return ok(node, "节点已创建")


def _auto_position(graph: dict) -> tuple[int, int]:
    """按网格自动排布新节点的位置。"""
    cols = 4
    step_x, step_y = 300, 420
    index = len(graph.get("nodes") or [])
    return 120 + (index % cols) * step_x, 120 + (index // cols) * step_y


@app.patch("/api/nodes/<node_id>")
def api_update_node(node_id: str):
    payload = request.get_json(silent=True) or {}
    graph = storage.load_graph(project_id())
    node = _find_node(graph, node_id)
    if not node:
        return fail(f"找不到节点 {node_id}", 404)
    if "screenshot" in payload and payload["screenshot"] != node.get("screenshot"):
        filename = payload["screenshot"]
        try:
            image = storage.media_path(filename).read_bytes() if filename else b""
        except (ValueError, OSError):
            return fail("选中的截图不存在，请刷新素材池后重试", 400)
        _replace_screenshot(graph, node, filename, image)
        screenshot_changed = True
    else:
        screenshot_changed = False
    # 这些字段会写进长图和文字步骤文档，改了之后要重新生成
    doc_fields = ("title", "action", "screenshot")
    doc_changed = screenshot_changed
    for key in ("title", "action", "description", "screenshot", "x", "y"):
        if key in payload:
            if key in doc_fields and node.get(key) != payload[key]:
                doc_changed = True
            node[key] = payload[key]

    affected = []
    if doc_changed:
        # 文字/截图变了 → 沿连线找出用到这个节点的路径，重新生成长图与文档
        for path in render_mod.affected_paths(graph, node_id):
            _mark_path_outputs_stale(path)
            entry = {"id": path.get("id"), "title": path.get("title"),
                     "model": path_model(path), "rendered": False, "message": ""}
            try:
                result = render_mod.render_path(graph, path)
                entry.update({
                    "rendered": True,
                    "version": result["version"],
                    "long_image_url": result["long_image_url"],
                    "message": "已自动重新生成拼接长图和文字步骤文档",
                })
            except render_mod.RenderError as exc:
                _mark_path_outputs_stale(path)
                entry["message"] = str(exc)
            affected.append(entry)

    storage.save_graph(graph, project_id())
    return ok({**node, "affected_paths": affected}, "节点已更新")


@app.post("/api/nodes/<node_id>/change-ack")
def api_acknowledge_node_change(node_id: str):
    """确认已知悉改版：只清除提醒，不撤销截图、历史版本或路径内容。"""
    graph = storage.load_graph(project_id())
    node = _find_node(graph, node_id)
    if not node:
        return fail(f"找不到节点 {node_id}", 404)

    had_marker = bool(node.get("changed")) or bool(node.get("diff_ratio"))
    node["changed"] = False
    node["diff_ratio"] = 0.0
    if had_marker:
        storage.save_graph(graph, project_id())
    message = "已确认知悉，改版标记已清除" if had_marker else "当前没有待确认的改版标记"
    return ok(node, message)


def _build_variant(node: dict, payload: dict, existing: dict | None = None) -> tuple[dict, bool]:
    """Validate one variant without mutating the stored node on failure."""
    variant = dict(existing or {})
    models = normalize_model_ids(payload.get("model_ids", variant.get("model_ids")))
    for other in node.get("variants") or []:
        if existing and other.get("id") == existing.get("id"):
            continue
        overlap = sorted(set(models).intersection(other.get("model_ids") or []))
        if overlap:
            raise ValueError(f"型号 {', '.join(overlap)} 已属于另一组差异，请先调整原配置")
    variant["model_ids"] = models
    for field in ("action", "description"):
        if field not in payload:
            continue
        value = payload[field]
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{field} 必须是文字或 null")
        variant[field] = value

    screenshot_changed = False
    if "screenshot" in payload:
        filename = payload["screenshot"]
        if filename is not None and not isinstance(filename, str):
            raise ValueError("screenshot 必须是素材文件名或 null")
        previous = variant.get("screenshot") or ""
        if filename is None or filename == "":
            screenshot_changed = bool(previous)
            variant["screenshot"] = None
            for field in ("screenshot_prev", "screenshot_version", "changed", "diff_ratio"):
                variant.pop(field, None)
        elif filename != previous:
            try:
                image = storage.media_path(filename).read_bytes()
            except (ValueError, OSError) as exc:
                raise ValueError("选中的型号截图不存在，请刷新素材池后重试") from exc
            old_bytes = b""
            if previous:
                try:
                    old_bytes = storage.media_path(previous).read_bytes()
                except (ValueError, OSError):
                    old_bytes = b""
            ratio = imaging.diff_ratio(old_bytes, image) if old_bytes else None
            variant["screenshot"] = filename
            variant["screenshot_prev"] = previous
            variant["screenshot_version"] = int(variant.get("screenshot_version") or 1) + 1
            variant["changed"] = imaging.is_changed(ratio) if ratio is not None else False
            variant["diff_ratio"] = round(ratio, 4) if ratio is not None else 0.0
            screenshot_changed = True
    return variant, screenshot_changed


def _sync_variant_paths(graph: dict, node: dict, old_models: set[str], new_models: set[str],
                        screenshot_changed: bool) -> list[dict]:
    """Refresh active matching outputs and invalidate configured background models."""
    affected = []
    touched_models = set(old_models) | set(new_models)
    for path in render_mod.affected_paths(graph, node["id"]):
        current = path_model(path)
        state = output_state(path, create=bool(current and current in touched_models))
        mark_models_stale(path, touched_models, node["id"] if screenshot_changed else "")
        if current in touched_models:
            state["stale"] = True
            if screenshot_changed:
                annotations = state.setdefault("annotations", {})
                annotations.pop(node["id"], None)
                invalid = state.setdefault("annotation_invalidated_nodes", [])
                if node["id"] not in invalid:
                    invalid.append(node["id"])
        entry = {"id": path.get("id"), "title": path.get("title"), "model": current,
                 "rendered": False, "stale": state.get("stale", True),
                 "long_image_url": state.get("long_image_url", ""), "message": ""}
        # Do not surprise-create a first render. Existing output for the active
        # matching model can be refreshed immediately; other models become stale.
        if current in new_models and int(state.get("render_version") or 0) > 0:
            try:
                result = render_mod.render_path(graph, path, changed_step=_changed_step_index(path, node["id"]))
                entry.update({"rendered": True, "stale": False,
                              "long_image_url": result["long_image_url"],
                              "version": result["version"],
                              "message": "已按当前型号重新生成"})
            except render_mod.RenderError as exc:
                entry["message"] = str(exc)
        elif current in touched_models:
            entry["message"] = "内容已变化，请重新生成当前型号"
        affected.append(entry)
    return affected


@app.post("/api/nodes/<node_id>/variants")
def api_create_node_variant(node_id: str):
    graph = storage.load_graph(project_id())
    node = _find_node(graph, node_id)
    if not node:
        return fail(f"找不到节点 {node_id}", 404)
    try:
        variant, screenshot_changed = _build_variant(node, request.get_json(silent=True) or {})
    except ValueError as exc:
        return fail(str(exc), 400)
    variant["id"] = graph_mod.next_id((v.get("id") for v in node.get("variants") or []), "v")
    node.setdefault("variants", []).append(variant)
    affected = _sync_variant_paths(graph, node, set(), set(variant["model_ids"]), screenshot_changed)
    storage.save_graph(graph, project_id())
    return ok({"node": node, "variant": variant, "affected_paths": affected}, "型号差异已创建")


@app.patch("/api/nodes/<node_id>/variants/<variant_id>")
def api_update_node_variant(node_id: str, variant_id: str):
    graph = storage.load_graph(project_id())
    node = _find_node(graph, node_id)
    if not node:
        return fail(f"找不到节点 {node_id}", 404)
    existing = next((v for v in node.get("variants") or [] if v.get("id") == variant_id), None)
    if not existing:
        return fail("这组型号差异已不存在，请刷新后重试", 404)
    try:
        variant, screenshot_changed = _build_variant(node, request.get_json(silent=True) or {}, existing)
    except ValueError as exc:
        return fail(str(exc), 400)
    old_models = set(existing.get("model_ids") or [])
    node["variants"] = [variant if v.get("id") == variant_id else v for v in node.get("variants") or []]
    affected = _sync_variant_paths(graph, node, old_models, set(variant["model_ids"]), screenshot_changed)
    storage.save_graph(graph, project_id())
    return ok({"node": node, "variant": variant, "affected_paths": affected}, "型号差异已更新")


@app.delete("/api/nodes/<node_id>/variants/<variant_id>")
def api_delete_node_variant(node_id: str, variant_id: str):
    graph = storage.load_graph(project_id())
    node = _find_node(graph, node_id)
    if not node:
        return fail(f"找不到节点 {node_id}", 404)
    existing = next((v for v in node.get("variants") or [] if v.get("id") == variant_id), None)
    if not existing:
        return fail("这组型号差异已不存在，请刷新后重试", 404)
    node["variants"] = [v for v in node.get("variants") or [] if v.get("id") != variant_id]
    affected = _sync_variant_paths(graph, node, set(existing.get("model_ids") or []), set(), True)
    storage.save_graph(graph, project_id())
    return ok({"node": node, "affected_paths": affected}, "型号差异已删除")


@app.patch("/api/nodes/positions")
def api_update_node_positions():
    """一次提交多节点位置，避免自动布局产生多个撤销步骤。"""
    payload = request.get_json(silent=True) or {}
    updates = payload.get("nodes")
    if not isinstance(updates, list):
        return fail("节点位置格式无效")
    graph = storage.load_graph(project_id())
    nodes = {node.get("id"): node for node in graph.get("nodes", [])}
    if any(nodes.get((item or {}).get("id")) is None for item in updates):
        return fail("节点已不存在，请刷新画布后重试", 404)
    changed = False
    for item in updates:
        node = nodes[item["id"]]
        for key in ("x", "y"):
            if key in item:
                value = int(item[key])
                changed = changed or node.get(key) != value
                node[key] = value
    if changed:
        storage.save_graph(graph, project_id())
    return ok({"nodes": updates}, "节点位置已更新")


@app.delete("/api/nodes/<node_id>")
def api_delete_node(node_id: str):
    graph = storage.load_graph(project_id())
    if not _find_node(graph, node_id):
        return fail(f"找不到节点 {node_id}", 404)
    graph["nodes"] = [n for n in graph["nodes"] if n.get("id") != node_id]
    # 连带删掉它身上的连线，并从路径里摘除
    graph["edges"] = [e for e in graph["edges"]
                      if e.get("source") != node_id and e.get("target") != node_id]
    for path in graph.get("paths", []):
        if node_id in (path.get("node_ids") or []):
            path["node_ids"] = [n for n in path["node_ids"] if n != node_id]
            path["stale"] = True
    storage.save_graph(graph, project_id())
    return ok({"id": node_id}, "节点已删除")


# ================================================================ 连线

@app.post("/api/edges")
def api_create_edge():
    payload = request.get_json(silent=True) or {}
    graph = storage.load_graph(project_id())
    source = (payload.get("source") or "").strip()
    target = (payload.get("target") or "").strip()
    if not source or not target:
        return fail("连线必须要有起点和终点", 400)
    if source == target:
        return fail("连线不能指向自己", 400)
    if not _find_node(graph, source):
        return fail(f"起点节点 {source} 不存在", 404)
    if not _find_node(graph, target):
        return fail(f"终点节点 {target} 不存在", 404)
    if any(e.get("source") == source and e.get("target") == target for e in graph["edges"]):
        return fail("这两个节点之间已经有连线了", 400)
    edge_id = (payload.get("id") or "").strip() or graph_mod.next_id(
        (e.get("id") for e in graph["edges"]), "e")
    edge = {"id": edge_id, "source": source, "target": target, "label": payload.get("label") or ""}
    graph["edges"].append(edge)
    storage.save_graph(graph, project_id())
    return ok(edge, "连线已创建")


@app.delete("/api/edges/<edge_id>")
def api_delete_edge(edge_id: str):
    graph = storage.load_graph(project_id())
    before = len(graph["edges"])
    graph["edges"] = [e for e in graph["edges"] if e.get("id") != edge_id]
    if len(graph["edges"]) == before:
        return fail(f"找不到连线 {edge_id}", 404)
    storage.save_graph(graph, project_id())
    return ok({"id": edge_id}, "连线已删除")


# ================================================================ 路径

def _find_path(graph: dict, path_id: str):
    for path in graph.get("paths", []):
        if path.get("id") == path_id:
            return path
    return None


@app.get("/api/paths")
def api_list_paths():
    graph = storage.load_graph(project_id())
    items = [render_mod.path_state(graph, p) for p in graph.get("paths", [])]
    return ok(items)


@app.post("/api/paths")
def api_create_path():
    payload = request.get_json(silent=True) or {}
    graph = storage.load_graph(project_id())
    path_id = (payload.get("id") or "").strip() or graph_mod.next_id(
        (p.get("id") for p in graph["paths"]), "p")
    if _find_path(graph, path_id):
        return fail(f"路径 ID {path_id} 已存在", 400)
    path = {
        "id": path_id,
        "title": payload.get("title") or "新路径",
        "description": payload.get("description") or "",
        "node_ids": list(payload.get("node_ids") or []),
        "question": payload.get("question") or "",
        "product_category_name": payload.get("product_category_name") or "",
        "product_name": payload.get("product_name") or "",
        "kb_wiki_id": payload.get("kb_wiki_id") or ("" if payload.get("product_name") else path_id),
        # 路径专属标注：{node_id: [{type:'rect'|'arrow'|'text', ...}]}
        # 标注只存配置，不修改原始截图；截图替换时会按节点清空。
        "annotations": payload.get("annotations") if isinstance(payload.get("annotations"), dict) else {},
        "annotation_invalidated_nodes": [],
        "annotations_stale": False,
        "stale": True,
        "render_version": 0,
    }
    graph["paths"].append(path)
    storage.save_graph(graph, project_id())
    return ok(render_mod.path_state(graph, path), "路径已创建")


@app.patch("/api/paths/<path_id>")
def api_update_path(path_id: str):
    payload = request.get_json(silent=True) or {}
    graph = storage.load_graph(project_id())
    path = _find_path(graph, path_id)
    if not path:
        return fail(f"找不到路径 {path_id}", 404)
    shared_doc_changed = any(key in payload and payload[key] != path.get(key)
                             for key in ("title", "description", "node_ids"))
    before_output = output_state(path)
    annotations_changed = ("annotations" in payload
                           and payload["annotations"] != before_output.get("annotations"))
    for key in ("title", "description", "node_ids", "question",
                "product_category_name", "product_name"):
        if key in payload:
            path[key] = payload[key]
    # KB binding and annotations belong to the newly selected model, while
    # title/steps/product metadata remain shared by the whole path.
    state_keys = ("kb_wiki_id", "annotations", "annotation_invalidated_nodes")
    state = output_state(path, create=any(key in payload for key in state_keys))
    for key in state_keys:
        if key in payload:
            state[key] = payload[key]
    if shared_doc_changed:
        _mark_path_outputs_stale(path)
    if annotations_changed:
        state["stale"] = True
    if "annotation_invalidated_nodes" in payload:
        state["annotations_stale"] = bool(state["annotation_invalidated_nodes"])
    storage.save_graph(graph, project_id())
    return ok(render_mod.path_state(graph, path), "路径已更新")


@app.post("/api/paths/<path_id>/steps")
def api_add_path_step(path_id: str):
    """给路径追加步骤，并按需建立连接线，作为一个可撤销的原子操作。"""
    payload = request.get_json(silent=True) or {}
    node_id = payload.get("node_id")
    graph = storage.load_graph(project_id())
    path = _find_path(graph, path_id)
    if not path:
        return fail(f"找不到路径 {path_id}", 404)
    if not _find_node(graph, node_id):
        return fail("选中的步骤已不存在，请刷新画布后重试", 404)
    node_ids = list(path.get("node_ids") or [])
    if node_id in node_ids:
        return fail("该步骤已在路径中", 400)
    created_edge = None
    previous = node_ids[-1] if node_ids else None
    if previous and not any(edge.get("source") == previous and edge.get("target") == node_id
                            for edge in graph.get("edges", [])):
        created_edge = {
            "id": graph_mod.next_id((edge.get("id") for edge in graph["edges"]), "e"),
            "source": previous, "target": node_id, "label": "",
        }
        graph["edges"].append(created_edge)
    path["node_ids"] = [*node_ids, node_id]
    _mark_path_outputs_stale(path)
    storage.save_graph(graph, project_id())
    return ok({"path": render_mod.path_state(graph, path), "created_edge": created_edge},
              "路径步骤已添加")


@app.delete("/api/paths/<path_id>")
def api_delete_path(path_id: str):
    graph = storage.load_graph(project_id())
    if not _find_path(graph, path_id):
        return fail(f"找不到路径 {path_id}", 404)
    graph["paths"] = [p for p in graph["paths"] if p.get("id") != path_id]
    storage.save_graph(graph, project_id())
    return ok({"id": path_id}, "路径已删除")


@app.post("/api/paths/derive")
def api_derive_paths():
    """从一个节点自动推导到另一个节点的所有路径（沿连线方向 BFS）。"""
    payload = request.get_json(silent=True) or {}
    source = (payload.get("source") or "").strip()
    target = (payload.get("target") or "").strip()
    if not source or not target:
        return fail("必须提供起点节点和终点节点", 400)
    graph = storage.load_graph(project_id())
    chains = graph_mod.derive_paths(graph, source, target)
    return ok([{"node_ids": c, "step_count": len(c)} for c in chains])


# ================================================================ 截图上传（局部改版核心）

def _allowed_upload(filename: str) -> bool:
    ext = Path(filename or "").suffix.lower()
    return ext in config.ALLOWED_UPLOAD_EXT


def _replace_screenshot(graph: dict, node: dict, filename: str, png_bytes: bytes) -> dict:
    """两种换图入口共用版本记录、改版检测与标注失效规则。"""
    node_id = node["id"]
    # 旧图做像素差对比
    old_filename = node.get("screenshot") or ""
    old_ratio = None
    old_bytes = b""
    if old_filename:
        try:
            old_path = storage.media_path(old_filename)
            if old_path.exists():
                old_bytes = old_path.read_bytes()
        except ValueError:
            old_bytes = b""
    if old_bytes:
        old_ratio = imaging.diff_ratio(old_bytes, png_bytes)
        changed = imaging.is_changed(old_ratio)
    else:
        changed = False   # 首次上传不算改版

    node["screenshot"] = filename
    node["screenshot_prev"] = old_filename
    node["screenshot_version"] = int(node.get("screenshot_version") or 1) + 1
    # 原图替换后，旧标注不再可信：只清除该节点的路径专属标注，保留同一路径其它节点的标注。
    cleared_annotation_paths = []
    for related_path in graph.get("paths", []):
        if node_id not in (related_path.get("node_ids") or []):
            continue
        # Default output and every configured model have independent annotations.
        records = [related_path]
        states = related_path.get("model_states") or {}
        if isinstance(states, dict):
            records.extend(state for state in states.values() if isinstance(state, dict))
        if path_model(related_path):
            current = output_state(related_path, create=True)
            if all(current is not record for record in records):
                records.append(current)
        had_annotations = False
        for state in records:
            annotations = state.get("annotations")
            if not isinstance(annotations, dict):
                annotations = {}
            had_annotations = bool(annotations.pop(node_id, None)) or had_annotations
            invalidated = state.get("annotation_invalidated_nodes")
            if not isinstance(invalidated, list):
                invalidated = []
            if node_id not in invalidated:
                invalidated.append(node_id)
            state["annotations"] = annotations
            state["annotation_invalidated_nodes"] = invalidated
            state["annotations_stale"] = True
            state["stale"] = True
        if had_annotations:
            cleared_annotation_paths.append(related_path.get("id"))
    node["changed"] = changed
    node["diff_ratio"] = round(old_ratio, 4) if old_ratio is not None else 0.0

    return {"changed": changed, "cleared_annotation_paths": cleared_annotation_paths}


@app.post("/api/nodes/<node_id>/screenshot")
def api_upload_screenshot(node_id: str):
    """替换某个节点的截图 —— 需求里「局部改版」的入口。

    关键行为：只动这一个节点；其它节点的图片文件既不复制也不改名。
    随后沿连线找出受影响路径，自动重渲染长图与文字步骤文档。
    """
    graph = storage.load_graph(project_id())
    node = _find_node(graph, node_id)
    if not node:
        return fail(f"找不到节点 {node_id}", 404)

    file = request.files.get("file")
    if file is None or not file.filename:
        return fail("没有收到图片文件", 400)
    if not _allowed_upload(file.filename):
        return fail(f"不支持的图片格式（{Path(file.filename).suffix}），"
                    f"请上传 {', '.join(sorted(config.ALLOWED_UPLOAD_EXT))} 格式", 400)

    raw = file.read()
    if not raw:
        return fail("上传的图片是空的", 400)
    try:
        png_bytes = imaging.decode_to_png(raw)
    except Exception as exc:
        return fail(f"图片无法解析，请换一张：{exc}", 400)

    media = storage.save_media(png_bytes, ".png")
    replacement = _replace_screenshot(graph, node, media["filename"], png_bytes)
    changed = replacement["changed"]
    cleared_annotation_paths = replacement["cleared_annotation_paths"]

    # 沿连线找受影响路径，自动重渲染
    affected = []
    for path in render_mod.affected_paths(graph, node_id):
        state = output_state(path, create=True)
        entry = {"id": path.get("id"), "title": path.get("title"), "model": path_model(path),
                 "stale": True, "rendered": False,
                 "long_image_url": state.get("long_image_url", ""), "message": "",
                 "annotations_stale": state.get("annotations_stale", False)}
        try:
            result = render_mod.render_path(graph, path, changed_step=_changed_step_index(path, node_id))
            entry.update({
                "stale": False,
                "rendered": True,
                "long_image_url": result["long_image_url"],
                "version": result["version"],
                "message": "已自动重新生成拼接长图和文字步骤文档",
            })
        except render_mod.RenderError as exc:
            entry["message"] = str(exc)
        affected.append(entry)

    storage.save_graph(graph, project_id())

    return ok({
        "filename": media["filename"],
        "url": media["url"],
        "abs_url": storage.media_abs_url(media["url"]),
        "changed": changed,
        "diff_ratio": node["diff_ratio"],
        "version": node["screenshot_version"],
        "node": node,
        "affected_paths": affected,
        "cleared_annotation_paths": cleared_annotation_paths,
    }, ("检测到页面改版，已自动更新相关路径" if changed else "截图已替换"))


def _changed_step_index(path: dict, node_id: str) -> int | None:
    node_ids = path.get("node_ids") or []
    if node_id in node_ids:
        return node_ids.index(node_id) + 1
    return None


@app.post("/api/media")
def api_upload_media():
    """上传截图到素材库（不绑定节点）。"""
    file = request.files.get("file")
    if file is None or not file.filename:
        return fail("没有收到图片文件", 400)
    if not _allowed_upload(file.filename):
        return fail(f"不支持的图片格式（{Path(file.filename).suffix}）", 400)
    raw = file.read()
    try:
        png_bytes = imaging.decode_to_png(raw)
    except Exception as exc:
        return fail(f"图片无法解析，请换一张：{exc}", 400)
    media = storage.save_media(png_bytes, ".png")
    media["abs_url"] = storage.media_abs_url(media["url"])
    return ok(media, "截图已上传")


@app.get("/api/media")
def api_list_media():
    items = storage.list_media()
    references = {}
    for flow_file in config.FLOW_DIR.glob("*.json"):
        try:
            graph = storage.read_json(flow_file)
        except (OSError, ValueError):
            continue
        project = graph.get("title") or flow_file.stem
        for node in graph.get("nodes", []):
            records = [(node, node.get("title") or node.get("id"))]
            for variant in node.get("variants") or []:
                models = "、".join(variant.get("model_ids") or [])
                records.append((variant, f"{node.get('title') or node.get('id')} · {models}"))
            for record, label in records:
                for field, kind in (("screenshot", "current"), ("screenshot_prev", "previous")):
                    filename = record.get(field)
                    if filename:
                        references.setdefault(filename, {"current": [], "previous": []})[kind].append({
                            "project": project, "node": label,
                        })
    for item in items:
        usage = references.get(item["filename"], {"current": [], "previous": []})
        item["reference_count"] = len(usage["current"])
        item["previous_reference_count"] = len(usage["previous"])
        item["references"] = usage["current"][:4]
    return ok(items)


@app.delete("/api/media/<path:filename>")
def api_delete_media(filename: str):
    # 素材库由所有项目共用，不能只检查当前画布。
    for flow_file in config.FLOW_DIR.glob("*.json"):
        graph = storage.read_json(flow_file)
        for node in graph.get("nodes", []):
            records = [node, *(node.get("variants") or [])]
            if any(filename in (record.get("screenshot"), record.get("screenshot_prev"))
                   for record in records):
                return fail(f"图片仍被「{graph.get('title') or flow_file.stem}」中的节点"
                            f"「{node.get('title') or node.get('id')}」或其型号差异引用，请先替换或移除引用", 409)
    if not storage.delete_media(filename):
        return fail(f"找不到图片 {filename}", 404)
    return ok({"filename": filename}, "图片已删除")


# ================================================================ 渲染 / 导出 / 推送

@app.post("/api/paths/<path_id>/render")
def api_render_path(path_id: str):
    graph = storage.load_graph(project_id())
    path = _find_path(graph, path_id)
    if not path:
        return fail(f"找不到路径 {path_id}", 404)
    try:
        result = render_mod.render_path(graph, path)
    except render_mod.RenderError as exc:
        return fail(str(exc), 400)
    storage.save_graph(graph, project_id())
    return ok({
        "long_image_url": result["long_image_url"],
        "long_image_abs_url": result["long_image_abs_url"],
        "long_image_path": result["long_image_path"],
        "markdown": result["markdown"],
        "steps": result["steps"],
        "version": result["version"],
    }, "长图与步骤文档已生成")

@app.get("/api/paths/<path_id>/export")
def api_export_path(path_id: str):
    """读取上次生成的长图与 Markdown，查看操作不生成新版本。"""
    graph = storage.load_graph(project_id())
    path = _find_path(graph, path_id)
    if not path:
        return fail(f"找不到路径 {path_id}", 404)
    try:
        result = render_mod.read_export(graph, path)
    except render_mod.RenderError as exc:
        return fail(str(exc), 404)
    return ok({
        "markdown": result["markdown"],
        "long_image_url": result["long_image_url"],
        "long_image_abs_url": result["long_image_abs_url"],
        "steps": result["steps"],
        "version": result["version"],
    })


@app.post("/api/paths/<path_id>/publish")
def api_publish_path(path_id: str):
    """重渲染 + 推送到 KnowBase Hub。"""
    graph = storage.load_graph(project_id())
    path = _find_path(graph, path_id)
    if not path:
        return fail(f"找不到路径 {path_id}", 404)
    try:
        render_result = render_mod.render_path(graph, path)
        result = render_mod.publish_path(graph, path, render_result)
    except render_mod.RenderError as exc:
        storage.save_graph(graph, project_id())
        return fail(str(exc), 400)
    except HubError as exc:
        storage.save_graph(graph, project_id())
        return fail(exc.message, 502, hub_status=exc.status)
    storage.save_graph(graph, project_id())
    return ok(result, result.get("message") or "已推送到知识库")


# ================================================================ 知识库相关

@app.get("/api/hub/status")
def api_hub_status():
    try:
        data = get_client().status()
    except HubError as exc:
        return fail(exc.message, 502)
    return ok(data)


@app.get("/api/hub/item/<question_wiki_id>")
def api_hub_item(question_wiki_id: str):
    """回查知识库里的一条，确认推送是否真的落库了。"""
    try:
        data = get_client().get_item(question_wiki_id)
    except HubError as exc:
        return fail(exc.message, 502)
    if not data:
        return fail(f"知识库里没有找到条目 {question_wiki_id}", 404)
    return ok(data)


@app.post("/api/hub/login")
def api_hub_login():
    payload = request.get_json(silent=True) or {}
    client = get_client()
    if payload.get("username"):
        client.username = payload["username"]
    if payload.get("password"):
        client.password = payload["password"]
    try:
        client.login()
    except HubError as exc:
        return fail(exc.message, 502)
    return ok({"username": client.username}, "已登录知识库")


@app.get("/api/models")
def api_models():
    """型号库，给前端「产品型号」下拉框用。取不到时返回空字典而不是报错。"""
    try:
        catalog = get_client().product_catalog()
    except HubError:
        catalog = {}
    return ok(catalog)


# ================================================================ 静态媒体服务

@app.get("/media/<path:filename>")
def serve_media(filename: str):
    """提供截图与导出的长图。

    知识库里的 image_urls 指向这里，所以这个地址必须能被浏览器直接打开。
    """
    media_root = config.MEDIA_DIR.resolve()
    target = (config.MEDIA_DIR / filename).resolve()
    if not str(target).startswith(str(media_root) + os.sep):
        return fail("非法路径", 400)
    if not target.is_file():
        return fail(f"找不到文件 {filename}", 404)
    # 用相对路径回传，保留子目录结构（例如 exports/p1/6/long.png）
    return send_from_directory(media_root, str(target.relative_to(media_root)))


@app.get("/media/exports/<path:relpath>")
def serve_export(relpath: str):
    """提供导出的长图与 Markdown。"""
    export_root = config.EXPORT_DIR.resolve()
    target = (config.EXPORT_DIR / relpath).resolve()
    if not str(target).startswith(str(export_root) + os.sep):
        return fail("非法路径", 400)
    if not target.is_file():
        return fail(f"找不到文件 {relpath}", 404)
    # 同上：必须传相对路径，否则 p1/6/long.png 会被当成 long.png 去根目录找
    return send_from_directory(export_root, str(target.relative_to(export_root)))


# ================================================================ 错误处理

@app.errorhandler(413)
def too_large(_):
    return fail("文件太大了，单张图片请控制在 32MB 以内", 413)


@app.errorhandler(404)
def not_found(_):
    return fail("接口不存在", 404)


@app.errorhandler(500)
def server_error(exc):  # pragma: no cover
    traceback.print_exc()
    return fail(f"服务端出错：{exc}", 500)


if __name__ == "__main__":
    print(f"[app_guide_workbench] 后端启动: http://{config.HOST}:{config.PORT}")
    print(f"[app_guide_workbench] 媒体服务: {config.PUBLIC_BASE_URL}/media/")
    print(f"[app_guide_workbench] 知识库: {config.HUB_URL}")
    app.run(host=config.HOST, port=config.PORT, debug=False, threaded=True)
