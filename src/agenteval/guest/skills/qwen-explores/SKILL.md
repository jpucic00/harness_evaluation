---
name: qwen-explores
description: Send read-only codebase research (where code lives, how it works, which call sites exist) to an OpenCode worker, then make every code change yourself. Use for coding tasks in this environment.
---

# Research with the worker, edit yourself

You have an OpenCode worker, `opencode-worker`, served by a different model. In this
mode the worker only **researches**: it reads the code and answers questions. You make
every code change yourself.

**All codebase research goes to the worker.** Do not search or browse the repository
yourself: no `grep`, `rg`, `find`, `ls -R`, `git grep`, Grep, Glob or Explore subagents,
and do not read files to find out where or how something works. Your first step is a
worker call. After the worker has answered, open only the files you are about to change
or whose exact lines you need to check, and run builds and tests as usual. If an answer
is incomplete, ask the worker a follow-up question instead of searching yourself.

## Workflow

1. Read the task. Decide what you need to know about the codebase: where the relevant
   code lives, how it works, which callers, tests and configuration are involved.
2. Ask the worker. Run it read-only from the repository root (or the directory to
   research):

   ```bash
   opencode-worker --read-only -f - <<'AGENTEVAL_SPEC'
   <your research questions, with everything the worker needs to know>
   AGENTEVAL_SPEC
   ```

   Keep the heredoc delimiter quoted, so the shell does not expand `$`, backticks or
   quotes in your text. Ask for file paths, line numbers and short code excerpts, so
   you can check the answer quickly. Start several smaller research calls rather than
   one huge one if the questions are independent.
3. Check what the worker found where it matters (open those files, do not search),
   then make the changes yourself with your own tools.
4. Run the relevant tests and fix what fails. Finish when the task is done.

## Running the worker

- Give the Bash tool a timeout of @@WORKER_TIMEOUT_MS@@ ms for each worker call: a call
  can take that long.
- The worker cannot see this conversation. Each call is a new session: include all the
  context it needs.
- `--read-only` keeps the worker from editing files or running commands: it can only
  read, search and list files. Do not ask it to change or run anything.
- Exit codes: 0 done; 2 usage error; 3 call limit reached (continue without the
  worker); 124 the worker was silent or ran too long and was stopped (ask a smaller
  question). Other codes come from OpenCode itself.
- @@MAX_CALLS_TEXT@@
