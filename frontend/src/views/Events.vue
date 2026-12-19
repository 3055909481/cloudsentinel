<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">事件日志</h1>
        <p class="page-desc">全量事件流 · 抢到记录 · 实时推送</p>
      </div>
      <div class="row gap wrap">
        <span class="badge success"><span class="dot success"></span>实时连接</span>
        <button @click="load">刷新</button>
        <button @click="clearDialog = true">清空日志</button>
      </div>
    </div>

    <div class="split">
      <div class="card">
        <div class="row between" style="margin-bottom: 8px">
          <h3 class="section-title" style="margin:0">事件流</h3>
          <select v-model="level" @change="loadEvents" style="width: 130px">
            <option value="">全部等级</option>
            <option value="success">成功</option>
            <option value="warning">注意</option>
            <option value="danger">告警</option>
            <option value="info">信息</option>
          </select>
        </div>
        <div class="row gap" style="margin-bottom: 8px">
          <span class="muted" style="font-size: 11px">点条目看详情 · 共 {{ events.length }} 条</span>
          <button style="font-size: 11px; padding: 3px 8px" @click="expandAll = !expandAll">{{ expandAll ? '收起全部' : '展开全部' }}</button>
        </div>
        <div style="max-height: 560px; overflow: auto">
          <div v-for="e in events" :key="e.id" class="event-row" :class="{ 'event-open': isOpen(e) }">
            <div class="timeline-item" style="cursor: pointer" @click="toggle(e)">
              <span class="time">{{ fmt(e.ts) }}</span>
              <span class="badge" :class="badgeClass(e.level)" style="padding: 0 6px; height: fit-content">{{ levelText(e.level) }}</span>
              <span style="flex: 1">
                {{ e.message }}
                <span v-if="e.provider" class="muted" style="font-size: 11px"> · {{ e.provider }}</span>
              </span>
              <span class="muted" style="font-size: 11px">{{ isOpen(e) ? '▾' : '▸' }}</span>
            </div>
            <div v-if="isOpen(e)" class="event-detail">
              <div class="detail-grid">
                <span class="detail-k">时间</span><span class="detail-v">{{ fmtFull(e.ts) }}</span>
                <span class="detail-k">等级</span><span class="detail-v">{{ levelText(e.level) }} ({{ e.level }})</span>
                <span class="detail-k">来源</span><span class="detail-v">{{ e.provider || '—' }}</span>
                <span class="detail-k">任务ID</span><span class="detail-v">{{ e.task_id ?? '—' }}</span>
                <span class="detail-k">事件ID</span><span class="detail-v">{{ e.id }}</span>
              </div>
              <div class="detail-k" style="margin-top: 8px">完整消息</div>
              <pre class="detail-pre">{{ e.message }}</pre>
              <div v-if="e.data && Object.keys(e.data).length" class="detail-k" style="margin-top: 8px">结构化数据 (data)</div>
              <pre v-if="e.data && Object.keys(e.data).length" class="detail-pre">{{ JSON.stringify(e.data, null, 2) }}</pre>
              <button style="font-size: 11px; padding: 3px 8px; margin-top: 8px" @click="copyDetail(e)">复制详情</button>
            </div>
          </div>
          <div v-if="!events.length" class="empty">暂无事件</div>
        </div>
      </div>

      <div class="card">
        <h3 class="section-title">抢到记录</h3>
        <div v-for="a in acquisitions" :key="a.id" class="timeline-item">
          <span class="time">{{ fmt(a.ts) }}</span>
          <span>
            <b>{{ a.shape || a.provider }}</b>
            <div class="muted" style="font-size: 11px">{{ a.region }} · {{ a.identifier }}</div>
          </span>
        </div>
        <div v-if="!acquisitions.length" class="empty">暂无抢到记录</div>
      </div>
    </div>

    <!-- 清空日志对话框 -->
    <div v-if="clearDialog" class="modal-mask" @click.self="clearDialog = false">
      <div class="modal">
        <h3 class="section-title">清空事件日志</h3>
        <p class="muted" style="font-size: 12px; margin: 0 0 14px">选择清空范围。抢到记录不受影响。此操作不可撤销。</p>
        <div class="row gap wrap" style="margin-bottom: 14px">
          <button @click="doClear({})">全部清空</button>
          <button @click="doClear({ level: 'info' })">只清信息级</button>
          <button @click="doClear({ before_id: keepRecentId })">保留最新 {{ keepRecent }} 条</button>
        </div>
        <div class="field row-inline">
          <label>保留条数</label>
          <input type="number" v-model.number="keepRecent" min="1" max="500" style="width: 90px" />
        </div>
        <div class="row gap" style="justify-content: flex-end; margin-top: 16px">
          <button @click="clearDialog = false">取消</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api, getToken } from '../api'

const emit = defineEmits(['toast'])
const events = ref([])
const acquisitions = ref([])
const level = ref('')
const expanded = ref(new Set())
const expandAll = ref(false)
const clearDialog = ref(false)
const keepRecent = ref(20)
// 事件按 id 倒序，保留最新 N 条 => 删除 id <= 第 N+1 条的 id
const keepRecentId = computed(() => {
  const e = events.value[Math.max(0, keepRecent.value)]
  return e ? e.id : 0
})
let es = null

function isOpen(e) { return expandAll.value || expanded.value.has(e.id) }
function toggle(e) {
  const s = new Set(expanded.value)
  if (s.has(e.id)) s.delete(e.id); else s.add(e.id)
  expanded.value = s
}
function fmtFull(ts) { return ts ? new Date(ts).toLocaleString('zh-CN', { hour12: false }) : '' }
function detailText(e) {
  return JSON.stringify({
    id: e.id, ts: fmtFull(e.ts), level: e.level, provider: e.provider,
    task_id: e.task_id, message: e.message, data: e.data,
  }, null, 2)
}
async function copyDetail(e) {
  try {
    await navigator.clipboard.writeText(detailText(e))
    emit('toast', '详情已复制')
  } catch (_) { emit('toast', '复制失败，请手动选择文本') }
}
async function doClear(params) {
  const desc = params.level === 'info' ? '信息级事件' : (params.before_id != null ? `较旧的事件（保留最新 ${keepRecent.value} 条）` : '全部事件')
  if (!confirm(`确认清空${desc}？此操作不可撤销。`)) return
  try {
    const r = await api.clearEvents(params)
    emit('toast', `已清空 ${r.deleted} 条`)
    clearDialog.value = false
    expanded.value = new Set()
    loadEvents()
  } catch (e) { emit('toast', e.message) }
}

function loadEvents() {
  const q = level.value ? `&level=${level.value}` : ''
  api.get(`/api/events?limit=200${q}`).then(r => events.value = r).catch(e => emit('toast', e.message))
}
function load() {
  loadEvents()
  api.acquisitions(100).then(r => acquisitions.value = r).catch(() => {})
}
function badgeClass(l) { return { success: 'success', danger: 'danger', warning: 'warning', info: 'info' }[l] || 'muted' }
function levelText(l) { return { success: '成功', danger: '告警', warning: '注意', info: '信息' }[l] || l }
function fmt(ts) { return ts ? new Date(ts).toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '' }

function connectSSE() {
  try {
    const token = encodeURIComponent(getToken())
    es = new EventSource(`/api/events/stream?token=${token}`)
    es.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data)
        if (level.value && data.level !== level.value) return
        if (events.value.some(e => e.id === data.id)) return
        events.value.unshift(data)
        if (events.value.length > 200) events.value.pop()
      } catch (_) {}
    }
  } catch (_) {}
}
onMounted(() => { load(); connectSSE() })
onUnmounted(() => { if (es) es.close() })
</script>
