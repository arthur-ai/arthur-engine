import { convertUsd, type DisplayCurrency, getLocaleForCurrency } from "@arthur/shared-components";

export const formatNumber = (num: number): string => {
  if (num >= 1000000) {
    return `${(num / 1000000).toFixed(1)}M`;
  }
  if (num >= 1000) {
    return `${(num / 1000).toFixed(1)}K`;
  }
  return num.toString();
};

function getCurrencySymbol(currencyCode: string): string {
  const code = currencyCode || "USD";
  const parts = new Intl.NumberFormat(getLocaleForCurrency(code), {
    style: "currency",
    currency: code,
  }).formatToParts(0);
  return parts.find((p) => p.type === "currency")?.value ?? "$";
}

export const formatCostAxisValue = (valueUsd: number, currency: DisplayCurrency): string => {
  const value = convertUsd(valueUsd, currency);
  const symbol = getCurrencySymbol(currency.code);
  if (value >= 1000) {
    return `${symbol}${(value / 1000).toFixed(1)}K`;
  }
  if (value >= 0.01) {
    return `${symbol}${value.toFixed(2)}`;
  }
  if (value >= 0.001) {
    return `${symbol}${value.toFixed(3)}`;
  }
  if (value >= 0.0001) {
    return `${symbol}${value.toFixed(4)}`;
  }
  if (value >= 0.00001) {
    return `${symbol}${value.toFixed(5)}`;
  }
  if (value === 0) {
    return `${symbol}0`;
  }
  return `${symbol}${value.toExponential(1)}`;
};

export const formatPercentValue = (value: number): string => {
  return `${value.toFixed(1)}%`;
};

export const formatXLabel = (date: Date, xLabelFormat: "time" | "date", timezone: string = "UTC"): string => {
  const options: Intl.DateTimeFormatOptions = { timeZone: timezone };
  switch (xLabelFormat) {
    case "time":
      return date.toLocaleTimeString("en-US", { ...options, hour: "numeric", minute: "2-digit", hour12: true });
    case "date":
      return date.toLocaleDateString("en-US", { ...options, month: "short", day: "numeric" });
    default:
      return "";
  }
};
