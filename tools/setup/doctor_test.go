package main

import (
	"io"
	"strings"
	"testing"
)

func TestDoctorRunsCapabilities(t *testing.T) {
	f := newFake()
	f.onPath["uv"] = true
	e := newEnv(wizardCfg(), f, io.Discard)
	if err := (doctorStep{}).run(e); err != nil {
		t.Fatalf("run: %v", err)
	}
	got := runLines(f)
	if len(got) != 1 || got[0] != "uv run agentflow doctor --capabilities" {
		t.Fatalf("runs = %v", got)
	}
	if f.runs[0].dir != e.repoDir() {
		t.Fatalf("should run in the repo dir, ran in %q", f.runs[0].dir)
	}
}

func TestDoctorNeedsUv(t *testing.T) {
	err := (doctorStep{}).run(newEnv(wizardCfg(), newFake(), io.Discard))
	if err == nil || !strings.Contains(err.Error(), "uv not found") {
		t.Fatalf("expected uv-missing error, got: %v", err)
	}
}
