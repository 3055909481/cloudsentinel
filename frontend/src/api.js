const BASE = ''
const TOKEN_KEY = 'cloudsentinel_token'

export function getToken() { return localStorage.getItem(TOKEN_KEY) || '' }
export function setToken(t) { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY) }

function onUnauthorized() {
  setToken('')
  if (location.hash !== '#/login') {
    location.hash = '#/login'
    window.dispatchEvent(new Event('auth-changed'))
  }
}

async function request(path, options = {}) {
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) }
  const token = getToken()
  if (token) headers['Authorization'] = `Bearer ${token}`
  const res = await fetch(BASE + path, { ...options, headers })
  if (res.status === 401) {
    onUnauthorized()
    throw new Error('未登录或登录已过期')
  }
  if (!res.ok) {
    let msg = res.statusText
    try { msg = (await res.json()).detail || msg } catch (_) {}
    throw new Error(msg)
  }
  const text = await res.text()
  return text ? JSON.parse(text) : null
}

export const api = {
  get: (p) => request(p),
  post: (p, body) => request(p, { method: 'POST', body: body ? JSON.stringify(body) : undefined }),
  put: (p, body) => request(p, { method: 'PUT', body: JSON.stringify(body) }),
  del: (p) => request(p, { method: 'DELETE' }),

  authStatus: () => request('/api/auth/status'),
  login: (password) => request('/api/auth/login', { method: 'POST', body: JSON.stringify({ password }) }),
  changePassword: (old_password, new_password) => request('/api/auth/change-password', { method: 'POST', body: JSON.stringify({ old_password, new_password }) }),

  dashboard: () => request('/api/dashboard'),
  providers: () => request('/api/providers'),
  tasks: () => request('/api/tasks'),
  createTask: (b) => request('/api/tasks', { method: 'POST', body: JSON.stringify(b) }),
  updateTask: (id, b) => request(`/api/tasks/${id}`, { method: 'PUT', body: JSON.stringify(b) }),
  deleteTask: (id) => request(`/api/tasks/${id}`, { method: 'DELETE' }),
  toggleTask: (id) => request(`/api/tasks/${id}/toggle`, { method: 'POST' }),
  runTask: (id) => request(`/api/tasks/${id}/run`, { method: 'POST' }),
  clearCooldown: (id) => request(`/api/tasks/${id}/clear-cooldown`, { method: 'POST' }),
  taskRuns: (id, limit = 100) => request(`/api/tasks/${id}/runs?limit=${limit}`),
  clearTaskRuns: (id) => request(`/api/tasks/${id}/runs`, { method: 'DELETE' }),

  accounts: () => request('/api/accounts'),
  accountCredentials: (id) => request(`/api/accounts/${id}/credentials`),
  diagnoseBudget: (id) => request(`/api/accounts/${id}/diagnose-budget`, { method: 'POST' }),
  createAccount: (b) => request('/api/accounts', { method: 'POST', body: JSON.stringify(b) }),
  updateAccount: (id, b) => request(`/api/accounts/${id}`, { method: 'PUT', body: JSON.stringify(b) }),
  deleteAccount: (id) => request(`/api/accounts/${id}`, { method: 'DELETE' }),

  breaker: () => request('/api/breaker'),
  updateBreaker: (b) => request('/api/breaker', { method: 'PUT', body: JSON.stringify(b) }),
  trip: (reason, source) => request(`/api/breaker/trip?reason=${encodeURIComponent(reason)}&source=${source || 'manual'}`, { method: 'POST' }),
  resetBreaker: () => request('/api/breaker/reset', { method: 'POST' }),
  testEmail: (channel) => request('/api/breaker/test-email' + (channel ? '?channel=' + encodeURIComponent(channel) : ''), { method: 'POST' }),
  mailStatus: () => request('/api/breaker/mail-status'),
  checkMailNow: () => request('/api/breaker/check-mail-now', { method: 'POST' }),
  diagnoseMail: () => request('/api/breaker/diagnose-mail', { method: 'POST' }),

  events: (limit = 50) => request(`/api/events?limit=${limit}`),
  clearEvents: (params = {}) => {
    const q = new URLSearchParams()
    if (params.level) q.set('level', params.level)
    if (params.before_id != null) q.set('before_id', params.before_id)
    const qs = q.toString()
    return request(`/api/events${qs ? '?' + qs : ''}`, { method: 'DELETE' })
  },
  acquisitions: (limit = 50) => request(`/api/events/acquisitions?limit=${limit}`),

  instances: (force = false) => request(`/api/instances${force ? '?force=1' : ''}`),
  bandwidth: (force = false) => request(`/api/instances/bandwidth${force ? '?force=1' : ''}`),
  cacheStatus: () => request('/api/instances/cache-status'),
  bandwidthPolicy: () => request('/api/instances/bandwidth-policy'),
  saveBandwidthPolicy: (levels) => request('/api/instances/bandwidth-policy', { method: 'PUT', body: JSON.stringify({ levels }) }),
  bandwidthRestore: () => request('/api/instances/bandwidth-restore', { method: 'POST' }),
  setCacheInterval: (seconds) => request('/api/instances/cache-interval', { method: 'PUT', body: JSON.stringify({ seconds }) }),
  resizeInstance: (b) => request('/api/instances/resize', { method: 'POST', body: JSON.stringify(b) }),
  expandableInstances: () => request('/api/instances/expandable'),
  sshKeys: () => request('/api/sshkeys'),
  uploadSshKey: (b) => request('/api/sshkeys', { method: 'POST', body: JSON.stringify(b) }),
  deleteSshKey: (id) => request(`/api/sshkeys/${id}`, { method: 'DELETE' }),
  bindSshKey: (keyId, instanceId, accountId) => request(`/api/instances/bind?key_id=${keyId}&instance_id=${encodeURIComponent(instanceId)}${accountId ? '&account_id=' + accountId : ''}`, { method: 'POST' }),
  unbindSshKey: (keyId, instanceId) => request(`/api/instances/unbind?key_id=${keyId}&instance_id=${encodeURIComponent(instanceId)}`, { method: 'POST' }),
  sshPrivateUrl: (id) => `/api/sshkeys/${id}/private`,
  sshPublicUrl: (id) => `/api/sshkeys/${id}/public`,

  settings: () => request('/api/settings'),
  getSetting: (key) => request(`/api/settings/${key}`),
  setSetting: (key, value) => request(`/api/settings/${key}`, { method: 'PUT', body: JSON.stringify({ value }) }),
}
