"""User-level links to the skill shipped with this installation of agport."""

import shutil
import stat
from pathlib import Path

from .adapters import ADAPTERS
from .common import PortError
from .native import provider_home
from .prime import SKILL_DIR

SKILL_PROVIDERS = tuple(ADAPTERS)


def inspect_link(path):
    """Only links to this bundle qualify for removal, including equivalent relative links."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return "missing", None
    if not stat.S_ISLNK(mode):
        return "conflict", None
    target = str(path.readlink())
    try:
        matches = path.samefile(SKILL_DIR)
    except FileNotFoundError:
        return "broken", target
    return ("installed" if matches else "conflict"), target


def manage(action, provider=None):
    names = (provider,) if provider else SKILL_PROVIDERS
    if action == "install" and not (SKILL_DIR / "SKILL.md").is_file():
        raise PortError(f"Bundled skill missing at {SKILL_DIR}. Reinstall agport.")
    rows = {}
    for name in names:
        detected = shutil.which(ADAPTERS[name].binary) is not None
        if action == "install" and not provider and not detected:
            continue
        row = rows[name] = {"detected": detected, "changed": False}
        try:
            root = {
                "codex": Path.home() / ".agents",
                "claude": provider_home("claude"),
                "agy": Path.home() / ".gemini" / "config",
            }[name]
            path = root / "skills" / "agent-port"
            row["path"] = str(path)
            status, target = inspect_link(path)
            if action == "install" and status == "missing":
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    path.symlink_to(SKILL_DIR, target_is_directory=True)
                    row["changed"] = True
                except FileExistsError:
                    # A concurrent installer may have claimed this name.
                    pass
                status, target = inspect_link(path)
            elif action == "uninstall" and status == "installed":
                path.unlink()
                row["changed"] = True
                status, target = "missing", None
            row.update(status=status, target=target)
            if status in ("conflict", "broken") and action != "status":
                row["error"] = "Existing entry left untouched. Check its target before moving it."
        except (OSError, RuntimeError) as exc:
            row.update(status="error", error=str(exc))
    if not rows:
        raise PortError(
            "No supported CLI on PATH. Use agp skill install codex, agp skill install claude or agp skill install agy."
        )
    return {"action": action, "source": str(SKILL_DIR), "providers": rows}
