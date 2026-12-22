# Model probe task

The one fixed task `agentflow model-probe <slug>` runs on a model, so runs on
different models are comparable: same prompt, same verification, same scratch
shape. Trivial by design — it measures what the cheapest successful run costs,
not what a model can do.

- **Where it runs:** a fresh scratch dir under `<state_dir>/models/probes/`,
  never a repo and never a directive. The run's devin config grants read and
  write on that dir and nothing more.
- **What it must do:** create one marker file in that dir with one exact line.
- **How it is verified:** `agentflow_loop.model_probe.verify` reads the marker;
  success is its presence with exactly the expected content. `{nonce}` is fresh
  per run, so a marker left by an earlier run can never pass.
- **What it records:** one line in `<state_dir>/models/probes.jsonl` per probe,
  pass or fail — `{"ts", "slug", "success", "acu", "credits", "minutes",
  "session_id", "note"}`.

Edit the prompt below only deliberately: every probe before the edit stops
being comparable with every probe after it.

## Prompt

```text
This is a model probe: a fixed, trivial task. Do exactly this and nothing else.

1. In the current working directory, create a file named probe-marker.txt.
2. Its entire content must be this single line, with nothing before or after it:
AGENTFLOW-PROBE-OK {nonce}
3. Do not create, edit or delete any other file. Do not run git. Do not use the network.
4. When the file is written, reply with the word DONE and stop.
```
