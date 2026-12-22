package main

import (
	"io"
	"path/filepath"
	"strings"
	"testing"
)

func TestSyncRunsInRepo(t *testing.T) {
	f := newFake()
	f.onPath["uv"] = true
	cfg := Config{Workspace: `C:\Github`, RepoURL: "https://github.com/rfd62794/AgentFlow.git"}
	e := newEnv(cfg, f, io.Discard)
	if err := (syncStep{}).run(e); err != nil {
		t.Fatalf("run: %v", err)
	}
	got := runLines(f)
	if len(got) != 1 || got[0] != "uv sync" {
		t.Fatalf("runs = %v", got)
	}
	want := filepath.Join(`C:\Github`, "AgentFlow")
	if f.runs[0].dir != want {
		t.Fatalf("uv sync should run in %q, ran in %q", want, f.runs[0].dir)
	}
}

func TestSyncNeedsUv(t *testing.T) {
	err := (syncStep{}).run(newEnv(Config{}, newFake(), io.Discard))
	if err == nil || !strings.Contains(err.Error(), "uv not found") {
		t.Fatalf("expected uv-missing error, got: %v", err)
	}
}
