package main

import "testing"

func TestGhStepConfig(t *testing.T) {
	if ghStep.name != "gh" {
		t.Fatalf("name = %q", ghStep.name)
	}
	if ghStep.wingetID != "GitHub.cli" {
		t.Fatalf("wingetID = %q", ghStep.wingetID)
	}
	if ghStep.manualURL != "https://cli.github.com/" {
		t.Fatalf("manualURL = %q", ghStep.manualURL)
	}
}
