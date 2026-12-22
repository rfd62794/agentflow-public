import { LanguageClient, ServerOptions } from "vscode-languageclient/node";
import { splitCli } from "./cli";

// The stdio lint server runs from the configured checkout so it resolves the
// install's agentflow.toml - never from the file's own worktree.
export function startLsp(cli: string, checkout: string): LanguageClient {
  const [command, lead] = splitCli(cli);
  const server: ServerOptions = { command, args: [...lead, "lsp"], options: { cwd: checkout } };
  const client = new LanguageClient("agentflowLint", "AgentFlow directive lint", server, {
    documentSelector: [{ scheme: "file", pattern: "**/docs/directives/*.md" }],
  });
  void client.start();
  return client;
}
