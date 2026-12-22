import * as vscode from "vscode";
import { readJson } from "./cli";

export interface QueueRow {
  repo: string;
  file: string;
  status: string;
  assigned_to: string | null;
  branch: string | null;
  pr: number | null;
  pr_url: string | null;
  worktree: string | null;
}

const SHOWN = new Set(["Review", "Blocked", "In progress"]);
export const visibleRows = (rows: QueueRow[]): QueueRow[] => rows.filter((r) => SHOWN.has(r.status));

// Where "Open branch" points: the remote's tree page when pr_url names the repo,
// else the row's worktree folder; null when neither link exists.
export function branchTarget(row: QueueRow): { url: string } | { folder: string } | null {
  if (row.pr_url) return { url: `${row.pr_url.replace(/\/pull\/\d+.*$/, "")}/tree/${row.branch}` };
  if (row.worktree) return { folder: row.worktree };
  return null;
}

export interface LinkAction { title: string; command: string; arg: unknown }

// A null link hides its action - visibility is driven only by the JSON fields.
export function linkActions(row: QueueRow): LinkAction[] {
  const out: LinkAction[] = [];
  if (row.branch) out.push({ title: "Open branch", command: "agentflow.openBranch", arg: row });
  if (row.pr_url) out.push({ title: "Open PR", command: "agentflow.openPr", arg: row.pr_url });
  if (row.worktree) out.push({ title: "Open worktree", command: "agentflow.openWorktree", arg: row.worktree });
  return out;
}

type Node = { kind: "row"; row: QueueRow } | { kind: "link"; action: LinkAction };

export class QueueTree implements vscode.TreeDataProvider<Node> {
  private changed = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.changed.event;

  constructor(private cli: string, private cwd: string, private read: typeof readJson = readJson) {}

  refresh(): void {
    this.changed.fire();
  }

  async getChildren(el?: Node): Promise<Node[]> {
    if (el?.kind === "row") return linkActions(el.row).map((action) => ({ kind: "link", action }));
    if (el) return [];
    try {
      const doc = await this.read("queue-list", this.cli, this.cwd);
      return visibleRows((doc.rows ?? []) as QueueRow[]).map((row) => ({ kind: "row", row }));
    } catch {
      return []; // an offline CLI leaves an empty tree, not an error popup
    }
  }

  getTreeItem(el: Node): vscode.TreeItem {
    if (el.kind === "link") {
      const item = new vscode.TreeItem(el.action.title, vscode.TreeItemCollapsibleState.None);
      item.command = { title: el.action.title, command: el.action.command, arguments: [el.action.arg] };
      return item;
    }
    const { row } = el;
    const item = new vscode.TreeItem(`${row.repo}/${row.file}`, vscode.TreeItemCollapsibleState.Collapsed);
    item.description = row.status;
    item.tooltip = `${row.status} · ${row.assigned_to ?? "unassigned"}`
      + (row.pr ? ` · PR #${row.pr}` : "");
    return item;
  }
}
