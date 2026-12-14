# R&D Ingredient Inventory

**Architecture:** one Python server (standard library only), a SQLite database file, one web page. No installs or subscription.

## Run
1. Install Python 3.9 or newer.
2. In this folder: `python server.py` (Mac/Linux: `python3 server.py`), then open http://localhost:8000.
3. The first run creates a blank database and prints a one-time password for `admin`. Write it down.

**Remove materials:** Inventory > Delete (administrators). Unused materials are deleted; ones with lot history are archived once their stock is zero.
**Clear all test data:** stop the server and run `python server.py --clear-inventory`. It backs up first and keeps users and locations.

**Start over:** stop the server and delete `inventory.db*` (this erases everything). `python server.py --sample` creates demo data instead, with sign-ins `admin`, `alex`, `viewer` and password `demo1234`.

## Daily use
- Users: Admin > Add user. Materials: Add new material button (then receive its first lot).
- Receive: Receive button. A lot record and QR code are created.
- Labels: open a lot > Print label.
- Scan: Scan button (camera, handheld USB scanner, or type the LOT code).

- TraceGains items: Import page, choose the export (.xlsx or .csv) and check the column matching. Items already listed are skipped.
- Bulk load with stock: same page. Download the template, save as CSV, check, then import.

## Share with the team, and phone cameras
Run on an always-on company computer. Phone cameras require HTTPS: ask IT for a certificate, save it here as `cert.pem` and `key.pem`, then start with `HOST=0.0.0.0 python server.py`
(Windows PowerShell: `$env:HOST="0.0.0.0"; python server.py`). Without a certificate, keep it on localhost, because passwords would otherwise cross the network unencrypted.
Keep it on the company network or VPN, not the public internet. Have IT run it as a service so it restarts after reboots.
QR libraries load from cdnjs.cloudflare.com, so browsers need internet access.

## Backup and restore
`python server.py --backup` writes to `backups/`. Schedule it daily and copy the files to another machine.
Restore: stop the server, delete `inventory.db*`, copy a backup to `inventory.db`, start again.

## Test
`python test.py` runs the receive, withdraw, transfer, concurrency, shipment and permission scenarios on a temporary database.

## Not included yet
Email alerts, advanced analytics, partial editing of received lots, database upgrade tooling, and login rate limiting beyond a short delay.
