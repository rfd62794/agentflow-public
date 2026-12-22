package main

import "fmt"

// checklistText is the plain-text list of what this tool deliberately does
// not do: auth logins, committing the identity files, peer wiring, and the
// optional tailscale join.
func checklistText(name string) string {
	return fmt.Sprintf(`Remaining steps (yours, not this tool's):
  [ ] gh auth login
  [ ] claude auth login   (if you want the Claude CLI wired in)
  [ ] devin setup         (if you want Devin dispatch)
  [ ] git add docs/identity/%[1]s.pub docs/identity/%[1]s.pub.sign docs/identity/%[1]s.actors
      git commit -m "identity: %[1]s"  &&  git push
  [ ] add %[1]s's peer entry on every other install's agentflow.toml / mailbox hub
  [ ] tailscale login   (optional - only if this install joins the mailbox tailnet)
`, name)
}

// checklistStep prints the remaining human steps. Always runs.
type checklistStep struct{}

func (checklistStep) title() string { return "remaining steps" }

func (checklistStep) detect(e *env) (bool, error) { return false, nil }

func (checklistStep) plan(e *env) []string {
	return []string{"print the remaining human steps checklist"}
}

func (checklistStep) run(e *env) error {
	_, err := fmt.Fprint(e.out, checklistText(e.cfg.Name))
	return err
}
