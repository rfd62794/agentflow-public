package main

import (
	"bytes"
	"io"
	"strings"
	"testing"
)

func TestChecklistText(t *testing.T) {
	got := checklistText("newcomer")
	for _, want := range []string{
		"Remaining steps (yours, not this tool's):",
		"[ ] gh auth login",
		"[ ] claude auth login",
		"[ ] devin setup",
		"git add docs/identity/newcomer.pub docs/identity/newcomer.pub.sign docs/identity/newcomer.actors",
		`git commit -m "identity: newcomer"`,
		"add newcomer's peer entry on every other install's agentflow.toml",
		"[ ] tailscale login",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("checklist missing %q\ngot:\n%s", want, got)
		}
	}
}

func TestChecklistStepPrints(t *testing.T) {
	f := newFake()
	var buf bytes.Buffer
	e := newEnv(Config{Name: "newcomer"}, f, &buf)
	if err := (checklistStep{}).run(e); err != nil {
		t.Fatalf("run: %v", err)
	}
	if buf.String() != checklistText("newcomer") {
		t.Fatalf("printed:\n%s", buf.String())
	}
	if len(f.runs) != 0 {
		t.Fatal("checklist must not run commands")
	}
}

func TestChecklistAlwaysRuns(t *testing.T) {
	ok, err := checklistStep{}.detect(newEnv(Config{}, newFake(), io.Discard))
	if err != nil || ok {
		t.Fatalf("detect = %v, %v", ok, err)
	}
}
