import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { beforeEach, test } from 'node:test'

const storeUrl = new URL('../src/store.js', import.meta.url).href
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL === storeUrl && specifier === './api') specifier = './api.js'
    return nextResolve(specifier, context)
  },
})
const { actions, state } = await import(storeUrl)

const flush = () => new Promise((resolve) => setImmediate(resolve))

beforeEach(() => {
  state.graph = {
    title: '测试画布',
    nodes: [{ id: 'n1', title: '原节点', screenshot: 'old.png' }],
    edges: [],
    paths: [],
  }
  state.graphHistory = { undo: [], redo: [], busy: false, pending: 0 }
  state.saveStatus = { phase: 'idle', message: '画布更改会自动保存' }
  state.saving = false
  state.toasts = []
})

test('自动保存状态覆盖进行中，并在整批写入结束后变为已保存', async () => {
  let release
  const pending = new Promise((resolve) => { release = resolve })
  global.fetch = async () => {
    await pending
    return Response.json({ id: 'n1', title: '新标题', screenshot: 'old.png' })
  }

  const updating = actions.updateNode('n1', { title: '新标题' })
  await flush()
  assert.equal(state.saveStatus.phase, 'saving')
  assert.equal(state.graphHistory.pending, 1)

  release()
  await updating
  await flush()
  assert.equal(state.saveStatus.phase, 'saved')
  assert.equal(state.saveStatus.message, '画布更改已自动保存')
  assert.equal(state.graphHistory.pending, 0)
})

test('自动保存失败会保留错误，下一批编辑成功后才恢复', async () => {
  global.fetch = async () => Response.json(
    { success: false, message: '磁盘写入失败' },
    { status: 500 },
  )
  await assert.rejects(actions.updateNode('n1', { title: '失败标题' }))
  await flush()
  assert.equal(state.saveStatus.phase, 'error')
  assert.match(state.saveStatus.message, /自动保存失败/)
  assert.equal(state.graphHistory.pending, 0)

  global.fetch = async () => Response.json({ id: 'n1', title: '恢复成功', screenshot: 'old.png' })
  await actions.updateNode('n1', { title: '恢复成功' })
  await flush()
  assert.equal(state.saveStatus.phase, 'saved')
  assert.equal(state.saveStatus.message, '画布更改已自动保存')
})
