import {
  Activity,
  AlertTriangle,
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  CheckCircle2,
  Database,
  Inbox,
  Loader2,
  Trash2,
} from 'lucide-react'
import {
  cn,
  compactINR,
  formatINR,
  formatIST,
  formatNumber,
  formatPct,
  shortId,
  statusMeta,
} from '../lib/api'

const TABS = [
  { key: 'feed', label: 'Live Feed', icon: Activity },
  { key: 'ledger', label: 'Ledger', icon: BookOpen },
  { key: 'dlq', label: 'DLQ', icon: Inbox },
]

function EmptyState({ icon: Icon, title, detail }) {
  return (
    <div className="flex min-h-[420px] flex-col items-center justify-center px-6 text-center">
      <div className="grid h-12 w-12 place-items-center rounded-2xl border border-white/5 bg-slate-950/60 text-slate-600">
        <Icon size={22} />
      </div>
      <p className="mt-3 text-[13px] font-semibold text-slate-400">{title}</p>
      <p className="mt-1 max-w-xs text-[11px] leading-relaxed text-slate-600">{detail}</p>
    </div>
  )
}

function StatusBadge({ status }) {
  const meta = statusMeta(status)
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 rounded-md border px-1.5 py-0.5 font-mono text-[8px] font-bold tracking-[0.1em]',
        meta.badge,
      )}
    >
      <span className={cn('h-1 w-1 rounded-full', meta.dot)} />
      {meta.label}
    </span>
  )
}

function FeedRow({ tx, onSelect }) {
  const meta = statusMeta(tx.status)
  const probability = Number(tx.fraud_prob) || 0
  const topReason = tx.top_reasons?.[0]

  return (
    <button
      type="button"
      onClick={() => onSelect(tx)}
      className="group grid w-full grid-cols-[48px_minmax(0,1fr)_auto] gap-3 border-b border-white/[0.035] px-4 py-2.5 text-left transition hover:bg-white/[0.025]"
    >
      <div className="pt-0.5">
        <p className="font-mono text-[9px] leading-tight text-slate-500">{formatIST(tx.created_at)}</p>
        <p className="mt-1 font-mono text-[8px] uppercase tracking-[0.08em] text-slate-700">
          {tx.city_code}
        </p>
      </div>

      <div className="min-w-0">
        <div className="flex min-w-0 items-center gap-1.5">
          <span className={cn('h-1.5 w-1.5 shrink-0 rounded-full', meta.dot)} />
          <span className="truncate font-mono text-[10px] font-medium text-slate-300">
            {tx.sender_vpa}
          </span>
          <ArrowRight size={10} className="shrink-0 text-slate-700" />
          <span className="truncate font-mono text-[10px] text-slate-500">{tx.receiver_vpa}</span>
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-1.5">
          <StatusBadge status={tx.status} />
          {tx.is_new_device ? (
            <span className="rounded border border-amber-400/15 bg-amber-400/[0.06] px-1.5 py-0.5 font-mono text-[8px] text-amber-300/80">
              NEW DEVICE
            </span>
          ) : null}
          {topReason ? (
            <span className="max-w-[240px] truncate rounded border border-white/5 bg-white/[0.025] px-1.5 py-0.5 text-[8px] text-slate-500">
              {topReason.label}
            </span>
          ) : null}
        </div>
      </div>

      <div className="min-w-[104px] text-right">
        <p className="font-mono text-[12px] font-semibold tracking-tight text-slate-100">
          {formatINR(tx.amount_inr)}
        </p>
        <div className="ml-auto mt-1 h-1 w-20 overflow-hidden rounded-full bg-slate-800">
          <div
            className={cn('h-full rounded-full', meta.bar)}
            style={{ width: `${Math.min(100, Math.max(2, probability * 100))}%` }}
          />
        </div>
        <p className="mt-1 font-mono text-[8px] text-slate-600">
          risk {formatPct(probability, 1)} · EL {compactINR(tx.expected_loss_inr)}
        </p>
      </div>
    </button>
  )
}

function LedgerView({ ledger }) {
  const invariant = ledger?.invariant || {}
  const entries = ledger?.entries || []
  const balanced = Boolean(invariant.balanced)

  return (
    <div className="max-h-[640px] overflow-y-auto">
      <div
        className={cn(
          'mx-4 mt-3 flex flex-wrap items-center gap-3 rounded-xl border px-3.5 py-2.5',
          balanced
            ? 'border-emerald-400/15 bg-emerald-400/[0.05]'
            : 'border-rose-400/20 bg-rose-400/[0.06]',
        )}
      >
        {balanced ? (
          <CheckCircle2 size={17} className="text-emerald-300" />
        ) : (
          <AlertTriangle size={17} className="text-rose-300" />
        )}
        <div className="min-w-0 flex-1">
          <p className={cn('text-[10px] font-bold uppercase tracking-[0.12em]', balanced ? 'text-emerald-300' : 'text-rose-300')}>
            Double-entry invariant {balanced ? 'holds' : 'is broken'}
          </p>
          <p className="mt-0.5 font-mono text-[9px] text-slate-500">
            Σ DEBIT {formatINR(invariant.debit_total)} = Σ CREDIT {formatINR(invariant.credit_total)}
          </p>
        </div>
        <div className="text-right">
          <p className={cn('font-mono text-lg font-bold', balanced ? 'text-emerald-200' : 'text-rose-200')}>
            {balanced ? 'BALANCED' : 'DRIFT'}
          </p>
          <p className="font-mono text-[8px] uppercase tracking-[0.1em] text-slate-600">
            Δ {formatINR(invariant.difference)} · {formatNumber(invariant.entry_count)} entries
          </p>
        </div>
      </div>

      {entries.length === 0 ? (
        <EmptyState
          icon={Database}
          title="No journal entries yet"
          detail="Run Stream Normal UPI. Every SETTLED payment atomically posts one DEBIT and one CREDIT."
        />
      ) : (
        <div className="mt-2 pb-2">
          {entries.map((entry) => {
            const debit = entry.entry_type === 'DEBIT'
            return (
              <div
                key={entry.entry_id}
                className="grid grid-cols-[64px_minmax(0,1fr)_auto] items-center gap-3 border-b border-white/[0.035] px-4 py-2.5 transition hover:bg-white/[0.02]"
              >
                <span
                  className={cn(
                    'w-fit rounded-md border px-1.5 py-0.5 font-mono text-[8px] font-bold tracking-[0.1em]',
                    debit
                      ? 'border-sky-400/20 bg-sky-400/10 text-sky-300'
                      : 'border-emerald-400/20 bg-emerald-400/10 text-emerald-300',
                  )}
                >
                  {entry.entry_type}
                </span>
                <div className="min-w-0">
                  <p className="truncate font-mono text-[10px] text-slate-300">{entry.account_vpa}</p>
                  <p className="mt-0.5 truncate font-mono text-[8px] text-slate-600">
                    {shortId(entry.tx_id, 14, 6)} · {formatIST(entry.created_at)}
                  </p>
                </div>
                <div className="text-right">
                  <p className={cn('font-mono text-[11px] font-semibold', debit ? 'text-sky-200' : 'text-emerald-200')}>
                    {debit ? '−' : '+'}
                    {formatINR(entry.amount_inr)}
                  </p>
                  <p className="font-mono text-[8px] text-slate-600">{entry.status}</p>
                </div>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

function DlqView({ dlq, onClear, clearing }) {
  const messages = dlq?.messages || []

  if (messages.length === 0) {
    return (
      <EmptyState
        icon={Inbox}
        title="Dead-letter queue is empty"
        detail="Inject Poison Payload to route malformed or non-retriable events into payments.dlq without stopping the consumer."
      />
    )
  }

  return (
    <div className="max-h-[640px] space-y-2 overflow-y-auto p-4">
      {messages.map((message) => (
        <div key={message.id} className="rounded-xl border border-violet-400/10 bg-violet-400/[0.025] p-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded-md border border-violet-400/20 bg-violet-400/10 px-1.5 py-0.5 font-mono text-[8px] font-bold tracking-[0.1em] text-violet-300">
              DLQ
            </span>
            <span className="font-mono text-[9px] text-slate-400">{message.id}</span>
            <span className="ml-auto font-mono text-[8px] text-slate-600">
              {message.source} · {formatIST(message.created_at)}
            </span>
          </div>
          <p className="mt-2 flex items-start gap-1.5 text-[10px] leading-relaxed text-rose-300/90">
            <AlertTriangle size={12} className="mt-0.5 shrink-0" />
            {message.reason}
          </p>
          <pre className="mt-2 max-h-36 overflow-auto rounded-lg border border-white/5 bg-slate-950/80 p-2.5 font-mono text-[9px] leading-relaxed text-slate-400">
            {JSON.stringify(message.payload, null, 2)}
          </pre>
        </div>
      ))}
      <button
        type="button"
        onClick={onClear}
        disabled={clearing}
        className="flex w-full items-center justify-center gap-2 rounded-lg border border-white/5 bg-slate-950/50 py-2 text-[10px] font-semibold uppercase tracking-[0.12em] text-slate-400 transition hover:border-rose-400/20 hover:text-rose-300 disabled:cursor-wait disabled:opacity-60"
      >
        {clearing ? <Loader2 size={12} className="animate-spin" /> : <Trash2 size={12} />}
        {clearing ? 'Purging dead letters' : 'Clear dead-letter queue'}
      </button>
    </div>
  )
}

export default function DataTabs({
  tab,
  onTabChange,
  transactions,
  ledger,
  dlq,
  onSelect,
  onClearDlq,
  clearingDlq,
}) {
  const counts = {
    feed: transactions.length,
    ledger: ledger?.entries?.length || 0,
    dlq: dlq?.count || 0,
  }

  return (
    <section className="flex min-h-[520px] flex-col overflow-hidden rounded-2xl border border-white/5 bg-slate-900/55 shadow-card">
      <div className="flex flex-wrap items-center gap-2 border-b border-white/5 px-3 pt-2.5">
        <div className="flex items-center gap-1">
          {TABS.map((item) => {
            const Icon = item.icon
            const active = tab === item.key
            return (
              <button
                key={item.key}
                type="button"
                onClick={() => onTabChange(item.key)}
                className={cn(
                  'relative flex items-center gap-1.5 rounded-t-lg px-3 py-2 text-[10px] font-semibold uppercase tracking-[0.1em] transition',
                  active
                    ? 'bg-white/[0.045] text-slate-100'
                    : 'text-slate-500 hover:bg-white/[0.025] hover:text-slate-300',
                )}
              >
                <Icon size={12} />
                {item.label}
                <span
                  className={cn(
                    'rounded px-1 py-0.5 font-mono text-[8px]',
                    active ? 'bg-cyan-400/10 text-cyan-300' : 'bg-white/5 text-slate-600',
                  )}
                >
                  {counts[item.key]}
                </span>
                {active ? (
                  <span className="absolute inset-x-2 bottom-0 h-px bg-gradient-to-r from-transparent via-cyan-400 to-transparent" />
                ) : null}
              </button>
            )
          })}
        </div>

        <div className="ml-auto flex items-center gap-2 pb-1.5">
          {tab === 'feed' ? (
            <span className="hidden items-center gap-1.5 font-mono text-[8px] uppercase tracking-[0.12em] text-slate-600 sm:flex">
              <span className="relative flex h-1.5 w-1.5">
                <span className="absolute inline-flex h-full w-full animate-pulse-ring rounded-full bg-cyan-400" />
                <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-cyan-400" />
              </span>
              event bus · newest first
            </span>
          ) : null}
          {tab === 'ledger' ? (
            <span className="hidden rounded-md border border-white/5 bg-slate-950/50 px-2 py-1 font-mono text-[8px] text-slate-600 sm:block">
              debits ≡ credits
            </span>
          ) : null}
          {tab === 'dlq' && counts.dlq > 0 ? (
            <button
              type="button"
              onClick={onClearDlq}
              disabled={clearingDlq}
              className="flex items-center gap-1.5 rounded-md border border-rose-400/15 bg-rose-400/[0.06] px-2 py-1 font-mono text-[8px] font-semibold uppercase tracking-[0.1em] text-rose-300/90 transition hover:bg-rose-400/10 disabled:opacity-50"
            >
              {clearingDlq ? <Loader2 size={10} className="animate-spin" /> : <Trash2 size={10} />}
              clear
            </button>
          ) : null}
          {tab === 'feed' ? (
            <button
              type="button"
              onClick={() => onTabChange('ledger')}
              className="hidden items-center gap-1 text-[9px] font-semibold text-slate-500 transition hover:text-cyan-300 sm:flex"
            >
              reconcile
              <ArrowUpRight size={10} />
            </button>
          ) : null}
        </div>
      </div>

      <div className="min-h-0 flex-1">
        {tab === 'feed' ? (
          transactions.length === 0 ? (
            <EmptyState
              icon={Activity}
              title="Awaiting the first UPI event"
              detail="Use the Chaos Lab above to stream normal traffic or launch a synthetic fraud burst."
            />
          ) : (
            <div className="max-h-[620px] overflow-y-auto pb-1">
              {transactions.map((tx) => (
                <FeedRow key={tx.tx_id} tx={tx} onSelect={onSelect} />
              ))}
            </div>
          )
        ) : null}
        {tab === 'ledger' ? <LedgerView ledger={ledger} /> : null}
        {tab === 'dlq' ? (
          <DlqView dlq={dlq} onClear={onClearDlq} clearing={clearingDlq} />
        ) : null}
      </div>
    </section>
  )
}
