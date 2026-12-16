import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: { me: { roles: ["ORG-ADMIN"] }, isTenant: false } as { me: { roles: string[] } | null; isTenant: boolean },
  rateStatus: "stale",
}));

vi.mock("@/contexts/AuthContext", () => ({ useAuth: () => mocks.auth }));
vi.mock("@/contexts/DisplaySettingsContext", () => ({ useDisplaySettings: () => ({ rateStatus: mocks.rateStatus }) }));

import { useCanChangeCostCurrency, useCurrencyRateNeedsAttention } from "./costCurrency";

describe("cost currency access", () => {
  beforeEach(() => {
    mocks.auth = { me: { roles: ["ORG-ADMIN"] }, isTenant: false };
    mocks.rateStatus = "stale";
  });

  it.each([
    ["an org admin", ["ORG-ADMIN"], false, true],
    ["an org auditor", ["ORG-AUDITOR"], false, false],
    ["a task admin", ["TASK-ADMIN"], false, false],
    ["a tenant user, even with the admin role", ["ORG-ADMIN", "TENANT-USER"], true, false],
  ])("lets %s change it: %s", (_, roles, isTenant, expected) => {
    mocks.auth = { me: { roles }, isTenant };

    expect(renderHook(() => useCanChangeCostCurrency()).result.current).toBe(expected);
  });

  it.each([
    ["stale", true],
    ["unavailable", true],
    ["current", false],
    ["configured", false],
    ["not_needed", false],
  ])("tells admins about a %s rate: %s", (status, expected) => {
    mocks.rateStatus = status;

    expect(renderHook(() => useCurrencyRateNeedsAttention()).result.current).toBe(expected);
  });

  it("tells no one else about a stale rate", () => {
    mocks.auth = { me: { roles: ["ORG-AUDITOR"] }, isTenant: false };

    expect(renderHook(() => useCurrencyRateNeedsAttention()).result.current).toBe(false);
  });
});
