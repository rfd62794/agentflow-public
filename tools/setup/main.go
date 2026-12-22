// Command agentflow-setup is the first-mile installer for AgentFlow: it
// takes a machine with nothing on it - no Python, no uv, no git, no gh - to
// the point where `agentflow setup` has run and doctor has reported. It
// installs tools via winget, clones the repo, runs uv sync, feeds the
// setup wizard its three answers, initializes and publishes the install
// identity, writes the .actors file, and prints what remains for a human.
//
// Every step is idempotent and prints its result; --dry-run prints the
// whole plan and changes nothing. The tool never handles a credential.
package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
)

func newFlags(cfg *Config, team, personal *bool) *flag.FlagSet {
	fs := flag.NewFlagSet("agentflow-setup", flag.ContinueOnError)
	fs.BoolVar(&cfg.DryRun, "dry-run", false, "print every step and the exact commands without changing anything")
	fs.StringVar(&cfg.RepoURL, "repo", "", "git URL to clone (default derived from --team/--personal)")
	fs.StringVar(&cfg.Workspace, "workspace", `C:\Github`, "folder your repos live in")
	fs.StringVar(&cfg.Name, "name", "", "install name (default: hostname)")
	fs.StringVar(&cfg.Owner, "owner", "", "GitHub owner - your user or org (required)")
	fs.BoolVar(team, "team", false, "team install: default repo https://github.com/rfd62794/AgentFlow.git")
	fs.BoolVar(personal, "personal", false, "personal install: default repo https://github.com/rfd62794/AgentFlow.git (the default)")
	return fs
}

func parseConfig(args []string, sys System) (Config, error) {
	var cfg Config
	var team, personal bool
	fs := newFlags(&cfg, &team, &personal)
	fs.SetOutput(io.Discard)
	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}
	if fs.NArg() > 0 {
		return Config{}, fmt.Errorf("unexpected arguments: %v", fs.Args())
	}
	if team && personal {
		return Config{}, errors.New("--team and --personal are mutually exclusive")
	}
	if cfg.RepoURL == "" {
		owner := "rfd62794"
		if team {
			owner = "rfd62794"
		}
		cfg.RepoURL = "https://github.com/" + owner + "/AgentFlow.git"
	}
	if cfg.Name == "" {
		host, err := sys.Hostname()
		if err != nil || host == "" {
			return Config{}, errors.New("--name is required (hostname lookup failed)")
		}
		cfg.Name = host
	}
	if cfg.Owner == "" {
		return Config{}, errors.New("--owner is required")
	}
	return cfg, nil
}

func usage() {
	var cfg Config
	var team, personal bool
	fs := newFlags(&cfg, &team, &personal)
	fs.SetOutput(os.Stdout)
	fmt.Fprintln(os.Stdout, "agentflow-setup - first-mile installer for AgentFlow")
	fmt.Fprintln(os.Stdout, "usage: agentflow-setup --name <install> --owner <github-owner> [flags]")
	fs.PrintDefaults()
}

func main() {
	cfg, err := parseConfig(os.Args[1:], realSystem{})
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			usage()
			return
		}
		fmt.Fprintln(os.Stderr, "agentflow-setup:", err)
		os.Exit(2)
	}
	if err := execute(cfg, realSystem{}, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "agentflow-setup:", err)
		os.Exit(1)
	}
}
