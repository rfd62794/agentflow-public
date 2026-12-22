package main

import (
	"fmt"
	"path/filepath"
)

// identityStep runs `uv run agentflow identity init` then `uv run agentflow
// identity publish` - both non-interactive, both reading the agentflow.toml
// the wizard just wrote. init is idempotent-safe (it reports "already has a
// key" and never overwrites); publish copies the public key into
// docs/identity/<name>.pub (+ .pub.sign the first time) and commits nothing.
type identityStep struct{}

func (identityStep) title() string { return "identity init + publish" }

func (s identityStep) detect(e *env) (bool, error) {
	// publish leaves docs/identity/<name>.pub in the repo; if it is there
	// both commands already ran.
	fi, err := e.sys.Stat(filepath.Join(e.repoDir(), "docs", "identity", e.cfg.Name+".pub"))
	if err != nil {
		return false, nil
	}
	return !fi.IsDir(), nil
}

func (s identityStep) plan(e *env) []string {
	uv := e.argv0("uv", uvStep.fallbacks...)
	return []string{
		fmt.Sprintf("%s run agentflow identity init  (in %s)", uv, e.repoDir()),
		fmt.Sprintf("%s run agentflow identity publish  (in %s)", uv, e.repoDir()),
	}
}

func (s identityStep) run(e *env) error {
	uv, ok := e.find("uv", uvStep.fallbacks...)
	if !ok {
		return fmt.Errorf("uv not found - install it manually: %s", uvStep.manualURL)
	}
	if err := e.sys.Run(e.repoDir(), nil, e.out, e.out, uv, "run", "agentflow", "identity", "init"); err != nil {
		return err
	}
	return e.sys.Run(e.repoDir(), nil, e.out, e.out, uv, "run", "agentflow", "identity", "publish")
}

// actorsText renders docs/identity/<name>.actors: the exact shape of
// docs/identity/cleanroom.actors (the newest precedent, from a genuinely
// fresh install) with the install name substituted throughout.
func actorsText(name string) string {
	return fmt.Sprintf(`# %[1]s's own actor names - renaming or adding one is a commit here, never a code change.
%[1]s
robert-claude-%[1]s
claude-%[1]s
claude-%[1]s-overseer
devin-overseer-%[1]s

# dispatched runs send mail as <assignee>-<install> (mailbox_client.run_name)
devin-%[1]s
devin-%[1]s-%[1]s
tobor-%[1]s
`, name)
}

// actorsStep writes docs/identity/<name>.actors. It never overwrites an
// existing file - a divergent one is a human edit, which is kept.
type actorsStep struct{}

func (actorsStep) title() string { return "actors file" }

func (s actorsStep) path(e *env) string {
	return filepath.Join(e.repoDir(), "docs", "identity", e.cfg.Name+".actors")
}

func (s actorsStep) detect(e *env) (bool, error) {
	fi, err := e.sys.Stat(s.path(e))
	if err != nil {
		return false, nil
	}
	return !fi.IsDir(), nil
}

func (s actorsStep) plan(e *env) []string {
	return []string{fmt.Sprintf("write %s (actor names for install \"%s\")", s.path(e), e.cfg.Name)}
}

func (s actorsStep) run(e *env) error {
	if err := e.sys.MkdirAll(filepath.Dir(s.path(e)), 0o755); err != nil {
		return err
	}
	return e.sys.WriteFile(s.path(e), []byte(actorsText(e.cfg.Name)), 0o644)
}
