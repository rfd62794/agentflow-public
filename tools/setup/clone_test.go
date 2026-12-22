package main

import (
	"io"
	"path/filepath"
	"strings"
	"testing"
)

func TestRepoDirName(t *testing.T) {
	cases := map[string]string{
		"https://github.com/rfd62794/AgentFlow.git":    "AgentFlow",
		"https://github.com/rfd62794/AgentFlow.git": "AgentFlow",
		"https://github.com/rfd62794/AgentFlow/":       "AgentFlow",
		"https://example.com/team/somerepo":            "somerepo",
		"git@github.com:rfd62794/AgentFlow.git":        "AgentFlow",
	}
	for url, want := range cases {
		if got := repoDirName(url); got != want {
			t.Errorf("repoDirName(%q) = %q, want %q", url, got, want)
		}
	}
}

func cloneEnv(f *fakeSystem) *env {
	return newEnv(Config{
		Name:      "newcomer",
		Workspace: `C:\Github`,
		Owner:     "someowner",
		RepoURL:   "https://github.com/rfd62794/AgentFlow.git",
	}, f, io.Discard)
}

func TestCloneDetectsExistingCheckout(t *testing.T) {
	f := newFake()
	e := cloneEnv(f)
	f.dirs[filepath.Join(e.repoDir(), ".git")] = true
	ok, err := cloneStep{}.detect(e)
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if !ok {
		t.Fatal("existing .git dir should mark clone as already done")
	}
}

func TestCloneMissing(t *testing.T) {
	ok, err := cloneStep{}.detect(cloneEnv(newFake()))
	if err != nil {
		t.Fatalf("detect: %v", err)
	}
	if ok {
		t.Fatal("no .git dir means the clone still needs to happen")
	}
}

func TestCloneRun(t *testing.T) {
	f := newFake()
	f.onPath["git"] = true
	e := cloneEnv(f)
	if err := (cloneStep{}).run(e); err != nil {
		t.Fatalf("run: %v", err)
	}
	want := "git clone https://github.com/rfd62794/AgentFlow.git " + e.repoDir()
	got := runLines(f)
	if len(got) != 1 || got[0] != want {
		t.Fatalf("runs = %v, want [%q]", got, want)
	}
	if f.runs[0].dir != `C:\Github` {
		t.Fatalf("clone should run inside the workspace, ran in %q", f.runs[0].dir)
	}
	if len(f.mkdirs) != 1 || f.mkdirs[0] != `C:\Github` {
		t.Fatalf("workspace should be created first, mkdirs = %v", f.mkdirs)
	}
}

func TestCloneNeedsGit(t *testing.T) {
	err := (cloneStep{}).run(cloneEnv(newFake()))
	if err == nil || !strings.Contains(err.Error(), "git-scm.com") {
		t.Fatalf("expected git-missing error naming the manual URL, got: %v", err)
	}
}
