import * as vscode from "vscode";
import { execLint, Exec } from "./cli";

interface Finding { code: string; message: string; level: string; line: number | null }
interface LintResult { path: string; findings: Finding[] }

export function isDirectiveFile(fsPath: string): boolean {
  return /docs[\\/]directives[\\/][^\\/]+\.md$/i.test(fsPath);
}

export function toDiagnostics(r: LintResult): [vscode.Uri, vscode.Diagnostic[]] {
  const diags = r.findings.map((f) => {
    const line = Math.max(0, (f.line ?? 1) - 1);
    const d = new vscode.Diagnostic(
      new vscode.Range(line, 0, line, 0),
      `[${f.code}] ${f.message}`,
      f.level === "warning" ? vscode.DiagnosticSeverity.Warning : vscode.DiagnosticSeverity.Error);
    d.source = "agentflow lint";
    return d;
  });
  return [vscode.Uri.file(r.path), diags];
}

// `agentflow lint --dispatch <file> --json` runs from the configured checkout so
// it resolves the install's agentflow.toml - never from the file's worktree.
export async function lintActive(
  cli: string,
  checkout: string,
  out: vscode.DiagnosticCollection,
  exec: Exec = execLint,
): Promise<void> {
  const ed = vscode.window.activeTextEditor;
  if (!ed) {
    void vscode.window.showWarningMessage("AgentFlow: no active file to lint");
    return;
  }
  const file = ed.document.uri.fsPath;
  if (!isDirectiveFile(file)) {
    void vscode.window.showWarningMessage("AgentFlow: active file is not under docs/directives");
  }
  try {
    const results = JSON.parse(await exec(cli, ["lint", "--dispatch", file, "--json"], checkout)) as LintResult[];
    out.clear();
    for (const r of results) out.set(...toDiagnostics(r));
    if (!results.some((r) => r.findings.length)) {
      void vscode.window.showInformationMessage("AgentFlow: lint clean");
    }
  } catch (e) {
    void vscode.window.showWarningMessage(`AgentFlow lint failed: ${e instanceof Error ? e.message : e}`);
  }
}
