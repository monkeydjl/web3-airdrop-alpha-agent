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
});
