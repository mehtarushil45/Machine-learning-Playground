import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { LoginPage } from '../features/auth/LoginPage';
import { AuthContext, type AuthContextValue } from '../providers/AuthContext';

describe('LoginPage Component', () => {
  const mockLogin = vi.fn();
  const mockLoginWithOAuth = vi.fn();
  const mockLogout = vi.fn();
  const mockLogoutAll = vi.fn();
  const mockRefreshUser = vi.fn();
  const mockForgotPassword = vi.fn().mockResolvedValue('Reset instructions sent');
  const mockResetPassword = vi.fn().mockResolvedValue('Password reset successfully');
  const mockResendVerification = vi.fn().mockResolvedValue('Verification sent');

  const createAuthContextValue = (overrides?: Partial<AuthContextValue>): AuthContextValue => ({
    user: null,
    isLoading: false,
    isAuthenticated: false,
    login: mockLogin,
    loginWithOAuth: mockLoginWithOAuth,
    forgotPassword: mockForgotPassword,
    resetPassword: mockResetPassword,
    resendVerification: mockResendVerification,
    logout: mockLogout,
    logoutAll: mockLogoutAll,
    refreshUser: mockRefreshUser,
    ...overrides,
  });

  const renderWithAuth = (
    ui: React.ReactElement,
    authOverrides?: Partial<AuthContextValue>
  ) => {
    const authValue = createAuthContextValue(authOverrides);
    return render(
      <AuthContext.Provider value={authValue}>
        {ui}
      </AuthContext.Provider>
    );
  };

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders branding, title, inputs, social sign-in buttons (Google), and footer', () => {
    renderWithAuth(<LoginPage />);

    // Branding
    expect(screen.getByRole('heading', { level: 1, name: /ml playground/i })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: /sign in to your account/i })).toBeInTheDocument();

    // Inputs
    expect(screen.getByLabelText(/email address/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/^password/i)).toBeInTheDocument();

    // Checkbox and links
    expect(screen.getByRole('checkbox', { name: /remember me/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /forgot password\?/i })).toBeInTheDocument();

    // Sign in button
    expect(screen.getByRole('button', { name: /^sign in$/i })).toBeInTheDocument();

    // Social provider: Google is present, Microsoft & GitHub are omitted
    expect(screen.getByRole('button', { name: /google/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /microsoft/i })).not.toBeInTheDocument();
    expect(screen.queryByTitle(/sign in with github/i)).not.toBeInTheDocument();

    // Mode switch: Sign Up is present, demo credentials is removed
    expect(screen.getByRole('button', { name: /^sign up$/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /fill demo credentials/i })).not.toBeInTheDocument();

    // Footer
    expect(screen.getByText(/privacy policy/i)).toBeInTheDocument();
    expect(screen.getByText(/terms of service/i)).toBeInTheDocument();
    expect(screen.getByText(/© 2026 ml platform inc\./i)).toBeInTheDocument();
  });

  it('toggles between Sign In and Sign Up modes', () => {
    renderWithAuth(<LoginPage />);

    // Initially in Sign In mode
    expect(screen.queryByLabelText(/full name/i)).not.toBeInTheDocument();

    // Switch to Sign Up
    fireEvent.click(screen.getByRole('button', { name: /^sign up$/i }));

    expect(screen.getByRole('heading', { level: 2, name: /create your account/i })).toBeInTheDocument();
    expect(screen.getByLabelText(/full name/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^create account$/i })).toBeInTheDocument();

    // Switch back to Sign In
    fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }));
    expect(screen.getByRole('heading', { level: 2, name: /sign in to your account/i })).toBeInTheDocument();
    expect(screen.queryByLabelText(/full name/i)).not.toBeInTheDocument();
  });

  it('toggles password visibility when clicking the eye button', () => {
    renderWithAuth(<LoginPage />);

    const passwordInput = screen.getByLabelText(/^password/i);
    expect(passwordInput).toHaveAttribute('type', 'password');

    const toggleButton = screen.getByTitle(/show password/i);
    fireEvent.click(toggleButton);

    expect(passwordInput).toHaveAttribute('type', 'text');
    expect(screen.getByTitle(/hide password/i)).toBeInTheDocument();

    fireEvent.click(screen.getByTitle(/hide password/i));
    expect(passwordInput).toHaveAttribute('type', 'password');
  });

  it('submits registration form in Sign Up mode and automatically logs in', async () => {
    const handleSuccess = vi.fn();
    mockLogin.mockResolvedValueOnce(undefined);

    // Mock global fetch for /api/v1/auth/register
    const originalFetch = global.fetch;
    global.fetch = vi.fn().mockImplementation((url) => {
      if (typeof url === 'string' && url.includes('/api/v1/auth/register')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ email: 'newuser@example.com', message: 'Registered' }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });

    try {
      renderWithAuth(<LoginPage onSuccess={handleSuccess} />);

      // Switch to Sign Up mode
      fireEvent.click(screen.getByRole('button', { name: /^sign up$/i }));

      // Fill in registration fields
      fireEvent.change(screen.getByLabelText(/full name/i), {
        target: { value: 'Alex Developer' },
      });
      fireEvent.change(screen.getByLabelText(/email address/i), {
        target: { value: 'newuser@example.com' },
      });
      fireEvent.change(screen.getByLabelText(/^password/i), {
        target: { value: 'NewSecurePassword123!' },
      });

      // Submit registration
      fireEvent.click(screen.getByRole('button', { name: /^create account$/i }));

      await waitFor(() => {
        expect(mockLogin).toHaveBeenCalledWith({
          username: 'newuser@example.com',
          password: 'NewSecurePassword123!',
        });
        expect(handleSuccess).toHaveBeenCalled();
      });
    } finally {
      global.fetch = originalFetch;
    }
  });

  it('submits login form and calls onSuccess on success', async () => {
    const handleSuccess = vi.fn();
    mockLogin.mockResolvedValueOnce(undefined);

    renderWithAuth(<LoginPage onSuccess={handleSuccess} />);

    fireEvent.change(screen.getByLabelText(/email address/i), {
      target: { value: 'lead.engineer@apex-ml.internal' },
    });
    fireEvent.change(screen.getByLabelText(/^password/i), {
      target: { value: 'DemoPassword123!' },
    });

    fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }));

    await waitFor(() => {
      expect(mockLogin).toHaveBeenCalledWith({
        username: 'lead.engineer@apex-ml.internal',
        password: 'DemoPassword123!',
      });
      expect(handleSuccess).toHaveBeenCalled();
    });
  });

  it('blocks fake OAuth chooser fallback and shows error when Google SDK is unavailable', async () => {
    renderWithAuth(<LoginPage />);

    const googleBtn = screen.getByRole('button', { name: /google/i });
    fireEvent.click(googleBtn);

    expect(screen.queryByRole('dialog', { name: /sign in with google/i })).not.toBeInTheDocument();
    expect(screen.getByText(/google sign-in is not configured/i)).toBeInTheDocument();
    expect(mockLoginWithOAuth).not.toHaveBeenCalled();
  });

  it('displays error message banner when login fails', async () => {
    mockLogin.mockRejectedValueOnce(new Error('Invalid email or password'));

    renderWithAuth(<LoginPage />);

    fireEvent.change(screen.getByLabelText(/email address/i), {
      target: { value: 'wrong@user.com' },
    });
    fireEvent.change(screen.getByLabelText(/^password/i), {
      target: { value: 'badpassword' },
    });

    fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }));

    await waitFor(() => {
      expect(screen.getByText('Invalid email or password')).toBeInTheDocument();
    });
  });

  it('navigates back to workspace when clicking Back to Platform', () => {
    const handleNavigate = vi.fn();
    renderWithAuth(<LoginPage onNavigate={handleNavigate} />);

    fireEvent.click(screen.getByRole('button', { name: /back to platform/i }));

    expect(handleNavigate).toHaveBeenCalledWith('workspace');
  });
});
