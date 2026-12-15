import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { CostCurrencyField, type CostCurrencyFieldProps } from "./CostCurrencyField";

afterEach(cleanup);

const renderField = (props: Partial<CostCurrencyFieldProps> = {}) =>
  render(
    <CostCurrencyField
      value="EUR"
      savedCurrency="EUR"
      currencies={["USD", "EUR"]}
      canChange
      rateStatus="current"
      rateUpdatedAt="2026-11-26T06:00:00Z"
      onChange={vi.fn()}
      {...props}
    />
  );

describe("CostCurrencyField", () => {
  it("lets org admins pick the currency", () => {
    renderField();

    expect(screen.getByRole("combobox", { name: "Cost currency" })).toBeTruthy();
    expect(screen.queryByTestId("cost-currency-value")).toBeNull();
  });

  it("shows the currency as text to users who can't change it", () => {
    renderField({ canChange: false });

    expect(screen.getByTestId("cost-currency-value").textContent).toBe("EUR · Euro");
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("warns org admins that a stale rate is in use, with its date", () => {
    renderField({ rateStatus: "stale" });

    expect(screen.getByTestId("cost-currency-rate-warning").textContent).toContain("Costs use the rate from Nov 26, 2026.");
    expect(screen.getByTestId("cost-currency-offline-rates-hint")).toBeTruthy();
  });

  it("warns org admins that costs fall back to USD without a rate", () => {
    renderField({ rateStatus: "unavailable", rateUpdatedAt: null });

    expect(screen.getByTestId("cost-currency-rate-warning").textContent).toContain(
      "No exchange rate is available for EUR, so costs are shown in USD."
    );
  });

  it.each([
    ["a rate the deployment sets", { rateStatus: "configured" as const }],
    ["a stale rate to users who can't change the currency", { rateStatus: "stale" as const, canChange: false }],
  ])("doesn't warn about %s", (_, props) => {
    renderField(props);

    expect(screen.queryByTestId("cost-currency-rate-warning")).toBeNull();
  });
});
