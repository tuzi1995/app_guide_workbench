// 型号差异只覆盖显式填写的内容；未配置型号或未命中变体时使用节点默认内容。
const CONTENT_FIELDS = ['screenshot', 'action', 'description']

export function variantForModel(node, model) {
  if (!node || !model || !Array.isArray(node.variants)) return null
  return node.variants.find((variant) =>
    Array.isArray(variant?.model_ids) && variant.model_ids.includes(model)) || null
}

export function resolveNodeForModel(node, model = '') {
  if (!node) return null
  const variant = variantForModel(node, model)
  if (!variant) return { ...node, active_variant_id: '', uses_model_variant: false }

  const resolved = { ...node }
  for (const field of CONTENT_FIELDS) {
    if (variant[field] !== undefined && variant[field] !== null) {
      resolved[field] = variant[field]
    }
  }
  if (variant.screenshot) {
    resolved.screenshot_version = variant.screenshot_version || 1
    resolved.changed = Boolean(variant.changed)
    resolved.diff_ratio = Number(variant.diff_ratio || 0)
  }
  resolved.active_variant_id = variant.id || ''
  resolved.uses_model_variant = true
  return resolved
}

// path.current_output 是后端按当前 product_name 派生的视图；top-level 字段仍保留默认内容。
export function outputForPath(path) {
  if (!path) return null
  if (path.current_output && typeof path.current_output === 'object') return path.current_output
  return {
    model: path.product_name || '',
    annotations: path.annotations || {},
    annotation_invalidated_nodes: path.annotation_invalidated_nodes || [],
    annotations_stale: Boolean(path.annotations_stale),
    kb_wiki_id: path.kb_wiki_id || path.id,
    stale: Boolean(path.stale),
    render_version: path.render_version || 0,
    rendered_at: path.rendered_at || null,
    long_image_url: path.long_image_url || '',
    kb_published_at: path.kb_published_at || null,
    kb_published_version: path.kb_published_version || 0,
    kb_published_result: path.kb_published_result || null,
  }
}
