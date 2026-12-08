'use client';

import { Modal } from '@/components/Modal';

import { useEffect, useState } from 'react';
import { apiFetchEnvelope } from '@/lib/api';
import { RealDataBadge, SimulatedDataBadge, type DataQualityMeta } from '@/components/SimulatedDataBadge';

interface PassportStamp {
  id: string;
  name: string;
  provider: string;
  category: string;
  weight: number;
  cost_usd: number;
  difficulty: string;
  guide: string;
}

interface OnchainVerification {
  probed_sources: number;
  verified_sources_ok: number;
  ens_name: string | null;
  linea_poh_verified: boolean | null;
  snapshot_votes_sampled: number | null;
  contract_wallet_chains: string[];
  declared_stamps: string[];
}

interface IdentityEvaluation {
  wallet_address: string;
  passport_score: number;
  human_threshold: number;
  is_human_verified: boolean;
  tier: string;
  tier_description: string;
  active_stamps_count: number;
  missing_stamps_count: number;
  active_stamps: PassportStamp[];
  missing_stamps: PassportStamp[];
  recommended_next_stamps: PassportStamp[];
  verification_mode?: string;
  onchain_verification?: OnchainVerification;
}

const OFFCHAIN_STAMP_OPTIONS: ReadonlyArray<{ id: string; label: string }> = [
  { id: 'stamp_github', label: 'GitHub (+3.65)' },
  { id: 'stamp_twitter', label: 'Twitter/X (+2.45)' },
  { id: 'stamp_discord', label: 'Discord (+1.85)' },
  { id: 'stamp_google', label: 'Google (+2.25)' },
  { id: 'stamp_holonym', label: 'Holonym ZK (+6.50)' },
  { id: 'stamp_guild_pin', label: 'Guild Pin (+2.10)' },
];

interface IdentityPassportModalProps {
  isOpen: boolean;
  onClose: () => void;
  initialWallet?: string;
}

export default function IdentityPassportModal({
  isOpen,
  onClose,
  initialWallet,
}: IdentityPassportModalProps) {
  const [wallet, setWallet] = useState(
    initialWallet || '0x71c505ea5815a5bb182f25b290919ea0ff4d3204'
  );
  const [data, setData] = useState<IdentityEvaluation | null>(null);
  const [guide, setGuide] = useState<PassportStamp[]>([]);
  const [loading, setLoading] = useState(false);
  const [activeTab, setActiveTab] = useState<'my_stamps' | 'guide'>('my_stamps');
  const [dataQuality, setDataQuality] = useState<DataQualityMeta | null>(null);
  const [declaredStamps, setDeclaredStamps] = useState<string[]>([]);

  const evaluate = async (addr: string, stamps: string[] = declaredStamps) => {
    if (!addr.trim()) return;
    setLoading(true);
    try {
      const [resEval, resGuide] = await Promise.all([
        apiFetchEnvelope<{ data: IdentityEvaluation; data_quality?: DataQualityMeta }>('/identity/evaluate', {
          method: 'POST',
          body: JSON.stringify({
            wallet_address: addr,
            declared_stamps: stamps,
          }),
        }),
        apiFetchEnvelope<{ data: { guide: PassportStamp[] } }>('/identity/stamping-guide'),
      ]);
      if (resEval?.data) setData(resEval.data);
      if (resEval?.data_quality) setDataQuality(resEval.data_quality);
      if (resGuide?.data?.guide) setGuide(resGuide.data.guide);
    } catch (e) {
      console.error('Failed to evaluate identity', e);
    } finally {
      setLoading(false);
    }
  };

  const toggleDeclaredStamp = (id: string) => {
    const next = declaredStamps.includes(id)
      ? declaredStamps.filter((item) => item !== id)
      : [...declaredStamps, id];
    setDeclaredStamps(next);
    evaluate(wallet, next);
  };

  useEffect(() => {
    if (!isOpen) return;
    evaluate(wallet);
  }, [isOpen]);

  if (!isOpen) return null;

  return (
    <Modal onClose={onClose} title="链上人机身份凭证聚合与 Gitcoin Passport 戳记提升仪" backdropClassName="bg-black/60 backdrop-blur-sm">
      <div className="relative flex max-h-[92vh] w-full max-w-4xl flex-col rounded-2xl border border-line bg-surface p-6 shadow-2xl overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between border-b border-line pb-4">
          <div className="flex items-center gap-2.5">
            <span className="text-2xl">🪪</span>
            <div>
              <h3 className="text-lg font-bold text-ink flex items-center gap-2 flex-wrap">
                <span>链上人机身份凭证聚合与 Gitcoin Passport 戳记提升仪</span>
                <RealDataBadge dataQuality={dataQuality} label="4 源链上实测" />
                <SimulatedDataBadge dataQuality={dataQuality} note="启发式凭据分估算，非 Gitcoin 官方实时分数" />
              </h3>
              <p className="text-xs text-ink-muted">
                聚合 Gitcoin Passport, Linea POH, EAS 与 ENS 凭证，检测 20+ 分防女巫真人及格线
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-ink-muted hover:bg-surface-2 hover:text-ink transition"
          >
            ✕
          </button>
        </div>

        {/* Search / Evaluate Bar */}
        <div className="pt-4 space-y-2.5">
          <div className="flex gap-2">
            <input
              type="text"
              value={wallet}
              onChange={(e) => setWallet(e.target.value)}
              placeholder="输入 EVM 钱包地址 (0x...)"
              className="flex-1 rounded-xl border border-line bg-surface-2/60 px-3.5 py-2 text-xs font-mono text-ink placeholder:text-ink-muted"
            />
            <button
              type="button"
              disabled={loading}
              onClick={() => evaluate(wallet, declaredStamps)}
              className="btn-primary !py-2 !px-4 text-xs font-semibold"
            >
              {loading ? '评估中…' : '🔍 评估得分'}
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
            <span className="text-ink-muted mr-1">链下 OAuth / ZK 戳记声明:</span>
            {OFFCHAIN_STAMP_OPTIONS.map((opt) => {
              const selected = declaredStamps.includes(opt.id);
              return (
                <button
                  key={opt.id}
                  type="button"
                  disabled={loading}
                  onClick={() => toggleDeclaredStamp(opt.id)}
                  className={`px-2 py-0.5 rounded-lg border transition ${
                    selected
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-400 font-semibold'
                      : 'border-line bg-surface-2/60 text-ink-muted hover:text-ink'
                  }`}
                >
                  {selected ? '✓ ' : '+ '}
                  {opt.label}
                </button>
              );
            })}
          </div>
        </div>

        {/* Content */}
        <div className="my-4 flex-1 overflow-y-auto pr-1 space-y-4">
          {loading && !data ? (
            <div className="py-16 text-center text-sm text-ink-muted">正在连接各去中心化身份注册表…</div>
          ) : data ? (
            <>
              {/* Score Indicator Banner */}
              <div className="p-4 rounded-xl border border-line bg-surface-2/40 flex flex-col sm:flex-row items-center justify-between gap-4">
                <div className="flex items-center gap-4">
                  <div className="flex h-16 w-16 shrink-0 items-center justify-center rounded-2xl bg-surface border border-line font-mono font-bold">
                    <span
                      className={`text-2xl ${
                        data.passport_score >= 20 ? 'text-emerald-400' : 'text-amber-400'
                      }`}
                    >
                      {data.passport_score}
                    </span>
                  </div>
                  <div>
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-bold text-ink">综合人机凭证得分</span>
                      <span
                        className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${
                          data.is_human_verified
                            ? 'bg-emerald-500/15 text-emerald-400'
                            : 'bg-amber-500/15 text-amber-400'
                        }`}
                      >
                        {data.is_human_verified ? '✓ 达到 20分 认证线' : '未达 20分 及格线'}
                      </span>
                    </div>
                    <div className="text-xs text-ink-muted mt-0.5">{data.tier_description}</div>
                  </div>
                </div>

                <div className="flex gap-4 text-center text-xs">
                  <div className="p-2 rounded bg-surface border border-line">
                    <div className="text-[10px] text-ink-muted">已激活戳记</div>
                    <div className="text-base font-bold font-mono text-emerald-400">
                      {data.active_stamps_count} 项
                    </div>
                  </div>
                  <div className="p-2 rounded bg-surface border border-line">
                    <div className="text-[10px] text-ink-muted">待补齐戳记</div>
                    <div className="text-base font-bold font-mono text-ink-muted">
                      {data.missing_stamps_count} 项
                    </div>
                  </div>
                </div>
              </div>

              {/* On-chain live verification summary */}
              {data.onchain_verification && (
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-[11px]">
                  <div className="rounded-lg border border-line bg-surface-2/40 p-2.5">
                    <div className="text-ink-muted">ENS 主网反向解析</div>
                    <div className="mt-0.5 font-mono font-semibold text-ink">
                      {data.onchain_verification.ens_name || '未绑定主域名'}
                    </div>
                  </div>
                  <div className="rounded-lg border border-line bg-surface-2/40 p-2.5">
                    <div className="text-ink-muted">Linea POH 真人认证</div>
                    <div className="mt-0.5 font-semibold text-ink">
                      {data.onchain_verification.linea_poh_verified === true
                        ? '✓ 已认证'
                        : data.onchain_verification.linea_poh_verified === false
                        ? '未通过'
                        : '查询失败'}
                    </div>
                  </div>
                  <div className="rounded-lg border border-line bg-surface-2/40 p-2.5">
                    <div className="text-ink-muted">Snapshot DAO 投票</div>
                    <div className="mt-0.5 font-mono font-semibold text-ink">
                      {data.onchain_verification.snapshot_votes_sampled === null
                        ? '查询失败'
                        : `${data.onchain_verification.snapshot_votes_sampled}+ 票`}
                    </div>
                  </div>
                  <div className="rounded-lg border border-line bg-surface-2/40 p-2.5">
                    <div className="text-ink-muted">Safe 多签/合约地址</div>
                    <div className="mt-0.5 font-mono font-semibold text-ink">
                      {data.onchain_verification.contract_wallet_chains.length > 0
                        ? data.onchain_verification.contract_wallet_chains.join(', ')
                        : 'EOA 普通地址'}
                    </div>
                  </div>
                </div>
              )}

              {/* Quick Recommendations */}
              {!data.is_human_verified && data.recommended_next_stamps.length > 0 && (
                <div className="p-3.5 rounded-xl border border-brand-500/30 bg-brand-500/10 space-y-2">
                  <div className="text-xs font-bold text-brand-400 flex items-center gap-1.5">
                    <span>⚡ 极速冲刺 20分 盖戳捷径推荐 (低成本高权重)</span>
                  </div>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                    {data.recommended_next_stamps.map((st) => (
                      <div key={st.id} className="p-2.5 rounded-lg bg-surface/80 border border-line text-xs">
                        <div className="flex items-center justify-between">
                          <span className="font-semibold text-ink">{st.name}</span>
                          <span className="font-mono text-emerald-400 font-bold">+{st.weight} 分</span>
                        </div>
                        <div className="text-[10px] text-ink-muted mt-1">{st.guide}</div>
                        <div className="mt-1 text-[10px] font-mono text-ink-faint">
                          费用: {st.cost_usd === 0 ? '0 成本免费' : `$${st.cost_usd}`}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Tabs */}
              <div className="flex gap-4 border-b border-line text-xs font-semibold">
                <button
                  type="button"
                  onClick={() => setActiveTab('my_stamps')}
                  className={`pb-2 ${
                    activeTab === 'my_stamps'
                      ? 'border-b-2 border-brand-500 text-brand-500'
                      : 'text-ink-muted hover:text-ink'
                  }`}
                >
                  已点亮凭证 ({data.active_stamps.length})
                </button>
                <button
                  type="button"
                  onClick={() => setActiveTab('guide')}
                  className={`pb-2 ${
                    activeTab === 'guide'
                      ? 'border-b-2 border-brand-500 text-brand-500'
                      : 'text-ink-muted hover:text-ink'
                  }`}
                >
                  性价比盖戳指南 ({guide.length})
                </button>
              </div>

              {activeTab === 'my_stamps' ? (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  {data.active_stamps.map((st) => (
                    <div
                      key={st.id}
                      className="p-3 rounded-xl border border-emerald-500/20 bg-emerald-500/5 flex items-start justify-between gap-2"
                    >
                      <div>
                        <div className="flex items-center gap-1.5">
                          <span className="text-emerald-400 font-bold">✓</span>
                          <span className="font-semibold text-xs text-ink">{st.name}</span>
                        </div>
                        <div className="text-[11px] text-ink-muted mt-0.5">{st.provider}</div>
                      </div>
                      <span className="font-mono text-xs font-bold text-emerald-400">+{st.weight}</span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="space-y-2">
                  {guide.map((st) => (
                    <div
                      key={st.id}
                      className="p-3 rounded-xl border border-line bg-surface-2/40 flex items-center justify-between text-xs"
                    >
                      <div>
                        <div className="font-semibold text-ink">{st.name}</div>
                        <div className="text-[11px] text-ink-muted">{st.guide}</div>
                      </div>
                      <div className="text-right shrink-0">
                        <div className="font-mono font-bold text-brand-400">+{st.weight} 分</div>
                        <div className="text-[10px] text-ink-muted">
                          {st.cost_usd === 0 ? '免费' : `$${st.cost_usd}`}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </>
          ) : null}
        </div>

        {/* Footer */}
        <div className="border-t border-line pt-3 flex items-center justify-between text-xs text-ink-muted">
          <span>提示：绝大多数主流 L2 空投将 20 分设立为人机硬性门槛，建议重点点亮 GitHub, ZK-ID 与 Snapshot 凭证。</span>
          <button type="button" onClick={onClose} className="btn-secondary !py-1 !px-4">
            关闭
          </button>
        </div>
      </div>
    </Modal>
  );
}
