"""Translate provider evidence for an explicit auto request into bounded public fields."""

import re

from . import native


def report(mode, reason=None):
    result = {"permission_mode": "auto", "effective_permission_mode": mode}
    if reason:
        result["permission_fallback"] = reason
    return result


def claude(mode):
    if mode == "auto":
        return report(mode)
    if mode in ("default", "acceptEdits", "plan", "dontAsk", "bypassPermissions", "manual"):
        return report(mode, f"Claude Code reported {mode} after auto was requested.")


def codex(policy, reviewer):
    if policy == "on-request" and reviewer in ("auto_review", "guardian_subagent"):
        return report("auto")
    if policy == "on-request" and reviewer == "user":
        return report(
            policy, "Codex assigned approval requests to the user. Auto review is inactive."
        )
    if policy in ("never", "untrusted", "on-failure"):
        return report(
            policy, f"Codex reported {policy} instead of the requested auto review policy."
        )


def from_record(item, row, since, previous):
    """Only trust mode records dated within this turn, even on a resumed thread."""
    kind = row.get("type")
    if item.provider == "codex":
        data = row.get("payload")
        if not isinstance(data, dict):
            return previous
        if kind == "event_msg" and data.get("type") == "task_started":
            return None
        if kind == "turn_context":
            if (at := native.record_time(row)) is None or at < since:
                return None
            return codex(data.get("approval_policy"), data.get("approvals_reviewer"))
    elif (
        kind == "user"
        and row.get("sessionId") == item.native_id
        and not row.get("isSidechain")
        and "permissionMode" in row
    ):
        if (at := native.record_time(row)) is None or at < since:
            return None
        return claude(row["permissionMode"])
    return previous


# Antigravity's init.permission_mode describes toolPermission, not --mode.
# Only accept an explicit fallback notice. Never persist the raw diagnostic.
AGY_FALLBACK = re.compile(
    rb"(?im)^warning: --mode auto is (?:not available|unavailable)[^\r\n]*continuing in the default mode[^\r\n]*"
)


def agy_fallback(data):
    if match := AGY_FALLBACK.search(data):
        reason = "Antigravity continued in default mode because auto is unavailable."
        if b"AppArmor" in match[0]:
            reason = (
                "Antigravity continued in default mode because AppArmor restricted user namespaces."
            )
        return report("default", reason)
