import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { defaultOutputFormat } from "./outputFormat";
import OutputFormatFields from "./OutputFormatFields";

describe("OutputFormatFields", () => {
  it("starts a choice verdict with one passing and one failing option", () => {
    const onChange = vi.fn();
    render(<OutputFormatFields value={defaultOutputFormat("binary")} onChange={onChange} />);

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Verdict type" }));
    fireEvent.click(within(screen.getByRole("listbox")).getByRole("option", { name: "Choice" }));

    expect(onChange).toHaveBeenCalledWith(defaultOutputFormat("choice"));
  });

  it("adds a choice option that fails by default", () => {
    const onChange = vi.fn();
    render(<OutputFormatFields value={defaultOutputFormat("choice")} onChange={onChange} />);

    fireEvent.click(screen.getByRole("button", { name: "Add option" }));

    expect(onChange).toHaveBeenCalledWith({
      type: "choice",
      options: [
        { name: "", description: "", passes: true },
        { name: "", description: "", passes: false },
        { name: "", description: "", passes: false },
      ],
    });
  });

  it("keeps at least two score levels", () => {
    render(<OutputFormatFields value={{ type: "score", levels: ["low", "high"], pass_threshold: 1 }} onChange={vi.fn()} />);

    expect((screen.getByRole("button", { name: "Remove level 0" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("treats a cleared score threshold as missing, not 0", () => {
    const onChange = vi.fn();
    const score = { type: "score" as const, levels: ["low", "high"], pass_threshold: 1 };
    const { rerender } = render(<OutputFormatFields value={score} onChange={onChange} />);

    fireEvent.change(screen.getByLabelText("Pass threshold"), { target: { value: "" } });
    const cleared = onChange.mock.calls[0][0];
    rerender(<OutputFormatFields value={cleared} onChange={onChange} />);

    expect((screen.getByLabelText("Pass threshold") as HTMLInputElement).value).toBe("");
    expect(screen.getByText("The pass threshold must be between 0 and 1.")).toBeTruthy();
  });

  it("says what is missing", () => {
    render(<OutputFormatFields value={defaultOutputFormat("score")} onChange={vi.fn()} />);

    expect(screen.getByText("Every level needs a description.")).toBeTruthy();
  });
});
