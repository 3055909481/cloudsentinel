<template>
  <div class="login-wrap">
    <div class="login-card">
      <div class="brand">
        <div class="brand-mark">V</div>
        <div>
          <div style="font-size:16px;font-weight:600">云猎哨兵</div>
          <div class="muted" style="font-size:11px">CloudSentinel</div>
        </div>
      </div>

      <form @submit.prevent="doLogin">
        <div class="field">
          <label>访问密码</label>
          <input type="password" v-model="password" placeholder="请输入面板密码" autofocus autocomplete="current-password" />
        </div>
        <div v-if="error" class="login-error">{{ error }}</div>
        <button type="submit" class="primary" style="width:100%;margin-top:8px" :disabled="loading">
          {{ loading ? '登录中…' : '登录' }}
        </button>
      </form>

      <div class="login-hint">
        密码来源：环境变量 <code>PANEL_PASSWORD</code>，或在设置页修改。<br>
        若未设置，首次启动会生成随机密码并打印到容器日志与 <code>data/panel_password.txt</code>。
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { api, setToken, getToken } from '../api'

const router = useRouter()
const password = ref('')
const error = ref('')
const loading = ref(false)

async function doLogin() {
  if (!password.value) { error.value = '请输入密码'; return }
  loading.value = true
  error.value = ''
  try {
    const r = await api.login(password.value)
    setToken(r.token)
    window.dispatchEvent(new Event('auth-changed'))
    router.replace('/')
  } catch (e) {
    error.value = e.message || '登录失败'
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  if (getToken()) router.replace('/')
})
</script>

<style scoped>
.login-wrap { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 20px; }
.login-card { width: 100%; max-width: 380px; background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 30px; }
@media (max-width: 480px) { .login-card { padding: 22px 18px; } }
.brand { display: flex; align-items: center; gap: 12px; margin-bottom: 26px; }
.brand-mark { width: 42px; height: 42px; border-radius: 11px; background: var(--accent); color: #fff; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 22px; }
.login-error { color: var(--danger); font-size: 12px; margin-top: 6px; }
.login-hint { margin-top: 22px; padding-top: 16px; border-top: 1px solid var(--border); color: var(--muted); font-size: 11px; line-height: 1.7; }
</style>
