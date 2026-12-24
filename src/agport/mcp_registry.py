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


def validate(registry):
    if not isinstance(registry, dict):
        raise PortError("Expected named MCP tables in AGP_HOME/config.toml")
    for name, spec in registry.items():
        # Double underscores separate Claude's server name from the tool name.
        if not matches(NAME, name) or "__" in name or name.lower() == "agp":
            raise PortError("Invalid MCP name. Use letters, numbers, - or _ and avoid agp and __")
        if not isinstance(spec, dict) or type(spec.get("approve_tools", False)) is not bool:
            raise PortError("Expected an MCP table with optional boolean approve_tools")
        if "url" in spec:
            if spec.keys() - {"url", "bearer_token_env", "approve_tools"}:
                raise PortError("HTTP MCP servers accept url, bearer_token_env and approve_tools")
            host(spec["url"])
            if "${" in spec["url"]:
                raise PortError("Use a literal MCP URL and bearer_token_env for authentication")
            if "bearer_token_env" in spec and not matches(VARIABLE, spec["bearer_token_env"]):
                raise PortError("Expected an environment variable name for bearer_token_env")
            continue
        if spec.keys() - {"command", "args", "env", "approve_tools"}:
            raise PortError("Stdio MCP servers accept command, args, env and approve_tools")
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


def resolve(selected):
    """Resolve the current worker's references in the daemon, never in the caller."""
    values = {}
    for ref in references(selected):
        value = os.getenv(ref)
        if not value or not value.isprintable() or len(value) > 8192:
            raise PortError(f"Missing or invalid MCP variable {ref} in daemon environment")
        values[ref] = value
    result = {}
    for name, spec in selected.items():
        server = spec.copy()
        if env := server.pop("env", {}):
            server["env"] = {k: values[ref[2:-1]] for k, ref in env.items()}
        if "bearer_token_env" in spec:
            server["token"] = values[server.pop("bearer_token_env")]
        result[name] = server
    return result, values.values()


def describe(name, spec):
    return {
        "name": name,
        "transport": "http" if "url" in spec else "stdio",
        "approve_tools": spec.get("approve_tools", False),
    }


def listing():
    if os.getenv("AGP_PARENT"):
        raise PortError("Only the operator can list the MCP registry")
    data = parse(private_file(ensure_home() / "config.toml") or "")
    registry = validate(data.get("mcp", {}))
    return [describe(name, registry[name]) for name in sorted(registry)]


def definition(command, url, env, bearer_token_env, approve_tools):
    if bool(command) == (url is not None):
        raise PortError("Specify either --url URL or -- COMMAND [ARG ...]")
    spec = {"url": url} if url is not None else {"command": command[0], "args": command[1:]}
    if approve_tools:
        spec["approve_tools"] = True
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
