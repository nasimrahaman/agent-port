"""Private gateway configuration. Only selectors and references belong in session rows."""

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from .adapters import ADAPTERS
from .common import PortError, home

KEYS = {name: adapter.api_key for name, adapter in ADAPTERS.items()}
URLS = {name: adapter.base_url for name, adapter in ADAPTERS.items()}
DIRECT = {"base_url", "api_key_env", "api_key_file"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,254}")
NATIVE = {
    "claude": {"ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS"},
    "codex": {"CODEX_API_KEY"},
    "agy": {"AGY_ADC_AUTH", "GOOGLE_API_KEY"},
}


def private_file(path):
    """Check the opened descriptor itself. Avoid blocking on pipes or reading devices."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise PortError("Cannot open private endpoint file") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PortError("Endpoint files must be private regular files owned by you (mode 0600)")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            raise PortError("Endpoint file exceeds 64 KiB")
        return data.decode("utf-8")
    except (OSError, UnicodeError):
        raise PortError("Cannot read private endpoint file as UTF-8") from None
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


def validate_profile(provider, profile):
    extra = {
        "claude": {"auth_token", "model", "header_env"},
        "codex": {"header_env"},
        "agy": {"adc", "quota_project", "location"},
    }
    if not isinstance(profile, dict) or profile.keys() - DIRECT - extra[provider]:
        raise PortError("Unknown endpoint setting. Use api_key_env or api_key_file for keys")
    if "base_url" in profile:
        host(profile["base_url"])
    if "api_key_env" in profile and not matches(VARIABLE, profile["api_key_env"]):
        raise PortError("Expected an environment variable name for api_key_env")
    if "api_key_file" in profile:
        path = profile["api_key_file"]
        if not isinstance(path, str) or "\0" in path or not Path(path).is_absolute():
            raise PortError("Expected an absolute path for api_key_file")
    for option in ("auth_token", "adc"):
        if option in profile and type(profile[option]) is not bool:
            raise PortError("Expected a boolean endpoint setting")
    if len(profile.keys() & {"api_key_env", "api_key_file"}) + profile.get("adc", False) != 1:
        raise PortError("Specify exactly one API key reference (api_key_env or api_key_file)")
    for option in ("model", "quota_project", "location"):
        if option in profile and not matches(
            re.compile(r"[a-zA-Z0-9][\w.:/-]{0,127}"), profile[option]
        ):
            raise PortError("Invalid endpoint model, project or location")
    headers = profile.get("header_env", {})
    if not isinstance(headers, dict) or any(
        not re.fullmatch(r"[a-zA-Z0-9_-]+", key)
        or not matches(VARIABLE, ref)
        or key.lower()
        in ("authorization", "x-api-key", "host", "content-length", "transfer-encoding")
        for key, ref in headers.items()
    ):
        raise PortError("Expected header_env to map extra HTTP headers to variable names")


def configuration(root):
    data = private_file(root / "config.toml")
    if data is None:
        return {}
    try:
        config = tomllib.loads(data)
    except (ValueError, RecursionError):
        # Parser diagnostics can quote arbitrary parts of the input.
        raise PortError("Invalid TOML in AGP_HOME/config.toml") from None
    providers = config.get("providers", {})
    if (
        config.keys() - {"providers"}
        or not isinstance(providers, dict)
        or providers.keys() - KEYS.keys()
    ):
        raise PortError("Expected provider tables in AGP_HOME/config.toml")
    for provider, settings in providers.items():
        if not isinstance(settings, dict) or settings.keys() - {"default_endpoint", "endpoints"}:
            raise PortError("Expected default_endpoint or endpoints in provider configuration")
        profiles = settings.get("endpoints", {})
        if not isinstance(profiles, dict) or not all(matches(NAME, k) for k in profiles):
            raise PortError("Invalid endpoint profile name")
        default = settings.get("default_endpoint")
        if default is not None and (not matches(NAME, default) or default not in profiles):
            raise PortError("Unknown default endpoint")
        for profile in profiles.values():
            validate_profile(provider, profile)
    return providers


def named(config, provider, name):
    profiles = config.get(provider, {}).get("endpoints", {})
    if not matches(NAME, name) or name not in profiles:
        raise PortError("Unknown endpoint profile for this provider")
    return profiles[name]


def select(config, provider, options, parent):
    """Validate grants before persisting a session. A child cannot redirect a parent's key."""
    direct = options.keys() & DIRECT
    if direct and (parent or "endpoint" in options):
        raise PortError("Direct endpoint settings require a root session without a named profile")
    if parent and "endpoint" not in options and parent["provider"] == provider:
        options.update({k: parent[k] for k in DIRECT | {"endpoint"} if k in parent})
    if "endpoint" in options:
        name = options["endpoint"]
        if (
            parent
            and not (parent["provider"] == provider and parent.get("endpoint") == name)
            and f"{provider}:{name}" not in parent.get("allow_endpoints", [])
        ):
            raise PortError("Endpoint was not granted to the parent")
        named(config, provider, name)
    elif direct:
        validate_profile(provider, {k: options[k] for k in direct})
    elif (
        parent
        and parent["provider"] != provider
        and config.get(provider, {}).get("default_endpoint")
    ):
        raise PortError("Select an explicitly granted endpoint for this provider")
    if "allow_endpoints" in options:
        grants = options["allow_endpoints"]
        if not isinstance(grants, list) or not all(isinstance(g, str) for g in grants):
            raise PortError("Expected a list of endpoint grants")
        qualified = []
        for grant in grants:
            target, _, name = grant.rpartition(":")
            target = target or provider
            if target not in ADAPTERS:
                raise PortError("Unsupported endpoint grant provider")
            if parent and f"{target}:{name}" not in parent.get("allow_endpoints", []):
                raise PortError("Cannot extend parent endpoint grants")
            named(config, target, name)
            qualified.append(f"{target}:{name}")
        options["allow_endpoints"] = list(dict.fromkeys(qualified))


@dataclass(repr=False)
class Endpoint:
    """One turn's resolved settings. Never serialize or journal this object."""

    env: dict
    args: list
    secrets: tuple
    hostname: str | None
    auth_mode: str
    missing: bool = False

    def redact(self, text):
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def require_key(self):
        if self.missing:
            raise PortError("missing_api_key: check the endpoint key and header references")


def codex_args(url, headers):
    fields = [
        'name="agport"',
        'wire_api="responses"',
        'env_key="OPENAI_API_KEY"',
        "base_url=" + json.dumps(url, ensure_ascii=False),
    ]
    if headers:
        pairs = ",".join(f'{json.dumps(k)}="{v}"' for k, v in headers.items())
        fields.append("env_http_headers={" + pairs + "}")
    return [
        "-c",
        "model_providers.agport={" + ",".join(fields) + "}",
        "-c",
        'model_provider="agport"',
    ]


def resolve(provider, profile, env):
    """Translate a validated profile to provider-native settings, without changing os.environ."""
    key_var, url_var = KEYS[provider], URLS[provider]
    if provider == "agy":
        env.pop("GOOGLE_API_KEY", None)
    if profile is None:
        # Preserve native logins unless an API key or gateway was configured.
        token = provider == "claude" and bool(os.getenv("ANTHROPIC_AUTH_TOKEN"))
        source = "ANTHROPIC_AUTH_TOKEN" if token else key_var
        if provider == "agy" and os.getenv("AGY_ADC_AUTH") == "true":
            profile = {"adc": True}
        elif source in os.environ or os.getenv(url_var):
            profile = {"api_key_env": source}
            if token:
                profile["auth_token"] = True
            if url := os.getenv(url_var):
                profile["base_url"] = url
        else:
            secrets = tuple(env[k] for k in NATIVE[provider] if env.get(k))
            return Endpoint(env, [], secrets, None, "login")
    url = profile.get("base_url")
    hostname = host(url) if url else None
    for var in NATIVE[provider] | {key_var, url_var}:
        env.pop(var, None)
    if url:
        env[url_var] = url
    if profile.get("adc"):
        env["AGY_ADC_AUTH"] = "true"
        for field in ("quota_project", "location"):
            if field in profile:
                env["GOOGLE_CLOUD_" + field.upper()] = profile[field]
        return Endpoint(env, [], (), hostname, "adc")
    if "api_key_file" in profile:
        value = (private_file(profile["api_key_file"]) or "").strip()
    else:
        value = os.getenv(profile["api_key_env"], "").strip()
    headers = {k: os.getenv(ref, "").strip() for k, ref in profile.get("header_env", {}).items()}
    secrets = (value, *headers.values())
    if not all(secrets):
        return Endpoint(env, [], (), hostname, "api_key", missing=True)
    if any(not s.isprintable() or len(s) > 8192 for s in secrets):
        raise PortError("Invalid endpoint credential or header value")
    if provider == "claude" and profile.get(
        "auth_token", profile.get("api_key_env") == "ANTHROPIC_AUTH_TOKEN"
    ):
        key_var = "ANTHROPIC_AUTH_TOKEN"
    env[key_var] = value
    args = []
    if provider == "claude":
        for flag in ("BEDROCK", "VERTEX", "FOUNDRY"):
            env.pop("CLAUDE_CODE_USE_" + flag, None)
        if model := profile.get("model"):
            env["ANTHROPIC_MODEL"] = model
        if headers:
            env["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(f"{k}: {v}" for k, v in headers.items())
    elif provider == "codex":
        refs = {name: f"AGP_HEADER_{i}" for i, name in enumerate(headers)}
        env.update({refs[k]: v for k, v in headers.items()})
        args = codex_args(url or "https://api.openai.com/v1", refs)
    elif provider == "agy":
        args = ["--settings", json.dumps({"modelProvider": "gemini"})]
    return Endpoint(
        env, args, tuple(sorted(set(secrets), key=len, reverse=True)), hostname, "api_key"
    )


class Endpoints:
    """Keep previously identified credential sources out of unrelated subprocesses."""

    def __init__(self, root=None, references=()):
        self.root = root or home()
        self.references = set(references)

    def read(self):
        config = configuration(self.root)
        for settings in config.values():
            for profile in settings.get("endpoints", {}).values():
                if "api_key_env" in profile:
                    self.references.add(profile["api_key_env"])
                self.references.update(profile.get("header_env", {}).values())
        return config

    def validate(self, provider, options, parent):
        select(self.read(), provider, options, parent)
        if "api_key_env" in options:
            self.references.add(options["api_key_env"])

    def environment(self, provider=None):
        env = os.environ.copy()
        for name in self.references:
            env.pop(name, None)
        for other, key in KEYS.items():
            if other != provider:
                for name in NATIVE[other] | {key, URLS[other]}:
                    env.pop(name, None)
        return env

    def for_session(self, session, config=None, *, lookup=None):
        if config is None:
            config = self.read()
        provider = session["provider"]
        profile = {k: session[k] for k in DIRECT if k in session}
        if "api_key_env" in profile:
            self.references.add(profile["api_key_env"])
        if not profile:
            name = session.get("endpoint", config.get(provider, {}).get("default_endpoint"))
            # A default added on reload must not grant an existing cross-provider
            # subtree access to a new profile through implicit inheritance.
            if name and "endpoint" not in session and lookup:
                ancestor = session
                while ancestor.get("parent"):
                    ancestor = lookup(ancestor["parent"])
                    if ancestor["provider"] != provider:
                        raise PortError("Select an explicitly granted endpoint for this provider")
            profile = named(config, provider, name) if name is not None else None
        endpoint = resolve(provider, profile, self.environment(provider))
        # A file-backed key can also be exported under an old variable name.
        # Drop aliases before launch and keep them filtered after key rotation.
        if endpoint.auth_mode == "api_key":
            for name, value in os.environ.items():
                if (
                    len(value) >= 8
                    and value in endpoint.secrets
                    and name not in KEYS.values()
                    and name != "ANTHROPIC_AUTH_TOKEN"
                ):
                    self.references.add(name)
                    endpoint.env.pop(name, None)
        return endpoint
