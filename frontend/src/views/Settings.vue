<template>
  <div>
    <div class="row between" style="margin-bottom: 20px">
      <div>
        <h1 class="page-title">设置</h1>
        <p class="page-desc">熔断关键词 · ARM 规格策略 · 系统信息</p>
      </div>
      <button class="primary" @click="saveAll">保存全部</button>
    </div>

    <div class="split">
      <div class="card">
        <h3 class="section-title">熔断关键词</h3>
        <div class="hint" style="margin-bottom: 8px">邮件正文/标题命中任意关键词即触发熔断，逗号分隔</div>
        <textarea rows="4" v-model="keywords"></textarea>

        <div style="border-top: 1px solid var(--border); margin-top: 20px; padding-top: 18px">
          <h3 class="section-title">账单币种换算（→ 美元）</h3>
          <div class="hint" style="margin-bottom: 8px">
            熔断阈值以美元计。OCI 账单若返回非美元币种，按此处汇率折算成美元后再与阈值比较。格式为「1 美元 = N 单位本币」。
          </div>
          <div v-for="cur in fxCurrencies" :key="cur" class="field row-inline">
            <label style="width: 70px">{{ cur }}</label>
            <input type="number" step="0.0001" v-model.number="fxRates[cur]" :disabled="cur === 'USD'" />
          </div>
          <div class="hint" style="margin-top:8px">USD 固定为 1。汇率是静态参考值，需按当前行情手动更新；改后下次预算核对生效。</div>
        </div>

        <div style="border-top: 1px solid var(--border); margin-top: 20px; padding-top: 18px">
          <h3 class="section-title">Oracle ARM 规格策略</h3>
          <div class="field row-inline">
            <label class="switch" style="margin:0">
              <input type="checkbox" v-model="armHigh" />
              <span>全局允许高规格 3+18 / 4+24</span>
            </label>
          </div>
          <div class="hint">默认关闭：只抢免费额度内的 1+6 / 2+12。开启后高规格会标记为可选，但仍需在每个任务里单独允许。PAYG 上高规格可能计费。</div>
        </div>

        <div style="border-top: 1px solid var(--border); margin-top: 20px; padding-top: 18px">
          <h3 class="section-title">修改登录密码</h3>
          <div class="field"><label>原密码</label><input type="password" v-model="pwd.old" /></div>
          <div class="field"><label>新密码（至少 6 位）</label><input type="password" v-model="pwd.new" /></div>
          <button @click="doChangePwd">修改密码</button>
          <div class="hint" style="margin-top:6px">改密后所有设备的登录状态立即失效，需重新登录。</div>
        </div>

        <div style="border-top: 1px solid var(--border); margin-top: 20px; padding-top: 18px">
          <h3 class="section-title">数据</h3>
          <div class="row gap wrap">
            <button @click="exportData">导出全部配置</button>
            <span class="muted" style="font-size: 12px">数据保存在容器内 /app/data，请随容器一并挂载备份</span>
          </div>
        </div>
      </div>

      <div class="card">
        <h3 class="section-title">系统信息</h3>
        <div class="timeline-item"><span>版本</span><span style="margin-left:auto">{{ version }}</span></div>
        <div class="timeline-item"><span>部署方式</span><span style="margin-left:auto">单容器 · Docker</span></div>
        <div class="timeline-item"><span>数据库</span><span style="margin-left:auto">SQLite</span></div>
        <div class="timeline-item"><span>调度器</span><span style="margin-left:auto">APScheduler</span></div>
        <div class="timeline-item"><span>站点抢购</span><span style="margin-left:auto">Playwright</span></div>
        <div style="margin-top: 18px">
          <h3 class="section-title">扩展说明</h3>
          <div class="hint">
            新增商家只需在 <code>backend/app/providers/</code> 下新增一个继承 BaseProvider 的类，
            实现 <code>attempt()</code> / <code>stop_all()</code> / <code>spec_options()</code>，
            并在 <code>registry.py</code> 注册。前端配置表单由 Provider 的 <code>config_fields()</code> 自动生成，无需改前端代码。
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { api, setToken } from '../api'

const emit = defineEmits(['toast'])
const keywords = ref('')
const armHigh = ref(false)
const pwd = ref({ old: '', new: '' })
const version = ref('—')
const fxCurrencies = ['USD', 'CNY', 'EUR', 'JPY', 'GBP', 'HKD', 'TWD']
const fxDefault = { USD: 1, CNY: 7.2, EUR: 0.92, JPY: 150, GBP: 0.79, HKD: 7.8, TWD: 32 }
const fxRates = ref({ ...fxDefault })

async function load() {
  try {
    const kw = await api.getSetting('breaker_keywords')
    const val = kw?.value ?? kw
    keywords.value = Array.isArray(val) ? val.join(', ') : (typeof val === 'string' ? val : '')
    const ah = await api.getSetting('arm_allow_high_spec')
    armHigh.value = !!(ah?.value ?? ah)
    const fx = await api.getSetting('fx_rates')
    const fxv = fx?.value ?? fx
    if (fxv && typeof fxv === 'object') fxRates.value = { ...fxDefault, ...fxv }
    fxRates.value.USD = 1
    const health = await api.get('/api/health')
    version.value = health?.version ? 'v' + health.version : '—'
  } catch (e) { emit('toast', e.message) }
}
async function saveAll() {
  try {
    const list = keywords.value.split(',').map(x => x.trim()).filter(Boolean)
    await api.setSetting('breaker_keywords', { value: list })
    await api.setSetting('arm_allow_high_spec', { value: armHigh.value })
    const rates = {}
    for (const c of fxCurrencies) {
      const v = Number(fxRates.value[c])
      if (v > 0) rates[c] = v
    }
    rates.USD = 1
    await api.setSetting('fx_rates', { value: rates })
    emit('toast', '设置已保存')
  } catch (e) { emit('toast', e.message) }
}
async function doChangePwd() {
  if (!pwd.value.old || !pwd.value.new) { emit('toast', '请填写原密码和新密码'); return }
  try {
    const r = await api.changePassword(pwd.value.old, pwd.value.new)
    setToken(r.token)
    pwd.value = { old: '', new: '' }
    emit('toast', '密码已修改')
  } catch (e) { emit('toast', '修改失败：' + e.message) }
}
function exportData() {
  api.get('/api/settings').then(all => {
    const blob = new Blob([JSON.stringify(all, null, 2)], { type: 'application/json' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = 'cloudsentinel-settings.json'
    a.click()
    emit('toast', '配置已导出')
  }).catch(e => emit('toast', e.message))
}
onMounted(load)
</script>
