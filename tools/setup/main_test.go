package main

import (
	"strings"
	"testing"
)

func TestParseDefaults(t *testing.T) {
	cfg, err := parseConfig([]string{"--owner", "someowner"}, newFake())
	if err != nil {
		t.Fatalf("parseConfig: %v", err)
	}
	if cfg.RepoURL != "https://github.com/rfd62794/AgentFlow.git" {
		t.Fatalf("default repo = %q", cfg.RepoURL)
	}
	if cfg.Workspace != `C:\Github` {
		t.Fatalf("default workspace = %q", cfg.Workspace)
	}
	if cfg.Name != "testhost" {
		t.Fatalf("default name should be the hostname, got %q", cfg.Name)
	}
}

func TestParseCompany(t *testing.T) {
	cfg, err := parseConfig([]string{"--owner", "someowner", "--team"}, newFake())
	if err != nil {
		t.Fatalf("parseConfig: %v", err)
	}
	if cfg.RepoURL != "https://github.com/rfd62794/AgentFlow.git" {
		t.Fatalf("team repo = %q", cfg.RepoURL)
	}
}

func TestParsePersonal(t *testing.T) {
	cfg, err := parseConfig([]string{"--owner", "someowner", "--personal"}, newFake())
	if err != nil {
		t.Fatalf("parseConfig: %v", err)
	}
	if cfg.RepoURL != "https://github.com/rfd62794/AgentFlow.git" {
		t.Fatalf("personal repo = %q", cfg.RepoURL)
	}
}

func TestParseCompanyPersonalConflict(t *testing.T) {
	_, err := parseConfig([]string{"--owner", "x", "--team", "--personal"}, newFake())
	if err == nil || !strings.Contains(err.Error(), "mutually exclusive") {
		t.Fatalf("expected mutual-exclusion error, got: %v", err)
	}
}

func TestParseRepoOverrides(t *testing.T) {
	cfg, err := parseConfig([]string{
		"--owner", "someowner", "--team",
		"--repo", "https://example.com/other/repo.git",
	}, newFake())
	if err != nil {
		t.Fatalf("parseConfig: %v", err)
	}
	if cfg.RepoURL != "https://example.com/other/repo.git" {
		t.Fatalf("--repo should win over --team, got %q", cfg.RepoURL)
	}
}

func TestParseOwnerRequired(t *testing.T) {
	_, err := parseConfig(nil, newFake())
	if err == nil || !strings.Contains(err.Error(), "--owner is required") {
		t.Fatalf("expected --owner-required error, got: %v", err)
	}
}

func TestParseFlags(t *testing.T) {
	cfg, err := parseConfig([]string{
		"--name", "newcomer", "--owner", "newcomerorg",
		"--workspace", `D:\Code`, "--dry-run",
	}, newFake())
	if err != nil {
		t.Fatalf("parseConfig: %v", err)
	}
	if cfg.Name != "newcomer" || cfg.Owner != "newcomerorg" || cfg.Workspace != `D:\Code` || !cfg.DryRun {
		t.Fatalf("cfg = %+v", cfg)
	}
}

func TestParsePositionalRejected(t *testing.T) {
	_, err := parseConfig([]string{"--owner", "x", "extra"}, newFake())
	if err == nil || !strings.Contains(err.Error(), "unexpected arguments") {
		t.Fatalf("expected positional-arg error, got: %v", err)
	}
}

func TestParseNameFallbackFailsWithoutHostname(t *testing.T) {
	f := newFake()
	f.hostname = ""
	_, err := parseConfig([]string{"--owner", "x"}, f)
	if err == nil || !strings.Contains(err.Error(), "--name is required") {
		t.Fatalf("expected name-required error, got: %v", err)
	}
}
