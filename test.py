import os, tempfile, threading, json, urllib.request as R
from datetime import date, timedelta
os.environ["INV_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
import server as S
S.init(); S.Handler.log_message = lambda *a: None
h = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler); threading.Thread(target=h.serve_forever, daemon=True).start()
base, cookie = f"http://127.0.0.1:{h.server_port}/api/", ""
def call(path, body=None):
    global cookie
    req = R.Request(base + path, json.dumps(body).encode() if body is not None else None, {"Content-Type": "application/json", "Cookie": cookie})
    try:
        with R.urlopen(req) as r:
            cookie = r.headers.get("Set-Cookie", cookie).split(";")[0]; raw = r.read()
            return r.status, raw.decode() if "export" in path else json.loads(raw)
    except R.HTTPError as e: return e.code, json.loads(e.read())
def ok(path, body=None):
    s, j = call(path, body); assert s == 200, (path, j); return j
ok("login", {"username": "admin", "password": "demo1234"})
future = lambda n: str(date.today() + timedelta(days=n))
m = ok("material", {"name": "Test cocoa", "category": "Dry", "unit": "lb"})["id"]
a, b = [ok("receive", {"material_id": m, "supplier_lot": c, "qty": 50, "location_id": 4, "expires": future(d)})["id"] for c, d in (("A", 90), ("B", 180))]
ok("withdraw", {"lot_id": a, "location_id": 4, "qty": 5, "project_id": 1})
ok("transfer", {"lot_id": a, "location_id": 4, "to_id": 2, "qty": 45})
def qty(lot): return {s["location_id"]: s["qty"] for s in ok("data")["stock"] if s["lot_id"] == lot}
assert qty(a) == {2: 45} and qty(b) == {4: 50}
assert [t["type"] for t in ok("data")["tx"] if t["lot_id"] == a][::-1] == ["Receive", "Withdraw", "Transfer out", "Transfer in"]
assert call("withdraw", {"lot_id": a, "location_id": 2, "qty": 46})[0] == 400
assert call("transfer", {"lot_id": a, "location_id": 2, "to_id": 3, "qty": 1})[0] == 400  # dry into freezer
codes = []
ts = [threading.Thread(target=lambda: codes.append(call("withdraw", {"lot_id": b, "location_id": 4, "qty": 30})[0])) for _ in range(2)]
[t.start() for t in ts]; [t.join() for t in ts]
assert sorted(codes) == [200, 400] and qty(b) == {4: 20}
ok("shipment", {"lot_id": b, "location_id": 4, "to_id": 7, "qty": 8}); sid = ok("data")["shipments"][0]["id"]
ok("ship_status", {"id": sid, "status": "In Transit"}); assert qty(b) == {4: 12, 1: 8}
ok("ship_status", {"id": sid, "status": "Received"}); assert qty(b) == {4: 12, 7: 8}
ok("adjust", {"lot_id": b, "location_id": 4, "qty": 11, "note": "count"}); assert qty(b)[4] == 11
for r in S.REPORTS: ok("export?report=" + r)
head = "name,category,unit,supplier_lot,qty,location,expires\n"
good = head + "Imp,dry,lbs,Z1,10,R&D dry storage,3/5/2027\nImp,,,Z1,5,3PL warehouse,3/5/2027\n"
count = lambda: len(ok("data")["lots"])
n = count()
assert ok("import", {"csv": good, "check": True})["id"]["lots"] == 1 and count() == n
assert ok("import", {"csv": good + "Bad,Nope,lb,,,,\n"})["id"]["errors"] and count() == n
assert ok("import", {"csv": good})["id"]["errors"] == [] and count() == n + 1
assert ok("import", {"csv": good})["id"]["skipped"] == 2 and count() == n + 1
ok("logout", {}); cookie = ""; ok("login", {"username": "viewer", "password": "demo1234"})
assert call("withdraw", {"lot_id": b, "location_id": 4, "qty": 1})[0] == 400
print("ALL TESTS PASSED"); h.shutdown()

# Import: CSV with a title row and one item listed under two suppliers; then XLSX
import base64, io, zipfile
h = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler); threading.Thread(target=h.serve_forever, daemon=True).start()
base, cookie = f"http://127.0.0.1:{h.server_port}/api/", ""; ok("login", {"username": "admin", "password": "demo1234"})
def imp(raw):
    f = base64.b64encode(raw).decode(); p = ok("import_items", {"file": f})["id"]
    return ok("import_items", {"file": f, "map": p["guess"], "category": "Dry", "unit": "lb"})["id"]
raw = b"Item report\nItem ID,Item Name,Supplier Name\nA1,Cane sugar,North\nA1,Cane sugar,South\n"
assert imp(raw) == {"added": 1, "skipped": 0} and imp(raw) == {"added": 0, "skipped": 1}
assert [m["supplier"] for m in ok("data")["materials"] if m["item_no"] == "A1"] == ["North; South"]
x = io.BytesIO(); cell = lambda ref, v: f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>'
with zipfile.ZipFile(x, "w") as z:
    z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row>' + cell("A1", "Item ID") + cell("B1", "Item Name") + '</row><row>' + cell("A2", "B2") + cell("B2", "Sea salt") + '</row></sheetData></worksheet>')
assert imp(x.getvalue()) == {"added": 1, "skipped": 0}
print("IMPORT TESTS PASSED"); h.shutdown()

# Delete, archive and clear
h = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler); threading.Thread(target=h.serve_forever, daemon=True).start()
base, cookie = f"http://127.0.0.1:{h.server_port}/api/", ""; ok("login", {"username": "admin", "password": "demo1234"})
unused = ok("material", {"name": "Unused", "category": "Dry", "unit": "lb"})["id"]
assert ok("delete_material", {"id": unused})["id"] == "deleted"
used = ok("material", {"name": "Used", "category": "Dry", "unit": "lb"})["id"]
lot = ok("receive", {"material_id": used, "supplier_lot": "Z", "qty": 1, "location_id": 4})["id"]
assert call("delete_material", {"id": used})[0] == 400
ok("adjust", {"lot_id": lot, "location_id": 4, "qty": 0, "note": "disposed"})
assert ok("delete_material", {"id": used})["id"] == "archived"
S.clear_inventory(); d = ok("data")
assert not d["materials"] and not d["tx"] and d["users"] and d["locations"]
print("DELETE TESTS PASSED"); h.shutdown()
