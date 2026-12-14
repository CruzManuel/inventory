"""R&D Ingredient Inventory. Python 3.9+, no installs. Run: python server.py [--sample | --backup]"""
import base64, zipfile, re, xml.etree.ElementTree as ET
import csv, hashlib, io, json, os, secrets, sqlite3, ssl, sys, time
from datetime import date, datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).parent
DB = os.environ.get("INV_DB", str(ROOT / "inventory.db"))
UNITS = {"g": 1, "kg": 1000, "oz": 28.349523125, "lb": 453.59237}
SCHEMA = """
CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, salt TEXT, hash TEXT, role TEXT CHECK(role IN('admin','user','readonly')), active INT DEFAULT 1);
CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id INT REFERENCES users, expires REAL);
CREATE TABLE settings(id INTEGER PRIMARY KEY, warn_days INT);
CREATE TABLE materials(id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT, category TEXT, supplier TEXT, manufacturer TEXT, item_no TEXT, unit TEXT NOT NULL, min_stock REAL DEFAULT 0, reorder_at REAL DEFAULT 0, storage TEXT, active INT DEFAULT 1, notes TEXT);
CREATE TABLE locations(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, type TEXT, holds TEXT);
CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT, owner TEXT, start TEXT, target TEXT, status TEXT DEFAULT 'Active', notes TEXT);
CREATE TABLE lots(id INTEGER PRIMARY KEY, material_id INT NOT NULL REFERENCES materials, supplier_lot TEXT NOT NULL, internal_lot TEXT, received_qty INT, unit TEXT, received TEXT, expires TEXT, hold TEXT DEFAULT 'Available', po TEXT, project_id INT REFERENCES projects, notes TEXT);
CREATE TABLE stock(lot_id INT REFERENCES lots, location_id INT REFERENCES locations, qty INT NOT NULL CHECK(qty>=0), PRIMARY KEY(lot_id,location_id));
CREATE TABLE shipments(id INTEGER PRIMARY KEY, lot_id INT REFERENCES lots, from_id INT REFERENCES locations, to_id INT REFERENCES locations, qty INT, status TEXT DEFAULT 'Requested', ref TEXT, requested TEXT);
CREATE TABLE tx(id INTEGER PRIMARY KEY, at TEXT, user_id INT REFERENCES users, lot_id INT REFERENCES lots, type TEXT, qty INT, previous INT, new INT, project_id INT REFERENCES projects, location_id INT REFERENCES locations, note TEXT);
CREATE TRIGGER tx_u BEFORE UPDATE ON tx BEGIN SELECT RAISE(ABORT,'history is permanent'); END;
CREATE TRIGGER tx_d BEFORE DELETE ON tx BEGIN SELECT RAISE(ABORT,'history is permanent'); END;
"""
TRANSIT = 1

def connect():
    c = sqlite3.connect(DB, timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c

def need(ok, msg):
    if not ok: raise ValueError(msg)

def pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 300_000).hex()

def amount(v, frm, to, zero=False):
    """Quantities are stored as integer thousandths, so there is no float drift."""
    q = float(v)
    if frm != to:
        need(frm in UNITS and to in UNITS, f"Cannot convert {frm} to {to}")
        q = q * UNITS[frm] / UNITS[to]
    need(0 <= q < 1e9 and (zero or round(q * 1000) > 0), "Enter a positive quantity")
    return round(q * 1000)

def save(c, table, d, cols):
    vals = {k: d[k] for k in cols if k in d}
    if d.get("id"):
        c.execute(f"UPDATE {table} SET {','.join(k+'=?' for k in vals)} WHERE id=?", [*vals.values(), d["id"]])
        return d["id"]
    return c.execute(f"INSERT INTO {table}({','.join(vals)}) VALUES({','.join('?'*len(vals))})", list(vals.values())).lastrowid

def move(c, user, lot, loc, delta, kind, project=None, note=""):
    row = c.execute("SELECT qty FROM stock WHERE lot_id=? AND location_id=?", (lot, loc)).fetchone()
    old = row["qty"] if row else 0
    need(old + delta >= 0, f"Only {old/1000:g} available at that location")
    c.execute("INSERT INTO stock VALUES(?,?,?) ON CONFLICT(lot_id,location_id) DO UPDATE SET qty=excluded.qty", (lot, loc, old + delta))
    c.execute("INSERT INTO tx(at,user_id,lot_id,type,qty,previous,new,project_id,location_id,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (datetime.now().isoformat(" ", "seconds"), user, lot, kind, delta, old, old + delta, project or None, loc, note))

def check_dest(c, lot, loc):
    r = c.execute("SELECT m.category FROM lots l JOIN materials m ON m.id=l.material_id WHERE l.id=?", (lot,)).fetchone()
    place = c.execute("SELECT * FROM locations WHERE id=? AND id<>?", (loc, TRANSIT)).fetchone()
    need(r and place, "Choose a valid lot and location")
    need(r["category"] in place["holds"].split(","), f"{place['name']} is not set up to hold {r['category']} material")

COLUMNS = "name category unit supplier manufacturer item_no min_stock reorder_at supplier_lot qty location expires received po notes".split()

def iso(v):
    for f in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try: return str(datetime.strptime(v, f).date())
        except ValueError: pass
    need(not v, f"Unreadable date '{v}' (use YYYY-MM-DD or M/D/YYYY)")
    return ""

def import_csv(c, u, text):
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    heads = [(h or "").strip().lower().replace(" ", "_") for h in reader.fieldnames or []]
    need("name" in heads, "The first row must contain the column headings, including 'name'")
    unknown = [h for h in heads if h and h not in COLUMNS]
    need(not unknown, "Unknown columns: " + ", ".join(unknown))
    reader.fieldnames = heads
    done, errors, mine = {"materials": 0, "lots": 0, "skipped": 0}, [], {}
    for line, raw in enumerate(reader, 2):
        r = {k: (v or "").strip() for k, v in raw.items() if k in COLUMNS}
        if not any(r.values()): continue
        c.execute("SAVEPOINT r")
        try:
            g = lambda k: r.get(k, "")
            need(g("name"), "Name is missing")
            unit = {"lbs": "lb", "kgs": "kg", "l": "L", "unit": "units"}.get(g("unit").lower(), g("unit").lower())
            need(unit in ("", "g", "kg", "oz", "lb", "units", "L"), f"Unknown unit '{unit}'")
            m = c.execute("SELECT * FROM materials WHERE lower(name)=lower(?)", (g("name"),)).fetchone()
            made = not m
            if made:
                cat = g("category").title()
                need(cat in ("Frozen", "Dry", "Refrigerated", "Other"), "Category must be Frozen, Dry, Refrigerated or Other")
                need(unit, "Unit is required for a new material")
                low = {k: float(g(k).replace(",", "") or 0) for k in ("min_stock", "reorder_at")}
                mid = save(c, "materials", {**r, **low, "category": cat, "unit": unit, "active": 1}, "name category unit supplier manufacturer item_no min_stock reorder_at active".split())
                m = c.execute("SELECT * FROM materials WHERE id=?", (mid,)).fetchone()
            new_lot = skipped = False
            if g("supplier_lot") or g("qty") or g("location"):
                need(g("supplier_lot") and g("qty") and g("location"), "Stock needs supplier_lot, qty and location together")
                need(m["active"], "This material is inactive")
                loc = c.execute("SELECT id FROM locations WHERE lower(name)=lower(?) AND id<>?", (g("location"), TRANSIT)).fetchone()
                need(loc, f"No location named '{g('location')}'")
                q = amount(g("qty").replace(",", ""), unit or m["unit"], m["unit"])
                expires, received = iso(g("expires")), iso(g("received")) or str(date.today())
                key = (m["id"], g("supplier_lot").lower())
                if key in mine:
                    lot, first = mine[key]
                    need(first == expires, "Same supplier lot has two different expiration dates")
                    need(not c.execute("SELECT 1 FROM stock WHERE lot_id=? AND location_id=?", (lot, loc["id"])).fetchone(), "This lot and location are listed twice")
                    c.execute("UPDATE lots SET received_qty=received_qty+? WHERE id=?", (q, lot))
                elif c.execute("SELECT 1 FROM lots WHERE material_id=? AND lower(supplier_lot)=?", key).fetchone():
                    skipped = True
                else:
                    lot = save(c, "lots", {**r, "material_id": m["id"], "received_qty": q, "unit": m["unit"], "received": received, "expires": expires}, "material_id supplier_lot received_qty unit received expires po notes".split())
                    new_lot = True
                if not skipped:
                    check_dest(c, lot, loc["id"])
                    move(c, u["id"], lot, loc["id"], q, "Import", note=g("po"))
                    mine[key] = (lot, expires)
            c.execute("RELEASE r")
            done["materials"] += made; done["lots"] += new_lot; done["skipped"] += skipped
        except ValueError as e:
            c.execute("ROLLBACK TO r"); c.execute("RELEASE r")
            errors.append(f"Row {line}: {e}")
    return {**done, "errors": errors}

FIELDS = {  # our field: (label, header names we recognise, best first)
 "item_no": ("Item ID", ["itemid", "itemnumber", "itemcode", "internalitemnumber"]),
 "name": ("Item name", ["itemname", "materialname", "ingredientname", "name"]),
 "description": ("Description", ["itemdescription", "description"]),
 "supplier": ("Supplier", ["suppliername", "supplier", "vendorname"]),
 "manufacturer": ("Manufacturer", ["manufacturername", "manufacturer", "locationname"]),
 "category": ("Category", ["storagecategory", "category", "itemcategory", "itemtype"]),
 "unit": ("Unit", ["unit", "uom", "unitofmeasure"]),
}
norm = lambda s: re.sub("[^a-z]", "", s.lower())

def read_table(data):
    """Rows of text from a CSV or XLSX (first sheet) file."""
    if data[:2] != b"PK":
        try: text = data.decode("utf-8-sig")
        except UnicodeDecodeError: text = data.decode("cp1252", "replace")
        return list(csv.reader(io.StringIO(text, newline=""), delimiter="\t" if "\t" in text.split("\n")[0] else ","))
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        need(sum(i.file_size for i in z.infolist()) < 50_000_000, "File is too large")
        ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        text = lambda e: "".join(t.text or "" for t in e.iter(ns + "t"))
        shared = [text(s) for s in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(ns + "si")] if "xl/sharedStrings.xml" in z.namelist() else []
        sheet = min((n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)), key=lambda n: int(re.findall(r"\d+", n)[0]))
        rows = []
        for r in ET.fromstring(z.read(sheet)).iter(ns + "row"):
            row = []
            for cell in r.findall(ns + "c"):
                col = 0
                for ch in re.match("[A-Z]*", cell.get("r", "")).group(): col = col * 26 + ord(ch) - 64
                row += [""] * (col - 1 - len(row))
                v = cell.findtext(ns + "v") or ""
                row.append(shared[int(v)] if cell.get("t") == "s" else text(cell) if cell.get("t") == "inlineStr" else v)
            rows.append(row)
        return rows
    except (zipfile.BadZipFile, ET.ParseError, KeyError, IndexError): raise ValueError("Could not read that Excel file. Save it as CSV and try again")

def import_items(c, d):
    rows = [r for r in read_table(base64.b64decode(d["file"])) if any(x.strip() for x in r)]
    need(rows, "The file is empty")
    known = {a for _, names in FIELDS.values() for a in names}
    start = max(range(min(10, len(rows))), key=lambda i: sum(norm(x) in known for x in rows[i]))  # skip report title rows
    heads, rows = rows[start], rows[start + 1:]
    if "map" not in d:
        keys = [norm(h) for h in heads]
        guess = {f: next((keys.index(a) for a in names if a in keys), "") for f, (_, names) in FIELDS.items()}
        return {"heads": heads, "count": len(rows), "guess": guess, "fields": {f: v[0] for f, v in FIELDS.items()}}
    need(str(d["map"].get("name", "")) != "", "Choose the column that holds the item name")
    items = {}
    for r in rows:
        v = {f: r[int(i)].strip() if str(i) != "" and int(i) < len(r) else "" for f, i in ((f, d["map"].get(f, "")) for f in FIELDS)}
        if not v["name"]: continue
        key = (v["item_no"] or v["name"]).lower()
        if key in items:  # same item listed once per supplier
            for f in ("supplier", "manufacturer"):
                if v[f] and v[f] not in items[key][f].split("; "): items[key][f] = "; ".join(filter(None, [items[key][f], v[f]]))
        else: items[key] = v
    have = {(r["item_no"] or r["name"]).lower() for r in c.execute("SELECT item_no,name FROM materials")}
    added = 0
    for key, v in items.items():
        if key in have: continue
        v["category"] = next((x for x in ("Frozen", "Dry", "Refrigerated", "Other") if x.lower() == v["category"].lower()), d["category"])
        v["unit"] = v["unit"].lower() if v["unit"].lower() in (*UNITS, "units", "l") else d["unit"]
        v["unit"] = "L" if v["unit"] == "l" else v["unit"]
        save(c, "materials", v, list(FIELDS)); added += 1
    return {"added": added, "skipped": len(items) - added}

def act(c, u, name, d):
    """Every change goes through here, inside one locked database transaction."""
    admin = u["role"] == "admin"
    need(u["role"] != "readonly", "Your account is read-only")
    need(admin or name not in ("user", "location", "import", "import_items", "adjust", "settings", "hold", "delete_material"), "Administrator access required")
    uid, note = u["id"], d.get("note", "")
    if name == "import_items": return import_items(c, d)
    if name == "delete_material":
        m = d["id"]
        need(c.execute("SELECT 1 FROM materials WHERE id=?", (m,)).fetchone(), "Material not found")
        if not c.execute("SELECT 1 FROM lots WHERE material_id=?", (m,)).fetchone():
            c.execute("DELETE FROM materials WHERE id=?", (m,))
            return "deleted"
        need(not c.execute("SELECT 1 FROM stock s JOIN lots l ON l.id=s.lot_id WHERE l.material_id=? AND s.qty>0", (m,)).fetchone(), "This material still has stock. Withdraw it or adjust each lot to zero first")
        c.execute("UPDATE materials SET active=0 WHERE id=?", (m,))  # history must survive
        return "archived"
    if name == "import": return import_csv(c, u, d["csv"])
    if name == "material":
        need(admin or not d.get("id"), "Administrator access required")
        need(d.get("name") and d.get("unit"), "Name and unit are required")
        if d.get("id"):
            old = c.execute("SELECT unit FROM materials WHERE id=?", (d["id"],)).fetchone()
            need(old["unit"] == d["unit"] or not c.execute("SELECT 1 FROM lots WHERE material_id=?", (d["id"],)).fetchone(), "Unit is locked once lots exist")
        return save(c, "materials", d, "name description category supplier manufacturer item_no unit min_stock reorder_at storage active notes".split())
    if name == "location": return save(c, "locations", d, ["name", "type", "holds"])
    if name == "project":
        need(d.get("name"), "Project name is required")
        return save(c, "projects", d, "name description owner start target status notes".split())
    if name == "settings": return c.execute("UPDATE settings SET warn_days=?", (int(d["warn_days"]),)) and 1
    if name == "user":
        v = {k: d[k] for k in ("username", "role", "active") if d.get(k) not in (None, "")}
        if d.get("password"):
            need(len(d["password"]) >= 8, "Password needs 8 or more characters")
            v["salt"] = secrets.token_hex(16); v["hash"] = pw(d["password"], v["salt"])
        need(d.get("id") or ("hash" in v and "username" in v and "role" in v), "Username, role and password are required")
        need(str(d.get("id")) != str(uid) or (v.get("role", "admin") == "admin" and str(v.get("active", 1)) == "1"), "You cannot remove your own admin access")
        if d.get("id"): c.execute("DELETE FROM sessions WHERE user_id=? AND user_id<>?", (d["id"], uid))
        return save(c, "users", {**v, "id": d.get("id")}, v)
    if name == "receive":
        m = c.execute("SELECT * FROM materials WHERE id=? AND active=1", (d.get("material_id"),)).fetchone()
        need(m and d.get("supplier_lot", "").strip(), "Material and supplier lot code are required")
        q = amount(d["qty"], d.get("unit") or m["unit"], m["unit"])
        for k in ("received", "expires"):
            if d.get(k): date.fromisoformat(d[k])
        lot = save(c, "lots", {**d, "id": None, "unit": m["unit"], "received_qty": q, "received": d.get("received") or str(date.today()), "hold": "Available", "project_id": d.get("project_id") or None},
                   "material_id supplier_lot internal_lot received_qty unit received expires hold po project_id notes".split())
        check_dest(c, lot, d["location_id"])
        move(c, uid, lot, d["location_id"], q, "Receive", d.get("project_id"), note or d.get("po", ""))
        return lot
    if name == "ship_status":
        s = c.execute("SELECT * FROM shipments WHERE id=?", (d["id"],)).fetchone()
        new = d["status"]
        need(s and new in {"Requested": ["In Transit", "Cancelled"], "In Transit": ["Received", "Cancelled"]}.get(s["status"], []), "That status change is not allowed")
        src = s["from_id"] if s["status"] == "Requested" else TRANSIT
        dst = TRANSIT if new == "In Transit" else s["to_id"] if new == "Received" else s["from_id"]
        if src != dst and not (s["status"] == "Requested" and new == "Cancelled"):
            move(c, uid, s["lot_id"], src, -s["qty"], "Shipment out", note=f"Shipment {s['id']}: {new}")
            move(c, uid, s["lot_id"], dst, s["qty"], "Shipment in", note=f"Shipment {s['id']}: {new}")
        c.execute("UPDATE shipments SET status=? WHERE id=?", (new, s["id"]))
        return s["id"]
    lot = c.execute("SELECT * FROM lots WHERE id=?", (d.get("lot_id"),)).fetchone()
    need(lot, "Lot not found")
    if name == "hold":
        need(d["hold"] in ("Available", "Reserved", "Quarantined"), "Unknown status")
        c.execute("UPDATE lots SET hold=? WHERE id=?", (d["hold"], lot["id"]))
        here = c.execute("SELECT location_id FROM stock WHERE lot_id=? ORDER BY qty DESC", (lot["id"],)).fetchone()
        move(c, uid, lot["id"], here[0], 0, "Status: " + d["hold"], note=note)
        return lot["id"]
    loc = int(d["location_id"])
    need(loc != TRANSIT, "Material in transit can only be received or cancelled")
    q = amount(d["qty"], d.get("unit") or lot["unit"], lot["unit"], zero=name == "adjust")
    if name == "withdraw":
        need(lot["hold"] == "Available", f"Lot is {lot['hold']}")
        need(not lot["expires"] or lot["expires"] >= str(date.today()), "Lot is expired. An administrator can adjust it to record disposal")
        move(c, uid, lot["id"], loc, -q, "Withdraw", d.get("project_id"), note)
    elif name == "adjust":
        # The person enters the counted quantity, which is safe to resubmit.
        need(note.strip(), "A reason is required")
        row = c.execute("SELECT qty FROM stock WHERE lot_id=? AND location_id=?", (lot["id"], loc)).fetchone()
        if not row: check_dest(c, lot["id"], loc)
        move(c, uid, lot["id"], loc, q - (row["qty"] if row else 0), "Adjust", note=note)
    elif name in ("transfer", "shipment"):
        to = int(d["to_id"])
        need(to != loc, "Choose a different destination")
        check_dest(c, lot["id"], to)
        if name == "transfer":
            move(c, uid, lot["id"], loc, -q, "Transfer out", note=note)
            move(c, uid, lot["id"], to, q, "Transfer in", note=note)
        else:
            have = c.execute("SELECT qty FROM stock WHERE lot_id=? AND location_id=?", (lot["id"], loc)).fetchone()
            open_q = c.execute("SELECT COALESCE(SUM(qty),0) FROM shipments WHERE lot_id=? AND from_id=? AND status='Requested'", (lot["id"], loc)).fetchone()[0]
            need(have and q <= have[0] - open_q, "More than is available to request")
            c.execute("INSERT INTO shipments(lot_id,from_id,to_id,qty,ref,requested) VALUES(?,?,?,?,?,?)", (lot["id"], loc, to, q, d.get("ref"), str(date.today())))
    else: need(False, "Unknown action")
    return lot["id"]

def write(user, name, data):
    c = connect()
    try:
        c.execute("BEGIN IMMEDIATE")  # one writer at a time: concurrent withdrawals cannot overdraw
        result = act(c, user, name, data)
        bad = name == "import" and (data.get("check") or result["errors"])
        c.execute("ROLLBACK" if bad else "COMMIT")  # an import is all or nothing
        return result
    finally: c.close()  # an uncommitted transaction rolls back

QUERIES = {
 "materials": "SELECT * FROM materials ORDER BY name", "locations": "SELECT * FROM locations", "projects": "SELECT * FROM projects",
 "lots": "SELECT l.*,m.name material,m.category,m.supplier FROM lots l JOIN materials m ON m.id=l.material_id ORDER BY expires",
 "stock": "SELECT lot_id,location_id,qty/1000.0 qty FROM stock WHERE qty>0",
 "shipments": "SELECT id,lot_id,from_id,to_id,status,ref,requested,qty/1000.0 qty FROM shipments ORDER BY id DESC",
 "tx": """SELECT t.id,t.at,u.username user,m.name material,'LOT-'||printf('%06d',l.id) lot,t.type,t.qty/1000.0 qty,t.previous/1000.0 previous,t.new/1000.0 new,l.unit,p.name project,x.name location,t.note,t.project_id,t.lot_id
   FROM tx t JOIN users u ON u.id=t.user_id JOIN lots l ON l.id=t.lot_id JOIN materials m ON m.id=l.material_id JOIN locations x ON x.id=t.location_id LEFT JOIN projects p ON p.id=t.project_id ORDER BY t.id DESC""",
}
REPORTS = {
 "inventory": "SELECT 'LOT-'||printf('%06d',l.id) lot,m.id material_id,m.name material,m.category,m.supplier,l.supplier_lot,x.name location,x.type location_type,s.qty/1000.0 qty,l.unit,l.expires,CASE WHEN l.expires<>'' AND l.expires<date('now','localtime') THEN 'Expired' ELSE l.hold END status FROM stock s JOIN lots l ON l.id=s.lot_id JOIN materials m ON m.id=l.material_id JOIN locations x ON x.id=s.location_id WHERE s.qty>0 ORDER BY m.name,l.expires",
 "transactions": QUERIES["tx"],
 "usage": "SELECT p.name project,m.name material,-SUM(t.qty)/1000.0 used,l.unit FROM tx t JOIN lots l ON l.id=t.lot_id JOIN materials m ON m.id=l.material_id LEFT JOIN projects p ON p.id=t.project_id WHERE t.type='Withdraw' GROUP BY p.id,m.id",
 "reorder": "SELECT * FROM (SELECT m.id,m.name,m.supplier,m.unit,m.min_stock,m.reorder_at,COALESCE((SELECT SUM(s.qty)/1000.0 FROM stock s JOIN lots l ON l.id=s.lot_id WHERE l.material_id=m.id AND l.hold='Available' AND s.location_id<>1 AND (COALESCE(l.expires,'')='' OR l.expires>=date('now','localtime'))),0) available FROM materials m WHERE active=1) WHERE available<=reorder_at OR available<min_stock",
}

class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, kind="application/json", headers=()):
        if not isinstance(body, (str, bytes)): body = json.dumps(body)
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        for k, v in [("Content-Type", kind), ("Content-Length", str(len(body))), ("X-Frame-Options", "DENY"), ("Cache-Control", "no-store"), *headers]:
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def user(self, c):
        token = self.headers.get("Cookie", "").partition("sid=")[2].split(";")[0]
        r = c.execute("SELECT u.id,u.username,u.role FROM sessions s JOIN users u ON u.id=s.user_id WHERE token=? AND expires>? AND active=1", (token, time.time())).fetchone()
        return dict(r) if r else None

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/": return self.send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        c = connect()
        try:
            u = self.user(c)
            if not u: return self.send(401, {"error": "Please sign in"})
            if url.path == "/api/data":
                out = {k: [dict(r) for r in c.execute(q)] for k, q in QUERIES.items()}
                out["users"] = [dict(r) for r in c.execute("SELECT id,username,role,active FROM users")] if u["role"] == "admin" else []
                return self.send(200, {**out, "me": u, "warn_days": c.execute("SELECT warn_days FROM settings").fetchone()[0], "today": str(date.today())})
            name = parse_qs(url.query).get("report", [""])[0]
            if url.path == "/api/export" and name in REPORTS:
                cur = c.execute(REPORTS[name]); f = io.StringIO(); w = csv.writer(f)
                w.writerow([x[0] for x in cur.description])
                for r in cur: w.writerow(["'" + v if isinstance(v, str) and v[:1] in "=+-@" else v for v in r])
                return self.send(200, f.getvalue(), "text/csv; charset=utf-8", [("Content-Disposition", f"attachment; filename={name}.csv")])
            self.send(404, {"error": "Not found"})
        finally: c.close()

    def do_POST(self):
        c = connect()
        try:
            need(self.headers.get("Content-Type") == "application/json", "JSON only")
            d = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 8_000_000)) or "{}")
            name = self.path.removeprefix("/api/")
            if name == "login":
                r = c.execute("SELECT * FROM users WHERE username=? AND active=1", (d.get("username"),)).fetchone()
                if not r or not secrets.compare_digest(pw(d.get("password", ""), r["salt"]), r["hash"]):
                    time.sleep(1); return self.send(401, {"error": "Wrong username or password"})
                token = secrets.token_urlsafe(32)
                c.execute("INSERT INTO sessions VALUES(?,?,?)", (token, r["id"], time.time() + 43200))
                secure = "; Secure" if isinstance(self.connection, ssl.SSLSocket) else ""
                return self.send(200, {}, headers=[("Set-Cookie", f"sid={token}; HttpOnly; SameSite=Strict; Path=/{secure}")])
            u = self.user(c)
            if not u: return self.send(401, {"error": "Please sign in"})
            if name == "logout":
                c.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],)); return self.send(200, {})
            self.send(200, {"id": write(u, name, d)})
        except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as e:
            self.send(400, {"error": str(e)})
        finally: c.close()

def init(sample=True):
    if os.path.exists(DB): return
    c = connect(); c.executescript(SCHEMA); c.execute("PRAGMA journal_mode=WAL"); c.close()
    boss = {"id": None, "role": "admin"}
    password = "demo1234" if sample else secrets.token_urlsafe(9)
    c = connect(); c.execute("BEGIN")
    for n, role in [("admin", "admin")] + ([("alex", "user"), ("viewer", "readonly")] if sample else []):
        salt = secrets.token_hex(16)
        c.execute("INSERT INTO users(username,salt,hash,role) VALUES(?,?,?,?)", (n, salt, pw(password, salt), role))
    c.execute("INSERT INTO settings VALUES(1,60)")
    every = "Frozen,Dry,Refrigerated,Other"
    for n, t, h in [("In transit", "Transit", every), ("Main R&D storage", "Main", "Dry,Other"), ("R&D freezer", "Freezer", "Frozen"), ("R&D dry storage", "Dry", "Dry,Other"),
                    ("R&D cooler", "Refrigerated", "Refrigerated"), ("Production facility", "Production", every), ("3PL warehouse", "3PL", every)]:
        c.execute("INSERT INTO locations(name,type,holds) VALUES(?,?,?)", (n, t, h))
    if sample:
        boss["id"] = 1
        day = lambda n: str(date.today() + timedelta(days=n))
        act(c, boss, "project", {"name": "Protein bar reformulation", "owner": "alex", "start": day(-20), "status": "Active"})
        for name, cat, unit, low, loc, qty, exp in [("Whey protein isolate", "Dry", "lb", 40, 4, 55, 200), ("IQF blueberries", "Frozen", "lb", 30, 7, 120, 25),
                                                    ("Tapioca starch", "Dry", "kg", 10, 4, 6, 300), ("Cultured cream", "Refrigerated", "kg", 2, 5, 4, -3)]:
            m = act(c, boss, "material", {"name": name, "category": cat, "unit": unit, "min_stock": low / 2, "reorder_at": low, "supplier": "Sample Supplier"})
            act(c, boss, "receive", {"material_id": m, "supplier_lot": f"SL-{m}041", "qty": qty, "location_id": loc, "expires": day(exp)})
    c.execute("COMMIT"); c.close()
    print(f"Database created. Sign in as admin / {password}  (change it under Admin)")

def clear_inventory():
    """Erase materials, lots, projects, shipments and history. Users and locations stay."""
    c = connect()
    trigger = c.execute("SELECT sql FROM sqlite_master WHERE name='tx_d'").fetchone()[0]
    c.execute("BEGIN IMMEDIATE")
    c.execute("DROP TRIGGER tx_d")
    for table in ("tx", "shipments", "stock", "lots", "materials", "projects"):
        c.execute(f"DELETE FROM {table}")
    c.execute(trigger)
    c.execute("COMMIT"); c.close()

if __name__ == "__main__":
    if "--clear-inventory" in sys.argv:
        need(os.path.exists(DB), "No database yet")
        if input("This erases ALL materials, lots, projects and history. Type DELETE to continue: ") != "DELETE":
            sys.exit("Nothing was changed")
        (ROOT / "backups").mkdir(exist_ok=True)
        target = ROOT / "backups" / f"before-clear-{datetime.now():%Y%m%d-%H%M%S}.db"
        src, dst = connect(), sqlite3.connect(target)
        src.backup(dst); dst.close(); src.close()
        clear_inventory()
        sys.exit(print("Inventory cleared. A backup was saved to", target))
    if "--backup" in sys.argv:
        need(os.path.exists(DB), "No database yet")
        (ROOT / "backups").mkdir(exist_ok=True)
        target = ROOT / "backups" / f"inventory-{datetime.now():%Y%m%d-%H%M%S}.db"
        src, dst = sqlite3.connect(DB), sqlite3.connect(target)
        src.backup(dst); dst.close(); src.close(); sys.exit(print("Saved", target))
    init("--sample" in sys.argv)
    port = int(os.environ.get("PORT", 8000))
    server = ThreadingHTTPServer((os.environ.get("HOST", "127.0.0.1"), port), Handler)
    scheme = "http"
    if (ROOT / "cert.pem").exists():
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(ROOT / "cert.pem", ROOT / "key.pem")
        server.socket = ctx.wrap_socket(server.socket, server_side=True); scheme = "https"
    print(f"Running at {scheme}://localhost:{port}"); server.serve_forever()
