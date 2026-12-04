import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { UserSettingsModal } from "./UserSettingsModal";

// Auto-cleanup only registers under vitest `globals: true`, which this project does
// not set, so renders would otherwise stack in one document across tests.
afterEach(cleanup);

const baseProps = {
  open: true,
  onClose: vi.fn(),
  onSave: vi.fn(),
  chatbotEnabled: true,
  initialSettings: {
    timezone: "UTC",
    use24Hour: false,
    enableChatbot: true,
    blacklistEndpoints: [],
  },
};

// A stable array: the default [] is a new one each render, which re-runs the
// reset-on-open effect and would undo a change made in the test.
const RETENTION_DAYS = [90];

const COST_CURRENCY = {
  savedCurrency: "USD",
  currencies: ["USD", "EUR"] as const,
  canChange: true,
  rateStatus: "not_needed" as const,
  rateUpdatedAt: null,
};

describe("UserSettingsModal", () => {
  it("shows the default model with no model picker", () => {
    const onOpenModelProviders = vi.fn();
    render(<UserSettingsModal {...baseProps} defaultModelLabel="openai · gpt-4.1-mini" onOpenModelProviders={onOpenModelProviders} />);

    expect(screen.getByText("openai · gpt-4.1-mini")).toBeTruthy();
    expect(screen.queryByLabelText("Model Provider")).toBeNull();
    expect(screen.queryByLabelText("Model Name")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    expect(onOpenModelProviders).toHaveBeenCalled();
  });

  it("warns when no default model is set and links to Model Providers", () => {
    const onOpenModelProviders = vi.fn();
    render(<UserSettingsModal {...baseProps} defaultModelLabel={null} onOpenModelProviders={onOpenModelProviders} />);

    expect(screen.getByText(/No default model is set/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Set default" }));
    expect(onOpenModelProviders).toHaveBeenCalled();
  });

  it("saves the AI Assistant toggle", () => {
    const onSave = vi.fn();
    render(<UserSettingsModal {...baseProps} onSave={onSave} defaultModelLabel="openai · gpt-4.1-mini" allowedTraceRetentionDays={RETENTION_DAYS} />);

    fireEvent.click(screen.getByLabelText("Enable AI Assistant"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ enableChatbot: false }));
  });

  it("shows the default model status when the AI Assistant is off on the server", () => {
    render(<UserSettingsModal {...baseProps} chatbotEnabled={false} defaultModelLabel={null} />);

    expect(screen.queryByLabelText("Generate insights")).toBeNull();
    expect(screen.queryByLabelText("Enable AI Assistant")).toBeNull();
    expect(screen.getByText(/No default model is set/)).toBeTruthy();
  });

  it("saves a newly picked cost currency", () => {
    const onSave = vi.fn();
    render(
      <UserSettingsModal
        {...baseProps}
        onSave={onSave}
        traceRetentionEnabled
        allowedTraceRetentionDays={RETENTION_DAYS}
        costCurrency={COST_CURRENCY}
      />
    );

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Cost currency" }));
    fireEvent.click(within(screen.getByRole("listbox")).getByText("EUR · Euro"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ defaultCurrency: "EUR" }));
  });

  it("leaves the cost currency out of the save when it didn't change", () => {
    const onSave = vi.fn();
    render(
      <UserSettingsModal
        {...baseProps}
        onSave={onSave}
        traceRetentionEnabled
        allowedTraceRetentionDays={RETENTION_DAYS}
        costCurrency={COST_CURRENCY}
      />
    );

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ defaultCurrency: undefined }));
  });

  it("hides the cost currency without the engine configuration", () => {
    render(<UserSettingsModal {...baseProps} allowedTraceRetentionDays={RETENTION_DAYS} costCurrency={COST_CURRENCY} />);

    expect(screen.queryByTestId("cost-currency")).toBeNull();
  });

  it("keeps a picked cost currency when other settings reload while open", () => {
    const onSave = vi.fn();
    const props = { ...baseProps, onSave, traceRetentionEnabled: true, allowedTraceRetentionDays: RETENTION_DAYS, costCurrency: COST_CURRENCY };
    const { rerender } = render(<UserSettingsModal {...props} />);

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Cost currency" }));
    fireEvent.click(within(screen.getByRole("listbox")).getByText("EUR · Euro"));
    rerender(<UserSettingsModal {...props} initialSettings={{ ...baseProps.initialSettings, blacklistEndpoints: [] }} />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ defaultCurrency: "EUR" }));
  });

  it("forgets an unsaved cost currency when reopened", () => {
    const onSave = vi.fn();
    const props = { ...baseProps, onSave, traceRetentionEnabled: true, allowedTraceRetentionDays: RETENTION_DAYS, costCurrency: COST_CURRENCY };
    const { rerender } = render(<UserSettingsModal {...props} />);

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Cost currency" }));
    fireEvent.click(within(screen.getByRole("listbox")).getByText("EUR · Euro"));
    rerender(<UserSettingsModal {...props} open={false} />);
    rerender(<UserSettingsModal {...props} open />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ defaultCurrency: undefined }));
  });
});
