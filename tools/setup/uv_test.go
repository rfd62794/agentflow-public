package main

import "testing"

func TestUvStepConfig(t *testing.T) {
	if uvStep.name != "uv" {
		t.Fatalf("name = %q", uvStep.name)
	}
	// The exact winget ID the install spec names.
	if uvStep.wingetID != "astral-sh.uv" {
		t.Fatalf("wingetID = %q", uvStep.wingetID)
	}
	if uvStep.manualURL != "https://docs.astral.sh/uv/getting-started/installation/" {
		t.Fatalf("manualURL = %q", uvStep.manualURL)
	}
}
