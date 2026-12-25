"""Configuration, path safety checks and server.properties rendering for the
local vanilla Minecraft Java test server.

Every setting has a default that keeps the server on loopback, offline, on an
external data volume and inside a small JVM heap. Environment variables and
CLI flags override those defaults; nothing is ever written inside the checkout
because both the data directory and the jar are refused there.
"""

from __future__ import annotations

import os
import pathlib
import re
import tempfile
from dataclasses import dataclass
from typing import Mapping

DEFAULT_DATA_DIR = os.path.join(tempfile.gettempdir(), "bloodcraft-testserver")
DEFAULT_VERSION = "26.1.2"
DEFAULT_PORT = 25565
DEFAULT_MEMORY = "2G"
DEFAULT_VIEW_DISTANCE = 6
DEFAULT_JAVA = "java"
DEFAULT_MANIFEST_URL = "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json"

ENV_DATA_DIR = "BLOODCRAFT_TEST_DATA_DIR"
ENV_JAR = "BLOODCRAFT_TEST_JAR"
ENV_VERSION = "BLOODCRAFT_MC_VERSION"
ENV_PORT = "BLOODCRAFT_TEST_PORT"
ENV_MEMORY = "BLOODCRAFT_TEST_MEMORY"
ENV_VIEW_DISTANCE = "BLOODCRAFT_TEST_VIEW_DISTANCE"
ENV_FLAT = "BLOODCRAFT_TEST_FLAT"
ENV_JAVA = "BLOODCRAFT_TEST_JAVA"
ENV_MANIFEST_URL = "BLOODCRAFT_MANIFEST_URL"
ENV_ACCEPT_EULA = "BLOODCRAFT_ACCEPT_EULA"

EULA_URL = "https://aka.ms/MinecraftEULA"

PROPERTIES_HEADER = (
    "# Managed by scripts/testserver/mcserver.py: loopback only, offline mode, fixed port."
)

MEMORY_PATTERN = re.compile(r"^[1-9][0-9]*[MGT]$")
VERSION_PATTERN = re.compile(r"^[0-9][0-9A-Za-z._-]*$")
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})

FLAT_LEVEL_TYPE = "minecraft\\:flat"
NORMAL_LEVEL_TYPE = "minecraft\\:normal"


class ConfigError(ValueError):
    """Raised when the environment asks for an unsafe or invalid setup."""


def checkout_root() -> pathlib.Path:
    """Return the checkout root (the directory that holds scripts/)."""
    return pathlib.Path(__file__).resolve().parents[2]


def is_inside(path: pathlib.Path, root: pathlib.Path) -> bool:
    """True when path is root itself or lives anywhere below it."""
    resolved = pathlib.Path(path).expanduser().resolve()
    base = pathlib.Path(root).expanduser().resolve()
    return resolved == base or base in resolved.parents


def _absolute(raw: object) -> pathlib.Path:
    if raw is None or str(raw).strip() == "":
        raise ConfigError("path value must not be empty")
    candidate = pathlib.Path(str(raw).strip()).expanduser()
    if not candidate.is_absolute():
        candidate = pathlib.Path.cwd() / candidate
    return candidate.resolve()


def _parse_flag(name: str, raw: object, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text == "":
        return default
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    raise ConfigError(f"{name} must be one of 1/0/true/false, got {raw!r}")


def _parse_port(raw: object) -> int:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_PORT
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError as exc:
        raise ConfigError(f"port must be an integer 1..65535, got {raw!r}") from exc
    if not 1 <= value <= 65535:
        raise ConfigError(f"port must be in 1..65535, got {value}")
    return value


def _parse_memory(raw: object) -> str:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_MEMORY
    text = str(raw).strip().upper()
    if not MEMORY_PATTERN.match(text):
        raise ConfigError(f"JVM memory must look like 2G or 2048M, got {raw!r}")
    return text


def _parse_view_distance(raw: object) -> int:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_VIEW_DISTANCE
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ConfigError(f"view distance must be an integer 2..32, got {raw!r}") from exc
    if not 2 <= value <= 32:
        raise ConfigError(f"view distance must be in 2..32, got {value}")
    return value


def _parse_version(raw: object) -> str:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_VERSION
    text = str(raw).strip()
    if not VERSION_PATTERN.match(text):
        raise ConfigError(f"version id looks invalid: {raw!r}")
    return text


@dataclass(frozen=True)
class Config:
    version: str
    data_dir: pathlib.Path
    jar_path: pathlib.Path
    port: int
    memory: str
    view_distance: int
    flat: bool
    accept_eula: bool
    java_bin: str
    manifest_url: str
    repo_root: pathlib.Path

    @property
    def run_dir(self) -> pathlib.Path:
        return self.data_dir / "run"

    @property
    def pid_path(self) -> pathlib.Path:
        return self.run_dir / "server.pid"

    @property
    def fifo_path(self) -> pathlib.Path:
        return self.run_dir / "console.in"

    @property
    def log_dir(self) -> pathlib.Path:
        return self.data_dir / "logs"

    @property
    def log_path(self) -> pathlib.Path:
        return self.log_dir / "testserver.log"

    @property
    def previous_log_path(self) -> pathlib.Path:
        return self.log_dir / "testserver.prev.log"

    @property
    def eula_path(self) -> pathlib.Path:
        return self.data_dir / "eula.txt"

    @property
    def properties_path(self) -> pathlib.Path:
        return self.data_dir / "server.properties"

    @property
    def sha1_sidecar_path(self) -> pathlib.Path:
        return self.jar_path.with_name(self.jar_path.name + ".sha1")

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        repo_root: pathlib.Path | None = None,
        overrides: Mapping[str, object] | None = None,
    ) -> "Config":
        env = os.environ if env is None else env
        overrides = {key: value for key, value in (overrides or {}).items() if value is not None}
        root = (
            pathlib.Path(repo_root).expanduser().resolve()
            if repo_root is not None
            else checkout_root()
        )

        version = _parse_version(overrides.get("version", env.get(ENV_VERSION)))
        port = _parse_port(overrides.get("port", env.get(ENV_PORT)))
        memory = _parse_memory(overrides.get("memory", env.get(ENV_MEMORY)))
        view_distance = _parse_view_distance(
            overrides.get("view_distance", env.get(ENV_VIEW_DISTANCE))
        )
        flat = _parse_flag(ENV_FLAT, overrides.get("flat", env.get(ENV_FLAT)), True)
        accept_eula = env.get(ENV_ACCEPT_EULA) == "1"
        java_bin = str(overrides.get("java") or env.get(ENV_JAVA) or DEFAULT_JAVA)
        manifest_url = str(
            overrides.get("manifest_url") or env.get(ENV_MANIFEST_URL) or DEFAULT_MANIFEST_URL
        )

        data_raw = overrides.get("data_dir") or env.get(ENV_DATA_DIR) or DEFAULT_DATA_DIR
        data_dir = _absolute(data_raw)
        jar_raw = overrides.get("jar") or env.get(ENV_JAR)
        jar_path = _absolute(jar_raw) if jar_raw else data_dir / f"server-{version}.jar"

        for label, path in (("data directory", data_dir), ("server jar", jar_path)):
            if is_inside(path, root):
                raise ConfigError(
                    f"refusing to use a {label} inside the repository ({root}): {path}; "
                    f"set {ENV_DATA_DIR} / {ENV_JAR} to a path outside the checkout"
                )
        if data_dir == pathlib.Path(data_dir.anchor):
            raise ConfigError(f"refusing to use the filesystem root as data directory: {data_dir}")
        if jar_path == data_dir:
            raise ConfigError(f"server jar path must be a file, not the data directory: {jar_path}")

        return cls(
            version=version,
            data_dir=data_dir,
            jar_path=jar_path,
            port=port,
            memory=memory,
            view_distance=view_distance,
            flat=flat,
            accept_eula=accept_eula,
            java_bin=java_bin,
            manifest_url=manifest_url,
            repo_root=root,
        )


def managed_properties(config: Config) -> dict[str, str]:
    """Keys this tool always owns: loopback binding, offline mode, world shape."""
    return {
        "online-mode": "false",
        "server-ip": "127.0.0.1",
        "server-port": str(config.port),
        "enforce-secure-profile": "false",
        "view-distance": str(config.view_distance),
        "simulation-distance": str(config.view_distance),
        "level-type": FLAT_LEVEL_TYPE if config.flat else NORMAL_LEVEL_TYPE,
        "generator-settings": "{}",
        "generate-structures": "false" if config.flat else "true",
        "pause-when-empty-seconds": "0",
    }


def default_properties(config: Config) -> dict[str, str]:
    """Keys filled in only when the existing file does not already define them."""
    return {
        "level-name": "world",
        "motd": f"BloodCraft test server ({config.version})",
        "difficulty": "peaceful",
        "white-list": "false",
    }


def render_server_properties(config: Config, existing: str | None = None) -> str:
    """Rewrite server.properties, keeping unknown user keys in place.

    Managed keys are replaced, duplicate keys collapse to the first occurrence,
    and missing defaults are appended. The result is idempotent: rendering the
    output again returns byte-identical text.
    """
    managed = managed_properties(config)
    defaults = default_properties(config)
    seen: set[str] = set()
    lines: list[str] = []
    if existing:
        for raw in existing.splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith(("#", "!")):
                continue
            key, separator, value = stripped.partition("=")
            key = key.strip()
            if not key or key in seen:
                continue
            seen.add(key)
            if key in managed:
                lines.append(f"{key}={managed[key]}")
            elif separator:
                lines.append(f"{key}={value.strip()}")
            else:
                lines.append(key)
    for key, value in managed.items():
        if key not in seen:
            seen.add(key)
            lines.append(f"{key}={value}")
    for key, value in defaults.items():
        if key not in seen:
            seen.add(key)
            lines.append(f"{key}={value}")
    return PROPERTIES_HEADER + "\n" + "\n".join(lines) + "\n"
