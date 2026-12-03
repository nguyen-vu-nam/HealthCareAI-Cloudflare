// Khi truy cập bằng localhost hoặc IP LAN, API tự dùng cùng hostname với frontend.
const API = (import.meta.env.VITE_API_URL || '/api').replace(/\/$/, '')

export function getToken() {
  return localStorage.getItem('hc_access')
}

export function setTokens(access: string, refresh: string) {
  localStorage.setItem('hc_access', access)
  localStorage.setItem('hc_refresh', refresh)
}

export function clearTokens() {
  localStorage.removeItem('hc_access')
  localStorage.removeItem('hc_refresh')
}

let refreshInFlight: Promise<string | null> | null = null

async function refreshAccessToken(): Promise<string | null> {
  if (refreshInFlight) return refreshInFlight

  refreshInFlight = (async () => {
    try {
      const refresh = localStorage.getItem('hc_refresh')
      if (!refresh) return null

      const response = await fetch(`${API}/auth/token/refresh/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh })
      })

      if (!response.ok) return null

      const data = await response.json()
      if (!data.access) return null

      localStorage.setItem('hc_access', data.access)

      // Hỗ trợ cả trường hợp backend bật refresh token rotation.
      if (data.refresh) {
        localStorage.setItem('hc_refresh', data.refresh)
      }

      return data.access as string
    } catch {
      return null
    }
  })()

  try {
    return await refreshInFlight
  } finally {
    refreshInFlight = null
  }
}

function notifyAuthExpired() {
  clearTokens()
  window.dispatchEvent(new Event('hc:auth-expired'))
}

export async function api(path: string, options: RequestInit = {}) {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(options.headers as Record<string, string> || {})
  }

  const sendRequest = (token: string | null) => {
    const requestHeaders = { ...headers }

    if (token) {
      requestHeaders.Authorization = `Bearer ${token}`
    } else {
      delete requestHeaders.Authorization
    }

    return fetch(`${API}${path}`, {
      ...options,
      headers: requestHeaders
    })
  }

  let response = await sendRequest(getToken())

  // Không refresh lặp lại chính endpoint refresh hoặc endpoint đăng nhập.
  const isAuthEndpoint =
    path.includes('/auth/token/') ||
    path.includes('/auth/register/')

  if (response.status === 401 && !isAuthEndpoint) {
    const newAccess = await refreshAccessToken()

    if (newAccess) {
      response = await sendRequest(newAccess)
    } else {
      notifyAuthExpired()
    }
  }

  const data = await response.json().catch(() => ({}))

  if (!response.ok) {
    throw new Error(
      data.detail ||
      Object.values(data).flat().join(' ') ||
      'Có lỗi xảy ra'
    )
  }

  return data
}

export async function login(username: string, password: string) {
  const res = await api('/auth/token/', {
    method: 'POST',
    body: JSON.stringify({ username, password })
  })

  setTokens(res.access, res.refresh)
  return res
}

export async function register(payload: Record<string, string>) {
  return api('/auth/register/', {
    method: 'POST',
    body: JSON.stringify(payload)
  })
}
