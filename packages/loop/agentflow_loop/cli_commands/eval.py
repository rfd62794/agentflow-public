"""`agentflow eval`: evals - the scorecard from queue history (report) and the
failure bank (failures); report | failures | rows | harvest | run | results |
gate | tasks | sweep | economics | matrix | ladder | readiness | horizon | judge |
judge-calibrate | transcript-review | daily."""

NAME = "eval"


def add_parser(sub) -> None:
    ev = sub.add_parser("eval", help="evals: the scorecard from queue history (report) and "
                                     "the failure bank (failures) - docs/superpowers/specs/"
                                     "2026-09-24-eval-framework.md")
    evsub = ev.add_subparsers(dest="eval_cmd", required=True)
    evr = evsub.add_parser("report", help="per agent/install/model/type: reached-Review and "
                                          "accepted rates with Wilson 95%% intervals, time, causes")
    evr.add_argument("--by", choices=("agent", "install", "model", "type", "repo", "agent-model",
                                     "lane"),
                     default="agent")
    evr.add_argument("--since", default=None, help="YYYY-MM-DD: only attempts started on or after")
    evr.add_argument("--json", action="store_true")
    evr.add_argument("--workspace", default=None, help="the folder holding the repos "
                        "(default: WORKSPACE_ROOT, else this checkout's parent)")
    evf = evsub.add_parser("failures", help="failed attempts newest first, with their cause: "
                                            "where the eval task set starts")
    evf.add_argument("--cause", default=None, help="only this cause (resume_cap, refused, ...)")
    evf.add_argument("--limit", type=int, default=30)
    evf.add_argument("--json", action="store_true")
    evf.add_argument("--workspace", default=None, help="the folder holding the repos "
                        "(default: WORKSPACE_ROOT, else this checkout's parent)")
    evd = evsub.add_parser("deaths", help="the post-mortem reporter: one row per run that "
                                        "ended without a report - runtime, last words, live "
                                        "siblings, kill markers, .exit.json evidence and OS "
                                        "events, then the hypothesis verdict (process_died "
                                        "diagnosis, Process_Died_Diagnosis_Directive (a))")
    evd.add_argument("--json", action="store_true")
    evd.add_argument("--workspace", default=None, help="the folder holding the repos "
                        "(default: WORKSPACE_ROOT, else this checkout's parent)")
    evw = evsub.add_parser("rows", help="one enriched silver row per dispatch attempt: the "
                                        "directive, its sandbox, first tool calls, refusals "
                                        "and outcome joined from the queue log and sessions.db")
    evw.add_argument("--since", default=None, help="YYYY-MM-DD: only attempts started on or after")
    evw.add_argument("--out", default=None, help="output file (default "
                                                 "<state_dir>/evals/silver.<format>)")
    evw.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    evw.add_argument("--workspace", default=None, help="the folder holding the repos "
                        "(default: WORKSPACE_ROOT, else this checkout's parent)")
    evhr = evsub.add_parser("harvest-runs", help="D0 trajectory harvester: one gzipped JSON "
                                                 "record per dispatch attempt (Claude, Devin "
                                                 "and free-lane) plus coordinator sessions, "
                                                 "pairs and a manifest under "
                                                 "<state_dir>/evals/trajectories/ - "
                                                 "docs/superpowers/specs/"
                                                 "2026-09-27-silver-data-security.md")
    evhr.add_argument("--since", default=None, help="YYYY-MM-DD: only attempts started on or after")
    evhr.add_argument("--workspace", default=None, help="the folder holding the repos "
                        "(default: WORKSPACE_ROOT, else this checkout's parent)")
    evh = evsub.add_parser("harvest", help="build a validated eval task from a merged change "
                                           "(its tests fail before, pass after, 5/5)")
    evh.add_argument("--repo", default=None, help="a checkout of the repo the change merged in")
    evh.add_argument("--merge", default=None, help="the merge commit (or a plain commit)")
    evh.add_argument("--id", default=None, help="the task id (default: from the directive title)")
    evh.add_argument("--directive", default=None,
                     help="the directive path in that repo (default: found by the merged branch)")
    evh.add_argument("--command", default="uv run pytest -q -rA -p no:cacheprovider {files}",
                     help="the test command; {files} becomes the changed test files")
    evh.add_argument("--runs", type=int, default=5, help="oracle runs that must all pass")
    evh.add_argument("--out", default=None, help="tasks folder (default docs/evals/tasks)")
    evh.add_argument("--dry-run", action="store_true")
    evh.add_argument("--recheck", action="store_true", help="re-score every task's contract "
                     "against its hidden tests and annotate task.toml (no directive.md "
                     "rewrite - that is --fill-contracts)")
    evh.add_argument("--fill-contracts", action="store_true", help="write the ## Contract "
                     "section into gap directives, at harvest or with --recheck")
    evn = evsub.add_parser("run", help="run a configuration on eval tasks: k trials each in an "
                                       "isolated one-commit checkout, graded by the hidden check")
    evn.add_argument("--config", required=True, help="agent[:model[:type[:persona]]], e.g. "
                     "devin:swe-1.5, devin::builder:steady-builder, claude")
    evn.add_argument("--task", action="append", default=None, help="a task id (repeatable); "
                     "with --reviewer-suite, a reviewer case id")
    evn.add_argument("--suite", default=None, help="capability | regression")
    evn.add_argument("--reviewer-suite", nargs="?", const="reviewer", default=None,
                     help="run the reviewer suite instead: review cases from "
                          "docs/evals/reviewer_tasks graded on defect recall and false "
                          "alarms (bare flag = the `reviewer` suite; a name selects "
                          "docs/evals/suites/<name>.txt)")
    evn.add_argument("--k", type=int, default=3, help="trials per task (default 3)")
    evn.add_argument("--max-credits", type=float, default=None,
                     help="an extra credit ceiling; Devin evals always stop at 10%% of the "
                          "[budget] daily runs/minutes (D1)")
    evn.add_argument("--timeout", type=float, default=60.0, help="minutes per trial")
    evn.add_argument("--tasks", default=None, help="tasks folder (default docs/evals/tasks; "
                     "docs/evals/reviewer_tasks with --reviewer-suite)")
    evn.add_argument("--workspace", default=None)
    evn.add_argument("--out", default=None, help="where evals.jsonl goes (default state_dir/evals)")
    evn.add_argument("--keep", action="store_true", help="keep each trial's checkout")
    evn.add_argument("--include-contract-gaps", action="store_true", help="run tasks whose "
                     "contract check scored 'gap' anyway (default: skip them with a reason)")
    evs = evsub.add_parser("results", help="per config: fair trials (resolved+unresolved), "
                                           "fair pass@1 [Wilson 95%%], infra-lost, unknown "
                                           "(from evals.jsonl)")
    evs.add_argument("--k", type=int, default=3)
    evs.add_argument("--file", default=None, help="evals.jsonl (default state_dir/evals)")
    evs.add_argument("--json", action="store_true")
    evs.add_argument("--legacy", action="store_true",
                     help="the pre-2026-09-27 all-trials view: pass@1/pass@k/pass^k/"
                          "credits/minutes over every trial, refused folded into unresolved")
    evs.add_argument("--reviewer", action="store_true",
                     help="the reviewer suite's view instead: defect recall and false-alarm "
                          "rate per config, from review_evals.jsonl")
    evs.add_argument("--scorecard", action="store_true",
                     help="with --reviewer: the MERGE/FIX/HOLD scorecard instead - "
                          "confusion table, false-safe rate [Wilson 95%%], "
                          "INCONCLUSIVE under 10 graded FIX/HOLD trials")
    evs.add_argument("--out-md", default=None,
                     help="with --reviewer --scorecard: also write the markdown card "
                          "here (refuses to overwrite a file it did not produce)")
    evs.add_argument("--by-role", action="store_true",
                     help="group by task role (review-verdict, failure-triage, ...) x config, "
                          "with tokens/success and cost/success next to pass@1 [Wilson]")
    evg = evsub.add_parser("gate", help="paired regression gate: candidate vs baseline config "
                                        "(exit 1 on a real drop or a broken always-passing task)")
    evg.add_argument("--baseline", required=True)
    evg.add_argument("--candidate", required=True)
    evg.add_argument("--file", default=None)
    evt = evsub.add_parser("tasks", help="list the eval tasks")
    evt.add_argument("--out", default=None)
    evtp = evsub.add_parser("template", help="template candidates: a directive-"
                            "template change pinned under state_dir, run as the "
                            "eval config template:<name> and paired-gated "
                            "against template:live before a human promotes it")
    tpl = evtp.add_subparsers(dest="template_cmd", required=True)
    tsg = tpl.add_parser("suggest", help="list the template sections most "
                         "often named in the last 30 days of scope-crept "
                         "judge verdicts and two-strike deaths - a list for "
                         "Robert to edit from, never a rewrite")
    tsg.add_argument("--k", type=int, default=3)
    tsg.add_argument("--tools", action="store_true",
                     help="rank the MCP tools instead: the last 30 days of "
                          "refused calls by the tool they named - which "
                          "docstrings to edit, never an edit")
    tsg.add_argument("--refusals", default=None,
                     help="with --tools: a refused_calls.jsonl path (default "
                          "the dispatch log dir's ledger)")
    trg = tpl.add_parser("register", help="pin a candidate under "
                         "<state_dir>/template-candidates/<name>/ so an eval "
                         "config template:<name> can be pinned to it")
    trg.add_argument("name", help="the candidate name ([a-z0-9-]; 'live' pins "
                                  "the live template as the baseline)")
    trg.add_argument("path", help="the candidate directive template file "
                                  "(stands in for docs/templates/directive.template.md)")
    trg.add_argument("--prompt", default=None, help="a candidate dispatch "
                     "preamble file; absent = the stock eval preamble")
    trg.add_argument("--variant", default=None, metavar="LANE.md",
                     help="a prompt-contract variant (docs/prompts/variants/"
                          "<lane>.md); its filename's lane must equal the lane "
                          "--under binds, or registration is refused")
    trg.add_argument("--under", default=None, metavar="AGENT:MODEL",
                     help="the model config the candidate is gated under "
                          "(gated_under); required for a promotion note")
    trg.add_argument("--note", default="", help="a note recorded in candidate.toml")
    tgt = tpl.add_parser("gate", help="run the regression suite for "
                         "template:live and template:<name> under the eval "
                         "budget (D1) and print the paired gate result - "
                         "read-only on the live template")
    tgt.add_argument("name", help="the registered candidate name")
    tgt.add_argument("--suite", default="regression")
    tgt.add_argument("--k", type=int, default=3)
    tgt.add_argument("--tasks", default=None)
    tgt.add_argument("--workspace", default=None)
    tgt.add_argument("--out", default=None)
    tgt.add_argument("--max-credits", type=float, default=None)
    tgt.add_argument("--timeout", type=float, default=60.0)
    evsw = evsub.add_parser("sweep", help="walk the economics matrix one stage at a time "
                            "(A free, B paid Devin, C Claude, D reviewer) through `eval "
                            "run`/`eval review` - resumable, ceilinged: "
                            "docs/superpowers/specs/2026-09-25-model-economics.md; or "
                            "--providers for the guarded free-lane sweep "
                            "(eval-matrix spec section 4)")
    evsw.add_argument("--stage", choices=("A", "B", "C", "D"),
                      help="the economics-matrix stage; omit when --providers is given")
    evsw.add_argument("--resume", dest="resume", action="store_true", default=True,
                      help="resume past recorded trials (default)")
    evsw.add_argument("--no-resume", dest="resume", action="store_false",
                      help="re-plan the stage from zero (recorded trials still "
                           "never re-run - evals.jsonl is the spend ledger)")
    evsw.add_argument("--dry-run", action="store_true",
                      help="print the plan (configs, task counts, projected "
                           "trials, ceiling) and launch nothing")
    evsw.add_argument("--workspace", default=None, help="the folder holding the repos "
                      "(default: WORKSPACE_ROOT, else this checkout's parent)")
    from agentflow_loop.cli_commands import eval_sweep_cmd
    eval_sweep_cmd.add_arguments(evsw)
    eco = evsub.add_parser("economics", help="cost per passed task by config and task size "
                                           "(marginal, fully loaded, quota%%) plus a recommended "
                                           "routing table - a report, not a policy")
    eco.add_argument("--file", default=None, help="evals.jsonl (default state_dir/evals)")
    eco.add_argument("--json", action="store_true")
    eco.add_argument("--since", default=None, help="YYYY-MM-DD: only trials started on or after")
    evm = evsub.add_parser("matrix", help="the model x role report: pass@1/pass^3 "
                                        "[Wilson 95%%] per cell, infra-lost, median "
                                        "minutes, marginal cost and the ramp-stage "
                                        "recommendation - a report, not a policy "
                                        "(eval-matrix spec sections 4-5)")
    from agentflow_loop.cli_commands import eval_matrix_cmd
    eval_matrix_cmd.add_arguments(evm)
    evl = evsub.add_parser("ladder", help="the model ladder: per task family, each "
                           "measured config's fair pass@1 [Wilson 95%%], pass^3, "
                           "infra share, cost per resolved trial and median "
                           "minutes, cheapest first - the floor rung marked "
                           "(report only; `ladder run` spends under the same D1 "
                           "eval share)")
    evl.add_argument("--families", default=None,
                     help="only these families, comma-separated")
    evl.add_argument("--json", action="store_true")
    evl.add_argument("--file", default=None, help="evals.jsonl (default state_dir/evals)")
    evl.add_argument("--tasks", default=None,
                     help="tasks folder (default docs/evals/tasks)")
    elsub = evl.add_subparsers(dest="ladder_cmd")
    elr = elsub.add_parser("run", help="eval run several configs in sequence under "
                           "one shared D1 eval share - it stops where the share "
                           "is spent and reports how far each config got")
    elr.add_argument("--configs", required=True,
                     help="comma-separated configs, agent[:model[:type[:persona]]] "
                          "- every config carries the same resolved scaffold "
                          "(a mixed template refuses)")
    elr.add_argument("--task", action="append", default=None, help="a task id (repeatable)")
    elr.add_argument("--suite", default=None, help="capability | regression")
    elr.add_argument("--k", type=int, default=3, help="trials per task (default 3 - "
                     "enough to measure pass^3)")
    elr.add_argument("--max-credits", type=float, default=None,
                     help="an extra credit ceiling; Devin evals always stop at 10%% "
                          "of the [budget] daily runs/minutes (D1)")
    elr.add_argument("--timeout", type=float, default=60.0, help="minutes per trial")
    elr.add_argument("--tasks", default=None, help="tasks folder (default docs/evals/tasks)")
    elr.add_argument("--workspace", default=None)
    elr.add_argument("--out", default=None, help="where evals.jsonl goes "
                     "(default state_dir/evals)")
    elr.add_argument("--keep", action="store_true", help="keep each trial's checkout")
    elr.add_argument("--include-contract-gaps", action="store_true",
                     help="run tasks whose contract check scored 'gap' anyway "
                          "(default: skip them with a reason)")
    evrd = evsub.add_parser("readiness", help="the fine-tune readiness gauge (spec "
                            "2026-09-25-model-economics 7b): READY only when all four "
                            "checks pass - trajectories, kind coverage, eval health, "
                            "skill share - read from the exported silver.jsonl and "
                            "evals.jsonl, never a live re-derivation")
    evrd.add_argument("--workspace", default=None, help="accepted for parity with the "
                        "other eval verbs; the gauge reads only the exported "
                        "state_dir files, so nothing reads it today")
    evrd.add_argument("--json", action="store_true")
    evh2 = evsub.add_parser("horizon", help="phase 5: the METR-style 50%% time "
                            "horizon per config - a logistic fit of fair-trial "
                            "success over ln(human_minutes), CI resampling "
                            "tasks (read-only)")
    evh2.add_argument("--file", default=None, help="evals.jsonl (default state_dir/evals)")
    evh2.add_argument("--draws", type=int, default=None,
                      help="bootstrap draws per config (default 400)")
    evh2.add_argument("--json", action="store_true")
    evj = evsub.add_parser("judge", help="phase 5 secondary grader: a free-lane "
                           "model judge (different family than the agents) "
                           "answers accept/sendback + kept/crept on the newest "
                           "fair trials' transcripts -> judge.jsonl (advisory "
                           "only; calibrated by judge-calibrate; refuses "
                           "without --send-transcripts or [free] judge_egress)")
    evj.add_argument("--file", default=None, help="evals.jsonl (default state_dir/evals)")
    evj.add_argument("--tasks", default=None, help="tasks folder (default docs/evals/tasks)")
    evj.add_argument("--limit", type=int, default=None,
                     help="max trials to judge (default 20)")
    evj.add_argument("--out", default=None, help="judge.jsonl's folder "
                     "(default state_dir/evals)")
    evj.add_argument("--send-transcripts", action="store_true",
                     help="opt in to transcript text leaving the machine for "
                          "the free lane (or set [free] judge_egress = true in "
                          "agentflow.toml); prompts are redacted first")
    evjc = evsub.add_parser("judge-calibrate", help="replay labelled Reviews "
                            "(Robert's accept/send-back) through the judge and "
                            "report Cohen's kappa vs his labels - the judge "
                            "counts only at kappa >= 0.6; report -> "
                            "docs/state/Eval_Judge_Calibration.md (same "
                            "transcript-egress opt-in as judge)")
    evjc.add_argument("--limit", type=int, default=None,
                      help="labelled Reviews to replay (default 30)")
    evjc.add_argument("--signal", choices=("review", "log"), default="review",
                      help="what the judge sees: 'review' (default) = the diff "
                           "stat, verify evidence and review findings the Review "
                           "was decided on; 'log' = the legacy run-log tail "
                           "(the kappa-0.07 baseline prompt)")
    evjc.add_argument("--judge-model", dest="judge_model", default=None,
                      metavar="PROVIDER:SLUG", help="pin the judge to one "
                           "provider:slug (e.g. openrouter:nvidia/x:free); a "
                           "row served by any other model scores 'error'")
    evjc.add_argument("--pin-items", dest="pin_items", default=None,
                      metavar="PATH", help="the pinned item set (default "
                           "<state_dir>/evals/judge_pinned.json): written on "
                           "the first run, replayed - same ids - after")
    evjc.add_argument("--workspace", default=None, help="the folder holding the repos")
    evjc.add_argument("--out", default=None, help="the report path")
    evjc.add_argument("--send-transcripts", action="store_true",
                      help="opt in to transcript text leaving the machine for "
                           "the free lane (or set [free] judge_egress = true in "
                           "agentflow.toml); prompts are redacted first")
    evtr = evsub.add_parser("transcript-review", help="phase 5 weekly packet: 5 "
                            "failed attempts sampled from the last 7 days, "
                            "with transcript paths and the review questions, "
                            "-> <state_dir>/evals/transcript-review/<week>.md "
                            "(deterministic per ISO week; a specialists job's "
                            "skip_if matches the 'already written' sentinel)")
    evtr.add_argument("--n", type=int, default=None, help="failures to sample (default 5)")
    evtr.add_argument("--week", default=None, help="ISO week label (default: current)")
    evtr.add_argument("--workspace", default=None, help="the folder holding the repos")
    evtr.add_argument("--out", default=None, help="the packet folder")
    evtr.add_argument("--force", action="store_true",
                      help="rewrite this week's packet even if it exists")
    evdl = evsub.add_parser("daily", help="the once-a-day provider sweep a scheduler "
                            "fires (Eval_Daily_Schedule): the [evals.daily] gate, the "
                            "provider rotation, eval_sweep's guards, one daily.jsonl "
                            "line and the weekly Eval_Matrix.md refresh - disabled "
                            "by default")
    from agentflow_loop import eval_daily
    eval_daily.add_arguments(evdl)


def dispatch(args) -> int:
    # Settings-free like verify: it reads only git-tracked directive files.
    if args.eval_cmd == "deaths":
        from agentflow_loop import deaths
        return deaths.main(args)
    if args.eval_cmd == "results" and getattr(args, "reviewer", False):
        from agentflow_loop import eval_review
        return eval_review.results_main(args)
    if args.eval_cmd in ("results", "gate"):
        from agentflow_loop import eval_stats
        return eval_stats.main(args)
    if args.eval_cmd == "run":
        if getattr(args, "reviewer_suite", None) is not None:
            from agentflow_loop import eval_review
            return eval_review.main(args)
        from agentflow_loop import eval_run
        return eval_run.main(args)
    if args.eval_cmd == "sweep":
        if getattr(args, "providers", None):
            from agentflow_loop.cli_commands import eval_sweep_cmd
            return eval_sweep_cmd.main(args)
        if not getattr(args, "stage", None):
            print("eval sweep needs --stage <A|B|C|D> or --providers <list>")
            return 2
        from agentflow_loop import model_sweep
        return model_sweep.main(args)
    if args.eval_cmd in ("harvest", "tasks"):
        from agentflow_loop import eval_tasks
        return (eval_tasks.main_harvest if args.eval_cmd == "harvest"
                else eval_tasks.main_tasks)(args)
    if args.eval_cmd == "rows":
        from agentflow_loop import silver
        return silver.main(args)
    if args.eval_cmd == "harvest-runs":
        from agentflow_loop import trajectory
        return trajectory.main(args)
    if args.eval_cmd == "template":
        from agentflow_loop import template_candidates
        return template_candidates.main(args)
    if args.eval_cmd == "readiness":
        from agentflow_loop import readiness
        return readiness.main(args)
    if args.eval_cmd == "economics":
        # settings-free like the rest of `eval`: reads evals.jsonl and the
        # task.tomls; [economics] prices degrade to unset without a config.
        from agentflow_loop import eval_economics
        return eval_economics.main(args)
    if args.eval_cmd == "matrix":
        # settings-free like economics: reads evals.jsonl, free_outcomes.jsonl
        # and the ramp state; missing pieces degrade to empty.
        from agentflow_loop.cli_commands import eval_matrix_cmd
        return eval_matrix_cmd.main(args)
    if args.eval_cmd == "ladder":
        from agentflow_loop import eval_ladder
        return eval_ladder.main(args)
    if args.eval_cmd == "horizon":
        from agentflow_loop import eval_horizon
        return eval_horizon.main(args)
    if args.eval_cmd == "judge":
        from agentflow_loop import eval_judge
        return eval_judge.main_judge(args)
    if args.eval_cmd == "judge-calibrate":
        from agentflow_loop import eval_judge
        return eval_judge.main_calibrate(args)
    if args.eval_cmd == "transcript-review":
        from agentflow_loop import eval_transcript_review
        return eval_transcript_review.main(args)
    if args.eval_cmd == "daily":
        from agentflow_loop import eval_daily
        return eval_daily.main(args)
    from agentflow_loop import scorecard
    return scorecard.main(None, args)
