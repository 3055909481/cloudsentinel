<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">抢机任务</h1>
        <p class="page-desc">管理所有抢机任务 · 支持 Oracle / DMIT / WAP / 通用 WHMCS</p>
      </div>
      <div class="row gap">
        <button @click="load">刷新</button>
        <button class="primary" @click="openCreate">+ 新建任务</button>
      </div>
    </div>

    <div class="card">
      <table v-if="tasks.length">
        <thead>
          <tr>
            <th>任务名称</th><th>平台 / 规格</th><th>状态</th><th>间隔</th>
            <th>尝试 / 抢到</th><th>上次运行</th><th style="text-align:right">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="t in tasks" :key="t.id">
            <td style="font-weight: 500">{{ t.name }}</td>
            <td>
              <span class="badge info">{{ providerLabel(t.provider) }}</span>
              <div class="muted" style="font-size: 11px; margin-top: 3px">{{ specLabel(t) }}</div>
            </td>
            <td>
              <span class="badge" :class="statusClass(t)">{{ statusText(t) }}</span>
              <div v-if="t.cooldown_until && new Date(t.cooldown_until) > now" class="muted" style="font-size:11px;margin-top:3px;color:var(--warning)">
                限流冷却至 {{ fmt(t.cooldown_until) }}
              </div>
            </td>
            <td class="muted">{{ t.interval_sec }}s</td>
            <td>{{ t.attempts }} / <span style="color: var(--success)">{{ t.wins }}</span></td>
            <td class="muted">{{ fmt(t.last_run) }}</td>
            <td>
              <div class="row gap" style="justify-content: flex-end">
                <button v-if="t.cooldown_until && new Date(t.cooldown_until) > now" @click="clearCd(t)" title="确认风控已解除后使用">解除冷却</button>
                <button @click="runNow(t.id)" title="立即执行一次">执行</button>
                <button @click="toggle(t)">{{ t.enabled ? '暂停' : '启用' }}</button>
                <button @click="openEdit(t)">编辑</button>
                <button class="danger" @click="remove(t)">删除</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty">暂无任务，点击右上角「新建任务」开始</div>
    </div>

    <div v-if="showModal" class="modal-mask" @click.self="showModal = false">
      <div class="modal">
        <h3>{{ editing ? '编辑任务' : '新建任务' }}</h3>
        <div class="field">
          <label>任务名称</label>
          <input v-model="form.name" placeholder="例如：Oracle ARM 2+12 东京" />
        </div>
        <div class="field">
          <label>平台 Provider</label>
          <select v-model="form.provider" @change="onProviderChange">
            <option v-for="p in providers" :key="p.type" :value="p.type">{{ p.label }}</option>
          </select>
        </div>
        <div class="field">
          <label>关联账号（可选，Oracle 抢机必填）</label>
          <select v-model="form.account_id">
            <option :value="null">无</option>
            <option v-for="a in accounts.filter(x => x.provider === form.provider)" :key="a.id" :value="a.id">{{ a.name }}</option>
          </select>
        </div>
        <div class="field">
          <label>执行间隔（秒）</label>
          <input type="number" v-model.number="form.interval_sec" min="5" />
        </div>

        <div class="card" style="background: var(--panel-2); padding: 14px; margin-bottom: 14px">
          <h3 class="section-title" style="margin-bottom: 12px">平台配置</h3>
          <div v-for="f in currentFields" :key="f.key" class="field">
            <template v-if="f.type === 'select'">
              <label>{{ f.label }}</label>
              <select v-model="form.config[f.key]">
                <option v-for="opt in normalizeOptions(f)" :key="opt.value" :value="opt.value">
                  {{ opt.label }}{{ opt.premium ? ' ⚠高规格' : '' }}
                </option>
              </select>
            </template>
            <template v-else-if="f.type === 'switch'">
              <label class="switch">
                <input type="checkbox" v-model="form.config[f.key]" />
                <span>{{ f.label }}</span>
              </label>
            </template>
            <template v-else-if="f.type === 'number'">
              <label>{{ f.label }}</label>
              <input type="number" v-model.number="form.config[f.key]" />
            </template>
            <template v-else>
              <label>{{ f.label }}</label>
              <input v-model="form.config[f.key]" :placeholder="f.placeholder || ''" />
            </template>
            <div v-if="f.key === 'allow_high_spec'" class="hint">⚠ 3+18 / 4+24 在 PAYG 账户可能计费，请自行评估风险后开启</div>
          </div>
        </div>

        <div class="modal-actions">
          <button @click="showModal = false">取消</button>
          <button class="primary" @click="save">保存</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api } from '../api'

const emit = defineEmits(['toast'])
const tasks = ref([])
const now = ref(new Date())
let nowTimer
const accounts = ref([])
const providers = ref([])
const showModal = ref(false)
const editing = ref(false)
const editId = ref(null)
const form = ref({ name: '', provider: 'oracle', account_id: null, interval_sec: 60, config: {} })

const currentProvider = computed(() => providers.value.find(p => p.type === form.value.provider))
const currentFields = computed(() => currentProvider.value?.config_fields || [])
function normalizeOptions(f) {
  return (f.options || []).map(o => typeof o === 'string' ? { value: o, label: o } : o)
}

function load() {
  api.tasks().then(r => tasks.value = r).catch(e => emit('toast', e.message))
  api.accounts().then(r => accounts.value = r).catch(() => {})
  api.providers().then(r => providers.value = r).catch(() => {})
}
function providerLabel(type) { return providers.value.find(p => p.type === type)?.label || type }
function specLabel(t) {
  const c = t.config || {}
  if (t.provider === 'oracle') return c.shape || '—'
  return c.plan || c.url || '—'
}
function statusClass(t) {
  if (!t.enabled) return 'muted'
  return { running: 'info', idle: 'success', won: 'success', error: 'warning', paused: 'muted' }[t.status] || 'muted'
}
function statusText(t) {
  if (!t.enabled) return '已停用'
  return ({ running: '运行中', idle: '待机', won: '已抢到', error: '异常', paused: '已暂停' })[t.status] || t.status
}
function fmt(ts) { return ts ? new Date(ts).toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—' }

function resetForm() {
  form.value = { name: '', provider: 'oracle', account_id: null, interval_sec: 60, config: {} }
  onProviderChange()
}
function onProviderChange() {
  const p = currentProvider.value
  if (p) form.value.interval_sec = p.default_interval
  const cfg = {}
  for (const f of (p?.config_fields || [])) {
    if (f.default !== undefined) cfg[f.key] = f.default
    else if (f.type === 'switch') cfg[f.key] = false
    else cfg[f.key] = ''
  }
  form.value.config = cfg
}
function openCreate() { editing.value = false; editId.value = null; resetForm(); showModal.value = true }
function openEdit(t) {
  editing.value = true; editId.value = t.id
  form.value = {
    name: t.name, provider: t.provider, account_id: t.account_id,
    interval_sec: t.interval_sec, config: JSON.parse(JSON.stringify(t.config || {})),
  }
  showModal.value = true
}
async function save() {
  if (!form.value.name) { emit('toast', '请填写任务名称'); return }
  try {
    if (editing.value) await api.updateTask(editId.value, form.value)
    else await api.createTask(form.value)
    showModal.value = false
    emit('toast', editing.value ? '已更新' : '已创建')
    load()
  } catch (e) { emit('toast', '保存失败：' + e.message) }
}
async function toggle(t) {
  try { await api.toggleTask(t.id); load() } catch (e) { emit('toast', e.message) }
}
async function runNow(id) {
  try { await api.runTask(id); emit('toast', '已加入执行队列'); setTimeout(load, 1500) } catch (e) { emit('toast', e.message) }
}
async function clearCd(t) {
  if (!confirm(`确认解除「${t.name}」的限流冷却？频繁限流时强行恢复可能加重风控。`)) return
  try { await api.clearCooldown(t.id); emit('toast', '冷却已解除'); load() } catch (e) { emit('toast', e.message) }
}
async function remove(t) {
  if (!confirm(`确认删除任务「${t.name}」？`)) return
  try { await api.deleteTask(t.id); emit('toast', '已删除'); load() } catch (e) { emit('toast', e.message) }
}
onMounted(() => {
  load()
  nowTimer = setInterval(() => { now.value = new Date() }, 1000)
})
onUnmounted(() => clearInterval(nowTimer))
</script>
