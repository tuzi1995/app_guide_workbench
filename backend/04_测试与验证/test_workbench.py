"""工作台数据与预览回归测试；只使用临时目录，禁止访问知识库。"""
from __future__ import annotations

import copy
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
with patch.object(Path, "mkdir"):
    import config
import app as app_mod
import render
import storage
from PIL import Image


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="workbench-test-")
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
        self.graph = storage.empty_graph("test")
        self.graph["nodes"] = [{"id": "n1", "title": "步骤", "screenshot": "old.png"}]
        self.graph["paths"] = [{"id": "p1", "title": "路径", "node_ids": ["n1"],
                                "annotations": {"n1": [{"type": "rect", "x": .1, "y": .1,
                                                         "width": .3, "height": .2}]},
                                "render_version": 0, "stale": False}]
        for name, color in (("old.png", "white"), ("new.png", "blue")):
            Image.new("RGB", (40, 60), color).save(config.MEDIA_DIR / name)
        storage.save_graph(self.graph, "test")

    def url(self, path):
        return path + "?project_id=test"

    def test_library_replacement_invalidates_marks_and_tracks_screenshot_version(self):
        response = self.client.patch(self.url("/api/nodes/n1"), json={"screenshot": "new.png"})
        self.assertEqual(response.status_code, 200)
        graph = storage.load_graph("test")
        node, path = graph["nodes"][0], graph["paths"][0]
        self.assertEqual(node["screenshot_prev"], "old.png")
        self.assertEqual(node["screenshot_version"], 2)
        self.assertTrue(node["changed"])
        self.assertNotIn("n1", path["annotations"])
        self.assertIn("n1", path["annotation_invalidated_nodes"])

    def test_annotation_and_title_edits_mark_existing_output_stale(self):
        for patch_data in ({"annotations": {}}, {"title": "新路径标题"}):
            with self.subTest(patch_data=patch_data):
                storage.save_graph(copy.deepcopy(self.graph), "test")
                response = self.client.patch(self.url("/api/paths/p1"), json=patch_data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()["data"]["stale"])

    def test_published_long_image_survives_repeated_local_rendering(self):
        path = self.graph["paths"][0]
        first = render.render_path(self.graph, path)
        path["kb_managed_image_urls"] = [first["long_image_abs_url"]]
        path["kb_published_result"] = {"image_urls": [first["long_image_abs_url"]]}
        for _ in range(4):
            render.render_path(self.graph, path)
        self.assertTrue(Path(first["long_image_path"]).is_file(), "知识库仍引用的长图被清理了")

    def test_export_reads_saved_output_without_creating_or_deleting_versions(self):
        path = self.graph["paths"][0]
        result = render.render_path(self.graph, path)
        storage.save_graph(self.graph, "test")
        response = self.client.get(self.url("/api/paths/p1/export"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["version"], result["version"])
        self.assertEqual(storage.load_graph("test")["paths"][0]["render_version"], result["version"])
        self.assertEqual(len(list((config.EXPORT_DIR / "p1").iterdir())), 1)

    def test_two_canvases_isolate_edits_and_exports_with_the_same_ids(self):
        app_id, manual_id = config.DEFAULT_PROJECT_ID, config.MANUAL_PROJECT_ID
        manual_query = f"?project_id={manual_id}"
        app_graph = copy.deepcopy(self.graph)
        manual_graph = copy.deepcopy(self.graph)
        manual_graph["paths"][0]["title"] = "说明书步骤"
        storage.save_graph(app_graph, app_id)
        storage.save_graph(manual_graph, manual_id)

        edited = self.client.patch("/api/nodes/n1" + manual_query, json={"x": 420})
        self.assertEqual(edited.status_code, 200)
        app_response = self.client.get("/api/graph").get_json()["data"]
        self.assertNotEqual(app_response["nodes"][0].get("x"), 420)
        manual_response = self.client.get("/api/graph" + manual_query).get_json()["data"]
        self.assertEqual(manual_response["nodes"][0]["x"], 420)

        render_endpoint = "/api/paths/p1/render"
        export_endpoint = "/api/paths/p1/export"
        app_output = self.client.post(render_endpoint).get_json()["data"]
        manual_output = self.client.post(render_endpoint + manual_query).get_json()["data"]
        self.assertEqual(app_output["version"], manual_output["version"])
        self.assertNotEqual(app_output["long_image_url"], manual_output["long_image_url"])
        self.assertEqual(self.client.get(export_endpoint).get_json()["data"]["markdown"], app_output["markdown"])
        self.assertEqual(self.client.get(export_endpoint + manual_query).get_json()["data"]["markdown"],
                         manual_output["markdown"])
        for output in (app_output, manual_output):
            with self.client.get(output["long_image_url"]) as response:
                self.assertEqual(response.status_code, 200)

    def test_moved_manual_path_can_read_its_existing_export(self):
        manual_id = config.MANUAL_PROJECT_ID
        result = render.render_path(self.graph, self.graph["paths"][0])
        storage.save_graph(self.graph, manual_id)
        response = self.client.get(f"/api/paths/p1/export?project_id={manual_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["long_image_url"], result["long_image_url"])

    def test_publish_tracks_the_actual_version_and_old_pin_can_be_released(self):
        path = self.graph["paths"][0]
        client = Mock()
        client.get_item.return_value = {"answer": "人工原文", "image_urls": []}
        first = render.render_path(self.graph, path)
        with patch.object(render, "get_client", return_value=client):
            render.publish_path(self.graph, path, first)
        self.assertEqual(render.path_state(self.graph, path)["kb_published_version"], 1)
        for _ in range(4):
            latest = render.render_path(self.graph, path)
        self.assertEqual(render.path_state(self.graph, path)["kb_published_version"], 1)
        self.assertTrue(Path(first["long_image_path"]).exists())
        with patch.object(render, "get_client", return_value=client):
            render.publish_path(self.graph, path, latest)
        render.render_path(self.graph, path)
        self.assertFalse(Path(first["long_image_path"]).exists())
        self.assertTrue(Path(latest["long_image_path"]).exists())
        self.assertEqual(render.path_state(self.graph, path)["kb_published_version"], 5)

    def test_export_before_render_returns_clear_error_without_rendering(self):
        response = self.client.get(self.url("/api/paths/p1/export"))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(storage.load_graph("test")["paths"][0]["render_version"], 0)

    def test_history_patch_restores_node_without_clobbering_path_publish_fields(self):
        self.graph["nodes"][0].update({"x": 90, "y": 110})
        self.graph["paths"][0].update({
            "kb_published_at": "2026-12-01T10:00:00+08:00",
            "kb_published_version": 3,
        })
        storage.save_graph(self.graph, "test")
        before = copy.deepcopy(storage.load_graph("test")["nodes"][0])
        after = {**before, "x": 10, "y": 20}
        response = self.client.patch(self.url("/api/graph/history"), json={
            "nodes": [{"id": "n1", "from": before, "to": after, "index": 0}],
        })
        self.assertEqual(response.status_code, 200)
        graph = storage.load_graph("test")
        self.assertEqual((graph["nodes"][0]["x"], graph["nodes"][0]["y"]), (10, 20))
        self.assertEqual(graph["paths"][0]["kb_published_version"], 3)
        self.assertEqual(graph["paths"][0]["kb_published_at"], "2026-12-01T10:00:00+08:00")

    def test_history_patch_refuses_to_overwrite_external_edits(self):
        response = self.client.patch(self.url("/api/graph/history"), json={
            "nodes": [{"id": "n1", "from": {"id": "n1", "title": "旧标题"},
                       "to": {"id": "n1", "title": "新标题"}, "index": 0}],
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(storage.load_graph("test")["nodes"][0]["title"], "步骤")

    def test_add_path_step_creates_link_and_step_in_one_request(self):
        self.graph["nodes"].append({"id": "n2", "title": "第二步", "screenshot": "new.png"})
        storage.save_graph(self.graph, "test")
        response = self.client.post(self.url("/api/paths/p1/steps"), json={"node_id": "n2"})
        self.assertEqual(response.status_code, 200)
        graph = storage.load_graph("test")
        self.assertEqual(graph["paths"][0]["node_ids"], ["n1", "n2"])
        self.assertEqual([(edge["source"], edge["target"]) for edge in graph["edges"]], [("n1", "n2")])
        self.assertEqual(response.get_json()["data"]["created_edge"]["id"], "e1")

    def test_history_patch_restores_deleted_path_with_render_and_publish_metadata(self):
        self.graph["paths"][0].update({
            "kb_published_at": "2026-12-01T10:00:00+08:00",
            "kb_published_version": 3,
            "long_image_url": "/media/exports/p1/3/long.png",
            "render_version": 3,
        })
        path = copy.deepcopy(self.graph["paths"][0])
        storage.save_graph(self.graph, "test")
        self.client.delete(self.url("/api/paths/p1"))
        response = self.client.patch(self.url("/api/graph/history"), json={
            "paths": [{"id": "p1", "from": None, "to": path, "index": 0}],
        })
        self.assertEqual(response.status_code, 200)
        restored = storage.load_graph("test")["paths"][0]
        self.assertEqual(restored["kb_published_version"], 3)
        self.assertEqual(restored["long_image_url"], "/media/exports/p1/3/long.png")
        self.assertEqual(restored["node_ids"], ["n1"])

    def test_media_list_marks_active_and_previous_references(self):
        self.graph["nodes"][0]["screenshot_prev"] = "new.png"
        storage.save_graph(self.graph, "test")
        response = self.client.get("/api/media")
        self.assertEqual(response.status_code, 200)
        items = {item["filename"]: item for item in response.get_json()["data"]}
        self.assertEqual(items["old.png"]["reference_count"], 1)
        self.assertEqual(items["new.png"]["previous_reference_count"], 1)

    def test_in_use_material_cannot_be_deleted_even_from_another_project(self):
        response = self.client.delete("/api/media/old.png?project_id=other")
        self.assertEqual(response.status_code, 409)
        self.assertTrue((config.MEDIA_DIR / "old.png").exists())
        response = self.client.delete("/api/media/new.png?project_id=other")
        self.assertEqual(response.status_code, 200)

    def test_failed_publish_still_saves_the_new_render_version(self):
        with patch.object(render, "publish_path", side_effect=render.RenderError("目标条目不存在")):
            response = self.client.post(self.url("/api/paths/p1/publish"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(storage.load_graph("test")["paths"][0]["render_version"], 1)

    def test_concurrent_edits_do_not_overwrite_each_other(self):
        first_read = threading.Event()
        second_read = threading.Event()
        original_load = storage.load_graph
        responses = []

        def controlled_load(project_id):
            graph = original_load(project_id)
            if threading.current_thread().name == "first-edit":
                first_read.set()
                second_read.wait(.15)
            elif threading.current_thread().name == "second-edit":
                second_read.set()
            return graph

        def edit(payload):
            with app_mod.app.test_client() as client:
                responses.append(client.patch(self.url("/api/paths/p1"), json=payload).status_code)

        with patch.object(storage, "load_graph", side_effect=controlled_load):
            first = threading.Thread(target=edit, args=({"title": "修改后的标题"},), name="first-edit")
            second = threading.Thread(target=edit, args=({"question": "修改后的问题"},), name="second-edit")
            first.start()
            self.assertTrue(first_read.wait(2))
            second.start()
            first.join(3)
            second.join(3)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(responses, [200, 200])
        path = storage.load_graph("test")["paths"][0]
        self.assertEqual(path["title"], "修改后的标题")
        self.assertEqual(path["question"], "修改后的问题")


if __name__ == "__main__":
    unittest.main(verbosity=2)
