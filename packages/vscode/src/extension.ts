import * as vscode from "vscode";
import { LanguageClient } from "vscode-languageclient/node";
import { lintActive } from "./lintCommand";
import { startLsp } from "./lsp";
import { branchTarget, QueueRow, QueueTree } from "./queueTree";
import { StatusBar } from "./statusBar";

let lsp: LanguageClient | undefined;

function openTarget(t: { url: string } | { folder: string } | null): void {
  if (!t) {
    void vscode.window.showWarningMessage("AgentFlow: no link to open");
  } else if ("url" in t) {
    void vscode.env.openExternal(vscode.Uri.parse(t.url));
  } else {
    void vscode.commands.executeCommand("vscode.openFolder", vscode.Uri.file(t.folder), true);
  }
}

export function activate(ctx: vscode.ExtensionContext): void {
  const cfg = vscode.workspace.getConfiguration("agentflow");
  const cli = cfg.get<string>("cliPath") || "agentflow";
  const checkout = cfg.get<string>("checkout")
    || vscode.workspace.workspaceFolders?.[0]?.uri.fsPath
    || ".";
  const pollMs = Math.max(5, cfg.get<number>("pollSeconds") ?? 60) * 1000;

  const bar = new StatusBar(cli, checkout, pollMs);
  bar.start();
  const tree = new QueueTree(cli, checkout);
  const diags = vscode.languages.createDiagnosticCollection("agentflow");

  ctx.subscriptions.push(
    bar,
    diags,
    vscode.window.registerTreeDataProvider("agentflow.queue", tree),
    vscode.commands.registerCommand("agentflow.lintActive", () => lintActive(cli, checkout, diags)),
    vscode.commands.registerCommand("agentflow.openBranch", (row: QueueRow) => openTarget(branchTarget(row))),
    vscode.commands.registerCommand("agentflow.openPr", (url: string) => openTarget({ url })),
    vscode.commands.registerCommand("agentflow.openWorktree", (path: string) => openTarget({ folder: path })),
  );

  lsp = startLsp(cli, checkout);
}

export async function deactivate(): Promise<void> {
  await lsp?.stop();
}
