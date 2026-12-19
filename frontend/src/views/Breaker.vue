<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">预算与熔断</h1>
        <p class="page-desc">预算 API 区分停机（付费机/免费 ARM） + 邮箱全局熔断 · 双通道防超支</p>
      </div>
      <span class="badge" :class="b.tripped ? 'danger' : 'success'" style="font-size: 13px; padding: 6px 14px">
        <span class="dot" :class="b.tripped ? 'danger' : 'success'"></span>
        {{ b.tripped ? '熔断中' : '正常' }}
      </span>
    </div>

    <div class="grid metrics" style="margin-bottom: 18px">
      <div class="metric">
        <div class="label">本月费用</div>
        <div class="value">${{ (b.monthly_cost || 0).toFixed(2) }}</div>
      </div>
      <div class="metric">
        <div class="label">预算阈值</div>
        <div class="value">${{ (b.budget_limit || 0).toFixed(2) }}</div>
      </div>
      <div class="metric">
        <div class="label">预算检查</div>
        <div class="value" style="font-size: 15px; margin-top: 10px">{{ fmt(b.last_budget_check) }}</div>
      </div>
      <div class="metric">
        <div class="label">邮箱检查</div>
        <div class="value" style="font-size: 15px; margin-top: 10px">{{ fmt(b.last_mail_check) }}</div>
      </div>
    </div>

    <!-- 邮箱监控健康状态 -->
    <div class="card" style="margin-bottom: 18px">
      <div class="row between wrap gap" style="margin-bottom: 12px">
        <div class="row gap" style="align-items:center">
          <h3 class="section-title" style="margin:0">邮箱监控状态</h3>
          <span class="badge" :class="mailHealthy ? 'success' : (mail.last_status === 'never' ? 'muted' : 'warning')">
            <span class="dot" :class="mailHealthy ? 'success' : (mail.last_status === 'never' ? '' : 'warning')"></span>
            {{ mailHealthy ? '正常' : (mail.last_status === 'never' ? '从未运行' : '异常') }}
          </span>
        </div>
        <div class="row gap">
          <button :disabled="checking" @click="doCheckMail">{{ checking ? '检查中…' : '立即检查' }}</button>
          <button :disabled="diagnosing" @click="doDiagnoseMail">{{ diagnosing ? '诊断中…' : '诊断连接' }}</button>
        </div>
      </div>
      <div class="detail-grid">
        <span class="detail-k">上次成功</span><span class="detail-v">{{ fmtFull(mail.last_success) }}</span>
        <span class="detail-k">上次尝试</span><span class="detail-v">{{ fmtFull(mail.last_check) }}</span>
        <span class="detail-k">上次结果</span><span class="detail-v">{{ mail.last_message || '—' }}</span>
        <span class="detail-k">连续失败</span><span class="detail-v">{{ mail.consecutive_failures || 0 }} 次</span>
        <span class="detail-k">检查间隔</span><span class="detail-v">{{ mail.check_interval || 300 }} 秒</span>
        <span class="detail-k">退避至</span><span class="detail-v">{{ fmtFull(mail.backoff_until) }}</span>
      </div>
      <div v-if="!mailHealthy && mail.reason" class="hint" style="margin-top: 10px; color: var(--warning)">
        {{ mail.reason }}
      </div>
      <div class="field row-inline" style="margin-top: 12px; align-items: center">
        <label style="margin:0; white-space:nowrap">检查周期（秒）</label>
        <input type="number" min="60" max="86400" step="60" v-model.number="mailInterval"
               style="width: 110px" :disabled="savingInterval" />
        <button @click="saveMailInterval" :disabled="savingInterval">{{ savingInterval ? '保存中…' : '应用周期' }}</button>
      </div>
      <div class="hint" style="margin-top: 8px">
        采用长连接保活：登录一次后靠 NOOP 检测新邮件，不再每分钟登录，彻底避开 163/QQ 的登录限流。此周期是「新邮件检测间隔」，建议 60~300 秒；连接断开才自动重登。「立即检查」手动验证一次；「诊断连接」分阶段定位失败点。
      </div>
      <div v-if="diagnosis" class="card" style="background: var(--panel-2); padding: 12px; margin-top: 12px">
        <div class="row between" style="margin-bottom: 8px">
          <b>邮箱连接诊断</b>
          <span class="badge" :class="diagnosis.ok ? 'success' : 'danger'">{{ diagnosis.ok ? '全部通过' : '存在失败' }}</span>
        </div>
        <div class="hint" style="margin-bottom: 8px">{{ diagnosis.host }}:{{ diagnosis.port }} · SSL {{ diagnosis.use_ssl }} · {{ diagnosis.user }}</div>
        <div v-for="(s, i) in diagnosis.steps" :key="i" style="margin-bottom: 6px; font-size: 13px">
          <span class="badge" :class="s.ok ? 'success' : 'danger'" style="padding: 0 6px; margin-right: 8px">{{ s.ok ? '✓' : '✗' }}</span>
          <b>{{ s.step }}</b> <span class="muted">{{ s.detail }}</span>
        </div>
        <div v-if="diagnosis.suggestion" class="hint" style="margin-top: 10px; color: var(--warning)">{{ diagnosis.suggestion }}</div>
      </div>
    </div>

    <div v-if="b.tripped" class="card" style="border-color: var(--danger); margin-bottom: 18px">
      <div class="row between wrap gap">
        <div>
          <h3 class="section-title" style="color: var(--danger); margin: 0 0 6px">熔断已触发</h3>
          <div>原因：{{ b.reason }}</div>
          <div class="muted" style="font-size: 12px">触发时间：{{ fmtFull(b.tripped_at) }}</div>
        </div>
        <button class="success" @click="doReset">人工解除熔断</button>
      </div>
    </div>

    <div class="split">
      <div class="card">
        <h3 class="section-title">熔断参数</h3>
        <div class="field row-inline">
          <label class="switch" style="margin: 0">
            <input type="checkbox" v-model="cfg.armed" />
            <span>熔断布防（关闭后收到信号不会触发）</span>
          </label>
        </div>
        <div class="field row-inline">
          <label class="switch" style="margin: 0">
            <input type="checkbox" v-model="cfg.dry_run" />
            <span>DRY_RUN 演练模式（只发通知，不真实停机）</span>
          </label>
        </div>
        <div class="field row-inline">
          <label class="switch" style="margin: 0">
            <input type="checkbox" v-model="cfg.stop_paid" />
            <span>超支时停机付费机器（关闭则只告警不停付费机）</span>
          </label>
          <div class="hint">预算超支按来源区分处理：付费机停对应实例；免费机超额则停最新的 ARM（保留 AMD 与旧机）。</div>
        </div>
        <div class="field">
          <label>预算阈值（USD，建议 0.01~0.70）</label>
          <input type="number" step="0.01" v-model.number="cfg.budget_limit" />
          <div class="hint">Oracle 2026 年 6 月已把 ARM 免费额度减半到 2+12，PAYG 上更高规格可能计费，建议设置较低阈值</div>
        </div>
        <div class="field">
          <label>邮箱熔断关键词（逗号分隔，命中主题或正文即触发）</label>
          <input v-model="cfg.keywords" placeholder="budget exceeded, 预算已超, 超出预算, 费用警告" />
          <div class="hint">邮箱监控的触发源 B 使用这些关键词。发件人域名白名单与暗号在「通知中心」页配置。</div>
        </div>
        <button class="primary" @click="saveConfig">保存参数</button>

        <div style="border-top: 1px solid var(--border); margin-top: 20px; padding-top: 18px">
          <h3 class="section-title">手动操作</h3>
          <div class="row gap wrap">
            <button class="danger" @click="doTrip">立即触发熔断</button>
            <button @click="doReset">解除熔断</button>
          </div>
        </div>
      </div>

      <div class="card">
        <h3 class="section-title">熔断机制</h3>
        <div class="timeline-item"><span class="badge info" style="padding:0 6px">A</span><span><b>预算 API · 区分处理</b><br><span class="muted">每 10 分钟查本月费用；付费机停对应实例，免费 ARM 超额停最新，AMD 保留（60 分钟冷却）</span></span></div>
        <div class="timeline-item"><span class="badge info" style="padding:0 6px">B</span><span><b>邮箱 IMAP · 全局熔断</b><br><span class="muted">按可配周期扫描超支关键词邮件，命中即停所有实例并锁死</span></span></div>
        <div class="timeline-item"><span class="badge warning" style="padding:0 6px">1</span><span><b>只停不删</b><br><span class="muted">保留数据与引导卷；保护名单除外</span></span></div>
        <div class="timeline-item"><span class="badge warning" style="padding:0 6px">2</span><span><b>暂停全部任务</b><br><span class="muted">含 DMIT / WAP 补货监控</span></span></div>
        <div class="timeline-item"><span class="badge warning" style="padding:0 6px">3</span><span><b>邮件告警</b><br><span class="muted">推送熔断详情到配置邮箱</span></span></div>
        <div class="hint" style="margin-top: 12px">熔断后需人工解除，且任务保持暂停状态，需逐个确认后重新启用，防止邮件延迟误恢复。</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import { api } from '../api'

const emit = defineEmits(['toast'])
const b = ref({})
const cfg = ref({ armed: true, dry_run: false, budget_limit: 0.7, keywords: '', stop_paid: true })
const mail = ref({})
const mailHealthy = ref(false)
const checking = ref(false)
const mailInterval = ref(300)
const savingInterval = ref(false)
const diagnosing = ref(false)
const diagnosis = ref(null)
function fmt(ts) { return ts ? new Date(ts).toLocaleTimeString('zh-CN', { hour12: false }) : '从未' }
function fmtFull(ts) { return ts ? new Date(ts).toLocaleString('zh-CN', { hour12: false }) : '—' }
function loadMailStatus() {
  api.mailStatus().then(r => {
    mail.value = r
    mailHealthy.value = !!r.healthy
    if (r.check_interval) mailInterval.value = r.check_interval
  }).catch(() => {})
}
async function saveMailInterval() {
  const v = Number(mailInterval.value)
  if (!Number.isFinite(v) || v < 60 || v > 86400) {
    emit('toast', '周期需在 60 ~ 86400 秒之间')
    return
  }
  savingInterval.value = true
  try {
    await api.setSetting('mail_check_interval', { value: v })
    emit('toast', `邮箱检查周期已设为 ${v} 秒`)
    loadMailStatus()
  } catch (e) { emit('toast', e.message) }
  finally { savingInterval.value = false }
}
async function doCheckMail() {
  if (checking.value) return
  checking.value = true
  try {
    const r = await api.checkMailNow()
    if (r.status === 'error') emit('toast', '检查失败：' + (r.error || '未知错误'))
    else if (r.status === 'tripped') emit('toast', '命中超支邮件，熔断已触发')
    else emit('toast', `检查完成：扫描 ${r.scanned ?? 0} 封`)
  } catch (e) { emit('toast', e.message) }
  finally { checking.value = false; loadMailStatus(); load() }
}
async function doDiagnoseMail() {
  if (diagnosing.value) return
  diagnosing.value = true
  diagnosis.value = null
  try {
    diagnosis.value = await api.diagnoseMail()
  } catch (e) { emit('toast', '诊断失败：' + e.message) }
  finally { diagnosing.value = false }
}
function load() {
  api.breaker().then(async r => {
    b.value = r
    cfg.value = { armed: r.armed, dry_run: r.dry_run, budget_limit: r.budget_limit, keywords: '', stop_paid: true }
    // 关键词与付费停机开关存在设置项里
    try {
      const kw = await api.getSetting('breaker_keywords')
      const val = kw?.value ?? kw
      cfg.value.keywords = Array.isArray(val) ? val.join(', ') : (typeof val === 'string' ? val : '')
    } catch (e) { /* 关键词读取失败不阻断页面 */ }
    try {
      const sp = await api.getSetting('stop_paid_on_budget')
      let v = sp?.value ?? sp
      if (v && typeof v === 'object') v = v.value
      cfg.value.stop_paid = v === undefined ? true : !!v
    } catch (e) { /* 开关读取失败用默认开启 */ }
  }).catch(e => emit('toast', e.message))
  loadMailStatus()
}
async function saveConfig() {
  try {
    await api.updateBreaker(cfg.value)
    const list = (cfg.value.keywords || '').split(',').map(x => x.trim()).filter(Boolean)
    await api.setSetting('breaker_keywords', { value: list })
    await api.setSetting('stop_paid_on_budget', { value: !!cfg.value.stop_paid })
    emit('toast', '参数已保存'); load()
  } catch (e) { emit('toast', e.message) }
}
async function doTrip() {
  if (!confirm('确认立即触发熔断？将停止所有实例并暂停全部任务。')) return
  try { await api.trip('手动触发', 'manual'); emit('toast', '熔断已触发'); window.dispatchEvent(new Event('breaker-changed')); load() } catch (e) { emit('toast', e.message) }
}
async function doReset() {
  if (!confirm('确认人工解除熔断？解除后任务仍处于暂停状态。')) return
  try { await api.resetBreaker(); emit('toast', '已解除'); window.dispatchEvent(new Event('breaker-changed')); load() } catch (e) { emit('toast', e.message) }
}
let mailTimer
onMounted(() => {
  load()
  mailTimer = setInterval(loadMailStatus, 30000)  // 每 30 秒刷新邮箱监控状态
})
onUnmounted(() => clearInterval(mailTimer))
</script>
