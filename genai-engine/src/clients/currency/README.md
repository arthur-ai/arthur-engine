# Currency rate providers

This package defines the abstraction for fetching exchange rates and provides the Frankfurter implementation. It is used by the currency conversion service to obtain USD-based rates for display in a user’s preferred currency.

## Overview

- **`ABCCurrencyRateProvider`** – Abstract base class. Implement this to plug in a new data source (e.g. another API or a test double).
- **`FrankfurterCurrencyRateProvider`** – Fetches rates from the [Frankfurter API](https://www.frankfurter.app/docs/) (default: `https://api.frankfurter.dev`). No API key required.
- **`StaticCurrencyRateProvider`** – Returns the rates the deployment sets (`CURRENCY_USD_RATES`, and `CURRENCY_EXCHANGE_RATE` for `CURRENCY_DEFAULT_CURRENCY`). For air-gapped environments; no network. Redeploy to update the rates.

## Provider contract

Implementations must provide:

```python
def fetch_rates(self, base_currency: str) -> dict[str, float]:
```

- **`base_currency`** – ISO 4217 code (e.g. `"USD"`).
- **Returns** – Map of currency code → rate (amount per 1 unit of base). Example: `{"EUR": 0.92, "GBP": 0.79}` means 1 USD = 0.92 EUR.
- **Errors** – Raise on network/HTTP/parse failures so the service can keep the previous cache and fall back to USD.

## Frankfurter provider

- **Config** – Uses `config.currency_config.CurrencyConfig`:
  - `CURRENCY_PROVIDER_BASE_URL` – API base (default `https://api.frankfurter.dev`). Override for self-hosted or tests.
  - `CURRENCY_SUPPORTED_CURRENCIES` – Optional list of `SupportedCurrency` codes (e.g. `["EUR", "GBP"]`). When set, requests only those symbols, and admins can pick only those and USD; when unset, uses all rates returned by the API.
- **API** – `GET {base_url}/v1/latest?base=USD` (and optional `symbols=...`). Response `rates` is parsed; non-numeric entries are skipped. For base USD, `USD: 1.0` is always included in the result.
- **Timeout** – HTTP request timeout (default 5 seconds). Exceptions propagate to the caller.
- **API key** – Config has optional `CURRENCY_PROVIDER_API_KEY`; Frankfurter does not use it. Other providers (e.g. Open Exchange Rates) can read it.

## Static provider

- **Config** – Uses `CurrencyConfig.configured_usd_rates()`: every rate in `CURRENCY_USD_RATES` (e.g. `{"EUR": 0.92, "GBP": 0.79}`), plus `CURRENCY_EXCHANGE_RATE` for `CURRENCY_DEFAULT_CURRENCY` unless `CURRENCY_USD_RATES` already sets it. No network; always returns the same dict.
- **Use case** – Air-gapped deployments; set `CURRENCY_PROVIDER=static` and list in `CURRENCY_USD_RATES` every currency an admin may pick. A currency without a rate is shown as unavailable, and costs stay in USD. No background thread is started when using the static provider.

## Adding another provider

1. Add a new module (e.g. `other_provider.py`) and implement `ABCCurrencyRateProvider.fetch_rates(base_currency) -> dict[str, float]`.
2. In the service (or config), choose the provider (e.g. by env or feature flag) and pass it to `CurrencyConversionService.start(provider)`.

No changes are required in the service’s cache or conversion logic; it only calls `fetch_rates("USD")` and uses the returned dict.
