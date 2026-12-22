# Templates

`directive.template.md` is the live directive template - the interface
artifact SWE-agent proved matters. It is a *trained artifact* now: a change to
it is a candidate the eval gate scores before it replaces the live file
(Template_Regression_Candidates_Directive.md, Robert 2026-10-10: "train the
harness, not the model").

## How a template change becomes a candidate, is gated, and is promoted

1. **Write the change in a file of its own** - never in the live template.
   Optionally write a second file for a candidate dispatch preamble (what a
   trial is dispatched under; absent = the stock eval preamble).
2. **Register it:** `agentflow eval template register <name> <template.md>
   [--prompt <prompt.md>] --under <agent:model>`. The files are pinned under
   `<state_dir>/template-candidates/<name>/` so a later run uses those exact
   bytes even if the sources move on. `gated_under` records the model config
   the candidate is gated under - a promotion note without one is refused
   (scaffold parity: a prompt tuned on one model does not transfer silently).
   `agentflow eval template suggest` lists the template sections the last 30
   days of scope-crept judge verdicts and two-strike deaths named most often -
   a list to edit candidates from, never an automatic rewrite.
3. **Run it as an eval config:** `template:<name>` resolves the pin for each
   trial's dispatch - the pinned template stands in for
   `docs/templates/directive.template.md` inside the throwaway trial
   checkout, the pinned prompt (if any) is the trial's preamble, and the trial
   launches under `gated_under`. A non-template config keeps reading the live
   files. Trials record `config = template:<name>` with `under =` the real
   config, so the eval budget counts the spend against the right model, and a
   `pin` digest of the pin's bytes + binding - resume and the paired gate key
   on it, so a re-registered candidate or a baseline re-pinned under another
   model can never borrow the old pin's trials.
4. **Gate it:** `agentflow eval template gate <name>` runs the regression
   suite for `template:live` and `template:<name>` under the existing eval
   budget (D1: 10% of Devin's day) and prints the paired gate result -
   `eval gate --baseline template:live --candidate template:<name>`. The gate
   spends eval budget and nothing else; it never writes the live file and
   never dispatches queue work.
5. **Promote by hand:** a human reads the paired result and, when it passes,
   copies the candidate file over `docs/templates/directive.template.md`.
   Nothing here writes the live file. The daily report flags any pin whose
   `gated_under` model differs from the model config the last 7 days of
   dispatches actually ran - re-gate before trusting its pass@1.
