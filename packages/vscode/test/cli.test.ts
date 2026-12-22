import { describe, expect, it, vi } from "vitest";

const execFileMock = vi.hoisted(() => vi.fn());
vi.mock("node:child_process", () => ({ execFile: execFileMock }));

import { checkSchema, execCli, PINNED_SCHEMAS, readJson, splitCli, type Exec } from "../src/cli";

const ok = (schema: string): Exec => async () => JSON.stringify({ schema });

describe("readJson", () => {
  it("runs the --json form of each read verb", async () => {
    const calls: string[][] = [];
    for (const verb of Object.keys(PINNED_SCHEMAS) as (keyof typeof PINNED_SCHEMAS)[]) {
      const capture: Exec = async (_c, args) =>
        (calls.push(args), JSON.stringify({ schema: PINNED_SCHEMAS[verb] }));
      await readJson(verb, "agentflow", "/checkout", capture);
    }
    expect(calls).toHaveLength(Object.keys(PINNED_SCHEMAS).length);
    for (const args of calls) {
      expect(args[args.length - 1]).toBe("--json");
      for (const tok of args.slice(0, -1)) expect(tok).not.toMatch(/^-/);
    }
    expect(calls.map((a) => a[0])).toEqual(
      expect.arrayContaining(["status", "decisions", "power", "queue"]));
  });

  it("propagates a CLI failure", async () => {
    const exec: Exec = async () => { throw new Error("spawn agentflow ENOENT"); };
    await expect(readJson("status", "agentflow", "/c", exec)).rejects.toThrow(/ENOENT/);
  });

  it("rejects unparseable output", async () => {
    const exec: Exec = async () => "not json";
    await expect(readJson("decisions", "agentflow", "/c", exec)).rejects.toThrow();
  });
});

describe("checkSchema", () => {
  it("accepts the pinned id", () => {
    for (const [verb, id] of Object.entries(PINNED_SCHEMAS)) {
      expect(() => checkSchema(verb as keyof typeof PINNED_SCHEMAS, { schema: id })).not.toThrow();
    }
  });
  it("rejects a bumped major", () => {
    expect(() => checkSchema("queue-list", { schema: "queue-list/2" })).toThrow(/queue-list\/2/);
  });
  it("rejects a different name or a missing schema", () => {
    expect(() => checkSchema("status", { schema: "other/1" })).toThrow();
    expect(() => checkSchema("status", {})).toThrow();
  });
  it("rejects through readJson", async () => {
    await expect(readJson("power", "agentflow", "/c", ok("power/9"))).rejects.toThrow(/power\/9/);
  });
});

describe("splitCli", () => {
  it("splits a multi-word cliPath into command and leading args", () => {
    expect(splitCli("uv run agentflow")).toEqual(["uv", ["run", "agentflow"]]);
    expect(splitCli("agentflow")).toEqual(["agentflow", []]);
    expect(splitCli('"C:\\Program Files\\af\\agentflow.exe" --x')).toEqual(
      ["C:\\Program Files\\af\\agentflow.exe", ["--x"]]);
  });
});

describe("execCli", () => {
  it("hides the console window and passes leading args without a shell", async () => {
    execFileMock.mockImplementation((_c, _a, _o, cb) => cb(null, "{}", ""));
    await execCli("uv run agentflow", ["status", "--json"], "/c");
    const [cmd, args, opts] = execFileMock.mock.calls[0];
    expect(cmd).toBe("uv");
    expect(args).toEqual(["run", "agentflow", "status", "--json"]);
    expect(opts.windowsHide).toBe(true);
    expect(opts.shell).toBeUndefined();
  });
});
