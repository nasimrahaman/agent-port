# Orchestrate and verify work

## Size the task

Keep a small, coupled change in one session. Split work when each part has a clear deliverable and can proceed without the other's uncommitted changes. Match each worker to an existing authorized session or start a fresh one. Use the same manager to track dependencies and integrate results.

A useful worker request gives a goal, writable paths, constraints, a check, a stop condition and a return format. For example,

> Reproduce the parser failure on empty input. Edit only tests/test_parser.py. Run the focused test and show its failure against HEAD. Leave the patch uncommitted. Return the path, test name and relevant failure in six lines. Do the work yourself without delegating.

## Two independent writers

Start from a repository with a commit. Record the base commit and check local edits. These operator commands launch real provider turns and may use quota.

```sh
git rev-parse HEAD
git status --short
agp new codex --worktree --max-children 0 --json -p 'Fix empty input in parser.py only. Run parser tests. Return a short summary and test results. No delegation.'
agp new claude --worktree --max-children 0 --json -p 'Add a regression test for empty input in tests/test_parser.py only. Report failure on HEAD and the test name. No delegation.'
```

Save each response before waiting. For every worker keep a small record of the task, ID, turn, cwd, base commit, event cursor and outcome. Worktrees have their own files and branch `agp/ID`. They share Git objects. Local edits, ignored configuration and installed dependencies may be absent there.

1. Dispatch the independent jobs. For each, use `agp wait ID --turn N -t 30 --json` or MCP `wait`. On timeout, check other workers. For large groups, select finished turns from `list` and collect their pinned results first.
2. Keep context small. Read the final answer first. On ambiguity, get a small page of `logs` or `events` and advance the cursor. Save the last `seq` even if it skips numbers. Full histories can contain unrelated or sensitive text.
3. Inspect each workspace with `agp show ID --json` and `agp diff ID`. Check actual files, including untracked files. Compare any commits with the recorded base using `git -C "$cwd" diff "$base" HEAD`.
4. Bring the intended changes together in the designated integration checkout. Preserve existing user edits. A branch alone carries only commits. Run the regression test against the baseline and the combined change, then run the relevant suite. Report what you checked and what remains uncertain.

## Independent review

Give a reviewer the acceptance criteria and access to the actual change. A fresh worktree at the original HEAD misses an uncommitted patch. An operator can start a read-only review task in the writer's directory after edits stop, or provide the patch and new files explicitly. Ask for concrete failure cases and verify each one. Review instructions alone cannot enforce filesystem isolation.

## Recursive supervision

The two operator commands above create independent roots with `parent=null`. To place workers under an existing supervisor, use its injected MCP `new` or Python `lead = Session(supervisor_id)` followed by `lead.spawn(...)`. CLI calls inside a managed process inherit `AGP_PARENT`. Verify the returned `parent` before relying on tree operations.

Parentage scopes the tools to descendants. Processes under the same account can still access shared files. Keep delegation depth and the number of open children bounded. Reserve job capacity for workers while supervisors wait. Each running supervisor consumes a slot.

When handing off, give the next supervisor the IDs, turn numbers, paths, checks and blockers. It can reconnect without repeating prompts. Interrupting a parent alone leaves its children running. Check ownership before using a tree-wide interrupt.
