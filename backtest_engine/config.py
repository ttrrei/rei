"""Strict config.yml loader, PAR URL redaction, and streaming file digest for Layer 2."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

REPO_ROOT: Path = Path(__file__).resolve().parent.parent

_MERGE_TAG = "tag:yaml.org,2002:merge"
_BOOL_TAG = "tag:yaml.org,2002:bool"
_NULL_TAG = "tag:yaml.org,2002:null"
_RESERVED_YAML_WORDS = frozenset({"on", "off", "yes", "no", "true", "false", "null"})
_OBJECTSTORAGE_URL_RE = re.compile(
    r"https?://[^\s\"'<>)\]]*objectstorage\.[^\s\"'<>)\]]+",
    re.IGNORECASE,
)
_PAR_PATH_RE = re.compile(r"/p/[^\s\"'<>)\]]+", re.IGNORECASE)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:$")

_TOP_KEYS = frozenset({"oci", "paths"})
_OCI_KEYS = frozenset({"par_url", "backup_prefix"})
_PATHS_KEYS = frozenset({"raw_parquet_dir", "wide_parquet_dir", "duckdb_dir", "blind_reports_dir"})


class ConfigError(ValueError):
    """Raised when config.yml cannot be safely loaded or violates the schema."""


@dataclass(frozen=True)
class OciConfig:
    par_url: str = field(repr=False)
    backup_prefix: str


@dataclass(frozen=True)
class PathsConfig:
    raw_parquet_dir: Path
    wide_parquet_dir: Path
    duckdb_dir: Path
    blind_reports_dir: Path


@dataclass(frozen=True)
class Config:
    oci: OciConfig
    paths: PathsConfig


class _StrictConfigLoader(yaml.SafeLoader):  # type: ignore[misc]  # PyYAML has no stubs
    """SafeLoader rejecting duplicate keys, anchors, aliases, merge keys, and unquoted reserved words."""

    def compose_node(self, parent: yaml.Node | None, index: object) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise ConfigError("YAML alias is not allowed") from None
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise ConfigError("YAML anchor is not allowed") from None
        return super().compose_node(parent, index)

    def construct_scalar(self, node: yaml.ScalarNode) -> object:
        if node.style is None and (
            node.tag in (_BOOL_TAG, _NULL_TAG) or node.value.lower() in _RESERVED_YAML_WORDS
        ):
            raise ConfigError("unquoted YAML reserved word is not allowed") from None
        return super().construct_scalar(node)

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == _MERGE_TAG:
                raise ConfigError("YAML merge key '<<' is not allowed") from None
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConfigError("YAML mapping keys must be strings") from None
            if key in mapping:
                raise ConfigError("duplicate YAML key is not allowed") from None
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def redact(text: str, par_url: str) -> str:
    """Replace literal par_url, any objectstorage URL, and split PAR paths with <REDACTED_PAR_URL>."""
    has_objectstorage = "objectstorage" in text.lower()
    if par_url:
        text = re.sub(re.escape(par_url), "<REDACTED_PAR_URL>", text, flags=re.IGNORECASE)
    text = _OBJECTSTORAGE_URL_RE.sub("<REDACTED_PAR_URL>", text)
    if has_objectstorage or "objectstorage" in text.lower():
        text = _PAR_PATH_RE.sub("<REDACTED_PAR_URL>", text)
    return text


def file_digest(path: Path) -> str:
    """Return lowercase SHA-256 hex digest of a file using streaming reads."""
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _reject_symlink_or_junction(path: Path, field: str) -> None:
    """Reject symlinks and NTFS junctions on the path itself or any ancestor directory."""
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise ConfigError(f"{field} must not be or traverse a symlink")
        if candidate.is_junction():
            raise ConfigError(f"{field} must not be or traverse an NTFS junction")


def _require_exact_keys(mapping: dict[Any, Any], expected: frozenset[str], section: str) -> None:
    keys = set(mapping.keys())
    unknown = sorted(k for k in keys if k not in expected)
    if unknown:
        raise ConfigError(f"unknown key(s) in {section}: {unknown}")
    missing = sorted(k for k in expected if k not in keys)
    if missing:
        raise ConfigError(f"missing key(s) in {section}: {missing}")


def _require_non_empty_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} must be a non-empty string")
    return value


def _require_abs_path(value: object, field: str) -> Path:
    raw = _require_non_empty_str(value, field)
    if raw.startswith(("\\\\", "//")):
        raise ConfigError(f"{field} must not be a UNC path; use an absolute drive-letter path")
    win_path = PureWindowsPath(raw)
    if not _WINDOWS_DRIVE_RE.fullmatch(win_path.drive) or not win_path.is_absolute():
        raise ConfigError(f"{field} must be an absolute path with drive letter")
    for part in win_path.parts[1:]:
        if ":" in part:
            raise ConfigError(f"{field} must not contain alternate data stream syntax")
        if part.endswith((".", " ")):
            raise ConfigError(f"{field} path segments must not end with a dot or space")
    p = Path(raw)
    if not p.is_absolute():
        raise ConfigError(f"{field} must be an absolute path with drive letter")
    _reject_symlink_or_junction(p, field)
    return p


def _validate_paths_disjoint(paths: PathsConfig) -> None:
    items = (
        ("paths.raw_parquet_dir", paths.raw_parquet_dir),
        ("paths.wide_parquet_dir", paths.wide_parquet_dir),
        ("paths.duckdb_dir", paths.duckdb_dir),
        ("paths.blind_reports_dir", paths.blind_reports_dir),
    )
    try:
        resolved = [(name, Path(os.path.normcase(str(p.resolve())))) for name, p in items]
        repo_resolved = Path(os.path.normcase(str(REPO_ROOT.resolve())))
    except OSError:
        raise ConfigError("failed to resolve configured directory paths") from None

    for i, (name_a, path_a) in enumerate(resolved):
        if path_a == repo_resolved or path_a.is_relative_to(repo_resolved) or repo_resolved.is_relative_to(path_a):
            raise ConfigError(f"{name_a} must not overlap or contain repository root")
        for name_b, path_b in resolved[i + 1 :]:
            if path_a == path_b or path_a.is_relative_to(path_b) or path_b.is_relative_to(path_a):
                raise ConfigError(f"{name_a} and {name_b} must not overlap or contain each other")


def load_config(path: Path | str | None = None) -> Config:
    """Load and strictly validate config.yml from explicit path or QUANT_CONFIG env var."""
    if path is None:
        env_path = os.environ.get("QUANT_CONFIG")
        if not env_path or not env_path.strip():
            raise ConfigError("QUANT_CONFIG environment variable is not set")
        raw_cfg = env_path
    else:
        raw_cfg = str(path)

    cfg_path = _require_abs_path(raw_cfg, "config path")
    if not cfg_path.is_file():
        raise ConfigError("config file does not exist")

    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ConfigError("config file must be valid UTF-8") from None
    except OSError:
        raise ConfigError("failed to read config file") from None

    try:
        data = yaml.load(raw_text, Loader=_StrictConfigLoader)
    except ConfigError:
        raise
    except (yaml.YAMLError, ValueError):
        raise ConfigError("invalid YAML in config") from None

    if not isinstance(data, dict):
        raise ConfigError("config root must be a YAML mapping")
    _require_exact_keys(data, _TOP_KEYS, "config root")

    oci_raw = data["oci"]
    paths_raw = data["paths"]
    if not isinstance(oci_raw, dict):
        raise ConfigError("oci section must be a YAML mapping")
    if not isinstance(paths_raw, dict):
        raise ConfigError("paths section must be a YAML mapping")

    _require_exact_keys(oci_raw, _OCI_KEYS, "oci")
    _require_exact_keys(paths_raw, _PATHS_KEYS, "paths")

    oci = OciConfig(
        par_url=_require_non_empty_str(oci_raw["par_url"], "oci.par_url"),
        backup_prefix=_require_non_empty_str(oci_raw["backup_prefix"], "oci.backup_prefix"),
    )
    paths = PathsConfig(
        raw_parquet_dir=_require_abs_path(paths_raw["raw_parquet_dir"], "paths.raw_parquet_dir"),
        wide_parquet_dir=_require_abs_path(paths_raw["wide_parquet_dir"], "paths.wide_parquet_dir"),
        duckdb_dir=_require_abs_path(paths_raw["duckdb_dir"], "paths.duckdb_dir"),
        blind_reports_dir=_require_abs_path(paths_raw["blind_reports_dir"], "paths.blind_reports_dir"),
    )
    _validate_paths_disjoint(paths)
    return Config(oci=oci, paths=paths)
