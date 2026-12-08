'use client';

import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from 'react';
import {
  LEGACY_THEME_STORAGE_KEY,
  UI_SKIN_STORAGE_KEY,
  isSkinDark,
  nextUiSkin,
  resolveInitialSkin,
  type LegacyTheme,
  type UiSkin,
} from '@/lib/uiSkins';

interface ThemeContextValue {
  skin: UiSkin;
  setSkin: (skin: UiSkin) => void;
  cycleSkin: () => void;
  /** 兼容旧调用方（'dark' 对应 kinetic，'light' 对应 aero/prism） */
  theme: LegacyTheme;
  /** 兼容旧调用方：循环切换三套皮肤 */
  toggle: () => void;
}

const ThemeCtx = createContext<ThemeContextValue>({
  skin: 'aero',
  setSkin: () => {},
  cycleSkin: () => {},
  theme: 'light',
  toggle: () => {},
});

function applySkinToDocument(skin: UiSkin) {
  const root = document.documentElement;
  root.dataset.uiSkin = skin;
  root.classList.toggle('dark', isSkinDark(skin));
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [skin, setSkinState] = useState<UiSkin>('aero');

  useEffect(() => {
    const storedSkin = localStorage.getItem(UI_SKIN_STORAGE_KEY);
    const legacyTheme = localStorage.getItem(LEGACY_THEME_STORAGE_KEY);
    const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
    const initial = resolveInitialSkin(storedSkin, legacyTheme, prefersDark);
    setSkinState(initial);
    applySkinToDocument(initial);
  }, []);

  const setSkin = useCallback((next: UiSkin) => {
    setSkinState(next);
    try {
      localStorage.setItem(UI_SKIN_STORAGE_KEY, next);
      localStorage.setItem(LEGACY_THEME_STORAGE_KEY, isSkinDark(next) ? 'dark' : 'light');
    } catch {
      // ignore storage errors in restricted environments
    }
    applySkinToDocument(next);
  }, []);

  const cycleSkin = useCallback(() => {
    setSkinState((prev) => {
      const next = nextUiSkin(prev);
      try {
        localStorage.setItem(UI_SKIN_STORAGE_KEY, next);
        localStorage.setItem(LEGACY_THEME_STORAGE_KEY, isSkinDark(next) ? 'dark' : 'light');
      } catch {
        // ignore storage errors
      }
      applySkinToDocument(next);
      return next;
    });
  }, []);

  const theme: LegacyTheme = isSkinDark(skin) ? 'dark' : 'light';

  // 始终渲染同一 Provider 元素类型，防止挂载后整棵子树卸载重挂。
  return (
    <ThemeCtx.Provider value={{ skin, setSkin, cycleSkin, theme, toggle: cycleSkin }}>
      {children}
    </ThemeCtx.Provider>
  );
}

export function useTheme() {
  return useContext(ThemeCtx);
}
