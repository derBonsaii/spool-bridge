"""Kalibrierstand je Filament: Welche Orca-Tests sind für einen Drucker erledigt?

Der Stand steht als Mehrfachauswahl am Filament in Spoolman (z.B. Feld "kalib_sv08").
Kalibriert wird pro Sorte, nicht pro Farbe: Filamente mit derselben Orca Filament-ID (oder
derselben Bambu Filament-ID) teilen sich die erledigten Tests.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

from .spoolman import BAMBU_IDX_FIELD, _decode_extra
from .tuning import line_key, orca_key, slug

log = logging.getLogger(__name__)

STEPS = ["Temperatur", "Volumenfluss", "Pressure Advance", "Flussrate", "Rückzug"]


def calib_key(printer: str) -> str:
    return f"kalib_{slug(printer)}"


def _text(filament: dict, key: str) -> str:
    return str(_decode_extra((filament.get("extra") or {}).get(key)) or "").strip()


def own_steps(filament: dict, printer: str) -> set:
    raw = _decode_extra((filament.get("extra") or {}).get(calib_key(printer)))
    return {s for s in raw if s in STEPS} if isinstance(raw, list) else set()


def same_sort(a: dict, b: dict, printer: str) -> bool:
    """Gleiche Sorte nur bei gleicher Kennung. Der Name allein ist zu unsicher."""
    orca_a, orca_b = _text(a, orca_key(printer)), _text(b, orca_key(printer))
    if orca_a and orca_b:
        return orca_a == orca_b
    idx = _text(a, BAMBU_IDX_FIELD)
    return bool(idx) and idx == _text(b, BAMBU_IDX_FIELD)


def missing_steps(filament: dict, filaments: list, printer: str) -> list:
    """Offene Tests in der Reihenfolge, in der man sie macht."""
    done = own_steps(filament, printer)
    for f in filaments:
        if f.get("id") != filament.get("id") and same_sort(filament, f, printer):
            done |= own_steps(f, printer)
    return [s for s in STEPS if s not in done]


def similar_profile(filament: dict, filaments: list, printer: str) -> Optional[str]:
    """Orca Filament-ID einer fertig getesteten, dem Namen nach gleichen Sorte (nur als Hinweis)."""
    if _text(filament, orca_key(printer)):
        return None
    lk = line_key(filament)
    if lk[0] is None or not lk[1]:
        return None
    for f in filaments:
        profile = _text(f, orca_key(printer))
        if (profile and f.get("id") != filament.get("id") and line_key(f) == lk
                and not missing_steps(f, filaments, printer)):
            return profile
    return None


class SeenFilaments:
    """Merkt sich über Neustarts, welche Filamente schon geprüft sind.

    Beim allerersten Start gelten alle vorhandenen als bekannt, damit nicht für das ganze
    Lager Meldungen kommen.
    """

    def __init__(self, path: Optional[Path]):
        self.path = path
        self.ids: Optional[set] = None
        if path and path.exists():
            try:
                self.ids = {int(i) for i in json.loads(path.read_text(encoding="utf-8"))}
            except (OSError, TypeError, ValueError) as e:
                log.warning("%s nicht lesbar (%s) – vorhandene Filamente gelten als bekannt", path, e)

    def save(self, ids: set) -> None:
        if ids == self.ids:
            return
        self.ids = set(ids)
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(ids)), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("%s nicht schreibbar (%s) – gilt nur bis zum Neustart", self.path, e)
