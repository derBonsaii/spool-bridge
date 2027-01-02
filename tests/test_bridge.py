import asyncio
import json

import pytest
from aiohttp import ClientSession, web

from bridge.bambu import AmsState, BambuPrinter
from bridge.config import Config, PrinterCfg
from bridge.detector import SlotDetector
from bridge.filament import base_material, tray_setting
from bridge.service import Bridge
from bridge.spoolman import Spoolman, normalize_uid
from bridge.web import make_app


# ---------------------------------------------------------------- Detector
def test_scan_then_insert():
    d = SlotDetector(window=60)
    d.update_occupancy({(0, 0)}, now=0)
    assert d.scan(7, now=1) is None
    assert d.armed_spool == 7
    assigned, removed = d.update_occupancy({(0, 0), (0, 2)}, now=5)
    assert assigned == [((0, 2), 7)] and removed == []
    assert d.armed_spool is None


def test_insert_then_scan():
    d = SlotDetector(window=60)
    d.update_occupancy(set(), now=0)
    assert d.update_occupancy({(0, 3)}, now=1) == ([], [])
    assert d.scan(9, now=10) == ((0, 3), 9)


def test_window_expires():
    d = SlotDetector(window=30)
    d.update_occupancy(set(), now=0)
    d.scan(1, now=0)
    assert d.update_occupancy({(0, 1)}, now=31) == ([], [])


def test_first_report_is_baseline_only():
    d = SlotDetector()
    d.scan(1, now=0)
    assert d.update_occupancy({(0, 0), (0, 1)}, now=1) == ([], [])


def test_two_recent_inserts_are_ambiguous():
    d = SlotDetector()
    d.update_occupancy(set(), now=0)
    d.update_occupancy({(0, 0), (0, 1)}, now=1)
    assert d.scan(4, now=2) is None  # nicht raten, auf nächsten Insert warten
    assert d.update_occupancy({(0, 0), (0, 1), (0, 2)}, now=3)[0] == [((0, 2), 4)]


def test_removed():
    d = SlotDetector()
    d.update_occupancy({(0, 0), (1, 1)}, now=0)
    assert d.update_occupancy({(0, 0)}, now=1) == ([], [(1, 1)])


# ---------------------------------------------------------------- AMS-State
def test_ams_state_exist_bits_and_incremental():
    s = AmsState()
    s.merge({"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "PLA"}, {"id": "1"},
                                          {"id": "2"}, {"id": "3"}]}],
             "tray_exist_bits": "1"})
    assert s.occupied() == {(0, 0)}
    s.merge({"tray_exist_bits": "5"})  # Slot 3 (Index 2) belegt, ohne Tray-Daten
    assert s.occupied() == {(0, 0), (0, 2)}
    s.merge({"ams": [{"id": "1", "tray": [{"id": str(i)} for i in range(4)]}], "tray_exist_bits": "25"})
    assert s.occupied() == {(0, 0), (0, 2), (1, 1)}


# ---------------------------------------------------------------- Filament
def test_tray_setting_defaults_and_override():
    spool = {"id": 1, "filament": {"material": "PETG-CF", "color_hex": "#ff8800",
                                   "settings_extruder_temp": 250}}
    t = tray_setting(spool)
    assert (t.tray_type, t.tray_info_idx, t.tray_color) == ("PETG", "GFG99", "FF8800FF")
    assert (t.nozzle_temp_min, t.nozzle_temp_max) == (230, 260)

    spool["filament"]["extra"] = {"bambu_idx": json.dumps("GFG98")}
    assert tray_setting(spool).tray_info_idx == "GFG98"
    assert base_material("ASA+") == "ASA"
    assert base_material("PLA Matte") == "PLA"
    assert normalize_uid("04-a1:b2 C3") == "04A1B2C3"


# ---------------------------------------------------------------- End-to-End
class FakeSpoolman:
    """Minimaler Ersatz für die Spoolman-REST-API."""

    def __init__(self):
        self.spools = {
            1: {"id": 1, "location": "Lager", "extra": {"nfc_id": json.dumps("04A1B2C3")},
                "filament": {"material": "PLA", "color_hex": "FF0000", "name": "Rot",
                             "vendor": {"name": "Polytera"}}},
            2: {"id": 2, "location": "X2D AMS A3", "extra": {},
                "filament": {"material": "PETG", "color_hex": "000000", "name": "Schwarz"}},
        }
        self.fields = {"spool": [], "filament": []}
        self.vendors = []
        self.filaments = []

    def app(self):
        a = web.Application()

        async def get_fields(r):
            return web.json_response(self.fields[r.match_info["e"]])

        async def add_field(r):
            body = await r.json()
            self.fields[r.match_info["e"]].append({"key": r.match_info["k"], **body})
            return web.json_response({})

        async def list_spools(r):
            return web.json_response(list(self.spools.values()))

        async def get_spool(r):
            return web.json_response(self.spools[int(r.match_info["id"])])

        async def patch_spool(r):
            s = self.spools[int(r.match_info["id"])]
            s.update(await r.json())
            return web.json_response(s)

        async def list_vendors(r):
            return web.json_response(self.vendors)

        async def add_vendor(r):
            v = {"id": len(self.vendors) + 1, **(await r.json())}
            self.vendors.append(v)
            return web.json_response(v)

        async def list_filaments(r):
            return web.json_response(self.filaments)

        async def add_filament(r):
            body = await r.json()
            vendor = next(v for v in self.vendors if v["id"] == body.pop("vendor_id"))
            f = {"id": len(self.filaments) + 1, "vendor": vendor, **body}
            self.filaments.append(f)
            return web.json_response(f)

        async def add_spool(r):
            body = await r.json()
            fid = body.pop("filament_id")
            fil = next(f for f in self.filaments if f["id"] == fid)
            sid = max(self.spools) + 1
            self.spools[sid] = {"id": sid, "filament": fil, **body}
            return web.json_response(self.spools[sid])

        async def patch_filament(r):
            f = next(f for f in self.filaments if f["id"] == int(r.match_info["id"]))
            f.update(await r.json())
            return web.json_response(f)

        a.router.add_patch("/api/v1/filament/{id}", patch_filament)
        a.router.add_get("/api/v1/vendor", list_vendors)
        a.router.add_post("/api/v1/vendor", add_vendor)
        a.router.add_get("/api/v1/filament", list_filaments)
        a.router.add_post("/api/v1/filament", add_filament)
        a.router.add_post("/api/v1/spool", add_spool)
        a.router.add_get("/api/v1/field/{e}", get_fields)
        a.router.add_post("/api/v1/field/{e}/{k}", add_field)
        a.router.add_get("/api/v1/spool", list_spools)
        a.router.add_get("/api/v1/spool/{id}", get_spool)
        a.router.add_patch("/api/v1/spool/{id}", patch_spool)
        return a


class FakePrinter(BambuPrinter):
    def __init__(self, name, on_update, loop):
        super().__init__(name, "127.0.0.1", "SERIAL", "code", on_update, loop)
        self.sent = []
        self.connected = True
        self.fake_profiles = []

    def start(self):
        pass

    def _publish(self, payload):
        self.sent.append(payload)
        cmd = payload.get("print", {})
        if cmd.get("command") == "extrusion_cali_get":
            self.loop.call_soon(self._on_message, None, None, type("M", (), {"payload": json.dumps(
                {"print": {"command": "extrusion_cali_get", "filaments": self.fake_profiles}})})())
        if cmd.get("command") == "extrusion_cali_sel":
            prof = next((p for p in self.fake_profiles if p["cali_idx"] == cmd["cali_idx"]), None)
            self.report({"ams": [{"id": str(cmd["ams_id"]), "tray": [
                {"id": str(cmd["tray_id"]), "cali_idx": cmd["cali_idx"],
                 "k": float(prof["k_value"]) if prof else 0.02}]}]})
        if cmd.get("command") == "ams_filament_setting":
            # Drucker bestätigt die Einstellung im nächsten Report
            self.report({"ams": [{"id": str(cmd["ams_id"]), "tray": [
                {"id": str(cmd["tray_id"]), "tray_type": cmd["tray_type"],
                 "tray_info_idx": cmd["tray_info_idx"]}]}]})

    def report(self, ams):
        if self.state.merge(ams):
            self.on_update(self)


@pytest.fixture
async def env(aiohttp_server):
    fake = FakeSpoolman()
    server = await aiohttp_server(fake.app())
    cfg = Config(
        spoolman_url=str(server.make_url("")),
        printers={"x2d": PrinterCfg(name="x2d", type="bambu", location="X2D")},
        readers={"x2d": "x2d"},
        window_seconds=60,
    )
    clock = {"t": 0.0}
    async with ClientSession() as session:
        sm = Spoolman(cfg.spoolman_url, session)
        await sm.ensure_fields()
        bridge = Bridge(cfg, sm, clock=lambda: clock["t"])
        printer = FakePrinter("x2d", bridge.on_bambu_update, asyncio.get_running_loop())
        bridge.add_bambu(printer)
        yield fake, bridge, printer, clock


async def _settle(bridge):
    for _ in range(50):
        if not bridge._tasks:
            return
        await asyncio.sleep(0.05)


async def test_end_to_end_scan_insert(env):
    fake, bridge, printer, clock = env
    assert {f["key"] for f in fake.fields["spool"]} == {"nfc_id", "bambu_uuid", "home_location"}

    empty = [{"id": str(i)} for i in range(4)]
    printer.report({"ams": [{"id": "0", "tray": empty}], "tray_exist_bits": "0"})

    res = await bridge.handle_scan("x2d", "04:a1:b2:c3")
    assert res["result"] == "armed"

    clock["t"] = 5
    printer.report({"tray_exist_bits": "4"})  # Slot A3 (Index 2) belegt
    await _settle(bridge)

    cmd = printer.sent[-1]["print"]
    assert (cmd["ams_id"], cmd["tray_id"], cmd["tray_info_idx"]) == (0, 2, "GFL99")
    assert fake.spools[1]["location"] == "X2D AMS A3"
    assert fake.spools[2]["location"] == "Lager"  # vorherige Spule in dem Slot ausgebucht
    assert bridge.events[0]["level"] == "ok"

    # Spule entnehmen -> zurück ins Lager
    clock["t"] = 10
    printer.report({"tray_exist_bits": "0"})
    await _settle(bridge)
    assert fake.spools[1]["location"] == "Lager"


async def test_unknown_tag_and_link(env):
    fake, bridge, printer, clock = env
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    res = await bridge.handle_scan("x2d", "DEADBEEF")
    assert res["result"] == "unknown" and bridge.unknown["uid"] == "DEADBEEF"

    res = await bridge.link_tag("DEADBEEF", 2)
    assert res["result"] == "armed"
    assert json.loads(fake.spools[2]["extra"]["nfc_id"]) == "DEADBEEF"
    assert bridge.unknown is None


BAMBU_TRAY = {"id": "1", "tray_type": "PLA", "tray_sub_brands": "PLA Basic",
              "tray_color": "0086D6FF", "tray_info_idx": "GFA00", "tray_weight": "1000",
              "tray_diameter": "1.75", "nozzle_temp_min": "190", "nozzle_temp_max": "230",
              "tray_uuid": "A1B2C3D4E5F60718293A4B5C6D7E8F90", "remain": 80}


async def test_bambu_rfid_spool_created_and_synced(env):
    fake, bridge, printer, clock = env
    trays = [{"id": str(i)} for i in range(4)]
    printer.report({"ams": [{"id": "0", "tray": trays}], "tray_exist_bits": "0"})

    printer.report({"ams": [{"id": "0", "tray": [BAMBU_TRAY]}], "tray_exist_bits": "2"})
    await _settle(bridge)
    new = [s for s in fake.spools.values() if s["id"] > 2]
    assert len(new) == 1
    sp = new[0]
    assert sp["location"] == "X2D AMS A2" and sp["remaining_weight"] == 800
    assert sp["filament"]["vendor"]["name"] == "Bambu Lab"
    assert sp["filament"]["color_hex"] == "0086D6"

    # Restmenge sinkt -> Spoolman wird nachgeführt
    printer.report({"ams": [{"id": "0", "tray": [{**BAMBU_TRAY, "remain": 65}]}]})
    await _settle(bridge)
    assert fake.spools[sp["id"]]["remaining_weight"] == 650

    # rausnehmen und wieder einstecken -> keine zweite Spule, kein zweites Filament
    printer.report({"ams": [{"id": "0", "tray": [{"id": "1"}]}], "tray_exist_bits": "0"})
    await _settle(bridge)
    printer.report({"ams": [{"id": "0", "tray": [{**BAMBU_TRAY, "id": "3", "remain": 65}]}],
                    "tray_exist_bits": "8"})
    await _settle(bridge)
    assert len([s for s in fake.spools.values() if s["id"] > 2]) == 1
    assert len(fake.filaments) == 1
    assert fake.spools[sp["id"]]["location"] == "X2D AMS A4"


async def test_scan_never_lands_on_bambu_slot(env):
    fake, bridge, printer, clock = env
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    printer.report({"ams": [{"id": "0", "tray": [BAMBU_TRAY]}], "tray_exist_bits": "2"})
    await _settle(bridge)
    res = await bridge.handle_scan("x2d", "04A1B2C3")
    assert res["result"] == "armed"  # nicht dem Bambu-Slot zugeordnet


async def test_scale_sets_remaining_weight(env):
    fake, bridge, printer, clock = env
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    # Leergewicht beim Filament hinterlegt
    fake.spools[1]["filament"]["spool_weight"] = 180
    res = await bridge.handle_scan("x2d", "04A1B2C3", weight=845.4)
    assert res["result"] == "armed"
    assert fake.spools[1]["remaining_weight"] == 665.4

    # Leergewicht direkt an der Spule hat Vorrang
    fake.spools[1]["spool_weight"] = 200
    await bridge.handle_scan("x2d", "04A1B2C3", weight=845.4)
    assert fake.spools[1]["remaining_weight"] == 645.4


async def test_scale_without_empty_weight_warns(env):
    fake, bridge, printer, clock = env
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    await bridge.handle_scan("x2d", "04A1B2C3", weight=900)
    assert "remaining_weight" not in fake.spools[1]
    assert any("Leergewicht" in e["text"] for e in bridge.events)


async def test_scale_only_reader(env):
    fake, bridge, printer, clock = env
    bridge.cfg.readers["waage"] = None
    fake.spools[1]["spool_weight"] = 200
    res = await bridge.handle_scan("waage", "04A1B2C3", weight=700)
    assert res["result"] == "weighed"
    assert fake.spools[1]["remaining_weight"] == 500
    assert bridge.detectors["x2d"].armed_spool is None


async def test_web_scan_weight_parsing(env, aiohttp_client):
    from bridge.web import make_app
    fake, bridge, printer, clock = env
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    fake.spools[1]["spool_weight"] = 200
    client = await aiohttp_client(make_app(bridge))
    r = await client.post("/api/scan", json={"reader": "x2d", "uid": "04-A1-B2-C3", "weight": ""})
    assert r.status == 200 and "remaining_weight" not in fake.spools[1]
    r = await client.post("/api/scan", json={"reader": "x2d", "uid": "04-A1-B2-C3", "weight": "1200.0"})
    assert r.status == 200 and fake.spools[1]["remaining_weight"] == 1000


def test_uid_matches_padding():
    from bridge.spoolman import uid_matches, spool_tags
    assert uid_matches("4D3E2A1B00000000", "4D-3E-2A-1B")
    assert not uid_matches("4D3E2A1B00000001", "4D3E2A1B")
    assert not uid_matches("", "4D3E2A1B")
    assert spool_tags({"extra": {"nfc_id": json.dumps("aa11, BB22")}}) == ["AA11", "BB22"]


async def test_bambu_tag_uid_learned_from_ams(env):
    fake, bridge, printer, clock = env
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    tray = {**BAMBU_TRAY, "tag_uid": "4D3E2A1B00000000"}
    printer.report({"ams": [{"id": "0", "tray": [tray]}], "tray_exist_bits": "2"})
    await _settle(bridge)
    sp = next(s for s in fake.spools.values() if s["id"] > 2)
    assert json.loads(sp["extra"]["nfc_id"]) == "4D3E2A1B00000000"

    # Leser liest dieselbe Seite -> Spule erkannt, kein "unbekannter Tag"
    found = await bridge.spoolman.find_by_uid("4D-3E-2A-1B")
    assert found["id"] == sp["id"]

    # zweite Seite der Spule manuell verknüpfen -> beide Tags hängen an der Spule
    await bridge.spoolman.link_uid(sp["id"], "77665544")
    assert json.loads(fake.spools[sp["id"]]["extra"]["nfc_id"]) == "4D3E2A1B00000000,77665544"


async def test_link_moves_tag_between_spools(env):
    fake, bridge, printer, clock = env
    await bridge.spoolman.link_uid(2, "04A1B2C3")  # war an Spule 1
    assert json.loads(fake.spools[1]["extra"]["nfc_id"]) == ""
    assert json.loads(fake.spools[2]["extra"]["nfc_id"]) == "04A1B2C3"


async def test_scan_response_has_display_fields(env):
    fake, bridge, printer, clock = env
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    fake.spools[1]["spool_weight"] = 200
    res = await bridge.handle_scan("x2d", "04A1B2C3", weight=845)
    assert (res["vendor"], res["material"], res["name"], res["remaining"]) == \
        ("Polytera", "PLA", "Rot", "645")


def test_product_line():
    from bridge.filament import product_line
    assert product_line("PLA Matte", "PLA") == "Matte"
    assert product_line("PLA Basic", "PLA") == "Basic"
    assert product_line("Support for PLA", "PLA-S") == "Support for PLA"
    assert product_line("PLA", "PLA") == "PLA"


def test_labels_without_id_and_vendor():
    from bridge.spoolman import spool_choice_label, spool_label
    sp = {"id": 16, "remaining_weight": 645.2, "location": "Lager",
          "filament": {"material": "PLA", "name": "Matte Dark Brown", "vendor": {"name": "Bambu Lab"}}}
    assert spool_label(sp) == "PLA Matte Dark Brown"
    assert spool_choice_label(sp) == "PLA Matte Dark Brown (Bambu Lab, 645 g, Lager)"
    sp["filament"]["name"] = "PLA Matte"
    assert spool_label(sp) == "PLA Matte"


async def test_spool_returns_to_home_location(env):
    fake, bridge, printer, clock = env
    fake.spools[1]["location"] = "PLA"
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    await bridge.handle_scan("x2d", "04A1B2C3")
    clock["t"] = 3
    printer.report({"tray_exist_bits": "1"})
    await _settle(bridge)
    assert fake.spools[1]["location"] == "X2D AMS A1"
    assert json.loads(fake.spools[1]["extra"]["home_location"]) == "PLA"

    # umstecken in anderen Slot ändert den Stammplatz nicht
    clock["t"] = 10
    printer.report({"tray_exist_bits": "0"})
    await _settle(bridge)
    assert fake.spools[1]["location"] == "PLA"  # zurück an den Stammplatz, nicht "Lager"


async def test_bambu_spool_uses_spoolmandb_filament(env):
    fake, bridge, printer, clock = env
    # wie aus der SpoolmanDB importiert: keine Bambu-ID, leicht anderer Farbcode
    fake.vendors.append({"id": 1, "name": "Bambu Lab", "empty_spool_weight": 250})
    fake.filaments += [
        {"id": 1, "name": "Basic Blue", "material": "PLA", "color_hex": "0A2CA5",
         "vendor": fake.vendors[0], "extra": {}},
        {"id": 2, "name": "Matte Marine Blue", "material": "PLA", "color_hex": "0B8BD9",
         "vendor": fake.vendors[0], "extra": {}},
        {"id": 3, "name": "Matte Marine Blue", "material": "PETG", "color_hex": "0086D6",
         "vendor": fake.vendors[0], "extra": {}},
    ]
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    tray = {**BAMBU_TRAY, "tray_sub_brands": "PLA Matte", "tray_info_idx": "GFA01"}
    printer.report({"ams": [{"id": "0", "tray": [tray]}], "tray_exist_bits": "2"})
    await _settle(bridge)
    assert len(fake.filaments) == 3  # kein Duplikat angelegt
    sp = next(s for s in fake.spools.values() if s["id"] > 2)
    assert sp["filament"]["id"] == 2
    assert json.loads(fake.filaments[1]["extra"]["bambu_idx"]) == "GFA01"


async def test_link_creates_spool_from_filament(env):
    fake, bridge, printer, clock = env
    fake.vendors.append({"id": 1, "name": "SUNLU"})
    fake.filaments.append({"id": 1, "name": "Matte Black", "material": "PLA",
                           "color_hex": "000000", "vendor": fake.vendors[0], "spool_weight": 135})
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    await bridge.handle_scan("x2d", "AABBCCDD", weight=1100)
    st = await bridge.state()
    assert st["filaments"][0]["label"] == "PLA Matte Black (SUNLU)"
    res = await bridge.link_tag("AABBCCDD", filament_id=1)
    assert res["result"] == "armed"
    sp = next(s for s in fake.spools.values() if s["id"] > 2)
    assert json.loads(sp["extra"]["nfc_id"]) == "AABBCCDD"
    assert sp["remaining_weight"] == 965  # Gewicht vom Scan übernommen


async def test_bambuddy_mode_only_learns_tag(env):
    fake, bridge, printer, clock = env
    pc = bridge.cfg.printers["x2d"]
    pc.bambu_rfid = "bambuddy"
    pc.slot_location = "{printer} - AMS {unit} Slot {slot}"
    # von Bambuddy angelegte Spule: UUID im Feld 'tag', Ort im Bambuddy-Format
    fake.spools[2].update({"location": "X2D - AMS A Slot 2",
                           "extra": {"tag": json.dumps(BAMBU_TRAY["tray_uuid"])}})
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    tray = {**BAMBU_TRAY, "tag_uid": "4D3E2A1B00000000"}
    printer.report({"ams": [{"id": "0", "tray": [tray]}], "tray_exist_bits": "2"})
    await _settle(bridge)
    assert len(fake.spools) == 2                       # nichts neu angelegt
    assert "remaining_weight" not in fake.spools[2]    # Restmenge macht Bambuddy
    assert fake.spools[2]["location"] == "X2D - AMS A Slot 2"
    assert json.loads(fake.spools[2]["extra"]["nfc_id"]) == "4D3E2A1B00000000"

    # Statusseite findet die Spule über das Bambuddy-Ortsformat
    st = await bridge.state()
    slot = next(s for s in st["printers"][0]["slots"] if s["slot"] == 1)
    assert slot["spool"] == "PETG Schwarz"

    # Entnehmen: Bambu-Spule wird nicht verschoben (macht Bambuddy)
    printer.report({"ams": [{"id": "0", "tray": [{"id": "1"}]}], "tray_exist_bits": "0"})
    await _settle(bridge)
    assert fake.spools[2]["location"] == "X2D - AMS A Slot 2"


async def test_live_weight_updates_spoolman_when_stable(env):
    fake, bridge, printer, clock = env
    fake.spools[1]["spool_weight"] = 200
    # Spule liegt auf, Gewicht pendelt sich ein
    for w in (400, 900, 1155, 1157, 1156):
        res = await bridge.handle_weight("x2d", "04A1B2C3", w)
        assert res == {"cmd": ""}
    assert fake.spools[1]["remaining_weight"] == pytest.approx(956, abs=1)

    # gleiches Gewicht -> kein erneuter Eintrag; deutliche Änderung -> neuer Eintrag
    fake.spools[1]["remaining_weight"] = 111
    for w in (1157, 1156, 1157):
        await bridge.handle_weight("x2d", "04A1B2C3", w)
    assert fake.spools[1]["remaining_weight"] == 111
    for w in (1100, 1100, 1100):
        await bridge.handle_weight("x2d", "04A1B2C3", w)
    assert fake.spools[1]["remaining_weight"] == 900

    # abheben und wieder auflegen -> wird neu gewogen, auch bei gleichem Gewicht
    fake.spools[1]["remaining_weight"] = 5
    await bridge.handle_weight("x2d", "", 0)
    for w in (1100, 1100, 1100):
        await bridge.handle_weight("x2d", "04A1B2C3", w)
    assert fake.spools[1]["remaining_weight"] == 900

    st = await bridge.state()
    sc = st["scales"][0]
    assert sc["online"] and sc["weight"] == 1100 and sc["spool"]["label"] == "PLA Rot"
    assert sc["spool"]["empty"] == 200


async def test_scale_commands_are_delivered_once(env):
    fake, bridge, printer, clock = env
    bridge.scale_command("x2d", "tare")
    assert (await bridge.handle_weight("x2d", "", None)) == {"cmd": "tare"}
    assert (await bridge.handle_weight("x2d", "", None)) == {"cmd": ""}
    bridge.scale_command("x2d", "calibrate", 1250)
    assert (await bridge.handle_weight("x2d", "", 12.0)) == {"cmd": "cal:1250.0"}
    with pytest.raises(ValueError):
        bridge.scale_command("x2d", "calibrate", 0)


async def test_weight_api_endpoints(env, aiohttp_client):
    from bridge.web import make_app
    fake, bridge, printer, clock = env
    client = await aiohttp_client(make_app(bridge))
    r = await client.post("/api/scale", json={"reader": "x2d", "cmd": "tare"})
    assert r.status == 200
    r = await client.post("/api/weight", json={"reader": "x2d", "uid": "", "weight": ""})
    assert (await r.json()) == {"cmd": "tare"}
    r = await client.post("/api/scale", json={"reader": "x2d", "cmd": "kaputt"})
    assert r.status == 400
    r = await client.get("/api/state")
    data = await r.json()
    assert "scales" in data and "inventory" in data and data["version"]


async def test_bambu_rfid_adopts_spool_created_via_scale(env):
    """Über die Waage angelegte Bambu-Spule wird beim Einstecken übernommen, nicht verdoppelt."""
    fake, bridge, printer, clock = env
    fake.vendors.append({"id": 1, "name": "Bambu Lab"})
    fake.filaments.append({"id": 1, "name": "Matte Charcoal", "material": "PLA",
                           "color_hex": "0086D6", "vendor": fake.vendors[0], "extra": {}})
    fake.spools[3] = {"id": 3, "location": "PLA", "remaining_weight": 730,
                      "extra": {"nfc_id": json.dumps("62F57077")}, "filament": fake.filaments[0]}
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    # gescannt (andere Seite als die, die das AMS liest) und eingesteckt
    await bridge.handle_scan("x2d", "62F57077")
    clock["t"] = 3
    printer.report({"tray_exist_bits": "1"})
    await _settle(bridge)
    tray = {**BAMBU_TRAY, "id": "0", "tag_uid": "AABBCCDD00000000"}
    printer.report({"ams": [{"id": "0", "tray": [tray]}]})
    await _settle(bridge)

    assert len(fake.spools) == 3  # keine neue Spule
    sp = fake.spools[3]
    assert json.loads(sp["extra"]["bambu_uuid"]) == BAMBU_TRAY["tray_uuid"]
    assert sp["remaining_weight"] == 730  # Waagen-Wert bleibt
    assert sp["location"] == "X2D AMS A1"
    assert "AABBCCDD00000000" in json.loads(sp["extra"]["nfc_id"])


async def test_bambu_rfid_adopts_unique_match_after_restart(env):
    fake, bridge, printer, clock = env
    fake.vendors.append({"id": 1, "name": "Bambu Lab"})
    fake.filaments.append({"id": 1, "name": "Matte Charcoal", "material": "PLA",
                           "color_hex": "0A88D0", "vendor": fake.vendors[0], "extra": {}})
    fake.spools[3] = {"id": 3, "location": "PLA", "extra": {}, "filament": fake.filaments[0]}
    printer.report({"ams": [{"id": "0", "tray": [{**BAMBU_TRAY, "id": "0"}]}], "tray_exist_bits": "1"})
    await _settle(bridge)
    assert len(fake.spools) == 3
    assert json.loads(fake.spools[3]["extra"]["bambu_uuid"]) == BAMBU_TRAY["tray_uuid"]


def test_update_version_compare():
    from bridge.updates import is_newer, parse_version
    assert parse_version('__version__ = "0.6.2"\n') == "0.6.2"
    assert is_newer("0.6.10", "0.6.2") and not is_newer("0.6.1", "0.6.1")
    assert not is_newer("0.5.9", "0.6.0")


async def test_update_banner_in_state(env):
    from bridge.updates import UpdateChecker
    fake, bridge, printer, clock = env
    uc = UpdateChecker(session=None)
    uc.latest = "99.0.0"
    bridge.updates = uc
    assert (await bridge.state())["update"] == "99.0.0"
    uc.latest = "0.0.1"
    assert (await bridge.state())["update"] is None


# ---------------------------------------------------------------- K-Wert / Pressure Advance
from bridge.tuning import find_profile, line_key, resolve  # noqa: E402

BAMBU_V = {"id": 1, "name": "Bambu Lab"}


def _fil(fid, name, material="PLA", vendor=BAMBU_V, **extra):
    return {"id": fid, "name": name, "material": material, "vendor": vendor,
            "color_hex": "333333", "extra": {k: json.dumps(v) for k, v in extra.items()}}


def test_resolve_uses_same_product_line():
    a = _fil(1, "Matte Charcoal", k_x2d=0.028)
    b = _fil(2, "Matte Ivory White")
    c = _fil(3, "Basic Black", k_x2d=0.020)
    d = _fil(4, "Matte Black", vendor={"id": 2, "name": "Polytera"})
    fil = [a, b, c, d]
    assert resolve(a, fil, "k_x2d") == (0.028, None)
    assert resolve(b, fil, "k_x2d") == (0.028, a)
    assert resolve(d, fil, "k_x2d") == (None, None)  # anderer Hersteller
    assert line_key(_fil(5, "PLA Matte Grey")) == line_key(b)
    # Bambu-Filament-ID definiert die Linie, auch wenn der Name abweicht
    e = _fil(6, "Charcoal", bambu_idx="GFA01", k_x2d=0.03)
    f = _fil(7, "Ivory", bambu_idx="GFA01")
    assert resolve(f, fil + [e, f], "k_x2d") == (0.03, e)


def test_find_profile_prefers_saved_index():
    profs = [{"cali_idx": 1, "k": 0.028, "filament_id": "GFA01", "name": "a"},
             {"cali_idx": 4, "k": 0.0282, "filament_id": "GFL99", "name": "b"}]
    assert find_profile(profs, 0.028, 4, "GFA01")["cali_idx"] == 4
    assert find_profile(profs, 0.028, None, "GFA01")["cali_idx"] == 1
    assert find_profile(profs, 0.040, 1, "GFA01") is None


async def test_k_learned_on_printer_and_applied_to_other_color(env):
    fake, bridge, printer, clock = env
    fake.vendors.append(BAMBU_V)
    fa, fb = _fil(1, "Matte Charcoal"), _fil(2, "Matte Ivory White")
    fake.filaments += [fa, fb]
    fake.spools = {
        10: {"id": 10, "location": "Lager", "filament": fa, "extra": {"nfc_id": json.dumps("AA01")}},
        11: {"id": 11, "location": "Lager", "filament": fb, "extra": {"nfc_id": json.dumps("BB02")}},
    }
    printer.fake_profiles = [{"cali_idx": 3, "k_value": "0.028000", "filament_id": "GFL99",
                              "name": "Matte 0.4"}]
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})

    await bridge.handle_scan("x2d", "AA01")
    clock["t"] = 5
    printer.report({"tray_exist_bits": "1"})
    await _settle(bridge)
    assert fake.spools[10]["location"] == "X2D AMS A1"
    printer.report({"ams": [{"id": "0", "tray": [{"id": "0", "cali_idx": -1, "k": 0.02}]}]})

    # Nutzer kalibriert am Drucker und wählt das Profil für den Slot
    clock["t"] = 60
    printer.report({"ams": [{"id": "0", "tray": [{"id": "0", "cali_idx": 3, "k": 0.028}]}]})
    await _settle(bridge)
    assert json.loads(fa["extra"]["k_x2d"]) == 0.028
    assert json.loads(fa["extra"]["k_x2d_profil"]) == 3

    # andere Farbe derselben Linie einlegen -> gleiches Profil wird gewählt
    clock["t"] = 70
    await bridge.handle_scan("x2d", "BB02")
    clock["t"] = 72
    printer.report({"tray_exist_bits": "3"})
    await _settle(bridge)
    sel = [c["print"] for c in printer.sent if c.get("print", {}).get("command") == "extrusion_cali_sel"]
    assert sel and (sel[-1]["tray_id"], sel[-1]["cali_idx"]) == (1, 3)
    assert "k_x2d" not in fb["extra"]  # nicht kopiert, nur übernommen
    assert any("K 0.028" in e["text"] and "gesetzt" in e["text"] for e in bridge.events)

    st = await bridge.state()
    inv = {s["id"]: s for s in st["inventory"]}
    assert inv[11]["tuning"] == [{"label": "K x2d", "value": 0.028, "inherited": True}]


async def test_k_change_right_after_insert_is_not_learned(env):
    fake, bridge, printer, clock = env
    fake.vendors.append(BAMBU_V)
    fa = _fil(1, "Matte Charcoal")
    fake.filaments.append(fa)
    fake.spools = {10: {"id": 10, "location": "X2D AMS A1", "filament": fa, "extra": {}}}
    printer.report({"ams": [{"id": "0", "tray": [{"id": "0", "cali_idx": -1, "k": 0.02}]}],
                    "tray_exist_bits": "1"})
    clock["t"] = 3  # Drucker wählt beim Einlegen selbst ein Profil
    printer.report({"ams": [{"id": "0", "tray": [{"id": "0", "cali_idx": 5, "k": 0.031}]}]})
    await _settle(bridge)
    assert "k_x2d" not in fa["extra"]


class FakeMoonraker:
    def __init__(self):
        self.gcode, self.active, self.pa = [], None, 0.045

    def app(self):
        a = web.Application()

        async def spool_id(r):
            self.active = (await r.json())["spool_id"]
            return web.json_response({})

        async def script(r):
            self.gcode.append((await r.json())["script"])
            return web.json_response({"result": "ok"})

        async def query(r):
            return web.json_response({"result": {"status": {"extruder": {"pressure_advance": self.pa}}}})

        a.router.add_post("/server/spoolman/spool_id", spool_id)
        a.router.add_post("/printer/gcode/script", script)
        a.router.add_get("/printer/objects/query", query)
        return a


async def test_pressure_advance_learned_and_applied(aiohttp_server):
    from bridge.moonraker import Moonraker
    fake, mr_fake = FakeSpoolman(), FakeMoonraker()
    sm_srv, mr_srv = await aiohttp_server(fake.app()), await aiohttp_server(mr_fake.app())
    poly = {"id": 2, "name": "Polytera"}
    fa, fb = _fil(1, "Matte Rot", vendor=poly), _fil(2, "Matte Blau", vendor=poly)
    fake.filaments += [fa, fb]
    fake.spools = {
        10: {"id": 10, "location": "Lager", "filament": fa, "extra": {"nfc_id": json.dumps("AA01")}},
        11: {"id": 11, "location": "Lager", "filament": fb, "extra": {"nfc_id": json.dumps("BB02")}},
    }
    cfg = Config(spoolman_url=str(sm_srv.make_url("")),
                 printers={"SV08": PrinterCfg(name="SV08", type="moonraker", location="SV08",
                                              url=str(mr_srv.make_url("")))},
                 readers={"sv": "SV08"})
    async with ClientSession() as session:
        bridge = Bridge(cfg, Spoolman(cfg.spoolman_url, session))
        assert bridge.filament_fields() == {"pa_sv08": ("Pressure Advance SV08", "float")}
        bridge.add_moonraker(Moonraker("SV08", cfg.printers["SV08"].url, session))
        await bridge.handle_scan("sv", "AA01")
        assert mr_fake.active == 10 and mr_fake.gcode == []
        await bridge.learn_pa("SV08")
        assert json.loads(fa["extra"]["pa_sv08"]) == 0.045
        await bridge.handle_scan("sv", "BB02")
        assert mr_fake.active == 11
        assert mr_fake.gcode == ["SET_PRESSURE_ADVANCE ADVANCE=0.0450"]


# ---------------------------------------------------------------- SV08 mit Werkzeugwechsler (INDX)
class FakeIndx(FakeMoonraker):
    """Moonraker mit INDX: Zuordnung in save_variables, gesetzt über INDX_SET_SPOOL."""

    def __init__(self):
        super().__init__()
        self.vars = {"tool_count": 4, "active_tool": 0, "t0_spool": 6, "t1_spool": 7}
        self.ignore, self.gate = False, None
        self.print_state, self.lanes, self.lane_writes = "standby", {}, 0

    def app(self):
        a = web.Application()

        async def script(r):
            line = (await r.json())["script"]
            self.gcode.append(line)
            if self.gate:
                await self.gate.wait()
            args = dict(p.split("=") for p in line.split()[1:])
            if line.startswith("INDX_SET_SPOOL") and not self.ignore:
                self.vars[f"t{args['TOOL']}_spool"] = int(args["ID"])
            return web.json_response({"result": "ok"})

        async def query(r):
            objs = {"save_variables": {"variables": self.vars},
                    "print_stats": {"state": self.print_state},
                    "gcode_macro LOAD_FILAMENT": {"filament_presets": {"PLA": {}, "PETG": {}}}}
            return web.json_response({"result": {"status": {k: objs[k] for k in r.query if k in objs}}})

        async def db(r):
            body = await r.json()
            assert body["namespace"] == "lane_data"
            self.lanes[body["key"]] = body["value"]
            self.lane_writes += 1
            return web.json_response({"result": body})

        a.router.add_post("/server/database/item", db)
        a.router.add_post("/printer/gcode/script", script)
        a.router.add_get("/printer/objects/query", query)
        return a


@pytest.fixture
async def indx(env, aiohttp_server):
    from bridge.moonraker import Moonraker
    fake, bridge, printer, clock = env
    mr = FakeIndx()
    server = await aiohttp_server(mr.app())
    bridge.cfg.printers["sv08"] = PrinterCfg(name="sv08", type="moonraker", location="SV08")
    bridge.add_moonraker(Moonraker("sv08", str(server.make_url("")), bridge.spoolman.http))
    printer.report({"ams": [{"id": "0", "tray": [{"id": str(i)} for i in range(4)]}],
                    "tray_exist_bits": "0"})
    return fake, bridge, printer, clock, mr


async def test_tool_assign_after_weighing_stops_ams_wait(indx, aiohttp_client):
    fake, bridge, printer, clock, mr = indx
    fake.spools[1]["filament"]["spool_weight"] = 200
    assert (await bridge.handle_scan("x2d", "04A1B2C3", weight=800))["result"] == "armed"
    client = await aiohttp_client(make_app(bridge))
    await client.get("/api/state")
    await _settle(bridge)
    st = await (await client.get("/api/state")).json()
    assert st["ready"]["id"] == 1
    sv = next(p for p in st["printers"] if p["name"] == "sv08")
    assert sv["connected"] and [(t["tool"], t["spool_id"]) for t in sv["tools"]] == [
        (0, 6), (1, 7), (2, None), (3, None)]

    r = await client.post("/api/assign_tool", json={"printer": "sv08", "tool": 2, "spool_id": 1})
    assert r.status == 200 and mr.gcode == ["INDX_SET_SPOOL TOOL=2 ID=1"]
    assert fake.spools[1]["location"] == "SV08 T2"
    st = await (await client.get("/api/state")).json()
    assert st["ready"] is None

    # Danach etwas ins AMS stecken: die Rolle darf dort nicht landen
    printer.report({"tray_exist_bits": "4"})
    await _settle(bridge)
    assert fake.spools[1]["location"] == "SV08 T2"


async def test_tool_assign_moves_spool_between_tools(indx):
    fake, bridge, printer, clock, mr = indx
    await bridge.assign_tool("sv08", 2, 1)
    await bridge.assign_tool("sv08", 3, 1)
    assert (mr.vars["t2_spool"], mr.vars["t3_spool"]) == (0, 1)
    assert fake.spools[1]["location"] == "SV08 T3"
    await bridge.assign_tool("sv08", 3, 2)  # andere Rolle im selben Werkzeug
    assert fake.spools[1]["location"] == "Lager" and fake.spools[2]["location"] == "SV08 T3"


async def test_tool_assign_refused(indx, aiohttp_client):
    fake, bridge, printer, clock, mr = indx
    await bridge.handle_scan("x2d", "04A1B2C3")
    client = await aiohttp_client(make_app(bridge))

    async def post(tool):
        r = await client.post("/api/assign_tool", json={"printer": "sv08", "tool": tool, "spool_id": 1})
        return r.status, (await r.json())["message"]

    status, msg = await post(4)
    assert status == 400 and "kein Werkzeug T4" in msg
    mr.ignore = True
    status, msg = await post(2)
    assert status == 400 and "nicht übernommen" in msg
    assert fake.spools[1]["location"] == "Lager"
    assert bridge.ready and not bridge.tool_pending  # Knöpfe bleiben für einen neuen Versuch


async def test_tool_assign_waits_for_running_macro(indx, aiohttp_client):
    fake, bridge, printer, clock, mr = indx
    await bridge.handle_scan("x2d", "04A1B2C3")
    client = await aiohttp_client(make_app(bridge))
    bridge.TOOL_WAIT, mr.gate = 0.1, asyncio.Event()  # Klipper hält den Befehl zurück
    body = {"printer": "sv08", "tool": 2, "spool_id": 1}
    r = await client.post("/api/assign_tool", json=body)
    assert r.status == 200 and (await r.json())["result"] == "pending"
    st = await (await client.get("/api/state")).json()
    assert next(p for p in st["printers"] if p["name"] == "sv08")["pending"] == {"tool": 2, "spool_id": 1}
    assert (await client.post("/api/assign_tool", json=body)).status == 400  # kein zweites Mal
    printer.report({"tray_exist_bits": "4"})  # die Rolle landet inzwischen nicht im AMS

    mr.gate.set()
    await _settle(bridge)
    assert mr.vars["t2_spool"] == 1 and fake.spools[1]["location"] == "SV08 T2"
    assert not bridge.tool_pending and bridge.ready is None


async def test_ready_spool_expires_and_offline_printer(indx):
    fake, bridge, printer, clock, mr = indx
    await bridge.handle_scan("x2d", "04A1B2C3")
    bridge.moonraker["sv08"].url = "http://127.0.0.1:1"
    await bridge.state()
    await _settle(bridge)
    clock["t"] = bridge.READY_SECONDS + 1
    st = await bridge.state()
    assert st["ready"] is None
    assert not next(p for p in st["printers"] if p["name"] == "sv08")["connected"]


# ---------------------------------------------------------------- Wandleiste und OrcaSlicer
def _feed(client, tool, filament=True, printer="sv08"):
    return client.post("/api/feeder", json={"printer": printer, "tool": tool, "filament": filament})


async def test_feeder_assigns_weighed_spool_once(indx, aiohttp_client):
    fake, bridge, printer, clock, mr = indx
    client = await aiohttp_client(make_app(bridge))
    await bridge.handle_scan("x2d", "04A1B2C3")
    clock["t"] = bridge.READY_SECONDS - 1
    r = await _feed(client, 2)
    assert r.status == 200 and await r.json() == {"result": "assigned", "spool_id": 1}
    assert mr.gcode == ["INDX_SET_SPOOL TOOL=2 ID=1"]  # ohne feeder_load kein Lade-Dialog
    assert fake.spools[1]["location"] == "SV08 T2" and bridge.ready is None

    # Schalter prellt oder Meldung kommt doppelt: die nächste Spule landet nicht hier
    await bridge.handle_scan("x2d", "04A1B2C3")
    assert (await (await _feed(client, 2)).json())["result"] == "unchanged"
    assert bridge.ready and len(mr.gcode) == 1
    assert (await (await _feed(client, 2, False)).json())["result"] == "removed"
    assert mr.vars["t2_spool"] == 1  # Herausziehen allein löscht nichts


async def test_feeder_without_or_with_expired_spool_keeps_assignment(indx, aiohttp_client):
    fake, bridge, printer, clock, mr = indx
    client = await aiohttp_client(make_app(bridge))
    assert (await (await _feed(client, 0)).json())["result"] == "no_spool"
    await bridge.handle_scan("x2d", "04A1B2C3")
    clock["t"] = bridge.READY_SECONDS + 1
    assert (await (await _feed(client, 1)).json())["result"] == "no_spool"
    assert mr.gcode == [] and (mr.vars["t0_spool"], mr.vars["t1_spool"]) == (6, 7)


async def test_feeder_retry_after_failure_and_bad_input(indx, aiohttp_client):
    fake, bridge, printer, clock, mr = indx
    client = await aiohttp_client(make_app(bridge))
    await bridge.handle_scan("x2d", "04A1B2C3")
    mr.ignore = True
    assert (await _feed(client, 2)).status == 400
    mr.ignore = False
    assert (await (await _feed(client, 2)).json())["result"] == "assigned"
    assert (await _feed(client, 1, "ja")).status == 400
    assert (await _feed(client, 1, printer="x2d")).status == 400
    assert (await client.post("/api/feeder", json={"printer": "sv08", "tool": 1})).status == 400


async def test_feeder_offers_load_only_when_idle(indx):
    fake, bridge, printer, clock, mr = indx
    bridge.cfg.printers["sv08"].feeder_load = True

    async def feed(tool, material):
        fake.spools[1]["filament"]["material"] = material
        mr.gcode.clear()
        await bridge.handle_scan("x2d", "04A1B2C3")
        assert (await bridge.handle_feeder("sv08", tool, True))["result"] == "assigned"
        await _settle(bridge)
        return mr.gcode[-1]

    assert await feed(0, "PLA") == "INDX_LOAD TOOL=0 TYPE=PLA COLOR=other ASK=1"
    assert await feed(1, "PLA Matte") == "INDX_LOAD TOOL=1 TYPE=PLA COLOR=other ASK=1"
    assert await feed(2, "PEEK") == "INDX_LOAD TOOL=2"  # INDX fragt nach dem Material
    mr.print_state = "printing"
    assert await feed(3, "PLA") == "INDX_SET_SPOOL TOOL=3 ID=1"


async def test_feeder_view_for_display(indx, aiohttp_client):
    fake, bridge, printer, clock, mr = indx
    client = await aiohttp_client(make_app(bridge))
    fake.spools[1].update(remaining_weight=450, initial_weight=1000)
    mr.vars["t0_spool"] = 1
    r = await client.get("/api/feeder", params={"printer": "sv08", "tool": 0})
    assert await r.json() == {"tool": 0, "spool_id": 1, "vendor": "Polytera", "material": "PLA",
                              "name": "Rot", "color": "FF0000", "remaining": 450, "total": 1000}
    r = await client.get("/api/feeder", params={"printer": "sv08", "tool": 3})
    assert (await r.json())["spool_id"] is None
    assert (await client.get("/api/feeder", params={"printer": "sv08", "tool": 9})).status == 400


async def test_orca_lanes_follow_assignment(indx):
    fake, bridge, printer, clock, mr = indx
    await bridge.assign_tool("sv08", 2, 1)
    assert mr.lanes == {}  # standardmässig aus

    bridge.cfg.printers["sv08"].orca_sync = True
    assert bridge.filament_fields()["orca_sv08"] == ("Orca Filament-ID sv08", "text")
    fake.spools[1]["filament"].update(settings_extruder_temp=220, settings_bed_temp=60,
                                      extra={"orca_sv08": json.dumps("P12ab")})
    bridge._invalidate()
    await bridge.sync_lanes("sv08")
    assert mr.lanes["T2"] == {"lane": "2", "material": "PLA", "color": "#FF0000", "nozzle_temp": 220,
                              "bed_temp": 60, "spool_id": 1, "filament_id": "P12ab"}
    assert mr.lanes["T3"]["material"] == "" and mr.lane_writes == 4
    await bridge.sync_lanes("sv08")
    assert mr.lane_writes == 4  # nichts geändert, nichts geschrieben

    await bridge.assign_tool("sv08", 3, 1)  # Rolle umgesteckt
    assert mr.lanes["T2"]["material"] == "" and mr.lanes["T3"]["material"] == "PLA"
    assert "filament_id" not in mr.lanes["T2"]


def test_config_feeder_and_orca_options(tmp_path):
    from bridge.config import load
    f = tmp_path / "c.yaml"
    base = "spoolman_url: http://x\nprinters:\n  p:\n    type: {}\n    {}\n"
    f.write_text(base.format("moonraker", "orca_sync: true"))
    assert load(f).printers["p"].orca_sync and not load(f).printers["p"].feeder_load
    for typ, opt in (("bambu", "orca_sync: true"), ("moonraker", "feeder_load: ja")):
        f.write_text(base.format(typ, opt))
        with pytest.raises(ValueError):
            load(f)


# ---------------------------------------------------------------- Kalibrierstand
ALL_STEPS = ["Temperatur", "Volumenfluss", "Pressure Advance", "Flussrate", "Rückzug"]


@pytest.fixture
async def calib(env, aiohttp_server, tmp_path):
    from bridge.calibration import SeenFilaments
    fake, bridge, printer, clock = env
    hook = {"status": 200, "got": []}

    async def receive(r):
        if hook["status"] == 200:
            hook["got"].append(await r.json())
        return web.json_response({}, status=hook["status"])

    app = web.Application()
    app.router.add_post("/hook", receive)
    server = await aiohttp_server(app)
    bridge.cfg.printers["sv08"] = PrinterCfg(name="sv08", type="moonraker", location="SV08",
                                             orca_sync=True, calibration=True)
    bridge.cfg.notify_url = str(server.make_url("/hook"))
    state = tmp_path / "bekannt.json"
    bridge.seen_filaments = SeenFilaments(state)
    fake.filaments = [_fil(1, "Matte Charcoal", orca_sv08="MATTE", kalib_sv08=ALL_STEPS),
                      _fil(2, "Silk Gold", orca_sv08="SILK", kalib_sv08=["Temperatur"])]
    return fake, bridge, hook, state


async def test_calibration_notifies_once_for_new_untested_filament(calib):
    from bridge.calibration import SeenFilaments
    fake, bridge, hook, state = calib
    await bridge.check_calibration()
    assert hook["got"] == []  # Bestand beim ersten Start: nur auf der Seite
    assert [c["id"] for c in bridge.calibration_view(fake.filaments)] == [2]
    assert bridge.calibration_view(fake.filaments)[0]["missing"] == ALL_STEPS[1:]

    bridge.seen_filaments = SeenFilaments(state)  # Neustart, währenddessen kommt eines dazu
    fake.filaments.append(_fil(3, "Basic Blue", orca_sv08="BASIC"))
    await bridge.check_calibration()
    await bridge.check_calibration()
    assert [g["filament_id"] for g in hook["got"]] == [3]
    assert "sv08 offen: Temperatur, Volumenfluss" in hook["got"][0]["message"]
    assert "Basic Blue" in bridge.events[0]["text"]


async def test_calibration_is_per_sort_not_per_color(calib):
    fake, bridge, hook, _ = calib
    await bridge.check_calibration()
    fake.filaments.append(_fil(3, "Matte Red", orca_sv08="MATTE"))  # gleiche Sorte, fertig getestet
    await bridge.check_calibration()
    assert hook["got"] == []
    fake.filaments.append(_fil(4, "Matte White"))  # Kennung fehlt noch: melden, mit Hinweis
    await bridge.check_calibration()
    assert "Gleiche Sorte wie MATTE?" in hook["got"][0]["message"]


async def test_calibration_retries_when_webhook_fails(calib):
    fake, bridge, hook, _ = calib
    await bridge.check_calibration()
    fake.filaments.append(_fil(3, "Basic Blue"))
    hook["status"] = 500
    await bridge.check_calibration()
    hook["status"] = 200
    await bridge.check_calibration()
    await bridge.check_calibration()
    assert len(hook["got"]) == 1
    assert sum("Basic Blue" in e["text"] for e in bridge.events) == 1


async def test_calibration_field_and_page(calib, aiohttp_client):
    fake, bridge, hook, _ = calib
    await bridge.spoolman.ensure_fields(bridge.filament_fields())
    field = next(f for f in fake.fields["filament"] if f["key"] == "kalib_sv08")
    assert field["field_type"] == "choice" and field["multi_choice"] and field["choices"] == ALL_STEPS
    bridge.cfg.printers["sv08"].calibration = False
    assert (await bridge.state())["calibration"] == []
