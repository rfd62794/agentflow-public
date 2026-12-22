# Context for the reviewer

`agentflow install-task collective` refused with "doctor has failures" because doctor's
fastpath check fails when the very task being installed is not registered yet, and
when peer installs are unreachable during setup. The fix must let installation proceed
in those two cases without weakening the gate for any other doctor failure. The test
must cover both the exempt and the non-exempt path.
