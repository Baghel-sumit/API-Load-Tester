"""In-memory variable values for the UI. Never written to disk."""
from __future__ import annotations

from typing import Iterable, Literal, Mapping

Source = Literal["typed", "postman", "shell"]


class Variables:
    """Variable values by priority: typed in the UI > imported from Postman > shell env."""

    def __init__(self, shell_env: Mapping[str, str]):
        self._shell = dict(shell_env)
        self._typed: dict[str, str] = {}
        self._imported: dict[str, str] = {}

    def set_typed(self, values: Mapping[str, str]) -> None:
        for name, value in values.items():
            if value == "":
                self._typed.pop(name, None)
            else:
                self._typed[name] = value

    def set_imported(self, values: Mapping[str, str]) -> None:
        # Postman exports often carry empty secrets; "" means "no value", as in set_typed,
        # so it must not hide a shell value or count as set.
        self._imported.update({name: value for name, value in values.items() if value != ""})

    def session_names(self) -> set[str]:
        """Names typed in the UI or loaded from Postman this session (not the shell's)."""
        return set(self._typed) | set(self._imported)

    def _layers(self) -> tuple[tuple[Source, dict[str, str]], ...]:
        return (("typed", self._typed), ("postman", self._imported), ("shell", self._shell))

    def source(self, name: str) -> Source | None:
        for src, values in self._layers():
            if name in values:
                return src
        return None

    def value(self, name: str) -> str | None:
        for _, values in self._layers():
            if name in values:
                return values[name]
        return None

    def env_for(self, names: Iterable[str]) -> dict[str, str]:
        out = {}
        for name in names:
            value = self.value(name)
            if value is not None:
                out[name] = value
        return out
