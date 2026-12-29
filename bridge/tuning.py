"""Druckerspezifische Filamentwerte: K-Wert (Bambu, Flow Dynamics) und Pressure Advance (Klipper).

Die Werte stehen als Extra-Felder am Filament in Spoolman, je Drucker ein eigenes Feld
(z.B. "k_x2d", "pa_sv08"). Hat ein Filament keinen eigenen Wert, wird der Wert einer
anderen Farbe derselben Produktlinie desselben Herstellers verwendet.
"""

from __future__ import annotations

import re
import statistics
from typing import Optional

from .spoolman import BAMBU_IDX_FIELD, _decode_extra

K_TOLERANCE = 0.0005  # so nah müssen K-Werte beieinander liegen, um als gleich zu gelten


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_") or "drucker"


def k_key(printer: str) -> str:
    return f"k_{slug(printer)}"


def k_cali_key(printer: str) -> str:
    return f"k_{slug(printer)}_profil"


def pa_key(printer: str) -> str:
    return f"pa_{slug(printer)}"


def orca_key(printer: str) -> str:
    return f"orca_{slug(printer)}"


def lane_data(tool: int, spool: Optional[dict], printer: str) -> dict:
    """Eintrag für OrcaSlicer (Moonraker-Datenbank, Bereich lane_data), ohne Spule leer.

    Orca liest "lane" als Text. "filament_id" ist die Kennung eines Orca-Filamentprofils und
    steht nur drin, wenn sie in Spoolman eingetragen ist. Sonst wählt Orca nach dem Material.
    """
    f = (spool or {}).get("filament") or {}
    color = f.get("color_hex") or (f.get("multi_color_hexes") or "").split(",")[0]
    lane = {
        "lane": str(tool),
        "material": (f.get("material") or "").strip(),
        "color": f"#{color.lstrip('#')[:6].upper()}" if color else "",
        "nozzle_temp": f.get("settings_extruder_temp"),
        "bed_temp": f.get("settings_bed_temp"),
        "spool_id": (spool or {}).get("id"),
    }
    profile = _decode_extra((f.get("extra") or {}).get(orca_key(printer)))
    if profile:
        lane["filament_id"] = str(profile).strip()
    return lane


def extra_number(filament: dict, key: str) -> Optional[float]:
    raw = _decode_extra((filament.get("extra") or {}).get(key))
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def line_key(filament: dict) -> tuple:
    """Produktlinie eines Filaments: (Hersteller, Material, Linie).

    Linie = Bambu-Filament-ID (z.B. GFA01 = PLA Matte), sonst das erste Wort des Namens
    ohne Material ('PLA Matte Charcoal' / 'Matte Charcoal' -> 'matte').
    """
    vendor = (filament.get("vendor") or {}).get("id") or (filament.get("vendor") or {}).get("name")
    material = (filament.get("material") or "").strip().upper()
    idx = _decode_extra((filament.get("extra") or {}).get(BAMBU_IDX_FIELD))
    if idx:
        return (vendor, material, f"idx:{idx}")
    name = (filament.get("name") or "").strip()
    if material and name.upper().startswith(material):
        name = name[len(material):].strip(" -")
    word = name.split()[0].lower() if name.split() else ""
    return (vendor, material, f"name:{word}")


def resolve(filament: dict, filaments: list, key: str):
    """(Wert, Quell-Filament) – Quell-Filament ist None, wenn der Wert am Filament selbst steht."""
    own = extra_number(filament, key)
    if own is not None:
        return own, None
    lk = line_key(filament)
    if lk[0] is None or not lk[1]:
        return None, None
    siblings = [f for f in filaments
                if f.get("id") != filament.get("id") and extra_number(f, key) is not None
                and line_key(f) == lk]
    if not siblings:
        return None, None
    values = sorted(extra_number(f, key) for f in siblings)
    median = statistics.median_low(values)
    src = next(f for f in siblings if extra_number(f, key) == median)
    return median, src


def find_profile(profiles: list, k: float, cali_idx: Optional[int], filament_id: str) -> Optional[dict]:
    """Passendes K-Profil im Drucker suchen (gleicher K-Wert, bevorzugt gemerkte Nummer)."""
    same_k = [p for p in profiles if abs(p["k"] - k) <= K_TOLERANCE]
    if not same_k:
        return None
    for p in same_k:
        if cali_idx is not None and p["cali_idx"] == cali_idx:
            return p
    for p in same_k:
        if filament_id and p["filament_id"] == filament_id:
            return p
    return same_k[0]
