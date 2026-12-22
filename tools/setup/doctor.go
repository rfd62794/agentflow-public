package main

import "fmt"

// doctorStep runs `uv run agentflow doctor --capabilities` and prints its
// stdout verbatim - the capability report is information, never a failure.
type doctorStep struct{}

func (doctorStep) title() string { return "doctor --capabilities" }

func (doctorStep) detect(e *env) (bool, error) { return false, nil }

func (doctorStep) plan(e *env) []string {
	return []string{
		fmt.Sprintf("%s run agentflow doctor --capabilities  (in %s)", e.argv0("uv", uvStep.fallbacks...), e.repoDir()),
	}
}

func (doctorStep) run(e *env) error {
	uv, ok := e.find("uv", uvStep.fallbacks...)
	if !ok {
		return fmt.Errorf("uv not found - install it manually: %s", uvStep.manualURL)
	}
	return e.sys.Run(e.repoDir(), nil, e.out, e.out, uv, "run", "agentflow", "doctor", "--capabilities")
}
