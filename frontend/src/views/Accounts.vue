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
            <td style="font-weight: 500">{{ a.name }}</td>
            <td><span class="badge info">{{ providerLabel(a.provider) }}</span></td>
            <td><span class="badge" :class="a.enabled ? 'success' : 'muted'">{{ a.enabled ? '启用' : '停用' }}</span></td>
            <td class="muted">{{ (a.credential_keys || []).join(', ') || '—' }}</td>
            <td class="muted">{{ a.note || '—' }}</td>
            <td>
              <div class="row gap" style="justify-content: flex-end">
                <button @click="openEdit(a)">编辑</button>
                <button class="danger" @click="remove(a)">删除</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty">暂无账号，点击右上角新建</div>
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
            <option value="wap">WAP / HiNet</option>
            <option value="whmcs">通用 WHMCS</option>
          </select>
        </div>
        <div class="field row-inline">
          <label class="switch" style="margin:0"><input type="checkbox" v-model="form.enabled" /><span>启用</span></label>
        </div>
        <div class="field"><label>备注</label><input v-model="form.note" /></div>

        <div class="card" style="background: var(--panel-2); padding: 14px">
          <h3 class="section-title" style="margin-bottom: 6px">凭证（加密存储）</h3>
          <div class="hint" style="margin-bottom: 12px">留空表示保持原值不变</div>
          <template v-if="form.provider === 'oracle'">
            <div class="field"><label>User OCID</label><input v-model="cred.user_ocid" /></div>
            <div class="field"><label>Tenancy OCID</label><input v-model="cred.tenancy_ocid" /></div>
            <div class="field"><label>API Key Fingerprint</label><input v-model="cred.fingerprint" /></div>
            <div class="field"><label>Region（抢机区域）</label><input v-model="cred.region" placeholder="ap-tokyo-1" /></div>
            <div class="field"><label>Home Region（可选，查费用/流量用）</label><input v-model="cred.home_region" placeholder="留空自动识别，404 时手动填如 us-ashburn-1" /><div class="hint">OCI 费用/流量数据只在租户 Home Region 提供；自动识别失败时手动填写。</div></div>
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

function load() { api.accounts().then(r => accounts.value = r).catch(e => emit('toast', e.message)) }
function providerLabel(p) { return { oracle: 'Oracle Cloud', dmit: 'DMIT', wap: 'WAP / HiNet', whmcs: '通用 WHMCS' }[p] || p }
function openCreate() { editing.value = false; editId.value = null; form.value = { name: '', provider: 'oracle', enabled: true, note: '' }; cred.value = {}; showModal.value = true }
function openEdit(a) { editing.value = true; editId.value = a.id; form.value = { name: a.name, provider: a.provider, enabled: a.enabled, note: a.note }; cred.value = {}; showModal.value = true }
async function save() {
  if (!form.value.name) { emit('toast', '请填写名称'); return }
  const payload = { ...form.value, credentials: cred.value }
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
onMounted(load)
</script>
