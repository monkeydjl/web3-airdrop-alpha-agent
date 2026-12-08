'use client';

import { useState, type ChangeEvent } from 'react';
import { ChevronDown, ChevronUp, Copy, Check, Database, FileUp, Play, AlertTriangle } from 'lucide-react';
import { apiFetch } from '@/lib/api';

type BreakpointKind = 'entry_expired' | 'backfill_broken';
type ActiveTab = 'single' | 'compare';
type ItemFilter = 'all' | 'loss' | 'unknown';

interface StepRatio {
  numerator: number;
  denominator: number;
  unknown_count: number;
  rate: number | null;
  rate_display: string;
}

interface SourceShare {
  count: number;
  share: number;
  share_display: string;
}

interface ReconciledItem {
  dedup_key: string;
  user_id: string;
  project_id: string;
  project_name: string | null;
  task_id: string;
  task_title: string | null;
  category: string | null;
  stage_at_rec: string | null;
  project_source: string | null;
  recommended_at: string;
  emission_count: number;
  executable_status: string;
  executable_evidence: string;
  participation_status: string;
  settlement_status: string;
  settlement_evidence: string;
  backfill_status: string;
  backfill_evidence: string;
  first_fixable_breakpoint: BreakpointKind | null;
  unknown_could_be: BreakpointKind | null;
}

interface ReconciliationReport {
  window_start: string;
  window_end: string;
  observation_cutoff: string;
  window_days: number;
  observation_days: number;
  dedup_scope: string;
  observation_complete: boolean;
  earliest_comparable_at: string | null;
  total_recommendations: number;
  source_breakdown: Record<string, SourceShare>;
  funnel: {
    executable_over_total: StepRatio;
    participated_over_executable: StepRatio;
    backfilled_over_engaged_settled: StepRatio;
    active_skip_count: number;
    pending_settlement_count: number;
    late_settlement_count: number;
  };
  decision: {
    selected_breakpoint: BreakpointKind | null;
    decision_reason: string;
    fixable_loss_counts: Record<string, number>;
    unknown_counts_by_breakpoint: Record<string, number>;
    total_fixable_losses: number;
    total_unknown_items: number;
    top_concentration_ratio: number | null;
    lead_over_second: number;
  };
  diagnostics?: Record<string, unknown>;
  items: ReconciledItem[];
}

interface SingleReconcileData {
  report: ReconciliationReport;
  markdown?: string;
}

interface CompareSideMetrics {
  total_recommendations: number;
  valid_recommendations: number;
  stage_reached: number;
  next_step_count: number;
  next_step_rate: number | null;
  next_step_rate_display: string;
  drop_count: number;
  drop_rate: number | null;
  drop_rate_display: string;
  unknown_count: number;
  total_unknown_items: number;
  source_breakdown: Record<string, SourceShare>;
  observation_complete: boolean;
  earliest_comparable_at: string | null;
}

interface BatchComparison {
  target_breakpoint: BreakpointKind;
  methodology_equal: boolean;
  verdict: string;
  earliest_comparable_at: string | null;
  incomparable_reasons: string[];
  warnings: string[];
  composition_shift: {
    source_tvd: number;
    category_tvd: number;
    stage_tvd: number;
  };
  before: CompareSideMetrics;
  after: CompareSideMetrics;
  delta: {
    total_recommendations: number;
    stage_reached: number;
    next_step_count: number;
    next_step_rate: number | null;
    drop_count: number;
    drop_rate: number | null;
    valid_recommendations: number;
    unknown_count: number;
  };
}

interface CompareReconcileData {
  comparison: BatchComparison;
  markdown?: string;
}

const DECISION_REASON_ZH: Record<string, string> = {
  selected: '首位原因在最不利未知项归类下仍保持领先，可提交确认单',
  insufficient_sample_size: '暂不改动：真实推荐样本量不足',
  no_fixable_loss: '暂不改动：未观测到已证实的可修复流失',
  tied_causes: '暂不改动：可修复流失首位并列',
  insufficient_concentration: '暂不改动：首位集中度或领先条数未达门槛',
  unknowns_could_flip_ranking: '暂不改动：将关联不明/未知任务计入次高原因即可改变首位排序',
};

const VERDICT_ZH: Record<string, { label: string; tone: 'emerald' | 'amber' | 'red' | 'neutral' }> = {
  improved: { label: '达标改善（未出现绝对数量下降或未知项抵消）', tone: 'emerald' },
  regressed: { label: '进入下一步比例下降（触发退化关注）', tone: 'red' },
  no_change: { label: '两批无明显变化', tone: 'neutral' },
  report_diff_only: { label: '不可比或绝对数量下降 · 暂不归因（仅报告差异）', tone: 'amber' },
  observation_incomplete: { label: '观察期未满 · 延后比较', tone: 'amber' },
  incomparable_methodology: { label: '统计口径不一致 · 不可比', tone: 'amber' },
  insufficient_sample_size: { label: '可比样本不足或零分母 · 暂不归因', tone: 'amber' },
  inconclusive_due_to_unknowns: { label: '未知项足以抵消表观变化 · 暂不归因', tone: 'amber' },
};

const BREAKPOINT_ZH: Record<string, string> = {
  entry_expired: '推荐时入口已过期（entry_expired）',
  backfill_broken: '结算后回填中断（backfill_broken）',
};

function makeRec(
  pid: string,
  taskId: string,
  opts: { recAt: string; source?: string; expired?: boolean; title?: string },
) {
  const camp: Record<string, string> = {
    kind: 'campaign',
    source: 'galxe',
    url: `https://galxe.com/${pid}/campaign/1`,
    status: 'active',
    checked_at: opts.recAt,
  };
  if (opts.expired) {
    camp.ends_at = '2026-11-01T00:00:00Z';
  }
  return {
    user_id: 'default',
    project_id: pid,
    project_name: `项目 ${pid}`,
    task_id: taskId,
    task_title: opts.title ?? `任务 ${taskId}`,
    category: 'official',
    stage: 'testnet',
    project_source: opts.source ?? 'defillama',
    recommended_at: opts.recAt,
    evidence_snapshot: {
      site_alive: true,
      site_http_status: 200,
      curation_evidence: [camp],
    },
  };
}

function buildBaselineSample() {
  return {
    window_start: '2026-11-01T00:00:00Z',
    window_end: '2026-11-08T00:00:00Z',
    observation_cutoff: '2026-11-15T00:00:00Z',
    observation_days: 7,
    dedup_scope: 'window',
    min_comparable_samples: 2,
    recommendations: [
      makeRec('proj-alpha', 'official-task-portal', {
        recAt: '2026-11-02T10:00:00Z',
        source: 'defillama',
        expired: true,
        title: '完成官方任务门户',
      }),
      // 同任务重复推荐，验证自动去重
      makeRec('proj-alpha', 'official-task-portal', {
        recAt: '2026-11-03T10:00:00Z',
        source: 'defillama',
        expired: true,
        title: '完成官方任务门户',
      }),
      // 同项目不同任务，验证各自保留一条
      makeRec('proj-alpha', 'testnet-faucet-guide', {
        recAt: '2026-11-02T10:05:00Z',
        source: 'defillama',
        expired: false,
        title: '领取测试网水龙头',
      }),
      makeRec('proj-beta', 'official-task-portal', {
        recAt: '2026-11-02T12:00:00Z',
        source: 'rootdata',
        expired: true,
        title: '完成官方积分活动',
      }),
    ],
    interactions: [
      {
        id: 101,
        user_id: 'default',
        project_id: 'proj-alpha',
        status: 'done',
        activities: '领取测试网水龙头',
        note: '来自今日行动：[testnet-faucet-guide] 领取测试网水龙头',
        outcome: 'pending',
        created_at: '2026-11-03T12:00:00Z',
      },
    ],
    roi_outcomes: [],
    projects: [
      { id: 'proj-alpha', name: '项目 proj-alpha', stage: 'testnet', source: 'defillama' },
      { id: 'proj-beta', name: '项目 proj-beta', stage: 'testnet', source: 'rootdata' },
    ],
    skips: [],
  };
}

function buildUnknownFlipSample() {
  const recs = [];
  const interactions = [];
  const projects: Record<string, unknown>[] = [];
  for (let i = 0; i < 6; i += 1) {
    recs.push(
      makeRec(`exp-${i}`, 'official-task-portal', {
        recAt: '2026-11-02T00:00:00Z',
        source: 'defillama',
        expired: true,
      }),
    );
  }
  recs.push(makeRec('bf-0', 'official-task-portal', { recAt: '2026-11-02T00:00:00Z', source: 'defillama' }));
  interactions.push({
    id: 10,
    user_id: 'default',
    project_id: 'bf-0',
    status: 'done',
    outcome: 'pending',
    created_at: '2026-11-03T00:00:00Z',
  });
  projects.push({
    id: 'bf-0',
    stage: 'ended',
    source: 'defillama',
    meta: JSON.stringify({ ended_at: '2026-11-04T00:00:00Z' }),
  });
  // 5 条缺失项目结算状态的已参与任务 → unknown_could_be=backfill_broken（1+5 >= 6，可翻转排序）
  for (let i = 0; i < 5; i += 1) {
    const pid = `unk-${i}`;
    recs.push(makeRec(pid, 'official-task-portal', { recAt: '2026-11-02T00:00:00Z', source: 'rootdata' }));
    interactions.push({
      id: 20 + i,
      user_id: 'default',
      project_id: pid,
      status: 'done',
      outcome: 'pending',
      created_at: '2026-11-03T00:00:00Z',
    });
  }
  return {
    window_start: '2026-11-01T00:00:00Z',
    window_end: '2026-11-08T00:00:00Z',
    observation_cutoff: '2026-11-15T00:00:00Z',
    observation_days: 7,
    dedup_scope: 'window',
    min_comparable_samples: 10,
    recommendations: recs,
    interactions,
    roi_outcomes: [],
    projects,
    skips: [],
  };
}

function buildMissingSnapshotSample() {
  return {
    window_start: '2026-11-01T00:00:00Z',
    window_end: '2026-11-08T00:00:00Z',
    observation_cutoff: '2026-11-15T00:00:00Z',
    interactions: [],
    roi_outcomes: [],
  };
}

function buildEmptyBatchSample() {
  return {
    window_start: '2026-11-01T00:00:00Z',
    window_end: '2026-11-08T00:00:00Z',
    observation_cutoff: '2026-11-15T00:00:00Z',
    recommendations: [],
    interactions: [],
    roi_outcomes: [],
  };
}

function buildComparePreset(kind: 'improved' | 'early' | 'count_drop' | 'source_shift') {
  const beforeRecs = Array.from({ length: kind === 'count_drop' ? 20 : 12 }, (_, i) =>
    makeRec(`b-${i}`, 'official-task-portal', {
      recAt: '2026-11-02T00:00:00Z',
      source: 'defillama',
      expired: i < (kind === 'count_drop' ? 10 : 6),
    }),
  );
  const afterCount = kind === 'count_drop' ? 12 : 12;
  const afterExpired = kind === 'count_drop' ? 4 : 1;
  const afterSource = kind === 'source_shift' ? 'rootdata' : 'defillama';
  const afterCutoff = kind === 'early' ? '2026-11-12T00:00:00Z' : '2026-11-22T00:00:00Z';

  const afterRecs = Array.from({ length: afterCount }, (_, i) =>
    makeRec(`a-${i}`, 'official-task-portal', {
      recAt: '2026-11-09T00:00:00Z',
      source: afterSource,
      expired: i < afterExpired,
    }),
  );

  return {
    before: {
      window_start: '2026-11-01T00:00:00Z',
      window_end: '2026-11-08T00:00:00Z',
      observation_cutoff: '2026-11-15T00:00:00Z',
      observation_days: 7,
      dedup_scope: 'window',
      min_comparable_samples: 10,
      recommendations: beforeRecs,
      interactions: [],
      roi_outcomes: [],
    },
    after: {
      window_start: '2026-11-08T00:00:00Z',
      window_end: '2026-11-15T00:00:00Z',
      observation_cutoff: afterCutoff,
      observation_days: 7,
      dedup_scope: 'window',
      min_comparable_samples: 10,
      recommendations: afterRecs,
      interactions: [],
      roi_outcomes: [],
    },
  };
}

function toneClass(tone: 'emerald' | 'amber' | 'red' | 'neutral'): string {
  switch (tone) {
    case 'emerald':
      return 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-200';
    case 'amber':
      return 'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-200';
    case 'red':
      return 'border-red-200 bg-red-50 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300';
    default:
      return 'border-line bg-surface-subtle text-ink';
  }
}

export function ActionReconciliationPanel() {
  const [expanded, setExpanded] = useState(true);
  const [tab, setTab] = useState<ActiveTab>('single');

  // Single-batch state
  const [singleJson, setSingleJson] = useState(() => JSON.stringify(buildBaselineSample(), null, 2));
  const [singleLoading, setSingleLoading] = useState(false);
  const [singleError, setSingleError] = useState('');
  const [singleResult, setSingleResult] = useState<SingleReconcileData | null>(null);
  const [itemFilter, setItemFilter] = useState<ItemFilter>('all');

  // Compare-batch state
  const initialCompare = buildComparePreset('improved');
  const [beforeJson, setBeforeJson] = useState(() => JSON.stringify(initialCompare.before, null, 2));
  const [afterJson, setAfterJson] = useState(() => JSON.stringify(initialCompare.after, null, 2));
  const [targetBreakpoint, setTargetBreakpoint] = useState<BreakpointKind>('entry_expired');
  const [minSamples, setMinSamples] = useState(10);
  const [sourceShiftThreshold, setSourceShiftThreshold] = useState(0.35);
  const [volumeDropRatio, setVolumeDropRatio] = useState(0.5);
  const [compareLoading, setCompareLoading] = useState(false);
  const [compareError, setCompareError] = useState('');
  const [compareResult, setCompareResult] = useState<CompareReconcileData | null>(null);

  const [copiedMd, setCopiedMd] = useState(false);

  const handleFileLoad = (setter: (value: string) => void) => (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        setter(reader.result);
      }
    };
    reader.readAsText(file, 'utf-8');
    e.target.value = '';
  };

  const runSingle = async () => {
    setSingleError('');
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(singleJson) as Record<string, unknown>;
    } catch {
      setSingleError('输入内容不是合法 JSON，请检查括号与逗号后再试。');
      return;
    }
    setSingleLoading(true);
    try {
      const data = await apiFetch<SingleReconcileData>('/action-queue/reconcile', {
        method: 'POST',
        body: JSON.stringify({ ...parsed, include_markdown: true }),
      });
      setSingleResult(data);
    } catch (err: unknown) {
      setSingleResult(null);
      setSingleError(err instanceof Error ? err.message : '对账请求失败');
    } finally {
      setSingleLoading(false);
    }
  };

  const runLiveReconcile = async (windowDays: 7 | 30) => {
    setSingleError('');
    setSingleLoading(true);
    try {
      const data = await apiFetch<SingleReconcileData>(
        `/action-queue/reconcile/live?window_days=${windowDays}&observation_days=7&min_comparable_samples=2&include_markdown=true`,
      );
      setSingleResult(data);
    } catch (err: unknown) {
      setSingleResult(null);
      setSingleError(err instanceof Error ? err.message : '读取本库真实批次对账失败');
    } finally {
      setSingleLoading(false);
    }
  };

  const runCompare = async () => {
    setCompareError('');
    let beforeObj: Record<string, unknown>;
    let afterObj: Record<string, unknown>;
    try {
      beforeObj = JSON.parse(beforeJson) as Record<string, unknown>;
    } catch {
      setCompareError('「基线批次」输入不是合法 JSON，请检查后再试。');
      return;
    }
    try {
      afterObj = JSON.parse(afterJson) as Record<string, unknown>;
    } catch {
      setCompareError('「复测批次」输入不是合法 JSON，请检查后再试。');
      return;
    }
    setCompareLoading(true);
    try {
      const data = await apiFetch<CompareReconcileData>('/action-queue/reconcile/compare', {
        method: 'POST',
        body: JSON.stringify({
          before: beforeObj,
          after: afterObj,
          target_breakpoint: targetBreakpoint,
          min_comparable_samples: minSamples,
          source_shift_threshold: sourceShiftThreshold,
          valid_volume_drop_ratio: volumeDropRatio,
          require_non_decreasing_next_step: true,
          include_markdown: true,
        }),
      });
      setCompareResult(data);
    } catch (err: unknown) {
      setCompareResult(null);
      setCompareError(err instanceof Error ? err.message : '对比请求失败');
    } finally {
      setCompareLoading(false);
    }
  };

  const copyMarkdown = async (md?: string) => {
    if (!md) return;
    try {
      await navigator.clipboard.writeText(md);
      setCopiedMd(true);
      setTimeout(() => setCopiedMd(false), 2000);
    } catch {
      // ignore clipboard permission errors
    }
  };

  const report = singleResult?.report ?? null;
  const filteredItems = (report?.items ?? []).filter((it) => {
    if (itemFilter === 'loss') return it.first_fixable_breakpoint !== null;
    if (itemFilter === 'unknown') return it.first_fixable_breakpoint === null && it.unknown_could_be !== null;
    return true;
  });

  const cmp = compareResult?.comparison ?? null;
  const cmpVerdict = cmp ? (VERDICT_ZH[cmp.verdict] ?? { label: cmp.verdict, tone: 'neutral' as const }) : null;
  const cmpSources = cmp
    ? Array.from(
        new Set([...Object.keys(cmp.before.source_breakdown ?? {}), ...Object.keys(cmp.after.source_breakdown ?? {})]),
      ).sort()
    : [];

  return (
    <section className="dash-card p-5" aria-label="推荐批次只读对账与同口径复测">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-sm font-semibold text-ink">推荐批次只读对账与同口径复测</h2>
          <span className="aq-chip">只读 · 不写库不改分</span>
        </div>
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="btn-secondary !px-2.5 !py-1 text-xs"
        >
          {expanded ? (
            <>
              收起 <ChevronUp className="ml-1 inline h-3.5 w-3.5" />
            </>
          ) : (
            <>
              展开试用 <ChevronDown className="ml-1 inline h-3.5 w-3.5" />
            </>
          )}
        </button>
      </div>
      <p className="mt-1 text-xs text-ink-muted">
        提交脱敏推荐快照、对应参与和结算记录，直接在页面核对逐环节流失、未知项翻转影响及两批同口径复测差异。
      </p>

      {expanded && (
        <div className="mt-4 space-y-4">
          {/* 顶部切换 */}
          <div className="flex flex-wrap items-center gap-2 border-b border-line pb-3">
            <button
              type="button"
              onClick={() => setTab('single')}
              className={tab === 'single' ? 'btn-primary !py-1.5 text-xs' : 'btn-secondary !py-1.5 text-xs'}
            >
              1. 单批对账（基线核查）
            </button>
            <button
              type="button"
              onClick={() => setTab('compare')}
              className={tab === 'compare' ? 'btn-primary !py-1.5 text-xs' : 'btn-secondary !py-1.5 text-xs'}
            >
              2. 两批同口径复测对比
            </button>
          </div>

          {tab === 'single' && (
            <div className="space-y-4">
              {/* 快捷载入预设 / 文件上传 */}
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs text-ink-muted">一键载入场景：</span>
                <button
                  type="button"
                  className="btn-secondary !px-2.5 !py-1 text-xs"
                  onClick={() => {
                    setSingleJson(JSON.stringify(buildBaselineSample(), null, 2));
                    setSingleError('');
                  }}
                >
                  基线示例（含重复/同项目双任务）
                </button>
                <button
                  type="button"
                  className="btn-secondary !px-2.5 !py-1 text-xs"
                  onClick={() => {
                    setSingleJson(JSON.stringify(buildUnknownFlipSample(), null, 2));
                    setSingleError('');
                  }}
                >
                  未知项翻转排序示例
                </button>
                <button
                  type="button"
                  className="btn-secondary !px-2.5 !py-1 text-xs"
                  onClick={() => {
                    setSingleJson(JSON.stringify(buildMissingSnapshotSample(), null, 2));
                    setSingleError('');
                  }}
                >
                  缺快照报错示例
                </button>
                <button
                  type="button"
                  className="btn-secondary !px-2.5 !py-1 text-xs"
                  onClick={() => {
                    setSingleJson(JSON.stringify(buildEmptyBatchSample(), null, 2));
                    setSingleError('');
                  }}
                >
                  空批次（零分母）示例
                </button>
                <label className="btn-secondary cursor-pointer !px-2.5 !py-1 text-xs">
                  <FileUp className="mr-1 inline h-3.5 w-3.5" />
                  上传脱敏 JSON
                  <input type="file" accept=".json" className="hidden" onChange={handleFileLoad(setSingleJson)} />
                </label>
              </div>

              <textarea
                value={singleJson}
                onChange={(e) => setSingleJson(e.target.value)}
                rows={8}
                spellCheck={false}
                aria-label="单批脱敏 JSON 输入"
                className="w-full rounded-lg border border-line bg-surface-subtle p-3 font-mono text-xs text-ink focus:outline-none focus:ring-2 focus:ring-brand/40"
              />

              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={() => runLiveReconcile(7)}
                  disabled={singleLoading}
                  className="btn-primary !py-1.5 text-xs"
                >
                  <Database className="mr-1 inline h-3.5 w-3.5" />
                  {singleLoading ? '读取中…' : '读取本库近 7 天真实批次'}
                </button>
                <button
                  type="button"
                  onClick={() => runLiveReconcile(30)}
                  disabled={singleLoading}
                  className="btn-secondary !py-1.5 text-xs"
                >
                  近 30 天本库批次
                </button>
                <button
                  type="button"
                  onClick={runSingle}
                  disabled={singleLoading}
                  className="btn-secondary !py-1.5 text-xs"
                >
                  <Play className="mr-1 inline h-3.5 w-3.5" />
                  {singleLoading ? '对账计算中…' : '运行上方 JSON 对账'}
                </button>
                {singleResult?.markdown && (
                  <button
                    type="button"
                    onClick={() => copyMarkdown(singleResult.markdown)}
                    className="btn-secondary !py-1.5 text-xs"
                  >
                    {copiedMd ? (
                      <>
                        <Check className="mr-1 inline h-3.5 w-3.5" /> 已复制 Markdown 报告
                      </>
                    ) : (
                      <>
                        <Copy className="mr-1 inline h-3.5 w-3.5" /> 复制 Markdown 报告
                      </>
                    )}
                  </button>
                )}
              </div>

              {singleError && (
                <div
                  role="alert"
                  className="rounded-lg border border-red-200 bg-red-50 px-3 py-2.5 text-xs text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300"
                >
                  <AlertTriangle className="mr-1.5 inline h-4 w-4" />
                  {singleError}
                </div>
              )}

              {report && (
                <div className="space-y-4">
                  {/* 断点选择结论 */}
                  <div
                    className={`rounded-lg border px-4 py-3 text-xs ${toneClass(
                      report.decision.selected_breakpoint ? 'emerald' : 'amber',
                    )}`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2 font-semibold">
                      <span>
                        断点结论：
                        {report.decision.selected_breakpoint
                          ? BREAKPOINT_ZH[report.decision.selected_breakpoint] ?? report.decision.selected_breakpoint
                          : '暂不改动（未选定单一修复点）'}
                      </span>
                      {report.diagnostics?.input_mode === 'live_db_ro' && (
                        <span className="rounded bg-black/10 px-1.5 py-0.5 font-mono text-[10px] dark:bg-white/10">
                          数据源：本库只读直连 (live_db_ro)
                        </span>
                      )}
                    </div>
                    <p className="mt-1">
                      {DECISION_REASON_ZH[report.decision.decision_reason] ?? report.decision.decision_reason}
                    </p>
                    <p className="mt-1 opacity-90">
                      去重后真实推荐 <strong>{report.total_recommendations}</strong> 条 · 首次可修复流失：入口过期{' '}
                      <strong>{report.decision.fixable_loss_counts.entry_expired ?? 0}</strong> 条 / 回填中断{' '}
                      <strong>{report.decision.fixable_loss_counts.backfill_broken ?? 0}</strong> 条 · 未知项归因：入口{' '}
                      <strong>{report.decision.unknown_counts_by_breakpoint.entry_expired ?? 0}</strong> / 回填{' '}
                      <strong>{report.decision.unknown_counts_by_breakpoint.backfill_broken ?? 0}</strong>
                    </p>
                    {!report.observation_complete && report.earliest_comparable_at && (
                      <p className="mt-1 font-medium">
                        观察期尚未届满，最早可复核截止时间（UTC）：{report.earliest_comparable_at}
                      </p>
                    )}
                  </div>

                  {/* 漏斗表 + 来源构成表 */}
                  <div className="grid gap-4 md:grid-cols-2">
                    <div className="overflow-x-auto rounded-lg border border-line">
                      <table className="w-full text-left text-xs">
                        <thead className="bg-surface-subtle text-ink-muted">
                          <tr>
                            <th className="px-3 py-2">环节</th>
                            <th className="px-3 py-2">分子 / 分母</th>
                            <th className="px-3 py-2">比例</th>
                            <th className="px-3 py-2">未知数</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-line text-ink">
                          <tr>
                            <td className="px-3 py-2">可执行 / 全部推荐</td>
                            <td className="px-3 py-2">
                              {report.funnel.executable_over_total.numerator} /{' '}
                              {report.funnel.executable_over_total.denominator}
                            </td>
                            <td className="px-3 py-2 font-medium">{report.funnel.executable_over_total.rate_display}</td>
                            <td className="px-3 py-2">{report.funnel.executable_over_total.unknown_count}</td>
                          </tr>
                          <tr>
                            <td className="px-3 py-2">参与 / 可执行</td>
                            <td className="px-3 py-2">
                              {report.funnel.participated_over_executable.numerator} /{' '}
                              {report.funnel.participated_over_executable.denominator}
                            </td>
                            <td className="px-3 py-2 font-medium">
                              {report.funnel.participated_over_executable.rate_display}
                            </td>
                            <td className="px-3 py-2">{report.funnel.participated_over_executable.unknown_count}</td>
                          </tr>
                          <tr>
                            <td className="px-3 py-2">已回填 / 已参与且应结算</td>
                            <td className="px-3 py-2">
                              {report.funnel.backfilled_over_engaged_settled.numerator} /{' '}
                              {report.funnel.backfilled_over_engaged_settled.denominator}
                            </td>
                            <td className="px-3 py-2 font-medium">
                              {report.funnel.backfilled_over_engaged_settled.rate_display}
                            </td>
                            <td className="px-3 py-2">{report.funnel.backfilled_over_engaged_settled.unknown_count}</td>
                          </tr>
                        </tbody>
                      </table>
                      <div className="border-t border-line bg-surface-subtle px-3 py-1.5 text-[11px] text-ink-muted">
                        不计入推荐错误：主动跳过 {report.funnel.active_skip_count} · 待结算{' '}
                        {report.funnel.pending_settlement_count} · 晚结算 {report.funnel.late_settlement_count}
                      </div>
                    </div>

                    <div className="overflow-x-auto rounded-lg border border-line">
                      <table className="w-full text-left text-xs">
                        <thead className="bg-surface-subtle text-ink-muted">
                          <tr>
                            <th className="px-3 py-2">来源</th>
                            <th className="px-3 py-2">任务数</th>
                            <th className="px-3 py-2">占比</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-line text-ink">
                          {Object.keys(report.source_breakdown).length === 0 ? (
                            <tr>
                              <td colSpan={3} className="px-3 py-4 text-center text-ink-muted">
                                空批次（分母为 0，不输出百分比）
                              </td>
                            </tr>
                          ) : (
                            Object.entries(report.source_breakdown).map(([src, info]) => (
                              <tr key={src}>
                                <td className="px-3 py-2 font-mono">{src}</td>
                                <td className="px-3 py-2">{info.count}</td>
                                <td className="px-3 py-2">{info.share_display}</td>
                              </tr>
                            ))
                          )}
                        </tbody>
                      </table>
                    </div>
                  </div>

                  {/* 可追溯逐条明细 */}
                  {report.items.length > 0 && (
                    <div className="space-y-2">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="text-xs font-medium text-ink">
                          逐条任务抽查明细（共 {filteredItems.length} / {report.items.length} 条）
                        </span>
                        <div className="flex items-center gap-1.5">
                          {(
                            [
                              ['all', '全部'],
                              ['loss', '仅看可修复流失'],
                              ['unknown', '仅看未知项'],
                            ] as const
                          ).map(([key, label]) => (
                            <button
                              key={key}
                              type="button"
                              onClick={() => setItemFilter(key)}
                              className={itemFilter === key ? 'btn-primary !px-2 !py-0.5 text-[11px]' : 'btn-secondary !px-2 !py-0.5 text-[11px]'}
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                      </div>
                      <div className="overflow-x-auto rounded-lg border border-line">
                        <table className="w-full text-left text-[11px]">
                          <thead className="bg-surface-subtle text-ink-muted">
                            <tr>
                              <th className="px-2.5 py-2">项目 / 任务</th>
                              <th className="px-2.5 py-2">来源</th>
                              <th className="px-2.5 py-2">可执行</th>
                              <th className="px-2.5 py-2">参与</th>
                              <th className="px-2.5 py-2">结算 / 回填</th>
                              <th className="px-2.5 py-2">首因</th>
                              <th className="px-2.5 py-2">当时判定依据</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-line text-ink">
                            {filteredItems.map((it) => (
                              <tr key={it.dedup_key}>
                                <td className="px-2.5 py-2">
                                  <div className="font-medium">{it.project_name || it.project_id}</div>
                                  <div className="font-mono text-ink-muted">
                                    {it.task_id}
                                    {it.emission_count > 1 ? ` (合并 ${it.emission_count} 次推荐)` : ''}
                                  </div>
                                </td>
                                <td className="px-2.5 py-2 font-mono">{it.project_source || 'unknown'}</td>
                                <td className="px-2.5 py-2">{it.executable_status}</td>
                                <td className="px-2.5 py-2">{it.participation_status}</td>
                                <td className="px-2.5 py-2">
                                  {it.settlement_status} / {it.backfill_status}
                                </td>
                                <td className="px-2.5 py-2 font-mono">
                                  {it.first_fixable_breakpoint ?? (it.unknown_could_be ? `unknown(${it.unknown_could_be})` : 'none')}
                                </td>
                                <td className="max-w-xs break-all px-2.5 py-2 font-mono text-ink-muted">
                                  入口:{it.executable_evidence}; 回填:{it.backfill_evidence}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {tab === 'compare' && (
            <div className="space-y-4">
              {/* 对比预设 */}
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs text-ink-muted">一键载入复测场景：</span>
                {(
                  [
                    ['improved', '达标改善示例'],
                    ['early', '提前对比（未满观察期）'],
                    ['count_drop', '比例升但绝对数量降'],
                    ['source_shift', '来源偏移超限不可比'],
                  ] as const
                ).map(([preset, label]) => (
                  <button
                    key={preset}
                    type="button"
                    className="btn-secondary !px-2.5 !py-1 text-xs"
                    onClick={() => {
                      const data = buildComparePreset(preset);
                      setBeforeJson(JSON.stringify(data.before, null, 2));
                      setAfterJson(JSON.stringify(data.after, null, 2));
                      setCompareError('');
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {/* 口径与界限参数 */}
              <div className="grid gap-3 rounded-lg border border-line bg-surface-subtle p-3 text-xs sm:grid-cols-4">
                <label className="flex flex-col gap-1">
                  <span className="text-ink-muted">目标环节</span>
                  <select
                    value={targetBreakpoint}
                    onChange={(e) => setTargetBreakpoint(e.target.value as BreakpointKind)}
                    className="rounded border border-line bg-surface px-2 py-1 text-ink"
                  >
                    <option value="entry_expired">入口过期（entry_expired）</option>
                    <option value="backfill_broken">回填中断（backfill_broken）</option>
                  </select>
                </label>
                <label className="flex flex-col gap-1">
                  <span className="text-ink-muted">最少可比样本</span>
                  <input
                    type="number"
                    min={1}
                    max={10000}
                    value={minSamples}
                    onChange={(e) => setMinSamples(Math.max(1, Number(e.target.value) || 1))}
                    className="rounded border border-line bg-surface px-2 py-1 text-ink"
                  />
                </label>
                <label className="flex flex-col gap-1">
                  <span className="text-ink-muted">来源偏移上限（TVD）</span>
                  <input
                    type="number"
                    min={0.05}
                    max={1}
                    step={0.05}
                    value={sourceShiftThreshold}
                    onChange={(e) => setSourceShiftThreshold(Math.min(1, Math.max(0.05, Number(e.target.value) || 0.35)))}
                    className="rounded border border-line bg-surface px-2 py-1 text-ink"
                  />
                </label>
                <label className="flex flex-col gap-1">
                  <span className="text-ink-muted">分母降幅警戒线</span>
                  <input
                    type="number"
                    min={0.05}
                    max={1}
                    step={0.05}
                    value={volumeDropRatio}
                    onChange={(e) => setVolumeDropRatio(Math.min(1, Math.max(0.05, Number(e.target.value) || 0.5)))}
                    className="rounded border border-line bg-surface px-2 py-1 text-ink"
                  />
                </label>
              </div>

              {/* 两批 JSON 输入 */}
              <div className="grid gap-3 md:grid-cols-2">
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-ink">改动前（基线批 JSON）</span>
                    <label className="btn-secondary cursor-pointer !px-2 !py-0.5 text-[11px]">
                      <FileUp className="mr-1 inline h-3 w-3" />
                      上传基线 JSON
                      <input type="file" accept=".json" className="hidden" onChange={handleFileLoad(setBeforeJson)} />
                    </label>
                  </div>
                  <textarea
                    value={beforeJson}
                    onChange={(e) => setBeforeJson(e.target.value)}
                    rows={7}
                    spellCheck={false}
                    aria-label="基线批次 JSON"
                    className="w-full rounded-lg border border-line bg-surface-subtle p-2.5 font-mono text-xs text-ink"
                  />
                </div>
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-ink">改动后（复测批 JSON）</span>
                    <label className="btn-secondary cursor-pointer !px-2 !py-0.5 text-[11px]">
                      <FileUp className="mr-1 inline h-3 w-3" />
                      上传复测 JSON
                      <input type="file" accept=".json" className="hidden" onChange={handleFileLoad(setAfterJson)} />
                    </label>
                  </div>
                  <textarea
                    value={afterJson}
                    onChange={(e) => setAfterJson(e.target.value)}
                    rows={7}
                    spellCheck={false}
                    aria-label="复测批次 JSON"
                    className="w-full rounded-lg border border-line bg-surface-subtle p-2.5 font-mono text-xs text-ink"
                  />
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={runCompare}
                  disabled={compareLoading}
                  className="btn-primary !py-1.5 text-xs"
                >
                  <Play className="mr-1 inline h-3.5 w-3.5" />
                  {compareLoading ? '对比计算中…' : '运行同口径复测对比'}
                </button>
                {compareResult?.markdown && (
                  <button
                    type="button"
                    onClick={() => copyMarkdown(compareResult.markdown)}
                    className="btn-secondary !py-1.5 text-xs"
                  >
                    {copiedMd ? (
                      <>
                        <Check className="mr-1 inline h-3.5 w-3.5" /> 已复制对比报告
                      </>
                    ) : (
                      <>
                        <Copy className="mr-1 inline h-3.5 w-3.5" /> 复制 Markdown 对比报告
                      </>
                    )}
                  </button>
                )}
              </div>

              {compareError && (
                <div
                  role="alert"
                  className="rounded-lg border border-red-200 bg-red-50 px-3 py-2.5 text-xs text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300"
                >
                  <AlertTriangle className="mr-1.5 inline h-4 w-4" />
                  {compareError}
                </div>
              )}

              {cmp && cmpVerdict && (
                <div className="space-y-4">
                  <div className={`rounded-lg border px-4 py-3 text-xs ${toneClass(cmpVerdict.tone)}`}>
                    <div className="font-semibold">
                      对比结论：{cmpVerdict.label}（<code className="font-mono">{cmp.verdict}</code>）
                    </div>
                    {cmp.earliest_comparable_at && cmp.verdict === 'observation_incomplete' && (
                      <p className="mt-1 font-medium">
                        还需等待至最早可复核截止时间（UTC）：<code className="font-mono">{cmp.earliest_comparable_at}</code>
                      </p>
                    )}
                    {cmp.incomparable_reasons.length > 0 && (
                      <p className="mt-1">
                        阻断归因原因：<code className="font-mono">{cmp.incomparable_reasons.join(', ')}</code>
                      </p>
                    )}
                    {cmp.warnings.length > 0 && (
                      <ul className="mt-1.5 list-disc space-y-0.5 pl-4">
                        {cmp.warnings.map((w) => (
                          <li key={w}>{w}</li>
                        ))}
                      </ul>
                    )}
                  </div>

                  {/* 并列核心指标表 */}
                  <div className="overflow-x-auto rounded-lg border border-line">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-surface-subtle text-ink-muted">
                        <tr>
                          <th className="px-3 py-2">核心指标</th>
                          <th className="px-3 py-2">改动前（基线批）</th>
                          <th className="px-3 py-2">改动后（复测批）</th>
                          <th className="px-3 py-2">变化</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-line text-ink">
                        <tr>
                          <td className="px-3 py-2">推荐总数（去重后）</td>
                          <td className="px-3 py-2">{cmp.before.total_recommendations}</td>
                          <td className="px-3 py-2">{cmp.after.total_recommendations}</td>
                          <td className="px-3 py-2">
                            {cmp.delta.total_recommendations >= 0 ? '+' : ''}
                            {cmp.delta.total_recommendations}
                          </td>
                        </tr>
                        <tr>
                          <td className="px-3 py-2">目标环节任务数（分母）</td>
                          <td className="px-3 py-2">{cmp.before.stage_reached}</td>
                          <td className="px-3 py-2">{cmp.after.stage_reached}</td>
                          <td className="px-3 py-2">
                            {cmp.delta.stage_reached >= 0 ? '+' : ''}
                            {cmp.delta.stage_reached}
                          </td>
                        </tr>
                        <tr>
                          <td className="px-3 py-2 font-medium">进入下一步任务数及占比</td>
                          <td className="px-3 py-2">
                            {cmp.before.next_step_count}（{cmp.before.next_step_rate_display}）
                          </td>
                          <td className="px-3 py-2">
                            {cmp.after.next_step_count}（{cmp.after.next_step_rate_display}）
                          </td>
                          <td
                            className={`px-3 py-2 font-semibold ${
                              cmp.delta.next_step_count < 0
                                ? 'text-red-600 dark:text-red-400'
                                : cmp.delta.next_step_count > 0
                                  ? 'text-emerald-600 dark:text-emerald-400'
                                  : ''
                            }`}
                          >
                            {cmp.delta.next_step_count >= 0 ? '+' : ''}
                            {cmp.delta.next_step_count}
                            {cmp.delta.next_step_rate !== null
                              ? `（${cmp.delta.next_step_rate >= 0 ? '+' : ''}${(cmp.delta.next_step_rate * 100).toFixed(1)}pp）`
                              : ''}
                            {cmp.delta.next_step_count < 0 ? ' · 绝对数量下降' : ''}
                          </td>
                        </tr>
                        <tr>
                          <td className="px-3 py-2">目标环节流失数及占比</td>
                          <td className="px-3 py-2">
                            {cmp.before.drop_count}（{cmp.before.drop_rate_display}）
                          </td>
                          <td className="px-3 py-2">
                            {cmp.after.drop_count}（{cmp.after.drop_rate_display}）
                          </td>
                          <td className="px-3 py-2">
                            {cmp.delta.drop_count >= 0 ? '+' : ''}
                            {cmp.delta.drop_count}
                          </td>
                        </tr>
                        <tr>
                          <td className="px-3 py-2">目标环节未知数</td>
                          <td className="px-3 py-2">{cmp.before.unknown_count}</td>
                          <td className="px-3 py-2">{cmp.after.unknown_count}</td>
                          <td className="px-3 py-2">
                            {cmp.delta.unknown_count >= 0 ? '+' : ''}
                            {cmp.delta.unknown_count}
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>

                  {/* 来源分布并列对比 */}
                  <div className="overflow-x-auto rounded-lg border border-line">
                    <div className="border-b border-line bg-surface-subtle px-3 py-2 text-xs text-ink-muted">
                      构成偏移（TVD）：来源 <strong>{cmp.composition_shift.source_tvd.toFixed(2)}</strong> · 类别{' '}
                      <strong>{cmp.composition_shift.category_tvd.toFixed(2)}</strong> · 阶段{' '}
                      <strong>{cmp.composition_shift.stage_tvd.toFixed(2)}</strong>
                    </div>
                    <table className="w-full text-left text-xs">
                      <thead className="bg-surface-subtle text-ink-muted">
                        <tr>
                          <th className="px-3 py-2">来源</th>
                          <th className="px-3 py-2">基线批数量（占比）</th>
                          <th className="px-3 py-2">复测批数量（占比）</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-line text-ink">
                        {cmpSources.length === 0 ? (
                          <tr>
                            <td colSpan={3} className="px-3 py-3 text-center text-ink-muted">
                              两批均无来源记录（空批次不输出百分比）
                            </td>
                          </tr>
                        ) : (
                          cmpSources.map((src) => {
                            const bInfo = cmp.before.source_breakdown?.[src];
                            const aInfo = cmp.after.source_breakdown?.[src];
                            return (
                              <tr key={src}>
                                <td className="px-3 py-2 font-mono">{src}</td>
                                <td className="px-3 py-2">
                                  {bInfo ? `${bInfo.count}（${bInfo.share_display}）` : '0（0.0%）'}
                                </td>
                                <td className="px-3 py-2">
                                  {aInfo ? `${aInfo.count}（${aInfo.share_display}）` : '0（0.0%）'}
                                </td>
                              </tr>
                            );
                          })
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
