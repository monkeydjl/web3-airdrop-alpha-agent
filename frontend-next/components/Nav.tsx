'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useEffect, useRef, useState } from 'react';
import {
  Radar,
  SatelliteDish,
  Droplets,
  CalendarDays,
  LineChart,
  ClipboardCheck,
  ServerCog,
  Bell,
  Archive,
  Bookmark,
  Settings,
  CheckCheck,
  Ban,
  KeyRound,
  ShieldCheck,
  Palette,
  ChevronDown,
  Sparkles,
} from 'lucide-react';
import { AUTH_CHANGED_EVENT, fetchHealth, getStoredAuthSummary } from '@/lib/api';
import type { StoredAuthSummary } from '@/lib/api';
import type { HealthData } from '@/lib/types';
import { getSkinMeta } from '@/lib/uiSkins';
import { AdminAuthModal } from './AdminAuthModal';
import { SkinSwitcher } from './SkinSwitcher';
import { useTheme } from './ThemeProvider';

const navItems = [
  { href: '/', label: '工作台', short: '工作台', code: '01', primary: true, icon: Radar },
  { href: '/discoveries', label: '发现队列', short: '发现', code: '02', primary: true, icon: SatelliteDish },
  { href: '/calendar', label: '空投日历', short: '日历', code: '03', primary: true, icon: CalendarDays },
  { href: '/insights', label: '洞察', short: '洞察', code: '04', primary: true, icon: LineChart },
  { href: '/portfolio', label: '参与复盘', short: '复盘', code: '05', primary: true, icon: ClipboardCheck },
  { href: '/review', label: '结果复盘', short: '对账', code: '06', primary: true, icon: CheckCheck },
  { href: '/ops', label: '运维台', short: '运维', code: '07', primary: true, icon: ServerCog },
  { href: '/faucets', label: '水龙头', short: '水龙头', code: '08', primary: false, icon: Droplets },
  { href: '/notifications', label: '通知中心', short: '通知', code: '09', primary: false, icon: Bell },
  { href: '/archive', label: '归档历史', short: '归档', code: '10', primary: false, icon: Archive },
  { href: '/collections', label: '收藏关注', short: '收藏', code: '11', primary: false, icon: Bookmark },
  { href: '/skipped', label: '不参与', short: '不参与', code: '12', primary: false, icon: Ban },
  { href: '/settings', label: '系统设置', short: '设置', code: '13', primary: false, icon: Settings },
];

const primaryNavItems = navItems.filter((item) => item.primary);
const secondaryNavItems = navItems.filter((item) => !item.primary);

export function Nav() {
  const pathname = usePathname();
  const { skin, cycleSkin } = useTheme();
  const skinMeta = getSkinMeta(skin);
  const [health, setHealth] = useState<HealthData | null>(null);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const moreRef = useRef<HTMLDivElement>(null);
  const [authSummary, setAuthSummary] = useState<StoredAuthSummary>({
    mode: 'none',
    label: '管理员鉴权',
  });

  useEffect(() => {
    const syncAuth = () => setAuthSummary(getStoredAuthSummary());
    syncAuth();
    window.addEventListener(AUTH_CHANGED_EVENT, syncAuth);
    window.addEventListener('storage', syncAuth);
    return () => {
      window.removeEventListener(AUTH_CHANGED_EVENT, syncAuth);
      window.removeEventListener('storage', syncAuth);
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    fetchHealth()
      .then((data) => {
        if (!cancelled) setHealth(data as HealthData);
      })
      .catch(() => {
        if (!cancelled) setHealth({ ok: false, status: 'down' });
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!moreOpen) return;
    const onOutside = (e: MouseEvent) => {
      if (moreRef.current && !moreRef.current.contains(e.target as Node)) {
        setMoreOpen(false);
      }
    };
    document.addEventListener('mousedown', onOutside);
    return () => document.removeEventListener('mousedown', onOutside);
  }, [moreOpen]);

  const isActive = (href: string) => pathname === href || (href !== '/' && pathname.startsWith(href));
  const secondaryActive = secondaryNavItems.some((item) => isActive(item.href));

  /* ── 皮肤 2：KINETIC // ALPHA（全宽顶部精密量化命令坞） ── */
  if (skin === 'kinetic') {
    return (
      <>
        <header className="kinetic-dock" aria-label="主导航">
          <Link href="/" className="flex items-center gap-2 text-decoration-none shrink-0 pr-2">
            <span className="inline-block h-2.5 w-2.5 bg-[#d4ff00]" />
            <span className="font-mono text-xs font-bold tracking-widest text-[#f4f5f7]">KINETIC // ALPHA</span>
          </Link>

          <nav className="flex items-center gap-1 overflow-x-auto" aria-label="量化导航">
            {primaryNavItems.map((item) => {
              const active = isActive(item.href);
              return (
                <Link key={item.href} href={item.href} className={`kinetic-dock-tab ${active ? 'active' : ''}`}>
                  <span className="text-[10px] text-[#9ea9bc]">{item.code}</span>
                  <span>{item.short}</span>
                </Link>
              );
            })}

            <div className="relative" ref={moreRef}>
              <button
                type="button"
                onClick={() => setMoreOpen((v) => !v)}
                className={`kinetic-dock-tab ${secondaryActive ? 'active' : ''}`}
                aria-expanded={moreOpen}
              >
                <span>更多</span>
                <ChevronDown className="h-3 w-3" />
              </button>
              {moreOpen && (
                <div className="fixed top-[54px] z-[45] min-w-[168px] rounded-md border border-[#2a3140] bg-[#111318] p-1.5 shadow-2xl">
                  {secondaryNavItems.map((item) => {
                    const Icon = item.icon;
                    const active = isActive(item.href);
                    return (
                      <Link
                        key={item.href}
                        href={item.href}
                        onClick={() => setMoreOpen(false)}
                        className={`flex items-center gap-2 rounded px-2.5 py-2 text-xs transition ${
                          active
                            ? 'bg-[#d4ff00] font-semibold text-[#090a0c]'
                            : 'text-[#cbd5e1] hover:bg-[#1e232d] hover:text-[#ffffff]'
                        }`}
                      >
                        <Icon className="h-3.5 w-3.5 shrink-0" />
                        <span>{item.label}</span>
                      </Link>
                    );
                  })}
                </div>
              )}
            </div>
          </nav>

          <div className="ml-auto flex items-center gap-2.5 shrink-0">
            <span
              className="hidden md:inline-flex items-center gap-1.5 font-mono text-[11px] text-[#cbd5e1]"
              title="后端 API 健康状态"
            >
              <span
                className={`h-2 w-2 rounded-full ${
                  health === null ? 'bg-[#626b7d]' : health.ok ? 'bg-[#10b981]' : 'bg-[#ff3b5c]'
                }`}
              />
              <span>{health === null ? 'SYNC' : health.ok ? 'LIVE' : 'DOWN'}</span>
            </span>

            <SkinSwitcher compact />

            <button
              type="button"
              onClick={() => setAuthModalOpen(true)}
              className="inline-flex items-center gap-1.5 rounded border border-[#232833] bg-[#171a21] px-2.5 py-1 text-[11px] font-mono text-[#f4f5f7] hover:border-[#d4ff00] transition"
              title={authSummary.mode === 'none' ? '管理员密钥或登录账号' : `已启用凭据：${authSummary.label}`}
            >
              {authSummary.mode === 'none' ? (
                <KeyRound className="h-3.5 w-3.5 text-[#cbd5e1]" />
              ) : (
                <ShieldCheck className="h-3.5 w-3.5 text-[#d4ff00]" />
              )}
              <span className="hidden lg:inline max-w-[96px] truncate">{authSummary.label}</span>
            </button>
          </div>
        </header>
        <AdminAuthModal isOpen={authModalOpen} onClose={() => setAuthModalOpen(false)} />
      </>
    );
  }

  /* ── 皮肤 3：PRISM ALPHA（顶部居中悬浮毛玻璃胶囊坞） ── */
  if (skin === 'prism') {
    return (
      <>
        <header className="prism-dock-bar" aria-label="主导航">
          <Link href="/" className="prism-dock-capsule !px-3.5 !py-2 gap-2 text-decoration-none">
            <span className="flex h-6 w-6 items-center justify-center rounded-full bg-gradient-to-tr from-blue-600 via-indigo-500 to-emerald-400 text-white">
              <Sparkles className="h-3.5 w-3.5" />
            </span>
            <span className="text-xs font-bold tracking-tight text-[#141821]">PRISM</span>
          </Link>

          <nav className="prism-dock-capsule max-w-[60vw] overflow-x-auto" aria-label="空间导航">
            {primaryNavItems.map((item) => {
              const active = isActive(item.href);
              return (
                <Link key={item.href} href={item.href} className={`prism-dock-pill ${active ? 'active' : ''}`}>
                  <span>{item.short}</span>
                </Link>
              );
            })}

            <div className="relative" ref={moreRef}>
              <button
                type="button"
                onClick={() => setMoreOpen((v) => !v)}
                className={`prism-dock-pill border-0 bg-transparent cursor-pointer ${secondaryActive ? 'active' : ''}`}
                aria-expanded={moreOpen}
              >
                <span>更多</span>
                <ChevronDown className="h-3 w-3" />
              </button>
              {moreOpen && (
                <div className="fixed top-[68px] z-[45] min-w-[172px] rounded-2xl border border-slate-200/90 bg-white/95 p-1.5 shadow-xl backdrop-blur-xl">
                  {secondaryNavItems.map((item) => {
                    const Icon = item.icon;
                    const active = isActive(item.href);
                    return (
                      <Link
                        key={item.href}
                        href={item.href}
                        onClick={() => setMoreOpen(false)}
                        className={`flex items-center gap-2 rounded-xl px-3 py-2 text-xs transition ${
                          active
                            ? 'bg-[#0f141e] font-semibold text-white'
                            : 'text-[#334155] hover:bg-blue-50/90 hover:text-[#0f141e]'
                        }`}
                      >
                        <Icon className="h-3.5 w-3.5 shrink-0" />
                        <span>{item.label}</span>
                      </Link>
                    );
                  })}
                </div>
              )}
            </div>
          </nav>

          <div className="prism-dock-capsule !px-2.5 !py-1.5 gap-2">
            <span
              className="hidden xl:inline-flex items-center gap-1.5 pl-1 text-[11px] font-medium text-[#334155]"
              title="后端 API 健康状态"
            >
              <span
                className={`h-2 w-2 rounded-full ${
                  health === null ? 'bg-slate-400' : health.ok ? 'bg-emerald-500' : 'bg-rose-500'
                }`}
              />
              <span>{health === null ? '检测中' : health.ok ? '在线' : '异常'}</span>
            </span>

            <SkinSwitcher compact />

            <button
              type="button"
              onClick={() => setAuthModalOpen(true)}
              className="inline-flex h-7 w-7 items-center justify-center rounded-full border border-slate-200/80 bg-white/95 text-[#334155] hover:bg-white hover:text-[#0f141e] transition"
              aria-label="管理员密钥与账号登录"
              title={authSummary.mode === 'none' ? '点击配置管理员密钥或登录账号' : `已启用凭据：${authSummary.label}`}
            >
              {authSummary.mode === 'none' ? (
                <KeyRound className="h-3.5 w-3.5" />
              ) : (
                <ShieldCheck className="h-3.5 w-3.5 text-emerald-600" />
              )}
            </button>
          </div>
        </header>
        <AdminAuthModal isOpen={authModalOpen} onClose={() => setAuthModalOpen(false)} />
      </>
    );
  }

  /* ── 皮肤 1：AERO ALPHA（68px 瑞士极简左窄轨） ── */
  return (
    <aside className="app-sidebar">
      <Link href="/" className="app-sidebar-brand" title={skinMeta.brand}>
        <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[#111315] text-white">
          <Radar className="h-5 w-5" strokeWidth={2.2} />
        </span>
        <div className="app-sidebar-brand-text leading-tight">
          <div className="text-sm font-bold tracking-tight text-ink flex items-center gap-1.5">
            <span>AERO ALPHA</span>
            <span className="h-1.5 w-1.5 rounded-full bg-farm" />
          </div>
          <div className="font-mono text-[10px] tracking-wider text-ink-faint uppercase">Editorial OS</div>
        </div>
      </Link>

      <nav className="app-sidebar-nav" aria-label="主导航">
        {navItems.map((item) => {
          const active = isActive(item.href);
          const Icon = item.icon;
          return (
            <Link
              key={item.href}
              href={item.href}
              className={`app-sidebar-nav-item group relative ${active ? 'active font-semibold' : ''}`}
            >
              <Icon className="h-5 w-5 shrink-0 transition-transform group-hover:scale-105" strokeWidth={active ? 2.2 : 1.8} />
              <span className="app-sidebar-nav-label">{item.label}</span>
            </Link>
          );
        })}
      </nav>

      <div className="mt-2 flex flex-col items-center gap-1">
        <button
          type="button"
          onClick={() => setAuthModalOpen(true)}
          className="app-sidebar-nav-item relative"
          aria-label="管理员密钥与账号登录"
          title={authSummary.mode === 'none' ? '点击配置管理员密钥或登录账号' : `已启用凭据：${authSummary.label}`}
        >
          {authSummary.mode === 'none' ? (
            <KeyRound className="h-5 w-5 shrink-0 text-ink-muted" strokeWidth={1.8} />
          ) : (
            <ShieldCheck className="h-5 w-5 shrink-0 text-farm" strokeWidth={2.1} />
          )}
          <span className="app-sidebar-nav-label truncate">{authSummary.label}</span>
        </button>

        <button
          type="button"
          onClick={cycleSkin}
          className="app-sidebar-nav-item"
          aria-label="切换 UI 主题皮肤"
          title="切换 UI 皮肤：AERO / KINETIC / PRISM"
        >
          <Palette className="h-5 w-5 shrink-0 text-[#1d4ed8]" strokeWidth={1.9} />
          <span className="app-sidebar-nav-label">切换皮肤 ({skinMeta.shortLabel})</span>
        </button>
      </div>

      <AdminAuthModal isOpen={authModalOpen} onClose={() => setAuthModalOpen(false)} />

      <div className="flex-1" />

      <div className="app-sidebar-footer">
        <div className="app-sidebar-api" title={health === null ? '检测中…' : health.ok ? '接口在线' : '接口异常'}>
          <span
            className={`h-2.5 w-2.5 shrink-0 rounded-full ${
              health === null ? 'bg-ink-faint' : health.ok ? 'bg-farm' : 'bg-red-500'
            }`}
          />
          <span className="app-sidebar-footer-text text-xs text-ink-muted">
            {health === null ? '检测中…' : health.ok ? '接口在线' : '接口异常'}
          </span>
        </div>
      </div>
    </aside>
  );
}
