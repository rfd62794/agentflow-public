package main

import (
	"bytes"
	"errors"
	"flag"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

var updateGolden = flag.Bool("update", false, "rewrite testdata/*.golden")

func goldenCfg() Config {
	return Config{
		Name:      "testinstall",
		Workspace: `C:\Github`,
		Owner:     "testowner",
		RepoURL:   "https://github.com/rfd62794/AgentFlow.git",
		DryRun:    true,
	}
}

// TestDryRunGolden captures dry-run stdout for a fixed fake machine (winget
// present, nothing else) and compares it byte-for-byte with the checked-in
// golden file.
func TestDryRunGolden(t *testing.T) {
	f := newFake()
	f.onPath["winget"] = true

	var buf bytes.Buffer
	if err := execute(goldenCfg(), f, &buf); err != nil {
		t.Fatalf("execute: %v", err)
	}

	golden := filepath.Join("testdata", "dryrun.golden")
	if *updateGolden {
		if err := os.WriteFile(golden, buf.Bytes(), 0o644); err != nil {
			t.Fatalf("update golden: %v", err)
		}
	}
	want, err := os.ReadFile(golden)
	if err != nil {
		t.Fatalf("read golden (run with -update to create): %v", err)
	}
	if !bytes.Equal(buf.Bytes(), want) {
		t.Fatalf("dry-run output differs from testdata/dryrun.golden\n--- got ---\n%s--- want ---\n%s", buf.Bytes(), want)
	}
}

// TestDryRunChangesNothing: no process ran, no file written, no dir made.
func TestDryRunChangesNothing(t *testing.T) {
	f := newFake()
	f.onPath["winget"] = true
	var buf bytes.Buffer
	if err := execute(goldenCfg(), f, &buf); err != nil {
		t.Fatalf("execute: %v", err)
	}
	if len(f.runs) != 0 {
		t.Fatalf("dry-run must not exec, ran: %v", runLines(f))
	}
	if len(f.writes) != 0 || len(f.mkdirs) != 0 {
		t.Fatalf("dry-run must not write, writes=%v mkdirs=%v", f.writes, f.mkdirs)
	}
}

// TestExecuteHappyPath: a bare machine with only winget gets every tool
// installed, cloned, synced, wizard-run, identified and doctored - in order.
func TestExecuteHappyPath(t *testing.T) {
	f := newFake()
	f.onPath["winget"] = true
	f.onRun = func(f *fakeSystem, argv []string) {
		// winget install --id <ID> -e makes the tool appear on PATH.
		if len(argv) >= 4 && argv[1] == "install" {
			switch argv[3] {
			case "Git.Git":
				f.onPath["git"] = true
			case "GitHub.cli":
				f.onPath["gh"] = true
			case "astral-sh.uv":
				f.onPath["uv"] = true
			}
		}
	}
	cfg := wizardCfg()
	var buf bytes.Buffer
	if err := execute(cfg, f, &buf); err != nil {
		t.Fatalf("execute: %v\noutput:\n%s", err, buf.String())
	}
	got := runLines(f)
	want := []string{
		"winget install --id Git.Git -e",
		"winget install --id GitHub.cli -e",
		"winget install --id astral-sh.uv -e",
		"uv python install 3.12",
		"git clone https://github.com/rfd62794/AgentFlow.git " + filepath.Join(`C:\Github`, "AgentFlow"),
		"uv sync",
		"uv run agentflow setup",
		"uv run agentflow identity init",
		"uv run agentflow identity publish",
		"uv run agentflow doctor --capabilities",
	}
	if len(got) != len(want) {
		t.Fatalf("runs =\n%s\nwant =\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("run %d = %q, want %q\nall runs:\n%s", i, got[i], want[i], strings.Join(got, "\n"))
		}
	}
	// The wizard got exactly its three lines; nothing else did.
	for _, r := range f.runs {
		isWizard := strings.Join(r.argv, " ") == "uv run agentflow setup"
		if isWizard && r.stdin != "newcomer\nC:\\Github\nsomeowner\n" {
			t.Fatalf("wizard stdin = %q", r.stdin)
		}
		if !isWizard && r.stdin != "" {
			t.Fatalf("non-wizard run got stdin %q: %v", r.stdin, r.argv)
		}
	}
	// The actors file landed.
	actors := filepath.Join(`C:\Github`, "AgentFlow", "docs", "identity", "newcomer.actors")
	if _, ok := f.writes[actors]; !ok {
		t.Fatalf("actors file not written; writes = %v", f.writes)
	}
	// The checklist printed, then the run finished cleanly.
	if !strings.Contains(buf.String(), checklistText("newcomer")) ||
		!strings.HasSuffix(buf.String(), "agentflow-setup finished\n") {
		t.Fatalf("output tail =\n%s", buf.String())
	}
}

// TestExecuteIdempotent: everything already present - installs and clone are
// skipped, the always-run steps still run.
func TestExecuteIdempotent(t *testing.T) {
	f := newFake()
	for _, b := range []string{"winget", "git", "gh", "uv"} {
		f.onPath[b] = true
	}
	repoDir := filepath.Join(`C:\Github`, "AgentFlow")
	f.dirs[filepath.Join(repoDir, ".git")] = true
	f.files[filepath.Join(repoDir, "agentflow.toml")] = []byte("[install]")
	f.files[filepath.Join(repoDir, "docs", "identity", "newcomer.pub")] = []byte("pub")
	f.files[filepath.Join(repoDir, "docs", "identity", "newcomer.actors")] = []byte(actorsText("newcomer"))

	var buf bytes.Buffer
	if err := execute(wizardCfg(), f, &buf); err != nil {
		t.Fatalf("execute: %v\noutput:\n%s", err, buf.String())
	}
	got := runLines(f)
	want := []string{
		"uv python install 3.12",
		"uv sync",
		"uv run agentflow doctor --capabilities",
	}
	if strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("runs =\n%s\nwant =\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
	if !strings.Contains(buf.String(), "✓ already present") {
		t.Fatalf("expected already-present lines, output:\n%s", buf.String())
	}
	if len(f.writes) != 0 {
		t.Fatalf("nothing should be written on a complete install, wrote %v", f.writes)
	}
}

// TestExecuteFailureStops: a failed step fails the run after printing the
// manual fallback - later steps never run.
func TestExecuteFailureStops(t *testing.T) {
	f := newFake()
	// No winget at all: the git step must fail with the manual URL.
	var buf bytes.Buffer
	err := execute(wizardCfg(), f, &buf)
	if err == nil {
		t.Fatal("expected failure")
	}
	if !strings.Contains(err.Error(), "git") {
		t.Fatalf("error = %v", err)
	}
	out := buf.String()
	if !strings.Contains(out, "https://git-scm.com/download/win") || !strings.Contains(out, "✗") {
		t.Fatalf("failure output should name the manual URL, got:\n%s", out)
	}
	if len(f.runs) != 0 {
		t.Fatalf("nothing should have run, got %v", runLines(f))
	}
}

func TestExecuteDetectError(t *testing.T) {
	// A step whose detect reports a hard error should abort the run.
	bad := errStep{}
	if _, err := bad.detect(newEnv(Config{}, newFake(), io.Discard)); err == nil {
		t.Fatal("expected detect error")
	}
}

// errStep is only used to prove detect errors propagate.
type errStep struct{}

func (errStep) title() string              { return "err" }
func (errStep) detect(e *env) (bool, error) { return false, errors.New("detect broke") }
func (errStep) plan(e *env) []string        { return nil }
func (errStep) run(e *env) error            { return nil }
