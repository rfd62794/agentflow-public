package main

import "fmt"

// syncStep runs `uv sync` inside the cloned repo to build the venv. Always
// run - it is idempotent and cheap when the venv is already satisfied.
type syncStep struct{}

func (syncStep) title() string { return "uv sync" }

func (syncStep) detect(e *env) (bool, error) { return false, nil }

func (syncStep) plan(e *env) []string {
	return []string{
		fmt.Sprintf("%s sync  (in %s)", e.argv0("uv", uvStep.fallbacks...), e.repoDir()),
	}
}

func (syncStep) run(e *env) error {
	uv, ok := e.find("uv", uvStep.fallbacks...)
	if !ok {
		return fmt.Errorf("uv not found - install it manually: %s", uvStep.manualURL)
	}
	return e.sys.Run(e.repoDir(), nil, e.out, e.out, uv, "sync")
}
