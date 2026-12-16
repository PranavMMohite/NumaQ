import { Activity, Copy, Flame, Loader2, Skull } from 'lucide-react'
import { cn } from '../lib/api'

export const SCENARIO_ACTIONS = [
  {
    key: 'normal',
    endpoint: 'normal',
    title: 'Stream Normal UPI',
    detail: '12 organic persona payments',
    icon: Activity,
    accent: 'cyan',
    classes: {
      shell: 'border-cyan-400/20 hover:border-cyan-300/45 hover:bg-cyan-400/[0.07]',
      icon: 'bg-cyan-400/10 text-cyan-300 ring-cyan-400/20',
      glow: 'bg-cyan-400',
      path: 'text-cyan-300/70',
    },
  },
  {
    key: 'fraud_burst',
    endpoint: 'fraud_burst',
    title: 'Launch Fraud Attack',
    detail: 'Card-testing · ATO · structuring',
    icon: Flame,
    accent: 'rose',
    classes: {
      shell: 'border-rose-400/20 hover:border-rose-300/45 hover:bg-rose-400/[0.07]',
      icon: 'bg-rose-400/10 text-rose-300 ring-rose-400/20',
      glow: 'bg-rose-400',
      path: 'text-rose-300/70',
    },
  },
  {
    key: 'duplicate_replay',
    endpoint: 'duplicate_replay',
    title: 'Replay Duplicate Webhooks',
    detail: 'One key × five deliveries',
    icon: Copy,
    accent: 'amber',
    classes: {
      shell: 'border-amber-400/20 hover:border-amber-300/45 hover:bg-amber-400/[0.07]',
      icon: 'bg-amber-400/10 text-amber-300 ring-amber-400/20',
      glow: 'bg-amber-400',
      path: 'text-amber-300/70',
    },
  },
  {
    key: 'poison_dlq',
    endpoint: 'poison_dlq',
    title: 'Inject Poison Payload',
    detail: 'Malformed events → dead letters',
    icon: Skull,
    accent: 'violet',
    classes: {
      shell: 'border-violet-400/20 hover:border-violet-300/45 hover:bg-violet-400/[0.07]',
      icon: 'bg-violet-400/10 text-violet-300 ring-violet-400/20',
      glow: 'bg-violet-400',
      path: 'text-violet-300/70',
    },
  },
]

export default function ChaosBar({ onRun, loading }) {
  return (
    <section className="rounded-2xl border border-white/5 bg-slate-900/45 p-3 shadow-card sm:p-4">
      <div className="mb-3 flex flex-wrap items-end justify-between gap-2 px-1">
        <div>
          <div className="flex items-center gap-2">
            <span className="text-[11px] font-bold uppercase tracking-[0.2em] text-slate-300">
              Chaos Lab
            </span>
            <span className="h-1 w-1 rounded-full bg-cyan-400" />
            <span className="font-mono text-[9px] uppercase tracking-[0.14em] text-slate-500">
              Synthetic event injectors
            </span>
          </div>
          <p className="mt-1 text-xs text-slate-500">
            Production-path webhook → broker → risk policy → double-entry settlement.
          </p>
        </div>
        <span className="rounded-lg border border-white/5 bg-slate-950/50 px-2.5 py-1 font-mono text-[9px] tracking-wide text-slate-500">
          POST /api/v1/simulate/:scenario
        </span>
      </div>

      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 xl:grid-cols-4">
        {SCENARIO_ACTIONS.map((action) => {
          const Icon = action.icon
          const running = loading === action.key
          const busy = Boolean(loading)
          return (
            <button
              key={action.key}
              type="button"
              onClick={() => onRun(action)}
              disabled={busy}
              className={cn(
                'group relative overflow-hidden rounded-xl border bg-slate-950/45 p-3 text-left transition-all duration-200',
                action.classes.shell,
                busy && !running && 'cursor-not-allowed opacity-50',
              )}
            >
              <div
                className={cn(
                  'absolute -right-8 -top-8 h-24 w-24 rounded-full opacity-0 blur-2xl transition-opacity duration-300 group-hover:opacity-20',
                  action.classes.glow,
                )}
              />
              <div className="relative flex items-start gap-3">
                <div
                  className={cn(
                    'grid h-9 w-9 shrink-0 place-items-center rounded-lg ring-1',
                    action.classes.icon,
                  )}
                >
                  {running ? <Loader2 size={17} className="animate-spin" /> : <Icon size={17} />}
                </div>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[13px] font-semibold leading-tight text-slate-100">
                      {action.title}
                    </span>
                    <span className="font-mono text-[8px] font-bold uppercase tracking-[0.14em] text-slate-600 transition group-hover:text-slate-400">
                      {running ? 'RUN' : 'GO'}
                    </span>
                  </div>
                  <p className="mt-1 text-[11px] leading-snug text-slate-500">{action.detail}</p>
                </div>
              </div>
              <div className="relative mt-2.5 flex items-center gap-1.5 border-t border-white/5 pt-2">
                <span className={cn('font-mono text-[9px]', action.classes.path)}>
                  /simulate/{action.endpoint}
                </span>
              </div>
            </button>
          )
        })}
      </div>
    </section>
  )
}
