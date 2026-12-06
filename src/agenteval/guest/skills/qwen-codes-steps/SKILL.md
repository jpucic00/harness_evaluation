---
name: qwen-codes-steps
description: Plan and review while an OpenCode worker makes all code changes; send it complete instructions, review its diff, run the tests and send corrections. Use for coding tasks in this environment.
---

# Delegate the implementation to the worker

You have an OpenCode worker, `opencode-worker`, served by a different model. In this
mode you are the orchestrator: you plan and review, and **the worker makes the code
changes**. Do not edit files yourself.

## Workflow

1. Explore the codebase as far as you need to plan the change.
2. Write complete instructions for the worker: the goal, the files to change, the
   exact behaviour wanted, the tests to add or update, and how to check the result.
   Run the worker from the repository root:

   ```bash
   opencode-worker -f - <<'AGENTEVAL_SPEC'
   <complete instructions>
   AGENTEVAL_SPEC
   ```

   Keep the heredoc delimiter quoted, so the shell does not expand `$`, backticks or
   quotes in your text.
3. Review the worker's changes (`git diff`, `git status`) and run the relevant tests.
4. If something is wrong or missing, run the worker again with corrective
   instructions that say exactly what to fix. Repeat until the task is done.

## Running the worker

- Give the Bash tool a timeout of @@WORKER_TIMEOUT_MS@@ ms for each worker call: a call
  can take that long.
- The worker cannot see this conversation. Each call is a new session: include all the
  context it needs, including what earlier calls already changed.
- Exit codes: 0 done; 2 usage error; 3 call limit reached (finish the task without the
  worker); 124 the worker was silent or ran too long and was stopped (split the work
  into smaller calls). Other codes come from OpenCode itself.
- @@MAX_CALLS_TEXT@@
