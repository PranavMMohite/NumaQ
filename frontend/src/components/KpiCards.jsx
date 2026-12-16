import {
  CircleCheck,
  CopyX,
  Gauge,
  IndianRupee,
  Scale,
  ShieldAlert,
} from 'lucide-react'
import {
  cn,
  compactINR,
  formatINR,
  formatKL,
  formatMs,
  formatNumber,
} from '../lib/api'

const TONES = {
  cyan: {
    icon: 'border-cyan-400/20 bg-cyan-400/10 text-cyan-300',
    line: 'from-cyan-400/80',
    value: 'text-white',
  },
  rose: {
    icon: 'border-rose-400/20 bg-rose-400/10 text-rose-300',
    line: 'from-rose-400/80',
    value: 'text-rose-100',
  },
  amber: {
    icon: 'border-amber-400/20 bg-amber-400/10 text-amber-300',
    line: 'from-amber-400/80',
    value: 'text-amber-100',
  },
  emerald: {
    icon: 'border-emerald-400/20 bg-emerald-400/10 text-emerald-300',
    line: 'from-emerald-400/80',
    value: 'text-emerald-100',
  },
  violet: {
    icon: 'border-violet-400/20 bg-violet-400/10 text-violet-300',
    line: 'from-violet-400/80',
    value: 'text-violet-100',
  },
}

function KpiCard({ title, value, subtitle, footnote, icon: Icon, tone = 'cyan', pulse = false }) {
  const palette = TONES[tone] || TONES.cyan
  return (
    <article className="card-sheen group relative overflow-hidden rounded-2xl border border-white/5 bg-slate-900/55 p-4 shadow-card transition-colors hover:border-white/10">
      <div className={cn('absolute inset-x-0 top-0 h-px bg-gradient-to-r to-transparent', palette.line)} />
      <div className="flex items-start justify-between gap-3">
        <div className={cn('grid h-9 w-9 place-items-center rounded-xl border', palette.icon)}>
          <Icon size={17} />
        </div>
        {pulse ? (
          <span className="flex items-center gap-1.5 rounded-md border border-emerald-400/15 bg-emerald-400/[0.07] px-1.5 py-0.5 font-mono text-[8px] font-bold tracking-[0.12em] text-emerald-300">
            <span className="relative flex h-1.5 w-1.5">
              <span className="absolute inline-flex h-full w-full animate-pulse-ring rounded-full bg-emerald-400" />
              <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-emerald-400" />
            </span>
            LIVE
          </span>
        ) : (
          <span className="font-mono text-[8px] uppercase tracking-[0.14em] text-slate-600">
            numaq
          </span>
        )}
      </div>
      <p className="mt-3 text-[10px] font-semibold uppercase tracking-[0.16em] text-slate-500">
        {title}
      </p>
      <p className={cn('mt-1.5 truncate text-[22px] font-bold tracking-[-0.03em]', palette.value)}>
        {value}
      </p>
      <p className="mt-1.5 truncate text-[11px] text-slate-400">{subtitle}</p>
      <div className="mt-2.5 flex items-center justify-between gap-2 border-t border-white/5 pt-2">
        <span className="truncate font-mono text-[9px] tracking-wide text-slate-600">
          {footnote}
        </span>
        <span className={cn('h-1 w-1 shrink-0 rounded-full', tone === 'emerald' ? 'bg-emerald-400' : tone === 'rose' ? 'bg-rose-400' : tone === 'amber' ? 'bg-amber-400' : tone === 'violet' ? 'bg-violet-400' : 'bg-cyan-400')} />
      </div>
    </article>
  )
}

export default function KpiCards({ metrics }) {
  const m = metrics || {}
  const counts = m.status_counts || {}
  const ledger = m.ledger || {}
  const balanced = Boolean(ledger.balanced)
  const flagged = (counts.HELD || 0) + (counts.BLOCKED || 0)
  const latency = m.live_onnx_p95_ms
  const benford = m.benford_kl

  return (
    <section className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 xl:grid-cols-5">
      <KpiCard
        title="Settled Volume"
        value={compactINR(m.settled_volume_inr)}
        subtitle={`${formatNumber(counts.SETTLED || 0)} settled UPI transfers`}
        footnote={`total ${formatINR(m.settled_volume_inr)}`}
        icon={IndianRupee}
        tone="cyan"
      />
      <KpiCard
        title="Fraud Prevented"
        value={compactINR(m.fraud_prevented_inr)}
        subtitle={`${formatNumber(flagged)} held / blocked payments`}
        footnote={`exp. loss ${compactINR(m.expected_loss_prevented_inr)}`}
        icon={ShieldAlert}
        tone="rose"
      />
      <KpiCard
        title="Duplicates Blocked"
        value={formatNumber(m.duplicates_blocked || 0)}
        subtitle="Idempotency-Key replay guard"
        footnote="Redis SET NX EX → DB UNIQUE"
        icon={CopyX}
        tone="amber"
      />
      <KpiCard
        title="Double-Entry Integrity"
        value={balanced ? 'BALANCED' : ledger.debit_total != null ? 'DRIFT' : 'SYNCING'}
        subtitle={`Dr ${formatINR(ledger.debit_total)} = Cr ${formatINR(ledger.credit_total)}`}
        footnote={`${formatNumber(ledger.entry_count || 0)} journal entries · Δ ${formatINR(ledger.difference || 0)}`}
        icon={balanced ? CircleCheck : Scale}
        tone={balanced ? 'emerald' : 'rose'}
      />
      <KpiCard
        title="Live ONNX & Benford Drift"
        value={formatMs(latency)}
        subtitle={`Benford KL ${formatKL(benford)} · n=${formatNumber(m.benford_sample_size || 0)}`}
        footnote={`p50 ${formatMs(m.live_onnx_p50_ms)} · target p95 < 2 ms`}
        icon={Gauge}
        tone="violet"
        pulse
      />
    </section>
  )
}
