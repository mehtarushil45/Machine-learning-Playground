/**
 * AuthContext — cookie-based authentication state for the ML Platform.
 *
 * Architecture
 * ------------
 * Tokens live in httpOnly cookies set by the server — JavaScript never stores
 * them in localStorage or sessionStorage (Part C1 XSS protection).
 *
 * Access tokens are stored strictly in JS memory via apiClient's in-memory store.
 * The browser sends the httpOnly refresh cookie automatically on every same-origin
 * fetch with `credentials: "include"`.
 *
 * Session persistence across page reloads
 * ----------------------------------------
 * The session is persistent as long as the httpOnly cookie is alive. On each
 * page load, `useEffect` calls `restoreSession()` which hits /auth/me.
 */

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { getInMemoryAccessToken, resolveApiBase, setInMemoryAccessToken } from '../services/apiClient'
import { queryClient } from './queryClient'
import {
  AuthContext,
  type AuthUser,
  type LoginCredentials,
} from './authContextStore'

// ---------------------------------------------------------------------------
// API helpers (cookie-aware with in-memory token)
// ---------------------------------------------------------------------------

const API_BASE = resolveApiBase()

async function fetchWithTimeout(url: string, init: RequestInit = {}, timeoutMs = 15000): Promise<Response> {
  const controller = new AbortController()
  let didTimeout = false
  const timer = setTimeout(() => {
    didTimeout = true
    controller.abort()
  }, timeoutMs)

  const callerSignal = init.signal
  const onCallerAbort = () => controller.abort()
  if (callerSignal) {
    if (callerSignal.aborted) {
      clearTimeout(timer)
      controller.abort()
    } else {
      callerSignal.addEventListener('abort', onCallerAbort, { once: true })
    }
  }

  try {
    const res = await fetch(url, {
      ...init,
      signal: controller.signal,
    })
    return res
  } catch (err: unknown) {
    if (err instanceof Error && err.name === 'AbortError') {
      if (didTimeout) {
        const timeoutErr = new Error(
          `Authentication server connection timed out after ${timeoutMs / 1000}s. Please verify the backend service is running.`
        )
        ;(timeoutErr as Error & { cause?: unknown }).cause = err
        throw timeoutErr
      }
      throw err
    }
    throw err
  } finally {
    clearTimeout(timer)
    if (callerSignal) {
      callerSignal.removeEventListener('abort', onCallerAbort)
    }
  }
}

async function authFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const token = getInMemoryAccessToken()
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    'X-ML-Auth': '1',
    'X-Requested-With': 'XMLHttpRequest',
    ...(init.headers as Record<string, string>),
  }
  if (token && !headers['Authorization']) {
    headers['Authorization'] = `Bearer ${token}`
  }

  return fetchWithTimeout(`${API_BASE}${path}`, {
    ...init,
    credentials: 'include', // send & receive httpOnly cookies
    headers,
  })
}

// ---------------------------------------------------------------------------
// Provider
// ---------------------------------------------------------------------------

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const hasRestoredSession = useRef(false)

  // ── Session restore on mount ────────────────────────────────────────────
  const restoreSession = useCallback(async () => {
    try {
      const res = await authFetch('/auth/me')
      if (res.ok) {
        const profile: AuthUser = await res.json()
        setUser(profile)
        return
      }

      // If /auth/me failed (401), attempt silent refresh once
      if (res.status === 401) {
        const refreshRes = await fetchWithTimeout(`${API_BASE}/auth/refresh`, {
          method: 'POST',
          credentials: 'include',
          headers: {
            'Content-Type': 'application/json',
            'X-ML-Auth': '1',
            'X-Requested-With': 'XMLHttpRequest',
          },
        }).catch(() => null)
        if (refreshRes && refreshRes.ok) {
          const data = await refreshRes.json().catch(() => ({}))
          if (data.access_token) {
            setInMemoryAccessToken(data.access_token)
          }
          const retryRes = await authFetch('/auth/me')
          if (retryRes.ok) {
            setUser(await retryRes.json())
            return
          }
        }
      }
      setUser(null)
    } catch {
      setUser(null)
    } finally {
      setIsLoading(false)
    }
  }, [])

  useEffect(() => {
    if (hasRestoredSession.current) return
    hasRestoredSession.current = true
    restoreSession()
  }, [restoreSession])

  // ── Login ───────────────────────────────────────────────────────────────
  const login = useCallback(async (credentials: LoginCredentials, rememberMeParam?: boolean) => {
    const shouldRemember = rememberMeParam ?? credentials.rememberMe ?? true
    const body = new URLSearchParams({
      username: credentials.username,
      password: credentials.password,
    })

    const res = await fetchWithTimeout(`${API_BASE}/auth/login?remember_me=${shouldRemember}`, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded',
        'X-ML-Auth': '1',
        'X-Requested-With': 'XMLHttpRequest',
        'X-Remember-Me': shouldRemember ? '1' : '0',
      },
      body: body.toString(),
    })

    if (!res.ok) {
      const err = (await res.json().catch(() => ({}))) as { detail?: string }
      const error: Error & { status?: number; headers?: Headers } = new Error(
        err.detail ?? `Login failed (${res.status})`
      )
      error.status = res.status
      error.headers = res.headers
      throw error
    }

    const data = await res.json().catch(() => ({}))
    if (data.access_token) {
      setInMemoryAccessToken(data.access_token)
    }

    // Fetch updated profile after login (fail closed if profile cannot be verified)
    const profileRes = await authFetch('/auth/me').catch(() => null)
    if (profileRes && profileRes.ok) {
      setUser(await profileRes.json())
    } else if (data.user) {
      setUser(data.user)
    } else {
      setInMemoryAccessToken(null)
      setUser(null)
      throw new Error('Signed in, but could not verify user profile. Please try again.')
    }
  }, [])

  // ── OAuth Login (Google & Microsoft) ────────────────────────────────────
  const loginWithOAuth = useCallback(
    async (
      provider: 'google' | 'microsoft',
      data: { email: string; full_name?: string; id_token?: string }
    ) => {
      const res = await fetchWithTimeout(`${API_BASE}/auth/oauth/${provider}`, {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          'X-ML-Auth': '1',
          'X-Requested-With': 'XMLHttpRequest',
        },
        body: JSON.stringify({
          email: data.email,
          full_name: data.full_name,
          id_token: data.id_token,
          provider,
        }),
      })

      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw new Error(err.detail ?? `Authentication with ${provider} failed (${res.status})`)
      }

      const resData = await res.json().catch(() => ({}))
      if (resData.access_token) {
        setInMemoryAccessToken(resData.access_token)
      }

      // Fetch updated profile (fail closed if profile cannot be verified)
      const profileRes = await authFetch('/auth/me').catch(() => null)
      if (profileRes && profileRes.ok) {
        setUser(await profileRes.json())
      } else if (resData.user) {
        setUser(resData.user)
      } else {
        setInMemoryAccessToken(null)
        setUser(null)
        throw new Error(`Signed in with ${provider}, but could not load user profile.`)
      }
    },
    []
  )

  // ── Forgot Password ──────────────────────────────────────────────────────
  const forgotPassword = useCallback(async (email: string): Promise<string> => {
    const res = await fetchWithTimeout(`${API_BASE}/auth/forgot-password`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-ML-Auth': '1',
        'X-Requested-With': 'XMLHttpRequest',
      },
      body: JSON.stringify({ email: email.trim().toLowerCase() }),
    })

    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      throw new Error(data.detail ?? `Failed to send reset link (${res.status})`)
    }
    return data.message || 'If an account exists with that email, instructions have been sent.'
  }, [])

  // ── Reset Password ───────────────────────────────────────────────────────
  const resetPassword = useCallback(async (token: string, newPassword: string): Promise<string> => {
    const res = await fetchWithTimeout(`${API_BASE}/auth/reset-password`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-ML-Auth': '1',
        'X-Requested-With': 'XMLHttpRequest',
      },
      body: JSON.stringify({ token: token.trim(), new_password: newPassword }),
    })

    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      throw new Error(data.detail ?? `Password reset failed (${res.status})`)
    }
    return data.message || 'Password reset successfully. You can now log in.'
  }, [])

  // ── Resend Verification ──────────────────────────────────────────────────
  const resendVerification = useCallback(async (email: string): Promise<string> => {
    const res = await fetchWithTimeout(`${API_BASE}/auth/resend-verification`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-ML-Auth': '1',
        'X-Requested-With': 'XMLHttpRequest',
      },
      body: JSON.stringify({ email: email.trim().toLowerCase() }),
    })

    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      throw new Error(data.detail ?? `Failed to resend verification link (${res.status})`)
    }
    return data.message || 'Verification link sent. Please check your inbox.'
  }, [])

  // ── Logout ──────────────────────────────────────────────────────────────
  const logout = useCallback(async () => {
    try {
      await authFetch('/auth/logout', { method: 'POST' })
    } catch {
      // Server unavailable — still clear local in-memory state
    } finally {
      setInMemoryAccessToken(null)
      setUser(null)
      queryClient.clear()
    }
  }, [])

  // ── Logout all ──────────────────────────────────────────────────────────
  const logoutAll = useCallback(async () => {
    try {
      await authFetch('/auth/logout-all', { method: 'POST' })
    } catch {
      // Server unavailable — still clear local in-memory state
    } finally {
      setInMemoryAccessToken(null)
      setUser(null)
      queryClient.clear()
    }
  }, [])

  // ── Refresh user profile ─────────────────────────────────────────────────
  const refreshUser = useCallback(async () => {
    const res = await authFetch('/auth/me')
    if (res.ok) {
      setUser(await res.json())
    } else {
      setUser(null)
    }
  }, [])

  return (
    <AuthContext.Provider
      value={{
        user,
        isLoading,
        isAuthenticated: user !== null,
        login,
        loginWithOAuth,
        forgotPassword,
        resetPassword,
        resendVerification,
        logout,
        logoutAll,
        refreshUser,
      }}
    >
      {children}
    </AuthContext.Provider>
  )
}

