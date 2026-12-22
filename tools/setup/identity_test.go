package main

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestIdentityRunsInitThenPublish(t *testing.T) {
	f := newFake()
	f.onPath["uv"] = true
	e := newEnv(wizardCfg(), f, io.Discard)
	if err := (identityStep{}).run(e); err != nil {
		t.Fatalf("run: %v", err)
	}
	got := runLines(f)
	want := []string{
		"uv run agentflow identity init",
		"uv run agentflow identity publish",
	}
	if len(got) != len(want) {
		t.Fatalf("runs = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("run %d = %q, want %q", i, got[i], want[i])
		}
		if f.runs[i].dir != e.repoDir() {
			t.Fatalf("run %d should run in the repo dir, ran in %q", i, f.runs[i].dir)
		}
	}
}

func TestIdentityDetectsPublishedKey(t *testing.T) {
	f := newFake()
	e := newEnv(wizardCfg(), f, io.Discard)
	f.files[filepath.Join(e.repoDir(), "docs", "identity", "newcomer.pub")] = []byte("pub")
	ok, err := identityStep{}.detect(e)
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if !ok {
		t.Fatal("an existing .pub means init+publish already ran")
	}
}

func TestActorsTextMatchesCleanroomExactly(t *testing.T) {
	// The real precedent: docs/identity/cleanroom.actors was produced by a
	// genuinely fresh install (2026-09-26). actorsText("cleanroom") must
	// reproduce it byte-for-byte.
	real, err := os.ReadFile(filepath.Join("..", "..", "docs", "identity", "cleanroom.actors"))
	if err != nil {
		t.Fatalf("read cleanroom.actors: %v", err)
	}
	// Working-tree copies may be CRLF under autocrlf; the committed shape is LF.
	real = []byte(strings.ReplaceAll(string(real), "\r\n", "\n"))
	if got := actorsText("cleanroom"); got != string(real) {
		t.Fatalf("actorsText(cleanroom) differs from the real file:\n--- generated ---\n%s\n--- repo ---\n%s", got, real)
	}
}

func TestActorsTextSubstitutesName(t *testing.T) {
	want := `# newcomer's own actor names - renaming or adding one is a commit here, never a code change.
newcomer
robert-claude-newcomer
claude-newcomer
claude-newcomer-overseer
devin-overseer-newcomer

# dispatched runs send mail as <assignee>-<install> (mailbox_client.run_name)
devin-newcomer
devin-newcomer-newcomer
tobor-newcomer
`
	if got := actorsText("newcomer"); got != want {
		t.Fatalf("actorsText(newcomer):\n%s", got)
	}
}

func TestActorsStepWritesFile(t *testing.T) {
	f := newFake()
	e := newEnv(wizardCfg(), f, io.Discard)
	s := actorsStep{}
	if err := s.run(e); err != nil {
		t.Fatalf("run: %v", err)
	}
	want := filepath.Join(e.repoDir(), "docs", "identity", "newcomer.actors")
	if got := string(f.writes[want]); got != actorsText("newcomer") {
		t.Fatalf("wrote %q, want actorsText(newcomer)", got)
	}
	if len(f.writes) != 1 {
		t.Fatalf("writes = %v", f.writes)
	}
}

func TestActorsStepSkipsExisting(t *testing.T) {
	f := newFake()
	e := newEnv(wizardCfg(), f, io.Discard)
	s := actorsStep{}
	f.files[s.path(e)] = []byte("hand-edited")
	ok, err := s.detect(e)
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if !ok {
		t.Fatal("existing actors file should mark the step done (never overwrite)")
	}
}

func TestIdentityNeedsUv(t *testing.T) {
	err := (identityStep{}).run(newEnv(wizardCfg(), newFake(), io.Discard))
	if err == nil || !strings.Contains(err.Error(), "uv not found") {
		t.Fatalf("expected uv-missing error, got: %v", err)
	}
}
