# Neuralwatt Quota

Remaining **energy allowance** against a Neuralwatt subscription, in the Hermes desktop
status bar, plus `/usage` support in chat.

Neuralwatt bills inference in energy, not tokens (`accounting_method: energy`), so the
meter that matters is the subscription's kWh allowance — not a token count and not the
credit balance.

```
[zap] 20.8% · 1.86 kWh left     # allowance USED this period · kWh left   ([zap] = the codicon)
[zap] 20.8%                     # compact (switch in the popover header)
```

One of three sibling chips — [`nw-chip-hermes`](https://github.com/ExperiencesXP/nw-chip-hermes),
[`claude-chip-hermes`](https://github.com/ExperiencesXP/claude-chip-hermes),
[`agy-chip-hermes`](https://github.com/ExperiencesXP/agy-chip-hermes) — that share one chip and
popover kit (see *Shared design* below).

## Two packages, one implementation

| Path | What it is |
|---|---|
| `$HERMES_HOME/plugins/model-providers/neuralwatt/` | Provider profile. `fetch_account_usage` reads `GET /v1/quota` — the **single** quota implementation. Makes `/usage` report the allowance in chat. |
| `$HERMES_HOME/plugins/neuralwatt-quota/` | This package. `dashboard/plugin_api.py` serves `GET /api/plugins/neuralwatt-quota/quota`; `desktop/plugin.js` renders the status-bar chip. |

The dashboard API does not re-implement the fetch: it calls the provider profile's hook
and reads `snapshot.raw` (the decoded provider body Hermes keeps for exactly this). That
is what stops the chip and `/usage` from ever disagreeing. If the provider plugin is
missing, `plugin_api.py` falls back to a direct `GET /v1/quota`.

The API key stays server-side: the renderer only ever sees the normalized payload.

## Data

`GET /v1/quota` → the charged-basis numbers:

| Field | Meaning |
|---|---|
| `subscription.kwh_included` / `kwh_used` / `kwh_remaining` | The allowance meter. `kwh_used` is **charged** kWh (`consumed × pricing_multiplier`, 0.65 for `-flex` models). |
| `subscription.current_period_end` | When the allowance resets. |
| `subscription.in_overage` | Past the plan → billed as overage. |
| `balance.credits_remaining_usd` | Credit balance. At $0, overage accrues as a negative balance (requests pause at −$100). |

**Consumed ≠ charged.** `usage.*.energy_kwh` is physical energy, never discounted;
using it for "how much is left" understates the remaining allowance. This package reads
the charged basis, and the docs' trailing-30-day gap is visible proof: 1.3488 kWh
consumed vs 1.1295 kWh charged.

## Daily free energy

The popover shows the daily allowance, charged usage, eligible models and next reset from
[Neuralwatt’s quota API](https://docs.neuralwatt.com/api/quota#daily-free-energy), in Wh.
It shows the daily balance for eligible pay-as-you-go accounts as well as subscribers.
The provider includes any applicable bonuses in the allowance. A null balance hides the row,
and a cached daily balance is hidden once its reset time passes.

For older responses that omit `daily_free_energy`, the chip can show a labeled estimate
during its configured legacy promo window. Only that estimate uses the by-model usage call
and the optional email-subscriber bonus switch. Set `NEURALWATT_FREE_ENERGY_PROMO=off` to
hide the daily meter.

## Behaviour

- **Refresh**: after every completed turn (gateway `message.complete`) plus a background
  poll. The interval is a setting in the chip's popover — `turn` / `1m` / `2m` / `5m`, the
  same menu as the sibling chips — persisted in plugin storage via `ctx.storage`. Default 1m;
  a stored value the menu no longer offers (the old `30s`) falls back to it. **Now** forces a
  fresh fetch (`force=true`).
- **Compact**: a switch in the popover header shrinks the chip to the headline percentage;
  the full reading stays in the chip's tooltip. Persisted per plugin.
- **Caching**: the endpoint collapses bursts with a 60 s TTL. That is the primary defence,
  not just tidiness — `GET /v1/quota` rate-limits hard (two calls 0.2 s apart return **429**,
  measured), so several surfaces opening at once cost one upstream request and a refetch
  storm can never reach the limiter. A miss charges a cool-off (90 s after a confirmed 429,
  honouring `Retry-After` when it is longer; 30 s after an unexplained miss) during which
  upstream is not touched at all.
- **Failure**: the last good snapshot is served with `stale: true` and the chip shows the
  last real number rather than vanishing. With no snapshot yet, the endpoint reports
  `{available: false, error}` and the chip shows a placeholder — it never invents a number.
- **Percentages are USED**, like the Claude and Antigravity chips (`100 − pct_remaining`; the kWh
  left stays beside it). One formatter for all three: one decimal, a trailing `.0` dropped, two
  decimals near the ends, `<0.01%` / `>99.99%` beyond them — so non-zero usage never prints `0%`
  and a not-quite-spent allowance never prints `100%`.
- **Tone**: amber from 75% used, destructive from 90% or once over the plan — shared with the
  sibling chips.

- **Icon**: a **codicon** (`zap`) rendered through the SDK's `Codicon` component — the app's own
  bundled icon font, so it renders on any machine. The original `U+F140B`
  (`nf-md-lightning_bolt`) showed as tofu: no patched Nerd Font is in the app's font stack, and a
  bare codepoint in a text node never reaches the codicon face (that needs the `.codicon` class).
  Still not an emoji. To go back to a Nerd Font glyph, ship a patched font AND add it to the mono
  fallback chain first.

## Shared design

All three chips render through the same **quota-chip kit** block, duplicated verbatim in each
`desktop/plugin.js` (runtime plugins cannot import each other): the trigger, the popover header
(icon · title · *Compact* switch), uppercase section headings, meters (label · `x% used` · bar ·
reset note), key/value rows, amber/red notes, and the footer (`updated …` · refresh menu · **Now**).
`node scripts/kit-hash.mjs` prints the block's hash — it must match across the three repos, so
change the kit in all three at once.

## Install

```bash
hermes plugins enable neuralwatt-quota      # agent half (plugins.enabled in config.yaml)
```

The desktop half is copied into `$HERMES_HOME/desktop-plugins/neuralwatt-quota/` by the
Electron shell (marker `.hermes-package.json`); reload it with **⌘K → Reload desktop
plugins**.

**It then loads OFF, by design.** A package-marked half is loaded with
`defaultEnabled: false` (`apps/desktop/src/contrib/runtime-loader.ts`), so a unified
package stays installed-but-inert on the desktop side, exactly as its agent half does
(this is the deliberate posture from GHSA-mcfc-hp25-cjv7 — not a bug, and the marker must
not be deleted to dodge it). Turn it on in **Capabilities → Plugins → the row's "Desktop"
half**; the toggle is live, no app restart. Only after that does the chip register.

Requires `HERMES_CUSTOM_NEURALWATT_API_KEY` (the var the `neuralwatt` provider config
declares as `key_env`).

## Not done yet — phase 3: per-request energy

Today the chip is snapshot-driven: it reflects `/v1/quota` at the last poll or turn
boundary. Neuralwatt also returns per-request energy on **every** inference response, as
both body fields and headers:

```
x-energy-remaining: 1.8975958886380604    x-energy-used: 0.4553452878619394
x-energy-included:  2.3529411765          x-subscription-plan: basic
x-request-cost-usd: 0.000000              x-budget-remaining-usd: 0.00
```

```json
{"energy": {"energy_kwh": 0.000015, "energy_joules": 54.0, "avg_power_watts": 45.2,
            "attribution_method": "counter_exact_token_pool_weighted", "attribution_ratio": 0.25}}
```

Hermes currently **discards provider response headers** — no `.headers` read anywhere in
the `chat_completion*` / `client_lifecycle` paths — so those values never reach the app.
Capturing them would let the chip advance on every request with zero polling, and would
expose per-request watts/joules and the attribution method.

That is an upstream change, not a plugin: surface the energy/cost headers (and the
`energy` body object) into the usage payload the desktop already streams
(`session.usage`, which `tokensPerSecondLabel` / `cacheHitLabel` ride), then have the chip
prefer the streamed value and fall back to `/v1/quota`. Worth a PR if the polling latency
ever matters.

## Docs

- Quota: https://portal.neuralwatt.com/docs/api/quota
- Usage & energy: https://portal.neuralwatt.com/docs/api/usage
- Energy methodology (consumed vs charged, attribution): https://portal.neuralwatt.com/docs/energy-methodology
