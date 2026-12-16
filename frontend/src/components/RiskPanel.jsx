import { useEffect, useMemo, useRef } from 'react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { Loader2, ShieldCheck, SlidersHorizontal, Target, TrendingUp } from 'lucide-react'
import {
  cn,
  compactINR,
  formatNumber,
  formatPct,
  formatKL,
} from '../lib/api'

function RiskTooltip({ active, payload, label }) {
  if (!active || !payload?.length) return null
  return (
    <div className="rounded-xl border border-white/10 bg-slate-950/95 px-3 py-2 shadow-2xl backdrop-blur">
      <p className="mb-1 font-mono text-[9px] font-bold uppercase tracking-[0.12em] text-slate-400">
        Fraud risk {label}
      </p>
      {payload.map((entry) => (
        <div key={entry.dataKey} className="flex items-center justify-between gap-5 py-0.5">
          <span className="flex items-center gap-1.5 text-[10px] capitalize text-slate-400">
            <span className="h-1.5 w-1.5 rounded-full" style={{ background: entry.fill }} />
            {entry.dataKey}
          </span>
          <span className="font-mono text-[10px] font-semibold text-slate-200">{entry.value}</span>
        </div>
      ))}
      <p className="mt-1 border-t border-white/5 pt-1 text-[9px] text-slate-500">
        live transaction window
      </p>
    </div>
  )
}

function LegendDot({ color, label }) {
  return (
    <span className="flex items-center gap-1.5 text-[9px] uppercase tracking-[0.1em] text-slate-500">
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: color }} />
      {label}
    </span>
  )
}

export default function RiskPanel({
  transactions,
  holdProb,
  blockProb,
  policyProjection,
  onHoldChange,
  onCommit,
  saving,
  metrics,
}) {
  const bins = useMemo(() => {
    const rows = Array.from({ length: 10 }, (_, index) => ({
      label: `${index * 10}–${(index + 1) * 10}%`,
      settled: 0,
      held: 0,
      blocked: 0,
    }))
    for (const tx of transactions) {
      const probability = Number(tx.fraud_prob) || 0
      const index = Math.min(9, Math.max(0, Math.floor(probability * 10)))
      if (tx.status === 'SETTLED') rows[index].settled += 1
      else if (tx.status === 'HELD') rows[index].held += 1
      else if (tx.status === 'BLOCKED') rows[index].blocked += 1
    }
    return rows
  }, [transactions])

  const projection = policyProjection || {}
  const hold = Number.isFinite(Number(holdProb)) ? Number(holdProb) : 0.45
  const block = Number.isFinite(Number(blockProb)) ? Number(blockProb) : 0.8
  const holdRef = useRef(hold)
  const offline = metrics?.offline?.metrics || {}
  const benchmark = metrics?.offline?.benchmark || {}

  useEffect(() => {
    holdRef.current = hold
  }, [hold])

  const handleChange = (value) => {
    holdRef.current = value
    onHoldChange(value)
  }

  const commit = () => onCommit(holdRef.current)

  return (
    <aside className="flex h-full flex-col rounded-2xl border border-white/5 bg-slate-900/55 p-4 shadow-card">
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <SlidersHorizontal size={15} className="text-cyan-300" />
            <h2 className="text-[13px] font-bold uppercase tracking-[0.13em] text-slate-200">
              Risk Policy Console
            </h2>
          </div>
          <p className="mt-1 text-[10px] text-slate-500">
            calibrated ONNX probability · expected-loss routing
          </p>
        </div>
        <span className="rounded-md border border-cyan-400/15 bg-cyan-400/[0.06] px-1.5 py-0.5 font-mono text-[8px] font-bold tracking-[0.12em] text-cyan-300">
          LIVE
        </span>
      </div>

      <div className="mt-3.5 flex items-center justify-between">
        <span className="text-[10px] font-semibold uppercase tracking-[0.14em] text-slate-500">
          Risk distribution
        </span>
        <div className="flex items-center gap-2">
          <LegendDot color="#22d3ee" label="settled" />
          <LegendDot color="#fbbf24" label="held" />
          <LegendDot color="#fb7185" label="blocked" />
        </div>
      </div>

      <div className="mt-1.5 h-[178px] w-full">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={bins} margin={{ top: 8, right: 0, left: -18, bottom: 0 }} barCategoryGap={5}>
            <CartesianGrid stroke="rgba(148, 163, 184, 0.08)" strokeDasharray="3 3" vertical={false} />
            <XAxis
              dataKey="label"
              tick={{ fill: '#64748b', fontSize: 8, fontFamily: 'ui-monospace, monospace' }}
              axisLine={false}
              tickLine={false}
              interval={0}
            />
            <YAxis
              tick={{ fill: '#475569', fontSize: 8 }}
              axisLine={false}
              tickLine={false}
              allowDecimals={false}
              width={28}
            />
            <Tooltip content={<RiskTooltip />} cursor={{ fill: 'rgba(148, 163, 184, 0.05)' }} />
            <Bar dataKey="settled" stackId="risk" fill="#22d3ee" radius={[2, 2, 0, 0]} />
            <Bar dataKey="held" stackId="risk" fill="#fbbf24" radius={[2, 2, 0, 0]} />
            <Bar dataKey="blocked" stackId="risk" fill="#fb7185" radius={[2, 2, 0, 0]} />
          </BarChart>
        </ResponsiveContainer>
      </div>

      <div className="mt-3 rounded-xl border border-white/5 bg-slate-950/50 p-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Target size={13} className="text-cyan-300" />
            <span className="text-[10px] font-semibold uppercase tracking-[0.13em] text-slate-400">
              Hold threshold
            </span>
          </div>
          <span className="font-mono text-sm font-bold text-cyan-300">{hold.toFixed(2)}</span>
        </div>
        <input
          type="range"
          min="0.10"
          max="0.90"
          step="0.01"
          value={hold}
          aria-label="Hold threshold"
          onChange={(event) => handleChange(Number(event.target.value))}
          onPointerUp={commit}
          onTouchEnd={commit}
          onKeyUp={(event) => {
            if (['ArrowLeft', 'ArrowRight', 'Home', 'End', 'PageUp', 'PageDown'].includes(event.key)) {
              commit()
            }
          }}
          className="mt-3 w-full cursor-pointer"
        />
        <div className="mt-1.5 flex justify-between font-mono text-[8px] uppercase tracking-[0.1em] text-slate-600">
          <span>0.10 · permissive</span>
          <span>strict · 0.90</span>
        </div>
        <div className="mt-2.5 grid grid-cols-2 gap-2">
          <div className="rounded-lg border border-amber-400/15 bg-amber-400/[0.06] px-2 py-1.5">
            <p className="font-mono text-[8px] uppercase tracking-[0.12em] text-amber-300/70">
              hold ≥
            </p>
            <p className="font-mono text-[12px] font-bold text-amber-200">{hold.toFixed(2)}</p>
          </div>
          <div className="rounded-lg border border-rose-400/15 bg-rose-400/[0.06] px-2 py-1.5">
            <p className="font-mono text-[8px] uppercase tracking-[0.12em] text-rose-300/70">
              block ≥ / EL ≥
            </p>
            <p className="font-mono text-[12px] font-bold text-rose-200">
              {block.toFixed(2)} / ₹20K
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={commit}
          disabled={saving}
          className="mt-2.5 flex w-full items-center justify-center gap-2 rounded-lg border border-cyan-400/20 bg-cyan-400/10 py-1.5 text-[10px] font-bold uppercase tracking-[0.13em] text-cyan-200 transition hover:border-cyan-300/40 hover:bg-cyan-400/15 disabled:cursor-wait disabled:opacity-60"
        >
          {saving ? <Loader2 size={12} className="animate-spin" /> : <ShieldCheck size={12} />}
          {saving ? 'Applying policy' : 'Apply live policy'}
        </button>
      </div>

      <div className="mt-3 rounded-xl border border-white/5 bg-slate-950/45 p-3">
        <div className="flex items-center gap-2">
          <TrendingUp size={12} className="text-emerald-300" />
          <span className="text-[10px] font-semibold uppercase tracking-[0.13em] text-slate-500">
            Portfolio projection
          </span>
          <span className="ml-auto font-mono text-[8px] text-slate-600">
            n={formatNumber(projection.sample_size || 0)}
          </span>
        </div>
        <div className="mt-2.5 grid grid-cols-3 gap-2">
          <div>
            <p className="font-mono text-[8px] uppercase tracking-[0.08em] text-slate-600">flags</p>
            <p className="mt-0.5 text-[13px] font-semibold text-slate-200">
              {formatNumber(projection.projected_flagged || 0)}
            </p>
          </div>
          <div>
            <p className="font-mono text-[8px] uppercase tracking-[0.08em] text-slate-600">friction</p>
            <p className="mt-0.5 text-[13px] font-semibold text-amber-200">
              {compactINR(projection.projected_friction_inr || 0)}
            </p>
          </div>
          <div>
            <p className="font-mono text-[8px] uppercase tracking-[0.08em] text-slate-600">EL saved</p>
            <p className="mt-0.5 text-[13px] font-semibold text-emerald-200">
              {compactINR(projection.projected_expected_loss_prevented_inr || 0)}
            </p>
          </div>
        </div>
      </div>

      <div className="mt-auto grid grid-cols-2 gap-x-3 gap-y-1 border-t border-white/5 pt-2.5 text-[9px]">
        <div className="flex justify-between">
          <span className="text-slate-600">PR-AUC</span>
          <span className="font-mono text-slate-300">{offline.pr_auc ? formatPct(offline.pr_auc, 2) : '—'}</span>
        </div>
        <div className="flex justify-between">
          <span className="text-slate-600">ROC-AUC</span>
          <span className="font-mono text-slate-300">{offline.roc_auc ? formatPct(offline.roc_auc, 2) : '—'}</span>
        </div>
        <div className="flex justify-between">
          <span className="text-slate-600">Brier cal.</span>
          <span className="font-mono text-slate-300">{offline.brier_calibrated?.toFixed(5) ?? '—'}</span>
        </div>
        <div className="flex justify-between">
          <span className="text-slate-600">Benford KL</span>
          <span className="font-mono text-slate-300">{formatKL(metrics?.benford_kl)}</span>
        </div>
        <div className="col-span-2 mt-1 flex items-center justify-between border-t border-white/5 pt-1.5">
          <span className="text-slate-600">ONNX p95 / speedup</span>
          <span className={cn('font-mono', (benchmark.onnx_p95_ms || 0) < 2 ? 'text-emerald-300' : 'text-amber-300')}>
            {benchmark.onnx_p95_ms?.toFixed(3) ?? '—'} ms / {benchmark.speedup_p95?.toFixed(1) ?? '—'}x
          </span>
        </div>
      </div>
    </aside>
  )
}
