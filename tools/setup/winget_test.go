package main

import (
	"errors"
	"io"
	"strings"
	"testing"
)

func testStep() wingetStep {
	return wingetStep{
		name:      "git",
		wingetID:  "Git.Git",
		manualURL: "https://git-scm.com/download/win",
		fallbacks: []string{`C:\Program Files\Git\cmd\git.exe`},
	}
}

func TestWingetDetectOnPath(t *testing.T) {
	f := newFake()
	f.onPath["git"] = true
	ok, err := testStep().detect(newEnv(Config{}, f, io.Discard))
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if !ok {
		t.Fatal("git on PATH should detect as present")
	}
}

func TestWingetDetectFallback(t *testing.T) {
	f := newFake()
	f.files[`C:\Program Files\Git\cmd\git.exe`] = []byte("exe")
	ok, err := testStep().detect(newEnv(Config{}, f, io.Discard))
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if !ok {
		t.Fatal("git at its winget install location should detect as present")
	}
}

func TestWingetDetectAbsent(t *testing.T) {
	ok, err := testStep().detect(newEnv(Config{}, newFake(), io.Discard))
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if ok {
		t.Fatal("nothing present should detect as absent")
	}
}

func TestWingetPlanInstall(t *testing.T) {
	f := newFake()
	f.onPath["winget"] = true
	plan := testStep().plan(newEnv(Config{}, f, io.Discard))
	if len(plan) != 1 || plan[0] != "winget install --id Git.Git -e" {
		t.Fatalf("unexpected plan: %v", plan)
	}
}

func TestWingetPlanNoWinget(t *testing.T) {
	plan := testStep().plan(newEnv(Config{}, newFake(), io.Discard))
	if len(plan) != 1 || !strings.Contains(plan[0], "https://git-scm.com/download/win") {
		t.Fatalf("plan should name the manual URL when winget is missing, got: %v", plan)
	}
}

func TestWingetRunInstalls(t *testing.T) {
	f := newFake()
	f.onPath["winget"] = true
	f.onRun = func(f *fakeSystem, argv []string) {
		f.onPath["git"] = true // winget install makes git appear
	}
	if err := testStep().run(newEnv(Config{}, f, io.Discard)); err != nil {
		t.Fatalf("run: %v", err)
	}
	if len(f.runs) != 1 {
		t.Fatalf("expected 1 run, got %v", runLines(f))
	}
	want := []string{"winget", "install", "--id", "Git.Git", "-e"}
	if strings.Join(f.runs[0].argv, " ") != strings.Join(want, " ") {
		t.Fatalf("argv = %v, want %v", f.runs[0].argv, want)
	}
}

func TestWingetRunInstallFails(t *testing.T) {
	f := newFake()
	f.onPath["winget"] = true
	f.runErr = errors.New("winget exploded")
	err := testStep().run(newEnv(Config{}, f, io.Discard))
	if err == nil || !strings.Contains(err.Error(), "https://git-scm.com/download/win") {
		t.Fatalf("error should name the manual URL, got: %v", err)
	}
}

func TestWingetRunNoWinget(t *testing.T) {
	f := newFake()
	err := testStep().run(newEnv(Config{}, f, io.Discard))
	if err == nil || !strings.Contains(err.Error(), "https://git-scm.com/download/win") {
		t.Fatalf("error should name the manual URL, got: %v", err)
	}
	if len(f.runs) != 0 {
		t.Fatalf("no command should have run, got: %v", runLines(f))
	}
}

func TestWingetRunInstallButStillMissing(t *testing.T) {
	f := newFake()
	f.onPath["winget"] = true
	err := testStep().run(newEnv(Config{}, f, io.Discard))
	if err == nil || !strings.Contains(err.Error(), "new shell") {
		t.Fatalf("expected stale-PATH error, got: %v", err)
	}
}
