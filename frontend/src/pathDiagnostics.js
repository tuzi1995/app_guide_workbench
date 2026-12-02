/** 检查功能路径能否完整呈现并供用户执行。 */
export function diagnoseGraph(graph = {}) {
  const nodes = graph.nodes || []
  const edges = graph.edges || []
  const paths = graph.paths || []
  const nodeById = new Map(nodes.map((node) => [node.id, node]))
  const edgePairs = new Set(edges.map((edge) => `${edge.source}\u0000${edge.target}`))
  const usedNodeIds = new Set()
  const issues = []

  for (const path of paths) {
    const nodeIds = path.node_ids || []
    const pathName = path.title || path.id || '未命名路径'
    const addIssue = (severity, code, message, nodeId = '') => {
      issues.push({ severity, code, message, pathId: path.id || '', pathName, nodeId })
    }

    if (!nodeIds.length) addIssue('error', 'empty-path', '路径还没有步骤')
    if (path.stale) addIssue('warning', 'stale-path', '路径内容有修改，尚未重新生成')

    const invalidatedAnnotations = new Set(path.annotation_invalidated_nodes || [])
    for (let index = 0; index < nodeIds.length; index += 1) {
      const nodeId = nodeIds[index]
      usedNodeIds.add(nodeId)
      const node = nodeById.get(nodeId)
      if (!node) {
        addIssue('error', 'missing-node', `第 ${index + 1} 步引用的节点已不存在` , nodeId)
        continue
      }

      if (!node.screenshot) {
        addIssue('warning', 'missing-screenshot', `第 ${index + 1} 步「${node.title || nodeId}」没有截图`, nodeId)
      }
      if (!String(node.action || '').trim()) {
        addIssue('warning', 'missing-action', `第 ${index + 1} 步「${node.title || nodeId}」没有操作说明`, nodeId)
      }
      if (invalidatedAnnotations.has(nodeId)) {
        addIssue('warning', 'stale-annotation', `第 ${index + 1} 步「${node.title || nodeId}」的标注需要重新检查`, nodeId)
      }
      if (index > 0 && nodeById.has(nodeIds[index - 1])
          && !edgePairs.has(`${nodeIds[index - 1]}\u0000${nodeId}`)) {
        addIssue('error', 'missing-edge', `第 ${index} 步到第 ${index + 1} 步之间缺少连线`, nodeId)
      }
      if (nodeIds.indexOf(nodeId) !== index) {
        addIssue('error', 'duplicate-step', `节点「${node.title || nodeId}」在路径中重复出现`, nodeId)
      }
    }
  }

  for (const node of nodes) {
    if (!usedNodeIds.has(node.id)) {
      issues.push({
        severity: 'warning',
        code: 'unused-node',
        message: `节点「${node.title || node.id}」尚未加入任何路径`,
        pathId: '',
        pathName: '',
        nodeId: node.id,
      })
    }
  }

  return issues
}
