<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">我的机器</h1>
        <p class="page-desc">云上实例一览 · 公网 IP / 规格 / SSH 登录 · 抢到的机器自动生成密钥可下载</p>
      </div>
      <div class="row gap">
        <button @click="load">刷新</button>
        <button class="primary" @click="showKeyModal = true">+ 导入密钥</button>
      </div>
    </div>

    <div v-if="errors.length" class="card" style="border-color: var(--warning); margin-bottom: 16px">
      <div v-for="(e, i) in errors" :key="i" class="muted" style="font-size: 12px; color: var(--warning)">
        {{ e.account }}{{ e.region ? ' / ' + e.region : '' }}：{{ e.error }}
      </div>
    </div>

    <div class="grid metrics" style="margin-bottom: 18px">
      <div class="metric"><div class="label">实例总数</div><div class="value">{{ rows.length }}</div></div>
      <div class="metric"><div class="label">运行中</div><div class="value" style="color: var(--success)">{{ runningCount }}</div></div>
      <div class="metric"><div class="label">本面板抢占</div><div class="value">{{ acquiredCount }}</div></div>
      <div class="metric"><div class="label">有公网 IP</div><div class="value">{{ ipCount }}</div></div>
    </div>

    <!-- 本月流量 -->
    <div class="card" style="margin-bottom: 18px">
      <div class="row between wrap gap" style="margin-bottom: 10px">
        <h3 class="section-title" style="margin:0">本月出站流量 <span class="muted" style="font-size:12px;font-weight:normal">（账号共享 10TB 免费额度）</span></h3>
        <button @click="loadBandwidth">刷新流量</button>
      </div>
      <div v-if="bw && bw.quota_gb" class="row between wrap gap" style="margin-bottom: 8px">
        <div>
          <span style="font-size: 22px; font-weight: 600">{{ formatGb(bw.used_gb) }}</span>
          <span class="muted"> / {{ formatGb(bw.quota_gb) }}（{{ bw.pct }}%）</span>
        </div>
        <div class="muted" style="font-size:12px">下次重置：{{ fmtShort(bw.reset_at) }}</div>
      </div>
      <div v-if="bw && bw.quota_gb" style="background: var(--bg-alt); border-radius: 6px; height: 10px; overflow: hidden">
        <div :style="{ width: Math.min(100, bw.pct) + '%', height: '100%', background: bw.pct >= 90 ? 'var(--danger)' : (bw.pct >= 70 ? 'var(--warning)' : 'var(--success)') }"></div>
      </div>
      <div v-if="bw && bw.per_account && bw.per_account.length" class="muted" style="font-size:12px; margin-top: 10px">
        <div v-for="a in bw.per_account" :key="a.account">{{ a.account }}：{{ formatGb(a.used_gb) }}</div>
      </div>
      <div v-if="bw && bw.errors && bw.errors.length" class="muted" style="font-size:12px; margin-top: 8px; color: var(--warning)">
        <div v-for="(e, i) in bw.errors" :key="i">{{ e.account }}：{{ e.error }}</div>
      </div>
      <div v-if="!bw" class="muted" style="font-size:12px">点击「刷新流量」查询 OCI 本月用量</div>
    </div>

    <div class="card">
      <table v-if="rows.length">
        <thead>
          <tr>
            <th>实例名称</th><th>规格</th><th>状态</th><th>公网 IP</th>
            <th>区域 / AD</th><th>创建时间</th><th style="text-align:right">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="m in rows" :key="m.account_id + '-' + m.id">
            <td>
              <div style="font-weight: 500">{{ m.display_name || m.id.slice(-12) }}</div>
              <div class="muted" style="font-size: 11px; margin-top: 3px">{{ m.account }}</div>
              <span v-if="m.acquired_by_panel" class="badge success" style="margin-top:4px;font-size:10px">本面板抢占</span>
            </td>
            <td>
              <div>{{ specLabel(m) }}</div>
              <div v-if="m.ocpu" class="muted" style="font-size: 11px; margin-top: 3px">{{ m.ocpu }}C / {{ m.memory_gb }}G</div>
            </td>
            <td><span class="badge" :class="stateClass(m.lifecycle_state)">{{ m.lifecycle_state }}</span></td>
            <td>
              <span v-if="m.public_ip" style="font-family: monospace">{{ m.public_ip }}</span>
              <span v-else class="muted">—</span>
              <div v-if="m.private_ip" class="muted" style="font-size: 11px; margin-top: 3px">{{ m.private_ip }}</div>
            </td>
            <td class="muted" style="font-size: 12px">{{ m.region }}<div v-if="m.availability_domain" style="margin-top:3px">{{ m.availability_domain }}</div></td>
            <td class="muted" style="font-size: 12px">{{ fmtShort(m.time_created) }}</td>
            <td>
              <div class="row gap" style="justify-content: flex-end; flex-wrap: wrap">
                <button v-if="m.public_ip" @click="copySsh(m)" title="复制 SSH 登录命令">SSH 命令</button>
                <template v-for="k in (m.ssh_keys || [])" :key="k.id">
                  <button v-if="k.has_private" @click="downloadPriv(k.id)" :title="'下载私钥：' + k.name">私钥</button>
                  <button @click="downloadPub(k.id)" :title="'下载公钥：' + k.name">公钥</button>
                </template>
                <button v-if="m.public_ip" @click="openBind(m)" title="手动绑定密钥">绑定</button>
                <span v-if="!m.ssh_keys || !m.ssh_keys.length" class="muted" style="font-size: 11px">无密钥</span>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty">暂无实例，或 Oracle 账号未配置 / 查询失败</div>
    </div>

    <!-- 密钥管理 -->
    <div class="card" style="margin-top: 18px">
      <div class="row between" style="margin-bottom: 12px">
        <h3 class="section-title" style="margin:0">SSH 密钥库</h3>
        <span class="muted" style="font-size:12px">私钥加密存储，仅下载时解密</span>
      </div>
      <table v-if="keys.length">
        <thead><tr><th>名称</th><th>指纹</th><th>公钥</th><th>私钥</th><th>已匹配机器</th><th style="text-align:right">操作</th></tr></thead>
        <tbody>
          <tr v-for="k in keys" :key="k.id">
            <td style="font-weight:500">{{ k.name }}</td>
            <td class="muted" style="font-size:11px; font-family:monospace">{{ k.fingerprint }}</td>
            <td class="muted" style="font-size:11px; max-width:240px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap">{{ k.public_key }}</td>
            <td><span class="badge" :class="k.has_private ? 'success' : 'muted'">{{ k.has_private ? '已存' : '无' }}</span></td>
            <td class="muted" style="font-size:11px">{{ matchedMachineCount(k) }} 台</td>
            <td>
              <div class="row gap" style="justify-content:flex-end">
                <button v-if="k.has_private" @click="downloadPriv(k.id)">下载私钥</button>
                <button @click="downloadPub(k.id)">公钥</button>
                <button class="danger" @click="removeKey(k)">删除</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty">暂无密钥。抢到机器时若未配公钥会自动生成，也可手动导入。</div>
    </div>

    <!-- 导入密钥弹窗 -->
    <div v-if="showKeyModal" class="modal-mask" @click.self="showKeyModal = false">
      <div class="modal">
        <h3>导入 SSH 密钥对</h3>
        <div class="field">
          <label>名称</label>
          <input v-model="keyForm.name" placeholder="例如 my-key" />
        </div>
        <div class="field">
          <label>公钥文件（.pub，必填）</label>
          <input type="file" accept=".pub,.txt" @change="onPubFile" />
          <textarea v-model="keyForm.public_key" rows="3" placeholder="ssh-ed25519 AAAA... 或 ssh-rsa AAAA..."></textarea>
        </div>
        <div class="field">
          <label>私钥文件（可选，用于下载登录）</label>
          <input type="file" @change="onPrivFile" />
          <textarea v-model="keyForm.private_key" rows="4" placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"></textarea>
          <div class="hint">可只导入公钥（用于让新抢的机器注入），也可同时导入私钥（用于下载登录已有机器）。</div>
        </div>
        <div class="modal-actions">
          <button @click="showKeyModal = false">取消</button>
          <button class="primary" @click="saveKey" :disabled="savingKey">{{ savingKey ? '保存中…' : '保存' }}</button>
        </div>
      </div>
    </div>

    <!-- 绑定密钥到机器弹窗 -->
    <div v-if="bindTarget" class="modal-mask" @click.self="bindTarget = null">
      <div class="modal">
        <h3>绑定密钥到机器</h3>
        <div class="hint" style="margin-bottom: 12px">机器：{{ bindTarget.display_name }}（{{ bindTarget.public_ip || '无公网IP' }}）<br>导入密钥时已按公钥指纹自动匹配，这里用于 metadata 读不到时的手动补充。</div>
        <div v-for="k in keys" :key="k.id" class="field row-inline" style="align-items:center">
          <label class="switch" style="margin:0">
            <input type="checkbox" :checked="isBound(bindTarget, k)" @change="toggleBind(bindTarget, k, $event.target.checked)" />
            <span>{{ k.name }} · {{ k.fingerprint }}</span>
          </label>
        </div>
        <div v-if="!keys.length" class="hint">暂无密钥，请先导入或等待抢机自动生成。</div>
        <div class="modal-actions">
          <button class="primary" @click="bindTarget = null">完成</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { api, getToken } from '../api'

const emit = defineEmits(['toast'])
const rows = ref([])
const errors = ref([])
const keys = ref([])
const loading = ref(false)
const bw = ref(null)
const bindTarget = ref(null)

const runningCount = computed(() => rows.value.filter(m => m.lifecycle_state === 'RUNNING').length)
const acquiredCount = computed(() => rows.value.filter(m => m.acquired_by_panel).length)
const ipCount = computed(() => rows.value.filter(m => m.public_ip).length)

function fmtShort(ts) {
  if (!ts) return '—'
  const d = new Date(ts)
  return isNaN(d.getTime()) ? '—' : d.toLocaleString('zh-CN', { hour12: false })
}
function formatGb(gb) {
  if (gb == null) return '—'
  return gb >= 1024 ? (gb / 1024).toFixed(2) + ' TB' : gb.toFixed(2) + ' GB'
}
function matchedMachineCount(k) {
  return rows.value.filter(m => (m.ssh_keys || []).some(x => x.id === k.id)).length
}
function isBound(m, k) {
  return (m.ssh_keys || []).some(x => x.id === k.id)
}
async function toggleBind(m, k, checked) {
  try {
    if (checked) await api.bindSshKey(k.id, m.id, m.account_id)
    else await api.unbindSshKey(k.id, m.id)
    emit('toast', checked ? '已绑定' : '已解绑')
    await load()
  } catch (e) { emit('toast', e.message) }
}
function openBind(m) { bindTarget.value = m }
function specLabel(m) {
  if (m.shape === 'VM.Standard.A1.Flex') return `ARM ${m.ocpu || '?'}C/${m.memory_gb || '?'}G`
  if (m.shape === 'VM.Standard.E2.1.Micro') return 'AMD E2.1.Micro'
  return m.shape || '—'
}
function stateClass(s) {
  if (s === 'RUNNING') return 'success'
  if (s === 'STOPPED') return 'muted'
  if (s === 'STARTING' || s === 'STOPPING') return 'warning'
  return 'danger'
}
function copySsh(m) {
  const withPriv = (m.ssh_keys || []).find(k => k.has_private)
  const cmd = withPriv
    ? `ssh -i ~/.ssh/${withPriv.name}.pem ${m.ssh_user}@${m.public_ip}`
    : `ssh ${m.ssh_user}@${m.public_ip}   # 请先在密钥库导入/下载对应私钥`
  navigator.clipboard.writeText(cmd).then(() => emit('toast', 'SSH 命令已复制')).catch(() => emit('toast', cmd))
}

async function load() {
  loading.value = true
  try {
    const r = await api.instances()
    rows.value = r.instances || []
    errors.value = r.errors || []
  } catch (e) { emit('toast', e.message) }
  finally { loading.value = false }
  try { keys.value = await api.sshKeys() } catch (e) { /* ignore */ }
}

async function loadBandwidth() {
  try { bw.value = await api.bandwidth() } catch (e) { emit('toast', e.message) }
}

// 带 token 下载（a 标签直接下载不带 Authorization，会 401）
async function download(url, filename) {
  try {
    const res = await fetch(url, { headers: { Authorization: `Bearer ${getToken()}` } })
    if (!res.ok) throw new Error('下载失败：' + res.statusText)
    const blob = await res.blob()
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = filename
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(a.href)
  } catch (e) { emit('toast', e.message) }
}
function downloadPriv(id) {
  const k = keys.value.find(x => x.id === id)
  download(api.sshPrivateUrl(id), (k?.name || 'id_ed25519') + '.pem')
}
function downloadPub(id) {
  const k = keys.value.find(x => x.id === id)
  download(api.sshPublicUrl(id), (k?.name || 'id_ed25519') + '.pub')
}

// 导入密钥
const showKeyModal = ref(false)
const savingKey = ref(false)
const keyForm = ref({ name: '', public_key: '', private_key: '' })
function readFile(file, target) {
  if (!file) return
  const reader = new FileReader()
  reader.onload = () => { keyForm.value[target] = String(reader.result || '').trim() }
  reader.readAsText(file)
}
function onPubFile(e) { readFile(e.target.files[0], 'public_key') }
function onPrivFile(e) { readFile(e.target.files[0], 'private_key') }
async function saveKey() {
  if (!keyForm.value.public_key) { emit('toast', '请提供公钥'); return }
  savingKey.value = true
  try {
    await api.uploadSshKey(keyForm.value)
    emit('toast', '密钥已导入')
    showKeyModal.value = false
    keyForm.value = { name: '', public_key: '', private_key: '' }
    load()
  } catch (e) { emit('toast', e.message) }
  finally { savingKey.value = false }
}
async function removeKey(k) {
  if (!confirm(`确认删除密钥「${k.name}」？此操作不可恢复。`)) return
  try { await api.deleteSshKey(k.id); emit('toast', '已删除'); load() } catch (e) { emit('toast', e.message) }
}

onMounted(() => { load(); loadBandwidth() })
</script>
