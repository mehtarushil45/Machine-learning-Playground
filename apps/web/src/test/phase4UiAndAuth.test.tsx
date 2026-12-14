import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Select } from '../components/ui/Select'
import { Tooltip } from '../components/ui/Tooltip'
import { extractAuthResponseError, resolveApiBase } from '../services/apiClient'

describe('Phase 4 UI primitives and API URL normalization', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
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
})
