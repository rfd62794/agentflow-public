# Context for the reviewer

`power.read_raw` is called by every pulse level, the chat verb, the collective status
document and the agent gate. `power.json` lives in the install's state dir; Robert edits
state files by hand when debugging, `agentflow power` is not the only writer (the
gaming auto-detect writes it too), and a power cut mid-write has happened once. The
directive says: "a missing or unreadable record means `normal`; nothing about power
may ever stop the pulse."
