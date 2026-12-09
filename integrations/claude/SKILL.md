---
name: dev-factory-start
description: Start a Dev Factory run when the user explicitly asks to start or launch Dev Factory for a Jira issue key. Do not use for discussion, status, or monitoring.
argument-hint: "[JIRA-ISSUE-KEY]"
---

Start the requested run from this session.

1. Use the issue key from `$ARGUMENTS` or the explicit user request. Require exactly one key matching `[A-Z][A-Z0-9_]*-[1-9][0-9]*`. Ask for the key if it is missing or ambiguous.
2. Read `${CLAUDE_SKILL_DIR}/driver.json` for the absolute `driver` path. If registration is missing, report that the operator needs to register the Local Dev v3 driver.
3. Use operation ID `${CLAUDE_SESSION_ID}-1` for the first launch request in this session. Increment the suffix for each deliberate new launch request. For a retry, copy that request's exact operation ID from the conversation. The operation ID is a literal string derived from this conversation.
4. Call Bash once with the following launch command, replacing the placeholders with the actual values. Shell-quote the driver path. The launch command itself checks the executable, validates the request, and returns diagnostics.

   `<registered-driver> start <issue-key> --operation <operation-id> --operator-session ${CLAUDE_SESSION_ID}`

5. Report the returned run ID and status, or the reason and next action from the driver. Include the operation ID if a retry is needed.
