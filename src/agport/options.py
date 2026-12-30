"""Validate new session settings before creating a worktree or dispatching a turn."""

import asyncio
import json
import math
import re
from pathlib import Path

from . import mcp_registry, permissions, session_skills
from .adapters import ADAPTERS
from .common import BUDGET_KEYS, EFFORTS, PortError, session_options

SCHEMA_BYTES = 64 * 1024


def check_prompt(prompt, backend=None, provider=None):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 250000:
        raise PortError("Expected a nonempty prompt of at most 250000 characters")
    if (
        provider == "agy"
        and backend == "exec"
        and ("\0" in prompt or len(prompt.encode()) >= 131072)
    ):
        raise PortError(
            "agy exec prompts must be smaller than 128 KiB and contain no NUL. Use protocol for larger prompts."
        )
    if backend == "pty":
        if any((ord(c) < 32 and c not in "\t\n\r") or c == "\x7f" for c in prompt):
            raise PortError("PTY prompts cannot contain terminal control characters")
        # A cold start uses a positional argument, subject to the OS argument limit.
        if len(prompt.encode()) >= 131072:
            raise PortError(
                "PTY prompts must be smaller than 128 KiB. Use protocol for larger prompts."
            )


def check_model(model):
    if model is not None and (
        not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][\w.:/-]{0,127}", model)
    ):
        raise PortError("Invalid model")


def check_effort(provider, effort):
    levels = EFFORTS.get(provider, ())
    if effort not in levels:
        raise PortError(f"Invalid effort for {provider}. Choose from {', '.join(levels)}")


def _validate_schema(schema):
    from jsonschema import Draft202012Validator, SchemaError

    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise PortError("Output schema must be a JSON Schema with type object")
    if len(json.dumps(schema, ensure_ascii=False, allow_nan=False).encode()) > SCHEMA_BYTES:
        raise PortError("Output schema exceeds 64 KiB")
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if (
                    key in ("$ref", "$dynamicRef")
                    and isinstance(value, str)
                    and not value.startswith("#")
                ):
                    raise PortError("Only local references are allowed in an output schema")
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise PortError(f"Invalid output schema: {exc.message[:256]}") from None


def validate_answer(schema, answer):
    from jsonschema import Draft202012Validator
    from referencing import Registry

    try:
        value = json.loads(answer)
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError):
        raise PortError("Expected a JSON answer matching output_schema") from None
    # Never resolve a reference over the network or against the local filesystem.
    error = next(Draft202012Validator(schema, registry=Registry()).iter_errors(value), None)
    if error:
        raise PortError(
            f"Answer does not match output_schema at {error.json_path}: {error.validator}"
        )


def claude_tools(options, parent):
    for key in ("builtin_tools", "approved_tools", "allowed_tools", "disallowed_tools"):
        if (
            parent
            and parent["provider"] == "claude"
            and key in parent
            and options.setdefault(key, parent[key]) != parent[key]
        ):
            raise PortError("Children inherit Claude tool restrictions")
        if key not in options:
            continue
        names = options[key]
        if not isinstance(names, list) or not all(
            isinstance(name, str)
            and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,127}", name)
            and name.lower() != "default"
            and not name.lower().startswith("mcp__")
            for name in names
        ):
            raise PortError(f"{key} must contain individual Claude built-in tool names")
        options[key] = list(dict.fromkeys(names))
    # A selection alone grants no approvals. Persist the empty grant so a
    # same-provider child cannot add approvals to its parent's selection.
    if "builtin_tools" in options:
        options.setdefault("approved_tools", [])
    approved = set(options.get("approved_tools", []))
    selected = set(options.get("builtin_tools", []))
    if "builtin_tools" in options and not approved <= selected:
        raise PortError("Claude approved_tools must be a subset of builtin_tools")
    enabled = selected | approved | set(options.get("allowed_tools", []))
    if enabled.intersection(options.get("disallowed_tools", [])):
        raise PortError("A Claude tool cannot be both allowed and denied")


async def validate_options(provider, backend, parent, child_limit, options):
    options = {k: v for k, v in options.items() if v is not None}
    if "strict_mcp" in options and type(options["strict_mcp"]) is not bool:
        raise PortError("strict_mcp must be a boolean")
    if parent and parent.get("strict_mcp"):
        if options.get("strict_mcp") is False:
            raise PortError("Children cannot disable strict_mcp")
        options["strict_mcp"] = True
    elif not options.get("strict_mcp"):
        options.pop("strict_mcp", None)
    for key in BUDGET_KEYS:
        if parent and key in parent:
            options.setdefault(key, parent[key])
        if key not in options:
            continue
        value = options[key]
        if key.endswith("tokens"):
            if type(value) is not int or not 0 < value < 2**63:
                raise PortError(f"{key} must be a positive integer below 2^63")
        elif type(value) not in (int, float) or not 1e-12 <= value <= 1e12:
            raise PortError(f"{key} must be a positive finite USD amount between 1e-12 and 1e12")
        if parent and key in parent and value > parent[key]:
            raise PortError(f"Cannot exceed parent's {key}")
    unsupported = options.keys() - set(session_options(provider, backend))
    if unsupported:
        raise PortError(f"{provider}/{backend} does not support {', '.join(sorted(unsupported))}")
    if "no_agp_tools" in options and type(options["no_agp_tools"]) is not bool:
        raise PortError("no_agp_tools must be a boolean")
    if options.get("no_agp_tools"):
        if options.get("skill_mode") == "mcp" or (
            parent and parent.get("skill_mode") == "mcp" and options.get("skills")
        ):
            raise PortError("MCP skills require the AGP tools. Use native skills.")
        if options.get("max_children", 0) != 0:
            raise PortError("no_agp_tools requires max_children=0")
        options.setdefault("max_children", 0)
    mcp_registry.session_tools(options, parent)
    if "permission_mode" in options:
        modes = ADAPTERS[provider].permission_modes
        if options["permission_mode"] not in modes:
            raise PortError(f"Invalid {provider} permission_mode. Choose from {', '.join(modes)}")
    if parent:
        # A grant belongs to one provider. Never translate another provider's policy.
        inherited = parent.get("permission_mode") if parent["provider"] == provider else None
        if options.get("permission_mode", inherited) != inherited:
            raise PortError("Children cannot change the inherited permission_mode")
        if inherited is not None:
            options["permission_mode"] = inherited
    if provider == "claude":
        claude_tools(options, parent)
    if provider == "agy":
        from .agy import validate

        validate(options, parent)
    if "allowed_tools" in options and ("builtin_tools" in options or "approved_tools" in options):
        raise PortError("Use builtin_tools and approved_tools separately from allowed_tools")
    permissions.check_bypass(options)
    if "effort" in options:
        check_effort(provider, options["effort"])
    if "skills" in options or "skill_mode" in options:
        options.update(
            await asyncio.to_thread(
                session_skills.settings,
                options.pop("skills", None),
                options.pop("skill_mode", None),
                parent,
            )
        )
    instructions = options.get("instructions")
    if instructions is not None and (
        not isinstance(instructions, str)
        or not instructions.strip()
        or "\0" in instructions
        or len(json.dumps(instructions, ensure_ascii=False).encode()) > 65536
    ):
        raise PortError("Expected nonempty instructions up to 64 KiB without NUL characters")
    if "output_schema" in options:
        await asyncio.to_thread(_validate_schema, options["output_schema"])
    max_runtime = options.get("max_runtime")
    max_children = options.get("max_children")
    if max_runtime is not None and (
        type(max_runtime) not in (int, float) or max_runtime <= 0 or not math.isfinite(max_runtime)
    ):
        raise PortError("max_runtime must be positive finite seconds")
    if max_children is not None and (type(max_children) is not int or max_children < 0):
        raise PortError("max_children must be a nonnegative integer")
    if options.get("max_children", 0) > child_limit:
        raise PortError(f"max_children exceeds daemon limit of {child_limit}")
    if parent:
        for key in ("max_runtime", "max_children"):
            if key in parent:
                options.setdefault(key, parent[key])
                if options[key] > parent[key]:
                    raise PortError(f"Cannot exceed parent's {key}")
    if "max_children" in options:
        options["max_children"] = min(options["max_children"], child_limit)
    add_dirs = options.get("add_dirs")
    if add_dirs is not None:
        if not isinstance(add_dirs, list) or not all(isinstance(d, str) for d in add_dirs):
            raise PortError("add_dirs must be a list of directories")
        for directory in add_dirs:
            path = Path(directory)
            if not path.is_absolute() or not path.is_dir() or str(path.resolve()) != directory:
                raise PortError("Expected an existing absolute directory for --add-dir")
            if parent and directory not in parent.get("add_dirs", []):
                raise PortError(
                    "Child cannot add a directory outside the parent's extra directories"
                )
        options["add_dirs"] = list(dict.fromkeys(add_dirs))
    return options
