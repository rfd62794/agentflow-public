import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// The `vscode` module only exists inside an editor host, so tests resolve it to
// the local stub. That keeps the view-model tests in plain Node under vitest.
export default defineConfig({
  test: { include: ["test/*.test.ts"] },
  resolve: {
    alias: {
      vscode: fileURLToPath(new URL("./test/vscode-stub.ts", import.meta.url)),
    },
  },
});
