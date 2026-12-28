<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">我的机器</h1>
        <p class="page-desc">云上实例一览 · 公网 IP / 规格 / SSH 登录 · 抢到的机器自动生成密钥可下载</p>
      </div>
      <div class="row gap">
        <button @click="refreshAll" :disabled="refreshing">{{ refreshing ? '刷新中…' : '刷新' }}</button>
        <button class="primary" @click="showKeyModal = true">+ 导入密钥</button>
      </div>
    </div>

    <div class="card" style="margin-bottom: 16px; padding: 10px 14px">
      <div class="row between wrap gap" style="align-items: center">
        <div class="muted" style="font-size: 12px">
          后台每 {{ Math.round(cache.interval_sec / 60) }} 分钟自动刷新一次 ·
          实例：{{ fmtShort(cache.instances_refreshed_at) }} · 流量：{{ fmtShort(cache.bandwidth_refreshed_at) }}
        </div>
        <div class="row gap" style="align-items: center">
          <label class="muted" style="font-size: 12px">刷新间隔（分钟）</label>
          <input type="number" min="1" max="1440" v-model.number="intervalMin" style="width: 80px" />
          <button @click="saveInterval" :disabled="savingInterval">{{ savingInterval ? '保存中…' : '应用' }}</button>
        </div>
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
        <button @click="loadBandwidth(true)">刷新流量</button>
      </div>
      <div v-if="bw && bw.quota_gb" class="row between wrap gap" style="margin-bottom: 8px">
        <div>
          <span style="font-size: 22px; font-weight: 600">{{ formatGb(bw.used_gb) }}</span>
          <span class="muted"> / {{ formatGb(bw.quota_gb) }}（{{ bw.pct }}%）</span>
        </div>
        <div class="muted" style="font-size:12px">下次重置：{{ fmtShort(bw.reset_at) }}</div>
      </div>
      <div v-if="bw && bw.quota_gb" style="background: var(--bg-alt); border-radius: 6px; height: 10px; overflow: hidden">
        <div :style="{ width: Math.min(100, bw.pct) + '%', height: '100%', background: barColor }"></div>
      </div>
      <div v-if="bw && bw.per_account && bw.per_account.length" class="muted" style="font-size:12px; margin-top: 10px">
        <div v-for="a in bw.per_account" :key="a.account">{{ a.account }}：{{ formatGb(a.used_gb) }}</div>
      </div>

      <!-- 阶梯策略 -->
      <div style="border-top: 1px solid var(--border); margin-top: 14px; padding-top: 12px">
        <div class="row between wrap gap" style="margin-bottom: 8px">
          <h4 style="margin:0; font-size: 13px">阶梯策略（达到门限自动执行，档位上升才触发）</h4>
          <div class="row gap">
            <button @click="restoreNetwork">恢复网络</button>
            <button class="primary" @click="savePolicy" :disabled="savingPolicy">{{ savingPolicy ? '保存中…' : '保存策略' }}</button>
          </div>
        </div>
        <div v-for="(lv, i) in policyLevels" :key="i" class="field row-inline" style="align-items:center">
          <label style="margin:0; white-space:nowrap">达到</label>
          <input type="number" min="1" max="99" v-model.number="lv.pct" style="width: 70px" />
          <label style="margin:0">%</label>
          <select v-model="lv.action" style="width: 160px">
            <option value="notify">发邮件通知</option>
            <option value="cut_network">断网（保住机器，IP 会变）</option>
            <option value="stop">停机（兜底）</option>
          </select>
          <button @click="policyLevels.splice(i, 1)" title="删除此档">✕</button>
        </div>
        <button @click="policyLevels.push({ pct: 95, action: 'notify' })" style="margin-top:6px">+ 添加一档</button>
        <div class="hint" style="margin-top:8px">
          「断网」删除实例公网 IP（机器保持运行，恢复后通常是新 IP）；每月 1 号自动恢复，也可点「恢复网络」手动恢复。DRY_RUN 演练模式下只记录不执行。
        </div>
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
            <td data-label="实例名称">
              <div style="font-weight: 500">{{ m.display_name || m.id.slice(-12) }}</div>
              <div class="muted" style="font-size: 11px; margin-top: 3px">{{ m.account }}</div>
              <span v-if="m.acquired_by_panel" class="badge success" style="margin-top:4px;font-size:10px">本面板抢占</span>
            </td>
            <td data-label="规格">
              <div>{{ specLabel(m) }}</div>
              <div v-if="m.ocpu" class="muted" style="font-size: 11px; margin-top: 3px">{{ m.ocpu }}C / {{ m.memory_gb }}G</div>
            </td>
            <td data-label="状态"><span class="badge" :class="stateClass(m.lifecycle_state)">{{ m.lifecycle_state }}</span></td>
            <td data-label="公网 IP">
              <span v-if="m.public_ip" style="font-family: monospace">{{ m.public_ip }}</span>
              <span v-else class="muted">—</span>
              <div v-if="m.private_ip" class="muted" style="font-size: 11px; margin-top: 3px">{{ m.private_ip }}</div>
            </td>
            <td data-label="区域 / AD" class="muted" style="font-size: 12px">{{ m.region }}<div v-if="m.availability_domain" style="margin-top:3px">{{ m.availability_domain }}</div></td>
            <td data-label="创建时间" class="muted" style="font-size: 12px">{{ fmtShort(m.time_created) }}</td>
            <td data-label="操作">
              <div class="row gap" style="justify-content: flex-end; flex-wrap: wrap">
                <button v-if="m.public_ip" @click="copySsh(m)" title="复制 SSH 登录命令">SSH 命令</button>
                <template v-for="k in (m.ssh_keys || [])" :key="k.id">
                  <button v-if="k.has_private" @click="downloadPriv(k.id)" :title="'下载私钥：' + k.name">私钥</button>
                  <button @click="downloadPub(k.id)" :title="'下载公钥：' + k.name">公钥</button>
                </template>
                <button v-if="m.shape === 'VM.Standard.A1.Flex'" @click="openResize(m)" title="在当前机器基础上扩容 OCPU/内存">扩容</button>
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
            <td data-label="名称" style="font-weight:500">{{ k.name }}</td>
            <td data-label="指纹" class="muted" style="font-size:11px; font-family:monospace">{{ k.fingerprint }}</td>
            <td data-label="公钥" class="muted" style="font-size:11px; max-width:240px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap">{{ k.public_key }}</td>
            <td data-label="私钥"><span class="badge" :class="k.has_private ? 'success' : 'muted'">{{ k.has_private ? '已存' : '无' }}</span></td>
            <td data-label="已匹配机器" class="muted" style="font-size:11px">{{ matchedMachineCount(k) }} 台</td>
            <td data-label="操作">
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

    <!-- 扩容弹窗 -->
    <div v-if="resizeTarget" class="modal-mask" @click.self="resizeTarget = null">
      <div class="modal">
        <h3>扩容现有机器</h3>
        <div class="hint" style="margin-bottom: 12px">
          {{ resizeTarget.display_name || resizeTarget.id.slice(-12) }} · 当前 {{ resizeTarget.ocpu || '?' }}C / {{ resizeTarget.memory_gb || '?' }}G<br>
          仅在主区域按免费额度扩容；调整运行中实例可能需要重启，公网 IP 与数据保持不变。
        </div>
        <div class="field">
          <label>目标规格（OCPU / 内存）</label>
          <select v-model.number="resizeForm.ocpu">
            <option v-for="n in resizeMaxOcpu" :key="n" :value="n" :disabled="n <= (resizeTarget.ocpu || 0)">
              {{ n }} OCPU / {{ n * 6 }} GB{{ n > 2 ? '（需 PAYG 高规格开关）' : '' }}
            </option>
          </select>
        </div>
        <div class="field row-inline">
          <label class="switch" style="margin:0"><input type="checkbox" v-model="resizeForm.avoid_downtime" /><span>尽量避免重启（若需重启则失败，不改动实例）</span></label>
        </div>
        <div class="modal-actions">
          <button @click="resizeTarget = null">取消</button>
          <button class="primary" :disabled="savingResize" @click="saveResize">{{ savingResize ? '扩容中…' : '开始扩容' }}</button>
        </div>
      </div>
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
const cache = ref({ interval_sec: 3600 })
const intervalMin = ref(60)
const refreshing = ref(false)
const savingInterval = ref(false)
const policyLevels = ref([])
const savingPolicy = ref(false)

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
// 进度条颜色按已配置的最低档阈值判断（避免写死）
const barColor = computed(() => {
  const pct = bw.value?.pct || 0
  const cuts = policyLevels.value.filter(l => l.action === 'cut_network' || l.action === 'stop').map(l => l.pct)
  const warns = policyLevels.value.map(l => l.pct)
  const cutMin = cuts.length ? Math.min(...cuts) : 90
  const warnMin = warns.length ? Math.min(...warns) : 70
  return pct >= cutMin ? 'var(--danger)' : (pct >= warnMin ? 'var(--warning)' : 'var(--success)')
})
async function loadPolicy() {
  try {
    const p = await api.bandwidthPolicy()
    policyLevels.value = (p.levels || []).map(l => ({ pct: l.pct, action: l.action }))
  } catch (e) { /* 用默认 */ }
}
async function savePolicy() {
  savingPolicy.value = true
  try {
    await api.saveBandwidthPolicy(policyLevels.value)
    emit('toast', '阶梯策略已保存')
    await loadPolicy()
  } catch (e) { emit('toast', e.message) }
  finally { savingPolicy.value = false }
}
async function restoreNetwork() {
  if (!confirm('确认恢复网络？将为之前因流量断网而解绑的机器重新分配公网 IP（IP 通常会变）。')) return
  try {
    const r = await api.bandwidthRestore()
    emit('toast', r.restored ? `已恢复 ${r.restored} 台` : (r.skipped ? '无需恢复（' + r.skipped + '）' : '恢复完成'))
    await refreshAll()
  } catch (e) { emit('toast', e.message) }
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
    // 绑定变化影响实例的密钥关联，强制刷新实例缓存
    await api.instances(true)
    await load()
  } catch (e) { emit('toast', e.message) }
}
function openBind(m) { bindTarget.value = m }

// 扩容现有 A1.Flex 实例
const resizeTarget = ref(null)
const resizeForm = ref({ ocpu: 2, avoid_downtime: false })
const resizeMaxOcpu = ref(2)
const savingResize = ref(false)
async function openResize(m) {
  resizeTarget.value = m
  resizeForm.value = { ocpu: Math.min(4, Math.ceil(Number(m.ocpu || 1) + 1)), avoid_downtime: false }
  try {
    const r = await api.getSetting('arm_allow_high_spec')
    const v = r?.value ?? r
    resizeMaxOcpu.value = (v === true || v === 'true' || v === 1) ? 4 : 2
  } catch (_) { resizeMaxOcpu.value = 2 }
}
async function saveResize() {
  if (!resizeTarget.value) return
  savingResize.value = true
  try {
    const ocpu = Number(resizeForm.value.ocpu)
    const r = await api.resizeInstance({
      account_id: resizeTarget.value.account_id,
      instance_id: resizeTarget.value.id,
      region: resizeTarget.value.region,
      ocpus: ocpu,
      memory_in_gbs: ocpu * 6,
      avoid_downtime: !!resizeForm.value.avoid_downtime,
    })
    emit('toast', r.message || '扩容成功')
    resizeTarget.value = null
    await refreshAll()
  } catch (e) { emit('toast', '扩容失败：' + e.message) }
  finally { savingResize.value = false }
}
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
  // 只读缓存，不触发 OCI 查询
  loading.value = true
  try {
    const r = await api.instances()
    rows.value = r.instances || []
    errors.value = r.errors || []
  } catch (e) { emit('toast', e.message) }
  finally { loading.value = false }
  try { keys.value = await api.sshKeys() } catch (e) { /* ignore */ }
}

async function loadBandwidth(force = false) {
  try { bw.value = await api.bandwidth(force) } catch (e) { emit('toast', e.message) }
}

async function loadCache() {
  try {
    const c = await api.cacheStatus()
    cache.value = c
    intervalMin.value = Math.round((c.interval_sec || 3600) / 60)
  } catch (e) { /* ignore */ }
}

// 手动刷新：强制实时拉取并更新缓存
async function refreshAll() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await api.instances(true)
    await load()
    await loadBandwidth(true)
    await loadCache()
    emit('toast', '已刷新实例与流量')
  } catch (e) { emit('toast', e.message) }
  finally { refreshing.value = false }
}

async function saveInterval() {
  const sec = Math.round(Number(intervalMin.value) * 60)
  if (!Number.isFinite(sec) || sec < 60 || sec > 86400) { emit('toast', '间隔需在 1~1440 分钟'); return }
  savingInterval.value = true
  try {
    await api.setCacheInterval(sec)
    emit('toast', `后台刷新间隔已设为 ${intervalMin.value} 分钟`)
    await loadCache()
  } catch (e) { emit('toast', e.message) }
  finally { savingInterval.value = false }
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
    await api.instances(true)  // 刷新指纹匹配关联
    load()
  } catch (e) { emit('toast', e.message) }
  finally { savingKey.value = false }
}
async function removeKey(k) {
  if (!confirm(`确认删除密钥「${k.name}」？此操作不可恢复。`)) return
  try {
    await api.deleteSshKey(k.id)
    emit('toast', '已删除')
    await api.instances(true)
    load()
  } catch (e) { emit('toast', e.message) }
}

onMounted(() => { load(); loadBandwidth(); loadCache(); loadPolicy() })
</script>
