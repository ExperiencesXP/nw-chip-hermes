/**
 * Neuralwatt Quota — energy allowance in the status bar.
 *
 * Part of the `neuralwatt-quota` agent package; the Electron shell copies this
 * half into `<hermes home>/desktop-plugins/neuralwatt-quota/` and the renderer
 * loads it from there. Plain ESM, uncompiled — UI is jsx() calls, and only
 * `@hermes/plugin-sdk`, `react` and `react/jsx-runtime` resolve.
 *
 * The number is the SUBSCRIPTION ALLOWANCE (charged kWh), fetched server-side
 * by dashboard/plugin_api.py -> GET /api/plugins/neuralwatt-quota/quota. The
 * API key never reaches the renderer. Shown as USED, like the Claude and
 * Antigravity chips beside it.
 *
 * Refresh: after every completed turn (gateway `message.complete`) plus an
 * optional background poll, persisted via ctx.storage with the compact flag.
 */

import {
  atom,
  Button,
  cn,
  Codicon,
  haptic,
  host,
  Popover,
  PopoverContent,
  PopoverTrigger,
  queryClient,
  SegmentedControl,
  STATUSBAR_AREAS,
  Switch,
  usePluginI18n,
  useQuery,
  useValue
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

/* ── quota-chip kit v2 ─────────────────────────────────────────────────────
 * Shared verbatim by neuralwatt-quota, claude-quota and antigravity-quota so
 * the three status-bar chips and their popovers read as one family. Runtime
 * plugins cannot import each other, so this block is duplicated: change it in
 * all three files at once (check.mjs in each repo hashes it).
 *
 * Every class here exists in the app's compiled CSS — a runtime plugin is not
 * scanned by Tailwind, so an unknown class silently does nothing.
 * ────────────────────────────────────────────────────────────────────────── */

/** Used-% thresholds: amber, then red. Percentages are USED everywhere. */
const WARN_PCT = 75
const DANGER_PCT = 90

/** One refresh menu for all three chips: turn-only, 1m, 2m, 5m. Two of the
 *  three spawn a CLI per uncached fetch behind a 60 s cache, so nothing faster. */
const POLL_CHOICES = ['0', '60', '120', '300']

/** A stored interval from an older menu (e.g. 30 s) falls back to the default. */
function storedPoll(storage, key, fallback) {
  const seconds = Number(storage.get(key, fallback))

  return POLL_CHOICES.includes(String(seconds)) ? seconds : fallback
}

/** The popover box owns the width; panels inside are `w-full` and never set one. */
const POPOVER_BOX = 'w-80 max-w-[calc(100vw-1rem)]'

const TEXT_TONE = {
  danger: 'text-destructive hover:text-destructive',
  warn: 'text-amber-600 hover:text-amber-600',
  normal: 'text-(--ui-text-tertiary)'
}

/** Bars fill with `bg-current` under a text colour (`bg-amber-600` is not built). */
const BAR_TONE = { danger: 'text-destructive', warn: 'text-amber-600', normal: 'text-(--ui-accent)' }

function num(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function clampPct(value) {
  const n = num(value)

  return n === null ? null : Math.min(100, Math.max(0, n))
}

/** One percentage format for all three chips. Whole numbers stay whole (Claude
 *  reports integers, so no decimals are invented); fractional values get one
 *  decimal, widening near the ends so non-zero usage never prints as 0% and a
 *  not-quite-full pool never prints as 100%. */
function pctText(value) {
  const v = clampPct(value)

  if (v === null) {
    return '—'
  }

  if (Number.isInteger(v)) {
    return `${v}%`
  }

  if (v < 0.01) {
    return '<0.01%'
  }

  if (v > 99.99) {
    return '>99.99%'
  }

  // Number() drops a trailing ".0", so 16.98 reads "17%" beside Claude's "31%".
  return `${Number(v.toFixed(v < 0.1 || v > 99.9 ? 2 : 1))}%`
}

function toneForUsed(used) {
  const n = num(used)

  if (n !== null && n >= DANGER_PCT) {
    return 'danger'
  }

  if (n !== null && n >= WARN_PCT) {
    return 'warn'
  }

  return 'normal'
}

function worst(...tones) {
  return tones.includes('danger') ? 'danger' : tones.includes('warn') ? 'warn' : 'normal'
}

function relativeAge(iso) {
  const then = iso ? Date.parse(iso) : NaN

  if (Number.isNaN(then)) {
    return null
  }

  const seconds = Math.max(0, Math.round((Date.now() - then) / 1000))

  if (seconds < 90) {
    return `${seconds}s ago`
  }

  const minutes = Math.round(seconds / 60)

  return minutes < 90 ? `${minutes}m ago` : `${Math.round(minutes / 60)}h ago`
}

/** Instants before 2000 are "no reset" sentinels (agy reports the epoch). */
function realInstant(iso) {
  const then = iso ? new Date(iso) : null

  return then && !Number.isNaN(then.getTime()) && then.getUTCFullYear() >= 2000 ? then : null
}

/** "27m" / "3h 27m" / "6d 12h" until an instant. */
function countdown(iso) {
  const then = realInstant(iso)

  if (!then) {
    return null
  }

  const minutes = Math.max(0, Math.round((then.getTime() - Date.now()) / 60000))

  if (minutes < 60) {
    return `${minutes}m`
  }

  const hours = Math.floor(minutes / 60)

  return hours < 24 ? `${hours}h ${minutes % 60}m` : `${Math.floor(hours / 24)}d ${hours % 24}h`
}

/** Local wall-clock of a reset: time only today, weekday + date further out. */
function resetClock(iso) {
  const then = realInstant(iso)

  if (!then) {
    return null
  }

  const time = then.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })

  return then.toDateString() === new Date().toDateString()
    ? time
    : `${then.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' })} ${time}`
}

/** "resets Thu 3 Dec 12:46 · in 6d 23h", or null without a real instant. */
function resetText(t, iso) {
  const clock = resetClock(iso)

  return clock ? t('resets', clock, countdown(iso)) : null
}

/** The status-bar trigger. A plain element (not a component) so Radix's
 *  `asChild` slot can merge its handlers and ref straight onto the button. */
function chipButton({ compact, compactText, fullText, icon, stale, title, tone }) {
  return jsx('button', {
    'aria-label': `${title}: ${fullText}`,
    className: cn(
      'inline-flex h-full shrink-0 items-center gap-1 whitespace-nowrap px-1.5 font-mono text-[0.6875rem] tabular-nums transition-colors',
      'hover:bg-(--chrome-action-hover) hover:text-foreground',
      TEXT_TONE[tone],
      stale ? 'opacity-70' : undefined
    ),
    title: compact ? `${title} — ${fullText}` : title,
    type: 'button',
    onMouseDown: () => haptic('tap'),
    children: [jsx(Codicon, { name: icon, size: '0.95em' }, 'icon'), jsx('span', { children: compact ? compactText : fullText }, 'text')]
  })
}

function PanelHeader({ compact, icon, onCompact, t, title }) {
  return jsxs('div', {
    className: 'mb-1 flex min-w-0 items-center justify-between gap-2',
    children: [
      jsxs('span', {
        className: 'flex min-w-0 items-center gap-1',
        children: [
          jsx(Codicon, { className: 'shrink-0 text-(--ui-accent)', name: icon, size: '0.95em' }, 'icon'),
          jsx('span', { className: 'min-w-0 truncate font-medium', children: title }, 'title')
        ]
      }),
      jsxs('label', {
        className: 'flex shrink-0 cursor-pointer items-center gap-1 text-[0.625rem] text-(--ui-text-quaternary)',
        title: t('compact_hint'),
        children: [
          jsx('span', { children: t('compact') }, 'label'),
          jsx(Switch, { checked: compact, onCheckedChange: onCompact, size: 'xs' }, 'switch')
        ]
      })
    ]
  })
}

/** A titled group. `hint` (e.g. the models a pool covers) shows on hover. */
function Section({ children, first, hint, title }) {
  return jsxs('div', {
    className: cn('min-w-0', first ? 'pt-1' : 'mt-2 border-t border-(--ui-stroke-secondary) pt-2'),
    children: [
      jsx('div', {
        className: 'min-w-0 truncate text-[0.625rem] font-medium uppercase tracking-wider text-(--ui-text-quaternary)',
        title: hint || undefined,
        children: title
      }),
      children
    ]
  })
}

/** Label + "x% used", a bar, and one quiet note line (resets / amounts). */
function Meter({ label, note, t, tone, used }) {
  const pct = clampPct(used)
  const level = tone || toneForUsed(pct)

  return jsxs('div', {
    className: 'min-w-0 py-1',
    children: [
      jsxs('div', {
        className: 'flex min-w-0 items-baseline justify-between gap-4',
        children: [
          jsx('span', { className: 'min-w-0 truncate text-(--ui-text-tertiary)', title: label, children: label }),
          jsx('span', {
            className: cn(
              'shrink-0 whitespace-nowrap font-mono text-[0.6875rem] tabular-nums',
              level === 'normal' ? undefined : TEXT_TONE[level]
            ),
            children: t('used', pctText(pct))
          })
        ]
      }),
      jsx('div', {
        className: 'mt-0.5 h-1 w-full overflow-hidden rounded-full bg-(--ui-stroke-secondary)',
        children: jsx('div', {
          className: cn('h-full rounded-full bg-current', BAR_TONE[level]),
          style: { width: `${pct === null ? 0 : pct}%` }
        })
      }),
      note
        ? jsx('div', { className: 'break-words pt-0.5 text-[0.625rem] text-(--ui-text-quaternary)', children: note })
        : null
    ]
  })
}

/** Label left, value right; the value wraps inside the box instead of pushing out. */
function Row({ label, tone, value }) {
  return jsxs('div', {
    className: 'flex min-w-0 items-baseline justify-between gap-4 py-0.5',
    children: [
      jsx('span', { className: 'shrink-0 text-(--ui-text-tertiary)', children: label }),
      jsx('span', {
        className: cn('min-w-0 break-words text-right font-mono text-[0.6875rem] tabular-nums', tone),
        children: value
      })
    ]
  })
}

function SwitchRow({ checked, hint, label, onChange }) {
  return jsxs('label', {
    className: 'flex min-w-0 cursor-pointer items-center justify-between gap-4 py-0.5',
    title: hint || undefined,
    children: [
      jsx('span', { className: 'min-w-0 truncate text-(--ui-text-tertiary)', children: label }),
      jsx(Switch, { checked, onCheckedChange: onChange, size: 'xs' })
    ]
  })
}

/** A one-line status message: amber for stale data, red for a hard stop. */
function Note({ children, tone }) {
  return jsx('div', {
    className: cn('mt-1 break-words', tone === 'danger' ? 'text-destructive' : 'text-amber-600'),
    children
  })
}

function PanelFooter({ age, choices, onNow, onPoll, poll, refreshing, t }) {
  return jsxs('div', {
    className:
      'mt-2 flex flex-wrap items-center justify-between gap-x-2 gap-y-1 border-t border-(--ui-stroke-secondary) pt-2',
    children: [
      jsx('span', {
        className: 'whitespace-nowrap text-(--ui-text-quaternary)',
        children: age ? t('updated', age) : t('loading')
      }),
      jsxs('div', {
        className: 'ml-auto flex items-center gap-1',
        title: t('refresh_hint'),
        children: [
          jsx(SegmentedControl, {
            options: choices.map(id => ({ id, label: t(`poll_${id}`) })),
            value: String(poll),
            onChange: onPoll
          }),
          jsx(Button, { disabled: refreshing, onClick: onNow, size: 'xs', variant: 'ghost', children: t('now') })
        ]
      })
    ]
  })
}

function Panel({ children }) {
  return jsx('div', { className: 'w-full min-w-0 text-[0.6875rem] leading-relaxed', children })
}

/** Strings the kit renders; each plugin spreads these into its own `en` table. */
const KIT_STRINGS = {
  compact: 'Compact',
  compact_hint: 'Show only the headline number in the status bar',
  updated: age => `updated ${age}`,
  loading: 'Loading…',
  unavailable: reason => `Unavailable — ${reason}`,
  used: pct => `${pct} used`,
  resets: (clock, left) => (left ? `resets ${clock} · in ${left}` : `resets ${clock}`),
  stale: reason => (reason ? `Last good snapshot — ${reason}` : 'Showing the last good snapshot'),
  refresh_hint: 'Auto-refresh interval (every turn always refreshes)',
  now: 'Now',
  poll_0: 'turn',
  poll_60: '1m',
  poll_120: '2m',
  poll_300: '5m'
}

/* ── end quota-chip kit v2 ─────────────────────────────────────────────── */

const ID = 'neuralwatt-quota'
const QUERY_PREFIX = [ID, 'quota']

/** A codicon from the app's bundled icon font. A Nerd Font glyph (U+F140B) was
 *  the first choice and rendered as tofu: the app ships no patched Nerd Font. */
const ICON = 'zap'

const POLL_STORAGE_KEY = 'pollSeconds'
const POLL_DEFAULT = 60

const COMPACT_STORAGE_KEY = 'compact'

/** Optional email bonus for the legacy free-energy estimate. */
const BONUS_STORAGE_KEY = 'bonusWh'
const BONUS_DEFAULT = 50

const $pollSeconds = atom(POLL_DEFAULT)
const $compact = atom(false)
const $bonusWh = atom(BONUS_DEFAULT)

let requestQuota = null
let storage = null
let forceNext = false

function kwh(value) {
  const n = num(value)

  return n === null ? '—' : n.toFixed(2)
}

function usd(value) {
  const n = num(value)

  return n === null ? '—' : `$${n.toFixed(2)}`
}

/** Energy used this period, as a share of the allowance. */
function usedPct(quota) {
  if (quota.in_overage) {
    return 100
  }

  const left = num(quota.pct_remaining)

  return left === null ? null : 100 - left
}

function quotaTone(quota) {
  return quota.in_overage ? 'danger' : toneForUsed(usedPct(quota))
}

function useQuota() {
  const poll = useValue($pollSeconds)
  const bonus = useValue($bonusWh)

  return useQuery({
    // The bonus changes the computed allowance, so it belongs in the key.
    queryKey: [...QUERY_PREFIX, bonus],
    queryFn: () => {
      const force = forceNext ? '&force=true' : ''
      forceNext = false

      return requestQuota(`/quota?bonus_wh=${bonus}${force}`)
    },
    refetchInterval: poll > 0 ? poll * 1000 : false,
    refetchOnWindowFocus: true,
    retry: 1,
    staleTime: 10_000
  })
}

function EnergyChip() {
  const t = usePluginI18n(ID)
  const compact = useValue($compact)
  const { data, isPending } = useQuota()
  const quota = data && data.available ? data : null
  const dailyOnly = quota?.has_subscription === false
  const free = quota?.free_energy
  let used = quota ? usedPct(quota) : null
  let fullText = isPending ? '…' : '—'

  if (dailyOnly) {
    used = free?.active ? num(free.pct_used) : null
    if (free?.active) {
      fullText = t('chip_daily', free.remaining_wh.toFixed(1))
    }
  } else if (quota) {
    fullText = quota.in_overage
      ? t('chip_overage', kwh(quota.kwh_used))
      : t('chip_full', pctText(used), kwh(quota.kwh_remaining))
  }

  return jsxs(Popover, {
    children: [
      jsx(PopoverTrigger, {
        asChild: true,
        children: chipButton({
          compact,
          compactText: quota ? pctText(used) : fullText,
          fullText,
          icon: ICON,
          stale: Boolean(data && data.stale),
          title: t('tooltip'),
          tone: dailyOnly ? toneForUsed(used) : quota ? quotaTone(quota) : 'normal'
        })
      }),
      jsx(PopoverContent, {
        align: 'end',
        className: POPOVER_BOX,
        side: 'top',
        children: jsx(QuotaPanel, { data, t })
      })
    ]
  })
}

function FreeEnergy({ bonus, free, onBonus, t }) {
  if (!free || !free.active) {
    return null
  }

  const allowance = num(free.allowance_wh)
  const usedWh = num(free.used_wh)
  const pct =
    num(free.pct_used) ?? (usedWh !== null && allowance ? (usedWh / allowance) * 100 : free.exhausted ? 100 : null)

  const notes = []

  if (usedWh !== null) {
    const usedLabel = usedWh.toFixed(1)
    notes.push(allowance === null ? `${usedLabel} Wh` : t('free_amount', usedLabel, Number(allowance.toFixed(1))))
  }

  const remaining = num(free.remaining_wh)
  if (!free.derived && remaining !== null) {
    notes.push(t('free_left', remaining.toFixed(1)))
  }

  const reset = free.derived ? t('free_reset') : resetText(t, free.day_end)
  if (reset) {
    notes.push(reset)
  }

  const endsAt = String(free.promo_end || '').slice(0, 10)

  if (endsAt) {
    notes.push(t('free_ends', endsAt))
  }

  if (free.exhausted) {
    notes.push(t('free_exhausted'))
  }

  if (free.error) {
    notes.push(free.error)
  }

  const label = !free.derived && free.covered_models?.length ? free.covered_models.join(', ') : t('free')

  return jsxs(Section, {
    hint: free.derived ? t('free_hint_estimate') : t('free_hint'),
    title: free.derived ? t('section_free_estimate') : t('section_free'),
    children: [
      jsx(Meter, { label, note: notes.join(' · '), t, tone: free.exhausted ? 'warn' : undefined, used: pct }, 'meter'),
      free.derived ? jsx(SwitchRow, { checked: bonus > 0, hint: t('bonus_hint'), label: t('bonus'), onChange: onBonus }, 'bonus') : null
    ]
  })
}

function QuotaPanel({ data, t }) {
  const poll = useValue($pollSeconds)
  const compact = useValue($compact)
  const bonus = useValue($bonusWh)
  const quota = data && data.available ? data : null
  const refreshing = useQuery({ queryKey: [...QUERY_PREFIX, bonus] }).isFetching

  const setPoll = id => {
    $pollSeconds.set(Number(id))
    storage.set(POLL_STORAGE_KEY, Number(id))
  }

  const setCompact = on => {
    $compact.set(Boolean(on))
    storage.set(COMPACT_STORAGE_KEY, Boolean(on))
  }

  // A new bonus changes the query key, so the allowance refetches by itself.
  const setBonus = on => {
    const next = on ? BONUS_DEFAULT : 0

    $bonusWh.set(next)
    storage.set(BONUS_STORAGE_KEY, next)
  }

  const refreshNow = () => {
    forceNext = true
    void queryClient.invalidateQueries({ queryKey: QUERY_PREFIX })
  }

  const resets = quota ? resetText(t, quota.period_end) : null

  return jsxs(Panel, {
    children: [
      jsx(PanelHeader, { compact, icon: ICON, onCompact: setCompact, t, title: t('title') }),

      !quota
        ? jsx('div', {
            className: 'break-words py-1 text-(--ui-text-tertiary)',
            children: data && data.error ? t('unavailable', data.error) : t('loading')
          })
        : jsxs('div', {
            className: 'min-w-0',
            children: [
              quota.has_subscription === false ? null : jsx(
                Section,
                {
                  first: true,
                  title: t('section_allowance'),
                  children: jsx(Meter, {
                    label: t('period'),
                    note: [t('left', kwh(quota.kwh_remaining), kwh(quota.kwh_included)), resets].filter(Boolean).join(' · '),
                    t,
                    tone: quotaTone(quota),
                    used: usedPct(quota)
                  })
                },
                'allowance'
              ),
              jsx(FreeEnergy, { bonus, free: quota.free_energy, onBonus: setBonus, t }, 'free'),
              jsxs(
                Section,
                {
                  title: t('section_account'),
                  children: [
                    jsx(Row, { label: t('plan'), value: [quota.plan, quota.status].filter(Boolean).join(' · ') || '—' }, 'plan'),
                    jsx(Row, { label: t('credits'), value: t('credits_left', usd(quota.credits_remaining_usd)) }, 'credits'),
                    jsx(Row, { label: t('tier'), value: quota.rate_limit_tier || '—' }, 'tier'),
                    jsx(
                      Row,
                      {
                        label: t('month'),
                        value: t(
                          'month_value',
                          num(quota.month_requests) === null ? '—' : quota.month_requests.toLocaleString(),
                          kwh(quota.month_energy_kwh)
                        )
                      },
                      'month'
                    )
                  ]
                },
                'account'
              ),
              quota.in_overage ? jsx(Note, { tone: 'danger', children: t('overage') }, 'overage') : null,
              data.stale ? jsx(Note, { children: t('stale', data.error || '') }, 'stale') : null
            ]
          }),

      jsx(PanelFooter, {
        age: quota ? relativeAge(data.fetched_at) : null,
        choices: POLL_CHOICES,
        onNow: refreshNow,
        onPoll: setPoll,
        poll,
        refreshing,
        t
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Neuralwatt Quota',
  register(ctx) {
    requestQuota = path => ctx.rest(path)
    storage = ctx.storage
    $pollSeconds.set(storedPoll(ctx.storage, POLL_STORAGE_KEY, POLL_DEFAULT))
    $compact.set(Boolean(ctx.storage.get(COMPACT_STORAGE_KEY, false)))
    $bonusWh.set(Number(ctx.storage.get(BONUS_STORAGE_KEY, BONUS_DEFAULT)) || 0)

    ctx.i18n.register({
      en: {
        ...KIT_STRINGS,
        title: 'Neuralwatt energy',
        tooltip: 'Neuralwatt energy allowance (used)',
        chip_full: (pct, left) => `${pct} · ${left} kWh left`,
        chip_overage: used => `over · ${used} kWh`,
        chip_daily: left => `${left} Wh free today`,
        section_allowance: 'Allowance',
        period: 'This period',
        left: (left, total) => `${left} of ${total} kWh left`,
        section_free: 'Free energy today',
        section_free_estimate: 'Free energy today (est.)',
        free_hint: 'Daily allowance and usage reported by Neuralwatt',
        free_hint_estimate: 'Estimated from today’s covered-model usage',
        free: 'Covered models',
        free_amount: (used, total) => `${used} of ${total} Wh`,
        free_left: left => `${left} Wh left`,
        free_reset: 'resets 00:00 UTC',
        free_ends: end => `promo ends ${end}`,
        free_exhausted: 'exhausted — billed as usual',
        bonus: 'Email subscriber bonus (+50 Wh)',
        bonus_hint: 'Counts the +50 Wh daily bonus for newsletter subscribers',
        section_account: 'Account',
        plan: 'Plan',
        credits: 'Credits',
        credits_left: amount => `${amount} left`,
        tier: 'Rate limit',
        month: 'This month',
        month_value: (requests, energy) => `${requests} req · ${energy} kWh`,
        overage: 'Over the plan — billed as overage'
      }
    })

    ctx.register({
      id: 'chip',
      area: STATUSBAR_AREAS.right,
      // First of the three quota chips (neuralwatt 95, claude 96, antigravity 97).
      order: 95,
      render: () => jsx(EnergyChip, {})
    })

    // The turn boundary is when the number moves; invalidate (not refetch) so
    // every mounted surface shares one request.
    host.onEvent('message.complete', () => {
      void queryClient.invalidateQueries({ queryKey: QUERY_PREFIX })
    })
  }
}
