# Currency conversion service

This package keeps an in-memory cache of USD exchange rates and refreshes it on a schedule. Costs stay in USD in every API response; `GET /api/v2/display-settings` returns the rate to the display currency, and clients convert costs for display with it.

## Overview

- **`CurrencyConversionService`** – Holds a thread-safe cache of rates (USD → other currencies). When using the Frankfurter provider, a background thread refreshes on a schedule; when using the static provider, rates are loaded once and no thread runs. Exposes `get_usd_rate(currency)`.
- **Lifecycle** – The service is a singleton (global `CURRENCY_CONVERSION_SERVICE`). The app starts or loads it in FastAPI lifespan via `initialize_currency_conversion_service()` and stops it via `shutdown_currency_conversion_service()` (which calls `stop(timeout=30)` and sets the singleton to `None`). The service subclasses `BaseQueueService` (same as the continuous-eval and agent-polling services); for the static provider no background thread or executor is started, so `stop()` is a no-op.

## Behavior

### Refresh schedule

- **Frankfurter** – A background thread runs: one fetch immediately, then refreshes at **00:00, 06:00, 12:00, 18:00 UTC** every 6 hours.
- **Static** – When `CURRENCY_PROVIDER=static`, rates are loaded once via `load_rates_from_provider()` and **no thread is started**. For air-gapped environments; redeploy to update the rates.
- **Provider** – Chosen by `currency_config.CURRENCY_PROVIDER` (`frankfurter` or `static`). See `src/clients/currency/README.md` for the provider contract.

### Rates

- **`get_usd_rate(currency: str) -> UsdRate`**
  Returns the units of `currency` one USD buys, when it was fetched, and its `RateStatus`:
  - `not_needed` for USD;
  - `configured` for a rate the deployment sets (`CURRENCY_USD_RATES`, `CURRENCY_EXCHANGE_RATE`), which wins over a fetched one;
  - `current` for a fetched rate, or `stale` once a later fetch failed or it is over a day old;
  - `unavailable` when there is no rate. Clients then show costs in USD.

### Readiness

- **`has_rates() -> bool`** – Returns whether the cache has at least one rate (e.g. after the first successful refresh). Useful for tests that wait until the service is ready.

### Thread safety

- The cache is protected by an `RLock`. `get_usd_rate` and `has_rates` are safe to call from any thread while the background thread updates the cache.

## Usage in the app

- **Dependency** – Use `get_currency_conversion_service()` (e.g. via FastAPI `Depends`) to get the singleton. It returns `None` until `initialize_currency_conversion_service()` has been called and is set back to `None` after `shutdown_currency_conversion_service()`. Do not call `start()` in the getter; the thread is started only in lifespan.
- **Lifespan** – In `server.py`, after other init, call `initialize_currency_conversion_service()`. Before the lifespan context exits, call `shutdown_currency_conversion_service()` so the background thread exits cleanly.

## Configuration

See `config.currency_config`. Invalid values fail startup instead of silently falling back to USD.

- **`CURRENCY_DEFAULT_CURRENCY`** – Display currency (e.g. `EUR`) until an admin picks one in the UI or through `POST /api/v2/configuration`, which wins. Must be a `SupportedCurrency` code; unset means `USD`. An empty value fails startup (it used to fall back to `USD`).
- **`CURRENCY_PROVIDER`** – `frankfurter` (default) or `static`. When `static`, no external calls and no background thread.
- **`CURRENCY_USD_RATES`** – Rates from USD as a JSON object, e.g. `{"EUR": 0.92, "GBP": 0.79}`. A rate listed here takes precedence over a fetched one (the provider may still fetch that currency). Engines without internet access list every currency an admin may pick.
- **`CURRENCY_EXCHANGE_RATE`** – Rate from USD to `CURRENCY_DEFAULT_CURRENCY` alone (e.g. `0.92` for EUR); `CURRENCY_USD_RATES` wins for the same currency.
- **`CURRENCY_PROVIDER_API_KEY`** – Optional; Frankfurter does not use it; other providers can.
- **`CURRENCY_SUPPORTED_CURRENCIES`** – Optional JSON list of `SupportedCurrency` codes, e.g. `["EUR", "GBP"]`. Limits both the rates fetched and the currencies admins can pick (`supported_currencies` in `GET /api/v2/configuration`); USD is always offered. Unset offers every supported currency.
- **`CURRENCY_PROVIDER_BASE_URL`** – For Frankfurter (see clients/currency README).

`CURRENCY_PROVIDER`, `CURRENCY_EXCHANGE_RATE`, `CURRENCY_PROVIDER_API_KEY` and `CURRENCY_PROVIDER_BASE_URL` were read from `CURRENCY_CURRENCY_…` names before; those still work.
