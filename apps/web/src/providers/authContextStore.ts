import { createContext, useContext } from 'react';

export interface AuthUser {
  id: string;
  email: string;
  full_name: string | null;
  role: string;
  organisation_id?: string;
  is_active?: boolean;
  is_verified?: boolean;
}

export interface LoginCredentials {
  username: string;
  password: string;
  rememberMe?: boolean;
}

export interface AuthContextValue {
  user: AuthUser | null;
  isLoading: boolean;
  isAuthenticated: boolean;
  login: (credentials: LoginCredentials, rememberMe?: boolean) => Promise<void>;
  loginWithOAuth: (
    provider: 'google' | 'microsoft',
    data: { email: string; full_name?: string; id_token?: string }
  ) => Promise<void>;
  forgotPassword: (email: string) => Promise<string>;
  resetPassword: (token: string, newPassword: string) => Promise<string>;
  resendVerification: (email: string) => Promise<string>;
  logout: () => Promise<void>;
  logoutAll: () => Promise<void>;
  refreshUser: () => Promise<void>;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

export function useAuthContext(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuthContext must be used inside <AuthProvider>');
  }
  return ctx;
}

export function useAuth(): AuthContextValue {
  return useAuthContext();
}
