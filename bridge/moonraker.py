"""Moonraker/Klipper: aktive Spoolman-Spule setzen."""

from __future__ import annotations

from typing import Optional

import aiohttp


class Moonraker:
    MACRO_TIMEOUT = 1800.0  # s, so lange darf ein laufendes Makro einen Befehl aufhalten

    def __init__(self, name: str, url: str, session: aiohttp.ClientSession):
        self.name = name
        self.url = url.rstrip("/")
        self.http = session

    async def set_active_spool(self, spool_id: int) -> None:
        async with self.http.post(f"{self.url}/server/spoolman/spool_id",
                                  json={"spool_id": spool_id}) as r:
            if r.status >= 400:
                raise RuntimeError(f"Moonraker {self.name} -> {r.status}: {(await r.text())[:200]}")

    async def gcode(self, script: str, timeout: Optional[float] = None) -> None:
        kw = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout else {}
        async with self.http.post(f"{self.url}/printer/gcode/script", json={"script": script}, **kw) as r:
            if r.status >= 400:
                raise RuntimeError(f"Moonraker {self.name} -> {r.status}: {(await r.text())[:200]}")

    async def _query(self, *objects: str) -> dict:
        async with self.http.get(f"{self.url}/printer/objects/query",
                                 params={o: "" for o in objects}) as r:
            if r.status >= 400:
                raise RuntimeError(f"Moonraker {self.name} -> {r.status}: {(await r.text())[:200]}")
            return (await r.json())["result"]["status"]

    async def tools(self) -> list[dict]:
        """Werkzeuge der INDX Suite mit ihrer Spoolman-Spule, ohne Werkzeugwechsler leer.

        INDX führt Anzahl und Zuordnung in save_variables: tool_count, t0_spool, t1_spool …
        (fehlt oder 0 = keine Spule).
        """
        variables = (await self._query("save_variables")).get("save_variables", {}).get("variables", {})
        if not any(k == "active_tool" or (k.startswith("t") and k.endswith("_spool")) for k in variables):
            return []  # tool_count allein könnte auch ein anderer Werkzeugwechsler setzen
        return [{"tool": n, "spool_id": int(variables.get(f"t{n}_spool") or 0) or None}
                for n in range(int(variables.get("tool_count") or 0))]

    async def set_tool_spool(self, tool: int, spool_id: Optional[int]) -> None:
        """Spule für ein INDX-Werkzeug eintragen (None = keine).

        Merkt sich nur die Zuordnung und ist auch während eines Drucks erlaubt. Ist das
        Werkzeug gerade am Kopf, macht INDX die Spule auch in Moonraker aktiv. Läuft ein
        langes Makro, führt Klipper den Befehl erst danach aus, daher die lange Zeitgrenze.
        """
        await self.gcode(f"INDX_SET_SPOOL TOOL={tool} ID={spool_id or 0}", timeout=self.MACRO_TIMEOUT)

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
