---
name: qwen-codes-spec
description: Plan-then-execute with an OpenCode worker; explore read-only, write one complete spec, hand it to the worker in a single run, then verify (at most one corrective run). Use for coding tasks in this environment.
---

# Plan, then let the worker execute

You have an OpenCode worker, `opencode-worker`, served by a different model. In this
mode you work in three phases. Do not edit files yourself.

## 1. Plan

Explore the codebase read-only until you understand the change. Then write one complete
spec to a file outside the repository (for example `/tmp/spec.md`):

- the files to change and the exact changes,
- the tests to add or update,
- the commands that check the result and the acceptance criteria.

The worker cannot see this conversation: the spec must stand on its own.

## 2. Execute

Run the worker once with the spec, from the repository root:

```bash
opencode-worker -f /tmp/spec.md
```

## 3. Verify

Review the changes (`git diff`, `git status`) and run the checks from the spec. If
something is wrong, you may run **one** corrective call with a short spec that says
exactly what to fix. Use at most two worker calls in total, then finish.

## Running the worker

- Give the Bash tool a timeout of @@WORKER_TIMEOUT_MS@@ ms for each worker call: a call
  can take that long.
- Exit codes: 0 done; 2 usage error; 3 call limit reached (finish without the worker);
  124 the worker was silent or ran too long and was stopped. Other codes come from
  OpenCode itself.
- @@MAX_CALLS_TEXT@@
