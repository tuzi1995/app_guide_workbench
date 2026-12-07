<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { state, actions } from '../store'
import * as apiNamespace from '../api'

defineOptions({ name: 'MaterialPool' })

// api.js 的导出形态（具名导出 `api` / default 对象 / 散函数）由后端同学最终决定，
// 这里按优先级依次探测，避免因为导出风格不同导致整页白屏。
const api =
  apiNamespace.default && typeof apiNamespace.default.deleteMedia === 'function'
    ? apiNamespace.default
    : apiNamespace.api && typeof apiNamespace.api.deleteMedia === 'function'
      ? apiNamespace.api
      : apiNamespace

const media = computed(() => state.media || [])
const searchText = ref('')
const usageFilter = ref('all')
const filteredMedia = computed(() => {
  const query = searchText.value.trim().toLocaleLowerCase()
  return media.value.filter((item) => {
    const matchesName = !query || item.filename.toLocaleLowerCase().includes(query)
    const inUse = Number(item.reference_count || 0) > 0 || Number(item.previous_reference_count || 0) > 0
    return matchesName && (usageFilter.value === 'all'
      || (usageFilter.value === 'used' ? inUse : !inUse))
  })
})
const uploading = ref(false)
const dragOver = ref(false)
const fileInput = ref(null)
const previewItem = ref(null)
const previewDialog = ref(null)
const replacing = ref(false)
const previewTarget = computed(() =>
  (state.graph?.nodes || []).find((node) => node.id === state.selectedNodeId) || null)
const previewAlreadyUsed = computed(() =>
  !!previewTarget.value && previewTarget.value.screenshot === previewItem.value?.filename)
// 记录最近一次 dragstart 的时间，用来区分「拖拽」和「点击」两种手势：
// 拖完松手浏览器还会补一个 click，如果不加判断就会误打开素材预览。
let lastDragAt = 0
// dragenter/dragleave 在子元素之间来回冒泡，用计数器判断是否真的离开了拖拽区
let dragDepth = 0

/** 把媒体文件名转换成可访问的 URL；已经是完整地址的直接原样返回 */
function mediaUrl(name) {
  if (!name) return ''
  if (/^(https?:|data:|blob:)/i.test(name)) return name
  if (name.startsWith('/media/')) return name
  return `/media/${name}`
}

/** 只在确实拖入了「文件」时才当作上传，拖拽我们自己的缩略图不应触发上传 */
function hasFiles(event) {
  const types = event.dataTransfer?.types
  return !!types && Array.from(types).includes('Files')
}

function pickFile() {
  fileInput.value?.click()
}

async function uploadFiles(fileList) {
  const files = Array.from(fileList || []).filter((f) => f && f.type.startsWith('image/'))
  if (!files.length) {
    actions.toast('error', '请选择图片文件（PNG / JPG）')
    return
  }
  uploading.value = true
  try {
    for (const file of files) {
      // 契约：actions.uploadMedia(file) 返回新素材对象
      const res = await actions.uploadMedia(file)
      const item = res?.data || res
      // 如果 store 没有自动把新素材塞进 state.media，这里兜底刷一次列表
      if (item?.filename && !media.value.some((m) => m.filename === item.filename)) {
        actions.loadMedia?.()
      }
    }
    actions.toast('success', `已上传 ${files.length} 张截图`)
  } catch (err) {
    actions.toast('error', `上传失败：${err?.message || err}`)
  } finally {
    uploading.value = false
  }
}

function onPick(event) {
  const input = event.target
  uploadFiles(input.files)
  // 重置 value，否则连续选同一个文件不会触发 change
  input.value = ''
}

function onDragEnter(event) {
  if (!hasFiles(event)) return
  dragDepth += 1
  dragOver.value = true
}

function onDragOver(event) {
  if (!hasFiles(event)) return
  event.dataTransfer.dropEffect = 'copy'
  dragOver.value = true
}

function onDragLeave() {
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) dragOver.value = false
}

function onDrop(event) {
  if (!hasFiles(event)) return
  dragDepth = 0
  dragOver.value = false
  uploadFiles(event.dataTransfer.files)
}

/**
 * 复制截图后在页面任意非编辑区域按 Cmd/Ctrl+V，直接上传到素材池。
 * 正在输入框里粘贴文字时不拦截浏览器默认行为；剪贴板没有图片时也照常放行。
 */
function onPaste(event) {
  const target = event.target
  const isEditing = target instanceof Element
    && !!target.closest('input, textarea, [contenteditable="true"]')
  if (isEditing) return

  const items = Array.from(event.clipboardData?.items || [])
  const files = items
    .filter((item) => item.kind === 'file' && item.type.startsWith('image/'))
    .map((item) => item.getAsFile())
    .filter(Boolean)
  if (!files.length) return

  event.preventDefault()
  const now = new Date()
  const stamp = [
    now.getFullYear(),
    String(now.getMonth() + 1).padStart(2, '0'),
    String(now.getDate()).padStart(2, '0'),
    '_',
    String(now.getHours()).padStart(2, '0'),
    String(now.getMinutes()).padStart(2, '0'),
    String(now.getSeconds()).padStart(2, '0'),
  ].join('')
  const namedFiles = files.map((file, index) => {
    const extension = (file.type.split('/')[1] || 'png').replace('jpeg', 'jpg')
    return new File([file], `粘贴截图_${stamp}_${index + 1}.${extension}`, {
      type: file.type,
      lastModified: Date.now(),
    })
  })
  uploadFiles(namedFiles)
}

onMounted(() => window.addEventListener('paste', onPaste))
onBeforeUnmount(() => window.removeEventListener('paste', onPaste))

/** 缩略图拖到画布：写约定好的自定义 MIME，画布那边监听 drop 后能直接拿到文件名 */
function onDragStart(event, item) {
  lastDragAt = Date.now()
  const payload = {
    filename: item.filename,
    url: item.url || mediaUrl(item.filename),
    title: '',
    action: '',
  }
  const transfer = event.dataTransfer
  if (!transfer) {
    actions.toast('error', '浏览器没有启动拖拽，请刷新页面后重试')
    return
  }
  transfer.effectAllowed = 'copy'
  transfer.setData('application/x-app-shot', JSON.stringify(payload))
  // 有些浏览器要求必须 setData 至少一种文本类型才允许拖拽
  transfer.setData('text/plain', item.filename)
  // 直接显示当前缩略图的拖动影像，让拖拽开始时有明确反馈。
  const image = event.currentTarget?.querySelector?.('img')
  if (image && typeof transfer.setDragImage === 'function') {
    try {
      const rect = image.getBoundingClientRect()
      transfer.setDragImage(image, rect.width / 2, rect.height / 2)
    } catch (err) { /* 图片尚未完成解码时不影响拖放数据 */ }
  }
}

function onDragEnd() {
  lastDragAt = Date.now()
}

watch(previewItem, async (item) => {
  if (!item) return
  await nextTick()
  if (previewDialog.value && !previewDialog.value.open) previewDialog.value.showModal()
})

/** 点击缩略图只打开预览；替换截图必须由用户在预览里明确确认。 */
function onThumbClick(item) {
  if (Date.now() - lastDragAt < 300) return // 刚刚拖拽过，忽略这次 click
  previewItem.value = item
}

function closePreview() {
  if (replacing.value) return
  previewItem.value = null
}

async function replacePreview() {
  const item = previewItem.value
  const target = previewTarget.value
  if (!item || !target || previewAlreadyUsed.value || replacing.value) return
  replacing.value = true
  try {
    await actions.updateNode(target.id, { screenshot: item.filename })
    actions.toast('success', `已将「${target.title || '未命名节点'}」的截图替换`)
    previewItem.value = null
  } catch (err) {
    // store 已提示失败并回滚节点，保留预览方便用户重试或关闭。
  } finally {
    replacing.value = false
  }
}

async function onDelete(item) {
  if (!window.confirm(`确认删除素材「${item.filename}」？该操作不可恢复。`)) return
  try {
    await api.deleteMedia(item.filename)
    actions.loadMedia?.()
    actions.toast('success', '素材已删除')
  } catch (err) {
    actions.toast('error', `删除失败：${err?.message || err}`)
  }
}
</script>

<template>
  <section class="material-pool">
    <header class="mp-head">
      <h2>截图素材池</h2>
      <span class="mp-count">{{ media.length }} 张</span>
    </header>

    <div class="mp-filters">
      <input v-model="searchText" type="search" placeholder="搜索文件名" aria-label="搜索素材文件名" />
      <select v-model="usageFilter" aria-label="按使用状态筛选">
        <option value="all">全部素材</option>
        <option value="used">已被引用</option>
        <option value="unused">未被引用</option>
      </select>
    </div>

    <div class="mp-actions">
      <button class="btn btn-primary" type="button" :disabled="uploading" @click="pickFile">
        {{ uploading ? '上传中…' : '上传截图' }}
      </button>
      <input
        ref="fileInput"
        class="hidden-input"
        type="file"
        accept="image/*"
        multiple
        @change="onPick"
      />
    </div>

    <div
      class="mp-drop"
      :class="{ 'is-over': dragOver }"
      @dragenter.prevent="onDragEnter"
      @dragover.prevent="onDragOver"
      @dragleave.prevent="onDragLeave"
      @drop.prevent="onDrop"
    >
      <p class="mp-drop-title">拖拽图片到这里，或直接粘贴截图</p>
      <p class="mp-drop-hint">复制截图后按 Cmd / Ctrl + V，也支持一次拖入多张</p>
    </div>

    <p v-if="!media.length" class="mp-empty">素材池还是空的，先上传几张截图吧。</p>
    <p v-else class="mp-interaction-hint">单击预览素材，拖到画布可新建节点</p>

    <ul v-if="media.length && filteredMedia.length" class="mp-grid">
      <li
        v-for="item in filteredMedia"
        :key="item.filename"
        class="mp-cell"
      >
        <div class="mp-thumb">
          <button
            class="mp-thumb-preview"
            type="button"
            draggable="true"
            @dragstart="onDragStart($event, item)"
            @dragend="onDragEnd"
            :aria-label="`预览素材 ${item.filename}`"
            :title="`预览 ${item.filename}`"
            @click="onThumbClick(item)"
          >
            <img :src="item.url || mediaUrl(item.filename)" :alt="item.title || item.filename" loading="lazy" draggable="false" />
          </button>
          <button
            class="mp-del"
            type="button"
            :title="`删除素材 ${item.filename}`"
            :aria-label="`删除素材 ${item.filename}`"
            @click.stop="onDelete(item)"
          >
            ×
          </button>
        </div>
        <span class="mp-name" :title="item.filename">{{ item.filename }}</span>
        <span class="mp-usage" :title="(item.references || []).map(ref => `${ref.project} · ${ref.node}`).join('\n')">
          {{ Number(item.reference_count || 0) ? `使用中 · ${item.reference_count}` :
             Number(item.previous_reference_count || 0) ? `旧截图 · ${item.previous_reference_count}` : '未引用' }}
        </span>
      </li>
    </ul>
    <p v-else-if="media.length" class="mp-empty">没有符合条件的截图。</p>

    <dialog
      v-if="previewItem"
      ref="previewDialog"
      class="mp-preview"
      aria-labelledby="mp-preview-title"
      :aria-busy="replacing"
      @cancel.prevent="closePreview"
    >
      <div class="mp-preview-head">
        <div>
          <h3 id="mp-preview-title">素材预览</h3>
          <p class="mp-preview-file" :title="previewItem.filename">{{ previewItem.filename }}</p>
        </div>
        <button class="mp-preview-close" type="button" aria-label="关闭素材预览" :disabled="replacing" @click="closePreview">×</button>
      </div>
      <div class="mp-preview-image">
        <img :src="previewItem.url || mediaUrl(previewItem.filename)" :alt="previewItem.title || previewItem.filename" />
      </div>
      <div class="mp-preview-footer">
        <div class="mp-preview-copy">
          <p v-if="previewTarget" class="mp-preview-target">
            替换目标：<strong>{{ previewTarget.title || '未命名节点' }}</strong>
          </p>
          <p v-else class="mp-preview-target">尚未选中节点；也可以关闭预览后把素材拖到画布新建节点。</p>
          <p v-if="previewAlreadyUsed" class="mp-preview-note">当前节点已经使用这张截图。</p>
        </div>
        <div class="mp-preview-actions">
          <button class="btn" type="button" :disabled="replacing" @click="closePreview">关闭</button>
          <button
            class="btn btn-primary"
            type="button"
            :disabled="!previewTarget || previewAlreadyUsed || replacing"
            :title="!previewTarget ? '请先在画布上选中一个节点' : ''"
            @click="replacePreview"
          >
            {{ replacing ? '替换中…' : previewAlreadyUsed ? '当前节点已使用此图' : '替换当前节点截图' }}
          </button>
        </div>
      </div>
    </dialog>
  </section>
</template>

<style scoped>
.material-pool {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px;
  text-align: left;
  color: #1f2430;
  font-size: 14px;
  line-height: 1.5;
  height: 100%;
  min-height: 0;
  overflow: hidden;
}

.mp-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex: none;
}

.mp-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: #1f2430;
}

.mp-count {
  font-size: 12px;
  color: #8a9099;
}

.mp-filters {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 110px;
  gap: 8px;
  flex: none;
}

.mp-filters input,
.mp-filters select {
  min-width: 0;
  border: 1px solid #dfe3e8;
  border-radius: 8px;
  padding: 7px 9px;
  background: #fff;
  color: #1f2430;
  font-size: 12px;
}

.mp-actions {
  display: flex;
  gap: 8px;
  flex: none;
}

.btn {
  border: 1px solid #dfe3e8;
  background: #fff;
  color: #1f2430;
  border-radius: 8px;
  padding: 7px 12px;
  font-size: 13px;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s, color 0.15s;
}

.btn:hover:not(:disabled) {
  border-color: #2b6cff;
  color: #2b6cff;
}

.btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.btn-primary {
  background: #2b6cff;
  border-color: #2b6cff;
  color: #fff;
}

.btn-primary:hover:not(:disabled) {
  background: #1f5ae0;
  border-color: #1f5ae0;
  color: #fff;
}

.hidden-input {
  display: none;
}

.mp-drop {
  border: 1px dashed #c9d0da;
  border-radius: 10px;
  background: #fafbfc;
  padding: 14px 10px;
  text-align: center;
  transition: border-color 0.15s, background 0.15s;
  flex: none;
}

.mp-drop.is-over {
  border-color: #2b6cff;
  background: #f2f6ff;
}

.mp-drop-title {
  margin: 0;
  font-size: 13px;
  color: #4a5160;
}

.mp-drop-hint {
  margin: 4px 0 0;
  font-size: 12px;
  color: #9aa1ab;
}

.mp-empty {
  margin: 0;
  font-size: 13px;
  color: #687384;
}

.mp-interaction-hint {
  flex: none;
  margin: -4px 0 0;
  color: #687384;
  font-size: 11px;
}

.mp-grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(92px, 1fr));
  gap: 10px;
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  align-content: start;
}

.mp-cell {
  cursor: grab;
  border-radius: 8px;
  padding: 4px;
  transition: background 0.15s;
}

.mp-cell:hover {
  background: #f5f7fa;
}

.mp-cell:active {
  cursor: grabbing;
}

.mp-thumb {
  position: relative;
  border-radius: 6px;
  overflow: hidden;
  background: #f0f2f5;
  aspect-ratio: 3 / 4;
}

.mp-thumb-preview {
  display: block;
  width: 100%;
  height: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: grab;
}

.mp-thumb-preview:active {
  cursor: grabbing;
}

.mp-thumb-preview:focus-visible {
  outline: 2px solid #2b6cff;
  outline-offset: -3px;
}

.mp-thumb-preview img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.mp-del {
  position: absolute;
  right: 3px;
  bottom: 3px;
  width: 28px;
  height: 28px;
  line-height: 1;
  border: none;
  border-radius: 50%;
  background: rgba(20, 24, 33, 0.68);
  color: #fff;
  font-size: 16px;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0;
}

.mp-del:hover {
  background: #e5484d;
}

.mp-usage {
  display: block;
  margin-top: 2px;
  font-size: 10px;
  color: #687384;
}

.mp-name {
  display: block;
  margin-top: 4px;
  font-size: 11px;
  color: #687384;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mp-preview {
  position: fixed;
  inset: 0;
  width: min(720px, calc(100vw - 32px));
  max-height: calc(100dvh - 40px);
  margin: auto;
  padding: 0;
  border: 1px solid #e5e8ec;
  border-radius: 12px;
  background: #fff;
  color: #1f2430;
  box-shadow: 0 20px 60px rgba(31, 36, 48, 0.22);
  overflow: auto;
}

.mp-preview::backdrop {
  background: rgba(20, 24, 33, 0.42);
}

.mp-preview-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 18px 12px;
}

.mp-preview-head > div { min-width: 0; }
.mp-preview-head h3 { margin: 0; font-size: 16px; }
.mp-preview-file {
  margin: 3px 0 0;
  color: #687384;
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mp-preview-close {
  flex: none;
  width: 32px;
  height: 32px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: #f0f2f5;
  color: #4a5160;
  font-size: 20px;
  cursor: pointer;
}

.mp-preview-image {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 160px;
  margin: 0 18px;
  border-radius: 8px;
  background: #f0f2f5;
  overflow: hidden;
}

.mp-preview-image img {
  display: block;
  max-width: 100%;
  max-height: 55vh;
  object-fit: contain;
}

.mp-preview-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 16px 18px 18px;
}

.mp-preview-copy { min-width: 0; flex: 1 1 240px; }
.mp-preview-target { margin: 0; color: #4a5160; font-size: 13px; }
.mp-preview-target strong { color: #1f2430; }
.mp-preview-note { margin: 4px 0 0; color: #687384; font-size: 12px; }
.mp-preview-actions { display: flex; gap: 8px; margin-left: auto; }
.mp-preview-close:disabled { opacity: 0.55; cursor: not-allowed; }
</style>
