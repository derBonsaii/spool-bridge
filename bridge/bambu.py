"""Lokale MQTT-Verbindung zu einem Bambu-Drucker (LAN-/Developer-Modus nötig)."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from typing import Callable, Optional

import paho.mqtt.client as mqtt

from .filament import TraySetting

log = logging.getLogger(__name__)

Slot = tuple  # (ams_id, slot_index)


def slot_name(slot: Slot) -> str:
    ams_id, idx = slot
    if ams_id < 4:
        return f"AMS {'ABCD'[ams_id]}{idx + 1}"
    return f"AMS-HT {ams_id - 127}"


def parse_k_profiles(items: list) -> list[dict]:
    out = []
    for it in items:
        try:
            out.append({"cali_idx": int(it.get("cali_idx")), "k": float(it.get("k_value")),
                        "filament_id": str(it.get("filament_id") or ""),
                        "name": str(it.get("name") or "")})
        except (TypeError, ValueError):
            continue
    return out


def tray_cali(tray: dict) -> tuple:
    """(cali_idx, k) eines AMS-Slots; (None, None) wenn nicht gemeldet."""
    try:
        cali = int(tray["cali_idx"]) if "cali_idx" in tray else None
    except (TypeError, ValueError):
        cali = None
    try:
        k = float(tray["k"]) if tray.get("k") not in (None, "") else None
    except (TypeError, ValueError):
        k = None
    return cali, k


class AmsState:
    """Hält den zusammengeführten AMS-Zustand aus (teilweise inkrementellen) Reports."""

    def __init__(self):
        self.units: dict[int, dict[int, dict]] = {}  # ams_id -> slot -> tray-dict
        self.exist_bits: Optional[int] = None
        self.seen = False

    def merge(self, ams_block: dict) -> bool:
        """Report-Block 'print.ams' einarbeiten. True, falls AMS-Daten enthalten waren."""
        changed = False
        if "tray_exist_bits" in ams_block:
            try:
                self.exist_bits = int(str(ams_block["tray_exist_bits"]), 16)
                changed = True
            except ValueError:
                pass
        for unit in ams_block.get("ams") or []:
            try:
                ams_id = int(unit["id"])
            except (KeyError, ValueError):
                continue
            slots = self.units.setdefault(ams_id, {})
            for tray in unit.get("tray") or []:
                try:
                    idx = int(tray["id"])
                except (KeyError, ValueError):
                    continue
                if len(tray) <= 1:
                    slots[idx] = {}  # leerer Slot: nur {"id": "x"}
                else:
                    slots.setdefault(idx, {}).update(tray)
                changed = True
        if changed:
            self.seen = True
        return changed

    def occupied(self) -> set:
        result = set()
        for ams_id, slots in self.units.items():
            for idx, tray in slots.items():
                if ams_id < 4 and self.exist_bits is not None:
                    present = bool(self.exist_bits >> (ams_id * 4 + idx) & 1)
                else:
                    # Fallback (z.B. AMS HT): Slot gilt als belegt, wenn Daten gemeldet werden.
                    present = bool(tray.get("tray_type")) or bool(tray.get("state"))
                if present:
                    result.add((ams_id, idx))
        return result

    def tray(self, slot: Slot) -> dict:
        return self.units.get(slot[0], {}).get(slot[1], {})


class BambuPrinter:
    def __init__(self, name: str, host: str, serial: str, access_code: str,
                 on_update: Callable[["BambuPrinter"], None],
                 loop: asyncio.AbstractEventLoop):
        self.name = name
        self.host = host
        self.serial = serial
        self.access_code = access_code
        self.on_update = on_update
        self.loop = loop
        self.state = AmsState()
        self.connected = False
        self.last_ams_reports: list = []  # Diagnose: letzte Roh-Meldungen zum AMS
        self._seq = 0
        self._client: Optional[mqtt.Client] = None
        self.nozzle = "0.4"
        # K-Profile (Flow Dynamics) aus dem Drucker: [{cali_idx, k, filament_id, name}]
        self.k_profiles: list[dict] = []
        self.k_profiles_loaded = False

    # ------------------------------------------------------------- Verbindung
    def start(self) -> None:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id=f"spool-bridge-{self.name}-{int(time.time())}")
        c.username_pw_set("bblp", self.access_code)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # Drucker nutzt ein selbstsigniertes Zertifikat
        c.tls_set_context(ctx)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.reconnect_delay_set(2, 60)
        c.connect_async(self.host, 8883, keepalive=30)
        c.loop_start()
        self._client = c

    def stop(self) -> None:
        if self._client:
            self._client.loop_stop()
            self._client.disconnect()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("%s: MQTT-Verbindung abgelehnt (%s) – Access-Code/Developer-Modus prüfen",
                      self.name, reason_code)
            return
        self.connected = True
        log.info("%s: verbunden mit %s", self.name, self.host)
        client.subscribe(f"device/{self.serial}/report")
        self._publish({"pushing": {"sequence_id": self._next_seq(), "command": "pushall"}})
        self.request_k_profiles()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False
        log.warning("%s: Verbindung getrennt (%s)", self.name, reason_code)

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        pr = data.get("print") or {}
        if pr.get("command") == "extrusion_cali_get" and isinstance(pr.get("filaments"), list):
            self.k_profiles = parse_k_profiles(pr["filaments"])
            self.k_profiles_loaded = True
            log.info("%s: %d K-Profile geladen", self.name, len(self.k_profiles))
        ams = pr.get("ams")
        if isinstance(ams, dict):
            self.last_ams_reports = (self.last_ams_reports + [ams])[-5:]
        if isinstance(ams, dict) and self.state.merge(ams):
            self.loop.call_soon_threadsafe(self.on_update, self)

    # ------------------------------------------------------------- Befehle
    def _next_seq(self) -> str:
        self._seq += 1
        return str(self._seq)

    def _publish(self, payload: dict) -> None:
        if self._client:
            self._client.publish(f"device/{self.serial}/request", json.dumps(payload))

    def set_tray(self, slot: Slot, s: TraySetting) -> None:
        ams_id, idx = slot
        cmd = {
            "print": {
                "sequence_id": self._next_seq(),
                "command": "ams_filament_setting",
                "ams_id": ams_id,
                "tray_id": idx,
                "slot_id": idx,
                "tray_info_idx": s.tray_info_idx,
                "tray_color": s.tray_color,
                "nozzle_temp_min": s.nozzle_temp_min,
                "nozzle_temp_max": s.nozzle_temp_max,
                "tray_type": s.tray_type,
                "setting_id": "",
            }
        }
        log.info("%s: setze %s -> %s %s #%s", self.name, slot_name(slot),
                 s.tray_type, s.tray_info_idx, s.tray_color)
        self._publish(cmd)

    def request_k_profiles(self) -> None:
        """Gespeicherte K-Profile (Flow Dynamics) des Druckers abfragen."""
        self._publish({"print": {"sequence_id": self._next_seq(), "command": "extrusion_cali_get",
                                 "filament_id": "", "nozzle_diameter": self.nozzle}})

    def set_k(self, slot: Slot, cali_idx: int, filament_id: str) -> None:
        """K-Profil für einen Slot auswählen (cali_idx -1 = Standardwert)."""
        ams_id, idx = slot
        log.info("%s: K-Profil %s für %s", self.name, cali_idx, slot_name(slot))
        self._publish({"print": {
            "sequence_id": self._next_seq(),
            "command": "extrusion_cali_sel",
            "ams_id": ams_id,
            "tray_id": idx,
            "slot_id": idx,
            "cali_idx": cali_idx,
            "filament_id": filament_id,
            "nozzle_diameter": self.nozzle,
        }})

    async def wait_k_profiles(self, timeout: float = 6.0) -> None:
        if self.k_profiles_loaded:
            return
        self.request_k_profiles()
        deadline = time.monotonic() + timeout
        while not self.k_profiles_loaded and time.monotonic() < deadline:
            await asyncio.sleep(0.3)

    async def verify_k(self, slot: Slot, cali_idx: int, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if tray_cali(self.state.tray(slot))[0] == cali_idx:
                return True
            await asyncio.sleep(0.5)
        return False

    async def verify_tray(self, slot: Slot, s: TraySetting, timeout: float = 15.0) -> bool:
        """Wartet, bis der Drucker die gesetzte Filament-ID für den Slot zurückmeldet."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.state.tray(slot).get("tray_info_idx") == s.tray_info_idx:
                return True
            await asyncio.sleep(0.5)
        return False
