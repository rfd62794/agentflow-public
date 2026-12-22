package main

// git is required: the clone step needs it. Manual fallback is the git-scm
// download page.
var gitStep = wingetStep{
	name:      "git",
	wingetID:  "Git.Git",
	manualURL: "https://git-scm.com/download/win",
	fallbacks: []string{`C:\Program Files\Git\cmd\git.exe`},
}
