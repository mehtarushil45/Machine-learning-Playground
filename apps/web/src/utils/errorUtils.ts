import { ApiError } from '../services/apiClient';

interface ErrorWithStatusAndDetail {
  status?: number;
  message?: string;
  detail?: string;
}

/**
 * Extract a human-readable error message from an unknown thrown value.
 */
export function extractErrorMessage(err: unknown, fallback = 'An unexpected error occurred.'): string {
  if (err instanceof Error && err.message) {
    return err.message;
  }
  if (typeof err === 'string' && err.trim().length > 0) {
    return err;
  }
  if (err && typeof err === 'object') {
    const obj = err as ErrorWithStatusAndDetail;
    if (typeof obj.detail === 'string' && obj.detail.trim().length > 0) {
      return obj.detail;
    }
    if (typeof obj.message === 'string' && obj.message.trim().length > 0) {
      return obj.message;
    }
  }
  return fallback;
}

/**
 * Determine whether an unknown error represents a 404 Not Found response.
 */
export function isNotFoundError(err: unknown): boolean {
  if (err instanceof ApiError && err.status === 404) {
    return true;
  }
  if (err && typeof err === 'object') {
    const obj = err as ErrorWithStatusAndDetail;
    if (obj.status === 404) {
      return true;
    }
    if (typeof obj.message === 'string') {
      const msg = obj.message.toLowerCase();
      if (msg.includes('404') || msg.includes('not found')) {
        return true;
      }
    }
  }
  return false;
}
