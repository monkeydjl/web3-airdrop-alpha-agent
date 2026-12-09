/**
 * 三套全新 UI 皮肤与自适应外壳定义（AERO / KINETIC / PRISM）。
 *
 * - aero:    暖白瑞士机构研究终端（#F6F4EF 纸感底 + 64px 左侧窄轨 + 克莱因蓝/信号绿）
 * - kinetic: 深空黑精密量化终端（#090A0C 碳黑底 + 零侧栏顶部命令坞 + 酸性电光绿 #D4FF00）
 * - prism:   空间毛玻璃沉浸工作台（冰川雾化渐变 + 顶部悬浮胶囊坞 + 20px 毛玻璃浮片）
 */

export type UiSkin = 'aero' | 'kinetic' | 'prism';
export type LegacyTheme = 'light' | 'dark';

export interface UiSkinMeta {
  id: UiSkin;
  brand: string;
  label: string;
  shortLabel: string;
  tagline: string;
  isDark: boolean;
  layoutMode: 'rail' | 'top-dock' | 'floating-pill';
  swatchBg: string;
  swatchAccent: string;
}

export const UI_SKIN_STORAGE_KEY = 'aa-ui-skin';
export const LEGACY_THEME_STORAGE_KEY = 'aa-theme';

export const UI_SKINS: ReadonlyArray<UiSkinMeta> = [
  {
    id: 'aero',
    brand: 'AERO ALPHA',
    label: '暖白瑞士终端',
    shortLabel: 'AERO',
    tagline: '暖纸白画布 · 1px 精密发丝线 · 极简左窄轨',
    isDark: false,
    layoutMode: 'rail',
    swatchBg: '#E6E2D8',
    swatchAccent: '#1D4ED8',
  },
  {
    id: 'kinetic',
    brand: 'KINETIC // ALPHA',
    label: '深空量化终端',
    shortLabel: 'KINETIC',
    tagline: '深碳黑画布 · 酸性电光绿 · 顶部全宽命令坞',
    isDark: true,
    layoutMode: 'top-dock',
    swatchBg: '#090A0C',
    swatchAccent: '#D4FF00',
  },
  {
    id: 'prism',
    brand: 'PRISM ALPHA',
    label: '空间毛玻璃台',
    shortLabel: 'PRISM',
    tagline: '冰川雾渐变 · 20px 毛玻璃浮片 · 悬浮胶囊坞',
    isDark: false,
    layoutMode: 'floating-pill',
    swatchBg: '#CFD9E6',
    swatchAccent: '#2563EB',
  },
];

const SKIN_ORDER: readonly UiSkin[] = ['aero', 'kinetic', 'prism'];

export function isUiSkin(value: unknown): value is UiSkin {
  return value === 'aero' || value === 'kinetic' || value === 'prism';
}

export function isSkinDark(skin: UiSkin): boolean {
  return skin === 'kinetic';
}

export function getSkinMeta(skin: UiSkin): UiSkinMeta {
  return UI_SKINS.find((s) => s.id === skin) ?? UI_SKINS[0];
}

export function nextUiSkin(current: UiSkin): UiSkin {
  const idx = SKIN_ORDER.indexOf(current);
  return SKIN_ORDER[(idx + 1) % SKIN_ORDER.length];
}

export function resolveInitialSkin(
  storedSkin: string | null,
  legacyTheme: string | null,
  prefersDark: boolean,
): UiSkin {
  if (isUiSkin(storedSkin)) return storedSkin;
  if (legacyTheme === 'dark') return 'kinetic';
  if (legacyTheme === 'light') return 'aero';
  return prefersDark ? 'kinetic' : 'aero';
}
