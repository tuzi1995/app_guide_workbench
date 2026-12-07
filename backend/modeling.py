"""Shared model-variant and per-model path-output helpers.

The historical top-level path fields remain the default (no model) output.  A
selected product_name stores independent content under model_states; the API
adds a derived current_output so clients never need to merge records manually.
"""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha1
from typing import Any


OUTPUT_DEFAULTS = {
    "annotations": {},
    "annotation_invalidated_nodes": [],
    "stale": True,
    "render_version": 0,
    "long_image_url": "",
    "long_image_path": "",
    "rendered_at": None,
    "kb_wiki_id": "",
    "kb_question": "",
    "kb_published_at": None,
    "kb_published_version": None,
    "kb_managed_image_urls": [],
    "kb_published_result": None,
}


def path_model(path: dict) -> str:
    return str(path.get("product_name") or "").strip()


def model_dir_key(model: str) -> str:
    """Stable, filesystem/URL-safe key; the display name stays in JSON."""
    return sha1(str(model).encode("utf-8")).hexdigest()[:16]


def new_output_state(path: dict) -> dict:
    state = deepcopy(OUTPUT_DEFAULTS)
    state["kb_question"] = path.get("kb_question") or path.get("title") or ""
    return state


def output_state(path: dict, create: bool = False) -> dict:
    """Return the active output record without changing historical defaults."""
    model = path_model(path)
    if not model:
        return path
    states = path.get("model_states")
    if create:
        if not isinstance(states, dict):
            states = {}
            path["model_states"] = states
        state = states.get(model)
        if not isinstance(state, dict):
            state = new_output_state(path)
            states[model] = state
        return state
    state = states.get(model) if isinstance(states, dict) else None
    return state if isinstance(state, dict) else new_output_state(path)


def client_path(path: dict) -> dict:
    """Copy a raw stored path and expose its active output to the frontend."""
    result = deepcopy(path)
    state = output_state(result)
    current = {"model": path_model(result)}
    for field, default in OUTPUT_DEFAULTS.items():
        current[field] = deepcopy(state.get(field, default))
    result["current_output"] = current
    return result


def variant_for_model(node: dict, model: str) -> dict | None:
    if not model:
        return None
    for variant in node.get("variants") or []:
        if model in (variant.get("model_ids") or []):
            return variant
    return None


def resolve_node_for_model(node: dict, model: str) -> dict:
    """Overlay only explicitly configured fields; empty strings are real edits."""
    resolved = deepcopy(node)
    variant = variant_for_model(node, str(model or "").strip())
    if not variant:
        return resolved
    for field in ("action", "description"):
        if variant.get(field) is not None:
            resolved[field] = variant[field]
    if variant.get("screenshot") is not None:
        resolved["screenshot"] = variant.get("screenshot") or ""
        resolved["screenshot_prev"] = variant.get("screenshot_prev")
        resolved["screenshot_version"] = variant.get("screenshot_version") or 1
        resolved["changed"] = bool(variant.get("changed"))
        resolved["diff_ratio"] = variant.get("diff_ratio") or 0.0
    return resolved


def configured_models(path: dict) -> set[str]:
    states = path.get("model_states") or {}
    models = {str(model) for model in states} if isinstance(states, dict) else set()
    if path_model(path):
        models.add(path_model(path))
    return models


def mark_models_stale(path: dict, models: set[str], node_id: str = "") -> None:
    """Invalidate every configured output for the supplied model names."""
    if not models:
        return
    states = path.get("model_states") or {}
    if not isinstance(states, dict):
        return
    for model in models:
        state = states.get(model)
        if not isinstance(state, dict):
            continue
        state["stale"] = True
        if node_id:
            annotations = state.setdefault("annotations", {})
            if isinstance(annotations, dict):
                annotations.pop(node_id, None)
            state["annotations_stale"] = True
            invalid = state.setdefault("annotation_invalidated_nodes", [])
            if node_id not in invalid:
                invalid.append(node_id)


def normalize_model_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("model_ids 必须是型号名称数组")
    models = list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))
    if not models:
        raise ValueError("请至少选择一个适用型号")
    return models
