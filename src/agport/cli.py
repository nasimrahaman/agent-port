"""Command line for people and shell-based agents."""

import argparse
import json
import math
import sys
import time
from pathlib import Path

from . import __version__
from .adapters import ADAPTERS
from .client import Client, NativeWaitTimeout, Session
from .common import BACKENDS, OVERVIEW_BYTES, PROVIDERS, REPORT_STATES, PortError
from .context import describe as describe_context
from .options import SCHEMA_BYTES
from .prime import SKILL_DIR, TOPICS, guide
from .session_skills import MODES as SKILL_MODES
from .skill import SKILL_PROVIDERS, manage


def connection_options():
    options = argparse.ArgumentParser(prog="agp", add_help=False, allow_abbrev=False)
    options.add_argument(
        "-H",
        "--host",
        "--remote",
        metavar="[USER@]HOST",
        help="run the command on an SSH host or alias (before the subcommand)",
    )
    return options


def launch_arguments(p):
    p.add_argument("provider", choices=PROVIDERS)
    p.add_argument("-C", "--cwd")
    p.add_argument("-m", "--model")
    p.add_argument(
        "--endpoint", metavar="NAME", help="named provider profile in AGP_HOME/config.toml"
    )
    p.add_argument(
        "--base-url", metavar="URL", help="API base URL, requires an explicit key reference"
    )
    source = p.add_mutually_exclusive_group()
    source.add_argument("--api-key-env", metavar="VAR", help="environment variable holding the key")
    source.add_argument("--api-key-file", metavar="PATH", help="private file containing the key")
    p.add_argument("--effort", help="default reasoning effort, subject to model support")
    p.add_argument(
        "--sandbox", action="store_true", default=None, help="enable agy terminal sandbox"
    )
    tools = p.add_mutually_exclusive_group()
    tools.add_argument(
        "--allow-tool",
        dest="allowed_tools",
        action="append",
        help="Claude built-in to enable and approve, or agy allow rule (repeatable)",
    )
    tools.add_argument(
        "--tools",
        metavar="NAMES",
        help="Claude comma-separated built-ins to enable and approve, empty for none",
    )
    tools.add_argument(
        "--builtin-tools",
        metavar="NAMES",
        help="select Claude built-ins without granting approvals, comma-separated or empty",
    )
    p.add_argument(
        "--approve-tool",
        dest="approved_tools",
        action="append",
        metavar="RULE",
        help="preapprove a Claude built-in or agy rule without changing the catalog (repeatable)",
    )
    p.add_argument(
        "--deny-tool",
        dest="disallowed_tools",
        action="append",
        help="Claude built-in to disable or agy deny rule (repeatable)",
    )
    p.add_argument("--tool-permission", help="agy toolPermission preset")
    p.add_argument("--mcp-config", metavar="FILE", help="private agy MCP configuration file")
    p.add_argument("--instructions", help="persistent instructions to append for this session")
    p.add_argument("--output-schema", metavar="FILE", help="JSON Schema file for every answer")
    p.add_argument(
        "--max-runtime",
        type=float,
        metavar="SECONDS",
        help="interrupt each turn after this many seconds",
    )
    p.add_argument(
        "--max-tokens",
        type=int,
        help="token limit per turn (some backends report only at completion)",
    )
    p.add_argument(
        "--max-cost-usd", "--max-budget-usd", type=float, help="Claude USD limit per turn"
    )
    p.add_argument(
        "--add-dir",
        dest="add_dirs",
        metavar="DIR",
        action="append",
        help="grant an extra workspace directory (repeatable)",
    )
    p.add_argument(
        "--no-agp-tools",
        action="store_true",
        default=None,
        help="omit AGP MCP and delegation instructions (always on for run)",
    )


def parser():
    top = argparse.ArgumentParser(
        prog="agp",
        description="Persistent local agent sessions",
        parents=[connection_options()],
        allow_abbrev=False,
    )
    top.add_argument("--version", action="version", version=f"agport {__version__}")
    sub = top.add_subparsers(dest="command", required=True)

    def command(name, help, session=False):
        p = sub.add_parser(name, help=help, description=help)
        if session:
            p.add_argument("session", help="session ID or name")
        p.add_argument("--json", action="store_true", help="print machine-readable output")
        return p

    prime = command("prime", "print the offline agent guide or a detailed reference")
    section = prime.add_mutually_exclusive_group()
    section.add_argument("topic", choices=TOPICS, nargs="?", help="reference to read")
    section.add_argument("--path", action="store_true", help="print the bundled skill directory")
    skill = command("skill", "manage user-level links to the bundled agent-port skill")
    skill.add_argument("action", choices=("install", "status", "uninstall"))
    skill.add_argument(
        "provider",
        nargs="?",
        choices=SKILL_PROVIDERS,
        help="default: install for CLIs on PATH, check or uninstall for supported providers",
    )
    command("providers", "list managed backends and capabilities").add_argument(
        "--check",
        action="store_true",
        help="check CLI versions and login or default API key presence without sending prompts",
    )
    new = command("new", "create a session and optionally start a turn")
    run = sub.add_parser("run", help="run one foreground turn without a daemon or AGP journal")
    for p in (new, run):
        launch_arguments(p)
    run.add_argument("-p", "--prompt", required=True, help="prompt, or - for stdin")
    previous = run.add_mutually_exclusive_group()
    previous.add_argument(
        "--resume", metavar="NATIVE_ID", help="resume a saved native conversation"
    )
    previous.add_argument(
        "--continue",
        dest="continue_session",
        action="store_true",
        help="continue the latest conversation (Codex, Claude, agy)",
    )
    run.add_argument(
        "--no-session-persistence",
        "--ephemeral",
        dest="persist_session",
        action="store_false",
        help="disable native history for this invocation (Claude exec or new Codex thread)",
    )
    run.add_argument(
        "--pass-env",
        action="append",
        default=[],
        metavar="NAME",
        help="also export a different provider's API key by variable name",
    )
    run.add_argument(
        "--secret-env",
        action="append",
        default=[],
        metavar="NAME",
        help="redact this variable's value in output (repeatable)",
    )
    output_mode = run.add_mutually_exclusive_group()
    output_mode.add_argument("--json", action="store_true", help="print the final result object")
    output_mode.add_argument(
        "--stream-json", action="store_true", help="emit live JSON lines ending with one result"
    )
    new.add_argument("-n", "--name")
    new.add_argument(
        "--allow-endpoint",
        dest="allow_endpoints",
        action="append",
        metavar="[PROVIDER:]NAME",
        help="grant children a named profile (repeatable)",
    )
    new.add_argument(
        "--max-session-tokens", type=int, help="total token limit shared with descendants"
    )
    new.add_argument(
        "--max-session-cost-usd",
        "--max-session-budget-usd",
        type=float,
        help="total Claude USD limit shared with descendants",
    )
    new.add_argument(
        "--max-children", type=int, help="cap open direct AGP children (0 disables delegation)"
    )
    new.add_argument("--worktree", action="store_true", help="create a Git worktree from HEAD")
    new.add_argument("-p", "--prompt", help="initial prompt, or - for stdin")
    send = command("send", "start a turn, steer running work or queue when steering is unavailable")
    send.add_argument(
        "session",
        help="managed ID or name, claude:ID, codex:ID or agy:ID (saved sessions are adopted)",
    )
    send.add_argument("prompt", help="message, or - for stdin")
    send.add_argument("--effort", help="override effort for this managed exec or protocol turn")
    delivery = send.add_mutually_exclusive_group()
    delivery.add_argument(
        "--steer", action="store_true", help="only correct a running, steerable prompt"
    )
    delivery.add_argument(
        "--queue", action="store_true", help="reserve a separate turn or start immediately if idle"
    )
    delivery.add_argument("--new-turn", action="store_true", help="require an idle managed session")
    send.add_argument("--turn", type=int, help="require this active managed turn")
    delivery.add_argument(
        "--tmux",
        action="store_true",
        help="paste into an idle external Claude tmux pane and press Enter",
    )
    command("context", "read last observed context tokens for a managed or native session", True)
    compact = command("compact", "compact a managed exec or protocol session as a new turn", True)
    compact.add_argument("--instructions", help="what to preserve in the summary (Claude only)")
    wait = command("wait", "wait for a turn and print its answer", True)
    target = wait.add_mutually_exclusive_group()
    target.add_argument("--turn", type=int, help="managed turn number (default current or latest)")
    target.add_argument("--turn-id", help="pin a specific native Codex turn")
    target.add_argument("--next", action="store_true", help="wait for a new native completion")
    wait.add_argument("--after", type=int, help="wait from a native transcript cursor")
    for p in (new, send, compact, wait):
        if p != wait:
            p.add_argument(
                "-w", "--wait", action="store_true", help="wait for the reply and print it"
            )
        p.add_argument(
            "-t", "--timeout", type=float, help="wait deadline in seconds, leaves turn running"
        )
    ls = command("ls", "list open managed and external sessions")
    ls.add_argument("--managed", action="store_true", help="only show sessions managed by agp")
    ls.add_argument("-a", "--all", action="store_true", help="also include closed managed sessions")
    overview = command("overview", "summarize visible session progress, attention first")
    overview.add_argument("--managed", action="store_true", help="only managed sessions")
    overview.add_argument(
        "-a", "--all", action="store_true", help="include archived managed sessions"
    )
    overview.add_argument(
        "--attention",
        action="store_true",
        help="only blockers, input requests, failures, interruptions, permission denials and fallbacks",
    )
    overview.add_argument("--provider", choices=PROVIDERS)
    overview.add_argument("-C", "--cwd", help="restrict to this directory and its descendants")
    overview.add_argument("-n", "--limit", type=int, default=20, help="sessions per page, 1–100")
    overview.add_argument("--offset", type=int, default=0, help="resume at next_offset")
    overview.add_argument(
        "--max-bytes",
        type=int,
        default=OVERVIEW_BYTES,
        help="JSON byte budget, 1024–65536 (default %(default)s)",
    )
    report = command("report", "report progress from inside a running managed agent")
    report.add_argument("state", choices=REPORT_STATES)
    report.add_argument("summary", help="short update, request or blocker (up to 500 characters)")
    search = command(
        "search", "find the latest matching prompt or reply per session, including history"
    )
    search.add_argument("query", help="case-insensitive literal text")
    search.add_argument("--provider", choices=PROVIDERS)
    search.add_argument("-C", "--cwd", help="restrict to this directory and its descendants")
    search.add_argument("--since", help="only messages since a duration (7d, 12h) or ISO date")
    search.add_argument("--open", action="store_true", help="only open sessions")
    search.add_argument("--managed", action="store_true", help="only search AGP journals")
    search.add_argument(
        "-n", "--limit", type=int, default=20, help="result count, 1–100 (default 20)"
    )
    discover = command(
        "discover", "list local Claude Code, Codex and Antigravity sessions outside agp"
    )
    discover.add_argument("--provider", choices=tuple(ADAPTERS))
    discover.add_argument("-a", "--all", action="store_true", help="also show saved conversations")
    inspect = command("inspect", "read a native transcript without resuming it", True)
    inspect.add_argument(
        "-f", "--follow", action="store_true", help="follow new records until Ctrl-C"
    )
    inspect.add_argument("--limit", type=int, default=30)
    inspect.add_argument("--after", type=int, help="cursor from a previous page")
    adopt = command("adopt", "manage a released native session using its existing context", True)
    adopt.add_argument("-n", "--name")
    for p in (new, adopt, run):
        p.add_argument(
            "--backend",
            choices=("exec", "protocol") if p is run else BACKENDS,
            help="execution mode for this session",
        )
        p.add_argument(
            "--permission-mode",
            help="auto (automatic review, used when omitted), default (provider settings), workspace or bypass (AGP_ALLOW_BYPASS=1). agy also supports accept-edits and plan",
        )
        p.add_argument(
            "--mcp",
            action="append",
            metavar="NAME",
            help="assign a registered MCP server (repeatable, see agp mcp ls)",
        )
        p.add_argument(
            "--strict-mcp",
            action="store_true",
            default=None,
            help="ignore ambient MCP configurations (Claude only)",
        )
        p.add_argument(
            "--allow-mcp-tool",
            dest="allowed_mcp_tools",
            action="append",
            metavar="SERVER.TOOL",
            help="limit a named MCP server to these tools (repeatable)",
        )
        p.add_argument(
            "--deny-mcp-tool",
            dest="denied_mcp_tools",
            action="append",
            metavar="SERVER.TOOL",
            help="block a named MCP tool (repeatable)",
        )
        p.add_argument(
            "--skill",
            dest="skills",
            action="append",
            metavar="DIR",
            help="assign a skill directory or SKILL.md (repeatable, children can use granted names)",
        )
        p.add_argument(
            "--skill-mode",
            choices=SKILL_MODES,
            help="use provider-native skills (default) or AGP's MCP reader for compatibility",
        )
    command("show", "inspect session metadata", True)
    logs = command("logs", "read a page of events", True)
    logs.add_argument("--limit", type=int, default=100)
    logs.add_argument("--after", type=int, help="start after this sequence, defaults to tail")
    attach = command("attach", "follow session events (Ctrl-C detaches in read-only mode)", True)
    for reader in (logs, attach):
        reader.add_argument(
            "--detail",
            choices=("summary", "full"),
            default="summary",
            help="include structured tool calls, results and usage with full",
        )
    mode = attach.add_mutually_exclusive_group()
    mode.add_argument("--after", type=int, default=0)
    mode.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="join a PTY turn, Ctrl-] detaches and Ctrl-C interrupts",
    )
    command("interrupt", "stop the current turn", True).add_argument(
        "--tree", action="store_true", help="also interrupt descendants"
    )
    command("diff", "show Git status and tracked changes against HEAD", True)
    command("close", "archive an idle session, retaining its files and journal", True)
    command("start", "start the daemon or upgrade an older one when idle")
    command("status", "inspect versions and pending upgrades without starting or restarting")
    command("stop", "stop the daemon and interrupt running turns")
    mcp = sub.add_parser(
        "mcp",
        help="serve AGP tools over stdio or manage named MCP servers",
        description="Run without a subcommand to serve AGP tools over stdio.",
        usage="agp mcp [--native] | agp mcp {add,ls,remove} ...",
    )
    mcp.add_argument(
        "--native", action="store_true", help="also allow access to native history and controls"
    )
    registry = mcp.add_subparsers(dest="action")
    add = registry.add_parser(
        "add",
        help="register a local command or Streamable HTTP URL",
        description="Register a trusted server. Put the executable and all its arguments after --.",
        usage="agp mcp add NAME [options] (--url URL | -- COMMAND [ARG ...])",
    )
    add.add_argument("name")
    add.add_argument("--url", help="Streamable HTTP MCP endpoint")
    add.add_argument("--bearer-token-env", metavar="VAR", help="daemon variable with HTTP token")
    add.add_argument(
        "--header-env",
        action="append",
        default=[],
        metavar="HEADER=VAR",
        help="set an HTTP header from a daemon variable (repeatable)",
    )
    add.add_argument(
        "--allow-tool",
        action="append",
        dest="allowed_tools",
        metavar="NAME",
        help="expose only these tool names (repeatable)",
    )
    add.add_argument(
        "--deny-tool",
        action="append",
        dest="denied_tools",
        metavar="NAME",
        help="hide and block this tool (repeatable)",
    )
    add.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY[=SOURCE_VAR]",
        help="forward a daemon variable to the stdio server (repeatable)",
    )
    approval = add.add_mutually_exclusive_group()
    approval.add_argument(
        "--approve-tool",
        action="append",
        metavar="NAME",
        help="approve unattended calls to one tool (repeatable)",
    )
    approval.add_argument(
        "--approve-tools",
        action="store_true",
        help="allow unattended calls to all tools on this trusted server",
    )
    remove = registry.add_parser("remove", help="remove a server from the local registry")
    remove.add_argument("name")
    listing = registry.add_parser("ls", help="list registered servers without launching them")
    for p in (add, remove, listing):
        p.add_argument("--json", action="store_true", help="print machine-readable output")
    web = sub.add_parser("dashboard", help="run a read-only local dashboard")
    web.add_argument(
        "--native",
        action="store_true",
        help="also display open native sessions and their transcripts",
    )
    web.add_argument("--port", type=int, default=8765)
    web.add_argument(
        "--snapshot", metavar="PATH", help="write private standalone HTML instead of serving"
    )
    return top


def output(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False), flush=True)
    elif isinstance(result, list):
        width = max([12, *(len(row["id"]) for row in result)])
        print(
            f"{'ID':{width}}  {'NAME':16}  {'PROVIDER':8}  {'BACKEND':8}  {'STATE':11}  {'TURN':4}  {'PARENT':12}  DIRECTORY"
        )
        for r in result:
            print(
                f"{r['id']:{width}}  {r.get('name') or '-':16}  {r['provider']:8}  "
                f"{r.get('backend', '-'):8}  {r['status']:11}  "
                f"{r.get('turn', '-')!s:>4}  {r.get('parent') or '-':12}  {r['cwd']}"
            )
    elif isinstance(result, dict):
        width = max([12, *map(len, result)])
        for key, value in result.items():
            if value is not None:
                if key == "context" and isinstance(value, dict):
                    value = describe_context(value)
                print(f"{key:{width}} {value}")
    else:
        print(result)


def provider_results(rows, check, as_json):
    if as_json:
        return output(rows, True)
    if check:
        print(
            f"{'PROVIDER':10} {'VERSION':15} {'AUTH':12} {'READY':16} {'DEFAULT':10} BACKENDS / ENDPOINT"
        )
    for provider, info in rows.items():
        backends = ", ".join(info["backends"])
        if not check:
            missing = "" if info["installed"] else "  CLI missing"
            print(f"{provider:8} {backends}  (default {info['default']}){missing}")
            continue
        version = info["version"] or ("unknown" if info["installed"] else "missing")
        login = {True: "signed in", False: "signed out", None: "unknown"}[info["authenticated"]]
        if provider == "echo":
            version, login = "built-in", "n/a"
        if info.get("auth_mode") == "api_key":
            login = "API key"
        elif info.get("auth_mode") == "adc":
            login = "ADC"
        ready = "yes" if info["ready"] else info["reason"] or "no"
        endpoint = " / " + info["endpoint"] if info.get("endpoint") else ""
        print(
            f"{provider:10} {version:15} {login:12} {ready:16} {info['default']:10} {backends}{endpoint}"
        )


def skill_results(result, as_json):
    providers = result["providers"]
    if as_json:
        output(result, True)
    else:
        print(f"Bundled skill  {result['source']}")
        for name, row in providers.items():
            label = row["status"]
            if result["action"] == "install" and label == "installed" and not row["changed"]:
                label = "already installed"
            elif result["action"] == "uninstall" and row["changed"]:
                label = "uninstalled"
            detection = "" if row["detected"] else " (CLI absent from PATH)"
            print(f"{name:8}  {label:18}  {row.get('path', '')}{detection}")
            if row.get("target") and row["status"] != "installed":
                print(f"          -> {row['target']}")
            if "error" in row:
                print(f"          {row['error']}")
    return int(any("error" in row for row in providers.values()))


def discovery(rows, as_json):
    if as_json:
        return output(rows, True)
    if not rows:
        print("No matching native sessions. Use agp discover --all to include saved conversations.")
        return
    print(f"{'NATIVE ID':43}  {'STATUS':11}  {'KIND':12}  {'ACTIVITY':10}  DIRECTORY")
    for row in rows:
        print(
            f"{row['id']:43}  {row['status']:11}  {row['kind'] or '-':12}  "
            f"{row['provider_state'] or '-':10}  {row['cwd'] or '-'}"
        )


def print_overview(page, as_json):
    if as_json:
        return output(page, True)
    print(f"{page['total']} sessions · {page['attention']} need attention")
    for row in page["sessions"]:
        marker = "!" if row.get("attention") else " "
        name = f" ({row['name']})" if row.get("name") else ""
        stamp = (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(row["updated"]))
            if row["updated"]
            else "-"
        )
        print(
            f"{marker} {row['state']:11}  {row['id']}{name}  {row['provider']}  {stamp}  {row.get('cwd', '')}"
        )
        if row.get("prompt"):
            print(f"    prompt  {row['prompt']}")
        if row.get("queued"):
            print(f"    queued  {row['queued']}")
        if row.get("context"):
            print(f"    context {describe_context(row['context'])}")
        if mode := row.get("effective_permission_mode"):
            print(f"    permissions  requested {row['permission_mode']}, effective {mode}")
            if reason := row.get("permission_fallback"):
                print(f"    fallback  {reason}")
        if progress := row.get("report"):
            print(f"    reported {progress['state']}  {progress['summary']}")
        if latest := row.get("latest"):
            print(f"    {latest['kind']}  {latest['text']}")
        if "denied" in row:
            print(f"    denied  {row['denied']}")
        if row.get("truncated"):
            print("    Details omitted. Increase --max-bytes.")
    if page["next_offset"] is not None:
        print(f"Continue with --offset {page['next_offset']}")


def search_results(rows, as_json):
    if as_json:
        return output(rows, True)
    if not rows:
        print("No matching sessions.")
    for row in rows:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["at"]))
        name = f" ({row['name']})" if row["name"] else ""
        cwd = "".join(c if c.isprintable() else " " for c in row["cwd"])
        print(f"{row['id']}{name}  {row['provider']}  {stamp}  {row['status']}  {cwd}")
        role = "user" if row["kind"] == "prompt" else "assistant"
        print(f"  {role}  {row['snippet']}")


def print_event(event, as_json):
    stamp = time.strftime("%H:%M:%S", time.localtime(event["at"]))
    line = f"{stamp}  {event['seq']:>5}  {event['kind']:>12}  {event['text']}"
    if (
        not as_json
        and "data" in event
        and event["kind"] not in ("message", "prompt")
        and len(event["data"]) > 1
    ):
        line = f"{stamp}  {event['seq']:>5}  {event['kind']:>12}  " + json.dumps(
            event["data"], ensure_ascii=False
        )
    output(event if as_json else line, as_json)
    sys.stdout.flush()


def inspect_native(client, a):
    ref, cursor = a.session, a.after
    first = True
    while True:
        page = client.inspect(ref, after=cursor, limit=a.limit)
        if a.json and not a.follow:
            return output(page, True)
        if not a.json and first:
            output(page["session"], False)
            first = False
        for event in page["events"]:
            print_event(event, a.json)
        if not a.follow:
            return
        ref = page["session"]["id"]
        cursor = page["cursor"]
        if len(page["events"]) < a.limit:
            time.sleep(0.75)


def read_schema(path):
    with Path(path).expanduser().open("rb") as stream:
        data = stream.read(SCHEMA_BYTES + 1)
    if len(data) > SCHEMA_BYTES:
        raise PortError("Output schema exceeds 64 KiB")
    schema = json.loads(data)
    if not isinstance(schema, dict):
        raise PortError("Expected a JSON schema object")
    return schema


def manage_mcp(a):
    from . import mcp_registry

    if a.native:
        raise PortError("--native applies only to the AGP stdio server")
    if a.action == "ls":
        rows = mcp_registry.listing()
        if a.json:
            return output(rows, True)
        if not rows:
            return print("No registered MCP servers. See agp mcp add --help")
        for row in rows:
            approved = row["approve_tools"]
            status = ["approved" if approved else "provider default"]
            if isinstance(approved, list):
                status = ["approved=" + ",".join(approved)]
            for key in ("allowed_tools", "denied_tools"):
                if key in row:
                    status.append(key + "=" + ",".join(row[key]))
            print(f"{row['name']:24} {row['transport']:8} {' '.join(status)}")
        return
    spec = None
    if a.action == "add":
        spec = mcp_registry.definition(
            a.executable,
            a.url,
            a.env,
            a.bearer_token_env,
            a.approve_tool or a.approve_tools,
            header_env=a.header_env,
            allowed_tools=a.allowed_tools,
            denied_tools=a.denied_tools,
        )
    row = mcp_registry.edit(a.name, spec)
    verb = "Registered" if spec else "Removed"
    return output(row if a.json else f"{verb} MCP server {a.name}", a.json)


def launch_options(a):
    if a.tools is not None:
        if a.provider != "claude":
            raise PortError("--tools is a Claude built-in allowlist")
        a.allowed_tools = a.tools.split(",") if a.tools else []
    builtin_tools = None
    if a.builtin_tools is not None:
        builtin_tools = a.builtin_tools.split(",") if a.builtin_tools else []
    return {
        "cwd": a.cwd,
        "model": a.model,
        "effort": a.effort,
        "instructions": a.instructions,
        "skills": a.skills,
        "skill_mode": a.skill_mode,
        "mcp": a.mcp,
        "strict_mcp": a.strict_mcp,
        "allowed_mcp_tools": a.allowed_mcp_tools,
        "denied_mcp_tools": a.denied_mcp_tools,
        "output_schema": read_schema(a.output_schema) if a.output_schema is not None else None,
        "max_runtime": a.max_runtime,
        "max_tokens": a.max_tokens,
        "max_cost_usd": a.max_cost_usd,
        "add_dirs": a.add_dirs,
        "endpoint": a.endpoint,
        "base_url": a.base_url,
        "api_key_env": a.api_key_env,
        "api_key_file": a.api_key_file,
        "permission_mode": a.permission_mode,
        "sandbox": a.sandbox,
        "builtin_tools": builtin_tools,
        "approved_tools": a.approved_tools,
        "allowed_tools": a.allowed_tools,
        "disallowed_tools": a.disallowed_tools,
        "tool_permission": a.tool_permission,
        "mcp_config": a.mcp_config,
        "no_agp_tools": a.no_agp_tools,
    }


def foreground(a):
    import asyncio
    import signal

    from .foreground import RunStream, arun, foreground_loop

    interrupted = None

    def emit(event):
        if interrupted and event["type"] == "result":
            event["exit_code"] = 128 + interrupted
        if a.stream_json or (a.json and event["type"] == "result"):
            print(json.dumps(event, ensure_ascii=False, allow_nan=False), flush=True)
        elif not a.json and event["type"] == "result":
            if event["is_error"]:
                print(f"agp: {event['error']}", file=sys.stderr)
            else:
                print(event["result"])

    async def invoke():
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()

        def stop(sig):
            nonlocal interrupted
            if interrupted is None:
                interrupted = sig
                task.cancel()

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, stop, sig)
        try:
            result = await arun(
                a.provider,
                prompt,
                backend=a.backend,
                resume=a.resume,
                continue_session=a.continue_session,
                persist_session=a.persist_session,
                pass_env=a.pass_env,
                secret_env=a.secret_env,
                on_event=emit,
                **options,
            )
            return result["exit_code"]
        except asyncio.CancelledError:
            return 128 + (interrupted or signal.SIGINT)

    try:
        options = launch_options(a)
        prompt = sys.stdin.read() if a.prompt == "-" else a.prompt
    except (OSError, ValueError, PortError) as exc:
        RunStream(a.provider, emit).result("failed", 1, str(exc))
        return 1
    return asyncio.run(foreground_loop(invoke()))


def execute(a):
    op = a.command
    if op == "run":
        return foreground(a)
    if op == "skill":
        return skill_results(manage(a.action, a.provider), a.json)
    if op == "prime":
        if a.path:
            return output({"path": str(SKILL_DIR)} if a.json else str(SKILL_DIR), a.json)
        text = guide(a.topic)
        return output(
            {"topic": a.topic, "topics": TOPICS, "text": text} if a.json else text, a.json
        )
    if op == "mcp":
        if a.action:
            return manage_mcp(a)
        from .mcp import serve

        return serve(Client(), native=a.native)
    if op == "dashboard":
        from .dashboard import serve

        return serve(a.port, a.snapshot, native=a.native)
    client = Client(autostart=op not in ("status", "stop"))
    args = {"session": a.session} if hasattr(a, "session") else {}
    if op == "providers":
        return provider_results(client.providers(check=a.check), a.check, a.json)
    if op == "attach" and a.interactive:
        if a.detail == "full":
            raise PortError("Use --detail full without --interactive")
        if a.json:
            raise PortError("Interactive attachment needs a terminal. Omit --json.")
        from .terminal import attach

        return attach(client, a.session)
    if op == "discover":
        return discovery(client.discover(provider=a.provider, all=a.all), a.json)
    if op == "overview":
        page = client.overview(
            managed=a.managed,
            all=a.all,
            attention=a.attention,
            provider=a.provider,
            cwd=a.cwd,
            limit=a.limit,
            offset=a.offset,
            max_bytes=a.max_bytes,
        )
        return print_overview(page, a.json)
    if op == "report":
        return output(client.report(a.state, a.summary), a.json)
    if op == "search":
        rows = client.search(
            a.query,
            provider=a.provider,
            cwd=a.cwd,
            since=a.since,
            open=a.open,
            managed=a.managed,
            limit=a.limit,
        )
        return search_results(rows, a.json)
    if op == "inspect":
        return inspect_native(client, a)
    if op == "adopt":
        row = client.adopt(
            a.session,
            name=a.name,
            permission_mode=a.permission_mode,
            backend=a.backend,
            skills=a.skills,
            skill_mode=a.skill_mode,
            mcp=a.mcp,
            strict_mcp=a.strict_mcp,
            allowed_mcp_tools=a.allowed_mcp_tools,
            denied_mcp_tools=a.denied_mcp_tools,
        )
        return output(row if a.json else row["id"], a.json)
    if op == "ls":
        return output(client.list(all=a.all, native=not a.managed and not client.parent), a.json)
    if op == "interrupt" and ":" in a.session:
        if a.tree:
            raise PortError("Native interrupts target a single turn")
        return output(client.native_interrupt(a.session), a.json)
    if op == "context":
        usage = client.context(a.session)
        return output(usage if a.json else describe_context(usage), a.json)
    if op in ("new", "send", "compact", "wait"):
        if a.timeout is not None and (not math.isfinite(a.timeout) or a.timeout < 0):
            raise PortError("Timeout must be finite and nonnegative")
        if op == "compact":
            result = client.compact(
                a.session, instructions=a.instructions, wait=a.wait, timeout=a.timeout
            )
            if not a.wait:
                return output(result if a.json else f"{result['id']} turn {result['turn']}", a.json)
        elif op != "wait":
            prompt = sys.stdin.read() if a.prompt == "-" else a.prompt
            if op == "new":
                if a.wait and not prompt:
                    raise PortError("--wait needs --prompt")
                row = client.create(
                    a.provider,
                    name=a.name,
                    max_session_tokens=a.max_session_tokens,
                    max_session_cost_usd=a.max_session_cost_usd,
                    max_children=a.max_children,
                    allow_endpoints=a.allow_endpoints,
                    **launch_options(a),
                    prompt=prompt,
                    worktree=a.worktree,
                    backend=a.backend,
                )
            else:
                row = client.send(
                    a.session,
                    prompt,
                    effort=a.effort,
                    tmux=a.tmux,
                    steer=a.steer,
                    queue=a.queue,
                    new_turn=a.new_turn,
                    turn=a.turn,
                    wait=a.wait,
                    timeout=a.timeout,
                )
                if row.get("action") == "rejected":
                    output(row, a.json)
                    return 1
                if (
                    "action" in row
                    and not a.wait
                    and not (row["action"] == "started" and "turn" in row)
                ):
                    return output(row, a.json)
            if not a.wait:
                output(row if a.json else row["id"], a.json)
                return 0
            result = row if op == "send" else client.wait(row["id"], row["turn"], a.timeout)
        else:
            result = client.wait(
                a.session,
                a.turn,
                a.timeout,
                next=a.next,
                turn_id=a.turn_id,
                after=a.after,
            )
        if not a.json:
            for steer in result.get("steers", []):
                if steer["delivery"] in ("unconfirmed", "rejected"):
                    print(
                        f"agp: steer {steer['seq']} {steer['delivery']}. Check logs before retrying.",
                        file=sys.stderr,
                    )
        if not a.json and result.get("permission_mode"):
            if reason := result.get("permission_fallback"):
                print(f"agp: {reason}", file=sys.stderr)
            elif result.get("effective_permission_mode") == "unknown":
                print(
                    f"agp: Could not verify {result['permission_mode']} permission mode.",
                    file=sys.stderr,
                )
        if a.json:
            output(result, True)
        elif result["status"] != "completed":
            print(result["error"], file=sys.stderr)
        else:
            if result.get("attribution") == "inferred":
                print(
                    "agp: Claude reply inferred from transcript. Delivery unconfirmed.",
                    file=sys.stderr,
                )
            print(result["answer"])
        return int(result["status"] != "completed")
    if op in ("logs", "attach"):
        if op == "logs":
            events = client.call(
                "events",
                **args,
                after=a.after or 0,
                tail=a.after is None,
                limit=a.limit,
                detail=a.detail,
            )
            if a.json:
                output(events, True)
                return
        else:
            events = Session(a.session, client=client).events(
                after=a.after, follow=True, detail=a.detail
            )
        for event in events:
            print_event(event, a.json)
        return
    if op == "interrupt":
        args["tree"] = a.tree
    output(client.call("status" if op == "start" else op, **args), a.json)


def main():
    argv = sys.argv[1:]
    if argv == ["_ssh_request"]:
        from .ssh import respond

        return respond()
    # Only parse the global SSH option here. The remote CLI owns everything
    # after it, including --help, stdin and opaque MCP executable arguments.
    prefix = connection_options()
    prefix.add_argument("command", nargs=argparse.REMAINDER)
    target, flags = prefix.parse_known_args(argv)
    if target.host is not None:
        from .ssh import run_cli

        try:
            run_cli(target.host, [*flags, *target.command])
        except (OSError, PortError) as exc:
            prefix.error(str(exc))
        return
    executable = []
    # Keep server flags opaque to argparse, including its own --help and --json.
    if argv[:2] == ["mcp", "add"] and "--" in argv:
        split = argv.index("--")
        argv, executable = argv[:split], argv[split + 1 :]
    args = parser().parse_args(argv)
    args.executable = executable
    try:
        sys.exit(execute(args))
    except (PortError, TimeoutError, ValueError, OSError) as exc:
        if getattr(args, "json", False):
            output(exc.record if isinstance(exc, NativeWaitTimeout) else {"error": str(exc)}, True)
        else:
            print(f"agp: {exc}", file=sys.stderr)
        sys.exit(124 if isinstance(exc, TimeoutError) else 1)
    except KeyboardInterrupt:
        sys.exit(130)
