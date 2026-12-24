"""Session-local skill catalogs. Only load a skill's instructions on request."""

import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from .common import PortError

HEADER_BYTES = 16 * 1024
FILE_BYTES = 256 * 1024
CATALOG_BYTES = 32 * 1024
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def paths(values, *, scoped=False):
    """Resolve operator paths relative to the caller, before crossing the daemon boundary."""
    if values is None:
        return None
    if not isinstance(values, (list, tuple)):
        raise PortError("skills must be a list of skill directories or SKILL.md files")
    result = []
    for value in values:
        if not isinstance(value, (str, os.PathLike)) or not str(value) or "\0" in str(value):
            raise PortError("Invalid skill path")
        if scoped and isinstance(value, str) and NAME.fullmatch(value):
            result.append(value)
            continue
        try:
            path = Path(value).expanduser()
            folder = (path.parent if path.name == "SKILL.md" else path).resolve()
        except (OSError, RuntimeError, TypeError, ValueError):
            raise PortError("Invalid skill path") from None
        result.append(str(folder))
    return result


@contextmanager
def bundle_file(directory, relative):
    """Walk canonical components without following links, including after a restart."""
    if not isinstance(relative, str) or not relative or "\0" in relative:
        raise PortError("Expected a relative skill file path")
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not path.name:
        raise PortError("Expected a relative file inside the skill directory")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    folder = None
    try:
        folder = os.open("/", flags | os.O_DIRECTORY)
        for part in (*Path(directory).parts[1:], *path.parts[:-1]):
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=folder)
            os.close(folder)
            folder = child
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=folder)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PortError("Expected a regular skill file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                yield stream
        finally:
            os.close(fd)
    except (OSError, ValueError):
        raise PortError(
            f"Cannot read skill file {path} in {directory}. Check the path and symlinks."
        ) from None
    finally:
        if folder is not None:
            os.close(folder)


def metadata(folder):
    import yaml

    with bundle_file(folder, "SKILL.md") as stream:
        if stream.readline(16).rstrip(b"\r\n") != b"---":
            raise PortError(f"Expected YAML front matter in {folder}/SKILL.md")
        header = bytearray()
        while True:
            line = stream.readline(HEADER_BYTES + len(b"---\r\n") - len(header))
            if line.rstrip(b"\r\n") == b"---":
                break
            if not line or len(header) + len(line) > HEADER_BYTES:
                raise PortError("Unterminated skill front matter or header exceeds 16 KiB")
            header.extend(line)
    try:
        # Inspect only the two literal fields. Don't construct arbitrary YAML
        # objects or expand nested aliases and merges in unrelated metadata.
        root = yaml.compose(header.decode("utf-8"), Loader=yaml.SafeLoader)
        info = {}
        if isinstance(root, yaml.MappingNode):
            for key, value in root.value:
                if key.value not in ("name", "description"):
                    continue
                if (
                    key.value in info
                    or not isinstance(value, yaml.ScalarNode)
                    or value.tag != "tag:yaml.org,2002:str"
                ):
                    raise ValueError
                value.value.encode("utf-8")
                info[key.value] = value.value
    except (yaml.YAMLError, ValueError, RecursionError):
        raise PortError(f"Invalid YAML front matter in {folder}/SKILL.md") from None
    name = info.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise PortError(f"Missing or invalid skill name in {folder}/SKILL.md")
    description = info.get("description")
    if not description or not description.strip() or len(description) > 1024 or "\0" in description:
        raise PortError(f"Skill {name} needs a description of 1–1024 characters")
    return {"name": name, "description": " ".join(description.split()), "path": folder}


def select(values, parent=None):
    if not isinstance(values, list) or not all(isinstance(s, str) and s for s in values):
        raise PortError("Expected a list of skill directories or granted names")
    grants = {}
    if parent:
        for skill in parent.get("skills", []):
            grants[skill["name"]] = grants[skill["path"]] = skill
    selected = {}
    size = 0
    for value in dict.fromkeys(values):
        if parent:
            if value not in grants:
                raise PortError("Children can only use skills assigned to their parent")
            skill = grants[value]
        else:
            if not Path(value).is_absolute() or ".." in Path(value).parts or "\0" in value:
                raise PortError("Expected an absolute skill directory")
            skill = metadata(value)
        key = skill["name"].casefold()
        if key in selected:
            if selected[key] != skill:
                raise PortError(f"Duplicate skill name: {skill['name']}")
            continue
        size += len(json.dumps(skill, ensure_ascii=False).encode()) + 2
        if size > CATALOG_BYTES:
            raise PortError("Session skill catalog exceeds 32 KiB")
        selected[key] = skill
    return list(selected.values())


def instructions(skills, *, delegate):
    delegation = " To delegate, pass selected names in the MCP new tool's skills array."
    return (
        "Session skills (name, description and directory). When a skill matches the task, "
        "use the agp MCP tool read_skill(name=...) to read its SKILL.md before using it. "
        "For supporting files pass path relative to the skill directory. "
        "If the tool is unavailable, read the file directly from that directory."
        + (delegation if delegate else "")
        + "\n"
        + json.dumps(skills, ensure_ascii=False)
    )


def read(skills, name, path="SKILL.md"):
    skill = next((s for s in skills if s["name"] == name), None)
    if not skill:
        raise PortError("Skill not assigned to this session")
    with bundle_file(skill["path"], path) as stream:
        data = stream.read(FILE_BYTES + 1)
    if len(data) > FILE_BYTES:
        raise PortError("Skill file exceeds 256 KiB")
    try:
        if b"\0" not in data:
            return data.decode("utf-8")
    except UnicodeError:
        pass
    raise PortError("Expected a UTF-8 text skill file")
