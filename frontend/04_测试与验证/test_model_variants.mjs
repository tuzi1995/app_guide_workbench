import test from 'node:test'
import assert from 'node:assert/strict'
import { outputForPath, resolveNodeForModel, variantForModel } from '../src/modelVariants.js'

const node = {
  id: 'n1', title: '设备列表', screenshot: 'default.png', action: '默认操作',
  description: '默认备注', changed: true, diff_ratio: 0.4, screenshot_version: 3,
  variants: [
    { id: 'v1', model_ids: ['A', 'B'], screenshot: 'ab.png', screenshot_version: 2 },
    { id: 'v2', model_ids: ['C'], action: 'C 专用操作', description: '' },
  ],
}

test('型号未配置或没有命中时使用默认内容', () => {
  for (const model of ['', '未知']) {
    const resolved = resolveNodeForModel(node, model)
    assert.equal(resolved.screenshot, 'default.png')
    assert.equal(resolved.action, '默认操作')
    assert.equal(resolved.uses_model_variant, false)
  }
  assert.equal(variantForModel(node, ''), null)
})

test('多个型号共享截图变体且未写字段继承默认内容', () => {
  for (const model of ['A', 'B']) {
    const resolved = resolveNodeForModel(node, model)
    assert.equal(resolved.screenshot, 'ab.png')
    assert.equal(resolved.action, '默认操作')
    assert.equal(resolved.description, '默认备注')
    assert.equal(resolved.screenshot_version, 2)
    assert.equal(resolved.changed, false)
    assert.equal(resolved.active_variant_id, 'v1')
  }
})

test('操作变体支持空备注覆盖且保留默认截图', () => {
  const resolved = resolveNodeForModel(node, 'C')
  assert.equal(resolved.screenshot, 'default.png')
  assert.equal(resolved.action, 'C 专用操作')
  assert.equal(resolved.description, '')
  assert.equal(resolved.screenshot_version, 3)
  assert.equal(resolved.changed, true)
})

test('路径优先使用后端当前型号输出并兼容旧数据', () => {
  const legacy = { id: 'p1', annotations: { n1: [] }, render_version: 2, kb_wiki_id: 'wiki' }
  assert.equal(outputForPath(legacy).render_version, 2)
  assert.equal(outputForPath(legacy).kb_wiki_id, 'wiki')
  const current = { ...legacy, current_output: { model: 'A', render_version: 7, annotations: { n1: [{ type: 'rect' }] } } }
  assert.equal(outputForPath(current).render_version, 7)
  assert.equal(outputForPath(current).model, 'A')
  assert.equal(outputForPath(current).annotations.n1.length, 1)
  assert.equal(current.render_version, 2)
})
