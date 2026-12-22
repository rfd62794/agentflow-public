package main

import (
	"fmt"
	"io"
	"path/filepath"
	"strings"
)

// Config carries the parsed flags through the run.
type Config struct {
	Name      string // install name - wizard answer 1
	Workspace string // repos root - wizard answer 2
	Owner     string // GitHub owner - wizard answer 3, required
	RepoURL   string // remote to clone
	DryRun    bool   // print the plan, change nothing
}

// env is what a step sees: the flags, the OS seam, and the report writer.
type env struct {
	cfg      Config
	sys      System
	out      io.Writer
	resolved map[string]string // binary name -> executable path (PATH or install fallback)
}

func newEnv(cfg Config, sys System, out io.Writer) *env {
	return &env{cfg: cfg, sys: sys, out: out, resolved: map[string]string{}}
}

// repoDir is the checkout path: <workspace>/<repo name from URL>.
func (e *env) repoDir() string {
	return filepath.Join(e.cfg.Workspace, repoDirName(e.cfg.RepoURL))
}

// expandEnv replaces %VAR% placeholders with environment values (Windows
// style - winget install locations are expressed with them).
func (e *env) expandEnv(p string) string {
	for _, key := range []string{"LOCALAPPDATA", "USERPROFILE", "ProgramFiles"} {
		p = strings.ReplaceAll(p, "%"+key+"%", e.sys.Getenv(key))
	}
	return p
}

// find resolves a tool's executable: PATH first, then known install
// locations. The fallback matters because a process started before winget
// ran never sees the PATH entries winget added.
func (e *env) find(name string, fallbacks ...string) (string, bool) {
	if p, ok := e.resolved[name]; ok {
		return p, true
	}
	if p, err := e.sys.LookPath(name); err == nil {
		e.resolved[name] = p
		return p, true
	}
	for _, c := range fallbacks {
		c = e.expandEnv(c)
		if c == "" {
			continue
		}
		if fi, err := e.sys.Stat(c); err == nil && !fi.IsDir() {
			e.resolved[name] = c
			return c, true
		}
	}
	return "", false
}

// argv0 renders the executable for plan output - the resolved path when one
// exists, the bare name otherwise.
func (e *env) argv0(name string, fallbacks ...string) string {
	if p, ok := e.find(name, fallbacks...); ok {
		return p
	}
	return name
}

// A step detects whether it is already satisfied, plans what it would do,
// and runs. Detect and plan are pure checks against the seam; run is the
// only one that can change anything (and is skipped entirely by --dry-run).
type step interface {
	title() string
	detect(e *env) (bool, error)
	plan(e *env) []string
	run(e *env) error
}

func allSteps() []step {
	return []step{
		gitStep,
		ghStep,
		uvStep,
		pythonStep{},
		cloneStep{},
		syncStep{},
		wizardStep{},
		identityStep{},
		actorsStep{},
		doctorStep{},
		checklistStep{},
	}
}

// execute walks the steps in order, printing a start line and an
// already-present/✓/✗ result for each. With cfg.DryRun it prints every
// step's plan and touches nothing.
func execute(cfg Config, sys System, out io.Writer) error {
	e := newEnv(cfg, sys, out)
	steps := allSteps()
	if cfg.DryRun {
		fmt.Fprintln(out, "agentflow-setup - dry run; nothing will be changed")
		fmt.Fprintf(out, "  name      : %s\n", cfg.Name)
		fmt.Fprintf(out, "  workspace : %s\n", cfg.Workspace)
		fmt.Fprintf(out, "  repo      : %s\n", cfg.RepoURL)
		fmt.Fprintf(out, "  owner     : %s\n\n", cfg.Owner)
	}
	for i, s := range steps {
		fmt.Fprintf(out, "[%d/%d] %s\n", i+1, len(steps), s.title())
		done, err := s.detect(e)
		if err != nil {
			fmt.Fprintf(out, "  ✗ detection failed: %v\n", err)
			return fmt.Errorf("step %q: %w", s.title(), err)
		}
		if done {
			fmt.Fprintln(out, "  ✓ already present")
			continue
		}
		for _, line := range s.plan(e) {
			if cfg.DryRun {
				fmt.Fprintf(out, "  would: %s\n", line)
			} else {
				fmt.Fprintf(out, "  > %s\n", line)
			}
		}
		if cfg.DryRun {
			continue
		}
		if err := s.run(e); err != nil {
			fmt.Fprintf(out, "  ✗ %v\n", err)
			return fmt.Errorf("step %q: %w", s.title(), err)
		}
		fmt.Fprintln(out, "  ✓ done")
	}
	if cfg.DryRun {
		fmt.Fprintln(out, "\ndry run complete - no changes were made")
	} else {
		fmt.Fprintln(out, "\nagentflow-setup finished")
	}
	return nil
}
