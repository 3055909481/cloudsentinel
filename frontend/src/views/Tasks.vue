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
            <td data-label="任务名称" style="font-weight: 500">{{ t.name }}</td>
            <td data-label="平台 / 规格">
              <span class="badge info">{{ providerLabel(t.provider) }}</span>
              <div class="muted" style="font-size: 11px; margin-top: 3px">{{ specLabel(t) }}</div>
            </td>
            <td data-label="状态">
              <span class="badge" :class="statusClass(t)">{{ statusText(t) }}</span>
              <div v-if="t.cooldown_until && new Date(t.cooldown_until) > now" class="muted" style="font-size:11px;margin-top:3px;color:var(--warning)">
                {{ (t.consecutive_rate_limits || 0) > 0 ? '限流冷却至' : '随机长休至' }} {{ fmt(t.cooldown_until) }}
              </div>
            </td>
            <td data-label="间隔" class="muted">{{ t.interval_sec }}s</td>
            <td data-label="尝试 / 抢到">{{ t.attempts }} / <span style="color: var(--success)">{{ t.wins }}</span></td>
            <td data-label="上次运行" class="muted">{{ fmt(t.last_run) }}</td>
            <td data-label="操作">
              <div class="row gap" style="justify-content: flex-end">
                <button v-if="t.cooldown_until && new Date(t.cooldown_until) > now" @click="clearCd(t)" title="确认风控已解除后使用">解除冷却</button>
                <button class="primary" :disabled="runningId === t.id" @click="runNow(t)" title="立即执行一次并显示结果">
                  {{ runningId === t.id ? '执行中…' : '执行' }}
                </button>
                <button @click="toggle(t)">{{ t.enabled ? '暂停' : '启用' }}</button>
                <button @click="openRuns(t)">日志</button>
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
          <div v-for="f in visibleFields" :key="f.key" class="field">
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

    <!-- 手动执行结果弹窗 -->
    <div v-if="runResult" class="modal-mask" @click.self="runResult = null">
      <div class="modal">
        <div class="row between" style="margin-bottom: 14px">
          <h3 style="margin:0">执行结果 · {{ runResult.task_name || ('任务 #' + runResult.task_id) }}</h3>
          <span class="badge" :class="resultBadge(runResult)">{{ resultStatusText(runResult) }}</span>
        </div>

        <div class="detail-grid">
          <span class="detail-k">是否执行</span><span class="detail-v">{{ runResult.ran ? '已实际调用接口' : '未执行（被跳过）' }}</span>
          <span class="detail-k">结果类型</span><span class="detail-v">{{ runResult.kind || '—' }}</span>
          <span class="detail-k">尝试次数</span><span class="detail-v">{{ runResult.attempts }} 次 · 抢到 {{ runResult.wins }} 次</span>
          <span class="detail-k">执行耗时</span><span class="detail-v">{{ runResult.elapsed_ms != null ? runResult.elapsed_ms + ' ms' : '—' }}</span>
        </div>

        <div class="detail-k" style="margin-top: 14px">结果说明</div>
        <pre class="detail-pre">{{ runResult.message || '（无返回说明）' }}</pre>

        <div v-if="runResult.status && runResult.status.startsWith('skipped:')" class="hint" style="margin-top: 10px">
          本次被安全机制跳过，未调用任何云厂商接口。需要继续时：熔断请到「预算熔断」页解除，冷却请点列表中的「解除冷却」，停用请点「启用」。
        </div>

        <template v-if="runResult.detail && Object.keys(runResult.detail).length">
          <div class="detail-k" style="margin-top: 14px">结构化详情</div>
          <pre class="detail-pre">{{ JSON.stringify(runResult.detail, null, 2) }}</pre>
        </template>

        <div class="modal-actions">
          <button @click="copyResult">复制结果</button>
          <button class="primary" @click="runResult = null">关闭</button>
        </div>
      </div>
    </div>

    <!-- 任务执行历史弹窗 -->
    <div v-if="runsTask" class="modal-mask" @click.self="runsTask = null">
      <div class="modal" style="max-width: 720px">
        <div class="row between" style="margin-bottom: 12px">
          <h3 style="margin:0">执行历史 · {{ runsTask.name }}</h3>
          <div class="row gap">
            <button style="font-size:12px;padding:3px 8px" @click="clearRuns">清空</button>
            <button style="font-size:12px;padding:3px 8px" @click="loadRuns">刷新</button>
          </div>
        </div>
        <div class="hint" style="margin-bottom:10px">每次执行（自动轮询 + 手动）都记录一条，点击展开详情。共 {{ runs.length }} 条。</div>
        <div style="max-height: 500px; overflow: auto">
          <div v-for="r in runs" :key="r.id" class="event-row">
            <div class="timeline-item" style="cursor:pointer" @click="toggleRun(r)">
              <span class="time">{{ fmtRun(r.ts) }}</span>
              <span class="badge" :class="runBadge(r)" style="padding:0 6px;height:fit-content">{{ runStatus(r) }}</span>
              <span class="badge muted" style="padding:0 6px;height:fit-content">{{ r.trigger === 'manual' ? '手动' : '自动' }}</span>
              <span class="run-summary" :title="r.message || ''">{{ brief(r.message) }}</span>
              <span class="muted" style="font-size:11px">{{ r.elapsed_ms }}ms · {{ isRunOpen(r) ? '▾' : '▸' }}</span>
            </div>
            <div v-if="isRunOpen(r)" class="event-detail">
              <div class="detail-grid">
                <span class="detail-k">状态</span><span class="detail-v">{{ r.status }} / {{ r.kind }}</span>
                <span class="detail-k">调用接口</span><span class="detail-v">{{ r.ran ? '是' : '否（被跳过）' }}</span>
                <span class="detail-k">耗时</span><span class="detail-v">{{ r.elapsed_ms }} ms</span>
              </div>
              <div class="detail-k" style="margin-top:8px">完整消息</div>
              <pre class="detail-pre">{{ r.message }}</pre>
              <template v-if="r.detail && Object.keys(r.detail).length">
                <div class="detail-k" style="margin-top:8px">详情 JSON</div>
                <pre class="detail-pre">{{ JSON.stringify(r.detail, null, 2) }}</pre>
              </template>
              <button style="font-size:11px;padding:3px 8px;margin-top:8px" @click="copyRun(r)">复制详情</button>
            </div>
          </div>
          <div v-if="!runs.length" class="empty">暂无执行记录</div>
        </div>
        <div class="modal-actions">
          <button class="primary" @click="runsTask = null">关闭</button>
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
const runningId = ref(null)
const runResult = ref(null)
const runsTask = ref(null)
const runs = ref([])
const openRunsSet = ref(new Set())

const expandableInstances = ref([])
const currentProvider = computed(() => providers.value.find(p => p.type === form.value.provider))
const currentFields = computed(() => (currentProvider.value?.config_fields || []).map(f => {
  if (f.key !== 'target_instance_id') return f
  return {
    ...f,
    options: [
      { value: '', label: '自动选择（规格最小）' },
      ...expandableInstances.value.map(m => ({
        value: m.id,
        label: `${m.name} · ${m.ocpu || '?'}C/${m.memory_gb || '?'}G · ${m.account}${m.public_ip ? ' · ' + m.public_ip : ''}`,
      })),
    ],
  }
}))
const EXPAND_KEYS = ['target_instance_id', 'target_ocpu', 'avoid_downtime']
const visibleFields = computed(() => currentFields.value.filter(f => {
  if (f.key === 'mode') return true
  const isExpandField = EXPAND_KEYS.includes(f.key)
  return form.value.config?.mode === 'expand' ? isExpandField : !isExpandField
}))
function normalizeOptions(f) {
  return (f.options || []).map(o => typeof o === 'string' ? { value: o, label: o } : o)
}

function load() {
  api.tasks().then(r => tasks.value = r).catch(e => emit('toast', e.message))
  api.accounts().then(r => accounts.value = r).catch(() => {})
  api.providers().then(r => providers.value = r).catch(() => {})
  api.expandableInstances().then(r => expandableInstances.value = r || []).catch(() => {})
}
function providerLabel(type) { return providers.value.find(p => p.type === type)?.label || type }
function specLabel(t) {
  const c = t.config || {}
  if (c.mode === 'expand') {
    const target = expandableInstances.value.find(m => m.id === c.target_instance_id)
    return `扩容 ${target ? target.name : '现有机器'} → ${c.target_ocpu || '免费上限'}C`
  }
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
  const cfg = JSON.parse(JSON.stringify(t.config || {}))
  if (cfg.avoid_downtime === undefined) cfg.avoid_downtime = true
  form.value = {
    name: t.name, provider: t.provider, account_id: t.account_id,
    interval_sec: t.interval_sec, config: cfg,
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
const RESULT_TEXT = {
  won: '抢到实例', in_stock: '检测到有货', no_stock: '无货（正常）',
  rate_limit: 'API 限流', fatal: '致命错误', quota: '配额限制',
  error: '执行异常', exception: '执行异常',
  'skipped:missing': '任务不存在', 'skipped:disabled': '已停用未执行',
  'skipped:breaker': '熔断中未执行', 'skipped:cooldown': '冷却/长休中',
  skipped: '未执行',
}
function resultStatusText(r) { return RESULT_TEXT[r.status] || r.status || '未知' }
function resultBadge(r) {
  if (r.status === 'won' || r.status === 'in_stock' || r.status === 'no_stock') return 'success'
  if (r.status === 'error' || r.status === 'exception' || r.status === 'fatal') return 'danger'
  if ((r.status || '').startsWith('skipped:') || r.status === 'rate_limit' || r.status === 'quota') return 'warning'
  return 'muted'
}
async function copyResult() {
  try {
    await navigator.clipboard.writeText(JSON.stringify(runResult.value, null, 2))
    emit('toast', '结果已复制')
  } catch (_) { emit('toast', '复制失败，请手动选择文本') }
}
async function runNow(t) {
  if (runningId.value != null) return
  runningId.value = t.id
  runResult.value = null
  const started = Date.now()
  try {
    const r = await api.runTask(t.id)
    runResult.value = { ...(r || {}), task_name: t.name, elapsed_ms: Date.now() - started }
    load()
  } catch (e) {
    runResult.value = {
      task_id: t.id, task_name: t.name, ran: false, status: 'error', kind: 'request_failed',
      message: '请求失败：' + e.message, detail: {}, elapsed_ms: Date.now() - started,
      attempts: t.attempts, wins: t.wins,
    }
  } finally {
    runningId.value = null
  }
}
function fmtRun(ts) { return ts ? new Date(ts).toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '—' }
function runStatus(r) { return RESULT_TEXT[r.status] || r.status || '未知' }
function brief(msg) {
  const s = String(msg || '').trim()
  if (!s) return '—'
  let core = s
  if (s.startsWith('{')) {
    const m = s.match(/['"]message['"]\s*:\s*['"]([^'"]+)['"]/)
    const st = s.match(/['"]status['"]\s*:\s*(\d+)/)
    const cd = s.match(/['"]code['"]\s*:\s*['"]([^'"]+)['"]/)
    if (m) core = [st && st[1], cd && cd[1], m[1]].filter(Boolean).join(' ')
  }
  const low = core.toLowerCase()
  if (low.includes('out of host capacity') || low.includes('outofhostcapacity')) return '无可用主机（容量不足，等待释放后重试）'
  if (low.includes('too many requests') || /\b429\b/.test(core) || low.includes('rate limit')) return 'OCI 接口限流，进入冷却等待'
  if (low.includes('limit exceeded') || low.includes('limitexceeded') || low.includes('quota')) return '租户配额超限，请检查免费额度'
  if (['notauthorized', 'not authorized', 'not authenticated', 'invalidparameter', 'invalid parameter'].some(k => low.includes(k))) return '凭证或参数错误，请检查账号配置'
  if (['timed out', 'timeout', 'connection reset', 'connection error'].some(k => low.includes(k))) return '网络请求异常，稍后自动重试'
  return core.length > 160 ? core.slice(0, 160) + '…' : core
}
function runBadge(r) {
  if (r.status === 'won' || r.status === 'in_stock' || r.status === 'no_stock') return 'success'
  if (r.status === 'error' || r.status === 'exception' || r.status === 'fatal') return 'danger'
  if ((r.status || '').startsWith('skipped:') || r.status === 'rate_limit' || r.status === 'quota') return 'warning'
  return 'muted'
}
function isRunOpen(r) { return openRunsSet.value.has(r.id) }
function toggleRun(r) {
  const s = new Set(openRunsSet.value)
  if (s.has(r.id)) s.delete(r.id); else s.add(r.id)
  openRunsSet.value = s
}
async function copyRun(r) {
  try {
    await navigator.clipboard.writeText(JSON.stringify(r, null, 2))
    emit('toast', '详情已复制')
  } catch (_) { emit('toast', '复制失败') }
}
function loadRuns() {
  if (!runsTask.value) return
  api.taskRuns(runsTask.value.id).then(r => runs.value = r).catch(e => emit('toast', e.message))
}
function openRuns(t) {
  runsTask.value = t
  openRunsSet.value = new Set()
  runs.value = []
  loadRuns()
}
async function clearRuns() {
  if (!runsTask.value) return
  if (!confirm(`确认清空「${runsTask.value.name}」的全部执行历史？`)) return
  try {
    const r = await api.clearTaskRuns(runsTask.value.id)
    emit('toast', `已清空 ${r.deleted} 条`)
    runs.value = []
  } catch (e) { emit('toast', e.message) }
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
