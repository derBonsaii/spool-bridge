"""Moonraker/Klipper: aktive Spoolman-Spule setzen."""

from __future__ import annotations

import aiohttp


class Moonraker:
    def __init__(self, name: str, url: str, session: aiohttp.ClientSession):
        self.name = name
        self.url = url.rstrip("/")
        self.http = session

    async def set_active_spool(self, spool_id: int) -> None:
        async with self.http.post(f"{self.url}/server/spoolman/spool_id",
                                  json={"spool_id": spool_id}) as r:
            if r.status >= 400:
                raise RuntimeError(f"Moonraker {self.name} -> {r.status}: {(await r.text())[:200]}")

    async def gcode(self, script: str) -> None:
        async with self.http.post(f"{self.url}/printer/gcode/script", json={"script": script}) as r:
            if r.status >= 400:
                raise RuntimeError(f"Moonraker {self.name} -> {r.status}: {(await r.text())[:200]}")

    async def set_pressure_advance(self, value: float) -> None:
        await self.gcode(f"SET_PRESSURE_ADVANCE ADVANCE={value:.4f}")

    async def pressure_advance(self) -> float:
        """Aktuell im Klipper gesetzter Pressure-Advance-Wert."""
        async with self.http.get(f"{self.url}/printer/objects/query",
                                 params={"extruder": "pressure_advance"}) as r:
            if r.status >= 400:
                raise RuntimeError(f"Moonraker {self.name} -> {r.status}: {(await r.text())[:200]}")
            data = await r.json()
        return float(data["result"]["status"]["extruder"]["pressure_advance"])
