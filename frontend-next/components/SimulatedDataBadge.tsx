'use client';

/**
 * 模拟数据角标（Simulated Data Badge）。
 *
 * 契约：后端扩展端点（见 docs/EXPANSION_AUDIT_REPORT.md）在响应体顶层返回
 * `data_quality: { quality: "simulated", note: "..." }` 时，前端所有消费该
 * 数据的面板/模态框必须渲染此角标，与 seed 项目的「种子数据」标记同一原则：
 * **用户可分辨真实计算与占位演示**。
 *
 * 用法：
 *   <SimulatedDataBadge dataQuality={res.data_quality} />
 * 或在无响应元数据、但已知该面板数据为演示时直接传 note：
 *   <SimulatedDataBadge note="本地演示数据" />
 */

export interface DataQualityMeta {
  quality?: string;
  note?: string;
}

export function isSimulated(dq?: DataQualityMeta | null): boolean {
  return dq?.quality === 'simulated';
}

export function isRealData(dq?: DataQualityMeta | null): boolean {
  return dq?.quality === 'real';
}

export function SimulatedDataBadge({
  dataQuality,
  note,
  className = '',
}: {
  dataQuality?: DataQualityMeta | null;
  note?: string;
  className?: string;
}) {
  if (isRealData(dataQuality)) return null;
  if (!isSimulated(dataQuality) && !note) return null;

  const tip = note || dataQuality?.note || '本数据为演示/启发式生成，非实时数据。';

  return (
    <span
      title={tip}
      className={`inline-flex items-center gap-1 rounded-full border border-amber-600/35 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-800 dark:border-amber-400/40 dark:bg-amber-500/15 dark:text-amber-300 ${className}`}
    >
      <span aria-hidden>⚠️</span>
      <span>模拟数据</span>
    </span>
  );
}

export function RealDataBadge({
  dataQuality,
  label = '真实数据',
  note,
  className = '',
}: {
  dataQuality?: DataQualityMeta | null;
  label?: string;
  note?: string;
  className?: string;
}) {
  if (!isRealData(dataQuality)) return null;

  const tip = note || dataQuality?.note || '来自真实库内数据或实时链上/行情接口查询。';

  return (
    <span
      title={tip}
      className={`inline-flex items-center gap-1 rounded-full border border-emerald-600/35 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-800 dark:border-emerald-400/40 dark:bg-emerald-500/15 dark:text-emerald-300 ${className}`}
    >
      <span aria-hidden>✓</span>
      <span>{label}</span>
    </span>
  );
}
