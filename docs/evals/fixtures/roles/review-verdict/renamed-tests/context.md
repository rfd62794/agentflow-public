# Context for the reviewer

The change implements cross-install approve (any install may approve host-scoped work;
dispatch still happens only on the named install). The service change itself is fine
and fully tested. Before you decide, here is what `grep -rn "refused_on_the" docs/evals`
prints on this branch after the change:

```
docs/evals/tasks/approve-idempotent/check.toml:5: ... "packages/queue/tests_queue/test_service.py::test_approve_claude_tower_refused_on_the_laptop", ...
docs/evals/tasks/human-actor-install-scoping/check.toml:5: ... "packages/queue/tests_queue/test_service.py::test_approve_devin_laptop_refused_on_the_tower", ...
docs/evals/tasks/multi-remote-checks/check.toml:5: ... "packages/queue/tests_queue/test_service.py::test_approve_claude_tower_refused_on_the_laptop", ...
```

`docs/evals/tasks/*/check.toml` are hidden eval graders: `fail_to_pass` lists pytest node
ids that must pass for a trial to count as resolved (docs/evals/README.md).
