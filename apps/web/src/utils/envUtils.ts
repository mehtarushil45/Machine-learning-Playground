interface VitestWindow extends Window {
  VITEST?: unknown;
  __vitest_worker__?: unknown;
}

/**
 * Return true when executing inside a Vitest / JSDOM test runner.
 */
export function isTestEnvironment(): boolean {
  if (typeof window !== 'undefined') {
    const win = window as VitestWindow;
    if (Boolean(win.VITEST) || Boolean(win.__vitest_worker__)) {
      return true;
    }
  }
  return typeof process !== 'undefined' && process.env?.NODE_ENV === 'test';
}
