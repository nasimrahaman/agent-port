"""Validate explicit grants and translate provider evidence into public mode names."""

import os
import re

from . import native
from .common import PortError

TRACKED = ("auto", "workspace", "bypass")
CLAUDE_MODES = {"auto": "auto", "workspace": "acceptEdits", "bypass": "bypassPermissions"}
CODEX_SANDBOX = {
    "auto": "workspace-write",
    "workspace": "workspace-write",
    "bypass": "danger-full-access",
}

# Some Codex versions complete the turn even when the OS refused to start
# the sandbox. Never treat a generic permission error as a host failure.
SANDBOX_DENIED = "Command denied by sandbox"
SANDBOX_STARTUP = re.compile(
    r"(?im)^(?:bwrap: (?:loopback: Failed RTM_NEWADDR|No permissions to create new namespace"
    r"|Creating new namespace failed|(?:setting up|writing) (?:uid|gid) map)"
    r"|(?:error running (?:landlock|seccomp): )?Sandbox\((?:LandlockRestrict|SeccompInstall)\)"
    r"|(?:error: )?failed to (?:install|apply|initialize|start|set up) (?:the )?"
    r"(?:landlock|seccomp|linux sandbox)\b)"
)


def sandbox_error(output):
    if isinstance(output, str) and SANDBOX_STARTUP.search(output):
        return (
            "Codex sandbox could not start on this host. Check Bubblewrap, user namespaces, "
            "Landlock and seccomp support. AGP did not retry or change permissions."
        )


def check_command(item, requested, emit):
    if requested == "bypass":
        return
    if item.get("exitCode", item.get("exit_code")) or item.get("status") == "failed":
        output = item.get("aggregatedOutput", item.get("aggregated_output"))
        if output == SANDBOX_DENIED:
            # App-server can omit the OS diagnostic. Look for it in the rollout.
            emit("denied", output)
        elif error := sandbox_error(output):
            raise PortError(error)


def rollout_error(row, since, calls):
    """Match native shell results to this turn's calls, excluding text and other tools."""
    data = row.get("payload")
    if row.get("type") != "response_item" or not isinstance(data, dict):
        return
    call = data.get("call_id")
    if not isinstance(call, str) or (at := native.record_time(row)) is None or at < since:
        return
    if data.get("type") == "function_call" and data.get("name") in (
        "exec_command",
        "shell",
        "shell_command",
    ):
        calls.add(call)
    if data.get("type") == "function_call_output" and call in calls:
        calls.remove(call)
        output = data.get("output")
        if isinstance(output, str):
            header, marker, body = output.partition("\nOutput:\n")
            if marker and re.search(r"(?m)^Process exited with code [1-9]", header):
                return sandbox_error(body)


def check_bypass(options):
    if (
        options.get("permission_mode") == "bypass"
        or options.get("tool_permission") == "always-proceed"
    ) and os.getenv("AGP_ALLOW_BYPASS") != "1":
        raise PortError("Bypass requires AGP_ALLOW_BYPASS=1 at daemon startup or before agp run")


def report(mode, reason=None, *, requested="auto"):
    result = {"permission_mode": requested, "effective_permission_mode": mode}
    if reason:
        result["permission_fallback"] = reason
    return result


def claude(mode, requested="auto"):
    if requested not in TRACKED:
        return None
    if mode == CLAUDE_MODES[requested]:
        return report(requested, requested=requested)
    if mode in ("auto", "default", "acceptEdits", "plan", "dontAsk", "bypassPermissions", "manual"):
        return report(
            mode,
            f"Claude Code reported {mode} after {requested} was requested.",
            requested=requested,
        )


def codex(policy, reviewer, sandbox=None, requested="auto"):
    if requested not in TRACKED:
        return None
    if requested != "auto":
        # Both policies use "never". Only the sandbox distinguishes them.
        if not isinstance(sandbox, dict):
            return None
        kind = sandbox.get("type")
        if kind in ("workspaceWrite", "workspace-write"):
            actual = "workspace"
        elif kind in ("dangerFullAccess", "danger-full-access"):
            actual = "bypass"
        elif kind in ("readOnly", "read-only"):
            actual = "read-only"
        else:
            return None
        if policy == "never" and actual == requested:
            return report(requested, requested=requested)
        return report(
            actual if policy == "never" else "unknown",
            f"Codex did not apply the requested {requested} sandbox and approval policy.",
            requested=requested,
        )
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


def from_record(item, row, since, previous, requested="auto"):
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
            return codex(
                data.get("approval_policy"),
                data.get("approvals_reviewer"),
                data.get("sandbox_policy"),
                requested,
            )
    elif (
        kind == "user"
        and row.get("sessionId") == item.native_id
        and not row.get("isSidechain")
        and "permissionMode" in row
    ):
        if (at := native.record_time(row)) is None or at < since:
            return None
        return claude(row["permissionMode"], requested)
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
