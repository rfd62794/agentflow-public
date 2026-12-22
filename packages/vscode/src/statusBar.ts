import * as vscode from "vscode";
import { readJson } from "./cli";

export const OFFLINE = "AgentFlow: offline";

export function formatStatus(mode: string, waiting: number, review: number): string {
  const d = waiting === 1 ? "decision" : "decisions";
  return `AgentFlow ${mode} · ${waiting} ${d} waiting · ${review} in Review`;
}

export class StatusBar implements vscode.Disposable {
  private item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 10);
  private timer?: ReturnType<typeof setInterval>;

  constructor(
    private cli: string,
    private cwd: string,
    private pollMs: number,
    private read: typeof readJson = readJson,
  ) {}

  start(): void {
    this.item.show();
    void this.refresh();
    this.timer = setInterval(() => void this.refresh(), this.pollMs);
  }

  async refresh(): Promise<void> {
    try {
      const [powerDoc, decisionsDoc, statusDoc] = await Promise.all([
        this.read("power", this.cli, this.cwd),
        this.read("decisions", this.cli, this.cwd),
        this.read("status", this.cli, this.cwd)]);
      this.item.text = formatStatus(
        String(powerDoc.mode),
        (decisionsDoc.decisions ?? []).length,
        Number(statusDoc.counts?.Review ?? 0));
      this.item.tooltip = `AgentFlow @ ${this.cwd}`;
    } catch {
      this.item.text = OFFLINE;
      this.item.tooltip = `agentflow CLI failed in ${this.cwd}`;
    }
  }

  dispose(): void {
    if (this.timer) clearInterval(this.timer);
    this.item.dispose();
  }
}
