---
name: dev-factory-start
description: Start a Dev Factory run when the user explicitly asks to start or launch Dev Factory for a Jira issue key. Do not use for discussion, status, or monitoring.
argument-hint: "[JIRA-ISSUE-KEY]"
---

Start the requested run from this session.

1. Use the issue key from `$ARGUMENTS` or the explicit user request. Require exactly one key matching `[A-Z][A-Z0-9_]*-[1-9][0-9]*`. Ask for the key if it is missing or ambiguous.
2. Read `${CLAUDE_SKILL_DIR}/driver.json`. Use the absolute driver path in its `driver` field. If the registration or executable is missing, report that the operator needs to install and register the Local Dev v3 driver.
3. Choose one UUID for this user launch request. Call the following command with the actual values and shell-quote each argument. Use the same literal operation UUID on retries, including after a lost response. Use a fresh UUID for a deliberate new user request.

   `<registered-driver> start <issue-key> --operation <operation-uuid> --operator-session ${CLAUDE_SESSION_ID}`

4. Report the returned run ID and status. If the run paused or the driver rejected the input, report the reason and next action the driver supplied. Keep the operation UUID available for retry. The detached driver owns the attempt after acknowledgement.
