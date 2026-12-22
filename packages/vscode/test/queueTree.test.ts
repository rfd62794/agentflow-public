import { describe, expect, it } from "vitest";
import { branchTarget, linkActions, QueueRow, QueueTree, visibleRows } from "../src/queueTree";

const row = (over: Partial<QueueRow> = {}): QueueRow => ({
  repo: "AgentFlow",
  file: "Demo_Directive.md",
  status: "Review",
  assigned_to: "devin",
  branch: "directive/demo",
  pr: 12,
  pr_url: "https://github.com/rfd62794/AgentFlow/pull/12",
  worktree: "C:/Github/.worktrees/AgentFlow--demo",
  ...over,
});

describe("visibleRows", () => {
  it("keeps only Review, Blocked and In progress", () => {
    const rows = ["Review", "Blocked", "In progress", "Queued", "Approved", "Done", "Draft"]
      .map((status) => row({ status }));
    expect(visibleRows(rows).map((r) => r.status)).toEqual(["Review", "Blocked", "In progress"]);
  });
});

describe("linkActions", () => {
  it("offers all three actions when every link is present", () => {
    expect(linkActions(row()).map((a) => a.title))
      .toEqual(["Open branch", "Open PR", "Open worktree"]);
  });
  it("hides an action whose JSON link is null", () => {
    expect(linkActions(row({ branch: null, pr_url: null })).map((a) => a.title))
      .toEqual(["Open worktree"]);
    expect(linkActions(row({ worktree: null })).map((a) => a.title))
      .toEqual(["Open branch", "Open PR"]);
    expect(linkActions(row({ branch: null, pr_url: null, worktree: null }))).toEqual([]);
  });
});

describe("branchTarget", () => {
  it("derives the remote tree URL from the PR url", () => {
    expect(branchTarget(row())).toEqual(
      { url: "https://github.com/rfd62794/AgentFlow/tree/directive/demo" });
  });
  it("falls back to the worktree folder when there is no PR url", () => {
    expect(branchTarget(row({ pr_url: null }))).toEqual({ folder: "C:/Github/.worktrees/AgentFlow--demo" });
  });
  it("is null when neither link exists", () => {
    expect(branchTarget(row({ pr_url: null, worktree: null }))).toBeNull();
  });
});

describe("QueueTree", () => {
  const read = async () => ({
    schema: "queue-list/1",
    rows: [row(), row({ file: "B.md", status: "Queued" }), row({ file: "C.md", status: "Blocked" })],
  });

  it("lists only the visible rows at the root", async () => {
    const tree = new QueueTree("agentflow", "/c", read);
    const roots = await tree.getChildren();
    expect(roots.map((n) => n.kind === "row" && n.row.file)).toEqual(
      ["Demo_Directive.md", "C.md"]);
  });

  it("expands a row into its link commands, driven by the JSON links", async () => {
    const tree = new QueueTree("agentflow", "/c", read);
    const [first] = await tree.getChildren();
    const kids = await tree.getChildren(first);
    expect(kids.map((n) => n.kind === "link" && n.action.title))
      .toEqual(["Open branch", "Open PR", "Open worktree"]);
    const linkItem = tree.getTreeItem(kids[1]);
    expect(linkItem.command?.command).toBe("agentflow.openPr");
    expect(linkItem.command?.arguments).toEqual([row().pr_url]);
  });

  it("returns an empty tree when the CLI fails", async () => {
    const tree = new QueueTree("agentflow", "/c", () => Promise.reject(new Error("down")));
    expect(await tree.getChildren()).toEqual([]);
  });
});
