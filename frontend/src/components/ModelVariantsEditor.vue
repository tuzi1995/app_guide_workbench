<script setup>
import { computed, ref, watch } from 'vue'
import { actions } from '../store'

defineOptions({ name: 'ModelVariantsEditor' })

const props = defineProps({
  node: { type: Object, required: true },
  models: { type: Array, default: () => [] },
  currentModel: { type: String, default: '' },
})

const drafts = ref([])
const busyKey = ref('')
let draftSeq = 0

const modelGroups = computed(() => {
  const groups = props.models.map((group) => ({
    category: group.category || '其他',
    models: [...new Set(group.models || [])],
  }))
  const known = new Set(groups.flatMap((group) => group.models))
  const extra = new Set()
  if (props.currentModel && !known.has(props.currentModel)) extra.add(props.currentModel)
  for (const variant of props.node.variants || []) {
    for (const model of variant.model_ids || []) if (!known.has(model)) extra.add(model)
  }
  if (extra.size) groups.push({ category: '路径中已有型号', models: [...extra] })
  return groups
})

function makeDraft(variant = {}) {
  const screenshot = variant.screenshot || ''
  return {
    _key: variant.id || `new-${++draftSeq}`,
    id: variant.id || '',
    model_ids: [...(variant.model_ids || [])],
    screenshot,
    action: variant.action ?? '',
    description: variant.description ?? '',
    changed: !!variant.changed,
    diff_ratio: variant.diff_ratio || 0,
    _overrideScreenshot: !!screenshot,
    _overrideAction: variant.action !== null && variant.action !== undefined,
    _overrideDescription: variant.description !== null && variant.description !== undefined,
    _file: null,
  }
}

watch(
  () => [props.node.id, props.node.variants],
  () => { drafts.value = (props.node.variants || []).map(makeDraft) },
  { immediate: true },
)

function addVariant() {
  const draft = makeDraft()
  if (props.currentModel && !modelUsedByOther(props.currentModel, draft._key)) {
    draft.model_ids = [props.currentModel]
  }
  drafts.value.push(draft)
}

function modelUsedByOther(model, key) {
  const draft = drafts.value.find((item) => item._key === key)
  return (props.node.variants || []).some((variant) =>
    variant.id !== draft?.id && (variant.model_ids || []).includes(model))
}

function variantName(draft) {
  return draft.model_ids.length ? draft.model_ids.join('、') : '选择适用型号'
}

function shotUrl(name) {
  if (!name) return ''
  if (/^(https?:|data:|blob:)/i.test(name) || name.startsWith('/')) return name
  return `/media/${name}`
}

function pickScreenshot(draft, event) {
  const file = event.target.files?.[0]
  if (!file) return
  draft._file = file
  draft._overrideScreenshot = true
}

async function saveDraft(draft) {
  if (busyKey.value) return
  if (!draft.model_ids.length) {
    actions.toast('error', '请至少选择一个适用型号')
    return
  }
  if (draft._overrideScreenshot && !draft.screenshot && !draft._file) {
    actions.toast('error', '请选择型号专用截图，或取消覆盖默认截图')
    return
  }
  busyKey.value = draft._key
  try {
    let screenshot = draft.screenshot || null
    if (draft._file) {
      const uploaded = await actions.uploadMedia(draft._file)
      const item = uploaded?.data || uploaded
      if (!item?.filename) throw new Error('截图上传后没有返回文件名')
      screenshot = item.filename
    }
    const payload = {
      model_ids: [...draft.model_ids],
      screenshot: draft._overrideScreenshot ? screenshot : null,
      action: draft._overrideAction ? draft.action : null,
      description: draft._overrideDescription ? draft.description : null,
    }
    if (draft.id) await actions.updateNodeVariant(props.node.id, draft.id, payload)
    else await actions.createNodeVariant(props.node.id, payload)
    actions.toast('success', `已保存 ${variantName(draft)} 的节点差异`)
  } catch (err) {
    actions.toast('error', `保存型号差异失败：${err?.message || err}`)
  } finally {
    busyKey.value = ''
  }
}

async function removeDraft(draft) {
  if (!draft.id) {
    drafts.value = drafts.value.filter((item) => item._key !== draft._key)
    return
  }
  if (!window.confirm(`删除「${variantName(draft)}」的节点差异？这些型号将恢复使用默认内容，已生成的其它型号结果不会被删除。`)) return
  busyKey.value = draft._key
  try {
    await actions.deleteNodeVariant(props.node.id, draft.id)
    actions.toast('success', '型号差异已删除，相关路径已标记为需重新生成')
  } catch (err) {
    actions.toast('error', `删除型号差异失败：${err?.message || err}`)
  } finally {
    busyKey.value = ''
  }
}
</script>

<template>
  <section class="mve">
    <header class="mve-head">
      <div>
        <h3>型号差异</h3>
        <p>当前路径：{{ currentModel || '默认内容（未指定型号）' }}</p>
      </div>
      <button class="btn" type="button" :disabled="!!busyKey" @click="addVariant">+ 添加差异</button>
    </header>

    <p class="mve-intro">没有命中差异配置的型号会继续使用上面的默认内容。</p>
    <p v-if="!drafts.length" class="mve-empty">这个节点还没有型号专用内容。</p>

    <details v-for="draft in drafts" :key="draft._key" class="mve-item" :open="!draft.id">
      <summary>
        <span>{{ variantName(draft) }}</span>
        <span v-if="currentModel && draft.model_ids.includes(currentModel)" class="mve-current">当前型号</span>
      </summary>

      <div class="mve-body">
        <div class="mve-field">
          <label>适用型号</label>
          <div class="mve-models">
            <fieldset v-for="group in modelGroups" :key="group.category">
              <legend>{{ group.category }}</legend>
              <label v-for="model in group.models" :key="model" class="mve-model">
                <input
                  v-model="draft.model_ids"
                  type="checkbox"
                  :value="model"
                  :disabled="modelUsedByOther(model, draft._key) || !!busyKey"
                />
                <span>{{ model }}</span>
              </label>
            </fieldset>
            <p v-if="!modelGroups.length" class="mve-empty">型号库暂不可用，请先恢复知识库型号配置。</p>
          </div>
        </div>

        <div class="mve-field">
          <label class="mve-switch">
            <input v-model="draft._overrideScreenshot" type="checkbox" />
            使用型号专用截图
          </label>
          <template v-if="draft._overrideScreenshot">
            <img v-if="draft.screenshot" class="mve-shot" :src="shotUrl(draft.screenshot)" alt="型号专用截图" />
            <p v-if="draft._file" class="mve-file">待上传：{{ draft._file.name }}</p>
            <input type="file" accept="image/*" @change="pickScreenshot(draft, $event)" />
          </template>
          <p v-else class="mve-hint">继承默认截图：{{ node.screenshot || '暂无' }}</p>
          <p v-if="draft.changed" class="mve-changed">专用截图有更新，差异度 {{ Math.round((draft.diff_ratio || 0) * 100) }}%。</p>
        </div>

        <div class="mve-field">
          <label class="mve-switch">
            <input v-model="draft._overrideAction" type="checkbox" />
            覆盖默认操作说明
          </label>
          <textarea
            v-if="draft._overrideAction"
            v-model="draft.action"
            rows="3"
            placeholder="这些型号专用的操作说明"
          ></textarea>
        </div>

        <div class="mve-field">
          <label class="mve-switch">
            <input v-model="draft._overrideDescription" type="checkbox" />
            覆盖默认备注
          </label>
          <textarea
            v-if="draft._overrideDescription"
            v-model="draft.description"
            rows="2"
            placeholder="留空则显式清除这些型号的备注"
          ></textarea>
        </div>

        <div class="mve-actions">
          <button class="btn btn-primary" type="button" :disabled="!!busyKey" @click="saveDraft(draft)">
            {{ busyKey === draft._key ? '保存中…' : draft.id ? '保存此差异' : '创建差异' }}
          </button>
          <button class="btn btn-danger" type="button" :disabled="!!busyKey" @click="removeDraft(draft)">
            {{ draft.id ? '删除差异' : '取消' }}
          </button>
        </div>
      </div>
    </details>
  </section>
</template>

<style scoped>
.mve { display: flex; flex-direction: column; gap: 10px; padding-top: 14px; border-top: 1px solid #e5e8ec; }
.mve-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.mve-head h3 { margin: 0; font-size: 14px; }
.mve-head p { margin: 3px 0 0; color: #687384; font-size: 11px; }
.mve-intro, .mve-hint, .mve-file, .mve-changed { margin: 0; color: #687384; font-size: 11px; }
.mve-changed { color: #8a5500; }
.mve-empty { margin: 0; padding: 10px; border-radius: 8px; background: #f7f8fa; color: #687384; font-size: 12px; }
.mve-item { overflow: hidden; border: 1px solid #e5e8ec; border-radius: 9px; background: #fff; }
.mve-item summary { display: flex; align-items: center; gap: 8px; padding: 9px 10px; cursor: pointer; font-size: 12px; font-weight: 600; }
.mve-item summary > span:first-child { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mve-current { flex: none; margin-left: auto; padding: 1px 6px; border-radius: 10px; background: #edf4ff; color: #2b6cff; font-size: 10px; }
.mve-body { display: flex; flex-direction: column; gap: 12px; padding: 12px 10px; border-top: 1px solid #eef0f3; }
.mve-field { display: flex; flex-direction: column; gap: 6px; font-size: 12px; }
.mve-models { max-height: 180px; overflow-y: auto; padding: 6px 8px; border: 1px solid #e5e8ec; border-radius: 8px; }
.mve-models fieldset { margin: 0 0 6px; padding: 0; border: 0; }
.mve-models legend { padding: 4px 0; color: #687384; font-size: 11px; }
.mve-model, .mve-switch { display: flex; align-items: center; gap: 6px; cursor: pointer; }
.mve-model { padding: 3px 0; }
.mve-models input, .mve-switch input { margin: 0; }
.mve-shot { width: 88px; max-height: 150px; object-fit: contain; border: 1px solid #e5e8ec; border-radius: 6px; background: #f0f2f5; }
.mve-field textarea { width: 100%; box-sizing: border-box; resize: vertical; border: 1px solid #dfe3e8; border-radius: 8px; padding: 7px 9px; font: inherit; }
.mve-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.btn { border: 1px solid #dfe3e8; border-radius: 8px; padding: 6px 10px; background: #fff; color: #344054; cursor: pointer; font-size: 12px; }
.btn:disabled { opacity: .55; cursor: not-allowed; }
.btn-primary { border-color: #2b6cff; background: #2b6cff; color: #fff; }
.btn-danger { color: #c0392b; }
</style>
