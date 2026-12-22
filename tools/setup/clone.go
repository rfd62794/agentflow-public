package main

import (
	"fmt"
	"path/filepath"
	"strings"
)

// repoDirName derives the checkout folder name from the clone URL:
// https://github.com/rfd62794/AgentFlow.git -> AgentFlow.
func repoDirName(repoURL string) string {
	u := strings.TrimSuffix(repoURL, "/")
	base := u[strings.LastIndex(u, "/")+1:]
	return strings.TrimSuffix(base, ".git")
}

// cloneStep clones the repo into the workspace, skipping when a checkout
// already exists - it never overwrites an existing clone.
type cloneStep struct{}

func (cloneStep) title() string { return "clone repo" }

func (s cloneStep) detect(e *env) (bool, error) {
	fi, err := e.sys.Stat(filepath.Join(e.repoDir(), ".git"))
	if err != nil {
		return false, nil
	}
	return fi.IsDir(), nil
}

func (s cloneStep) plan(e *env) []string {
	return []string{
		fmt.Sprintf("%s clone %s %s", e.argv0("git", gitStep.fallbacks...), e.cfg.RepoURL, e.repoDir()),
	}
}

func (s cloneStep) run(e *env) error {
	git, ok := e.find("git", gitStep.fallbacks...)
	if !ok {
		return fmt.Errorf("git not found - install it manually: %s", gitStep.manualURL)
	}
	if err := e.sys.MkdirAll(e.cfg.Workspace, 0o755); err != nil {
		return err
	}
	return e.sys.Run(e.cfg.Workspace, nil, e.out, e.out, git, "clone", e.cfg.RepoURL, e.repoDir())
}
