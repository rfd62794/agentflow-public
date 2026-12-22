package main

// uv is required: it brings Python 3.12 and runs every agentflow command.
// The winget ID is the one the install spec names (astral-sh.uv).
var uvStep = wingetStep{
	name:      "uv",
	wingetID:  "astral-sh.uv",
	manualURL: "https://docs.astral.sh/uv/getting-started/installation/",
	fallbacks: []string{
		// winget's links directory is where the astral-sh.uv shim lands;
		// .local\bin is uv's standalone-installer default.
		`%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe`,
		`%USERPROFILE%\.local\bin\uv.exe`,
	},
}
