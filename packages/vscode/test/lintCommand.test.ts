import { beforeEach, describe, expect, it } from "vitest";
import { DiagnosticSeverity, languages, resetSpies, Uri, warnings, window } from "vscode";
import { isDirectiveFile, lintActive, toDiagnostics } from "../src/lintCommand";
import type { Exec } from "../src/cli";

const FILE = "C:/Github/AgentFlow/docs/directives/Demo_Directive.md";
const RESULTS = [{
  path: FILE,
  findings: [
    { code: "no-verify", message: "no Verification section", level: "error", line: 12 },
    { code: "size", message: "size tag missing", level: "warning", line: null },
  ],
}];

const okExec: Exec = async () => JSON.stringify(RESULTS);

beforeEach(() => {
  resetSpies();
  window.activeTextEditor = { document: { uri: Uri.file(FILE) } };
});

describe("isDirectiveFile", () => {
  it("matches docs/directives/*.md on either separator", () => {
    expect(isDirectiveFile(FILE)).toBe(true);
    expect(isDirectiveFile("docs\\directives\\x.md")).toBe(true);
    expect(isDirectiveFile("C:/repo/packages/loop/x.ts")).toBe(false);
    expect(isDirectiveFile("C:/repo/docs/notes/x.md")).toBe(false);
  });
});

describe("toDiagnostics", () => {
  it("maps findings to severities and 0-based lines", () => {
    const [uri, diags] = toDiagnostics(RESULTS[0]);
    expect(uri.fsPath).toBe(FILE);
    expect(diags[0].severity).toBe(DiagnosticSeverity.Error);
    expect(diags[0].range.start.line).toBe(11);
    expect(diags[1].severity).toBe(DiagnosticSeverity.Warning);
    expect(diags[1].range.start.line).toBe(0);
    expect(diags[0].message).toBe("[no-verify] no Verification section");
  });
});

describe("lintActive", () => {
  it("runs lint --dispatch <file> --json from the configured checkout", async () => {
    let seen: { args?: string[]; cwd?: string } = {};
    const exec: Exec = async (_c, args, cwd) => (seen = { args, cwd }, JSON.stringify(RESULTS));
    const coll = languages.createDiagnosticCollection();
    await lintActive("agentflow", "C:/Github/AgentFlow", coll, exec);
    expect(seen.args).toEqual(["lint", "--dispatch", FILE, "--json"]);
    expect(seen.cwd).toBe("C:/Github/AgentFlow");
  });

  it("warns when the active file is outside docs/directives", async () => {
    window.activeTextEditor = { document: { uri: Uri.file("C:/repo/src/x.ts") } };
    await lintActive("agentflow", "/c", languages.createDiagnosticCollection(), okExec);
    expect(warnings.some((m) => m.includes("docs/directives"))).toBe(true);
  });

  it("warns and shells out nothing when there is no active editor", async () => {
    window.activeTextEditor = undefined;
    let ran = false;
    const exec: Exec = async () => (ran = true, "[]");
    await lintActive("agentflow", "/c", languages.createDiagnosticCollection(), exec);
    expect(ran).toBe(false);
    expect(warnings).toHaveLength(1);
  });

  it("surfaces a CLI failure as a warning, not a throw", async () => {
    const exec: Exec = async () => { throw new Error("spawn ENOENT"); };
    await lintActive("agentflow", "/c", languages.createDiagnosticCollection(), exec);
    expect(warnings.some((m) => m.includes("ENOENT"))).toBe(true);
  });
});
