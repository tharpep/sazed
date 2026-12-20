"""Every tool's class, read from one YAML file per ability."""

from dataclasses import dataclass
from pathlib import Path

import yaml

CLASSES = ("read", "self", "reversible", "compensable", "irreversible")
_FLAGS = ("outward", "egress", "taints", "sensitive")


@dataclass(frozen=True)
class Classification:
    ability: str
    cls: str
    outward: bool
    egress: bool
    taints: bool
    sensitive: bool = False
    undo: str | None = None
    drilled: bool = False


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        for key in keys:
            if keys.count(key) > 1:
                raise ValueError(f"key {key!r} is repeated")
        return super().construct_mapping(node, deep)


def _parse(path: Path) -> dict[str, Classification]:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    if not isinstance(data, dict) or set(data) != {"tools"} or not isinstance(data["tools"], dict):
        raise ValueError(f"{path.name}: the only top-level key is a 'tools' mapping")
    parsed: dict[str, Classification] = {}
    for name, entry in data["tools"].items():
        if not isinstance(name, str):
            raise ValueError(f"{path.name}: tool name {name!r} is not a string")
        if not isinstance(entry, dict) or not set(entry) <= {"class", "undo", "drill", *_FLAGS}:
            raise ValueError(
                f"{path.name}: {name} must be a mapping of class, flags, undo and drill only"
            )
        if entry.get("class") not in CLASSES:
            raise ValueError(f"{path.name}: {name} has class {entry.get('class')!r}")
        flags = {flag: entry.get(flag, False) for flag in _FLAGS}
        if not all(isinstance(value, bool) for value in flags.values()):
            raise ValueError(f"{path.name}: {name} has a flag that is not true or false")
        undo, drill = entry.get("undo"), entry.get("drill")
        if not all(value is None or (isinstance(value, str) and value) for value in (undo, drill)):
            raise ValueError(f"{path.name}: {name} has an undo or drill that is not a name")
        parsed[name] = Classification(
            path.stem, entry["class"], **flags, undo=undo, drilled=drill is not None
        )
    return parsed


def load_classifications(directory: Path | None = None) -> dict[str, Classification]:
    """Read every *.yaml in the directory (default: this package); a repeated tool is refused."""
    loaded: dict[str, Classification] = {}
    for path in sorted((directory or Path(__file__).parent).glob("*.yaml")):
        for name, found in _parse(path).items():
            if name in loaded:
                raise ValueError(f"{name} is classified in {loaded[name].ability} and {path.stem}")
            loaded[name] = found
    return loaded


CLASSIFICATIONS: dict[str, Classification] = load_classifications()


CALLS: dict[str, Classification] = {
    "gateway_read": Classification("automations", "read", False, False, True)
}
TAINTING_CALLS: list[str] = sorted(name for name, c in CALLS.items() if c.taints)


def classification(name: str) -> Classification | None:
    return CLASSIFICATIONS.get(name) or CALLS.get(name)
