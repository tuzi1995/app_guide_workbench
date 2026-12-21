"""渲染与发布：把一条路径渲染成长图 + Markdown，并推送到知识库。

这是需求的核心动作链：
  替换某个节点的截图
    → 沿连线找出受影响的路径
    → 重新读取路径上所有节点已有的图片
    → 重新拼接长图 + 重新生成文字步骤文档
    → （可选）推送知识库
"""
from __future__ import annotations

import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import config
import graph as graph_mod
import imaging
import storage
from kb_client import HubError, get_client
from modeling import client_path, model_dir_key, output_state, path_model, resolve_node_for_model


class RenderError(RuntimeError):
    """渲染失败（路径非法、缺图等）。message 是给用户看的中文说明。"""


def _node_map(graph: dict) -> dict[str, dict]:
    return {n.get("id"): n for n in graph.get("nodes", [])}


def _export_parts(path_id: str, model: str, project_id: str) -> list[str]:
    parts = ["projects", project_id] if project_id in (
        config.DEFAULT_PROJECT_ID, config.MANUAL_PROJECT_ID,
    ) else []
    return [*parts, path_id, *([model_dir_key(model)] if model else [])]


def export_dir(path_id: str, version: int, model: str = "", project_id: str = "") -> Path:
    return config.EXPORT_DIR.joinpath(*_export_parts(path_id, model, project_id), str(version))


def export_url(path_id: str, version: int, model: str = "", project_id: str = "") -> str:
    return "/media/exports/" + "/".join([*_export_parts(path_id, model, project_id), str(version)])


def resolve_steps(graph: dict, path: dict) -> list[dict]:
    """按路径顺序取出每一步的节点、截图绝对路径、对外 URL。

    这里是「沿连线关系提取路径上所有节点图片」的实现点：
    只读取现有图片文件，不复制、不改名 —— 所以其它节点天然保持原样。
    """
    nodes = _node_map(graph)
    model = path_model(path)
    state = output_state(path)
    steps: list[dict] = []
    for i, nid in enumerate(path.get("node_ids") or [], start=1):
        raw_node = nodes.get(nid)
        if not raw_node:
            raise RenderError(f"路径里的第 {i} 个节点（{nid}）在画布上找不到，可能已被删除")
        node = resolve_node_for_model(raw_node, model)
        shot = node.get("screenshot") or ""
        abs_path = None
        image_url = ""
        if shot:
            try:
                abs_path = storage.media_path(shot)
            except ValueError:
                abs_path = None
            if abs_path and not abs_path.exists():
                abs_path = None
            image_url = storage.media_abs_url(f"/media/{shot}")
        steps.append({
            "index": i,
            "node_id": nid,
            "title": node.get("title", ""),
            "action": node.get("action", ""),
            "description": node.get("description", ""),
            "screenshot": shot,
            # 统一转成字符串：Path 对象不能直接塞进 JSON 响应
            "image_path": str(abs_path) if abs_path else "",
            "image_url": image_url,
            "changed": bool(node.get("changed")),
            "version": node.get("screenshot_version", 1),
            "annotations": (state.get("annotations") or {}).get(nid, []),
        })
    return steps


def render_path(graph: dict, path: dict, *, changed_step: int | None = None,
                force: bool = False) -> dict:
    """渲染一条路径：生成 long.png + steps.md。

    返回 {long_image_url, long_image_path, markdown, steps, version, dir}
    """
    problems = graph_mod.validate_path(path, graph.get("edges", []))
    if problems:
        raise RenderError("路径的连线不完整，无法生成步骤文档：" + "；".join(problems))

    steps = resolve_steps(graph, path)
    if not steps:
        raise RenderError("路径里没有节点，无法生成步骤文档")

    model = path_model(path)
    state = output_state(path, create=True)
    version = int(state.get("render_version") or 0) + 1
    path_id = path.get("id", "path")
    project_id = graph.get("project_id", "")
    out_dir = export_dir(path_id, version, model, project_id)

    # 长图
    img = imaging.build_long_image(steps)
    long_path = imaging.save_long_image(img, out_dir / "long.png")
    long_rel = f"{export_url(path_id, version, model, project_id)}/long.png"

    # Markdown
    generated_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    markdown = imaging.render_markdown(
        path, steps, storage.media_abs_url(long_rel),
        version=version, changed_step=changed_step, generated_at=generated_at,
    )
    (out_dir / "steps.md").write_text(markdown, encoding="utf-8")

    # 清理旧版本，只保留最近 3 版（避免磁盘无限增长）
    _cleanup_old_versions(out_dir.parent, keep=3, current=version,
                          protected=_published_versions(path, project_id))

    state["render_version"] = version
    state["stale"] = False
    state["long_image_url"] = long_rel
    state["long_image_path"] = str(long_path)
    state["rendered_at"] = storage.now_iso()

    return {
        "long_image_url": long_rel,
        "long_image_path": str(long_path),
        "long_image_abs_url": storage.media_abs_url(long_rel),
        "markdown": markdown,
        "steps": steps,
        "version": version,
        "changed_step": changed_step,
        "generated_at": generated_at,
        "dir": str(out_dir),
    }


def read_export(graph: dict, path: dict) -> dict:
    """只读取已生成的文件；刷新页面、切换路径都不会改变版本或触发清理。"""
    model = path_model(path)
    state = output_state(path)
    version = int(state.get("render_version") or 0)
    path_id = path["id"]
    project_id = graph.get("project_id", "")
    legacy_url = f"{export_url(path_id, version, model)}/long.png"
    # 已有版本继续从原来的地址读取，并保留此前对外发布的链接。
    if state.get("long_image_url") == legacy_url:
        project_id = ""
    directory = export_dir(path_id, version, model, project_id)
    if not version or not (directory / "long.png").is_file() or not (directory / "steps.md").is_file():
        raise RenderError("还没有可查看的生成结果，请先生成长图与文档")
    long_rel = f"{export_url(path_id, version, model, project_id)}/long.png"
    return {
        "model": model,
        "version": version,
        "long_image_url": long_rel,
        "long_image_abs_url": storage.media_abs_url(long_rel),
        "markdown": (directory / "steps.md").read_text(encoding="utf-8"),
        "steps": [],
    }


def _export_path_prefix(path_id: str, project_id: str = "", model: str = "") -> str:
    return "/media/exports/" + "/".join(_export_parts(path_id, model, project_id)) + "/"


def _published_versions(path: dict, project_id: str) -> set[int]:
    model = path_model(path)
    state = output_state(path)
    urls = state.get("kb_managed_image_urls") or (state.get("kb_published_result") or {}).get("image_urls") or []
    prefix = _export_path_prefix(path.get("id", "path"), project_id, model)
    versions = set()
    for url in urls:
        url_path = urlsplit(str(url)).path
        if url_path.startswith(prefix):
            part = url_path[len(prefix):].split("/", 1)[0]
            if part.isdigit():
                versions.add(int(part))
    return versions


def _cleanup_old_versions(base: Path, keep: int = 3, current: int = 1,
                          protected: set[int] | None = None) -> None:
    if not base.exists():
        return
    versions = []
    for child in base.iterdir():
        if child.is_dir() and child.name.isdigit():
            versions.append(int(child.name))
    for v in sorted(versions, reverse=True)[keep:]:
        if v == current or v in (protected or set()):
            continue
        shutil.rmtree(base / str(v), ignore_errors=True)


def path_state(graph: dict, path: dict) -> dict:
    """完整原始路径 + 派生当前型号输出，供前端编辑与历史快照使用。"""
    view = client_path(path)
    view["step_count"] = len(path.get("node_ids") or [])
    view["question"] = path.get("question", "")
    return view


def _guide_markers(wiki_id: str) -> tuple[str, str]:
    """一条路径在 KB 答案里只负责这一对标记之间的内容。"""
    return f"<!-- APP_GUIDE_BEGIN:{wiki_id} -->", f"<!-- APP_GUIDE_END:{wiki_id} -->"


def build_kb_answer_block(path: dict, render_result: dict) -> str:
    """生成要嵌入 KB 答案的局部区块；标记是 HTML 注释，不影响 Markdown 阅读。"""
    wiki_id = str(path.get("kb_wiki_id") or path.get("id") or path.get("title"))
    begin, end = _guide_markers(wiki_id)
    long_abs = render_result.get("long_image_abs_url") or storage.media_abs_url(
        render_result.get("long_image_url", ""))
    markdown = imaging.render_markdown(
        path,
        render_result.get("steps", []),
        long_abs,
        version=int(render_result.get("version") or 1),
        changed_step=render_result.get("changed_step"),
        generated_at=render_result.get("generated_at"),
        heading_level=2,
    )
    return f"{begin}\n{markdown.rstrip()}\n{end}"


def merge_kb_answer(existing_answer: str | None, block: str, path: dict) -> str:
    """只更新当前路径负责的答案区块，标记外的原始文字逐字保留。

    - 已有标记：只替换标记对之间的内容。
    - 旧版本工作台生成的整篇答案：识别后迁移成带标记的区块，避免重复追加。
    - 普通人工答案：第一次推送在末尾追加本路径区块，之后走标记替换。
    - 标记残缺或重复：拒绝写入，避免误伤人工内容。
    """
    answer = existing_answer or ""
    wiki_id = str(path.get("kb_wiki_id") or path.get("id") or path.get("title"))
    begin, end = _guide_markers(wiki_id)
    pattern = re.compile(re.escape(begin) + r".*?" + re.escape(end), re.DOTALL)
    matches = list(pattern.finditer(answer))
    if len(matches) == 1 and answer.count(begin) == 1 and answer.count(end) == 1:
        match = matches[0]
        return answer[:match.start()] + block + answer[match.end():]
    if begin in answer or end in answer:
        raise RenderError(
            f"知识库答案中的 APP 指引标记不完整或重复（{wiki_id}），"
            "为避免覆盖人工内容，已停止推送；请先在 KB 中修正标记"
        )

    if answer:
        # 兼容旧版：它把整条 answer 覆盖成工作台文档，且没有标记。
        # 只有标题、长图地址和两个固定章节都吻合时才认定整篇都是旧指引。
        normalized = answer.lstrip()
        legacy_title = f"# {path.get('title') or '操作指引'}\n"
        export_keys = {
            _export_path_prefix(path.get("id", "path"), config.MANUAL_PROJECT_ID),
            f"/media/exports/{path.get('id')}/",
            f"/media/exports/{wiki_id}/",
        }
        if (normalized.startswith(legacy_title)
                and any(key in answer for key in export_keys)
                and "## 操作步骤" in answer and "## 变更记录" in answer):
            return block + "\n"
        separator = "" if answer.endswith("\n\n") else ("\n" if answer.endswith("\n") else "\n\n")
        return answer + separator + "---\n\n" + block + "\n"
    return block + "\n"


def merge_kb_image_urls(existing_urls: Any, long_abs: str, path: dict, project_id: str = "") -> list[str]:
    """图片字段只维护本路径的长图，其他人工维护的图片链接原样保留。

    ``kb_managed_image_urls`` 记录本工作台上次写入的图片。旧版没有该字段时，
    从旧的发布结果里识别并清理长图与分步截图，完成一次平滑迁移。
    """
    if not long_abs:
        raise RenderError("长图地址为空，无法更新知识库图片链接")
    wiki_id = str(path.get("kb_wiki_id") or path.get("id") or path.get("title"))
    previous_managed = path.get("kb_managed_image_urls")
    if previous_managed is None:
        previous_result = path.get("kb_published_result") or {}
        previous_managed = previous_result.get("image_urls") or []
    managed = {str(url) for url in previous_managed if url}
    managed.add(long_abs)
    export_keys = [_export_path_prefix(path.get("id", "path"), project_id)]
    if project_id != config.MANUAL_PROJECT_ID:
        export_keys.extend([_export_path_prefix(path.get("id", "path")), _export_path_prefix(wiki_id)])

    preserved: list[str] = []
    for raw_url in existing_urls or []:
        url = str(raw_url)
        if not url or url in managed:
            continue
        url_path = urlsplit(url).path
        if any(key in url_path for key in export_keys):
            continue
        if url not in preserved:
            preserved.append(url)
    return [long_abs] + preserved


def publish_path(graph: dict, path: dict, render_result: dict | None = None) -> dict:
    """把路径推送到 KnowBase Hub。

    - question_wiki_id 仅作为定位条目的幂等键。
    - 除该键外，payload 只含 answer 与 image_urls，绝不覆盖问题、型号等字段。
    - answer 只替换本路径的标记区块；image_urls 只维护本路径的拼接长图。
    """
    model = path_model(path)
    state = output_state(path, create=True)
    # KB helpers historically read top-level fields. Give them a view of the
    # active model, then persist publish results back to that model only.
    active = dict(path)
    active.update(state)
    wiki_id = active.get("kb_wiki_id") or ("" if model else path.get("id") or path.get("title"))
    if not wiki_id:
        raise RenderError("请先在路径属性中填写当前型号对应的知识库条目 ID")
    active["kb_wiki_id"] = wiki_id
    active["kb_question"] = active.get("kb_question") or active.get("title") or ""
    state["kb_wiki_id"] = wiki_id
    state["kb_question"] = active["kb_question"]

    if render_result is None:
        render_result = render_path(graph, path)

    long_abs = render_result.get("long_image_abs_url") or storage.media_abs_url(
        render_result.get("long_image_url", ""))
    client = get_client()
    existing = client.get_item(str(wiki_id))
    if existing is None:
        raise RenderError(
            f"未找到知识库条目 {wiki_id}。局部同步只更新已有条目的答案和图片链接，"
            "请先在 KnowBase Hub 建好该条目，避免误建缺少问题和型号的空条目"
        )
    if not isinstance(existing, dict):
        raise RenderError("知识库条目读取格式异常，为避免覆盖原答案，已停止推送")

    block = build_kb_answer_block(active, render_result)
    answer = merge_kb_answer(existing.get("answer"), block, active)
    image_urls = merge_kb_image_urls(existing.get("image_urls"), long_abs, active, graph.get("project_id", ""))
    payload = {
        "question_wiki_id": wiki_id,
        "answer": answer,
        "image_urls": image_urls,
    }
    result = client.upsert_item(payload)

    state["kb_published_at"] = storage.now_iso()
    state["kb_published_version"] = render_result.get("version")
    state["kb_managed_image_urls"] = [long_abs]
    state["kb_published_result"] = {
        "success": True,
        "model": model,
        "question_wiki_id": wiki_id,
        "updated_fields": ["answer", "image_urls"],
        "image_urls": image_urls,
        "message": _extract_message(result),
    }
    return state["kb_published_result"]


def _extract_message(result: Any) -> str:
    if isinstance(result, dict):
        for key in ("message", "msg", "status"):
            if result.get(key):
                return str(result[key])
        data = result.get("data")
        if isinstance(data, dict):
            for key in ("question_wiki_id", "id"):
                if data.get(key):
                    return f"已写入知识库，条目 ID：{data[key]}"
        return "已写入知识库"
    return "已写入知识库"


def affected_paths(graph: dict, node_id: str) -> list[dict]:
    """找出包含某个节点的所有路径（改版后需要重新渲染的那些）。"""
    return [p for p in graph.get("paths", []) if node_id in (p.get("node_ids") or [])]
