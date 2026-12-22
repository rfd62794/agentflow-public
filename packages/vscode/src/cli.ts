import { execFile } from "node:child_process";

// The --json read-verb contract (docs/CLI_JSON_CONTRACT.md): each verb prints
// one object whose `schema` is "<name>/<int>", and the int bumps on any field
// rename, retype, change of meaning or removal. The ids pinned here must equal
// the `const` each docs/schemas/cli-<name>.schema.json declares - the Python
// manifest test (tests_loop/test_vscode_extension_manifest.py) enforces that.
export const PINNED_SCHEMAS = {
  status: "status/1",
  decisions: "decisions/1",
  power: "power/1",
  "queue-list": "queue-list/1",
} as const;

export type ReadVerb = keyof typeof PINNED_SCHEMAS;

const ARGS: Record<ReadVerb, string[]> = {
  status: ["status", "--json"],
  decisions: ["decisions", "--json"],
  power: ["power", "--json"],
  "queue-list": ["queue", "list", "--json"],
};

export type Exec = (cmd: string, args: string[], cwd: string) => Promise<string>;

// A configured cliPath may carry leading args ("uv run agentflow"): split on
// whitespace (double quotes group a path with spaces), never via a shell.
export function splitCli(cli: string): [string, string[]] {
  const toks = (cli.match(/"[^"]*"|\S+/g) ?? []).map((t) => t.replace(/^"|"$/g, ""));
  return toks.length ? [toks[0], toks.slice(1)] : [cli, []];
}

const runExec = (soft: boolean): Exec => (cli, args, cwd) => {
  const [cmd, lead] = splitCli(cli);
  return new Promise((resolve, reject) =>
    execFile(cmd, [...lead, ...args],
      { cwd, timeout: 30_000, maxBuffer: 8 << 20, windowsHide: true }, (err, out, serr) =>
      err && !(soft && out.trim()) ? reject(new Error(serr || String(err))) : resolve(out)));
};

export const execCli: Exec = runExec(false);
// lint prints its JSON array even when findings make it exit 1; only a bare
// failure (spawn error, usage refusal with empty stdout) rejects.
export const execLint: Exec = runExec(true);

export function checkSchema(verb: ReadVerb, doc: unknown): void {
  const got = String((doc as { schema?: unknown })?.schema ?? "");
  const [name, ver] = got.split("/");
  const [wantName, wantVer] = PINNED_SCHEMAS[verb].split("/");
  if (name !== wantName || ver !== wantVer) {
    throw new Error(`agentflow ${verb}: schema ${got || "<none>"} != pinned ${PINNED_SCHEMAS[verb]}`);
  }
}

export async function readJson(
  verb: ReadVerb, cli: string, cwd: string, exec: Exec = execCli,
): Promise<any> {
  const doc = JSON.parse(await exec(cli, ARGS[verb], cwd));
  checkSchema(verb, doc);
  return doc;
}
