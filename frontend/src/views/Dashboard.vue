<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">概览仪表盘</h1>
        <p class="page-desc">全局态势 · 抢机成果 · 预算与熔断状态</p>
      </div>
      <div class="row gap">
        <span class="badge" :class="d.breaker_tripped ? 'danger' : 'success'">
          <span class="dot" :class="d.breaker_tripped ? 'danger' : 'success'"></span>
          {{ d.breaker_tripped ? '熔断中' : (d.breaker_armed ? '熔断已布防' : '熔断未布防') }}
        </span>
        <button class="danger" @click="emergencyTrip">紧急熔断</button>
      </div>
    </div>

    <div class="grid metrics" style="margin-bottom: 20px">
      <div class="metric">
        <div class="label">活跃抢机任务</div>
        <div class="value">{{ d.active_tasks || 0 }}</div>
        <div class="sub"><span class="badge success">{{ d.running_tasks || 0 }} 运行中</span> · {{ d.idle_tasks || 0 }} 待机</div>
      </div>
      <div class="metric">
        <div class="label">今日抢到</div>
        <div class="value">{{ d.today_wins || 0 }}</div>
        <div class="sub muted">累计 {{ d.total_wins || 0 }} 台</div>
      </div>
      <div class="metric">
        <div class="label">本月费用</div>
        <div class="value">${{ (d.monthly_cost || 0).toFixed(2) }}</div>
        <div class="sub muted">预算阈值 ${{ (d.budget_limit || 0).toFixed(2) }}</div>
      </div>
      <div class="metric">
        <div class="label">预算使用</div>
        <div class="value">{{ pct }}%</div>
        <div class="progress" style="margin-top: 8px">
          <div :style="{ width: Math.min(pct, 100) + '%', background: pct > 80 ? 'var(--danger)' : 'var(--success)' }"></div>
        </div>
      </div>
    </div>

    <div class="split">
      <div class="card">
        <div class="row between" style="margin-bottom: 8px">
          <h3 class="section-title" style="margin: 0">抢机任务</h3>
          <router-link to="/tasks" class="muted" style="font-size: 12px">管理全部 →</router-link>
        </div>
        <table v-if="d.tasks && d.tasks.length">
          <thead>
            <tr><th>任务</th><th>状态</th><th>尝试</th><th>抢到</th><th>上次运行</th></tr>
          </thead>
          <tbody>
            <tr v-for="t in d.tasks" :key="t.id">
              <td data-label="任务">
                <div style="font-weight: 500">{{ t.name }}</div>
                <div class="muted" style="font-size: 11px">{{ t.provider }}</div>
              </td>
              <td data-label="状态"><span class="badge" :class="statusClass(t)">{{ statusText(t) }}</span></td>
              <td data-label="尝试">{{ t.attempts }}</td>
              <td data-label="抢到">{{ t.wins }}</td>
              <td data-label="上次运行" class="muted">{{ fmtTime(t.last_run) }}</td>
            </tr>
          </tbody>
        </table>
        <div v-else class="empty">
          还没有抢机任务，<router-link to="/tasks" style="color: var(--accent)">去创建一个</router-link>
        </div>
      </div>

      <div class="card">
        <h3 class="section-title">实时事件</h3>
        <div class="timeline-item" v-for="e in d.recent_events" :key="e.id">
          <span class="time">{{ fmtClock(e.ts) }}</span>
          <span>
            <span class="badge" :class="e.level === 'success' ? 'success' : e.level === 'danger' ? 'danger' : e.level === 'warning' ? 'warning' : 'info'" style="padding: 0 6px">{{ levelText(e.level) }}</span>
            {{ e.message }}
          </span>
        </div>
        <div v-if="!d.recent_events || !d.recent_events.length" class="empty">暂无事件</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api } from '../api'

const emit = defineEmits(['toast'])
const d = ref({})
const pct = computed(() => {
  const limit = d.value.budget_limit || 0
  return limit > 0 ? Math.round((d.value.monthly_cost || 0) / limit * 100) : 0
})

function statusClass(t) {
  if (!t.enabled) return 'muted'
  return { running: 'info', idle: 'success', won: 'success', error: 'warning', paused: 'muted' }[t.status] || 'muted'
}
function statusText(t) {
  if (!t.enabled) return '已停用'
  return ({ running: '运行中', idle: '待机', won: '已抢到', error: '异常', paused: '已暂停' })[t.status] || t.status
}
function levelText(l) {
  return { success: '成功', danger: '告警', warning: '注意', info: '信息' }[l] || l
}
function fmtTime(ts) {
  if (!ts) return '—'
  return new Date(ts).toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}
function fmtClock(ts) {
  if (!ts) return ''
  return new Date(ts).toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' })
}

function load() {
  api.dashboard().then(r => { d.value = r }).catch(e => emit('toast', '加载失败：' + e.message))
}
async function emergencyTrip() {
  if (!confirm('确认触发紧急熔断？将停止所有实例并暂停全部任务。')) return
  try {
    await api.trip('仪表盘手动紧急熔断', 'manual')
    emit('toast', '熔断已触发')
    window.dispatchEvent(new Event('breaker-changed'))
    load()
  } catch (e) { emit('toast', '操作失败：' + e.message) }
}

let timer
onMounted(() => { load(); timer = setInterval(load, 8000) })
onUnmounted(() => clearInterval(timer))
</script>
