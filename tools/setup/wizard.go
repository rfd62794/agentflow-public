package main

import (
	"fmt"
	"path/filepath"
	"strings"
)

// wizardStep runs `uv run agentflow setup`, the interactive first-run
// wizard. It has no flags and reads one stdin line per prompt: we feed it
// exactly three lines - install name, workspace, GitHub owner - then close
// stdin. The remaining prompts (free-model key, MCP registrations) hit
// EOFError and take their defaults (skip the key, default-yes the MCP
// registrations). The wizard writes agentflow.toml, registers tasks, and
// ends with doctor itself; this step just streams its output.
type wizardStep struct{}

func (wizardStep) title() string { return "agentflow setup" }

func (wizardStep) detect(e *env) (bool, error) {
	// The wizard writes agentflow.toml at the repo root; if it exists the
	// wizard already ran (re-running would be safe - it is idempotent -
	// but pointless).
	fi, err := e.sys.Stat(filepath.Join(e.repoDir(), "agentflow.toml"))
	if err != nil {
		return false, nil
	}
	return !fi.IsDir(), nil
}

func (s wizardStep) plan(e *env) []string {
	return []string{
		fmt.Sprintf("%s run agentflow setup  (in %s)", e.argv0("uv", uvStep.fallbacks...), e.repoDir()),
		fmt.Sprintf("stdin: \"%s\" \"%s\" \"%s\" then EOF (name, workspace, owner)", e.cfg.Name, e.cfg.Workspace, e.cfg.Owner),
	}
}

// wizardStdin is exactly the three answers the wizard reads, each
// newline-terminated, then EOF: name, workspace, owner.
func wizardStdin(cfg Config) string {
	return cfg.Name + "\n" + cfg.Workspace + "\n" + cfg.Owner + "\n"
}

func (s wizardStep) run(e *env) error {
	uv, ok := e.find("uv", uvStep.fallbacks...)
	if !ok {
		return fmt.Errorf("uv not found - install it manually: %s", uvStep.manualURL)
	}
	return e.sys.Run(e.repoDir(), strings.NewReader(wizardStdin(e.cfg)), e.out, e.out,
		uv, "run", "agentflow", "setup")
}
