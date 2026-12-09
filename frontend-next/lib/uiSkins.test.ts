import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { describe, it } from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  UI_SKINS,
  getSkinMeta,
  isSkinDark,
  isUiSkin,
  nextUiSkin,
  resolveInitialSkin,
} from './uiSkins.ts';

const ROOT = dirname(fileURLToPath(import.meta.url));

describe('三套 UI 皮肤系统 (AERO / KINETIC / PRISM)', () => {
  it('暴露三套独立皮肤与对应外壳模式', () => {
    assert.deepEqual(
      UI_SKINS.map((s) => s.id),
      ['aero', 'kinetic', 'prism'],
    );
    assert.equal(getSkinMeta('aero').layoutMode, 'rail');
    assert.equal(getSkinMeta('kinetic').layoutMode, 'top-dock');
    assert.equal(getSkinMeta('prism').layoutMode, 'floating-pill');
  });

  it('仅 kinetic 启用 Tailwind dark 类，aero/prism 保持浅色对比度', () => {
    assert.equal(isSkinDark('aero'), false);
    assert.equal(isSkinDark('kinetic'), true);
    assert.equal(isSkinDark('prism'), false);
  });

  it('循环切换顺序 aero -> kinetic -> prism -> aero', () => {
    assert.equal(nextUiSkin('aero'), 'kinetic');
    assert.equal(nextUiSkin('kinetic'), 'prism');
    assert.equal(nextUiSkin('prism'), 'aero');
  });

  it('初始化解析优先读取 aa-ui-skin，并平滑迁移旧 aa-theme', () => {
    assert.equal(resolveInitialSkin('prism', 'dark', true), 'prism');
    assert.equal(resolveInitialSkin(null, 'dark', false), 'kinetic');
    assert.equal(resolveInitialSkin(null, 'light', true), 'aero');
    assert.equal(resolveInitialSkin('unknown', null, true), 'kinetic');
    assert.equal(resolveInitialSkin(null, null, false), 'aero');
    assert.equal(isUiSkin('aero'), true);
    assert.equal(isUiSkin('legacy'), false);
  });

  it('layout.tsx 首帧脚本与 skins.css 覆盖全部三套 data-ui-skin', () => {
    const layoutSrc = readFileSync(join(ROOT, '../app/layout.tsx'), 'utf8');
    const skinsCss = readFileSync(join(ROOT, '../app/skins.css'), 'utf8');
    assert.match(layoutSrc, /aa-ui-skin/);
    assert.match(layoutSrc, /dataset\.uiSkin/);
    assert.match(skinsCss, /html\[data-ui-skin="aero"\]/);
    assert.match(skinsCss, /html\[data-ui-skin="kinetic"\]/);
    assert.match(skinsCss, /html\[data-ui-skin="prism"\]/);
  });

  it('三套皮肤的 --ink / --ink-muted / --ink-faint 全部满足 WCAG 2.1 AA/AAA 对比度', () => {
    const skinsCss = readFileSync(join(ROOT, '../app/skins.css'), 'utf8');

    const relLuminance = ([r, g, b]: [number, number, number]) => {
      const ch = [r, g, b].map((v) => {
        const s = v / 255;
        return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
    };
    const contrast = (fg: [number, number, number], bg: [number, number, number]) => {
      const l1 = relLuminance(fg);
      const l2 = relLuminance(bg);
      return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    };

    const parseTokens = (skinId: string) => {
      const m = skinsCss.match(new RegExp(`html\\[data-ui-skin="${skinId}"\\]\\s*\\{([\\s\\S]*?)\\}`));
      assert.ok(m, `找不到 ${skinId} 的根 token 块`);
      const block = m[1];
      const getRgb = (name: string): [number, number, number] => {
        const tm = block.match(new RegExp(`--${name}:\\s*(\\d+)\\s+(\\d+)\\s+(\\d+)\\s*;`));
        assert.ok(tm, `${skinId} 缺少 --${name}`);
        return [Number(tm[1]), Number(tm[2]), Number(tm[3])];
      };
      return {
        canvas: getRgb('canvas'),
        surface: getRgb('surface'),
        ink: getRgb('ink'),
        muted: getRgb('ink-muted'),
        faint: getRgb('ink-faint'),
      };
    };

    for (const skinId of ['aero', 'kinetic', 'prism'] as const) {
      const t = parseTokens(skinId);
      for (const bg of [t.canvas, t.surface]) {
        assert.ok(contrast(t.ink, bg) >= 12.0, `${skinId} --ink 对比度不足`);
        assert.ok(contrast(t.muted, bg) >= 7.0, `${skinId} --ink-muted 对比度不足`);
        assert.ok(contrast(t.faint, bg) >= 4.5, `${skinId} --ink-faint 对比度不足`);
      }
    }

    assert.match(skinsCss, /html\[data-ui-skin="aero"\] \.text-farm/);
    assert.match(skinsCss, /html\[data-ui-skin="prism"\] \.text-watch/);
    assert.match(skinsCss, /html\[data-ui-skin="kinetic"\] \.text-blue-700/);
  });

  it('三套皮肤声明 color-scheme 且顶坞 z-index 严格低于 Modal (z-50)', () => {
    const skinsCss = readFileSync(join(ROOT, '../app/skins.css'), 'utf8');
    assert.match(skinsCss, /html\[data-ui-skin="aero"\]\s*\{[\s\S]*?color-scheme:\s*light;/);
    assert.match(skinsCss, /html\[data-ui-skin="kinetic"\]\s*\{[\s\S]*?color-scheme:\s*dark;/);
    assert.match(skinsCss, /html\[data-ui-skin="prism"\]\s*\{[\s\S]*?color-scheme:\s*light;/);

    for (const cls of ['kinetic-dock', 'prism-dock-bar']) {
      const m = skinsCss.match(new RegExp(`\\.${cls}\\s*\\{[\\s\\S]*?z-index:\\s*(\\d+);`));
      assert.ok(m, `找不到 .${cls} 的 z-index`);
      assert.ok(Number(m[1]) < 50, `.${cls} 的 z-index (${m[1]}) 不得高于 Modal 的 z-50`);
    }
  });
});
