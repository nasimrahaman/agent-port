"""Validate session skill grants and provision native or MCP discovery."""

import codecs
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from .common import PortError

MODES = ("native", "mcp")
HEADER_BYTES = 16 * 1024
FILE_BYTES = 256 * 1024
CATALOG_BYTES = 32 * 1024
STAGE_BYTES = 64 * 1024 * 1024
STAGE_ENTRIES = 4096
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
def directory_fd(directory):
    """Reopen canonical components without following links, even after a restart."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    folder = None
    try:
        folder = os.open("/", flags)
        for part in Path(directory).parts[1:]:
            child = os.open(part, flags, dir_fd=folder)
            os.close(folder)
            folder = child
        yield folder
    finally:
        if folder is not None:
            os.close(folder)


@contextmanager
def regular_file(folder, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PortError("Expected a regular skill file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


@contextmanager
def bundle_file(directory, relative):
    if not isinstance(relative, str) or not relative or "\0" in relative:
        raise PortError("Expected a relative skill file path")
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not path.name:
        raise PortError("Expected a relative file inside the skill directory")
    try:
        with (
            directory_fd(Path(directory) / path.parent) as folder,
            regular_file(folder, path.name) as stream,
        ):
            yield stream
    except (OSError, ValueError):
        raise PortError(
            f"Cannot read skill file {path} in {directory}. Check the path and symlinks."
        ) from None


def _infer(folder, stream):
    """Derive a bounded catalog entry from the first paragraph of plain Markdown."""
    name = Path(folder).name
    if not NAME.fullmatch(name):
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("._-")[:64]
    if not name:
        raise PortError(f"Cannot infer a skill name from {folder}. Add YAML front matter.")
    data = stream.read(HEADER_BYTES + 1)
    try:
        # A long paragraph may cross the byte limit in the middle of a character.
        text = codecs.getincrementaldecoder("utf-8-sig")().decode(
            data[:HEADER_BYTES], final=len(data) <= HEADER_BYTES
        )
    except UnicodeError:
        raise PortError(f"Expected a UTF-8 text skill file in {folder}") from None
    if "\0" in text:
        raise PortError(f"Expected a UTF-8 text skill file in {folder}")
    title = ""
    paragraph = []
    for line in text.splitlines():
        line = line.strip()
        heading = re.fullmatch(r"#{1,6}(?:\s+(.*))?", line)
        if not line or heading:
            if paragraph:
                break
            if heading and not title:
                title = heading[1] or ""
            continue
        if len(paragraph) == 1 and re.fullmatch(r"=+|-+", line):
            title = title or paragraph[0]
            paragraph.clear()
            continue
        paragraph.append(line)
    description = " ".join((" ".join(paragraph) or title).split())[:1024].rstrip()
    if not description:
        raise PortError(f"Cannot infer a skill description from {folder}/SKILL.md")
    return {"name": name, "description": description, "path": folder}


def _metadata(folder, stream):
    """Return the catalog entry and whether a native copy needs a header."""
    if stream.readline(16).rstrip(b"\r\n") != b"---":
        stream.seek(0)
        return _infer(folder, stream), True

    import yaml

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
    return {"name": name, "description": " ".join(description.split()), "path": folder}, False


def metadata(folder):
    with bundle_file(folder, "SKILL.md") as stream:
        return _metadata(folder, stream)[0]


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


def settings(values, mode=None, parent=None):
    """Persist the choice. Sessions stored before native support used MCP."""
    if values is None or values == []:
        if mode is not None:
            raise PortError("skill_mode requires at least one skill")
        return {}
    if mode is not None and mode not in MODES:
        raise PortError("Expected skill_mode native or mcp")
    if parent:
        inherited = parent.get("skill_mode", "mcp")
        if mode is not None and mode != inherited:
            raise PortError("Children inherit their parent's skill_mode")
        mode = inherited
    return {"skills": select(values, parent), "skill_mode": mode or "native"}


def native(session):
    return session.get("skill_mode") == "native" and bool(session.get("skills"))


def _check(skill, stream):
    """Revalidate the assigned name and return any metadata needed for staging."""
    info, plain = _metadata(skill["path"], stream)
    if info["name"] != skill["name"]:
        raise PortError(f"Skill changed name since assignment: {skill['name']}")
    return info if plain else None


def needs_header(skill):
    with bundle_file(skill["path"], "SKILL.md") as stream:
        return _check(skill, stream) is not None


def _chunks(stream, skill):
    """Add front matter only to the root SKILL.md, preserving the original bytes."""
    if skill is not None:
        if info := _check(skill, stream):
            import yaml

            fields = {k: info[k] for k in ("name", "description")}
            header = yaml.safe_dump(fields, sort_keys=False, allow_unicode=True, width=4096)
            yield f"---\n{header}---\n\n".encode()
        stream.seek(0)
    while chunk := stream.read(65536):
        yield chunk


def stage(skills, destination):
    """Copy only granted bundles into a worker's private plugin or workspace."""
    remaining = STAGE_BYTES
    entries = STAGE_ENTRIES

    def copy_tree(skill, folder, target, depth=0):
        nonlocal remaining, entries
        if depth > 64:
            raise PortError("Skill directory nesting exceeds 64 levels")
        target.mkdir(mode=0o700, parents=True)
        with os.scandir(folder) as listing:
            for entry in listing:
                if entry.name.startswith(".") or entry.name == "__pycache__":
                    continue
                entries -= 1
                if entries < 0:
                    raise PortError("Native skill bundles exceed 4096 files and directories")
                path = target / entry.name
                if entry.is_dir(follow_symlinks=False):
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
                    child = os.open(entry.name, flags, dir_fd=folder)
                    try:
                        copy_tree(skill, child, path, depth + 1)
                    finally:
                        os.close(child)
                elif entry.is_file(follow_symlinks=False):
                    with regular_file(folder, entry.name) as src, path.open("xb") as dst:
                        root_doc = depth == 0 and entry.name == "SKILL.md"
                        for chunk in _chunks(src, skill if root_doc else None):
                            remaining -= len(chunk)
                            if remaining < 0:
                                raise PortError("Native skill bundles exceed 64 MiB")
                            dst.write(chunk)
                        if os.fstat(src.fileno()).st_mode & 0o111:
                            path.chmod(0o700)
                else:
                    raise PortError(f"Unsupported skill symlink or special file: {entry.name}")

    for skill in skills:
        target = destination / skill["name"]
        if target.is_relative_to(skill["path"]):
            raise PortError("Skill directory must be separate from the worker workspace")
        try:
            with directory_fd(skill["path"]) as folder:
                copy_tree(skill, folder, target)
            if not (target / "SKILL.md").is_file():
                raise PortError(f"Cannot read skill file SKILL.md in {skill['path']}")
        except OSError as exc:
            raise PortError(f"Cannot stage skill {skill['name']}: {exc}") from None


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
