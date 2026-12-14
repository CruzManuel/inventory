# Handoff: R&D Ingredient Inventory app

Paste this to the next AI and attach the zip. Read the code before changing it.

## User and goal
Six-person food-manufacturing R&D team, 100-300 frozen, dry and specialty materials, some at 3PLs. The user will self-host on an always-on Windows 11 Pro PC, create all logins and import items from TraceGains. Wants a real multi-user web app, not a spreadsheet or SharePoint list. Low recurring cost.

## Required features (original brief)
Material master; separate lot records; projects; locations; receive, withdraw, transfer, admin adjustment; 3PL shipments (Requested, In Transit, Received, Cancelled) without any 3PL API; QR label per lot encoding only the LotRecordID; camera/scanner lookup; dashboard; inventory filters; searchable audit history; configurable expiry, low-stock, reorder, shipment and discrepancy alerts; roles (Administrator, R&D user, Read-only); CSV/Excel export.

## Mandatory rules
Unique LotRecordID; never merge supplier lots; withdrawals name a lot; stock updates automatically and never goes negative; every transaction has user and timestamp; history is never edited or deleted; expired stock is flagged and unavailable; transfers keep traceability; units are respected; the backend validates every change; concurrent writes stay correct.

## Current design
- `server.py`: Python 3.9+ standard library only, SQLite. `index.html`: vanilla JS. QR libraries from cdnjs.
- Tables: users, sessions, settings, materials, locations, projects, lots, stock(lot, location, qty), shipments, tx.
- Quantities are integer thousandths. A lot can be split across locations under one ID. Location 1 is "In transit".
- Writes go through `act()` inside `BEGIN IMMEDIATE`. SQLite triggers block changes to `tx`.
- Each location lists the material categories it can hold.
- R&D users can add materials; only administrators edit them.
- Imports: TraceGains item export (.xlsx/.csv, user maps columns, items only) and a CSV template for items with stock.
- Default start is a blank database with a one-time admin password; `--sample` loads demo data; `--backup` copies the database.

`start.bat` listens on the network only if `cert.pem` exists, otherwise on localhost. `backup.bat` runs the backup.

Admins can delete unused materials; ones with lots are archived at zero stock. `--clear-inventory` backs up, then erases materials, lots, projects, shipments and history.

## Testing
`python test.py` covers receive, withdraw, transfer, overdraw, concurrency, shipment, adjust, read-only and import cases. Headless browser checks covered only adding and receiving a material and the TraceGains import.
**Untested:** most other screens, camera scanning, label printing, a real TraceGains file, deployment on Windows.

## Known gaps
No email alerts, advanced analytics, self-service password change, account lockout, security review or database migrations. Lot details can't be edited after receipt. Reports by supplier, location, 3PL and expiry are filters on one inventory CSV.

## Deployment status
Nothing is deployed as far as this chat shows. Two routes were explained:
1. LAN: mkcert certificate (`cert.pem`, `key.pem`), `start.bat` setting `HOST=0.0.0.0`, firewall port 8000, Task Scheduler, daily backup.
2. Domain: Cloudflare Tunnel to `http://localhost:8000` with Cloudflare Access in front, no `HOST` setting or local certificate. Needs a domain and IT approval.

## Open items
Company/IT approval; which route; the TraceGains header row.
