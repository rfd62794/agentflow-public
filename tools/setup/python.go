package main

import "fmt"

// pythonStep puts Python 3.12 on a machine that may have no interpreter at
// all - uv installs its own managed CPython, so nothing is pre-required.
type pythonStep struct{}

func (pythonStep) title() string { return "python 3.12" }

func (pythonStep) detect(e *env) (bool, error) {
	// `uv python install` is itself idempotent (it reports the existing
	// install and exits 0), so always run it rather than probing.
	return false, nil
}

func (pythonStep) plan(e *env) []string {
	return []string{e.argv0("uv", uvStep.fallbacks...) + " python install 3.12"}
}

func (pythonStep) run(e *env) error {
	uv, ok := e.find("uv", uvStep.fallbacks...)
	if !ok {
		return fmt.Errorf("uv not found - install it manually: %s", uvStep.manualURL)
	}
	return e.sys.Run("", nil, e.out, e.out, uv, "python", "install", "3.12")
}
