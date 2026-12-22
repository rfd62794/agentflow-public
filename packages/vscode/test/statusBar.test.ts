import { describe, expect, it } from "vitest";
import { formatStatus, OFFLINE, StatusBar } from "../src/statusBar";
import type { ReadVerb } from "../src/cli";

describe("formatStatus", () => {
  it("shows power mode, waiting decisions and the Review count", () => {
    expect(formatStatus("max", 2, 3)).toBe("AgentFlow max · 2 decisions waiting · 3 in Review");
    expect(formatStatus("low", 1, 0)).toBe("AgentFlow low · 1 decision waiting · 0 in Review");
  });
});

describe("StatusBar.refresh", () => {
  const docs: Partial<Record<ReadVerb, unknown>> = {
    power: { schema: "power/1", mode: "low" },
    decisions: { schema: "decisions/1", decisions: [{}, {}, {}] },
    status: { schema: "status/1", counts: { Review: 2, Blocked: 1 } },
  };
  const itemText = (bar: StatusBar): string =>
    (bar as unknown as { item: { text: string } }).item.text;

  it("composes the item text from the three reads", async () => {
    const bar = new StatusBar("agentflow", "/checkout", 60_000,
      (verb: ReadVerb) => Promise.resolve(docs[verb]));
    await bar.refresh();
    expect(itemText(bar)).toBe("AgentFlow low · 3 decisions waiting · 2 in Review");
    bar.dispose();
  });

  it("shows AgentFlow: offline when the CLI fails", async () => {
    const bar = new StatusBar("agentflow", "/checkout", 60_000,
      () => Promise.reject(new Error("spawn agentflow ENOENT")));
    await bar.refresh();
    expect(itemText(bar)).toBe(OFFLINE);
    bar.dispose();
  });
});
