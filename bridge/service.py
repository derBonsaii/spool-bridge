"""Kernlogik: Scans entgegennehmen, Slots erkennen, Drucker und Spoolman aktualisieren."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Callable, Optional

from . import __version__
from .bambu import BambuPrinter, Slot, slot_name, tray_cali
from .calibration import STEPS, SeenFilaments, calib_key, missing_steps, similar_profile
from .config import Config
from .detector import SlotDetector
from .filament import bambu_spool_info, base_material, tray_setting
from .moonraker import Moonraker
from .tuning import find_profile, k_cali_key, k_key, extra_number, lane_data, orca_key, pa_key, resolve
from .spoolman import Spoolman, empty_spool_weight, filament_label, spool_tags, uid_matches, normalize_uid, spool_choice_label, spool_label

log = logging.getLogger(__name__)


def spool_view(spool: dict, tuning: Optional[list] = None) -> dict:
    """Spule fürs Web-UI."""
    f = spool.get("filament") or {}
    color = (f.get("color_hex") or "")
    if not color and f.get("multi_color_hexes"):
        color = f["multi_color_hexes"].split(",")[0]
    return {
        "id": spool["id"],
        "label": spool_label(spool),
        "vendor": (f.get("vendor") or {}).get("name", "") or "",
        "color": color.lstrip("#")[:6],
        "remaining": spool.get("remaining_weight"),
        "total": spool.get("initial_weight") or f.get("weight"),
        "empty": empty_spool_weight(spool),
        "location": spool.get("location") or "",
        "tags": len(spool_tags(spool)),
        "tuning": tuning or [],
    }


class ScaleState:
    """Live-Zustand einer Waage (wird laufend von der Waage gemeldet)."""

    STABLE_COUNT = 3        # so viele Meldungen in Folge ...
    STABLE_RANGE = 2.0      # ... innerhalb dieser Spanne (g) = Gewicht ruhig
    MIN_WEIGHT = 30.0       # darunter gilt der Teller als leer
    REAPPLY_DIFF = 2.0      # erst bei dieser Änderung (g) erneut in Spoolman schreiben

    def __init__(self, reader: str):
        self.reader = reader
        self.weight: Optional[float] = None
        self.uid = ""
        self.t: Optional[float] = None
        self.history: deque = deque(maxlen=self.STABLE_COUNT)
        self.last_applied: dict[str, float] = {}
        self.spool_id: Optional[int] = None    # zuletzt erkannte Spule auf der Waage
        self.spool_seen: Optional[float] = None
        self.cmd: Optional[str] = None          # wartender Befehl an die Waage

    def stable_weight(self) -> Optional[float]:
        if len(self.history) < self.STABLE_COUNT:
            return None
        if max(self.history) - min(self.history) > self.STABLE_RANGE:
            return None
        return sum(self.history) / len(self.history)


def display_fields(spool: dict, remaining: Optional[float] = None) -> dict:
    """Kurze Texte fürs Display am Leser (alles als Strings)."""
    f = spool.get("filament") or {}
    if remaining is None and spool.get("remaining_weight") is not None:
        remaining = spool["remaining_weight"]
    return {
        "vendor": (f.get("vendor") or {}).get("name", "") or "",
        "material": f.get("material") or "",
        "name": f.get("name") or "",
        "remaining": f"{remaining:.0f}" if remaining is not None else "",
    }


class Bridge:
    def __init__(self, cfg: Config, spoolman: Spoolman,
                 clock: Callable[[], float] = time.monotonic):
        self.cfg = cfg
        self.spoolman = spoolman
        self.clock = clock
        self.bambu: dict[str, BambuPrinter] = {}
        self.moonraker: dict[str, Moonraker] = {}
        self.detectors: dict[str, SlotDetector] = {}
        self.events: deque = deque(maxlen=50)
        self.unknown: Optional[dict] = None
        self._tasks: set = set()
        self._spool_cache: tuple = (None, [])
        self._filament_cache: tuple = (None, [])
        self._rfid: dict[str, dict] = {}  # printer -> slot -> {uuid, spool_id, remain}
        self.scales: dict[str, ScaleState] = {}
        self.updates = None  # UpdateChecker, falls aktiv
        self._k_seen: dict[tuple, tuple] = {}   # (drucker, slot) -> (cali_idx, k) zuletzt gemeldet
        self.ready: Optional[dict] = None  # zuletzt gewogene Spule, die noch keinen Platz hat: {spool_id, t}
        self._mr_state: dict[str, dict] = {}    # Klipper-Drucker -> {"t", "connected", "tools"}
        self._mr_busy: set = set()              # laufende Abfragen
        self._tool_lock = asyncio.Lock()
        self.tool_pending: dict[str, dict] = {}  # Klipper-Drucker -> laufende Zuweisung {tool, spool_id}
        self._feeder: dict[tuple, bool] = {}     # (Klipper-Drucker, Werkzeug) -> Filament in der Leiste
        self._lane_lock = asyncio.Lock()
        self._lanes: dict[str, dict] = {}        # Klipper-Drucker -> zuletzt abgelegte Orca-Einträge
        self.seen_filaments = SeenFilaments(None)  # main() setzt die Datei neben der config.yaml
        self._calib_logged: set = set()          # Filamente, deren Meldung schon im Ereignis-Log steht
        self._k_quiet: dict[tuple, float] = {}  # (drucker, slot) -> bis dann nichts lernen

    READY_SECONDS = 900.0  # so lange bietet die Statusseite die gewogene Spule zum Zuweisen an
    TOOL_WAIT = 5.0        # s, danach läuft eine Werkzeug-Zuweisung im Hintergrund weiter
    LANE_SYNC = 30.0       # s zwischen zwei Abgleichen für OrcaSlicer
    CALIB_POLL = 60.0      # s zwischen zwei Prüfungen auf neue, nicht kalibrierte Filamente
    MR_POLL = 5.0          # s zwischen zwei Abfragen der Klipper-Werkzeuge
    K_QUIET = 20.0  # s nach Einlegen/Setzen: K-Änderungen kommen von uns/dem Drucker, nicht vom Nutzer

    def filament_fields(self) -> dict:
        """Extra-Felder am Filament für die Drucker aus der Konfiguration."""
        fields = {}
        for name, p in self.cfg.printers.items():
            if p.type == "bambu":
                fields[k_key(name)] = (f"K-Wert {name}", "float")
                fields[k_cali_key(name)] = (f"K-Profil {name}", "integer")
            else:
                fields[pa_key(name)] = (f"Pressure Advance {name}", "float")
                if p.orca_sync:
                    fields[orca_key(name)] = (f"Orca Filament-ID {name}", "text")
            if p.calibration:
                fields[calib_key(name)] = (f"Kalibrierung {name}", "choice", STEPS)
        return fields

    # ------------------------------------------------------------ Setup
    def add_bambu(self, printer: BambuPrinter) -> None:
        self.bambu[printer.name] = printer
        self.detectors[printer.name] = SlotDetector(window=self.cfg.window_seconds)

    def add_moonraker(self, mr: Moonraker) -> None:
        self.moonraker[mr.name] = mr

    # ------------------------------------------------------------ Hilfen
    def event(self, level: str, text: str) -> None:
        log.log(logging.WARNING if level in ("warn", "error") else logging.INFO, text)
        self.events.appendleft({"t": time.time(), "level": level, "text": text})

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            self.event("error", f"Fehler: {task.exception()}")

    def _location(self, printer_name: str, slot: Optional[Slot] = None) -> str:
        pc = self.cfg.printers[printer_name]
        if slot is None:
            return pc.location
        ams_id, idx = slot
        if ams_id >= 4:  # AMS HT: eigenes, einfaches Format
            return f"{pc.location} {slot_name(slot)}"
        fmt = pc.slot_location or "{printer} AMS {unit}{slot}"
        return fmt.format(printer=pc.location, unit="ABCD"[ams_id], slot=idx + 1)

    def _bambuddy(self, printer_name: str) -> bool:
        return self.cfg.printers[printer_name].bambu_rfid == "bambuddy"

    def _is_printer_location(self, location: str) -> bool:
        for p in self.cfg.printers.values():
            if location == p.location or location.startswith(p.location + " "):
                return True
        return False

    async def cached_spools(self, max_age: float = 5.0) -> list:
        ts, spools = self._spool_cache
        if ts is None or self.clock() - ts > max_age:
            spools = await self.spoolman.spools()
            self._spool_cache = (self.clock(), spools)
        return spools

    async def cached_filaments(self, max_age: float = 30.0) -> list:
        ts, fil = self._filament_cache
        if ts is None or self.clock() - ts > max_age:
            fil = await self.spoolman.filaments()
            self._filament_cache = (self.clock(), fil)
        return fil

    def _invalidate(self) -> None:
        self._spool_cache = (None, [])
        self._filament_cache = (None, [])

    # ------------------------------------------------------------ Scan
    async def handle_scan(self, reader: str, uid: str, weight: Optional[float] = None) -> dict:
        uid = normalize_uid(uid)
        if reader not in self.cfg.readers:
            self.event("error", f"Unbekannter Leser '{reader}' – in config.yaml unter readers eintragen")
            return {"result": "error", "message": "unknown reader"}
        printer = self.cfg.readers[reader]  # None = reine Waage ohne Drucker

        spool = await self.spoolman.find_by_uid(uid)
        if spool is None:
            self.unknown = {"uid": uid, "reader": reader, "weight": weight, "t": time.time()}
            self.event("warn", f"Unbekannter Tag {uid} – im Web-UI einer Spule zuweisen")
            return {"result": "unknown", "uid": uid}

        label = spool_label(spool)
        remaining = None
        scale = self.scales.setdefault(reader, ScaleState(reader))
        scale.spool_id, scale.spool_seen = spool["id"], self.clock()
        if weight is not None:
            remaining = await self._apply_weight(spool, weight)
            scale.last_applied[uid] = weight
        info = display_fields(spool, remaining)
        self.ready = {"spool_id": spool["id"], "t": self.clock()}
        if not printer:
            return {"result": "weighed", "spool": label, **info}
        if printer in self.moonraker:
            await self._assign_moonraker(printer, spool)
            return {"result": "assigned", "spool": label, **info}

        det = self.detectors[printer]
        # Slots mit Original-Bambu-Spule (RFID) nie einem gescannten Tag zuordnen
        rfid_slots = {s for s in det.occupied
                      if bambu_spool_info(self.bambu[printer].state.tray(s))}
        hit = det.scan(spool["id"], self.clock(), exclude=rfid_slots)
        if hit:
            slot, _ = hit
            await self.assign_bambu(printer, slot, spool)
            return {"result": "assigned", "spool": label, "slot": slot_name(slot), **info}
        self.event("info", f"{label} bereit – jetzt in einen AMS-Slot am {printer} stecken "
                           f"({int(self.cfg.window_seconds)} s)")
        return {"result": "armed", "spool": label, **info}

    async def link_tag(self, uid: str, spool_id: Optional[int] = None,
                       filament_id: Optional[int] = None) -> dict:
        if spool_id is None:
            if filament_id is None:
                raise ValueError("spool_id oder filament_id nötig")
            spool = await self.spoolman.create_spool(filament_id, self.cfg.storage_location)
            spool_id = spool["id"]
            self.event("ok", f"Neue Spule {spool_label(spool)} angelegt")
        await self.spoolman.link_uid(spool_id, uid)
        self._invalidate()
        spool = await self.spoolman.spool(spool_id)
        self.event("ok", f"Tag {normalize_uid(uid)} mit {spool_label(spool)} verknüpft")
        reader = (self.unknown or {}).get("reader")
        weight = (self.unknown or {}).get("weight")
        self.unknown = None
        if reader:  # gleich so behandeln, als wäre die Spule gescannt worden
            return await self.handle_scan(reader, uid, weight)
        return {"result": "linked"}

    # ------------------------------------------------------------ Waage
    async def handle_weight(self, reader: str, uid: str, weight: Optional[float]) -> dict:
        """Laufende Meldung einer Waage: Gewicht + Tag, der gerade aufliegt.

        Liegt eine bekannte Spule ruhig auf und hat sich das Gewicht seit dem letzten
        Eintrag geändert, wird das Restgewicht in Spoolman nachgeführt. Die Antwort
        enthält einen wartenden Befehl (Tara/Kalibrieren) für die Waage.
        """
        if reader not in self.cfg.readers:
            return {"cmd": ""}
        s = self.scales.setdefault(reader, ScaleState(reader))
        uid = normalize_uid(uid)
        if s.uid and not uid:
            s.last_applied.clear()  # Spule abgehoben -> beim nächsten Auflegen neu wiegen
        s.uid, s.t = uid, self.clock()
        if weight is None or weight < ScaleState.MIN_WEIGHT:
            s.weight = weight
            s.history.clear()
        else:
            s.weight = weight
            s.history.append(weight)

        stable = s.stable_weight()
        if uid and stable is not None:
            last = s.last_applied.get(uid)
            if last is None or abs(stable - last) > ScaleState.REAPPLY_DIFF:
                spool = await self.spoolman.find_by_uid(uid)
                if spool is not None:
                    s.last_applied[uid] = stable
                    s.spool_id, s.spool_seen = spool["id"], self.clock()
                    await self._apply_weight(spool, stable)
        if uid and s.spool_id is not None:
            s.spool_seen = self.clock()

        cmd, s.cmd = s.cmd, None
        return {"cmd": cmd or ""}

    def scale_command(self, reader: str, cmd: str, grams: Optional[float] = None) -> None:
        s = self.scales.setdefault(reader, ScaleState(reader))
        if cmd == "tare":
            s.cmd = "tare"
            self.event("info", f"Waage {reader}: Tara angefordert")
        elif cmd == "calibrate" and grams and grams > 0:
            s.cmd = f"cal:{grams:.1f}"
            self.event("info", f"Waage {reader}: Kalibrieren mit {grams:.0f} g angefordert")
        else:
            raise ValueError("unbekannter Befehl")

    async def _apply_weight(self, spool: dict, gross: float) -> Optional[float]:
        """Bruttogewicht (Spule auf der Waage) -> Restgewicht in Spoolman."""
        empty = empty_spool_weight(spool)
        label = spool_label(spool)
        if empty is None:
            self.event("warn", f"{label}: {gross:.0f} g gewogen, aber kein Leergewicht der Spule "
                               f"in Spoolman – bei Spule, Filament oder Hersteller eintragen")
            return None
        remaining = max(0.0, gross - empty)
        await self.spoolman.set_remaining(spool["id"], remaining)
        self._invalidate()
        self.event("ok", f"{label}: {gross:.0f} g gewogen − {empty:.0f} g Leerspule "
                         f"= {remaining:.0f} g Rest")
        return remaining

    # ------------------------------------------------------------ Moonraker
    async def _assign_moonraker(self, printer: str, spool: dict) -> None:
        mr = self.moonraker[printer]
        await mr.set_active_spool(spool["id"])
        loc = self._location(printer)
        await self.spoolman.move_all(loc, self.cfg.storage_location, except_id=spool["id"])
        await self.spoolman.place(spool, loc, self._is_printer_location)
        self._invalidate()
        self.event("ok", f"{printer}: aktive Spule {spool_label(spool)}")
        pa, src = resolve(spool.get("filament") or {}, await self.cached_filaments(0), pa_key(printer))
        if pa is not None:
            await mr.set_pressure_advance(pa)
            via = f" (übernommen von {spool_label({'filament': src})})" if src else ""
            self.event("ok", f"{printer}: Pressure Advance {pa:.4f}{via} gesetzt")

    async def refresh_moonraker(self, printer: str) -> None:
        """Erreichbarkeit und Werkzeuge eines Klipper-Druckers für die Statusseite holen."""
        if printer in self._mr_busy:
            return
        self._mr_busy.add(printer)
        try:
            tools = await self.moonraker[printer].tools()
            self._mr_state[printer] = {"t": self.clock(), "connected": True, "tools": tools}
        except Exception as e:  # Drucker aus oder nicht erreichbar
            log.debug("%s nicht erreichbar: %s", printer, e)
            old = self._mr_state.get(printer, {})
            self._mr_state[printer] = {"t": self.clock(), "connected": False,
                                       "tools": old.get("tools", [])}
        finally:
            self._mr_busy.discard(printer)

    async def sync_lanes(self, printer: str) -> None:
        """Filamente aller Werkzeuge für OrcaSlicer ablegen, nur was sich geändert hat."""
        if not self.cfg.printers[printer].orca_sync:
            return
        mr = self.moonraker[printer]
        async with self._lane_lock:  # sonst könnte ein älterer Stand den neueren überschreiben
            tools = await mr.tools()
            spools = {s["id"]: s for s in await self.cached_spools()}
            done = self._lanes.setdefault(printer, {})
            for t in tools:
                lane = lane_data(t["tool"], spools.get(t["spool_id"]), printer)
                if done.get(t["tool"]) != lane:
                    await mr.set_lane(t["tool"], lane)
                    done[t["tool"]] = lane

    async def run_lane_sync(self) -> None:
        """Hält die Orca-Einträge aktuell, auch wenn die Zuordnung am Drucker geändert wird."""
        failed: set = set()
        while True:
            for name in self.moonraker:
                try:
                    await self.sync_lanes(name)
                    failed.discard(name)
                except Exception as e:  # Drucker oder Spoolman aus: nur einmal melden
                    if name not in failed:
                        log.warning("%s: Filamente für OrcaSlicer nicht aktualisiert: %s", name, e)
                    failed.add(name)
            await asyncio.sleep(self.LANE_SYNC)

    # ------------------------------------------------------------ Kalibrierung
    def _calib_printers(self) -> list:
        return [n for n, p in self.cfg.printers.items() if p.calibration]

    def calibration_view(self, filaments: list) -> list:
        """Nicht fertig kalibrierte Filamente fürs Web-UI."""
        out = []
        for printer in self._calib_printers():
            for f in filaments:
                missing = missing_steps(f, filaments, printer)
                if missing:
                    color = f.get("color_hex") or (f.get("multi_color_hexes") or "").split(",")[0]
                    out.append({"printer": printer, "id": f["id"], "label": filament_label(f),
                                "color": color.lstrip("#")[:6], "missing": missing,
                                "similar": similar_profile(f, filaments, printer)})
        return sorted(out, key=lambda x: (x["printer"], x["label"].lower()))

    async def check_calibration(self) -> None:
        """Neue Filamente suchen und melden, wenn noch Kalibriertests offen sind."""
        if not self._calib_printers():
            return
        filaments = await self.spoolman.filaments()
        ids = {f["id"] for f in filaments}
        seen = self.seen_filaments
        if seen.ids is None:
            seen.save(ids)
            return
        failed = set()
        for f in filaments:
            if f["id"] in seen.ids:
                continue
            todo = self.calibration_text(f, filaments)
            if not todo:
                continue
            text = f"{filament_label(f)}: {todo}"
            if f["id"] not in self._calib_logged:
                self._calib_logged.add(f["id"])
                self.event("warn", f"Neues Filament noch nicht kalibriert – {text}")
            if self.cfg.notify_url:
                try:
                    await self.spoolman.notify(self.cfg.notify_url, {
                        "title": "Neues Filament kalibrieren", "message": text, "filament_id": f["id"]})
                except Exception as e:  # beim nächsten Durchgang nochmals versuchen
                    log.warning("Meldung zu Filament %s nicht zugestellt: %s",
                                f["id"], str(e) or type(e).__name__)
                    failed.add(f["id"])
        seen.save(ids - failed)

    def calibration_text(self, filament: dict, filaments: list) -> str:
        """Offene Tests eines Filaments als Text, leer wenn alles erledigt ist."""
        parts = []
        for printer in self._calib_printers():
            missing = missing_steps(filament, filaments, printer)
            if not missing:
                continue
            part = f"{printer} offen: {', '.join(missing)}"
            profile = similar_profile(filament, filaments, printer)
            if profile:
                part += f". Gleiche Sorte wie {profile}? Dann diese Orca Filament-ID eintragen"
            parts.append(part)
        return "; ".join(parts)

    async def run_calibration_check(self) -> None:
        failed = False
        while True:
            try:
                await self.check_calibration()
                failed = False
            except Exception as e:  # Spoolman aus: nur einmal melden
                if not failed:
                    log.warning("Kalibrierstand nicht geprüft: %s", str(e) or type(e).__name__)
                failed = True
            await asyncio.sleep(self.CALIB_POLL)

    # ------------------------------------------------------------ Wandleiste
    def ready_spool_id(self) -> Optional[int]:
        """Zuletzt gewogene Spule, solange sie noch auf einen Platz wartet."""
        if self.ready and self.clock() - self.ready["t"] <= self.READY_SECONDS:
            return self.ready["spool_id"]
        return None

    async def handle_feeder(self, printer: str, tool: int, filament: bool) -> dict:
        """Meldung eines Filamentschalters: Filament in den Platz von T<tool> geschoben / heraus.

        Beim Einschieben bekommt das Werkzeug die zuletzt gewogene Spule. Die Leiste meldet nur
        Wechsel. Eine wiederholte Meldung ohne Herausziehen dazwischen ändert nichts.
        """
        key = (printer, tool)
        if not filament:
            self._feeder[key] = False
            return {"result": "removed"}
        if self._feeder.get(key):
            return {"result": "unchanged"}
        spool_id = self.ready_spool_id()
        if spool_id is None:
            self._feeder[key] = True
            self.event("info", f"{printer} T{tool}: Filament eingeschoben, aber keine frisch gewogene "
                               f"Spule – Zuordnung bleibt, wie sie ist")
            return {"result": "no_spool"}
        res = await self.request_tool(printer, tool, spool_id,
                                      load=self.cfg.printers[printer].feeder_load)
        self._feeder[key] = True  # erst nach Erfolg: sonst darf die Leiste es nochmals versuchen
        return {**res, "spool_id": spool_id}

    async def feeder_view(self, printer: str, tool: int) -> dict:
        """Kurze Angaben zu einem Werkzeug fürs Display der Wandleiste."""
        tools = {t["tool"]: t["spool_id"] for t in await self.moonraker[printer].tools()}
        if tool not in tools:
            raise ValueError(f"{printer} hat kein Werkzeug T{tool}")
        spool = next((s for s in await self.cached_spools() if s["id"] == tools[tool]), None)
        out = {"tool": tool, "spool_id": None, "vendor": "", "material": "", "name": "",
               "color": "", "remaining": None, "total": None}
        if spool:
            v = spool_view(spool)
            f = spool.get("filament") or {}
            out.update(spool_id=spool["id"], vendor=v["vendor"], material=f.get("material") or "",
                       name=f.get("name") or "", color=v["color"], remaining=v["remaining"],
                       total=v["total"])
        return out

    async def _offer_load(self, printer: str, tool: int, spool: dict) -> None:
        """Lade-Dialog öffnen. Klappt das nicht, bleibt die Zuweisung trotzdem gültig."""
        material = ((spool.get("filament") or {}).get("material") or "").strip().upper()
        try:
            if await self.moonraker[printer].offer_load(tool, [material, base_material(material)]
                                                        if material else []):
                self.event("info", f"{printer} T{tool}: Laden am Drucker bestätigen")
            else:
                self.event("info", f"{printer} T{tool}: Druck läuft, Lade-Dialog nicht geöffnet")
        except Exception as e:
            self.event("warn", f"{printer} T{tool}: Lade-Dialog nicht geöffnet "
                               f"({str(e) or 'Drucker antwortet nicht'})")

    async def request_tool(self, printer: str, tool: int, spool_id: int, load: bool = False) -> dict:
        """Zuweisung starten und kurz abwarten.

        Führt der Drucker gerade ein langes Makro aus, läuft sie im Hintergrund weiter und
        wird danach eingetragen.
        """
        if printer in self.tool_pending:
            raise ValueError(f"{printer} trägt noch die vorige Zuweisung ein – bitte kurz warten")
        self.tool_pending[printer] = {"tool": tool, "spool_id": spool_id}
        task = asyncio.ensure_future(self.assign_tool(printer, tool, spool_id, load))
        self._tasks.add(task)
        done, _ = await asyncio.wait({task}, timeout=self.TOOL_WAIT)
        if done:
            self._tasks.discard(task)
            self.tool_pending.pop(printer, None)
            return task.result()

        def finished(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            self.tool_pending.pop(printer, None)
            if not t.cancelled() and t.exception():
                self.event("error", f"{printer} T{tool}: "
                                    f"{str(t.exception()) or 'Drucker antwortet nicht'} – bitte erneut zuweisen")
        task.add_done_callback(finished)
        self.event("info", f"{printer} T{tool}: wird eingetragen, sobald der Drucker sein Makro beendet hat")
        return {"result": "pending"}

    async def assign_tool(self, printer: str, tool: int, spool_id: int, load: bool = False) -> dict:
        """Spule einem Werkzeug eines Klipper-Druckers mit Werkzeugwechsler (INDX) zuweisen."""
        mr = self.moonraker[printer]
        async with self._tool_lock:  # Doppelklick / zwei offene Seiten
            tools = {t["tool"]: t for t in await mr.tools()}
            if tool not in tools:
                raise ValueError(f"{printer} hat kein Werkzeug T{tool}")
            spool = await self.spoolman.spool(spool_id)
            # Die Rolle hat ihren Platz: nicht mehr auf einen AMS-Slot warten
            for det in self.detectors.values():
                if det.armed_spool == spool_id:
                    det.disarm()
            for other in tools.values():  # eine Rolle kann nur in einem Werkzeug stecken
                if other["tool"] != tool and other["spool_id"] == spool_id:
                    await mr.set_tool_spool(other["tool"], None)
            await mr.set_tool_spool(tool, spool_id)
            now = {t["tool"]: t["spool_id"] for t in await mr.tools()}
            if now.get(tool) != spool_id:
                raise RuntimeError(f"T{tool} hat die Spule nicht übernommen – am Drucker prüfen")

            if self.ready and self.ready["spool_id"] == spool_id:
                self.ready = None

            loc = f"{self._location(printer)} T{tool}"
            await self.spoolman.move_all(loc, self.cfg.storage_location, except_id=spool_id)
            await self.spoolman.place(spool, loc, self._is_printer_location)
            self._invalidate()
        await self.refresh_moonraker(printer)
        self.event("ok", f"{printer} T{tool}: {spool_label(spool)} zugewiesen")
        try:
            await self.sync_lanes(printer)
        except Exception as e:  # der regelmässige Abgleich holt es nach
            log.warning("%s: Filamente für OrcaSlicer nicht aktualisiert: %s", printer, e)
        if load:
            self._spawn(self._offer_load(printer, tool, spool))
        return {"result": "assigned"}

    async def learn_pa(self, printer: str) -> dict:
        """Aktuellen Pressure Advance des Druckers beim Filament der aktiven Spule speichern."""
        mr = self.moonraker[printer]
        loc = self._location(printer)
        spool = next((s for s in await self.cached_spools(0) if s.get("location") == loc), None)
        if spool is None:
            raise ValueError("keine aktive Spule – zuerst Spule am Leser scannen")
        pa = await mr.pressure_advance()
        await self.spoolman.set_filament_extra(spool["filament"], {pa_key(printer): round(pa, 4)})
        self._invalidate()
        self.event("ok", f"{printer}: Pressure Advance {pa:.4f} für {spool_label(spool)} gespeichert "
                         f"– gilt auch für andere Farben dieser Produktlinie ohne eigenen Wert")
        return {"result": "saved", "pa": pa}

    # ------------------------------------------------------------ Bambu
    def on_bambu_update(self, printer: BambuPrinter) -> None:
        st = printer.state
        if any(a < 4 for a in st.units) and st.exist_bits is None:
            return  # noch kein vollständiger Stand – Basis erst nach pushall bilden
        det = self.detectors[printer.name]
        occupied = st.occupied()
        assignments, removed = det.update_occupancy(occupied, self.clock())
        seen = self._rfid.setdefault(printer.name, {})
        for slot, spool_id in assignments:
            self._spawn(self._assign_by_id(printer.name, slot, spool_id))
        for slot in removed:
            seen.pop(slot, None)
            self._spawn(self._slot_emptied(printer.name, slot))
        for key in [k for k in self._k_seen if k[0] == printer.name and k[1] not in occupied]:
            del self._k_seen[key]
        for slot in occupied:
            self._check_k(printer, slot)

        # Original-Bambu-Spulen (RFID): automatisch in Spoolman anlegen bzw. nachführen
        for slot in occupied:
            info = bambu_spool_info(st.tray(slot))
            if info is None:
                continue
            known = seen.get(slot)
            if known is None or known["uuid"] != info["uuid"]:
                seen[slot] = {"uuid": info["uuid"], "spool_id": None, "remain": info["remain_pct"]}
                if self._bambuddy(printer.name):
                    self._spawn(self._learn_bambu_tag(printer.name, slot, info))
                else:
                    self._spawn(self._register_bambu_spool(printer.name, slot, info))
            elif self._bambuddy(printer.name):
                continue  # Restmenge führt Bambuddy nach
            elif known["spool_id"] and info["remain_pct"] != known["remain"] and info["remaining"] is not None:
                known["remain"] = info["remain_pct"]
                self._spawn(self._sync_remaining(known["spool_id"], info["remaining"]))

    # ------------------------------------------------------------ K-Wert (Bambu)
    def _check_k(self, printer: BambuPrinter, slot: Slot) -> None:
        """Hat jemand am Drucker/in Bambu Studio ein K-Profil für den Slot gewählt -> lernen."""
        key = (printer.name, slot)
        cali, k = tray_cali(printer.state.tray(slot))
        if cali is None:
            return
        prev = self._k_seen.get(key)
        self._k_seen[key] = (cali, k)
        if prev is None:  # frisch eingelegt (oder Bridge neu gestartet): nur merken
            self._k_quiet[key] = self.clock() + self.K_QUIET
            return
        if prev == (cali, k) or cali < 0 or not k or k <= 0:
            return
        if self.clock() < self._k_quiet.get(key, 0):
            return
        self._spawn(self._learn_k(printer.name, slot, cali, k))

    async def _learn_k(self, printer: str, slot: Slot, cali: int, k: float) -> None:
        loc = self._location(printer, slot)
        spool = next((s for s in await self.cached_spools(0) if s.get("location") == loc), None)
        if spool is None:
            self.event("info", f"{printer} {slot_name(slot)}: K {k:.3f} gewählt, aber keine Spule "
                               f"aus Spoolman in diesem Slot – nicht gespeichert")
            return
        f = spool.get("filament") or {}
        current, _src = resolve(f, await self.cached_filaments(0), k_key(printer))
        own_cali = extra_number(f, k_cali_key(printer))
        if current is not None and abs(current - k) < 1e-6 and (_src is not None or own_cali == cali):
            return  # nichts Neues (z.B. von der Bridge selbst gesetzt)
        await self.spoolman.set_filament_extra(f, {k_key(printer): round(k, 4),
                                                   k_cali_key(printer): cali})
        self._invalidate()
        p = self.bambu[printer]
        prof = next((x for x in p.k_profiles if x["cali_idx"] == cali), None)
        if prof is None:
            p.request_k_profiles()  # neues Profil -> Liste auffrischen
        name = f" (Profil «{prof['name']}»)" if prof and prof.get("name") else ""
        self.event("ok", f"{printer}: K {k:.3f}{name} für {spool_label(spool)} in Spoolman gespeichert "
                         f"– gilt auch für andere Farben dieser Produktlinie ohne eigenen Wert")

    async def apply_k(self, printer: str, slot: Slot, spool: dict, filament_id: str) -> None:
        """Gespeicherten K-Wert des Filaments im Drucker für den Slot auswählen."""
        f = spool.get("filament") or {}
        k, src = resolve(f, await self.cached_filaments(0), k_key(printer))
        if k is None:
            return
        cali = extra_number(src or f, k_cali_key(printer))
        p = self.bambu[printer]
        await p.wait_k_profiles()
        prof = find_profile(p.k_profiles, k, int(cali) if cali is not None else None, filament_id)
        via = f" (übernommen von {spool_label({'filament': src})})" if src else ""
        if prof is None:
            self.event("warn", f"{printer} {slot_name(slot)}: K {k:.3f}{via} für {spool_label(spool)} "
                               f"gespeichert, aber kein passendes K-Profil im Drucker – Profil am "
                               f"Drucker/in Bambu Studio anlegen und einmal für den Slot wählen")
            return
        key = (printer, slot)
        self._k_quiet[key] = self.clock() + self.K_QUIET
        if tray_cali(p.state.tray(slot))[0] == prof["cali_idx"]:
            return  # schon gewählt
        p.set_k(slot, prof["cali_idx"], prof["filament_id"] or filament_id)
        ok = await p.verify_k(slot, prof["cali_idx"])
        self._k_quiet[key] = self.clock() + self.K_QUIET
        if ok:
            self.event("ok", f"{printer} {slot_name(slot)}: K {k:.3f}{via} gesetzt")
        else:
            self.event("warn", f"{printer} {slot_name(slot)}: K-Profil gesendet, aber keine "
                               f"Bestätigung – am Drucker prüfen")

    async def _learn_bambu_tag(self, printer: str, slot: Slot, info: dict) -> None:
        """Bambuddy-Modus: nur die RFID-Kennung an die (von Bambuddy angelegte) Spule hängen."""
        if not info.get("tag_uid"):
            return
        spool = None
        for _ in range(6):  # Bambuddy legt die Spule evtl. erst gerade an
            spool = await self.spoolman.find_by_bambu_uuid(info["uuid"])
            if spool:
                break
            await asyncio.sleep(5)
        if spool is None:
            log.info("%s %s: Bambu-Spule (noch) nicht in Spoolman – Bambuddy-Sync prüfen",
                     printer, slot_name(slot))
            self._rfid.get(printer, {}).pop(slot, None)  # beim nächsten Report erneut
            return
        if not any(uid_matches(t, info["tag_uid"]) for t in spool_tags(spool)):
            await self.spoolman.link_uid(spool["id"], info["tag_uid"])
            self._invalidate()
            self.event("info", f"{printer} {slot_name(slot)}: {spool_label(spool)} – RFID-Tag für "
                               f"Leser/Waage gemerkt")
        await self.apply_k(printer, slot, spool, info["idx"])

    async def _register_bambu_spool(self, printer: str, slot: Slot, info: dict) -> None:
        try:
            await self._register_bambu_spool_inner(printer, slot, info)
        except Exception:
            # beim nächsten Report erneut versuchen
            self._rfid.get(printer, {}).pop(slot, None)
            raise

    async def _register_bambu_spool_inner(self, printer: str, slot: Slot, info: dict) -> None:
        loc = self._location(printer, slot)
        spool, how = await self.spoolman.find_bambu_candidate(info, loc)
        if spool is None:
            filament = await self.spoolman.find_or_create_bambu_filament(info)
            spool = await self.spoolman.create_bambu_spool(filament["id"], info["uuid"], loc,
                                                           info["remaining"])
            hint = (" – mehrere passende Spulen ohne Bambu-UUID gefunden, bitte Duplikat prüfen"
                    if how == "ambiguous" else "")
            self.event("warn" if hint else "ok",
                       f"{printer} {slot_name(slot)}: Bambu-Spule erkannt und in Spoolman "
                       f"angelegt ({spool_label(spool)}){hint}")
        elif how != "uuid":
            # z.B. über die Waage angelegt: UUID nachtragen, Restgewicht der Waage behalten
            await self.spoolman.adopt_bambu_spool(spool, info["uuid"])
            self.event("ok", f"{printer} {slot_name(slot)}: Bambu-Spule {spool_label(spool)} "
                             f"erkannt und mit der bestehenden Spule verbunden")
        else:
            if spool.get("archived"):
                await self.spoolman._req("PATCH", f"/spool/{spool['id']}", json={"archived": False})
            if info["remaining"] is not None:
                await self.spoolman.set_remaining(spool["id"], info["remaining"])
            self.event("ok", f"{printer} {slot_name(slot)}: Bambu-Spule {spool_label(spool)} erkannt")
        if info.get("tag_uid"):
            # RFID-Kennung des gelesenen Chips merken -> Spule ist am Leser/an der Waage erkennbar
            await self.spoolman.link_uid(spool["id"], info["tag_uid"])
        await self.spoolman.move_all(loc, self.cfg.storage_location, except_id=spool["id"])
        await self.spoolman.place(spool, loc, self._is_printer_location)
        self._invalidate()
        entry = self._rfid.get(printer, {}).get(slot)
        if entry and entry["uuid"] == info["uuid"]:
            entry["spool_id"] = spool["id"]
        if not spool.get("filament"):
            spool = await self.spoolman.spool(spool["id"])
        await self.apply_k(printer, slot, spool, info["idx"])

    async def _sync_remaining(self, spool_id: int, grams: float) -> None:
        await self.spoolman.set_remaining(spool_id, grams)
        self._invalidate()

    async def _assign_by_id(self, printer: str, slot: Slot, spool_id: int) -> None:
        await self.assign_bambu(printer, slot, await self.spoolman.spool(spool_id))

    async def assign_bambu(self, printer: str, slot: Slot, spool: dict) -> None:
        p = self.bambu[printer]
        setting = tray_setting(spool)
        self._k_quiet[(printer, slot)] = self.clock() + self.K_QUIET  # Drucker wechselt evtl. selbst das Profil
        p.set_tray(slot, setting)
        loc = self._location(printer, slot)
        await self.spoolman.move_all(loc, self.cfg.storage_location, except_id=spool["id"],
                                     skip_bambu=self._bambuddy(printer))
        await self.spoolman.place(spool, loc, self._is_printer_location)
        self._invalidate()
        if self.ready and self.ready["spool_id"] == spool["id"]:
            self.ready = None
        ok = await p.verify_tray(slot, setting)
        if ok:
            self.event("ok", f"{printer} {slot_name(slot)}: {spool_label(spool)} eingestellt")
        else:
            self.event("warn", f"{printer} {slot_name(slot)}: Befehl gesendet, aber keine Bestätigung "
                               f"vom Drucker – Slot am Display prüfen")
        await self.apply_k(printer, slot, spool, setting.tray_info_idx)

    async def _slot_emptied(self, printer: str, slot: Slot) -> None:
        loc = self._location(printer, slot)
        await self.spoolman.move_all(loc, self.cfg.storage_location,
                                     skip_bambu=self._bambuddy(printer))
        self._invalidate()
        self.event("info", f"{printer} {slot_name(slot)}: Spule entnommen")

    # ------------------------------------------------------------ Status fürs UI
    async def state(self) -> dict:
        try:
            spools = await self.cached_spools()
            filaments = await self.cached_filaments()
        except Exception as e:  # Spoolman nicht erreichbar
            spools, filaments = [], []
            log.warning("Spoolman nicht erreichbar: %s", e)
        all_fil = filaments
        tuning_keys = []
        for name, p in self.cfg.printers.items():
            if p.type == "bambu":
                tuning_keys.append((f"K {name}", k_key(name), 3))
            else:
                tuning_keys.append((f"PA {name}", pa_key(name), 4))

        def tuning(sp: dict) -> list:
            out = []
            for label, key, digits in tuning_keys:
                val, src = resolve(sp.get("filament") or {}, all_fil, key)
                if val is not None:
                    out.append({"label": label, "value": round(val, digits), "inherited": src is not None})
            return out

        by_loc = {s.get("location"): spool_label(s) for s in spools if s.get("location")}
        by_id = {s["id"]: spool_label(s) for s in spools}

        now = self.clock()
        spool_by_id = {sp["id"]: sp for sp in spools}
        printers = []
        for name, p in self.bambu.items():
            det = self.detectors[name]
            occ = p.state.occupied()
            slots = []
            for ams_id in sorted(p.state.units):
                for idx in sorted(p.state.units[ams_id]):
                    slot = (ams_id, idx)
                    tray = p.state.tray(slot)
                    slots.append({
                        "ams_id": ams_id, "slot": idx, "name": slot_name(slot),
                        "occupied": slot in occ,
                        "type": tray.get("tray_type", ""),
                        "color": (tray.get("tray_color") or "")[:6],
                        "spool": by_loc.get(self._location(name, slot), ""),
                        "k": tray_cali(tray)[1],
                    })
            armed = det.armed_spool
            printers.append({"name": name, "type": "bambu", "connected": p.connected,
                             "armed": armed, "armed_label": by_id.get(armed, "") if armed else "",
                             "slots": slots})
        for name in self.moonraker:
            ms = self._mr_state.get(name)
            if ms is None or now - ms["t"] > self.MR_POLL:
                self._spawn(self.refresh_moonraker(name))  # im Hintergrund, die Seite wartet nicht
            ms = ms or {"connected": False, "tools": []}
            tools = []
            for t in ms["tools"]:
                sp = spool_by_id.get(t["spool_id"])
                tools.append({"tool": t["tool"], "spool_id": t["spool_id"],
                              "spool": spool_label(sp) if sp else "",
                              "color": spool_view(sp)["color"] if sp else "",
                              "remaining": sp.get("remaining_weight") if sp else None})
            printers.append({"name": name, "type": "moonraker", "connected": ms["connected"],
                             "spool": by_loc.get(self._location(name), ""), "tools": tools,
                             "pending": self.tool_pending.get(name)})
        ready = None
        if self.ready and now - self.ready["t"] <= self.READY_SECONDS:
            sp = spool_by_id.get(self.ready["spool_id"])
            ready = spool_view(sp) if sp else None
        scales = []
        for r, sc in self.scales.items():
            spool = None
            if sc.spool_id is not None and sc.spool_seen is not None and now - sc.spool_seen < 30:
                spool = spool_by_id.get(sc.spool_id)
            scales.append({
                "reader": r,
                "printer": self.cfg.readers.get(r) or "",
                "online": sc.t is not None and now - sc.t < 8,
                "weight": sc.weight,
                "uid": sc.uid,
                "pending": sc.cmd or "",
                "spool": spool_view(spool, tuning(spool)) if spool else None,
                "unknown_tag": bool(sc.uid) and (self.unknown or {}).get("uid") == sc.uid,
            })
        return {
            "version": __version__,
            "update": self.updates.update_available if self.updates else None,
            "printers": printers,
            "scales": scales,
            "ready": ready,
            "calibration": self.calibration_view(filaments),
            "inventory": sorted((spool_view(sp, tuning(sp)) for sp in spools),
                                key=lambda x: (x["location"].lower(), x["label"].lower())),
            "events": list(self.events),
            "unknown": self.unknown,
            "filaments": sorted(({"id": f["id"], "label": filament_label(f),
                                  "color": f.get("color_hex")}
                                 for f in (filaments if self.unknown else [])),
                                key=lambda x: x["label"].lower()),
            "spools": sorted(({"id": s["id"], "label": spool_choice_label(s),
                               "color": (s.get("filament") or {}).get("color_hex")} for s in spools),
                             key=lambda x: x["label"].lower()),
        }
