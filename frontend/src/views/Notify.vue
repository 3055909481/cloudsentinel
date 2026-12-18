<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">通知中心</h1>
        <p class="page-desc">邮件通道配置 · 抢到 / 有货 / 熔断告警</p>
      </div>
      <button @click="sendTest">发送测试邮件</button>
    </div>

    <div class="split">
      <div class="card">
        <h3 class="section-title">SMTP 邮件配置</h3>
        <div class="field"><label>SMTP 服务器</label><input v-model="smtp.host" placeholder="smtp.qq.com" /></div>
        <div class="grid" style="grid-template-columns: 1fr 1fr; gap: 12px">
          <div class="field"><label>端口</label><input type="number" v-model.number="smtp.port" placeholder="465" /></div>
          <div class="field row-inline">
            <label class="switch" style="margin:0"><input type="checkbox" v-model="smtp.use_ssl" /><span>SSL (465)</span></label>
          </div>
        </div>
        <div class="field"><label>发件邮箱</label><input v-model="smtp.user" placeholder="you@qq.com" /></div>
        <div class="field"><label>授权码 / 密码</label><input type="password" v-model="smtp.password" /></div>
        <div class="field"><label>收件邮箱（多个用逗号分隔）</label><input v-model="receiver" placeholder="a@qq.com, b@163.com" /></div>
        <button class="primary" @click="save">保存配置</button>
        <div class="hint" style="margin-top: 10px">QQ 邮箱在「设置 → 账户 → POP3/IMAP」开启 SMTP 并生成授权码；163 邮箱同理开启授权码。</div>
      </div>

      <div class="card">
        <h3 class="section-title">邮箱监控（熔断触发源 B）</h3>
        <div class="field"><label>IMAP 服务器</label><input v-model="imap.host" placeholder="imap.qq.com" /></div>
        <div class="grid" style="grid-template-columns: 1fr 1fr; gap: 12px">
          <div class="field"><label>端口</label><input type="number" v-model.number="imap.port" placeholder="993" /></div>
          <div class="field row-inline"><label class="switch" style="margin:0"><input type="checkbox" v-model="imap.use_ssl" /><span>SSL</span></label></div>
        </div>
        <div class="field"><label>邮箱账号</label><input v-model="imap.user" /></div>
        <div class="field"><label>授权码</label><input type="password" v-model="imap.password" /></div>
        <div class="field"><label>回溯天数</label><input type="number" v-model.number="imap.lookback_days" /></div>
        <button class="primary" @click="saveImap">保存监控配置</button>
        <div class="hint" style="margin-top: 10px">扫描最近 N 天邮件，命中熔断关键词即触发全局熔断。关键词在「设置」页配置。</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { api } from '../api'

const emit = defineEmits(['toast'])
const smtp = ref({ host: '', port: 465, user: '', password: '', use_ssl: true })
const imap = ref({ host: '', port: 993, user: '', password: '', use_ssl: true, lookback_days: 1 })
const receiver = ref('')

async function load() {
  try {
    const s = await api.getSetting('smtp_config') || {}
    smtp.value = { host: s.host || '', port: s.port || 465, user: s.user || '', password: s.password || '', use_ssl: s.use_ssl !== false }
    const r = await api.getSetting('notify_email')
    receiver.value = Array.isArray(r) ? r.join(', ') : (typeof r === 'string' ? r : (r?.value || ''))
    const i = await api.getSetting('imap_config') || {}
    imap.value = { host: i.host || '', port: i.port || 993, user: i.user || '', password: i.password || '', use_ssl: i.use_ssl !== false, lookback_days: i.lookback_days || 1 }
  } catch (e) { emit('toast', e.message) }
}
async function save() {
  try {
    await api.setSetting('smtp_config', { ...smtp.value })
    await api.setSetting('notify_email', { value: receiver.value })
    emit('toast', '邮件配置已保存')
  } catch (e) { emit('toast', e.message) }
}
async function saveImap() {
  try { await api.setSetting('imap_config', { ...imap.value }); emit('toast', '监控配置已保存') } catch (e) { emit('toast', e.message) }
}
async function sendTest() {
  try { const r = await api.testEmail(); emit('toast', r.ok ? '测试邮件已发送' : '发送失败，请检查配置') } catch (e) { emit('toast', e.message) }
}
onMounted(load)
</script>
