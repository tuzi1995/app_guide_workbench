import assert from 'node:assert/strict'
import { test } from 'node:test'
import { diagnoseGraph } from '../src/pathDiagnostics.js'

test('完整路径通过检查', () => {
  const issues = diagnoseGraph({
    nodes: [
      { id: 'n1', title: '首页', screenshot: 'home.png', action: '打开首页' },
      { id: 'n2', title: '设置', screenshot: 'settings.png', action: '点击设置' },
    ],
    edges: [{ source: 'n1', target: 'n2' }],
    paths: [{ id: 'p1', title: '打开设置', node_ids: ['n1', 'n2'] }],
  })
  assert.deepEqual(issues, [])
})

test('列出断链、缺截图、缺说明、失效标注和未加入路径的节点', () => {
  const issues = diagnoseGraph({
    nodes: [
      { id: 'n1', title: '首页', screenshot: '', action: '' },
      { id: 'n2', title: '设置', screenshot: 'settings.png', action: '点击设置' },
      { id: 'orphan', title: '草稿页', screenshot: '', action: '' },
    ],
    edges: [],
    paths: [{ id: 'p1', title: '打开设置', node_ids: ['n1', 'n2'], annotation_invalidated_nodes: ['n2'] }],
  })
  assert.deepEqual(issues.map((issue) => issue.code), [
    'missing-screenshot', 'missing-action', 'missing-edge', 'stale-annotation',
    'unused-node',
  ])
})
