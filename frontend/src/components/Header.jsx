import {
  Cpu,
  Database,
  Radio,
  ShieldCheck,
  TrendingUp,
  Wifi,
  WifiOff,
  Zap,
} from 'lucide-react'
import { cn, formatMs, formatPct } from '../lib/api'

function InfraBadge({ label, mode, icon: Icon, fallback }) {
  const cloud = mode === 'cloud'
  return (
    <div
      className={cn(
        'group flex items-center gap-2 rounded-xl border px-2.5 py-1.5 transition-colors',
        cloud
          ? 'border-emerald-400/20 bg-emerald-400/[0.07]'
          : 'border-amber-400/20 bg-amber-400/[0.07]',
      )}
      title={`${label}: ${cloud ? 'managed cloud adapter' : `local ${fallback} fallback`}`}
    >
      <Icon size={14} className={cloud ? 'text-emerald-300' : 'text-amber-300'} />
      <span className="text-[11px] font-semibold tracking-wide text-slate-200">{label}</span>
      <span
        className={cn(
          'rounded-md px-1.5 py-0.5 font-mono text-[9px] font-bold tracking-[0.12em]',
          cloud
            ? 'bg-emerald-400/10 text-emerald-300'
            : 'bg-amber-400/10 text-amber-300',
        )}
      >
        {cloud ? 'CLOUD' : fallback}
      </span>
    </div>
  )
}

function WsPill({ status }) {
  const live = status === 'live'
  const connecting = status === 'connecting'
  return (
    <div
      className={cn(
        'flex items-center gap-2 rounded-xl border px-3 py-1.5',
        live && 'border-emerald-400/25 bg-emerald-400/10 text-emerald-300',
        connecting && 'border-amber-400/25 bg-amber-400/10 text-amber-300',
        !live && !connecting && 'border-rose-400/25 bg-rose-400/10 text-rose-300',
      )}
    >
      <span className="relative flex h-2 w-2">
        {live && (
          <span className="absolute inline-flex h-full w-full animate-pulse-ring rounded-full bg-emerald-400" />
        )}
        <span
          className={cn(
            'relative inline-flex h-2 w-2 rounded-full',
            live ? 'bg-emerald-400' : connecting ? 'bg-amber-400' : 'bg-rose-400',
          )}
        />
      </span>
      {live ? <Wifi size={14} /> : <WifiOff size={14} />}
      <span className="font-mono text-[10px] font-bold tracking-[0.14em]">
        {live ? 'LIVE WS' : connecting ? 'LINKING' : 'OFFLINE'}
      </span>
    </div>
  )
}

export default function Header({ health, metrics, wsStatus }) {
  const mode = health?.mode || {}
  const prAuc = metrics?.model?.pr_auc ?? health?.model?.pr_auc
  const onnxP95 = metrics?.model?.onnx_p95_ms ?? health?.model?.onnx_p95_ms

  return (
    <header className="sticky top-0 z-40 border-b border-white/5 bg-slate-950/80 backdrop-blur-xl">
      <div className="mx-auto flex max-w-[1720px] flex-col gap-3 px-4 py-3 sm:px-6 xl:flex-row xl:items-center xl:justify-between">
        <div className="flex items-center gap-3.5">
          <div className="relative grid h-11 w-11 shrink-0 place-items-center overflow-hidden rounded-2xl bg-gradient-to-br from-cyan-300 via-cyan-400 to-emerald-400 text-slate-950 shadow-glow">
            <div className="absolute inset-[1px] rounded-[15px] bg-slate-950/10" />
            <ShieldCheck size={24} strokeWidth={2.6} className="relative" />
          </div>
          <div>
            <div className="flex items-baseline gap-2">
              <h1 className="text-[25px] font-black leading-none tracking-[-0.045em] text-white">
                Numa<span className="text-cyan-300">Q</span>
              </h1>
              <span className="hidden rounded-md border border-cyan-400/20 bg-cyan-400/10 px-1.5 py-0.5 font-mono text-[9px] font-bold tracking-[0.16em] text-cyan-300 sm:inline">
                INDIA · UPI
              </span>
            </div>
            <p className="mt-1 text-[10px] font-medium uppercase tracking-[0.18em] text-slate-500">
              Settlement · Reconciliation · Quant Risk
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <WsPill status={wsStatus} />
          <div className="hidden h-7 w-px bg-white/10 sm:block" />
          <InfraBadge label="Postgres" mode={mode.postgres} icon={Database} fallback="SQLITE" />
          <InfraBadge label="Redis" mode={mode.redis} icon={Zap} fallback="MEMORY" />
          <InfraBadge label="RabbitMQ" mode={mode.rabbitmq} icon={Radio} fallback="INPROC" />
          <div className="hidden h-7 w-px bg-white/10 sm:block" />
          <div className="flex items-center gap-2 rounded-xl border border-cyan-400/20 bg-cyan-400/[0.07] px-2.5 py-1.5">
            <TrendingUp size={14} className="text-cyan-300" />
            <span className="text-[11px] font-semibold text-slate-200">PR-AUC</span>
            <span className="font-mono text-[11px] font-bold text-cyan-300">
              {prAuc != null ? formatPct(prAuc, 2) : '—'}
            </span>
          </div>
          <div className="flex items-center gap-2 rounded-xl border border-violet-400/20 bg-violet-400/[0.07] px-2.5 py-1.5">
            <Cpu size={14} className="text-violet-300" />
            <span className="text-[11px] font-semibold text-slate-200">ONNX p95</span>
            <span className="font-mono text-[11px] font-bold text-violet-300">
              {onnxP95 != null ? formatMs(onnxP95) : '—'}
            </span>
          </div>
        </div>
      </div>
    </header>
  )
}
