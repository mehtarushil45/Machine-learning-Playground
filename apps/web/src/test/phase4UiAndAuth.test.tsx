import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Select } from '../components/ui/Select'
import { Tooltip } from '../components/ui/Tooltip'
import { LoginPage } from '../features/auth/LoginPage'
import { AuthContext, type AuthContextValue } from '../providers/authContextStore'
import { extractAuthResponseError, resolveApiBase } from '../services/apiClient'

describe('Phase 4 UI primitives and API URL normalization', () => {
  const originalLocation = window.location

  afterEach(() => {
    vi.unstubAllEnvs()
    vi.restoreAllMocks()
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: originalLocation,
    })
  })

  it('appends /api/v1 when VITE_API_BASE_URL is a bare remote origin', () => {
    vi.stubEnv('VITE_API_BASE_URL', 'https://ml-api.example.com/')
    expect(resolveApiBase()).toBe('https://ml-api.example.com/api/v1')
  })

  it('preserves explicit API path when VITE_API_BASE_URL already includes /api/v1', () => {
    vi.stubEnv('VITE_API_BASE_URL', 'https://ml-api.example.com/api/v1/')
    expect(resolveApiBase()).toBe('https://ml-api.example.com/api/v1')
  })

  it('returns clear deployment guidance when static host responds with HTTP 405', async () => {
    vi.stubEnv('VITE_API_BASE_URL', '')
    const fakeRes = new Response('Method Not Allowed', {
      status: 405,
      headers: { 'Content-Type': 'text/html' },
    })
    const msg = await extractAuthResponseError(fakeRes, 'Login failed')
    expect(msg).toContain('Login failed (405)')
    expect(msg).toContain('VITE_API_BASE_URL')
  })

  it('renders Select with ARIA listbox semantics and keyboard ArrowDown + Enter selection', () => {
    const onChange = vi.fn()
    render(
      <Select
        value="alpha"
        onChange={onChange}
        options={[
          { value: 'alpha', label: 'Alpha Model' },
          { value: 'beta', label: 'Beta Model' },
        ]}
      />,
    )

    const trigger = screen.getByRole('button', { name: /alpha model/i })
    expect(trigger).toHaveAttribute('aria-haspopup', 'listbox')
    expect(trigger).toHaveAttribute('aria-expanded', 'false')

    fireEvent.keyDown(trigger, { key: 'ArrowDown' })
    expect(trigger).toHaveAttribute('aria-expanded', 'true')
    const listbox = screen.getByRole('listbox')
    expect(listbox).toBeInTheDocument()

    fireEvent.keyDown(trigger, { key: 'ArrowDown' })
    fireEvent.keyDown(trigger, { key: 'Enter' })
    expect(onChange).toHaveBeenCalledWith('beta')
  })

  it('renders Tooltip via document.body portal on hover', () => {
    render(
      <div style={{ overflow: 'hidden' }}>
        <Tooltip content="Precision vs Recall hint">
          <button type="button">Hover target</button>
        </Tooltip>
      </div>,
    )

    const btn = screen.getByRole('button', { name: /hover target/i })
    fireEvent.mouseEnter(btn)
    const tip = screen.getByRole('tooltip')
    expect(tip).toBeInTheDocument()
    expect(tip.textContent).toBe('Precision vs Recall hint')
    expect(tip.parentElement).toBe(document.body)

    fireEvent.mouseLeave(btn)
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('strips localhost:8000 only on loopback hosts and preserves it on remote hosts', () => {
    vi.stubEnv('VITE_API_BASE_URL', 'http://localhost:8000/api/v1')

    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, hostname: 'localhost' },
    })
    expect(resolveApiBase()).toBe('/api/v1')

    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, hostname: 'my-app.vercel.app' },
    })
    expect(resolveApiBase()).toBe('http://localhost:8000/api/v1')
  })

  it('shows a clear error message when Google userinfo returns non-OK without crashing', async () => {
    vi.stubEnv('VITE_GOOGLE_CLIENT_ID', 'test-client-id.apps.googleusercontent.com')
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input)
      if (url.includes('googleapis.com/oauth2/v3/userinfo')) {
        return new Response('Unauthorized', { status: 401 })
      }
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    })

    const googleMock = {
      accounts: {
        oauth2: {
          initTokenClient: ({ callback }: { callback: (resp: { access_token: string }) => void }) => ({
            requestAccessToken: () => callback({ access_token: 'fake-access-token' }),
          }),
        },
      },
    }
    ;(window as Window & { google?: unknown }).google = googleMock

    const authValue: AuthContextValue = {
      user: null,
      isLoading: false,
      isAuthenticated: false,
      login: vi.fn(),
      loginWithOAuth: vi.fn(),
      forgotPassword: vi.fn(),
      resetPassword: vi.fn(),
      resendVerification: vi.fn(),
      logout: vi.fn(),
      logoutAll: vi.fn(),
      refreshUser: vi.fn(),
    }

    try {
      render(
        <AuthContext.Provider value={authValue}>
          <LoginPage />
        </AuthContext.Provider>,
      )

      const googleBtn = screen.getByRole('button', { name: /google/i })
      fireEvent.click(googleBtn)

      await waitFor(() => {
        expect(screen.getByText(/Google profile lookup failed \(401\)/i)).toBeInTheDocument()
      })
      expect(authValue.loginWithOAuth).not.toHaveBeenCalled()
    } finally {
      delete (window as Window & { google?: unknown }).google
    }
  })
})
