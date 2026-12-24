"""Find the bad mod: switch half of them off, play, say what happened, repeat.

``crowd`` is the smallest set of mods known to crash. Every round switches some
suspects off in it, together with whatever needs them. Still crashing: they were
not it, and stay off. Working: it is one of them. Playing with everything else
on is what also catches a mod that only crashes together with another.

The mods that were on at the start are written down before anything is renamed,
and the record goes only when all of them are on again. Closing the launcher,
or the PC, halfway loses nothing.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from core import dependencies, disk, modmanager
from core.dependencies import Jar

RECORD = "maestro-badmod.json"
OFF = ".disabled"
BUSY = "You are looking for a bad mod in this instance. Open Mods and finish that first, so your mods can be put back as they were."

TESTING = "testing"  # start the game, then answer
FOUND = "found"
UNSURE = "unsure"  # narrowed down, but without it the game crashed as well
NOT_A_MOD = "not_a_mod"  # crashes with every suspect off


class BadModError(RuntimeError):
    """Plain words. The mods can still be put back."""


@dataclass(frozen=True)
class State:
    stage: str
    round: int
    rounds_left: int  # at most, this one included
    total: int
    switched_off: tuple[str, ...]  # file names, for this round
    suspects: tuple[str, ...]  # file names
    names: tuple[str, ...]  # the suspects as people know them


def _path(instance: Path | str) -> Path:
    return Path(instance) / RECORD


def _read(instance: Path | str) -> Optional[dict]:
    try:
        data = json.loads(_path(instance).read_text(encoding="utf-8"))
        for key in ("original", "crowd", "suspects", "off"):
            if not all(isinstance(name, str) and modmanager._is_enabled_name(name) for name in data[key]):
                return None
            for name in data[key]:
                modmanager._mod_path(instance, name)  # a plain file name, nothing that leads out of mods/
        return data if isinstance(data["round"], int) and isinstance(data["stage"], str) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, modmanager.ModManagerError):
        return None


def active(instance: Path | str) -> bool:
    return _path(instance).is_file() and _read(instance) is not None


def _jars(instance: Path | str, names: Iterable[str]) -> dict[str, Jar]:
    folder = modmanager.mods_directory(instance)
    found = {}
    for name in names:
        for path in (folder / name, folder / (name + OFF)):
            if path.is_file():
                found[name] = dependencies.read_jar(path) or Jar(path, "", name, frozenset(), ())
                break
    return found


def _with_dependents(jars: dict[str, Jar], crowd: set[str], off: set[str]) -> set[str]:
    """``off`` plus everything in ``crowd`` that could not load without it."""
    def provided(names: set[str]) -> set[str]:
        return {mod for name in names if name in jars for mod in jars[name].provides}

    before, off = provided(crowd), set(off)
    while True:
        now = provided(crowd - off)
        more = {name for name in crowd - off if name in jars
                and any(need in before and need not in now for need in jars[name].needs)}
        if not more:
            return off
        off |= more


def _split(jars: dict[str, Jar], crowd: set[str], suspects: list[str]) -> set[str]:
    """What to switch off next: about half the suspects, never all. Empty when they can't be told apart."""
    groups = sorted(((_with_dependents(jars, crowd, {name}), name) for name in suspects),
                    key=lambda item: (len(item[0].intersection(suspects)), item[1].lower()))
    off: set[str] = set()
    for group, _ in groups:
        # Not just both groups: with two mods that bring the same thing off, whoever needs it goes too.
        together = _with_dependents(jars, crowd, off | group)
        count = len(together.intersection(suspects))
        if count <= math.ceil(len(suspects) / 2) or (not off and count < len(suspects)):
            off = together
    return off


def _next(data: dict, jars: dict[str, Jar]) -> dict:
    suspects, crowd = data["suspects"], set(data["crowd"])
    if not suspects:
        return {**data, "stage": NOT_A_MOD, "off": []}
    off = _split(jars, crowd, suspects) if len(suspects) > 1 else set()
    if off:
        return {**data, "off": sorted(off), "last": False}
    # Down to one, or to mods that need each other. Last test: everything as it was, only without these.
    original = set(data["original"]).intersection(jars)
    off = _with_dependents(jars, original, set(suspects))
    if data.get("worked") == sorted(off) and crowd == original:
        return {**data, "stage": FOUND, "off": []}
    return {**data, "crowd": sorted(original), "off": sorted(off), "last": True}


def _apply(instance: Path | str, original: Iterable[str], off: set[str]) -> None:
    """Switch exactly ``off`` off. Safe to repeat; files deleted since are skipped."""
    folder = modmanager.mods_directory(instance)
    for name in original:
        wanted = name not in off
        source = name + OFF if wanted else name
        if (folder / source).is_file() and not (folder / (name if wanted else name + OFF)).exists():
            try:
                modmanager.set_enabled(instance, source, wanted)
            except modmanager.ModManagerError as exc:
                raise BadModError(str(exc)) from exc


def _save(instance: Path | str, data: dict) -> None:
    try:
        disk.write_json(_path(instance), data)
    except OSError as exc:
        raise BadModError(f"Could not write down which mods are on. {disk.explain(exc)}") from exc


def _state(instance: Path | str, data: dict) -> State:
    jars = _jars(instance, data["suspects"])
    count = len(data["suspects"])
    left = 0 if data["stage"] != TESTING else 1 if data.get("last") else math.ceil(math.log2(max(count, 1))) + 1
    # Dependents go off as well, so what is off is more than the suspects tested.
    return State(data["stage"], data["round"], left, len(data["original"]), tuple(data["off"]), tuple(data["suspects"]),
                 tuple(jars[name].name if name in jars else name for name in data["suspects"]))


def load(instance: Path | str) -> Optional[State]:
    data = _read(instance)
    return _state(instance, data) if data else None


def _off(data: dict) -> set[str]:
    return set(data["original"]) - (set(data["crowd"]) - set(data["off"])) if data["stage"] == TESTING else set()


def _move(instance: Path | str, data: dict, before: Optional[dict] = None) -> State:
    """Write the next step down, then make the folder match it. If that fails the step ``before`` still counts."""
    _save(instance, data)
    try:
        _apply(instance, data["original"], _off(data))
    except BadModError:
        if before:
            _save(instance, before)  # The next round was never played, so its answer must not be asked for.
            try:
                _apply(instance, before["original"], _off(before))
            except BadModError:
                pass  # Answering again, or stopping, sorts the rest out.
        raise
    return _state(instance, data)


def start(instance: Path | str) -> State:
    """Begin, or go on where it stopped."""
    data = _read(instance)
    if data is None:
        names = sorted(path.name for path in modmanager._scan(instance) if modmanager._is_enabled_name(path.name))
        if not names:
            raise BadModError("No mods are switched on here, so none of them can be the cause.")
        folder = modmanager.mods_directory(instance)
        if twin := next((name for name in names if (folder / (name + OFF)).exists()), None):
            raise BadModError(f"{twin} is in Mods twice, once switched on and once switched off. Delete one of them first, then try again.")
        data = _next({"original": names, "crowd": names, "suspects": names, "off": [], "round": 1, "stage": TESTING},
                     _jars(instance, names))
    return _move(instance, data)


def answer(instance: Path | str, crashed: bool) -> State:
    """What the game did with the current half switched off."""
    data = before = _read(instance)
    if data is None or data["stage"] != TESTING:
        raise BadModError("There is no test to answer. Start again from the crash window.")
    jars = _jars(instance, data["original"])
    off = set(data["off"])
    data = {**data, "round": data["round"] + 1}
    if data.get("last"):
        stage = (NOT_A_MOD if off.issuperset(jars) else UNSURE) if crashed else FOUND
        return _move(instance, {**data, "stage": stage, "off": []}, before)
    # A mod deleted by hand since the start is nobody's suspect any more.
    suspects = [name for name in data["suspects"] if name in jars]
    if crashed:
        data["crowd"] = sorted(set(data["crowd"]) - off)
        data["suspects"] = [name for name in suspects if name not in off]
    else:
        data["suspects"] = [name for name in suspects if name in off]
        data["worked"] = sorted(off)
    return _move(instance, _next(data, jars), before)


def finish(instance: Path | str) -> list[str]:
    """Every mod that was on at the start is on again. Returns the ones deleted since."""
    data = _read(instance)
    if data is None:
        return []
    _apply(instance, data["original"], set())
    folder = modmanager.mods_directory(instance)
    stuck = [name for name in data["original"] if not (folder / name).is_file() and (folder / (name + OFF)).is_file()]
    if stuck:
        raise BadModError(f"{', '.join(stuck)} could not be switched on again. Close Minecraft, then try again.")
    try:
        _path(instance).unlink()
    except OSError as exc:
        raise BadModError(f"Your mods are back, but the search could not be closed. {disk.explain(exc)}") from exc
    return [name for name in data["original"] if not (folder / name).is_file()]
