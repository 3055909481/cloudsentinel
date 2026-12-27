<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">账号与密钥</h1>
        <p class="page-desc">凭证加密存储 · 支持 Oracle / DMIT / WAP / WHMCS</p>
      </div>
      <button class="primary" @click="openCreate">+ 新建账号</button>
    </div>

    <div class="card">
      <table v-if="accounts.length">
        <thead><tr><th>名称</th><th>平台</th><th>状态</th><th>凭证字段</th><th>备注</th><th style="text-align:right">操作</th></tr></thead>
        <tbody>
          <tr v-for="a in accounts" :key="a.id">
            <td data-label="名称" style="font-weight: 500">{{ a.name }}</td>
            <td data-label="平台"><span class="badge info">{{ providerLabel(a.provider) }}</span></td>
            <td data-label="状态"><span class="badge" :class="a.enabled ? 'success' : 'muted'">{{ a.enabled ? '启用' : '停用' }}</span></td>
            <td data-label="凭证字段" class="muted">{{ (a.credential_keys || []).join(', ') || '—' }}</td>
            <td data-label="备注" class="muted">{{ a.note || '—' }}</td>
            <td data-label="操作">
              <div class="row gap" style="justify-content: flex-end">
                <button v-if="a.provider === 'oracle'" :disabled="diagnosingId === a.id" @click="doDiagnose(a)">{{ diagnosingId === a.id ? '诊断中…' : '诊断费用' }}</button>
                <button @click="openEdit(a)">编辑</button>
                <button class="danger" @click="remove(a)">删除</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty">暂无账号，点击右上角新建</div>
    </div>

    <div v-if="diagResult" class="card" style="margin-bottom: 18px">
      <div class="row between" style="margin-bottom: 10px">
        <b>费用/流量诊断 · {{ diagName }}</b>
        <span class="badge" :class="diagResult.ok ? 'success' : 'danger'">{{ diagResult.ok ? '查询正常' : '存在失败' }}</span>
      </div>
      <div v-for="(s, i) in diagResult.steps" :key="i" style="margin-bottom: 6px; font-size: 13px">
        <span class="badge" :class="s.ok ? 'success' : 'danger'" style="padding: 0 6px; margin-right: 8px">{{ s.ok ? '✓' : '✗' }}</span>
        <b>{{ s.step }}</b> <span class="muted" style="white-space: pre-wrap; word-break: break-word">{{ s.detail }}</span>
      </div>
      <div v-if="diagResult.suggestion" class="hint" style="margin-top: 10px; color: var(--warning)">{{ diagResult.suggestion }}</div>
    </div>

    <div v-if="showModal" class="modal-mask" @click.self="showModal = false">
      <div class="modal">
        <h3>{{ editing ? '编辑账号' : '新建账号' }}</h3>
        <div class="field"><label>账号名称</label><input v-model="form.name" /></div>
        <div class="field">
          <label>平台</label>
          <select v-model="form.provider">
            <option value="oracle">Oracle Cloud</option>
            <option value="dmit">DMIT</option>
            <option value="bandwagon">搬瓦工 BandwagonHost</option>
            <option value="wap">WAP / HiNet</option>
            <option value="hetzner_auction">Hetzner 拍卖机</option>
            <option value="whmcs">通用 WHMCS</option>
          </select>
        </div>
        <div class="field row-inline">
          <label class="switch" style="margin:0"><input type="checkbox" v-model="form.enabled" /><span>启用</span></label>
        </div>
        <div class="field"><label>备注</label><input v-model="form.note" /></div>

        <div class="card" style="background: var(--panel-2); padding: 14px">
          <h3 class="section-title" style="margin-bottom: 6px">凭证（加密存储）</h3>
          <div class="hint" style="margin-bottom: 12px">已有值以 **** 脱敏显示；要修改就填入新值，保持 **** 或留空表示不变</div>
          <template v-if="form.provider === 'oracle'">
            <div class="field"><label>User OCID</label><input v-model="cred.user_ocid" /></div>
            <div class="field"><label>Tenancy OCID</label><input v-model="cred.tenancy_ocid" /></div>
            <div class="field"><label>API Key Fingerprint</label><input v-model="cred.fingerprint" /></div>
            <div class="field"><label>Region（抢机区域）</label><input v-model="cred.region" placeholder="ap-tokyo-1" /></div>
            <div class="field"><label>Home Region（主区域，免费机抢机与查账用）</label><input v-model="cred.home_region" placeholder="留空自动识别，识别失败时手动填如 us-ashburn-1" /><div class="hint">Always Free 抢机与费用/流量查询都只在租户 Home Region 提供；免费规格会自动强制切到主区域，识别不到主区域时拒绝创建以防跨区计费。</div></div>
            <div class="field"><label>Private Key (PEM)</label><textarea rows="4" v-model="cred.private_key" placeholder="-----BEGIN RSA PRIVATE KEY-----..."></textarea></div>
            <div class="field"><label>Compartment OCID（可选）</label><input v-model="cred.compartment_ocid" /></div>
            <div class="field"><label>SSH 公钥（可选）</label><input v-model="cred.ssh_public_key" /></div>
            <div class="field"><label>保护实例 OCID（熔断不停，逗号分隔）</label><input v-model="cred.protected_instance_ids" /></div>
          </template>
          <template v-else>
            <div class="field"><label>账号/邮箱</label><input v-model="cred.username" /></div>
            <div class="field"><label>密码</label><input type="password" v-model="cred.password" /></div>
            <div class="field"><label>Cookies（JSON，可选）</label><textarea rows="3" v-model="cred.cookies"></textarea></div>
            <div class="field"><label>代理 URL（可选）</label><input v-model="cred.proxy" /></div>
          </template>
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
import { ref, onMounted } from 'vue'
import { api } from '../api'

const emit = defineEmits(['toast'])
const accounts = ref([])
const showModal = ref(false)
const editing = ref(false)
const editId = ref(null)
const form = ref({ name: '', provider: 'oracle', enabled: true, note: '' })
const cred = ref({})
const origCred = ref({})   // 编辑时脱敏值快照：用于判断字段是否被真正改动
const diagnosingId = ref(null)
const diagResult = ref(null)
const diagName = ref('')

function load() { api.accounts().then(r => accounts.value = r).catch(e => emit('toast', e.message)) }
function providerLabel(p) { return { oracle: 'Oracle Cloud', dmit: 'DMIT', bandwagon: '搬瓦工', wap: 'WAP / HiNet', hetzner_auction: 'Hetzner 拍卖机', whmcs: '通用 WHMCS' }[p] || p }
function openCreate() {
  editing.value = false; editId.value = null
  form.value = { name: '', provider: 'oracle', enabled: true, note: '' }
  cred.value = {}; origCred.value = {}; showModal.value = true
}
async function openEdit(a) {
  editing.value = true; editId.value = a.id
  form.value = { name: a.name, provider: a.provider, enabled: a.enabled, note: a.note }
  cred.value = {}; origCred.value = {}; showModal.value = true
  // 回填脱敏值（****），让用户看清哪些字段已有值，而不是一片空白分不清真空/假空。
  try {
    const masked = await api.accountCredentials(a.id) || {}
    cred.value = { ...masked }
    origCred.value = { ...masked }
  } catch (e) { emit('toast', '凭证回显失败：' + e.message) }
}
async function save() {
  if (!form.value.name) { emit('toast', '请填写名称'); return }
  // 只提交用户真正改动的字段：脱敏值（未改动）与空值一律不提交，
  // 避免把 **** 掩码当成真实凭证写回，也不会误清空未动的字段。
  const changed = {}
  for (const [k, v] of Object.entries(cred.value)) {
    if (v === origCred.value[k]) continue       // 未改动（仍是脱敏值）
    if (typeof v === 'string' && !v.trim()) continue  // 留空 = 保持原值
    changed[k] = v
  }
  const payload = { ...form.value, credentials: changed }
  try {
    if (editing.value) await api.updateAccount(editId.value, payload)
    else await api.createAccount(payload)
    showModal.value = false; emit('toast', '已保存'); load()
  } catch (e) { emit('toast', '保存失败：' + e.message) }
}
async function remove(a) {
  if (!confirm(`确认删除账号「${a.name}」？`)) return
  try { await api.deleteAccount(a.id); emit('toast', '已删除'); load() } catch (e) { emit('toast', e.message) }
}
async function doDiagnose(a) {
  if (diagnosingId.value !== null) return
  diagnosingId.value = a.id; diagResult.value = null; diagName.value = a.name
  try { diagResult.value = await api.diagnoseBudget(a.id) }
  catch (e) { emit('toast', '诊断失败：' + e.message) }
  finally { diagnosingId.value = null }
}
onMounted(load)
</script>
