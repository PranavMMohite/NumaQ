import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, CheckCircle2, Radio, RefreshCw, ShieldCheck } from 'lucide-react'
import ChaosBar from './components/ChaosBar'
import DataTabs from './components/DataTabs'
import Header from './components/Header'
import KpiCards from './components/KpiCards'
import RiskPanel from './components/RiskPanel'
import TransactionDrawer from './components/TransactionDrawer'
import { api, cn, formatIST, formatPct, socketUrl } from './lib/api'

function Toast({ toast }) {
  if (!toast) return null
  const danger = toast.tone === 'error'
  const warn = toast.tone === 'warning'
  return (
    <div
      className={cn(
        'fixed bottom-5 right-5 z-[60] flex max-w-sm items-start gap-3 rounded-xl border px-4 py-3 shadow-2xl backdrop-blur-xl animate-rise-in',
        danger
          ? 'border-rose-400/25 bg-rose-950/85 text-rose-100'
          : warn
            ? 'border-amber-400/25 bg-amber-950/85 text-amber-100'
            : 'border-emerald-400/25 bg-emerald-950/85 text-emerald-100',
      )}
    >
      {danger || warn ? (
        <AlertTriangle size={16} className="mt-0.5 shrink-0" />
      ) : (
        <CheckCircle2 size={16} className="mt-0.5 shrink-0" />
      )}
      <div>
        <p className="text-[10px] font-bold uppercase tracking-[0.12em] opacity-70">NumaQ event bus</p>
        <p className="mt-0.5 text-[11px] leading-relaxed">{toast.message}</p>
      </div>
    </div>
  )
}

function BackendBanner() {
  return (
    <div className="flex flex-wrap items-center gap-2.5 rounded-xl border border-amber-400/20 bg-amber-400/[0.06] px-4 py-2.5">
      <AlertTriangle size={15} className="text-amber-300" />
      <p className="text-[11px] text-amber-100/90">
        API bridge unavailable. Start the NumaQ service with{' '}
        <code className="rounded bg-slate-950/60 px-1 py-0.5 font-mono text-[10px] text-amber-200">
          python -m uvicorn backend.main:app --port 8000
        </code>{' '}
        and refresh.
      </p>
    </div>
  )
}

export default function App() {
  const [health, setHealth] = useState(null)
  const [metrics, setMetrics] = useState(null)
  const [transactions, setTransactions] = useState([])
  const [ledger, setLedger] = useState({ entries: [], invariant: {} })
  const [dlq, setDlq] = useState({ messages: [], count: 0, queue: {} })
  const [wsStatus, setWsStatus] = useState('connecting')
  const [tab, setTab] = useState('feed')
  const [selectedTx, setSelectedTx] = useState(null)
  const [loadingAction, setLoadingAction] = useState(null)
  const [clearingDlq, setClearingDlq] = useState(false)
  const [policySaving, setPolicySaving] = useState(false)
  const [holdProb, setHoldProb] = useState(0.45)
  const [blockProb, setBlockProb] = useState(0.8)
  const [toast, setToast] = useState(null)
  const [backendError, setBackendError] = useState(false)

  const refreshInFlight = useRef(false)
  const refreshTimer = useRef(null)
  const policyInitialized = useRef(false)
  const toastSeq = useRef(0)

  const pushToast = useCallback((message, tone = 'success') => {
    toastSeq.current += 1
    setToast({ id: toastSeq.current, message, tone })
  }, [])

  const refreshAll = useCallback(async () => {
    if (refreshInFlight.current) return
    refreshInFlight.current = true
    try {
      const [healthResult, metricsResult, transactionsResult, ledgerResult, dlqResult] =
        await Promise.allSettled([
          api('/api/v1/health'),
          api('/api/v1/metrics'),
          api('/api/v1/transactions?limit=200'),
          api('/api/v1/ledger?limit=100'),
          api('/api/v1/dlq'),
        ])
      if (healthResult.status === 'fulfilled') setHealth(healthResult.value)
      if (metricsResult.status === 'fulfilled') setMetrics(metricsResult.value)
      if (transactionsResult.status === 'fulfilled') {
        setTransactions(transactionsResult.value.transactions || [])
      }
      if (ledgerResult.status === 'fulfilled') setLedger(ledgerResult.value)
      if (dlqResult.status === 'fulfilled') setDlq(dlqResult.value)
      setBackendError(
        healthResult.status === 'rejected' && metricsResult.status === 'rejected',
      )
    } finally {
      refreshInFlight.current = false
    }
  }, [])

  const scheduleRefresh = useCallback(
    (delay = 550) => {
      if (refreshTimer.current) window.clearTimeout(refreshTimer.current)
      refreshTimer.current = window.setTimeout(() => refreshAll(), delay)
    },
    [refreshAll],
  )

  useEffect(() => {
    refreshAll()
    const interval = window.setInterval(refreshAll, 5000)
    return () => {
      window.clearInterval(interval)
      if (refreshTimer.current) window.clearTimeout(refreshTimer.current)
    }
  }, [refreshAll])

  useEffect(() => {
    if (!toast) return undefined
    const timer = window.setTimeout(() => setToast(null), 4600)
    return () => window.clearTimeout(timer)
  }, [toast])

  useEffect(() => {
    if (!policyInitialized.current && metrics?.policy) {
      setHoldProb(metrics.policy.hold_prob ?? 0.45)
      setBlockProb(metrics.policy.block_prob ?? 0.8)
      policyInitialized.current = true
    }
  }, [metrics])

  useEffect(() => {
    let closed = false
    let socket = null
    let retryTimer = null
    let pingTimer = null

    const connect = () => {
      if (closed) return
      setWsStatus('connecting')
      try {
        socket = new WebSocket(socketUrl())
      } catch {
        setWsStatus('offline')
        retryTimer = window.setTimeout(connect, 2200)
        return
      }

      socket.onopen = () => {
        setWsStatus('live')
        if (pingTimer) window.clearInterval(pingTimer)
        pingTimer = window.setInterval(() => {
          if (socket && socket.readyState === WebSocket.OPEN) socket.send('ping')
        }, 20000)
      }

      socket.onmessage = (message) => {
        let event
        try {
          event = JSON.parse(message.data)
        } catch {
          return
        }
        const type = event.type
        if (type === 'transaction' && event.data) {
          const tx = event.data
          setTransactions((previous) => {
            const without = previous.filter((item) => item.tx_id !== tx.tx_id)
            return [tx, ...without].slice(0, 200)
          })
          setSelectedTx((previous) => (previous?.tx_id === tx.tx_id ? tx : previous))
          scheduleRefresh(500)
          return
        }
        if (type === 'DUPLICATE_BLOCKED' || type === 'duplicate_blocked') {
          setMetrics((previous) =>
            previous
              ? { ...previous, duplicates_blocked: (previous.duplicates_blocked || 0) + 1 }
              : previous,
          )
          pushToast('Duplicate webhook rejected by the Idempotency-Key guard.', 'warning')
          scheduleRefresh(350)
          return
        }
        if (type === 'dlq') {
          scheduleRefresh(250)
          return
        }
        if (type === 'policy_updated') {
          const policy = event.data?.policy
          if (policy) {
            setHoldProb(policy.hold_prob)
            setBlockProb(policy.block_prob)
          }
          scheduleRefresh(300)
          return
        }
        if (type === 'dlq_cleared' || type === 'dlq_retried' || type === 'system') {
          scheduleRefresh(250)
        }
      }

      socket.onerror = () => {
        setWsStatus('offline')
      }

      socket.onclose = () => {
        setWsStatus('offline')
        if (pingTimer) {
          window.clearInterval(pingTimer)
          pingTimer = null
        }
        if (!closed) retryTimer = window.setTimeout(connect, 2200)
      }
    }

    connect()
    return () => {
      closed = true
      if (retryTimer) window.clearTimeout(retryTimer)
      if (pingTimer) window.clearInterval(pingTimer)
      if (socket) socket.close()
    }
  }, [pushToast, scheduleRefresh])

  const runScenario = useCallback(
    async (action) => {
      if (loadingAction) return
      setLoadingAction(action.key)
      try {
        const result = await api(`/api/v1/simulate/${action.endpoint}`, { method: 'POST' })
        let message = result.detail || 'Simulation queued.'
        if (action.key === 'normal') {
          message = `${result.accepted} organic UPI payments queued through the production path.`
        } else if (action.key === 'fraud_burst') {
          message = `${result.accepted} adversarial payments queued — watch the risk policy hold and block them.`
        } else if (action.key === 'duplicate_replay') {
          message = `${result.accepted} first delivery accepted · ${result.duplicates} duplicate replays blocked.`
        } else if (action.key === 'poison_dlq') {
          message = `${result.accepted} malformed payloads injected; the consumer will isolate them in payments.dlq.`
          setTab('dlq')
        }
        pushToast(message, 'success')
        await new Promise((resolve) =>
          window.setTimeout(resolve, action.key === 'poison_dlq' ? 1100 : 650),
        )
        await refreshAll()
      } catch (error) {
        pushToast(error.message || 'Simulation failed.', 'error')
      } finally {
        setLoadingAction(null)
      }
    },
    [loadingAction, pushToast, refreshAll],
  )

  const commitPolicy = useCallback(
    async (nextHold) => {
      if (policySaving) return
      const hold = Math.min(0.9, Math.max(0.1, Number(nextHold) || 0.45))
      const block = Math.max(0.8, Math.min(0.99, hold + 0.05))
      setHoldProb(hold)
      setPolicySaving(true)
      try {
        const result = await api('/api/v1/policy', {
          method: 'POST',
          body: JSON.stringify({
            hold_prob: hold,
            block_prob: block,
            fp_friction_inr: metrics?.policy?.fp_friction_inr ?? 45,
          }),
        })
        setHoldProb(result.policy.hold_prob)
        setBlockProb(result.policy.block_prob)
        setMetrics((previous) =>
          previous
            ? { ...previous, policy: result.policy, policy_projection: result.impact }
            : previous,
        )
        pushToast(
          `Live policy applied · hold ≥ ${formatPct(result.policy.hold_prob, 0)} · block ≥ ${formatPct(result.policy.block_prob, 0)}.`,
          'success',
        )
      } catch (error) {
        setHoldProb(metrics?.policy?.hold_prob ?? 0.45)
        setBlockProb(metrics?.policy?.block_prob ?? 0.8)
        pushToast(error.message || 'Could not update the live policy.', 'error')
      } finally {
        setPolicySaving(false)
      }
    },
    [metrics?.policy?.block_prob, metrics?.policy?.fp_friction_inr, metrics?.policy?.hold_prob, policySaving, pushToast],
  )

  const clearDlq = useCallback(async () => {
    if (clearingDlq) return
    setClearingDlq(true)
    try {
      const result = await api('/api/v1/dlq/clear', { method: 'POST' })
      setDlq((previous) => ({ ...previous, messages: [], count: 0 }))
      pushToast(`${result.cleared || 0} dead letters purged from payments.dlq.`, 'success')
      await refreshAll()
    } catch (error) {
      pushToast(error.message || 'Could not clear the dead-letter queue.', 'error')
    } finally {
      setClearingDlq(false)
    }
  }, [clearingDlq, pushToast, refreshAll])

  const counts = useMemo(() => {
    const status = metrics?.status_counts || {}
    return {
      settled: status.SETTLED || 0,
      held: status.HELD || 0,
      blocked: status.BLOCKED || 0,
    }
  }, [metrics])

  return (
    <div className="min-h-screen">
      <Header health={health} metrics={metrics} wsStatus={wsStatus} />

      <main className="mx-auto max-w-[1720px] space-y-3 px-4 pb-12 pt-3.5 sm:px-6">
        {backendError ? <BackendBanner /> : null}

        <div className="flex flex-wrap items-end justify-between gap-2 px-0.5">
          <div>
            <p className="text-[9px] font-bold uppercase tracking-[0.22em] text-cyan-300/70">
              Operations overview
            </p>
            <h2 className="mt-1 text-[19px] font-semibold tracking-[-0.03em] text-slate-100">
              Real-time UPI risk & settlement control room
            </h2>
          </div>
          <div className="flex flex-wrap items-center gap-3 pb-0.5 font-mono text-[9px] uppercase tracking-[0.1em] text-slate-600">
            <span className="flex items-center gap-1.5">
              <Radio size={11} className="text-emerald-400/70" />
              {counts.settled} settled · {counts.held} held · {counts.blocked} blocked
            </span>
            <span className="h-3 w-px bg-white/10" />
            <span className="flex items-center gap-1.5">
              <RefreshCw size={10} />
              sync 5s
            </span>
            <span className="hidden sm:inline">{formatIST(metrics?.timestamp || new Date().toISOString(), true)}</span>
          </div>
        </div>

        <ChaosBar onRun={runScenario} loading={loadingAction} />
        <KpiCards metrics={metrics} />

        <div className="grid grid-cols-1 items-start gap-3 xl:grid-cols-[minmax(0,1.72fr)_minmax(370px,0.78fr)]">
          <DataTabs
            tab={tab}
            onTabChange={setTab}
            transactions={transactions}
            ledger={ledger}
            dlq={dlq}
            onSelect={setSelectedTx}
            onClearDlq={clearDlq}
            clearingDlq={clearingDlq}
          />
          <RiskPanel
            transactions={transactions}
            holdProb={holdProb}
            blockProb={blockProb}
            policyProjection={metrics?.policy_projection}
            onHoldChange={setHoldProb}
            onCommit={commitPolicy}
            saving={policySaving}
            metrics={metrics}
          />
        </div>

        <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-white/5 px-1 pt-3 text-[9px] text-slate-600">
          <span className="flex items-center gap-1.5">
            <ShieldCheck size={11} className="text-cyan-400/60" />
            NumaQ · deterministic synthetic Indian UPI · ONNX + Platt + TreeSHAP + double-entry ledger
          </span>
          <span className="font-mono tracking-[0.08em]">
            Redis idempotency · RabbitMQ DLX · PostgreSQL ACID / SQLite fallback
          </span>
        </footer>
      </main>

      <TransactionDrawer
        transaction={selectedTx}
        onClose={() => setSelectedTx(null)}
        holdProb={holdProb}
        blockProb={blockProb}
      />
      <Toast toast={toast} />
    </div>
  )
}
