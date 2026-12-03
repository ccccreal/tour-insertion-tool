"""Stop lists in other layouts (Excel) and planning from scratch."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest

from tour_insertion.cli import main
from tour_insertion.geocoding import OK, GeocodeResult
from tour_insertion.load import max_load
from tour_insertion.model import Tour
from tour_insertion.pipeline import InputError, Settings, customers, plan_new, prepare_stops
from tour_insertion.stop_import import Template, inspect, order_rows

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def template(name):
    return Template.from_json(json.loads((EXAMPLES / name / "template.json").read_text()))


def stops(name):
    return (EXAMPLES / name / "stops.xlsx").read_bytes()


class FakeGeocoder:
    """Every address gets a fixed point in Zurich (hash of the text)."""

    def geocode(self, address, country=""):
        h = hashlib.sha256(address.encode()).digest()
        lat = 47.33 + h[0] / 255 * 0.10
        lon = 8.46 + h[1] / 255 * 0.16
        return GeocodeResult(address, "CH", OK, lat, lon, address, None)

    def save(self):
        pass


def test_two_products_are_summed_and_kept():
    rows, missing = order_rows(stops("standorte"), "stops.xlsx", template("standorte"))
    assert len(rows) == 20 and not missing                  # "Total" row skipped
    b = next(r for r in rows if r["order_id"] == "B")
    assert b["_quantities"] == {"Box 50er": 2, "Box 25er": 0} and b["items"] == "2"
    assert b["address"] == "Rautistrasse 303, 8047 Zürich"  # floor not geocoded
    assert b["_info"]["floor"] == "1. Stock"


def test_address_from_three_columns_and_info():
    rows, missing = order_rows(stops("praxen"), "stops.xlsx", template("praxen"))
    assert len(rows) == 141 and not missing
    first = rows[0]
    assert first["order_id"] == "001" and first["items"] == "1"    # "Nr." is always 1
    assert first["address"] == "Rämistrasse 23, 8001 Zürich"
    assert "Öffnungszeiten" in first["_info"]
    assert first["_name"].endswith("Muster")


def test_guess_finds_the_columns():
    g = inspect(stops("standorte"), "stops.xlsx")["guess"]
    assert g["address"] == ["Adresse"] and g["id"] == "Standort"
    assert g["quantities"] == ["Box 50er", "Box 25er"]
    g = inspect(stops("praxen"), "stops.xlsx")["guess"]
    assert (g["address"], g["postcode"], g["city"]) == (["Strasse"], "PLZ", "Ort")
    assert g["quantities"] == [] and "Öffnungszeiten" in g["info"]


def test_csv_with_semicolons_and_missing_address():
    data = "Kunde;Strasse;Ort;Pakete\nA;Bahnhofstrasse 1;8001 Zürich;3\nB;;;2\nSumme;;;5\n".encode()
    t = Template.from_json({"address": ["Strasse"], "city": "Ort", "id": "Kunde",
                            "quantities": ["Pakete"]})
    rows, missing = order_rows(data, "kunden.csv", t)
    assert [r["order_id"] for r in rows] == ["A"] and rows[0]["address"] == "Bahnhofstrasse 1, 8001 Zürich"
    assert [r["order_id"] for r in missing] == ["B"]


def test_bad_template_and_columns():
    with pytest.raises(ValueError):
        Template.from_json({"address": []})
    with pytest.raises(ValueError, match="not found"):
        order_rows(stops("standorte"), "stops.xlsx", Template.from_json({"address": ["Nope"]}))


def plan_settings(**kw):
    vehicles = {"Lastenvelo": {"capacity": 10, "speed_kmh": 15, "count": 3},
                "Auto": {"capacity": 40, "speed_kmh": 20, "count": 2}}
    return Settings(depot="47.3779, 8.5403", day_start=480, day_end=660,
                    vehicles=vehicles, **kw)


def test_plan_from_scratch_respects_capacity_and_return_time():
    rows, missing = order_rows(stops("standorte"), "stops.xlsx", template("standorte"))
    result = plan_new(rows, plan_settings(), FakeGeocoder(), missing)
    placed = sum(len(s.tour) - 2 for s in result.schedules)
    assert placed + len(result.unplaced) == 20
    for s in result.schedules:
        assert s.tour.capacity is None or max_load(s.tour.stops) <= s.tour.capacity
        assert s.times[-1].arrival <= 660
        assert len(s.tour) > 2                                  # unused vehicles left out
        assert s.tour.stops[0].stop_id == f"{s.tour.tour_id} start"
    ids = sorted(s.tour.tour_id for s in result.schedules)
    for vehicle in ("Lastenvelo", "Auto"):           # numbered without gaps
        numbers = [int(i.rsplit(" ", 1)[1]) for i in ids if i.startswith(vehicle)]
        assert numbers == list(range(1, len(numbers) + 1))


def test_plan_needs_depot_and_vehicles():
    with pytest.raises(InputError, match="depot"):
        plan_new([], Settings(), FakeGeocoder())
    with pytest.raises(InputError, match="vehicle"):
        plan_new([], Settings(depot="47.3, 8.5", vehicles={"Velo": {"capacity": 5}}),
                 FakeGeocoder())


def test_cli_plans_from_an_excel_file(tmp_path):
    assert main(["--stops", str(EXAMPLES / "praxen" / "stops.xlsx"),
                 "--template", str(EXAMPLES / "praxen" / "template.json"),
                 "--depot", "47.3779, 8.5403", "--fleet", "Lastenvelo=6", "Auto=2",
                 "--end", "13:00", "-o", str(tmp_path)], geocoder=FakeGeocoder()) == 0
    with open(tmp_path / "tours_new.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    header = list(rows[0])
    assert "Öffnungszeiten" in header and "name" in header
    assert {r["tour_id"].rsplit(" ", 1)[0] for r in rows} <= {"Lastenvelo", "Auto"}
    with open(tmp_path / "unplaced.csv", newline="", encoding="utf-8") as f:
        unplaced = list(csv.DictReader(f))
    new_stops = [r for r in rows if r["is_new"] == "1"]
    assert len(new_stops) + len(unplaced) == 141


def test_vehicle_priority_fills_bikes_first():
    rows, missing = order_rows(stops("standorte"), "stops.xlsx", template("standorte"))
    vehicles = {"Lastenvelo": {"capacity": 10, "speed_kmh": 15, "count": 4},
                "Auto": {"capacity": 40, "speed_kmh": 20, "count": 1}}
    plain = plan_new(rows, Settings(depot="47.3779, 8.5403", vehicles=vehicles), FakeGeocoder())
    bikes = plan_new(rows, Settings(depot="47.3779, 8.5403", vehicles=vehicles,
                                    vehicle_priority=True), FakeGeocoder())
    items = lambda r, v: sum(s.items or 0 for sc in r.schedules if sc.tour.vehicle == v
                             for s in sc.tour.stops)
    assert items(bikes, "Lastenvelo") == 40            # all 4 bikes full first
    assert items(bikes, "Lastenvelo") > items(plain, "Lastenvelo")
    placed = sum(len(customers(sc.tour)) for sc in bikes.schedules)
    assert placed + len(bikes.unplaced) == 20


def test_tours_planned_by_hand_stay_as_they_are():
    rows, missing = order_rows(stops("standorte"), "stops.xlsx", template("standorte"))
    prepared = prepare_stops(rows, plan_settings(), FakeGeocoder())
    by_id = {o.stop_id: o for o in prepared.orders}
    # by hand: an over-full bike tour in a deliberately odd order
    hand = Tour("Lastenvelo 1", tuple(by_id[i] for i in ("T", "A", "K", "B")),
                vehicle="Lastenvelo")
    result = plan_new(rows, plan_settings(), FakeGeocoder(), fixed={"Lastenvelo 1": hand})
    tours = {sc.tour.tour_id: sc for sc in result.schedules}
    kept = tours["Lastenvelo 1"].tour
    assert [s.stop_id for s in customers(kept)] == ["T", "A", "K", "B"]
    assert kept.stops[0].role == "start" and kept.stops[-1].role == "end"
    others = [s.stop_id for t, sc in tours.items() if t != "Lastenvelo 1"
              for s in customers(sc.tour)]
    assert not {"T", "A", "K", "B"} & set(others)           # not planned twice
    assert "Lastenvelo 1" in tours and sum(t.startswith("Lastenvelo") for t in tours) <= 3
    assert len(others) + 4 + len(result.unplaced) == 20


# --- empty template for users ------------------------------------------------

@pytest.mark.parametrize("lang", ["de", "fr", "en"])
def test_filled_template_is_recognised(lang):
    import io as _io

    from openpyxl import load_workbook

    from tour_insertion.stop_import import inspect, stops_template_xlsx
    wb = load_workbook(_io.BytesIO(stops_template_xlsx(lang)))
    ws = wb.worksheets[0]
    assert len(wb.worksheets) == 2                       # stops + instructions
    ws.append([1, "Praxis A", "Bahnhofstrasse 1", "8001", "Zürich", 3, "Tel. 044"])
    ws.append([2, "Praxis B", "Seestrasse 5", "8002", "Zürich", 2, ""])
    out = _io.BytesIO()
    wb.save(out)
    guess = inspect(out.getvalue(), "liste.xlsx")["guess"]
    headers = [c.value for c in ws[1]]
    assert guess["address"] == [headers[2]] and guess["postcode"] == headers[3]
    assert guess["city"] == headers[4] and guess["id"] == headers[0]
    assert guess["name_columns"] == [headers[1]] and guess["quantities"] == [headers[5]]
    assert guess["info"] == [headers[6]]


def test_filled_csv_template_is_recognised():
    from tour_insertion.stop_import import inspect, stops_template_csv
    text = stops_template_csv("de").decode("utf-8")
    text += "1;Praxis A;Bahnhofstrasse 1;8001;Zürich;3;Tel. 044\r\n2;Praxis B;Seestrasse 5;8002;Zürich;2;\r\n"
    guess = inspect(text.encode("utf-8"), "liste.csv")["guess"]
    assert guess["address"] == ["Strasse"] and guess["postcode"] == "PLZ"
    assert guess["city"] == "Ort" and guess["quantities"] == ["Menge"]


def test_stray_cells_far_to_the_right_are_left_out():
    """One row with a value copied across thousands of columns (seen in a
    real list): the stop must not carry thousands of info fields."""
    import io

    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Nr.", "Praxis_Klinik", "Strasse", "PLZ", "Ort", "Öffnungszeiten"])
    ws.append([1, "Praxis A", "Hohlstrasse 560", 8048, "Zürich", "Mo-Fr 8-12"])
    ws.append([2, "Praxis B", "Bahnhofstrasse 16", 8603, "Schwerzenbach", "Mo 9-11",
               "Notiz ohne Überschrift"])
    for col in range(12, 3000):
        ws.cell(row=2, column=col, value="Praxis A")
    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()

    sheet = inspect(data, "stops.xlsx")["sheets"][0]
    unnamed = [h for h in sheet["headers"] if h.startswith("column ")]
    assert len(unnamed) == 5 and sheet["skipped"] > 0
    assert len(sheet["headers"]) <= 6 + 5
    tpl = Template.from_json(sheet["guess"])
    rows, _ = order_rows(data, "stops.xlsx", tpl)
    assert all(len(r["_info"]) <= 7 for r in rows)
    assert any("Notiz ohne Überschrift" in r["_info"].values() for r in rows)


def test_pdf_and_excel_survive_a_stop_with_huge_info():
    """A stop with thousands of long info values must not break the driver
    sheet (a table row higher than a page) nor blow up the Excel file."""
    import io

    import openpyxl

    from tour_insertion.export import tours_pdf, tours_xlsx
    from tour_insertion.model import Stop, Tour
    from tour_insertion.schedule import forward_pass
    from tour_insertion.traveltime import CrowFlyModel

    info = tuple((f"column {i}", "Arztpraxis am Bahnhof Altstetten " * 3) for i in range(3000))
    info += (("Notiz", "x" * 5000),)
    stops = (Stop("D", 47.38, 8.54, role="start"),
             Stop("1", 47.39, 8.50, address="Hohlstrasse 560, 8048 Zürich", name="Praxis",
                  items=1, info=info),
             Stop("E", 47.38, 8.54, role="end"))
    schedule = forward_pass(Tour("T1", stops, start=480), CrowFlyModel(1.35, 250))
    assert tours_pdf([schedule], "de")[:4] == b"%PDF"
    wb = openpyxl.load_workbook(io.BytesIO(tours_xlsx([schedule], [], "de")))
    assert wb.worksheets[0].max_column < 60


def test_invisible_characters_are_removed():
    """A zero-width space copied from a web page made an address unfindable."""
    from tour_insertion.stop_import import cell_text
    assert cell_text("​Prime Center 1, 8.Stock") == "Prime Center 1, 8.Stock"
    assert cell_text("Bahnhof strasse 1﻿") == "Bahnhof strasse 1"


def test_long_opening_hours_stay_whole_in_the_pdf():
    from tour_insertion.export import _notes
    from tour_insertion.model import Stop
    hours = "Montag  8.15 - 12 und 13.30 - 18 Uhr\\n" * 7          # ~250 characters
    stop = Stop("1", 47.4, 8.5, name="", info=(("Öffnungszeiten", hours),))
    assert _notes(stop) == [("Öffnungszeiten", hours.strip())]


def test_csv_has_one_line_per_stop():
    """Opening hours on several lines in Excel: in the CSV on one line."""
    import csv as csvmod
    import io

    from tour_insertion.csv_io import one_line, schedules_to_csv
    from tour_insertion.model import Stop, Tour
    from tour_insertion.schedule import forward_pass
    from tour_insertion.traveltime import CrowFlyModel

    hours = "Montag  08.00 - 12.00\nDienstag:\t09:00–17:00\n\nFreitag  8 - 12"
    assert one_line(hours) == "Montag 08.00 - 12.00 | Dienstag: 09:00–17:00 | Freitag 8 - 12"
    stops = (Stop("D", 47.38, 8.54, role="start"),
             Stop("1", 47.39, 8.50, address="Hohlstrasse 560, 8048 Zürich", items=1,
                  info=(("Öffnungszeiten", hours),)),
             Stop("E", 47.38, 8.54, role="end"))
    text = schedules_to_csv([forward_pass(Tour("T1", stops, start=480), CrowFlyModel(1.35, 250))])
    assert len(text.strip().split("\n")) == 4                     # header + 3 stops
    row = list(csvmod.DictReader(io.StringIO(text)))[1]
    assert row["Öffnungszeiten"] == one_line(hours)
