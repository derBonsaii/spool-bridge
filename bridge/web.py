"""HTTP-API für die Leser und eine kleine Status-Seite."""

from __future__ import annotations

from pathlib import Path

import functools
import json

from aiohttp import ClientError, web

# Umlaute unverändert senden (Display am Leser)
_dumps = functools.partial(json.dumps, ensure_ascii=False)

from .service import Bridge

STATIC = Path(__file__).parent / "static"


def make_app(bridge: Bridge) -> web.Application:
    app = web.Application()

    async def index(request):
        return web.FileResponse(STATIC / "index.html")

    async def state(request):
        return web.json_response(await bridge.state())

    async def scan(request):
        data = await request.json()
        reader, uid = str(data.get("reader", "")), str(data.get("uid", ""))
        if not reader or not uid:
            return web.json_response({"result": "error", "message": "reader und uid nötig"}, status=400)
        weight = None
        try:
            if str(data.get("weight", "")).strip():
                weight = float(data["weight"])
        except (TypeError, ValueError):
            weight = None
        res = await bridge.handle_scan(reader, uid, weight)
        status = {"unknown": 404, "error": 400}.get(res["result"], 200)
        return web.json_response(res, status=status, dumps=_dumps)

    async def weight(request):
        data = await request.json()
        w = None
        try:
            if str(data.get("weight", "")).strip():
                w = float(data["weight"])
        except (TypeError, ValueError):
            w = None
        res = await bridge.handle_weight(str(data.get("reader", "")), str(data.get("uid", "")), w)
        return web.json_response(res)

    async def scale_cmd(request):
        data = await request.json()
        try:
            grams = float(data["grams"]) if data.get("grams") not in (None, "") else None
            bridge.scale_command(str(data["reader"]), str(data["cmd"]), grams)
        except (KeyError, ValueError) as e:
            return web.json_response({"result": "error", "message": str(e)}, status=400)
        return web.json_response({"result": "queued"})

    async def link(request):
        data = await request.json()
        spool_id = int(data["spool_id"]) if data.get("spool_id") else None
        filament_id = int(data["filament_id"]) if data.get("filament_id") else None
        if spool_id is None and filament_id is None:
            return web.json_response({"result": "error", "message": "spool_id oder filament_id nötig"}, status=400)
        res = await bridge.link_tag(str(data["uid"]), spool_id, filament_id)
        return web.json_response(res)

    async def assign(request):
        data = await request.json()
        printer = str(data["printer"])
        if printer not in bridge.bambu:
            return web.json_response({"result": "error", "message": "kein Bambu-Drucker"}, status=400)
        slot = (int(data["ams_id"]), int(data["slot"]))
        spool = await bridge.spoolman.spool(int(data["spool_id"]))
        await bridge.assign_bambu(printer, slot, spool)
        return web.json_response({"result": "assigned"})

    async def assign_tool(request):
        data = await request.json()
        try:
            printer, tool, spool_id = str(data["printer"]), int(data["tool"]), int(data["spool_id"])
        except (KeyError, TypeError, ValueError):
            return web.json_response({"result": "error", "message": "printer, tool und spool_id nötig"},
                                     status=400)
        if printer not in bridge.moonraker:
            return web.json_response({"result": "error", "message": "kein Klipper-Drucker"}, status=400)
        try:
            return web.json_response(await bridge.request_tool(printer, tool, spool_id))
        except (ValueError, RuntimeError, ClientError, TimeoutError) as e:
            msg = str(e) or "Drucker antwortet nicht"
            bridge.event("warn", f"{printer} T{tool}: {msg}")
            return web.json_response({"result": "error", "message": msg}, status=400)

    async def feeder(request):
        try:
            data = await request.json() if request.method == "POST" else request.query
            printer, tool = str(data["printer"]), int(data["tool"])
            filament = data["filament"] if request.method == "POST" else None
        except (KeyError, TypeError, ValueError):
            return web.json_response({"result": "error", "message": "printer, tool und filament nötig"},
                                     status=400)
        if printer not in bridge.moonraker:
            return web.json_response({"result": "error", "message": "kein Klipper-Drucker"}, status=400)
        if request.method == "POST" and not isinstance(filament, bool):
            return web.json_response({"result": "error", "message": "filament muss true oder false sein"},
                                     status=400)
        try:
            if request.method == "GET":
                return web.json_response(await bridge.feeder_view(printer, tool), dumps=_dumps)
            return web.json_response(await bridge.handle_feeder(printer, tool, filament))
        except (ValueError, RuntimeError, ClientError, TimeoutError) as e:
            msg = str(e) or "Drucker antwortet nicht"
            if request.method == "POST":
                bridge.event("warn", f"{printer} T{tool}: {msg}")
            return web.json_response({"result": "error", "message": msg}, status=400)

    async def learn_pa(request):
        data = await request.json()
        printer = str(data.get("printer", ""))
        if printer not in bridge.moonraker:
            return web.json_response({"result": "error", "message": "kein Klipper-Drucker"}, status=400)
        try:
            return web.json_response(await bridge.learn_pa(printer))
        except (ValueError, RuntimeError) as e:
            bridge.event("warn", f"{printer}: {e}")
            return web.json_response({"result": "error", "message": str(e)}, status=400)

    async def debug(request):
        out = {}
        for name, p in bridge.bambu.items():
            out[name] = {
                "connected": p.connected,
                "exist_bits": None if p.state.exist_bits is None else hex(p.state.exist_bits),
                "occupied": sorted(str(x) for x in p.state.occupied()),
                "units": {str(k): v for k, v in p.state.units.items()},
                "last_ams_reports": p.last_ams_reports,
                "k_profiles": p.k_profiles,
            }
        return web.json_response(out, dumps=lambda o: json.dumps(o, ensure_ascii=False, indent=1))

    async def health(request):
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/scan", scan)
    app.router.add_post("/api/link", link)
    app.router.add_post("/api/weight", weight)
    app.router.add_post("/api/scale", scale_cmd)
    app.router.add_post("/api/assign", assign)
    app.router.add_post("/api/assign_tool", assign_tool)
    app.router.add_post("/api/feeder", feeder)
    app.router.add_get("/api/feeder", feeder)
    app.router.add_post("/api/learn_pa", learn_pa)
    app.router.add_get("/health", health)
    app.router.add_get("/api/debug", debug)
    return app
