"""Stop lists in any layout (Excel or CSV) -> rows the planner understands.

Customers send their stops in their own format: one file has the address in
one column, another has street, postcode and city in three; quantities may
be split by product ("Box 50er", "Box 25er"). A *template* says which column
means what:

    address     column(s) with street and house number (joined with ", "),
                or the full address
    postcode    column with the postal code (optional)
    city        column with the city (optional)
    id          column with a unique id (optional; else 001, 002, ...)
    name_columns  column(s) shown as the stop's name (optional, joined)
    quantities  column(s) with numbers per product; their sum is the stop's
                items. Empty list: every stop has `default_items`.
    info        columns passed on unchanged to the export (contact, opening
                hours, ...), not used for planning
    labels      readable names for info columns in the export, e.g.
                {"Praxis_Klinik": "Praxis/Klinik"} (optional)
    country     "CH", "FR" or "" (guess from the postal code)
    kind        "drop" or "pickup" for all stops of the file

Rows that are empty in all used columns are skipped, and so are total rows
(a used cell says "Total", "Summe", ...). A row without an address cannot be
planned: it is returned separately (reason "address_missing").
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field, fields
from datetime import date, datetime, time

from tour_insertion.load import DROP, KINDS

# parts of an address that a geocoder does not know: "1. Stock", "2. OG", "EG"
FLOOR = re.compile(r"^(\d+\.?\s*(stock|og|ug|etage|obergeschoss|untergeschoss)|eg|og|ug|"
                   r"parterre|erdgeschoss|rdc|\d+(er|e|ème)?\s*étage)$", re.IGNORECASE)
TOTAL_WORDS = {"total", "totals", "summe", "gesamt", "gesamttotal", "totaux", "somme"}
REASON_NO_ADDRESS = "address_missing"

# Guards against sheets with stray content far to the right (e.g. a cell
# copied across all 16384 Excel columns): only the first MAX_COLUMNS
# columns are read, at most MAX_UNNAMED columns without a header are kept,
# and an info value is cut after MAX_INFO_CHARS characters.
MAX_COLUMNS = 100
MAX_UNNAMED = 5
MAX_INFO_CHARS = 1000


@dataclass
class Template:
    address: list[str] = field(default_factory=list)
    postcode: str = ""
    city: str = ""
    id: str = ""
    name_columns: list[str] = field(default_factory=list)
    quantities: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    country: str = ""
    kind: str = DROP
    default_items: int = 1
    sheet: str = ""
    title: str = ""                 # label of the template, e.g. a customer

    @classmethod
    def from_json(cls, data: dict | None) -> Template:
        data = dict(data or {})
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in known}
        for key in ("address", "name_columns", "quantities", "info"):
            v = values.get(key)
            if isinstance(v, str):
                values[key] = [v] if v else []
        t = cls(**values)
        if t.kind not in KINDS:
            raise ValueError(f"kind must be 'drop' or 'pickup', got {t.kind!r}")
        if not t.address:
            raise ValueError("the template needs at least one address column")
        t.default_items = int(t.default_items)
        return t

    def columns(self) -> list[str]:
        cols = [*self.address, self.postcode, self.city, self.id, *self.name_columns,
                *self.quantities, *self.info]
        return [c for c in cols if c]


@dataclass
class Table:
    name: str
    headers: list[str]
    rows: list[dict[str, str]]          # header -> text, "" for empty
    skipped: int = 0                    # columns with content that were left out

    def preview(self, n: int = 5) -> list[list[str]]:
        return [[r.get(h, "") for h in self.headers] for r in self.rows[:n]]


# --------------------------------------------------------------------------
# Reading files
# --------------------------------------------------------------------------

def cell_text(value) -> str:
    """Excel cell -> text. 2.0 -> '2', dates -> ISO, None -> ''."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M") if (value.hour or value.minute) else value.date().isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    return _INVISIBLE.sub("", str(value)).replace("\u00a0", " ").strip()


# zero-width and direction marks, e.g. from text copied out of a web page:
# invisible, but the address is then not found
_INVISIBLE = re.compile("[\u200b-\u200f\u2060\ufeff]")


def _unique_headers(raw: list) -> list[str]:
    headers, seen = [], {}
    for i, h in enumerate(raw, start=1):
        name = cell_text(h) or f"column {i}"
        if name in seen:
            seen[name] += 1
            name = f"{name} ({seen[name]})"
        else:
            seen[name] = 1
        headers.append(name)
    return headers


def _table(name: str, raw_rows: list[list]) -> Table:
    # header = first row with any content
    while raw_rows and not any(cell_text(v) for v in raw_rows[0]):
        raw_rows = raw_rows[1:]
    if not raw_rows:
        return Table(name, [], [])
    cut = any(len(r) > MAX_COLUMNS and any(cell_text(v) for v in r[MAX_COLUMNS:])
              for r in raw_rows)
    raw_rows = [list(r[:MAX_COLUMNS]) for r in raw_rows]
    width = max(len(r) for r in raw_rows)
    headers = _unique_headers(list(raw_rows[0]) + [None] * (width - len(raw_rows[0])))
    rows = []
    for raw in raw_rows[1:]:
        cells = [cell_text(v) for v in raw] + [""] * (width - len(raw))
        rows.append(dict(zip(headers, cells)))
    # columns without a header: only those with content, and only a few
    unnamed = [h for h in headers if h.startswith("column ") and any(r[h] for r in rows)]
    skipped = len(unnamed[MAX_UNNAMED:]) + (1 if cut else 0)
    unnamed = set(unnamed[:MAX_UNNAMED])
    keep = [h for h in headers if not h.startswith("column ") or h in unnamed]
    return Table(name, keep, [{h: r[h] for h in keep} for r in rows], skipped)


def read_tables(data: bytes, filename: str) -> list[Table]:
    """All sheets of an Excel file, or the one table of a CSV file."""
    lower = filename.lower()
    if lower.endswith((".xlsx", ".xlsm")):
        try:
            import openpyxl
        except ImportError as error:              # pragma: no cover
            raise ValueError("reading Excel files needs the package openpyxl") from error
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as error:                # zip/xml errors of a broken file
            raise ValueError(f"{filename}: not a readable Excel file ({error})") from error
        # one column more than used, to notice content beyond MAX_COLUMNS
        tables = [_table(ws.title, [list(r) for r in
                                    ws.iter_rows(values_only=True, max_col=MAX_COLUMNS + 1)])
                  for ws in wb.worksheets]
        wb.close()
        return [t for t in tables if t.headers]
    if lower.endswith(".xls"):
        raise ValueError(f"{filename}: old Excel format (.xls). Save it as .xlsx and try again.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")              # Excel's "CSV" on Windows
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    raw = list(csv.reader(io.StringIO(text), dialect))
    return [_table(filename, raw)]


# --------------------------------------------------------------------------
# Guessing a template from the headers
# --------------------------------------------------------------------------

_PATTERNS = {
    "postcode": r"\b(plz|postleitzahl|zip|postal|code ?postal|cp|npa)\b|plz$",
    "city": r"\b(ort|stadt|city|ville|localit|commune|gemeinde)\b|(?<!stand)ort$",
    "address": r"adress|address|strasse|straße|street|rue\b|adresse",
    "id": r"^(nr\.?|no\.?|id|nummer|number|n°|standort|code)$",
    "name": r"standort|name|\bnom\b|praxis|klinik|firma|kunde|client|site|empf",
}


def _match(kind: str, header: str) -> bool:
    return re.search(_PATTERNS[kind], header.strip().lower()) is not None


def _numeric(table: Table, header: str) -> bool:
    values = [r[header] for r in table.rows if r.get(header)]
    return bool(values) and all(re.fullmatch(r"-?\d+(\.0+)?", v) for v in values)


def guess_template(table: Table) -> dict:
    """A first guess, to be checked by the user."""
    h = table.headers
    used: set[str] = set()

    def take(kind, candidates=None):
        for col in candidates or h:
            if col not in used and _match(kind, col):
                used.add(col)
                return col
        return ""

    postcode = take("postcode")
    city = take("city")
    address = [c for c in h if c not in used and _match("address", c)]
    used.update(address)
    id_ = take("id")
    if id_ and len({r[id_] for r in table.rows if r[id_]}) < len([r for r in table.rows if r[id_]]):
        used.discard(id_)
        id_ = ""                                  # not unique, e.g. always "1"
    name = [c for c in h if c not in used and _match("name", c)][:2]
    used.update(name)
    numbers_only = [c for c in h if c not in used and _match("id", c)]   # "Nr." etc.
    used.update(numbers_only)
    quantities = [c for c in h if c not in used and _numeric(table, c)]
    used.update(quantities)
    info = [c for c in h if c not in used and any(r[c] for r in table.rows)]
    return {"sheet": table.name, "address": address[:1] if postcode or city else address,
            "postcode": postcode, "city": city, "id": id_, "name_columns": name,
            "quantities": quantities, "info": info, "country": "", "kind": DROP,
            "default_items": 1}


def inspect(data: bytes, filename: str) -> dict:
    """What the web page shows to set up a template."""
    tables = read_tables(data, filename)
    if not tables:
        raise ValueError(f"{filename}: no data found")
    return {"sheets": [{"name": t.name, "headers": t.headers, "rows": len(t.rows),
                        "skipped": t.skipped,
                        "preview": t.preview(), "guess": guess_template(t)} for t in tables],
            "guess": guess_template(tables[0])}


# --------------------------------------------------------------------------
# Rows -> order rows
# --------------------------------------------------------------------------

def _quantity(text: str, where: str, column: str) -> int:
    if not text:
        return 0
    m = re.match(r"\s*(-?\d+)", text)            # "4", "4.0", "4 Stück"
    if not m:
        raise ValueError(f"{where}: {column} is not a number: {text!r}")
    value = int(m.group(1))
    if value < 0:
        raise ValueError(f"{where}: {column} must not be negative, got {value}")
    return value


def _is_total(row: dict[str, str], template: Template) -> bool:
    for col in [template.id, *template.name_columns, *template.address]:
        if col and row.get(col, "").strip().lower().rstrip(":") in TOTAL_WORDS:
            return True
    return False


def order_rows(data: bytes, filename: str, template: Template
               ) -> tuple[list[dict], list[dict]]:
    """(rows for orders_from_rows, rows without address).

    Every row gets order_id, name, address, country, items, type and the
    hidden keys _name, _quantities, _info (see csv_io.extras_from_row).
    """
    tables = read_tables(data, filename)
    if not tables:
        raise ValueError(f"{filename}: no data found")
    if template.sheet:
        table = next((t for t in tables if t.name == template.sheet), None)
        if table is None:
            raise ValueError(f"{filename}: no sheet named {template.sheet!r} "
                             f"(sheets: {', '.join(t.name for t in tables)})")
    else:
        table = tables[0]
    missing = [c for c in template.columns() if c not in table.headers]
    if missing:
        raise ValueError(f"{filename}: column(s) not found: {', '.join(missing)}")

    out, no_address, ids = [], [], set()
    number = 0
    for line, row in enumerate(table.rows, start=2):
        where = f"{filename}:{line}"
        if not any(row.get(c, "") for c in template.columns()) or _is_total(row, template):
            continue
        number += 1
        parts = [p.strip() for c in template.address for p in row[c].split(",") if p.strip()]
        floors = [p for p in parts if FLOOR.match(p)]
        street = ", ".join(p for p in parts if not FLOOR.match(p))
        place = " ".join(v for v in (row.get(template.postcode, ""),
                                     row.get(template.city, "")) if v)
        address = ", ".join(v for v in (street, place) if v)
        order_id = row[template.id] if template.id and row[template.id] else f"{number:03d}"
        if order_id in ids:
            raise ValueError(f"{where}: id {order_id!r} appears twice")
        ids.add(order_id)
        quantities = {c: _quantity(row[c], where, c) for c in template.quantities}
        items = sum(quantities.values()) if template.quantities else template.default_items
        name = " ".join(dict.fromkeys(row[c] for c in template.name_columns if row[c]))
        result = {
            "order_id": order_id, "address": address, "country": template.country,
            "lat": "", "lon": "", "tw_start": "", "tw_end": "", "service_min": "",
            "items": str(items), "type": template.kind, "_where": where,
            "_name": name,
            "_quantities": {c: v for c, v in quantities.items()},
            "_info": {},
        }
        seen = {name}
        for c in template.info:
            value = row[c][:MAX_INFO_CHARS]
            if not value or (c.startswith("column ") and value in seen):
                continue                 # a copy of a value already there
            seen.add(value)
            result["_info"][template.labels.get(c) or c] = value
        if floors:                       # kept for the driver, not geocoded
            result["_info"]["floor"] = ", ".join(floors)
        (out if street else no_address).append(result)
    return out, no_address


# --------------------------------------------------------------------------
# Empty template for users (web page: "Vorlagen" in the planning mode)
# --------------------------------------------------------------------------

_TEMPLATE_TEXT = {
    "de": {"sheet": "Stopps", "help_sheet": "Anleitung",
           "headers": ["Nr.", "Name", "Strasse", "PLZ", "Ort", "Menge", "Info"],
           "help": [
               "Eine Zeile pro Stopp. Die Spalten oben sind ein Vorschlag, eigene Listen gehen auch.",
               "Nr.: eindeutige Nummer (optional, sonst zählt das Tool selbst).",
               "Name: Firma, Praxis oder Person; erscheint auf der Karte und im Fahrerblatt.",
               "Strasse, PLZ, Ort: die Adresse. Die ganze Adresse in einer Spalte geht auch.",
               "Stockwerk (z.B. «1. Stock») darf in der Strasse stehen; es wird beim Suchen weggelassen.",
               "Menge: Anzahl Pakete oder Kisten (ganze Zahl). Mehrere Produkte: eine Spalte pro Produkt.",
               "Info: alles weitere (Telefon, Öffnungszeiten, Hinweise); kommt unverändert ins Fahrerblatt.",
               "Keine Gesundheitsangaben oder andere besonders schützenswerte Daten eintragen.",
               "Im Tool zeigt «Spalten zuordnen», welche Spalte wofür verwendet wird; dort lässt sich alles anpassen.",
           ]},
    "fr": {"sheet": "Arrets", "help_sheet": "Mode d'emploi",
           "headers": ["N°", "Nom", "Rue", "Code postal", "Ville", "Quantité", "Info"],
           "help": [
               "Une ligne par arrêt. Les colonnes ci-dessus sont une proposition, d'autres listes fonctionnent aussi.",
               "N° : numéro unique (facultatif, sinon l'outil numérote lui-même).",
               "Nom : entreprise, cabinet ou personne ; affiché sur la carte et la feuille de route.",
               "Rue, Code postal, Ville : l'adresse. L'adresse entière dans une seule colonne fonctionne aussi.",
               "Quantité : nombre de colis ou de caisses (nombre entier). Plusieurs produits : une colonne par produit.",
               "Info : tout le reste (téléphone, horaires, remarques) ; repris tel quel dans la feuille de route.",
               "Ne pas saisir de données de santé ni d'autres données sensibles.",
               "Dans l'outil, « Attribuer les colonnes » montre à quoi sert chaque colonne ; tout peut y être ajusté.",
           ]},
    "en": {"sheet": "Stops", "help_sheet": "How to",
           "headers": ["No.", "Name", "Street", "Postal code", "City", "Quantity", "Info"],
           "help": [
               "One row per stop. The columns above are a suggestion; your own lists work as well.",
               "No.: unique number (optional, otherwise the tool numbers the stops).",
               "Name: company, practice or person; shown on the map and on the driver sheet.",
               "Street, Postal code, City: the address. The whole address in one column works too.",
               "Quantity: number of parcels or boxes (whole number). Several products: one column each.",
               "Info: everything else (phone, opening hours, notes); copied unchanged to the driver sheet.",
               "Do not enter health data or other sensitive personal data.",
               "In the tool, the column mapping shows what each column is used for; everything can be changed there.",
           ]},
}


def stops_template_xlsx(lang: str = "de") -> bytes:
    """Empty stop list with suggested columns and a sheet of instructions."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    text = _TEMPLATE_TEXT.get(lang, _TEMPLATE_TEXT["de"])
    wb = Workbook()
    ws = wb.active
    ws.title = text["sheet"]
    ws.append(text["headers"])
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
    for letter, width in zip("ABCDEFG", (8, 30, 30, 10, 20, 10, 40)):
        ws.column_dimensions[letter].width = width
    ws.freeze_panes = "A2"
    help_ws = wb.create_sheet(text["help_sheet"])
    for line in text["help"]:
        help_ws.append([line])
    help_ws.column_dimensions["A"].width = 110
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def table_to_csv(table: Table) -> bytes:
    """A table as CSV for Excel in Switzerland/Germany/France: separator ';',
    UTF-8 with byte order mark (so umlauts open correctly)."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(table.headers)
    for row in table.rows:
        writer.writerow([row.get(h, "") for h in table.headers])
    return ("\ufeff" + out.getvalue()).encode("utf-8")


def stops_template_csv(lang: str = "de") -> bytes:
    """The empty template as CSV (header row only)."""
    text = _TEMPLATE_TEXT.get(lang, _TEMPLATE_TEXT["de"])
    return table_to_csv(Table(text["sheet"], text["headers"], []))
