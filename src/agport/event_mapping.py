"""Map provider tool lifecycles into the version 1 agent-port journal."""

import re

TOOL_KINDS = {
    "shell": {"Bash", "PowerShell", "commandExecution", "command_execution", "run_command"},
    "read": {"Read", "read_file", "view_file", "view_file_outline", "list_dir"},
    "write": {"Write", "write_file", "write_to_file"},
    "edit": {
        "Edit",
        "MultiEdit",
        "NotebookEdit",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "file_change",
        "fileChange",
    },
    "search": {"Grep", "Glob", "grep_search", "find_by_name"},
    "web": {"WebFetch", "WebSearch", "webSearch", "web_search", "search_web", "read_url_content"},
    "agent": {"Agent", "Task", "collabAgentToolCall", "collab_tool_call", "invoke_subagent"},
    "mcp": {"mcpToolCall", "mcp_tool_call", "call_mcp_tool"},
}
KIND = {name: kind for kind, names in TOOL_KINDS.items() for name in names}
CHANGES = {
    "add": "add",
    "create": "add",
    "delete": "delete",
    "remove": "delete",
    "update": "update",
    "modify": "update",
}
CODEX_METHODS = (
    "item/started",
    "item/completed",
    "item/commandExecution/outputDelta",
    "item/fileChange/outputDelta",
    "turn/plan/updated",
    "thread/tokenUsage/updated",
)


def field(obj, *keys):
    for key in keys:
        if key in obj:
            return obj[key]


def tool_kind(name):
    if name.startswith("mcp__"):
        return "mcp"
    return KIND.get(name, "other")


class ProviderEvents:
    def __init__(self, write, accounting, secrets):
        self.write = write
        self.accounting = accounting
        self.secrets = secrets
        self.pending = {}
        self.finished = set()
        self.tails = {}
        self.serial = 0

    def call(self, ident, name, args, raw, *, kind=None, parent=None, server=None):
        if not isinstance(ident, (int, str)) or not str(ident):
            self.serial += 1
            ident = f"synthetic-{self.serial}"
        ident = str(ident)
        if ident in self.pending or ident in self.finished:
            return ident
        if not isinstance(name, str):
            name = "unknown"
        kind = kind or tool_kind(name)
        data = {"call_id": ident, "name": name, "kind": kind, "input": args}
        if parent:
            data["parent_call_id"] = parent
        if server:
            data["server"] = server
        self.write("tool_call", data, raw)
        fields = args if isinstance(args, dict) else {}
        path = field(fields, "file_path", "path", "TargetFile", "FilePath", "Path", "notebook_path")
        self.pending[ident] = (kind, path, parent)
        if name in ("TodoWrite", "update_steps"):
            event, key = ("todo", "todos") if name == "TodoWrite" else ("plan", "steps")
            if not isinstance(fields.get(key), list):
                return ident
            progress = {"call_id": ident, "items": fields[key]}
            if parent:
                progress["parent_call_id"] = parent
            self.write(event, progress)
        return ident

    def output(self, ident, value, failed, raw, *, code=None, error=None, changes=None, diff=None):
        ident = str(ident)
        if ident in self.finished:
            return
        self.finished.add(ident)
        self.flush(ident)
        kind, path, parent = self.pending.pop(ident, (None, None, None))
        data = {"call_id": ident, "output": value, "is_error": bool(failed or error)}
        if type(code) is int:
            data["exit_code"] = code
            data["is_error"] |= code != 0
        if error:
            data["error"] = error
        if parent:
            data["parent_call_id"] = parent
        self.write("tool_output", data, raw)
        if data["is_error"]:
            return
        if changes is None and path and kind in ("write", "edit"):
            changes = [{"path": path, "kind": "add" if kind == "write" else "update", "diff": diff}]
        if isinstance(changes, list):
            for change in changes:
                if not isinstance(change, dict) or not change.get("path"):
                    continue
                op = field(change, "kind", "change", "type")
                if isinstance(op, dict):
                    op = op.get("type")
                item = {
                    "call_id": ident,
                    "path": change["path"],
                    "change": CHANGES.get(str(op), "update"),
                }
                if change.get("diff") is not None:
                    item["diff"] = change["diff"]
                if parent:
                    item["parent_call_id"] = parent
                self.write("file_change", item)

    def stream(self, ident, delta):
        if not isinstance(delta, str) or not delta:
            return
        ident = str(ident)
        # A credential can cross stream frames. Hold just the possible prefix,
        # never persist the unfiltered delta as a raw debug record.
        text = self.tails.pop(ident, "") + delta
        hold = 0
        for secret in self.secrets:
            if not secret:
                continue
            text = text.replace(secret, "[redacted]")
            for n in range(min(len(secret) - 1, len(text)), hold, -1):
                if text.endswith(secret[:n]):
                    hold = n
                    break
        if hold:
            text, self.tails[ident] = text[:-hold], text[-hold:]
        if text:
            self.write("tool_output_delta", {"call_id": ident, "output": text})

    def flush(self, ident):
        if text := self.tails.pop(ident, None):
            self.write("tool_output_delta", {"call_id": ident, "output": text})

    def finish(self):
        for ident in list(self.tails):
            self.flush(ident)

    def claude(self, event):
        if event.get("isReplay"):
            return
        kind = event.get("type")
        parent = event.get("parent_tool_use_id")
        if kind == "system" and event.get("subtype") == "init":
            self.accounting.model = event.get("model") or self.accounting.model
        if kind == "result" and not parent:
            self.accounting.claude_result(event)
        if kind not in ("assistant", "user"):
            return
        message = event.get("message")
        if not isinstance(message, dict):
            return
        if kind == "assistant":
            model = message.get("model")
            if model and not parent:
                self.accounting.model = model
            self.accounting.model_call(
                message.get("usage"),
                message.get("id") or event.get("uuid"),
                model=model,
                parent=parent,
            )
        blocks = message.get("content")
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if kind == "assistant" and block.get("type") == "tool_use":
                self.call(
                    block.get("id"), block.get("name"), block.get("input"), block, parent=parent
                )
            elif kind == "user" and block.get("type") == "tool_result" and block.get("tool_use_id"):
                extra = event.get("tool_use_result")
                extra = extra if isinstance(extra, dict) else {}
                changes = None
                if extra.get("filePath") and extra.get("type") in ("create", "update"):
                    changes = [
                        {
                            "path": extra["filePath"],
                            "kind": extra["type"],
                            "diff": extra.get("structuredPatch"),
                        }
                    ]
                self.output(
                    block["tool_use_id"],
                    block.get("content"),
                    block.get("is_error"),
                    block,
                    code=field(extra, "exitCode", "exit_code"),
                    changes=changes,
                    diff=extra.get("structuredPatch"),
                )

    def codex(self, event):
        """Both exec and app-server, after checking the thread and turn."""
        method = event.get("method") or event.get("type")
        data = event.get("params", event)
        if method == "thread/tokenUsage/updated":
            self.accounting.codex(data.get("tokenUsage"))
        elif method == "turn.completed":
            self.accounting.codex(data.get("usage"))
        elif method in ("item/commandExecution/outputDelta", "item/fileChange/outputDelta"):
            self.stream(data.get("itemId"), data.get("delta"))
        elif method == "turn/plan/updated":
            self.write("plan", {"items": data.get("plan", [])}, event)
        elif method in (
            "item/started",
            "item.started",
            "item.updated",
            "item/completed",
            "item.completed",
        ):
            item = data.get("item")
            if not isinstance(item, dict):
                return
            name = item.get("type")
            if name in ("todo_list", "todoList"):
                self.write("todo", {"items": item.get("items", [])}, event)
                return
            if name == "plan" and method in ("item/completed", "item.completed"):
                if isinstance(item.get("text"), str):
                    self.write("plan", {"items": [{"text": item["text"]}]}, event)
                return
            if name not in KIND and name not in ("dynamicToolCall", "dynamic_tool_call"):
                return
            kind = tool_kind(name)
            if kind == "shell":
                args = {k: item[k] for k in ("command", "cwd") if k in item}
            elif kind == "edit":
                args = {"changes": item.get("changes", [])}
            elif kind == "web":
                args = {"query": item.get("query"), "action": item.get("action")}
            elif kind == "agent":
                args = {
                    k: item[k]
                    for k in ("prompt", "receiverThreadIds", "receiver_thread_ids", "model")
                    if k in item
                }
            else:
                args = item.get("arguments")
            ident = self.call(
                item.get("id"),
                item.get("tool") or name,
                args,
                event,
                kind=kind,
                server=item.get("server"),
                parent=item.get("parentToolCallId"),
            )
            if method in ("item/completed", "item.completed"):
                result = field(
                    item,
                    "aggregatedOutput",
                    "aggregated_output",
                    "result",
                    "contentItems",
                    "content_items",
                    "agentsStates",
                    "agents_states",
                    "changes",
                )
                failed = (
                    item.get("status") in ("failed", "declined", "cancelled", "canceled", "error")
                    or item.get("success") is False
                )
                if isinstance(result, dict):
                    failed |= bool(field(result, "isError", "is_error"))
                self.output(
                    ident,
                    result,
                    failed,
                    event,
                    code=field(item, "exitCode", "exit_code"),
                    error=item.get("error"),
                    changes=item.get("changes") if kind == "edit" else None,
                )

    def agy(self, kind, data):
        if kind == "init":
            self.accounting.model = data.get("model") or self.accounting.model
        if kind != "step_update":
            return
        step = data.get("step_index")
        ident = f"step-{step}"
        done = data.get("state") in ("DONE", "ERROR", "FAILED")
        if data.get("step_type") == "agent_response" and done:
            self.accounting.model_call(data.get("usage"), ident, model=data.get("model"))
        if data.get("step_type") != "tool":
            return
        tool = data.get("tool_info") or {}
        name = tool.get("name") or data.get("tool_name") or "unknown"
        self.call(ident, name, tool.get("parameters"), tool, parent=data.get("parent_call_id"))
        if done:
            code = tool.get("exit_code")
            output = tool.get("output")
            if (
                name == "run_command"
                and isinstance(output, str)
                and (matched := re.match(r"Command exited with code (-?\d{1,10})\.", output))
            ):
                code = int(matched[1])
            self.output(
                ident,
                output,
                data["state"] != "DONE",
                tool,
                code=code,
                error=tool.get("error"),
                diff=tool.get("diff"),
            )
