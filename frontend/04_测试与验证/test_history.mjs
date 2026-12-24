import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { afterEach, beforeEach, test } from 'node:test'

const storeUrl = new URL('../src/store.js', import.meta.url).href
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL === storeUrl && specifier === './api') specifier = './api.js'
    return nextResolve(specifier, context)
  },
})
const { state, actions } = await import(storeUrl)
const originalFetch = globalThis.fetch
let serverGraph

beforeEach(async () => {
  serverGraph = {
    title: '历史测试',
    nodes: [{ id: 'n1', title: '首页', action: '', screenshot: 'home.png', x: 10, y: 15 }],
    edges: [],
    paths: [{ id: 'p1', title: '首页路径', node_ids: ['n1'], kb_published_at: 'published' }],
  }
  state.graphHistory.undo = []
  state.graphHistory.redo = []
  state.graphHistory.busy = false
  state.graphHistory.pending = 0
  state.selectedNodeId = ''
  state.selectedEdgeId = ''
  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET'
    const body = options.body ? JSON.parse(options.body) : null
    let data
    if (url === '/api/graph' && method === 'GET') data = serverGraph
    else if (url === '/api/graph' && method === 'PUT') {
      serverGraph = { ...serverGraph, ...body }
      data = { saved_at: 'test' }
    } else if (url === '/api/paths' && method === 'GET') data = serverGraph.paths
    else if (url === '/api/graph/history' && method === 'PATCH') {
      for (const [kind, edits] of Object.entries(body)) {
        const list = serverGraph[kind]
        for (const edit of edits) {
          const index = list.findIndex(item => item.id === edit.id)
          if (index >= 0) list.splice(index, 1)
          if (edit.to) list.splice(Math.max(0, edit.index), 0, edit.to)
        }
      }
      data = { graph: serverGraph, paths: serverGraph.paths }
    } else if (url === '/api/nodes/n1' && method === 'PATCH') {
      Object.assign(serverGraph.nodes[0], body)
      data = serverGraph.nodes[0]
    } else throw new Error(`意外请求: ${method} ${url}`)
    return Response.json({ success: true, data })
  }
  await actions.loadGraph()
  await actions.loadPaths()
})

afterEach(() => { globalThis.fetch = originalFetch })

test('节点移动可撤销和重做，并保留路径发布信息', async () => {
  await actions.updateNode('n1', { x: 90, y: 120 })
  assert.equal(state.graph.nodes[0].x, 90)

  assert.equal(await actions.undoGraph(), true)
  assert.equal(state.graph.nodes[0].x, 10)
  assert.equal(serverGraph.nodes[0].y, 15)
  assert.equal(state.graph.paths[0].kb_published_at, 'published')

  assert.equal(await actions.redoGraph(), true)
  assert.equal(state.graph.nodes[0].x, 90)
  assert.equal(serverGraph.nodes[0].y, 120)
})
