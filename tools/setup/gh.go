package main

// gh is required for auth and identity publishing later; manual fallback is
// the cli.github.com page.
var ghStep = wingetStep{
	name:      "gh",
	wingetID:  "GitHub.cli",
	manualURL: "https://cli.github.com/",
	fallbacks: []string{`C:\Program Files\GitHub CLI\gh.exe`},
}
