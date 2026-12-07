# SKILL.md - Context Management & Execution Rules

## Context Efficiency Protocol
The primary goal is to maintain a high-signal context window. Avoid "Context Bloat" by following these rules:

### 1. The 64k Threshold
- The system has a 64k context limit.
- **Rule:** Any raw output from external tools (especially `grep`, `ls -l`, `docker logs`, or `curl`) that exceeds 50 lines must be processed before insertion.

### 2. Data Offloading (The "Dump" Rule)
- If a piece of data (log, JSON, or raw text) is primarily for **reference** and not for **immediate reasoning**, move it to `/ai-platform/workspace/tmp/`.
- Use `skill_tools.py`'s `dump_to_tmp` function to store these.
- **Reference Format:** In the primary context, only refer to the file path: `[Data dumped to: /ai-platform/workspace/tmp/filename.md]`.

### 3. State Persistence
- After every major completion of a sub-task or a logical "checkpoint" in a multi-step plan, update `_checkpoint.json`.
- Update the `current_task` and `last_action` keys.

### 4. Log Triage
- If a tool returns a multi-megabyte file or a huge stack trace:
    1. Route to sub-agent for noise filtering.
    2. Have the sub-agent extract only the core error/finding.
    3. Save the full trace in `workspace/tmp/` and only the summary in the main context.
