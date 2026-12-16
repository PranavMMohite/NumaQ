import { useEffect, useRef, useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  BookOpen,
  CheckCircle2,
  Clock,
  Cpu,
  Fingerprint,
  MapPin,
  ShieldAlert,
  Smartphone,
  X,
} from 'lucide-react'
import {
  api,
  cn,
  compactINR,
  formatINR,
  formatIST,
  formatMs,
  formatNumber,
  formatPct,
  formatSigned,
  shortId,
  statusMeta,
} from '../lib/api'

function Stat({ label, value, detail, tone = 'default' }) {
  return (
    <div className="rounded-xl border border-white/5 bg-slate-950/45 p-3">
      <p className="text-[8px] font-semibold uppercase tracking-[0.14em] text-slate-600">{label}</p>
      <p
        className={cn(
          'mt-1 font-mono text-[15px] font-semibold tracking-tight',
          tone === 'danger' ? 'text-rose-200' : tone === 'warn' ? 'text-amber-200' : 'text-slate-200',
        )}
      >
        {value}
      </p>
      {detail ? <p className="mt-0.5 text-[9px] leading-snug text-slate-600">{detail}</p> : null}
    </div>
  )
}

function ReasonBars({ reasons }) {
  const maxImpact = Math.max(...reasons.map((reason) => Math.abs(Number(reason.shap_impact) || 0)), 1e-9)
  return (
    <div className="space-y-3.5">
      {reasons.map((reason) => {
        const impact = Number(reason.shap_impact) || 0
        const positive = impact >= 0
        const width = Math.max(3, (Math.abs(impact) / maxImpact) * 100)
        return (
          <div key={`${reason.feature}-${reason.label}`}>
            <div className="flex items-center justify-between gap-3">
              <span className="text-[11px] font-medium text-slate-300">{reason.label}</span>
              <span
                className={cn(
                  'shrink-0 rounded-md border px-1.5 py-0.5 font-mono text-[9px] font-bold',
                  positive
                    ? 'border-rose-400/20 bg-rose-400/10 text-rose-300'
                    : 'border-emerald-400/20 bg-emerald-400/10 text-emerald-300',
                )}
              >
                {formatSigned(impact, 3)}
              </span>
            </div>
            <div className="mt-1.5 h-2 overflow-hidden rounded-full bg-slate-800/80">
              <div
                className={cn(
                  'h-full rounded-full bg-gradient-to-r',
                  positive ? 'from-rose-500 to-rose-400' : 'from-emerald-500 to-emerald-400',
                )}
                style={{ width: `${width}%` }}
              />
            </div>
            <div className="mt-1 flex items-center justify-between gap-3 font-mono text-[8px] text-slate-600">
              <span className="truncate">
                {reason.feature} = {formatNumber(reason.value, 3)}
              </span>
              <span className="shrink-0 uppercase tracking-[0.08em]">
                {reason.direction === 'increases_risk' ? 'raises risk' : 'lowers risk'}
              </span>
            </div>
          </div>
        )
      })}
    </div>
  )
}

function LedgerRows({ entries }) {
  if (entries.length === 0) {
    return (
      <div className="flex items-start gap-2.5 rounded-xl border border-white/5 bg-slate-950/45 p-3.5">
        <AlertTriangle size={15} className="mt-0.5 shrink-0 text-amber-300/80" />
        <p className="text-[10px] leading-relaxed text-slate-500">
          No funds moved. A HELD or BLOCKED payment is parked for risk review; the atomic DEBIT/CREDIT
          pair is only written when a payment settles.
        </p>
      </div>
    )
  }

  const debit = entries
    .filter((entry) => entry.entry_type === 'DEBIT')
    .reduce((sum, entry) => sum + Number(entry.amount_inr || 0), 0)
  const credit = entries
    .filter((entry) => entry.entry_type === 'CREDIT')
    .reduce((sum, entry) => sum + Number(entry.amount_inr || 0), 0)
  const balanced = Math.abs(debit - credit) < 0.005

  return (
    <div className="overflow-hidden rounded-xl border border-white/5">
      <div className="grid grid-cols-[58px_minmax(0,1fr)_auto] gap-2 bg-slate-950/75 px-3 py-1.5 font-mono text-[8px] font-bold uppercase tracking-[0.12em] text-slate-600">
        <span>Side</span>
        <span>Account / journal</span>
        <span className="text-right">Amount</span>
      </div>
      {entries.map((entry) => {
        const isDebit = entry.entry_type === 'DEBIT'
        return (
          <div
            key={entry.entry_id}
            className="grid grid-cols-[58px_minmax(0,1fr)_auto] items-center gap-2 border-t border-white/5 px-3 py-2"
          >
            <span
              className={cn(
                'w-fit rounded border px-1.5 py-0.5 font-mono text-[8px] font-bold',
                isDebit
                  ? 'border-sky-400/20 bg-sky-400/10 text-sky-300'
                  : 'border-emerald-400/20 bg-emerald-400/10 text-emerald-300',
              )}
            >
              {entry.entry_type}
            </span>
            <div className="min-w-0">
              <p className="truncate font-mono text-[9px] text-slate-300">{entry.account_vpa}</p>
              <p className="truncate font-mono text-[8px] text-slate-600">{entry.entry_id}</p>
            </div>
            <p className={cn('font-mono text-[10px] font-semibold', isDebit ? 'text-sky-200' : 'text-emerald-200')}>
              {isDebit ? '−' : '+'}
              {formatINR(entry.amount_inr)}
            </p>
          </div>
        )
      })}
      <div className="flex items-center justify-between gap-2 border-t border-white/5 bg-slate-950/40 px-3 py-2">
        <span className="font-mono text-[8px] uppercase tracking-[0.1em] text-slate-600">
          Σ debit {formatINR(debit)} = Σ credit {formatINR(credit)}
        </span>
        <span
          className={cn(
            'flex items-center gap-1 font-mono text-[8px] font-bold',
            balanced ? 'text-emerald-300' : 'text-rose-300',
          )}
        >
          {balanced ? <CheckCircle2 size={10} /> : <AlertTriangle size={10} />}
          {balanced ? 'BALANCED' : 'DRIFT'}
        </span>
      </div>
    </div>
  )
}

export default function TransactionDrawer({ transaction, onClose, holdProb, blockProb }) {
  const [detail, setDetail] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const selectedId = transaction?.tx_id
  const closeRef = useRef(onClose)
  closeRef.current = onClose

  useEffect(() => {
    if (!selectedId) {
      setDetail(null)
      return undefined
    }
    let active = true
    setLoading(true)
    setError(null)
    setDetail(null)
    api(`/api/v1/transactions/${selectedId}`)
      .then((payload) => {
        if (active) setDetail(payload.transaction)
      })
      .catch((err) => {
        if (active) setError(err.message)
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [selectedId])

  useEffect(() => {
    if (!transaction) return undefined
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const onKeyDown = (event) => {
      if (event.key === 'Escape') closeRef.current()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      document.body.style.overflow = previousOverflow
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [transaction])

  if (!transaction) return null

  const current = detail || transaction
  const meta = statusMeta(current.status)
  const probability = Number(current.fraud_prob) || 0
  const reasons = current.top_reasons || []
  const ledgerEntries = current.ledger_entries || []
  const isFlagged = current.status === 'HELD' || current.status === 'BLOCKED'
  const explainer = reasons[0]?.explainer
  const expectedLossThreshold = 20000
  const decisionBasis =
    current.status === 'BLOCKED'
      ? `probability ${formatPct(probability)} ≥ block threshold ${Number(blockProb).toFixed(2)} or expected loss ${compactINR(current.expected_loss_inr)} ≥ ₹20K`
      : current.status === 'HELD'
        ? `probability ${formatPct(probability)} ≥ hold threshold ${Number(holdProb).toFixed(2)}, below block policy`
        : `probability ${formatPct(probability)} below hold threshold ${Number(holdProb).toFixed(2)}`

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-950/70 backdrop-blur-sm animate-fade-in"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <aside className="h-full w-full max-w-[560px] overflow-y-auto border-l border-white/10 bg-[#050b18] shadow-2xl animate-slide-in">
        <div className="sticky top-0 z-10 flex items-center gap-3 border-b border-white/5 bg-[#050b18]/95 px-5 py-3.5 backdrop-blur">
          <div className={cn('grid h-8 w-8 place-items-center rounded-lg border', meta.badge)}>
            <ShieldAlert size={15} />
          </div>
          <div className="min-w-0 flex-1">
            <p className="text-[10px] font-bold uppercase tracking-[0.15em] text-slate-400">
              Transaction dossier
            </p>
            <p className="truncate font-mono text-[9px] text-slate-600">{current.tx_id}</p>
          </div>
          <span
            className={cn(
              'inline-flex items-center gap-1.5 rounded-md border px-2 py-1 font-mono text-[8px] font-bold tracking-[0.1em]',
              meta.badge,
            )}
          >
            <span className={cn('h-1 w-1 rounded-full', meta.dot)} />
            {meta.label}
          </span>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close transaction details"
            className="grid h-8 w-8 place-items-center rounded-lg border border-white/5 bg-white/[0.025] text-slate-500 transition hover:bg-white/[0.06] hover:text-slate-200"
          >
            <X size={15} />
          </button>
        </div>

        <div className="space-y-4 p-5">
          {loading ? (
            <div className="flex items-center gap-2 rounded-lg border border-cyan-400/10 bg-cyan-400/[0.04] px-3 py-2 font-mono text-[9px] text-cyan-200/70">
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-cyan-300" />
              hydrating journal rows and attribution…
            </div>
          ) : null}
          {error ? (
            <div className="rounded-lg border border-amber-400/15 bg-amber-400/[0.05] px-3 py-2 text-[10px] text-amber-200/80">
              Detail refresh failed ({error}); showing the event-bus snapshot.
            </div>
          ) : null}

          <div className="rounded-2xl border border-white/5 bg-gradient-to-br from-slate-900/80 to-slate-950/40 p-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <p className="text-[9px] font-semibold uppercase tracking-[0.16em] text-slate-600">
                  Payment amount
                </p>
                <p className="mt-1 text-[32px] font-bold leading-none tracking-[-0.045em] text-white">
                  {formatINR(current.amount_inr)}
                </p>
              </div>
              <div className="text-right">
                <p className="font-mono text-[8px] uppercase tracking-[0.12em] text-slate-600">
                  expected loss
                </p>
                <p className="mt-1 font-mono text-[13px] font-semibold text-rose-200">
                  {formatINR(current.expected_loss_inr)}
                </p>
              </div>
            </div>

            <div className="mt-4 grid grid-cols-[1fr_auto_1fr] items-center gap-2 rounded-xl border border-white/5 bg-slate-950/45 p-2.5">
              <div className="min-w-0">
                <p className="font-mono text-[7px] uppercase tracking-[0.12em] text-slate-600">sender</p>
                <p className="mt-0.5 truncate font-mono text-[9px] text-slate-300">{current.sender_vpa}</p>
              </div>
              <span className="grid h-6 w-6 place-items-center rounded-full border border-cyan-400/15 bg-cyan-400/[0.06]">
                <ArrowRight size={11} className="text-cyan-300" />
              </span>
              <div className="min-w-0 text-right">
                <p className="font-mono text-[7px] uppercase tracking-[0.12em] text-slate-600">receiver</p>
                <p className="mt-0.5 truncate font-mono text-[9px] text-slate-300">{current.receiver_vpa}</p>
              </div>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div className="col-span-2 rounded-xl border border-white/5 bg-slate-950/45 p-3">
              <div className="flex items-center justify-between">
                <p className="text-[8px] font-semibold uppercase tracking-[0.14em] text-slate-600">
                  Calibrated fraud risk
                </p>
                <span className={cn('font-mono text-[16px] font-bold', meta.text)}>
                  {formatPct(probability, 2)}
                </span>
              </div>
              <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-slate-800">
                <div
                  className={cn('h-full rounded-full bg-gradient-to-r', current.status === 'SETTLED' ? 'from-emerald-500 to-cyan-400' : current.status === 'HELD' ? 'from-amber-500 to-amber-300' : 'from-rose-500 to-rose-300')}
                  style={{ width: `${Math.min(100, Math.max(1, probability * 100))}%` }}
                />
              </div>
              <p className="mt-2 text-[9px] leading-snug text-slate-600">
                {decisionBasis} · policy block-EL ₹{formatNumber(expectedLossThreshold)}
              </p>
            </div>
            <Stat
              label="Expected loss"
              value={formatINR(current.expected_loss_inr)}
              detail={`prob × amount`}
              tone="danger"
            />
            <Stat
              label="EWMA amount Z-score"
              value={Number(current.zscore).toFixed(2)}
              detail="online α=0.25 baseline"
              tone={Math.abs(Number(current.zscore)) > 3 ? 'warn' : 'default'}
            />
            <Stat
              label="ONNX inference"
              value={formatMs(current.inference_ms)}
              detail="CPU · single row"
            />
            <Stat
              label="New device"
              value={current.is_new_device ? 'YES' : 'NO'}
              detail="device novelty signal"
              tone={current.is_new_device ? 'warn' : 'default'}
            />
          </div>

          <div className="rounded-2xl border border-white/5 bg-slate-900/40 p-4">
            <div className="flex items-center gap-2">
              <Cpu size={14} className="text-cyan-300" />
              <h3 className="text-[10px] font-bold uppercase tracking-[0.14em] text-slate-300">
                SHAP reason codes
              </h3>
              {explainer ? (
                <span className="ml-auto rounded border border-cyan-400/15 bg-cyan-400/[0.05] px-1.5 py-0.5 font-mono text-[8px] text-cyan-300/70">
                  {explainer}
                </span>
              ) : null}
            </div>
            <div className="mt-3">
              {reasons.length > 0 ? (
                <ReasonBars reasons={reasons} />
              ) : isFlagged ? (
                <p className="rounded-lg border border-white/5 bg-slate-950/45 p-3 text-[10px] leading-relaxed text-slate-500">
                  Flagged by the risk policy. Attribution is warming lazily on the next flagged event.
                </p>
              ) : (
                <div className="rounded-lg border border-white/5 bg-slate-950/45 p-3">
                  <p className="text-[10px] leading-relaxed text-slate-500">
                    This payment settled below policy thresholds. TreeSHAP is intentionally not
                    materialised for low-risk events, keeping the hot path at ONNX latency.
                  </p>
                </div>
              )}
            </div>
            {reasons.length > 0 ? (
              <p className="mt-3 border-t border-white/5 pt-2 text-[8px] leading-relaxed text-slate-600">
                Bars show signed Path-Dependent TreeSHAP contributions in log-odds. Positive values push
                the calibrated probability upward; negative values pull it down.
              </p>
            ) : null}
          </div>

          <div className="rounded-2xl border border-white/5 bg-slate-900/40 p-4">
            <div className="flex items-center gap-2">
              <BookOpen size={14} className="text-emerald-300" />
              <h3 className="text-[10px] font-bold uppercase tracking-[0.14em] text-slate-300">
                Double-entry journal
              </h3>
              <span className="ml-auto font-mono text-[8px] text-slate-600">
                {ledgerEntries.length} row{ledgerEntries.length === 1 ? '' : 's'}
              </span>
            </div>
            <div className="mt-3">
              <LedgerRows entries={ledgerEntries} />
            </div>
          </div>

          <div className="rounded-2xl border border-white/5 bg-slate-900/40 p-4">
            <div className="flex items-center gap-2">
              <Fingerprint size={14} className="text-violet-300" />
              <h3 className="text-[10px] font-bold uppercase tracking-[0.14em] text-slate-300">
                Event metadata
              </h3>
            </div>
            <div className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2.5 text-[9px]">
              <div className="flex items-start gap-2">
                <MapPin size={11} className="mt-0.5 text-slate-600" />
                <div>
                  <p className="text-slate-600">City code</p>
                  <p className="mt-0.5 font-mono text-slate-300">{current.city_code}</p>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <Smartphone size={11} className="mt-0.5 text-slate-600" />
                <div className="min-w-0">
                  <p className="text-slate-600">Device</p>
                  <p className="mt-0.5 truncate font-mono text-slate-300">{current.device_id || 'not persisted'}</p>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <Clock size={11} className="mt-0.5 text-slate-600" />
                <div>
                  <p className="text-slate-600">Created (IST)</p>
                  <p className="mt-0.5 font-mono text-slate-300">{formatIST(current.created_at, true)}</p>
                </div>
              </div>
              <div className="flex items-start gap-2">
                <ShieldAlert size={11} className="mt-0.5 text-slate-600" />
                <div>
                  <p className="text-slate-600">Idempotency key</p>
                  <p className="mt-0.5 truncate font-mono text-slate-300" title={current.idempotency_key}>
                    {shortId(current.idempotency_key, 16, 8)}
                  </p>
                </div>
              </div>
            </div>
            <p className="mt-3 break-all border-t border-white/5 pt-2 font-mono text-[8px] text-slate-700">
              {current.tx_id}
            </p>
          </div>
        </div>
      </aside>
    </div>
  )
}
