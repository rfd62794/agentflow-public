package main

import (
	"io"
	"strings"
	"testing"
)

func TestPythonAlwaysRuns(t *testing.T) {
	ok, err := pythonStep{}.detect(newEnv(Config{}, newFake(), io.Discard))
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if ok {
		t.Fatal("uv python install is idempotent - the step always runs")
	}
}

func TestPythonRunsUvInstall(t *testing.T) {
	f := newFake()
	f.onPath["uv"] = true
	if err := (pythonStep{}).run(newEnv(Config{}, f, io.Discard)); err != nil {
		t.Fatalf("run: %v", err)
	}
	got := runLines(f)
	if len(got) != 1 || got[0] != "uv python install 3.12" {
		t.Fatalf("runs = %v", got)
	}
}

func TestPythonNeedsUv(t *testing.T) {
	err := (pythonStep{}).run(newEnv(Config{}, newFake(), io.Discard))
	if err == nil || !strings.Contains(err.Error(), "uv not found") {
		t.Fatalf("expected uv-missing error, got: %v", err)
	}
}
