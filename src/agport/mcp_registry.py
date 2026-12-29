"""Operator-owned MCP definitions. Only aliases cross the session API."""

import fcntl
import os
import re
import tempfile
from pathlib import Path

from .common import PortError, ensure_home
from .config import VARIABLE, host, matches, parse, private_file

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
REFERENCE = re.compile(r"\$\{(" + VARIABLE.pattern + r")\}")
TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}")
HEADER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,126}")
RESERVED = {
    "host",
    "content-length",
    "connection",
    "transfer-encoding",
    "upgrade",
    "te",
    "trailer",
    "proxy-authorization",
    "proxy-connection",
    "keep-alive",
    "content-type",
    "accept",
    "mcp-session-id",
    "mcp-protocol-version",
    "last-event-id",
}
POLICY = {"allowed_tools", "denied_tools", "approve_tools"}


def validate_tools(spec):
    for key in POLICY & spec.keys():
        names = spec[key]
        if key == "approve_tools" and type(names) is bool:
            continue
        if not isinstance(names, list) or not names or not all(matches(TOOL, t) for t in names):
            raise PortError(f"Expected nonempty {key} with exact MCP tool names")
        if len(set(names)) != len(names):
            raise PortError(f"Duplicate MCP tool in {key}")
    allowed = set(spec.get("allowed_tools", []))
    denied = set(spec.get("denied_tools", []))
    approved = spec.get("approve_tools")
    if allowed & denied:
        raise PortError("Cannot both allow and deny an MCP tool")
    if isinstance(approved, list) and (
        denied.intersection(approved) or (allowed and set(approved) - allowed)
    ):
        raise PortError("Cannot approve a filtered MCP tool")


def by_server(names):
    result = {}
    if names is None:
        return result
    if not isinstance(names, list) or not names:
        raise PortError("Expected a nonempty list of SERVER.TOOL names")
    for item in names:
        name, _, tool = item.partition(".") if isinstance(item, str) else ("", "", "")
        if not matches(NAME, name) or not matches(TOOL, tool):
            raise PortError("Expected an exact MCP tool name in SERVER.TOOL form")
        result.setdefault(name, set()).add(tool)
    return result


def session_tools(options, parent):
    """Keep delegated restrictions even when the child omits them."""
    denied = by_server(options.get("denied_mcp_tools"))
    for key in ("allowed_mcp_tools", "denied_mcp_tools"):
        current = denied if key == "denied_mcp_tools" else by_server(options.get(key))
        inherited = by_server((parent or {}).get(key))
        if not current and not inherited:
            continue
        names = options.get("mcp", [])
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise PortError("Expected a list of MCP servers")
        if current.keys() - set(names):
            raise PortError(f"{key} requires assigning the named MCP server with --mcp")
        for name in inherited.keys() & set(names):
            if key == "denied_mcp_tools":
                current.setdefault(name, set()).update(inherited[name])
            elif name not in current:
                # Denying part of a parent's allowlist is a valid narrowing.
                current[name] = inherited[name] - denied.get(name, set())
                if not current[name]:
                    raise PortError(f"No tools left on {name}. Omit the server instead")
            elif not current[name] <= inherited[name]:
                raise PortError("Children cannot expand the parent's allowed MCP tools")
        if current:
            options[key] = sorted(f"{n}.{t}" for n, tools in current.items() for t in tools)


def restrict(selected, session):
    """Reapply registry limits on every turn, including after a hot reload."""
    allowed = by_server(session.get("allowed_mcp_tools"))
    denied = by_server(session.get("denied_mcp_tools"))
    result = {}
    for name, spec in selected.items():
        server = spec.copy()
        blocked = denied.get(name, set()).union(spec.get("denied_tools", ()))
        if name in allowed:
            grant = set(spec.get("allowed_tools", allowed[name]))
            if allowed[name] - grant or allowed[name] & blocked:
                raise PortError(f"Cannot allow a restricted MCP tool on {name}")
            server["allowed_tools"] = sorted(allowed[name])
        if blocked:
            server["denied_tools"] = sorted(blocked)
        result[name] = server
    return result


def validate_headers(spec):
    headers = spec.get("header_env", {})
    if not isinstance(headers, dict):
        raise PortError("Expected MCP header_env to map header names to variable names")
    used = {"authorization"} if "bearer_token_env" in spec else set()
    for name, ref in headers.items():
        if (
            not matches(HEADER, name)
            or name.lower() in RESERVED | used
            or not matches(VARIABLE, ref)
        ):
            raise PortError("Invalid, reserved or duplicate MCP header or variable name")
        used.add(name.lower())


def validate(registry):
    if not isinstance(registry, dict):
        raise PortError("Expected named MCP tables in AGP_HOME/config.toml")
    for name, spec in registry.items():
        # Double underscores separate Claude's server name from the tool name.
        if not matches(NAME, name) or "__" in name or name.lower() == "agp":
            raise PortError("Invalid MCP name. Use letters, numbers, - or _ and avoid agp and __")
        if not isinstance(spec, dict):
            raise PortError("Expected an MCP server table")
        validate_tools(spec)
        if "url" in spec:
            if spec.keys() - POLICY - {"url", "bearer_token_env", "header_env"}:
                raise PortError(
                    "HTTP MCP servers accept url, bearer_token_env, header_env and tool settings"
                )
            validate_headers(spec)
            host(spec["url"])
            if "${" in spec["url"]:
                raise PortError("Use a literal MCP URL and bearer_token_env for authentication")
            if "bearer_token_env" in spec and not matches(VARIABLE, spec["bearer_token_env"]):
                raise PortError("Expected an environment variable name for bearer_token_env")
            continue
        if spec.keys() - POLICY - {"command", "args", "env"}:
            raise PortError("Stdio MCP servers accept command, args, env and tool settings")
        command = spec.get("command")
        args = spec.get("args", [])
        if (
            not isinstance(command, str)
            or not command.strip()
            or ("/" in command and not Path(command).is_absolute())
            or not isinstance(args, list)
            or any(
                not isinstance(s, str) or not s.isprintable() or "${" in s for s in [command, *args]
            )
        ):
            raise PortError(
                "Expected an MCP executable name or absolute path and literal string args"
            )
        env = spec.get("env", {})
        if not isinstance(env, dict) or any(
            not matches(VARIABLE, k) or not matches(REFERENCE, v) for k, v in env.items()
        ):
            raise PortError("MCP env must map variable names to ${SOURCE_VAR} references")
    return registry


def references(registry):
    for spec in registry.values():
        if "bearer_token_env" in spec:
            yield spec["bearer_token_env"]
        yield from spec.get("header_env", {}).values()
        for ref in spec.get("env", {}).values():
            yield ref[2:-1]


def select(registry, names, parent=None):
    if not isinstance(names, list) or not all(matches(NAME, n) for n in names):
        raise PortError("Expected a list of MCP server names")
    if parent and not set(names).issubset(parent.get("mcp", [])):
        raise PortError("MCP server was not granted to the parent")
    for name in names:
        if name not in registry:
            raise PortError(f"Unknown MCP server '{name}'. Check agp mcp ls")
    return {name: registry[name] for name in names}


def resolve(selected, environ=None):
    """Resolve references from the worker launcher's environment."""
    environ = os.environ if environ is None else environ
    values = {}
    for ref in references(selected):
        value = environ.get(ref)
        if not value or not value.isprintable() or len(value) > 8192:
            raise PortError(f"Missing or invalid MCP variable {ref} in daemon environment")
        values[ref] = value
    result = {}
    for name, spec in selected.items():
        server = spec.copy()
        if env := server.pop("env", {}):
            server["env"] = {k: values[ref[2:-1]] for k, ref in env.items()}
        headers = {k: values[ref] for k, ref in server.pop("header_env", {}).items()}
        if "bearer_token_env" in spec:
            headers["Authorization"] = "Bearer " + values[server.pop("bearer_token_env")]
        if headers:
            if any(not v.isascii() or v != v.strip() for v in headers.values()):
                raise PortError("Invalid MCP HTTP header value")
            server["headers"] = headers
        result[name] = server
    return result, values.values()


def describe(name, spec):
    return {
        "name": name,
        "transport": "http" if "url" in spec else "stdio",
        "approve_tools": spec.get("approve_tools", False),
        **{k: spec[k] for k in ("allowed_tools", "denied_tools") if k in spec},
    }


def listing():
    if os.getenv("AGP_PARENT"):
        raise PortError("Only the operator can list the MCP registry")
    data = parse(private_file(ensure_home() / "config.toml") or "")
    registry = validate(data.get("mcp", {}))
    return [describe(name, registry[name]) for name in sorted(registry)]


def definition(
    command,
    url,
    env,
    bearer_token_env,
    approve_tools,
    *,
    header_env=(),
    allowed_tools=None,
    denied_tools=None,
):
    if bool(command) == (url is not None):
        raise PortError("Specify either --url URL or -- COMMAND [ARG ...]")
    spec = {"url": url} if url is not None else {"command": command[0], "args": command[1:]}
    if approve_tools:
        spec["approve_tools"] = approve_tools
    if allowed_tools:
        spec["allowed_tools"] = allowed_tools
    if denied_tools:
        spec["denied_tools"] = denied_tools
    for binding in header_env:
        key, sep, source = binding.partition("=")
        if not sep or key in spec.setdefault("header_env", {}):
            raise PortError("Expected unique --header-env HEADER=VARIABLE")
        spec["header_env"][key] = source
    if bearer_token_env is not None:
        spec["bearer_token_env"] = bearer_token_env
    for binding in env:
        key, sep, source = binding.partition("=")
        if key in spec.setdefault("env", {}):
            raise PortError("Duplicate MCP environment variable")
        spec["env"][key] = "${" + (source if sep else key) + "}"
    return spec


def edit(name, spec=None):
    """Serialize edits on the stable directory inode, then atomically replace the file."""
    import tomlkit

    if os.getenv("AGP_PARENT"):
        raise PortError("Only the operator can edit the MCP registry")
    root = ensure_home()
    path = root / "config.toml"
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = private_file(path) or ""
        data = parse(original)
        registry = validate(data.setdefault("mcp", {}))
        if spec is None:
            if name not in registry:
                raise PortError("Unknown MCP server. Check agp mcp ls")
            removed = registry.pop(name)
        else:
            validate({name: spec})
            if name in registry:
                raise PortError("MCP server already exists. Remove it first or edit config.toml")
            registry[name] = spec
        try:
            doc = tomlkit.parse(original)
            if spec is None:
                del doc["mcp"][name]
            else:
                if "mcp" not in doc:
                    doc["mcp"] = tomlkit.table()
                doc["mcp"][name] = spec
            updated = doc.as_string()
        except (ValueError, KeyError, TypeError, RecursionError, tomlkit.exceptions.TOMLKitError):
            raise PortError("Cannot safely edit AGP_HOME/config.toml") from None
        round_trip = parse(updated)
        round_trip.setdefault("mcp", {})
        if round_trip != data:
            raise PortError("Cannot safely round-trip AGP_HOME/config.toml")
        if len(updated.encode()) > 65536:
            raise PortError("AGP_HOME/config.toml would exceed 64 KiB")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            target = Path(tmp) / "config.toml"
            target.write_text(updated, encoding="utf-8")
            target.chmod(0o600)
            target.replace(path)
        return describe(name, removed if spec is None else spec)
    finally:
        os.close(lock)
