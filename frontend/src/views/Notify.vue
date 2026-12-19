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
        <div class="field"><label>发件人域名白名单（逗号分隔，留空=不限制）</label><input v-model="imap.sender_domains" placeholder="oracle.com, oraclecloud.com" /></div>
        <div class="field"><label>暗号 TRIGGER_TOKEN（可选，防伪造告警）</label><input v-model="imap.trigger_token" placeholder="如 guard-x7k9p2，留空则不校验" /></div>
        <button class="primary" @click="saveImap">保存监控配置</button>
        <div class="hint" style="margin-top: 10px">命中条件三重校验：① 发件人域名在白名单 ② 主题/正文含熔断关键词 ③ 若填了暗号则必须含暗号。把暗号写进 OCI 预算名称（如 guard-x7k9p2），告警邮件会带上，别人伪造邮件也触发不了。熔断关键词在「设置」页配置。</div>
      </div>
    </div>

    <div class="card" style="margin-top: 18px">
      <div class="row between wrap gap" style="margin-bottom: 14px">
        <div>
          <h3 class="section-title" style="margin:0">秒级推送渠道（Telegram / Bark / Webhook）</h3>
          <div class="hint" style="margin-top:4px">抢特价机往往几十秒内售罄，建议至少开启 Telegram 或 Bark，补货通知将附带一键直达链接。</div>
        </div>
        <button class="primary" @click="saveChannels">保存推送渠道</button>
      </div>

      <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 16px">
        <div class="card" style="background: var(--panel-2); padding: 14px">
          <div class="row between" style="margin-bottom: 10px">
            <b>Telegram Bot</b>
            <label class="switch" style="margin:0"><input type="checkbox" v-model="channels.telegram.enabled" /><span>启用</span></label>
          </div>
          <div class="field"><label>Bot Token</label><input type="password" v-model="channels.telegram.bot_token" placeholder="123456:ABC-DEF..." /></div>
          <div class="field"><label>Chat ID</label><input v-model="channels.telegram.chat_id" placeholder="-1001234567890" /></div>
          <div class="field"><label>API Base（可选，反代地址）</label><input v-model="channels.telegram.api_base" placeholder="https://api.telegram.org" /></div>
          <button @click="testChannel('telegram')">测试 TG</button>
        </div>

        <div class="card" style="background: var(--panel-2); padding: 14px">
          <div class="row between" style="margin-bottom: 10px">
            <b>Bark（iOS 强提醒）</b>
            <label class="switch" style="margin:0"><input type="checkbox" v-model="channels.bark.enabled" /><span>启用</span></label>
          </div>
          <div class="field"><label>推送 URL</label><input v-model="channels.bark.url" placeholder="https://api.day.app/YOUR_KEY" /></div>
          <div class="field"><label>铃声</label><input v-model="channels.bark.sound" placeholder="alarm" /></div>
          <div class="field"><label>分组</label><input v-model="channels.bark.group" placeholder="CloudSentinel" /></div>
          <button @click="testChannel('bark')">测试 Bark</button>
        </div>

        <div class="card" style="background: var(--panel-2); padding: 14px">
          <div class="row between" style="margin-bottom: 10px">
            <b>Webhook（飞书 / 钉钉 / 企业微信 / 通用）</b>
            <label class="switch" style="margin:0"><input type="checkbox" v-model="channels.webhook.enabled" /><span>启用</span></label>
          </div>
          <div class="field">
            <label>类型</label>
            <select v-model="channels.webhook.type">
              <option value="generic">通用 JSON</option>
              <option value="feishu">飞书机器人</option>
              <option value="dingtalk">钉钉机器人</option>
              <option value="wecom">企业微信机器人</option>
            </select>
          </div>
          <div class="field"><label>Webhook URL</label><input v-model="channels.webhook.url" placeholder="https://..." /></div>
          <div class="field"><label>签名密钥（通用模式可选）</label><input type="password" v-model="channels.webhook.secret" /></div>
          <button @click="testChannel('webhook')">测试 Webhook</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { api } from '../api'

const emit = defineEmits(['toast'])
const smtp = ref({ host: '', port: 465, user: '', password: '', use_ssl: true })
const imap = ref({ host: '', port: 993, user: '', password: '', use_ssl: true, lookback_days: 1, sender_domains: 'oracle.com, oraclecloud.com', trigger_token: '' })
const receiver = ref('')
const channels = ref({
  telegram: { enabled: false, bot_token: '', chat_id: '', api_base: 'https://api.telegram.org' },
  bark: { enabled: false, url: '', sound: 'alarm', group: 'CloudSentinel' },
  webhook: { enabled: false, url: '', secret: '', type: 'generic' },
})

async function load() {
  try {
    const s = await api.getSetting('smtp_config') || {}
    smtp.value = { host: s.host || '', port: s.port || 465, user: s.user || '', password: s.password || '', use_ssl: s.use_ssl !== false }
    const r = await api.getSetting('notify_email')
    receiver.value = Array.isArray(r) ? r.join(', ') : (typeof r === 'string' ? r : (r?.value || ''))
    const i = await api.getSetting('imap_config') || {}
    const domains = i.sender_domains
    imap.value = {
      host: i.host || '', port: i.port || 993, user: i.user || '', password: i.password || '',
      use_ssl: i.use_ssl !== false, lookback_days: i.lookback_days || 1,
      sender_domains: Array.isArray(domains) ? domains.join(', ') : (domains || 'oracle.com, oraclecloud.com'),
      trigger_token: i.trigger_token || ''
    }
    const chRaw = await api.getSetting('notify_channels') || {}
    const ch = (chRaw && typeof chRaw.value === 'object') ? chRaw.value : chRaw
    if (ch && typeof ch === 'object') {
      channels.value = {
        telegram: { ...channels.value.telegram, ...(ch.telegram || {}) },
        bark: { ...channels.value.bark, ...(ch.bark || {}) },
        webhook: { ...channels.value.webhook, ...(ch.webhook || {}) },
      }
    }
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
async function saveChannels() {
  try {
    await api.setSetting('notify_channels', { value: JSON.parse(JSON.stringify(channels.value)) })
    emit('toast', '推送渠道已保存')
  } catch (e) { emit('toast', e.message) }
}
async function sendTest() {
  try { const r = await api.testEmail('email'); emit('toast', r.ok ? '测试邮件已发送' : '发送失败，请检查配置') } catch (e) { emit('toast', e.message) }
}
async function testChannel(ch) {
  try {
    const r = await api.testEmail(ch)
    emit('toast', r.ok ? `${ch} 测试通知已发送` : `${ch} 发送失败，请检查配置与事件日志`)
  } catch (e) { emit('toast', e.message) }
}
onMounted(load)
</script>
