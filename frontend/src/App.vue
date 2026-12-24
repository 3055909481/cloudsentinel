<template>
  <div v-if="$route.meta.public" class="public-view">
    <router-view @toast="showToast" />
  </div>
  <div v-else class="layout">
    <div v-if="menuOpen" class="drawer-mask" @click="menuOpen = false"></div>
    <aside class="sidebar" :class="{ open: menuOpen }">
      <div class="brand">
        <div class="brand-mark">V</div>
        <div>
          <div class="brand-name">云猎哨兵</div>
          <div class="brand-sub">CloudSentinel<span v-if="version"> · {{ version }}</span></div>
        </div>
        <button class="drawer-close" aria-label="关闭菜单" @click="menuOpen = false">✕</button>
      </div>

      <nav class="nav">
        <router-link
          v-for="item in menu"
          :key="item.path"
          :to="item.path"
          class="nav-item"
          :class="{ active: $route.path === item.path }"
          @click="menuOpen = false"
        >
          <span class="nav-icon" v-html="icons[item.meta.icon]"></span>
          <span>{{ item.meta.title }}</span>
          <span v-if="item.path === '/breaker' && tripped" class="nav-alert"></span>
        </router-link>
      </nav>

      <div class="side-foot">
        <div class="side-status">
          <span class="dot" :class="tripped ? 'danger' : 'success'"></span>
          {{ tripped ? '熔断中' : '熔断已布防' }}
        </div>
        <button class="theme-toggle" @click="toggleTheme">{{ theme === 'dark' ? '浅色主题' : '深色主题' }}</button>
        <button class="theme-toggle" style="margin-top:8px" @click="logout">退出登录</button>
      </div>
    </aside>

    <main class="main">
      <header class="topbar">
        <div class="topbar-left">
          <button class="menu-btn" aria-label="打开菜单" @click="menuOpen = !menuOpen">
            <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h16"/></svg>
          </button>
          <div class="crumb">{{ $route.meta.title }}</div>
          <span v-if="tripped" class="dot danger topbar-alert" title="熔断中"></span>
        </div>
        <div class="topbar-actions">
          <span v-if="version" class="badge muted version-badge" style="font-size:11px">{{ version }}</span>
          <span class="muted clock-text" style="font-size:12px">{{ clock }}</span>
          <button class="logout-btn" style="font-size:12px" @click="logout">退出</button>
        </div>
      </header>
      <div class="content">
        <router-view @toast="showToast" />
      </div>
    </main>

    <div v-if="toast" class="toast">{{ toast }}</div>
  </div>
</template>

<script setup>
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { api, setToken, getToken } from './api'
import { menuItems } from './router'

const router = useRouter()
const route = useRoute()
const menu = menuItems()
const menuOpen = ref(false)
const tripped = ref(false)
watch(() => route.fullPath, () => { menuOpen.value = false })
const version = ref('')
const theme = ref(localStorage.getItem('theme') || 'dark')
const clock = ref('')
const toast = ref('')
let toastTimer
let clockTimer

const icons = {
  grid: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>',
  tasks: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 6h11M9 12h11M9 18h11"/><path d="M3 6l2 2 3-3M3 12l2 2 3-3M3 18l2 2 3-3"/></svg>',
  server: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="4" width="18" height="6" rx="1"/><rect x="3" y="14" width="18" height="6" rx="1"/><path d="M7 7h.01M7 17h.01"/></svg>',
  shield: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7z"/><path d="M9 12l2 2 4-4"/></svg>',
  key: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="8" cy="15" r="4"/><path d="M11 12l8-8M17 3l3 3M14 6l3 3"/></svg>',
  bell: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4"/></svg>',
  list: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></svg>',
  gear: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="3"/><path d="M19 12a7 7 0 0 0-.1-1l2-1.6-2-3.4-2.4 1a7 7 0 0 0-1.7-1L14.5 3h-4l-.4 2.9a7 7 0 0 0-1.7 1l-2.4-1-2 3.4 2 1.6a7 7 0 0 0 0 2l-2 1.6 2 3.4 2.4-1a7 7 0 0 0 1.7 1l.4 2.9h4l.4-2.9a7 7 0 0 0 1.7-1l2.4 1 2-3.4-2-1.6a7 7 0 0 0 .1-1z"/></svg>',
}

function applyTheme() {
  document.documentElement.setAttribute('data-theme', theme.value)
  localStorage.setItem('theme', theme.value)
}
function toggleTheme() {
  theme.value = theme.value === 'dark' ? 'light' : 'dark'
  applyTheme()
}
function showToast(msg) {
  toast.value = msg
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { toast.value = '' }, 2600)
}
function refreshBreaker() {
  if (!getToken()) return
  api.breaker().then(d => { tripped.value = d.tripped }).catch(() => {})
}
function loadVersion() {
  api.get('/api/health').then(d => {
    if (d && d.version) version.value = String(d.version).startsWith('v') ? d.version : `v${d.version}`
  }).catch(() => {})
}
function logout() {
  setToken('')
  router.replace('/login')
  window.dispatchEvent(new Event('auth-changed'))
}

onMounted(() => {
  applyTheme()
  refreshBreaker()
  loadVersion()
  clockTimer = setInterval(() => {
    clock.value = new Date().toLocaleString('zh-CN', { hour12: false })
  }, 1000)
  window.addEventListener('breaker-changed', refreshBreaker)
})
onUnmounted(() => {
  clearInterval(clockTimer)
  window.removeEventListener('breaker-changed', refreshBreaker)
})
</script>

<style scoped>
.layout { display: flex; min-height: 100%; }
.sidebar { width: 210px; flex-shrink: 0; background: var(--panel); border-right: 1px solid var(--border); display: flex; flex-direction: column; position: sticky; top: 0; height: 100vh; }
.brand { display: flex; align-items: center; gap: 10px; padding: 18px 16px; border-bottom: 1px solid var(--border); }
.brand-mark { width: 34px; height: 34px; border-radius: 9px; background: var(--accent); color: #fff; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 18px; flex-shrink: 0; }
.brand-name { font-weight: 600; font-size: 14px; }
.brand-sub { color: var(--muted); font-size: 10px; }
.drawer-close { display: none; margin-left: auto; padding: 4px 8px; }
.nav { padding: 10px 8px; flex: 1; overflow: auto; }
.nav-item { display: flex; align-items: center; gap: 11px; padding: 10px 12px; border-radius: 8px; color: var(--muted); font-size: 13px; margin-bottom: 2px; position: relative; }
.nav-item:hover { background: var(--panel-2); color: var(--fg); }
.nav-item.active { background: var(--accent-dim); color: var(--accent); font-weight: 500; }
.nav-icon { display: flex; width: 17px; }
.nav-alert { margin-left: auto; width: 7px; height: 7px; border-radius: 50%; background: var(--danger); }
.side-foot { padding: 12px 16px; border-top: 1px solid var(--border); }
.side-status { font-size: 12px; display: flex; align-items: center; gap: 7px; margin-bottom: 10px; }
.theme-toggle { width: 100%; font-size: 12px; }
.main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.topbar { height: 56px; border-bottom: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; padding: 0 26px; background: var(--panel); }
.topbar-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
.topbar-actions { display: flex; align-items: center; }
.menu-btn, .drawer-mask, .topbar-alert { display: none; }
.crumb { font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.content { padding: 24px 26px; flex: 1; min-width: 0; }

@media (max-width: 768px) {
  .sidebar {
    position: fixed;
    left: 0; top: 0; bottom: 0;
    width: 250px;
    height: 100vh;
    height: 100dvh;
    z-index: 60;
    transform: translateX(-100%);
    transition: transform .22s ease;
    box-shadow: 4px 0 24px rgba(0,0,0,.35);
  }
  .sidebar.open { transform: translateX(0); }
  .drawer-mask { display: block; position: fixed; inset: 0; background: rgba(0,0,0,.5); z-index: 55; }
  .drawer-close { display: inline-flex; }
  .menu-btn { display: inline-flex; align-items: center; justify-content: center; width: 34px; height: 34px; padding: 0; flex-shrink: 0; }
  .topbar-alert { display: inline-block; flex-shrink: 0; }
  .topbar { padding: 0 12px; height: 52px; }
  .clock-text, .version-badge { display: none; }
  .logout-btn { padding: 5px 10px; }
  .content { padding: 14px 12px calc(20px + env(safe-area-inset-bottom)); }
}
</style>
