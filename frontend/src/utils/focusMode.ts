import { useCallback, useEffect, useState } from 'react';

export type FocusMode = 'executive' | 'standard';

const FOCUS_STORAGE_KEY = 'marketing-workbench-focus-mode';
const FOCUS_EVENT_NAME = 'marketing-workbench-focus-change';

export function resolveInitialFocusMode(): FocusMode {
  if (typeof window === 'undefined') return 'executive';
  try {
    const saved = window.localStorage.getItem(FOCUS_STORAGE_KEY);
    if (saved === 'executive' || saved === 'standard') return saved;
  } catch {
    // Storage unavailable in restricted webviews.
  }
  return 'executive';
}

export function applyFocusMode(mode: FocusMode): void {
  if (typeof document === 'undefined') return;
  document.documentElement.dataset.focusMode = mode;
}

export function useFocusMode(): {
  focusMode: FocusMode;
  setFocusMode: (next: FocusMode) => void;
} {
  const [focusMode, setFocusModeState] = useState<FocusMode>(() => resolveInitialFocusMode());

  useEffect(() => {
    applyFocusMode(focusMode);
  }, [focusMode]);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onCustom = (event: Event) => {
      const next = (event as CustomEvent<FocusMode>).detail;
      if (next === 'executive' || next === 'standard') {
        setFocusModeState(next);
      }
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === FOCUS_STORAGE_KEY && (event.newValue === 'executive' || event.newValue === 'standard')) {
        setFocusModeState(event.newValue);
      }
    };
    window.addEventListener(FOCUS_EVENT_NAME, onCustom);
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener(FOCUS_EVENT_NAME, onCustom);
      window.removeEventListener('storage', onStorage);
    };
  }, []);

  const setFocusMode = useCallback((next: FocusMode) => {
    setFocusModeState(next);
    applyFocusMode(next);
    if (typeof window !== 'undefined') {
      try {
        window.localStorage.setItem(FOCUS_STORAGE_KEY, next);
      } catch {
        // Ignore storage quota errors.
      }
      window.dispatchEvent(new CustomEvent<FocusMode>(FOCUS_EVENT_NAME, { detail: next }));
    }
  }, []);

  return { focusMode, setFocusMode };
}
