"""On-disk collection store: the only code that reads/writes collection files."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError

from loadtool.config import Collection, load_collection, validate_api_entry, validate_defaults

_SUFFIXES = (".yaml", ".yml", ".json")


class StoreError(Exception):
    """User-facing store problem."""


class VersionConflict(StoreError):
    pass


def _yaml(text: str = "") -> YAML:
    y = YAML()
    y.preserve_quotes = True
    # Mirror the file's list layout so hand-edited indentation survives a save.
    parent = 0
    for line in text.splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        m = re.match(r"-\s+", stripped)
        if m:
            if indent > parent:
                y.indent(mapping=2, sequence=indent - parent + m.end(), offset=indent - parent)
            break
        if stripped.endswith(":"):
            parent = indent
    return y


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "-", name.strip().lower()).strip("-")


def _equal(a, b) -> bool:
    """Equal values of the same JSON type (``True == 1`` in Python, but not here)."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def _sync(target: dict, new: dict, old: dict | None = None) -> None:
    """Update a mapping in place so untouched keys keep their comments/order/spelling.

    ``old`` is the same mapping as load_collection (PyYAML, YAML 1.1) read it, i.e. what
    the page was given. A key whose new value equals it was not touched and is left as
    written: ruamel (YAML 1.2) reads ``yes``/``off`` as strings, so comparing against the
    ruamel value alone would rewrite them as ``true``/``false``.
    """
    old = old if isinstance(old, dict) else {}
    for key in [k for k in target if k not in new]:
        del target[key]
    for key, value in new.items():
        if key in target and key in old and _equal(old[key], value):
            continue
        if key in target and isinstance(target[key], dict) and isinstance(value, dict):
            _sync(target[key], value, old.get(key))
        elif (key not in target or target[key] != value
              or isinstance(target[key], bool) != isinstance(value, bool)):
            target[key] = value


class CollectionStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # -- paths -----------------------------------------------------------
    def _path(self, file: str) -> Path:
        if (not isinstance(file, str) or not file or "/" in file or "\\" in file
                or ".." in file or file.startswith(".") or "\0" in file
                or not file.lower().endswith(_SUFFIXES)):
            raise StoreError("invalid collection file name")
        return self.root / file

    def _existing(self, file: str) -> Path:
        path = self._path(file)
        if not path.is_file():
            raise StoreError(f"collection '{file}' not found")
        return path

    @staticmethod
    def _version(path: Path) -> str:
        return str(path.stat().st_mtime_ns)

    def _check(self, path: Path, version: str, force: bool) -> None:
        if not force and version != self._version(path):
            raise VersionConflict("collection changed on disk")

    # -- reading ---------------------------------------------------------
    def list(self) -> list[dict]:
        out = [{"file": p.name, "name": p.stem} for p in self.root.iterdir()
               if p.is_file() and not p.name.startswith(".")
               and p.suffix.lower() in _SUFFIXES]
        return sorted(out, key=lambda d: (d["name"], d["file"]))

    def load(self, file: str) -> Collection:
        return load_collection(self._existing(file))

    def read(self, file: str) -> dict:
        path = self._existing(file)
        c = load_collection(path)
        return {
            "file": file, "name": path.stem, "version": self._version(path),
            "defaults": c.defaults,
            "apis": [{"index": i, "raw": raw, "error": err}
                     for i, (raw, err) in enumerate(zip(c.raw_apis, c.api_errors))],
            "file_error": c.file_error,
        }

    # -- writing ---------------------------------------------------------
    def _write(self, path: Path, text: str) -> str:
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-", suffix=".part")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text)
            if path.exists():
                shutil.copymode(path, tmp)
            else:
                umask = os.umask(0)
                os.umask(umask)
                os.chmod(tmp, 0o666 & ~umask)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return self._version(path)

    def _create_new(self, file: str, text: str) -> str:
        path = self._path(file)
        if path.exists():
            raise StoreError(f"collection '{file}' already exists")
        self._write(path, text)
        return file

    def create(self, name: str) -> str:
        slug = _slug(name)
        if not slug:
            raise StoreError("collection name is empty")
        return self._create_new(slug + ".yaml", "defaults: {}\napis: []\n")

    def write_new(self, file: str, text: str) -> str:
        return self._create_new(file, text)

    def _load_doc(self, path: Path):
        text = path.read_text()
        try:
            if path.suffix.lower() == ".json":
                data = json.loads(text)
            else:
                data = _yaml().load(text)
        except (ValueError, YAMLError) as e:
            raise StoreError(f"could not parse '{path.name}': {e}") from None
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise StoreError(f"could not parse '{path.name}': top level must be a mapping")
        return data

    def _dump(self, path: Path, data, source: str = "") -> str:
        if path.suffix.lower() == ".json":
            return json.dumps(data, indent=2) + "\n"
        buf = io.StringIO()
        _yaml(source).dump(data, buf)
        return buf.getvalue()

    @staticmethod
    def _apis(data) -> list:
        apis = data.get("apis")
        if apis is None:
            apis = CommentedSeq() if isinstance(data, CommentedMap) else []
            data["apis"] = apis
        if not isinstance(apis, list):
            raise StoreError("apis must be a list")
        return apis

    @staticmethod
    def _defaults(data) -> dict:
        defaults = data.get("defaults")
        if defaults is None:
            defaults = CommentedMap() if isinstance(data, CommentedMap) else {}
            data["defaults"] = defaults
        if not isinstance(defaults, dict):
            raise StoreError("defaults must be a mapping")
        return defaults

    def save_api(self, file: str, index: int | None, raw: dict, version: str,
                 force: bool = False) -> str:
        path = self._existing(file)
        self._check(path, version, force)
        source = path.read_text()
        data = self._load_doc(path)
        apis = self._apis(data)
        if index is not None and not 0 <= index < len(apis):
            raise StoreError("api index out of range")
        c = load_collection(path)
        others = [a.name for i, a in enumerate(c.apis) if a is not None and i != index]
        validate_api_entry(raw, c.defaults, self.root, other_names=others)
        if index is None:
            apis.append(raw)
        elif isinstance(apis[index], dict):
            old = c.raw_apis[index] if index < len(c.raw_apis) else None
            _sync(apis[index], raw, old)
        else:
            apis[index] = raw
        return self._write(path, self._dump(path, data, source))

    def delete_api(self, file: str, index: int, version: str, force: bool = False) -> str:
        path = self._existing(file)
        self._check(path, version, force)
        source = path.read_text()
        data = self._load_doc(path)
        apis = self._apis(data)
        if not 0 <= index < len(apis):
            raise StoreError("api index out of range")
        del apis[index]
        return self._write(path, self._dump(path, data, source))

    def save_defaults(self, file: str, defaults: dict, version: str,
                      force: bool = False) -> str:
        path = self._existing(file)
        self._check(path, version, force)
        validate_defaults(defaults)
        source = path.read_text()
        data = self._load_doc(path)
        _sync(self._defaults(data), defaults, load_collection(path).defaults)
        return self._write(path, self._dump(path, data, source))
