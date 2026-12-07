"""确认已知悉改版：只清除节点提醒，不改变截图历史或路径。"""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import storage  # noqa: E402
from app import app  # noqa: E402


class ChangeAckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = patch.multiple(
            config,
            DATA_DIR=root,
            FLOW_DIR=root / 'flows',
            MEDIA_DIR=root / 'media',
            EXPORT_DIR=root / 'exports',
            STATE_DIR=root / 'state',
        )
        self.patches.start()
        for folder in (config.FLOW_DIR, config.MEDIA_DIR, config.EXPORT_DIR, config.STATE_DIR):
            folder.mkdir(parents=True, exist_ok=True)
        app.config.update(TESTING=True)
        self.client = app.test_client()
        self.graph = {
            'title': '确认知悉测试',
            'nodes': [{
                'id': 'n8', 'title': '设备列表', 'action': '进入设备', 'description': '内部备注',
                'screenshot': 'new.png', 'screenshot_prev': 'old.png',
                'screenshot_version': 3, 'changed': True, 'diff_ratio': 0.7243,
                'x': 120, 'y': 120,
            }],
            'edges': [],
            'paths': [{
                'id': 'p1', 'title': '设备路径', 'node_ids': ['n8'], 'stale': False,
                'annotations': {'n8': [{'type': 'rect', 'x': 1}]},
                'annotation_invalidated_nodes': ['n8'],
            }],
        }
        storage.save_graph(copy.deepcopy(self.graph), 'test')

    def tearDown(self):
        self.patches.stop()
        self.tmp.cleanup()

    def test_ack_clears_only_marker_and_is_idempotent(self):
        response = self.client.post('/api/nodes/n8/change-ack?project_id=test')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertFalse(payload['data']['changed'])
        self.assertEqual(payload['data']['diff_ratio'], 0.0)

        stored = storage.load_graph('test')
        node = stored['nodes'][0]
        self.assertFalse(node['changed'])
        self.assertEqual(node['diff_ratio'], 0.0)
        # 当前截图、上一版引用、版本号和所有路径内容都必须原样保留。
        self.assertEqual(node['screenshot'], 'new.png')
        self.assertEqual(node['screenshot_prev'], 'old.png')
        self.assertEqual(node['screenshot_version'], 3)
        self.assertEqual(stored['paths'], self.graph['paths'])

        again = self.client.post('/api/nodes/n8/change-ack?project_id=test')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()['message'], '当前没有待确认的改版标记')
        self.assertEqual(storage.load_graph('test'), stored)

    def test_missing_node_returns_404(self):
        response = self.client.post('/api/nodes/missing/change-ack?project_id=test')
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.get_json()['success'])


if __name__ == '__main__':
    unittest.main()
