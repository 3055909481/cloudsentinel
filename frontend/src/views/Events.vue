<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">事件日志</h1>
        <p class="page-desc">全量事件流 · 抢到记录 · 实时推送</p>
      </div>
      <div class="row gap">
        <span class="badge success"><span class="dot success"></span>实时连接</span>
        <button @click="load">刷新</button>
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
        <div style="max-height: 560px; overflow: auto">
          <div class="timeline-item" v-for="e in events" :key="e.id">
            <span class="time">{{ fmt(e.ts) }}</span>
            <span class="badge" :class="badgeClass(e.level)" style="padding: 0 6px; height: fit-content">{{ levelText(e.level) }}</span>
            <span style="flex: 1">
              {{ e.message }}
              <span v-if="e.provider" class="muted" style="font-size: 11px"> · {{ e.provider }}</span>
            </span>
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
  </div>
</template>

<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import { api, getToken } from '../api'

const emit = defineEmits(['toast'])
const events = ref([])
const acquisitions = ref([])
const level = ref('')
let es = null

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
        events.value.unshift(data)
        if (events.value.length > 200) events.value.pop()
      } catch (_) {}
    }
  } catch (_) {}
}
onMounted(() => { load(); connectSSE() })
onUnmounted(() => { if (es) es.close() })
</script>
