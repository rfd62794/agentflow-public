// Minimal `vscode` API stub for vitest: only the surface the extension's view
// models touch, with message/openExternal calls recorded for assertions.

export enum StatusBarAlignment { Left = 1, Right = 2 }
export enum TreeItemCollapsibleState { None = 0, Collapsed = 1, Expanded = 2 }
export enum DiagnosticSeverity { Error = 0, Warning = 1, Information = 2, Hint = 3 }

export interface Disposable { dispose(): unknown }

export class Position {
  constructor(public line: number, public character: number) {}
}

export class Range {
  start: Position;
  end: Position;
  constructor(sl: number | Position, sc: number | Position, el: number, ec: number) {
    this.start = typeof sl === "number" ? new Position(sl, sc as number) : sl;
    this.end = typeof sc === "object" && !(sc instanceof Position) ? sc : new Position(el, ec);
  }
}

export class Uri {
  private constructor(public fsPath: string, public scheme: string, public str: string) {}
  static file(p: string): Uri { return new Uri(p, "file", `file://${p}`); }
  static parse(s: string): Uri { return new Uri(s, s.split(":")[0], s); }
  toString(): string { return this.str; }
}

export class ThemeIcon {
  constructor(public id: string) {}
}

export class TreeItem {
  command?: { title: string; command: string; arguments?: unknown[] };
  description?: string;
  tooltip?: string;
  iconPath?: ThemeIcon;
  constructor(public label: string, public collapsibleState = TreeItemCollapsibleState.None) {}
}

export class EventEmitter<T = void> {
  private listeners: ((e: T) => void)[] = [];
  readonly event = (fn: (e: T) => void): Disposable => {
    this.listeners.push(fn);
    return { dispose: () => undefined };
  };
  fire(e: T): void { for (const fn of this.listeners) fn(e); }
  dispose(): void { this.listeners = []; }
}

export class Diagnostic {
  source?: string;
  code?: string;
  constructor(public range: Range, public message: string,
              public severity = DiagnosticSeverity.Error) {}
}

export interface DiagnosticCollection extends Disposable {
  set(uri: Uri, diags: Diagnostic[]): void;
  clear(): void;
}

export const opened: unknown[] = [];
export const warnings: string[] = [];
export const infos: string[] = [];
export const executed: { command: string; args: unknown[] }[] = [];

export function resetSpies(): void {
  opened.length = 0;
  warnings.length = 0;
  infos.length = 0;
  executed.length = 0;
}

interface Editor { document: { uri: Uri } }

export const window = {
  activeTextEditor: undefined as Editor | undefined,
  createStatusBarItem: () => ({
    text: "",
    tooltip: "",
    show: () => undefined,
    hide: () => undefined,
    dispose: () => undefined,
  }),
  showWarningMessage: (m: string) => { warnings.push(m); return Promise.resolve(); },
  showInformationMessage: (m: string) => { infos.push(m); return Promise.resolve(); },
  registerTreeDataProvider: () => ({ dispose: () => undefined }),
};

export const languages = {
  createDiagnosticCollection: (): DiagnosticCollection => {
    const entries = new Map<string, Diagnostic[]>();
    return {
      set: (uri: Uri, diags: Diagnostic[]) => entries.set(uri.toString(), diags),
      clear: () => entries.clear(),
      dispose: () => entries.clear(),
    };
  },
};

export const workspace = {
  workspaceFolders: [] as { uri: Uri }[],
  getConfiguration: () => ({ get: <T>(_k: string, d?: T) => d }),
};

export const commands = {
  registerCommand: (command: string, fn: (...a: unknown[]) => unknown) => {
    executed.push({ command, args: [fn] });
    return { dispose: () => undefined };
  },
  executeCommand: (command: string, ...args: unknown[]) => {
    executed.push({ command, args });
    return Promise.resolve();
  },
};

export const env = {
  openExternal: (uri: Uri) => { opened.push(uri); return Promise.resolve(true); },
};
