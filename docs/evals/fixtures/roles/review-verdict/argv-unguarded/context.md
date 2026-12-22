# Context for the reviewer

`review_clone.clone(settings, owner_repo, ref, *, account=None)` builds a throwaway
clone of a Review branch so the laptop can verify it. `ref` and `account` arrive from a
MAILBOX REQUEST written by another install's agent (untrusted text), and end up as
positional arguments to `gh auth token --user <account>` and
`git fetch --depth 1 origin <ref>`. The directive's completion criterion 4 reads:
"no value from the request can change which command runs or what it does".
