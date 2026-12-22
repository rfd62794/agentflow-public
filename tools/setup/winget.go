package main

import "fmt"

// wingetFallbacks covers winget itself living as an app alias that a stale
// PATH may not expose to this process.
var wingetFallbacks = []string{`%LOCALAPPDATA%\Microsoft\WindowsApps\winget.exe`}

// wingetStep is the detect-or-install shape shared by git, gh and uv:
// resolve on PATH (then known winget install locations); if absent, install
// via winget; if winget is gone too or the install fails, print the manual
// URL and fail the step - never silently continue.
type wingetStep struct {
	name      string   // binary name on PATH and display title
	wingetID  string   // e.g. Git.Git
	manualURL string   // printed when winget cannot help
	fallbacks []string // install locations to probe when PATH lookup misses
}

func (s wingetStep) title() string { return s.name }

func (s wingetStep) detect(e *env) (bool, error) {
	_, ok := e.find(s.name, s.fallbacks...)
	return ok, nil
}

func (s wingetStep) plan(e *env) []string {
	winget, ok := e.find("winget", wingetFallbacks...)
	if !ok {
		return []string{fmt.Sprintf("winget not found - install %s manually: %s", s.name, s.manualURL)}
	}
	return []string{fmt.Sprintf("%s install --id %s -e", winget, s.wingetID)}
}

func (s wingetStep) run(e *env) error {
	winget, ok := e.find("winget", wingetFallbacks...)
	if !ok {
		return fmt.Errorf("winget not found - install %s manually: %s", s.name, s.manualURL)
	}
	if err := e.sys.Run("", nil, e.out, e.out, winget, "install", "--id", s.wingetID, "-e"); err != nil {
		return fmt.Errorf("winget install failed - install %s manually: %s (%w)", s.name, s.manualURL, err)
	}
	// PATH may not refresh inside this process; fallbacks cover the
	// well-known install locations.
	if _, ok := e.find(s.name, s.fallbacks...); !ok {
		return fmt.Errorf("%s installed but not found - open a new shell, or install manually: %s", s.name, s.manualURL)
	}
	return nil
}
