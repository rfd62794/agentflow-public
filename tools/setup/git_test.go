package main

import "testing"

func TestGitStepConfig(t *testing.T) {
	if gitStep.name != "git" {
		t.Fatalf("name = %q", gitStep.name)
	}
	if gitStep.wingetID != "Git.Git" {
		t.Fatalf("wingetID = %q", gitStep.wingetID)
	}
	if gitStep.manualURL != "https://git-scm.com/download/win" {
		t.Fatalf("manualURL = %q", gitStep.manualURL)
	}
}
