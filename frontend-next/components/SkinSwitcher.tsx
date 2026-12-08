'use client';

import { UI_SKINS, type UiSkin } from '@/lib/uiSkins';
import { useTheme } from './ThemeProvider';

export function SkinSwitcher({ compact = false }: { compact?: boolean }) {
  const { skin, setSkin } = useTheme();

  return (
    <div
      className="skin-switcher"
      role="group"
      aria-label="切换 UI 视觉主题"
      title="一键切换三套全新 UI：暖白瑞士终端 / 深空量化终端 / 空间毛玻璃台"
    >
      {UI_SKINS.map((item) => {
        const active = skin === item.id;
        return (
          <button
            key={item.id}
            type="button"
            onClick={() => setSkin(item.id as UiSkin)}
            className={`skin-switcher-btn ${active ? 'active' : ''}`}
            aria-pressed={active}
            title={`${item.brand} · ${item.label}（${item.tagline}）`}
          >
            <span
              aria-hidden
              className="inline-block h-2.5 w-2.5 rounded-full border border-black/15 shrink-0"
              style={{
                background: `linear-gradient(135deg, ${item.swatchBg} 50%, ${item.swatchAccent} 50%)`,
              }}
            />
            <span>{compact ? item.shortLabel : item.label}</span>
          </button>
        );
      })}
    </div>
  );
}
