package main

import (
	"io"
	"path/filepath"
	"strings"
	"testing"
)

func wizardCfg() Config {
	return Config{
		Name:      "newcomer",
		Workspace: `C:\Github`,
		Owner:     "someowner",
		RepoURL:   "https://github.com/rfd62794/AgentFlow.git",
	}
}

func TestWizardStdinIsExactlyThreeLines(t *testing.T) {
	in := wizardStdin(wizardCfg())
	want := "newcomer\n" + `C:\Github` + "\nsomeowner\n"
	if in != want {
		t.Fatalf("stdin = %q, want %q", in, want)
	}
	// Three newline-terminated lines, then EOF - the wizard's later prompts
	// (model key, MCP registrations) hit EOFError and take their defaults.
	if strings.Count(in, "\n") != 3 {
		t.Fatalf("stdin must be exactly 3 lines, got %q", in)
	}
}

func TestWizardDetectsExistingToml(t *testing.T) {
	f := newFake()
	e := newEnv(wizardCfg(), f, io.Discard)
	f.files[filepath.Join(e.repoDir(), "agentflow.toml")] = []byte("[install]")
	ok, err := wizardStep{}.detect(e)
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if !ok {
		t.Fatal("existing agentflow.toml should mark the wizard as already run")
	}
}

func TestWizardRunsSetupWithStdin(t *testing.T) {
	f := newFake()
	f.onPath["uv"] = true
	e := newEnv(wizardCfg(), f, io.Discard)
	if err := (wizardStep{}).run(e); err != nil {
		t.Fatalf("run: %v", err)
	}
	if len(f.runs) != 1 {
		t.Fatalf("runs = %v", runLines(f))
	}
	if got := runLines(f)[0]; got != "uv run agentflow setup" {
		t.Fatalf("argv = %q", got)
	}
	if f.runs[0].dir != e.repoDir() {
		t.Fatalf("should run in the repo dir, ran in %q", f.runs[0].dir)
	}
	if f.runs[0].stdin != wizardStdin(wizardCfg()) {
		t.Fatalf("stdin = %q", f.runs[0].stdin)
	}
}

func TestWizardNeedsUv(t *testing.T) {
	err := (wizardStep{}).run(newEnv(wizardCfg(), newFake(), io.Discard))
	if err == nil || !strings.Contains(err.Error(), "uv not found") {
		t.Fatalf("expected uv-missing error, got: %v", err)
	}
}
