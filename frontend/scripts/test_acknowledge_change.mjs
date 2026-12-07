import assert from 'node:assert/strict'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, test } from 'node:test'
import { registerHooks } from 'node:module'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const apiPath = resolve(root, 'src/api.js')
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === './api' && context.parentURL?.endsWith('/src/store.js')) {
      return { url: `file://${apiPath}`, shortCircuit: true }
    }
    return nextResolve(specifier, context)
  },
})

const { state, actions } = await import('../src/store.js')
const originalFetch = globalThis.fetch

beforeEach(() => {
  state.graph = {
    title: '',
    nodes: [{
      id: 'n8', title: '设备列表', screenshot: 'new.png', screenshot_prev: 'old.png',
      screenshot_version: 3, changed: true, diff_ratio: 0.7243,
    }],
    edges: [],
    paths: [{ id: 'p1', node_ids: ['n8'], stale: false }],
  }
  state.graphHistory = { undo: [], redo: [], busy: false, pending: 0 }
  state.saveStatus = { phase: 'idle', message: '画布更改会自动保存' }
})

afterEach(() => {
  globalThis.fetch = originalFetch
})

test('确认知悉调用专用接口，仅回写节点提醒且不占撤销历史', async () => {
  const requests = []
  globalThis.fetch = async (url, options) => {
    requests.push({ url, options })
    return Response.json({
      success: true,
      data: { ...state.graph.nodes[0], changed: false, diff_ratio: 0 },
    }, { status: 200 })
  }

  await actions.acknowledgeNodeChange('n8')

  assert.equal(requests.length, 1, '确认知悉不应刷新或重渲染路径')
  assert.equal(requests[0].url, '/api/nodes/n8/change-ack')
  assert.equal(requests[0].options.method, 'POST')
  const node = state.graph.nodes[0]
  assert.equal(node.changed, false)
  assert.equal(node.diff_ratio, 0)
  assert.equal(node.screenshot, 'new.png')
  assert.equal(node.screenshot_prev, 'old.png')
  assert.equal(node.screenshot_version, 3)
  assert.deepEqual(state.graph.paths, [{ id: 'p1', node_ids: ['n8'], stale: false }])
  assert.equal(state.graphHistory.undo.length, 0)
  assert.equal(state.graphHistory.redo.length, 0)
  assert.equal(state.graphHistory.pending, 0)
  assert.equal(state.saveStatus.phase, 'saved')
})

test('确认知悉失败时保留本地提醒并显示保存失败', async () => {
  globalThis.fetch = async () => Response.json({ success: false, message: '磁盘写入失败' }, { status: 500 })
  await assert.rejects(actions.acknowledgeNodeChange('n8'), /磁盘写入失败/)
  assert.equal(state.graph.nodes[0].changed, true)
  assert.equal(state.graph.nodes[0].diff_ratio, 0.7243)
  assert.equal(state.saveStatus.phase, 'error')
  assert.match(state.saveStatus.message, /自动保存失败/)
})
