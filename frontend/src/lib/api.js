const RAW_API_BASE = import.meta.env.VITE_API_BASE || ''
export const API_BASE = RAW_API_BASE.replace(/\/$/, '')

export async function api(path, options = {}) {
  const { timeout = 20000, body, headers, ...rest } = options
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeout)
  try {
    const response = await fetch(`${API_BASE}${path}`, {
      ...rest,
      body,
      signal: controller.signal,
      headers: {
        'Content-Type': 'application/json',
        ...(headers || {}),
      },
    })
    if (!response.ok) {
      let detail = `${response.status} ${response.statusText}`
      try {
        const payload = await response.json()
        detail = payload.detail || payload.message || detail
      } catch {
        /* response body was not JSON */
      }
      throw new Error(detail)
    }
    if (response.status === 204) return null
    return await response.json()
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('Request timed out')
    throw error
  } finally {
    window.clearTimeout(timer)
  }
}

export function socketUrl() {
  const override = import.meta.env.VITE_WS_URL
  if (override) return `${override.replace(/\/$/, '')}/ws/events`
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}/ws/events`
}

const inrFormatter = new Intl.NumberFormat('en-IN', {
  maximumFractionDigits: 0,
})

export function formatINR(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '₹0'
  return `₹${inrFormatter.format(Math.round(number))}`
}

export function compactINR(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '₹0'
  const abs = Math.abs(number)
  if (abs >= 1_00_00_000) return `₹${(number / 1_00_00_000).toFixed(2)} Cr`
  if (abs >= 1_00_000) return `₹${(number / 1_00_000).toFixed(2)} L`
  if (abs >= 1_000) return `₹${(number / 1_000).toFixed(1)}K`
  return formatINR(number)
}

export function formatNumber(value, digits = 0) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '0'
  return new Intl.NumberFormat('en-IN', {
    maximumFractionDigits: digits,
    minimumFractionDigits: digits,
  }).format(number)
}

export function formatPct(value, digits = 1) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '0.0%'
  return `${(number * 100).toFixed(digits)}%`
}

export function formatMs(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '—'
  if (number >= 10) return `${number.toFixed(1)} ms`
  if (number >= 1) return `${number.toFixed(2)} ms`
  return `${number.toFixed(3)} ms`
}

export function formatSigned(value, digits = 3) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '0.000'
  return `${number >= 0 ? '+' : ''}${number.toFixed(digits)}`
}

export function formatKL(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '0.00000'
  return number.toFixed(5)
}

const istFormatter = new Intl.DateTimeFormat('en-IN', {
  timeZone: 'Asia/Kolkata',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
})

const istDateTimeFormatter = new Intl.DateTimeFormat('en-IN', {
  timeZone: 'Asia/Kolkata',
  day: '2-digit',
  month: 'short',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
})

export function formatIST(iso, withDate = false) {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return '—'
  return `${(withDate ? istDateTimeFormatter : istFormatter).format(date)} IST`
}

export function shortId(value, head = 10, tail = 5) {
  const text = String(value || '')
  if (text.length <= head + tail + 1) return text
  return `${text.slice(0, head)}…${text.slice(-tail)}`
}

export function cn(...classes) {
  return classes.filter(Boolean).join(' ')
}

export const STATUS_META = {
  SETTLED: {
    label: 'SETTLED',
    dot: 'bg-emerald-400',
    text: 'text-emerald-300',
    badge: 'border-emerald-400/25 bg-emerald-400/10 text-emerald-300',
    bar: 'bg-emerald-400',
    soft: 'bg-emerald-400/10',
  },
  HELD: {
    label: 'HELD',
    dot: 'bg-amber-400',
    text: 'text-amber-300',
    badge: 'border-amber-400/25 bg-amber-400/10 text-amber-300',
    bar: 'bg-amber-400',
    soft: 'bg-amber-400/10',
  },
  BLOCKED: {
    label: 'BLOCKED',
    dot: 'bg-rose-400',
    text: 'text-rose-300',
    badge: 'border-rose-400/25 bg-rose-400/10 text-rose-300',
    bar: 'bg-rose-400',
    soft: 'bg-rose-400/10',
  },
  DLQ: {
    label: 'DLQ',
    dot: 'bg-violet-400',
    text: 'text-violet-300',
    badge: 'border-violet-400/25 bg-violet-400/10 text-violet-300',
    bar: 'bg-violet-400',
    soft: 'bg-violet-400/10',
  },
}

export function statusMeta(status) {
  return STATUS_META[status] || STATUS_META.DLQ
}
