"""型号变体与每型号输出的隔离回归；仅使用临时目录，禁止真实网络。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
with patch.object(Path, "mkdir"):
    import config
import app as app_mod
import render
import storage
from modeling import resolve_node_for_model
from PIL import Image


class ModelVariantTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="model-variant-test-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        directories = {key: root / key for key in
                       ("DATA_DIR", "FLOW_DIR", "MEDIA_DIR", "EXPORT_DIR", "STATE_DIR")}
        for directory in directories.values():
            directory.mkdir()
        self.enterContext(patch.multiple(config, **directories))
        self.enterContext(patch.dict(app_mod.app.config, TESTING=True))
        self.enterContext(patch("requests.sessions.Session.request",
                                side_effect=AssertionError("禁止网络请求")))
        self.client = app_mod.app.test_client()
        graph = storage.empty_graph("test")
        graph["nodes"] = [{
            "id": "n1", "title": "设备列表", "screenshot": "default.png",
            "action": "默认操作", "description": "默认备注",
        }]
        graph["paths"] = [{
            "id": "p1", "title": "进入设备", "node_ids": ["n1"],
            "product_name": "型号A", "kb_wiki_id": "",
            "annotations": {"n1": [{"type": "text", "text": "默认标注"}]},
            "render_version": 0, "stale": True,
        }]
        for name, color in (("default.png", "white"), ("a.png", "red"),
                            ("b.png", "blue"), ("c.png", "green")):
            Image.new("RGB", (40, 60), color).save(config.MEDIA_DIR / name)
        storage.save_graph(graph, "test")

    def url(self, path):
        return path + "?project_id=test"

    def create_variant(self, models, screenshot, action):
        response = self.client.post(self.url("/api/nodes/n1/variants"), json={
            "model_ids": models, "screenshot": screenshot,
            "action": action, "description": None,
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]["variant"]

    def select_model(self, model, wiki_id="", annotations=None):
        response = self.client.patch(self.url("/api/paths/p1"), json={"product_name": model})
        self.assertEqual(response.status_code, 200, response.get_json())
        if wiki_id or annotations is not None:
            response = self.client.patch(self.url("/api/paths/p1"), json={
                "kb_wiki_id": wiki_id,
                **({"annotations": annotations} if annotations is not None else {}),
            })
            self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]

    def current(self):
        response = self.client.get(self.url("/api/paths"))
        self.assertEqual(response.status_code, 200)
        return response.get_json()["data"][0]

    def test_variant_resolution_fallback_and_duplicate_model_validation(self):
        variant = self.create_variant(["型号A", "型号B"], "a.png", "AB操作")
        self.assertEqual(variant["id"], "v1")
        graph = storage.load_graph("test")
        node = graph["nodes"][0]
        resolved = resolve_node_for_model(node, "型号A")
        self.assertEqual(resolved["screenshot"], "a.png")
        self.assertEqual(resolved["action"], "AB操作")
        self.assertEqual(resolved["description"], "默认备注")
        fallback = resolve_node_for_model(node, "其它型号")
        self.assertEqual(fallback["screenshot"], "default.png")
        self.assertEqual(fallback["action"], "默认操作")
        response = self.client.post(self.url("/api/nodes/n1/variants"), json={
            "model_ids": ["型号A"], "screenshot": "b.png",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("已属于另一组", response.get_json()["message"])

    def test_model_exports_annotations_and_kb_records_are_isolated(self):
        self.create_variant(["型号A"], "a.png", "A操作")
        self.create_variant(["型号B"], "b.png", "B操作")
        self.select_model("型号A", "kb-A", {"n1": [{"type": "rect", "x": .1}]})
        rendered_a = self.client.post(self.url("/api/paths/p1/render"))
        self.assertEqual(rendered_a.status_code, 200, rendered_a.get_json())
        data_a = rendered_a.get_json()["data"]
        self.assertEqual(data_a["steps"][0]["action"], "A操作")
        self.assertEqual(data_a["steps"][0]["screenshot"], "a.png")

        self.select_model("型号B", "kb-B", {"n1": [{"type": "arrow", "x": .2}]})
        rendered_b = self.client.post(self.url("/api/paths/p1/render"))
        self.assertEqual(rendered_b.status_code, 200, rendered_b.get_json())
        data_b = rendered_b.get_json()["data"]
        self.assertEqual(data_b["steps"][0]["action"], "B操作")
        self.assertEqual(data_b["steps"][0]["screenshot"], "b.png")
        self.assertNotEqual(data_a["long_image_url"], data_b["long_image_url"])

        self.select_model("型号A")
        view_a = self.current()
        self.assertEqual(view_a["current_output"]["kb_wiki_id"], "kb-A")
        self.assertEqual(view_a["current_output"]["annotations"]["n1"][0]["type"], "rect")
        self.assertEqual(view_a["current_output"]["render_version"], 1)
        export_a = self.client.get(self.url("/api/paths/p1/export"))
        self.assertEqual(export_a.status_code, 200)
        self.assertIn("A操作", export_a.get_json()["data"]["markdown"])

        raw = storage.load_graph("test")
        path = raw["paths"][0]
        self.assertEqual(path["render_version"], 0, "默认输出不能被型号渲染覆盖")
        self.assertEqual(path["annotations"]["n1"][0]["type"], "text")
        self.assertEqual(path["model_states"]["型号A"]["kb_wiki_id"], "kb-A")
        self.assertEqual(path["model_states"]["型号B"]["kb_wiki_id"], "kb-B")

        hub = Mock()
        hub.get_item.return_value = {"answer": "人工内容", "image_urls": []}
        hub.upsert_item.return_value = {"success": True}
        with patch.object(render, "get_client", return_value=hub):
            render.publish_path(raw, path)
            path["product_name"] = "型号B"
            render.publish_path(raw, path)
        ids = [call.args[0] for call in hub.get_item.call_args_list]
        self.assertEqual(ids, ["kb-A", "kb-B"])
        self.assertEqual(path["model_states"]["型号A"]["kb_published_version"], 2)
        self.assertEqual(path["model_states"]["型号B"]["kb_published_version"], 2)

    def test_variant_media_current_and_previous_versions_are_protected(self):
        variant = self.create_variant(["型号A"], "a.png", "A操作")
        self.assertEqual(self.client.delete(self.url("/api/media/a.png")).status_code, 409)
        response = self.client.patch(self.url(f"/api/nodes/n1/variants/{variant['id']}"), json={
            "screenshot": "b.png",
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.client.delete(self.url("/api/media/a.png")).status_code, 409)
        media = self.client.get(self.url("/api/media")).get_json()["data"]
        previous_a = next(item for item in media if item["filename"] == "a.png")
        self.assertEqual(previous_a["previous_reference_count"], 1)

    def test_delete_variant_marks_only_affected_model_stale_and_invalidates_annotations(self):
        variant = self.create_variant(["型号A"], "a.png", "A操作")
        self.select_model("型号A", "kb-A", {"n1": [{"type": "rect"}]})
        self.assertEqual(self.client.post(self.url("/api/paths/p1/render")).status_code, 200)
        response = self.client.delete(self.url(f"/api/nodes/n1/variants/{variant['id']}"))
        self.assertEqual(response.status_code, 200, response.get_json())
        path = storage.load_graph("test")["paths"][0]
        state_a = path["model_states"]["型号A"]
        self.assertTrue(state_a["stale"])
        self.assertNotIn("n1", state_a["annotations"])
        self.assertIn("n1", state_a["annotation_invalidated_nodes"])
        self.assertIn("n1", path["annotations"], "默认路径标注不能被删除")


if __name__ == "__main__":
    unittest.main()
