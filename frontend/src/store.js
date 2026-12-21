// 全局状态：画布图文档、素材库、路径列表、提示消息。
// 组件之间不直接互相调用，统一通过这里的 state / actions 通信。
import { reactive } from 'vue'
import api, { waitForWrites } from './api'

export const state = reactive({
  // 事实源：整张画布（节点 + 连线 + 路径）
  graph: { title: '', nodes: [], edges: [], paths: [] },
  // 截图素材池
  media: [],
  // 路径列表（从后端 /api/paths 拉，带渲染状态）
  paths: [],
  // 选中的东西
  selectedNodeId: '',
  selectedEdgeId: '',
  selectedPathId: '',
  // 右键/消息提示
  toasts: [],
  // 知识库型号库：[{ category, models: [...] }]，给下拉框用
  models: [],
  // 知识库连接状态
  hub: { loggedIn: false, username: '', message: '' },
  // 最近一次渲染结果（供预览面板展示长图 + Markdown）
  lastRender: null,
  // lastRender 的别名，方便不同面板按习惯取用
  renderResult: null,
  render: null,
  loading: false,
  saving: false,
  // 所有画布编辑都经专用接口自动落库；这里展示整批写入的真实状态。
  saveStatus: { phase: 'idle', message: '画布更改会自动保存' },
  backendOnline: false,
  graphHistory: { undo: [], redo: [], busy: false, pending: 0 },
})

let toastSeq = 0
const MAX_GRAPH_HISTORY = 100

const clone = (value) => JSON.parse(JSON.stringify(value))
let writeQueue = Promise.resolve()

function queueGraphWrite(work) {
  // 只有新的一批写入才清除上一批错误；同批后续请求成功不能掩盖失败。
  if (state.graphHistory.pending === 0) {
    state.saveStatus.phase = 'saving'
    state.saveStatus.message = '正在保存画布更改…'
  }
  state.graphHistory.pending += 1
  // 返回带 finally 的 Promise，确保 await 编辑结束时 pending 已收尾，撤销不会被误阻塞。
  const result = writeQueue.then(work).then(
    (value) => value,
    (err) => {
      state.saveStatus.phase = 'error'
      state.saveStatus.message = `自动保存失败：${err?.message || err}`
      throw err
    },
  ).finally(() => {
    state.graphHistory.pending -= 1
    if (state.graphHistory.pending === 0 && state.saveStatus.phase === 'saving') {
      state.saveStatus.phase = 'saved'
      state.saveStatus.message = '画布更改已自动保存'
    }
  })
  writeQueue = result.catch(() => {})
  return result
}

function graphSnapshot() {
  return clone({
    nodes: state.graph.nodes.map(({ affected_paths, ...node }) => node),
    edges: state.graph.edges,
    paths: state.graph.paths.map(({ current_output, ...path }) => clone({
      ...path,
      node_ids: path.node_ids || [],
      annotations: path.annotations || {},
      annotation_invalidated_nodes: path.annotation_invalidated_nodes || [],
    })),
  })
}

function changesBetween(before, after) {
  return Object.fromEntries(Object.keys(before).map((key) => {
    const old = new Map(before[key].map((item) => [item.id, item]))
    const next = new Map(after[key].map((item) => [item.id, item]))
    const ids = new Set([...old.keys(), ...next.keys()])
    const edits = []
    for (const id of ids) {
      const from = old.get(id) || null
      const to = next.get(id) || null
      if (JSON.stringify(from) === JSON.stringify(to)) continue
      edits.push({ id, from, to, index: after[key].findIndex((item) => item.id === id),
        previous_index: before[key].findIndex((item) => item.id === id) })
    }
    return [key, edits]
  }))
}

function rememberGraphChange(changes) {
  if (!Object.values(changes).some((edits) => edits.length)) return
  state.graphHistory.undo.push(changes)
  if (state.graphHistory.undo.length > MAX_GRAPH_HISTORY) state.graphHistory.undo.shift()
  state.graphHistory.redo = []
}

function editGraph(work) {
  return queueGraphWrite(async () => {
    const before = graphSnapshot()
    const result = await work()
    rememberGraphChange(changesBetween(before, graphSnapshot()))
    return result
  })
}

function syncGraph(graph) {
  state.graph = { title: graph.title || '', nodes: graph.nodes || [], edges: graph.edges || [], paths: graph.paths || [] }
  for (const [key, items] of [
    ['selectedNodeId', state.graph.nodes], ['selectedEdgeId', state.graph.edges], ['selectedPathId', state.graph.paths],
  ]) {
    if (state[key] && !items.some((item) => item.id === state[key])) state[key] = ''
  }
}

async function applyHistoryChanges(changes) {
  const response = await api.restoreGraph(changes)
  syncGraph(response.data.graph)
  state.paths = response.data.paths
}

async function moveHistory(from, to) {
  const history = state.graphHistory
  if (history.busy || history.pending || !history[from].length) return false
  history.busy = true
  try {
    return await queueGraphWrite(async () => {
      const entry = history[from].at(-1)
      const changes = from === 'undo'
        ? Object.fromEntries(Object.entries(entry).map(([key, edits]) =>
            [key, edits.map((edit) => ({ ...edit, from: edit.to, to: edit.from, index: edit.previous_index }))]))
        : entry
      await applyHistoryChanges(changes)
      history[from].pop()
      history[to].push(entry)
      return true
    })
  } catch (err) {
    actions.toast('error', `${from === 'undo' ? '撤销' : '重做'}失败：${err?.message || err}`)
    return false
  } finally {
    history.busy = false
  }
}

export const actions = {
  undoGraph: () => moveHistory('undo', 'redo'),
  redoGraph: () => moveHistory('redo', 'undo'),

  async finishCanvasWrites() {
    const savingEdits = state.graphHistory.pending > 0
    await Promise.all([writeQueue, waitForWrites()])
    if (savingEdits && state.saveStatus.phase === 'error') throw new Error(state.saveStatus.message)
  },

  updateNodePositions(positions) {
    return editGraph(async () => {
      const before = graphSnapshot()
      const edits = before.nodes
        .filter(node => positions.has(node.id))
        .map(node => ({ ...node, ...positions.get(node.id) }))
      if (edits.length) await api.updateNodePositions(edits)
      for (const fresh of edits) {
        const current = state.graph.nodes.find(node => node.id === fresh.id)
        if (current) Object.assign(current, fresh)
      }
    })
  },

  // ---------------------------------------------------------- 提示消息
  toast(type, message) {
    const id = ++toastSeq
    state.toasts.push({ id, type, message, text: message })
    setTimeout(() => {
      const idx = state.toasts.findIndex((t) => t.id === id)
      if (idx >= 0) state.toasts.splice(idx, 1)
    }, 3600)
    return id
  },

  dismissToast(id) {
    const idx = state.toasts.findIndex((t) => t.id === id)
    if (idx >= 0) state.toasts.splice(idx, 1)
  },

  // ---------------------------------------------------------- 初始化
  async init() {
    state.loading = true
    try {
      await actions.loadGraph()
      await Promise.all([actions.loadMedia(), actions.loadPaths(), actions.loadModels()])
      actions.checkHub()
      state.backendOnline = true
    } catch (err) {
      state.backendOnline = false
      actions.toast('error', err?.message || '初始化失败')
    } finally {
      state.loading = false
    }
  },

  async loadGraph() {
    const res = await api.getGraph()
    syncGraph(res?.data || res || {})
    return state.graph
  },

  async saveGraph() {
    state.saving = true
    try {
      await writeQueue
      const res = await api.saveGraph()
      const data = res?.data || {}
      if (data.warnings && Object.keys(data.warnings).length) {
        actions.toast('warn', data.warning_text || '画布已保存，但部分路径的连线不完整')
      } else {
        actions.toast('success', '画布已保存')
      }
      await actions.loadPaths()
      return res
    } catch (err) {
      actions.toast('error', `保存失败：${err?.message || err}`)
      throw err
    } finally {
      state.saving = false
    }
  },

  // ---------------------------------------------------------- 素材库
  async loadMedia() {
    const res = await api.listMedia()
    const list = res?.data || []
    state.media = Array.isArray(list) ? list : []
    return state.media
  },

  async uploadMedia(file) {
    const res = await api.uploadMedia(file)
    const item = res?.data || res
    // 直接插到列表最前面，避免用户等待整表刷新
    if (item?.filename && !state.media.some((m) => m.filename === item.filename)) {
      state.media.unshift(item)
    }
    return res
  },

  async deleteMedia(filename) {
    const res = await api.deleteMedia(filename)
    state.media = state.media.filter((m) => m.filename !== filename)
    return res
  },

  // ---------------------------------------------------------- 节点
  createNode(partial = {}) {
    return editGraph(async () => {
      const res = await api.createNode(partial)
      const node = res?.data || res
      if (node?.id) state.graph.nodes.push(node)
      return node
    })
  },

  updateNode(nodeId, patch = {}) {
    return editGraph(async () => {
      const node = state.graph.nodes.find((n) => n.id === nodeId)
      if (!node || Object.entries(patch).every(([key, value]) => node[key] === value)) return node
      try {
        const res = await api.updateNode(nodeId, patch)
        const response = res?.data || res
        const { affected_paths, ...fresh } = response
        Object.assign(node, fresh)
        if (affected_paths?.length) await actions.loadPaths()
        return node
      } catch (err) {
        actions.toast('error', `更新节点失败：${err?.message || err}`)
        throw err
      }
    })
  },

  acknowledgeNodeChange(nodeId) {
    // 知悉提醒不是内容编辑：进入自动保存队列，但不增加撤销/重做记录。
    return queueGraphWrite(async () => {
      const res = await api.acknowledgeNodeChange(nodeId)
      const fresh = res?.data || res
      const node = state.graph.nodes.find((n) => n.id === nodeId)
      if (node && fresh && typeof fresh === 'object') Object.assign(node, fresh)
      return fresh
    })
  },

  removeNode(nodeId) {
    return editGraph(async () => {
      const res = await api.deleteNode(nodeId)
      state.graph.nodes = state.graph.nodes.filter((n) => n.id !== nodeId)
      state.graph.edges = state.graph.edges.filter((e) => e.source !== nodeId && e.target !== nodeId)
      if (state.selectedNodeId === nodeId) state.selectedNodeId = ''
      if (!state.graph.edges.some((e) => e.id === state.selectedEdgeId)) state.selectedEdgeId = ''
      await actions.loadPaths()
      return res
    })
  },

  uploadScreenshot(nodeId, file) {
    return editGraph(async () => {
      const res = await api.uploadNodeScreenshot(nodeId, file)
      const data = res?.data || res
      const node = state.graph.nodes.find((n) => n.id === nodeId)
      if (node && data.node) Object.assign(node, data.node)
      if (data.affected_paths?.length) await actions.loadPaths()
      return res
    })
  },

  createNodeVariant(nodeId, variant) {
    return editGraph(async () => {
      const res = await api.createNodeVariant(nodeId, variant)
      const payload = res?.data || res
      const fresh = payload?.node || payload
      const node = state.graph.nodes.find((n) => n.id === nodeId)
      if (node && fresh && typeof fresh === 'object') Object.assign(node, fresh)
      await actions.loadPaths()
      return fresh
    })
  },

  updateNodeVariant(nodeId, variantId, variant) {
    return editGraph(async () => {
      const res = await api.updateNodeVariant(nodeId, variantId, variant)
      const payload = res?.data || res
      const fresh = payload?.node || payload
      const node = state.graph.nodes.find((n) => n.id === nodeId)
      if (node && fresh && typeof fresh === 'object') Object.assign(node, fresh)
      await actions.loadPaths()
      return fresh
    })
  },

  deleteNodeVariant(nodeId, variantId) {
    return editGraph(async () => {
      const res = await api.deleteNodeVariant(nodeId, variantId)
      const payload = res?.data || res
      const fresh = payload?.node || payload
      const node = state.graph.nodes.find((n) => n.id === nodeId)
      if (node && fresh && typeof fresh === 'object') Object.assign(node, fresh)
      else if (node) node.variants = (node.variants || []).filter((v) => v.id !== variantId)
      await actions.loadPaths()
      return fresh
    })
  },

  // ---------------------------------------------------------- 连线
  createEdge(edge) {
    return editGraph(async () => {
      const res = await api.createEdge(edge)
      const created = res?.data || res
      if (created?.id) state.graph.edges.push(created)
      return created
    })
  },

  removeEdge(edgeId) {
    return editGraph(async () => {
      const res = await api.deleteEdge(edgeId)
      state.graph.edges = state.graph.edges.filter((e) => e.id !== edgeId)
      if (state.selectedEdgeId === edgeId) state.selectedEdgeId = ''
      return res
    })
  },

  // ---------------------------------------------------------- 路径
  async loadPaths() {
    const res = await api.listPaths()
    const list = res?.data || []
    state.paths = Array.isArray(list) ? list : []
    // 以服务端列表为准同步新增、删除和状态；保留已有对象，供面板继续引用。
    // 保存画布也读取 graph.paths，不能只刷新已有条目的字段。
    const existing = new Map(state.graph.paths.map((p) => [p.id, p]))
    state.graph.paths = state.paths.map((p) => {
      const local = existing.get(p.id)
      return local ? Object.assign(local, p) : p
    })
    if (state.selectedPathId && !state.graph.paths.some((p) => p.id === state.selectedPathId)) {
      state.selectedPathId = ''
    }
    return state.paths
  },

  createPath(path) {
    return editGraph(async () => {
      const res = await api.createPath(path)
      const created = res?.data || res
      await actions.loadPaths()
      actions.selectPath(created.id)
      return created
    })
  },

  addPath(path) {
    return actions.createPath(path)
  },

  updatePath(pathId, patch) {
    return editGraph(async () => {
      const res = await api.updatePath(pathId, patch)
      if (res.data?.created_edge) state.graph.edges.push(res.data.created_edge)
      await actions.loadPaths()
      return res
    })
  },

  addPathStep(pathId, nodeId) {
    return editGraph(async () => {
      const res = await api.addPathStep(pathId, nodeId)
      if (res.data.created_edge) state.graph.edges.push(res.data.created_edge)
      await actions.loadPaths()
      return res
    })
  },

  removePath(pathId) {
    return editGraph(async () => {
      const res = await api.deletePath(pathId)
      await actions.loadPaths()
      if (state.selectedPathId === pathId) state.selectedPathId = ''
      return res
    })
  },

  async derivePaths(source, target) {
    const res = await api.derivePaths(source, target)
    return res?.data || []
  },

  // ---------------------------------------------------------- 渲染 / 导出 / 入库
  async renderPath(pathId) {
    const res = await api.renderPath(pathId)
    const data = res?.data || {}
    state.lastRender = { pathId, ...data }
    state.renderResult = state.lastRender
    state.render = state.lastRender
    await actions.loadPaths()
    actions.toast('success', '长图与步骤文档已生成')
    return state.lastRender
  },

  async exportPath(pathId) {
    const res = await api.exportPath(pathId)
    const data = res?.data || {}
    state.lastRender = { pathId, ...data }
    state.renderResult = state.lastRender
    state.render = state.lastRender
    return state.lastRender
  },

  async publishPath(pathId) {
    const res = await api.publishPath(pathId)
    const data = res?.data || {}
    state.lastRender = { pathId, ...data }
    state.renderResult = state.lastRender
    state.render = state.lastRender
    await actions.loadPaths()
    actions.toast('success', data.message || '已推送到知识库')
    return data
  },

  // ---------------------------------------------------------- 知识库
  async checkHub() {
    try {
      const res = await api.hubStatus()
      const data = res?.data || {}
      state.hub.loggedIn = !!data.logged_in
      state.hub.username = data.username || ''
      state.hub.message = data.logged_in ? '知识库已连接' : '知识库未登录'
    } catch (err) {
      state.hub.loggedIn = false
      state.hub.message = err?.message || '知识库未连接'
    }
    return state.hub
  },

  async loginHub(username, password) {
    const res = await api.hubLogin(username, password)
    await actions.checkHub()
    actions.toast('success', '已登录知识库')
    return res
  },

  async loadModels() {
    try {
      const res = await api.models()
      const catalog = res?.data || {}
      state.models = actions.normalizeModels(catalog)
    } catch (err) {
      state.models = []
    }
    return state.models
  },

  /**
   * 知识库型号库有两种可能形状：
   *   1) { "扫地机": ["H5", "H6"], ... }          —— 知识库接口原样返回的字典
   *   2) [ { category: "扫地机", models: [...] } ] —— 前端下拉框用的列表
   * 统一转成第 2 种，组件里就不用再判断。
   */
  normalizeModels(catalog) {
    if (!catalog || typeof catalog !== 'object') return []
    if (Array.isArray(catalog)) {
      return catalog
        .map((entry) => ({
          category: entry?.category || entry?.name || '',
          models: Array.isArray(entry?.models) ? entry.models : [],
        }))
        .filter((entry) => entry.category)
    }
    return Object.entries(catalog).map(([category, models]) => ({
      category,
      models: Array.isArray(models) ? models : [],
    }))
  },

  // ---------------------------------------------------------- 选择
  selectNode(id) {
    state.selectedNodeId = id || ''
    if (id) state.selectedEdgeId = ''
  },

  selectEdge(id) {
    state.selectedEdgeId = id || ''
    if (id) state.selectedNodeId = ''
  },

  selectPath(id) {
    state.selectedPathId = id || ''
  },
}

export default { state, actions }
