"""Private local configuration shared by provider endpoints and named MCP servers."""

import os
import re
import stat
from urllib.parse import urlsplit

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from .common import PortError

VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,254}")


def private_file(path):
    """Check the opened descriptor itself. Avoid blocking on pipes or reading devices."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise PortError("Cannot open private configuration file") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PortError(
                "Configuration files must be private regular files owned by you (mode 0600)"
            )
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            raise PortError("Configuration file exceeds 64 KiB")
        return data.decode("utf-8")
    except (OSError, UnicodeError):
        raise PortError("Cannot read private configuration file as UTF-8") from None
    finally:
        os.close(fd)


def host(url):
    try:
        if isinstance(url, str) and not re.search(r"[\s\\?#\x00-\x1f\x7f]", url):
            parts = urlsplit(url)
            if (
                parts.scheme in ("https", "http")
                and parts.hostname
                and "@" not in parts.netloc
                and "%" not in parts.netloc
                and parts.port != 0
            ):
                return parts.hostname
    except ValueError:
        pass
    raise PortError("Expected an HTTP(S) base URL without credentials, query or fragment")


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value)


def parse(data):
    try:
        config = tomllib.loads(data)
    except (ValueError, RecursionError):
        # Parser diagnostics can quote arbitrary parts of the input.
        raise PortError("Invalid TOML in AGP_HOME/config.toml") from None
    if config.keys() - {"providers", "mcp"}:
        raise PortError("Expected providers or mcp tables in AGP_HOME/config.toml")
    return config
