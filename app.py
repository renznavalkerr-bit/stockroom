"""
Stockroom: turn the warehouse's restock / sold-out list into Shopify updates.

Paste the list (or upload a CSV), Stockroom matches each line to your products,
shows a preview, and only changes the store when you press Apply. Every run is
logged and can be undone.

Runs locally at http://127.0.0.1:8767 using only Python's standard library.
Talks to Shopify through the Admin GraphQL API with a token you create in your
own store admin (see README).
"""

import csv
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HOST = "127.0.0.1"
PORT = int(os.environ.get("STOCKROOM_PORT", "8767"))
BASE = Path(__file__).resolve().parent
WORK = Path(os.environ.get("STOCKROOM_DIR", BASE / "workspace"))
LOGS = WORK / "runs"
STATIC = BASE / "static"
CONFIG_FILE = WORK / "config.json"
CACHE_FILE = WORK / "products.json"
API_BASE_OVERRIDE = os.environ.get("STOCKROOM_API_BASE")  # only used for testing against a fake store
DEFAULT_API_VERSION = "2026-10"
for d in (WORK, LOGS):
    d.mkdir(parents=True, exist_ok=True)

JOBS = {}
LOCK = threading.Lock()
STATE = {"products": [], "synced_at": None}


# ------------------------------------------------------------------ config

def load_config():
    try:
        return json.loads(CONFIG_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
    try:
        os.chmod(CONFIG_FILE, 0o600)  # token readable only by you
    except OSError:
        pass


def public_config():
    c = load_config()
    return {
        "domain": c.get("domain", ""),
        "hasToken": bool(c.get("token")),
        "apiVersion": c.get("apiVersion", DEFAULT_API_VERSION),
        "locationId": c.get("locationId", ""),
        "shopName": c.get("shopName", ""),
    }


def clean_domain(d):
    d = (d or "").strip().lower()
    d = re.sub(r"^https?://", "", d).split("/")[0]
    if d and "." not in d:
        d += ".myshopify.com"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.myshopify\.com", d):
        raise ValueError("Use your store's .myshopify.com address, e.g. sweet-mouthful-mixes.myshopify.com")
    return d


# ------------------------------------------------------------------ Shopify

class ShopifyError(Exception):
    pass


def gql(query, variables=None, cfg=None):
    cfg = cfg or load_config()
    if not cfg.get("domain") or not cfg.get("token"):
        raise ShopifyError("Connect your store first (Settings).")
    version = cfg.get("apiVersion") or DEFAULT_API_VERSION
    base = API_BASE_OVERRIDE or f"https://{cfg['domain']}"
    url = f"{base}/admin/api/{version}/graphql.json"
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    for attempt in range(6):
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Shopify-Access-Token": cfg["token"]})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 + attempt)
                continue
            msg = {401: "Shopify rejected the access token. Check it in Settings.",
                   403: "The token is missing a permission (scope). See README for the list.",
                   404: "Store or API version not found. Check the store address and API version."}.get(e.code)
            raise ShopifyError(msg or f"Shopify error {e.code}")
        except urllib.error.URLError as e:
            raise ShopifyError(f"Couldn't reach Shopify: {e.reason}")
        errs = data.get("errors")
        if errs:
            text = "; ".join(e.get("message", str(e)) if isinstance(e, dict) else str(e) for e in errs)
            if "THROTTLED" in json.dumps(errs) or "Throttled" in text:
                time.sleep(2 + attempt)
                continue
            raise ShopifyError(text[:400])
        return data.get("data") or {}
    raise ShopifyError("Shopify kept saying 'slow down'. Try again in a minute.")


PRODUCTS_Q = """
query($cursor: String) {
  products(first: 50, after: $cursor, sortKey: TITLE) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id title handle status totalInventory
      variants(first: 20) { nodes { id title sku inventoryQuantity inventoryItem { id tracked } } }
    }
  }
}"""

LOCATIONS_Q = "query { locations(first: 25) { nodes { id name isActive } } }"
SHOP_Q = "query { shop { name myshopifyDomain } }"

STATUS_M = """
mutation($product: ProductUpdateInput!) {
  productUpdate(product: $product) { product { id status } userErrors { field message } }
}"""

LEVEL_Q = """
query($id: ID!, $loc: ID!) {
  inventoryItem(id: $id) { id tracked inventoryLevel(locationId: $loc) { quantities(names: ["available"]) { name quantity } } }
}"""

SET_QTY_M = """
mutation($input: InventorySetQuantitiesInput!) {
  inventorySetQuantities(input: $input) { inventoryAdjustmentGroup { id } userErrors { field message } }
}"""


def sync_products(job_id):
    try:
        out, cursor, page = [], None, 0
        while True:
            d = gql(PRODUCTS_Q, {"cursor": cursor})
            p = d["products"]
            for n in p["nodes"]:
                out.append({
                    "id": n["id"], "title": n["title"], "handle": n["handle"], "status": n["status"],
                    "inventory": n.get("totalInventory"),
                    "variants": [{"id": v["id"], "title": v["title"], "sku": v.get("sku") or "",
                                  "qty": v.get("inventoryQuantity"),
                                  "itemId": (v.get("inventoryItem") or {}).get("id"),
                                  "tracked": (v.get("inventoryItem") or {}).get("tracked", False)}
                                 for v in n["variants"]["nodes"]],
                })
            page += 1
            update(job_id, status="syncing", progress=len(out), note=f"{len(out)} products loaded")
            if not p["pageInfo"]["hasNextPage"]:
                break
            cursor = p["pageInfo"]["endCursor"]
        STATE["products"] = out
        STATE["synced_at"] = datetime.now().isoformat(timespec="seconds")
        CACHE_FILE.write_text(json.dumps({"synced_at": STATE["synced_at"], "products": out}))
        update(job_id, status="done", count=len(out))
    except Exception as e:
        update(job_id, status="error", error=str(e)[:400])


def load_cache():
    try:
        d = json.loads(CACHE_FILE.read_text())
        STATE["products"], STATE["synced_at"] = d["products"], d["synced_at"]
    except (FileNotFoundError, ValueError, KeyError):
        pass


# ------------------------------------------------------------------ parsing & matching

SOLD = re.compile(r"\b(sold\s*out|out\s*of\s*stock|o\.?o\.?s|no\s*stock|none\s*left|ran\s*out|run\s*out|unavailable|not\s*available|finished|out)\b", re.I)
BACK = re.compile(r"\b(back\s*in\s*stock|back\s*in|restock(?:ed)?|in\s*stock|arrived|now\s*available|available|back)\b", re.I)
QTY = re.compile(r"(?:\bx\s*(\d{1,5})\b|\b(\d{1,5})\s*(?:x|pcs|bags|units|boxes|tubs)\b|\bqty[:\s]*(\d{1,5})\b|\((\d{1,5})\))", re.I)
STOP = {"the", "a", "an", "of", "and", "bag", "bags", "pcs", "x", "just", "sweets", "sweet"}


def norm_tokens(s):
    s = s.lower().replace("&", " and ").replace("’", "'")
    s = re.sub(r"'s\b", "s", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    toks = [t for t in s.split() if t not in STOP and not re.fullmatch(r"\d+(g|kg|ml)?", t)]
    return toks


def score(q_toks, p_toks):
    if not q_toks or not p_toks:
        return 0.0
    a, b = " ".join(q_toks), " ".join(p_toks)
    if a == b:
        return 1.0
    qs, ps = set(q_toks), set(p_toks)
    jac = len(qs & ps) / len(qs | ps)
    seq = SequenceMatcher(None, a, b).ratio()
    contain = 0.0
    if qs <= ps or ps <= qs:
        short = min(len(qs), len(ps))
        contain = 0.9 if short >= 2 else 0.78
    return round(max(seq, jac, contain), 3)


def parse_lines(text, default_action):
    """Turn pasted text or CSV into [{line, name, sku, action, qty}]."""
    text = (text or "").strip()
    rows = []
    first = text.splitlines()[0].lower() if text else ""
    if "," in first and re.search(r"\b(sku|title|name|product)\b", first):
        reader = csv.DictReader(io.StringIO(text))
        for r in reader:
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
            name = r.get("title") or r.get("name") or r.get("product") or ""
            sku = r.get("sku", "")
            act_txt = r.get("action") or r.get("status") or ""
            action = "soldout" if SOLD.search(act_txt) else "restock" if BACK.search(act_txt) else default_action
            qty_txt = r.get("qty") or r.get("quantity") or ""
            qty = int(qty_txt) if qty_txt.isdigit() else None
            if name or sku:
                rows.append({"line": ", ".join(x for x in (sku, name, act_txt, qty_txt) if x), "name": name, "sku": sku, "action": action, "qty": qty})
        return rows
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        s = re.sub(r"^[\s\-–—•*✅❌🔴🟢>]+", "", line)
        action = default_action
        if SOLD.search(s):
            action = "soldout"
            s = SOLD.sub(" ", s)
        elif BACK.search(s):
            action = "restock"
            s = BACK.sub(" ", s)
        qty = None
        m = QTY.search(s)
        if m:
            qty = int(next(g for g in m.groups() if g))
            s = QTY.sub(" ", s)
        name = re.sub(r"\s{2,}", " ", re.sub(r"[:;\-–—,.!]+\s*$|^[:;\-–—,.\s]+", "", s.strip())).strip(" -–:,")
        if name:
            rows.append({"line": line, "name": name, "sku": "", "action": action, "qty": qty})
    return rows


def match_rows(rows):
    prods = STATE["products"]
    ptoks = [(p, norm_tokens(p["title"])) for p in prods]
    sku_map = {}
    for p in prods:
        for v in p["variants"]:
            if v["sku"]:
                sku_map.setdefault(v["sku"].lower(), p)
    out = []
    for r in rows:
        cands = []
        if r.get("sku") and r["sku"].lower() in sku_map:
            p = sku_map[r["sku"].lower()]
            cands = [(1.0, p)]
        else:
            q = norm_tokens(r["name"])
            scored = sorted(((score(q, t), p) for p, t in ptoks), key=lambda x: -x[0])
            best = scored[0][0] if scored else 0
            floor = max(0.72, best - 0.08)
            cands = [(s, p) for s, p in scored if s >= floor][:6]
            suggestions = [(s, p) for s, p in scored[:5] if s < floor and s >= 0.45]
        out.append({
            **r,
            "matches": [{"id": p["id"], "title": p["title"], "status": p["status"], "inventory": p["inventory"],
                         "score": s, "checked": s >= 0.85} for s, p in cands],
            "suggestions": [] if r.get("sku") and cands else [{"id": p["id"], "title": p["title"], "score": s} for s, p in (suggestions if not cands else [])],
        })
    return out


# ------------------------------------------------------------------ apply & undo

def update(job_id, **kw):
    with LOCK:
        JOBS[job_id].update(kw)


def find_product(pid):
    return next((p for p in STATE["products"] if p["id"] == pid), None)


def get_available(item_id, loc):
    d = gql(LEVEL_Q, {"id": item_id, "loc": loc})
    lvl = ((d.get("inventoryItem") or {}).get("inventoryLevel"))
    if not lvl:
        return None
    q = next((x["quantity"] for x in lvl["quantities"] if x["name"] == "available"), None)
    return q


def set_available(item_id, loc, qty, current):
    base = {"name": "available", "reason": "restock" if qty > (current or 0) else "correction"}
    attempts = [
        {**base, "ignoreCompareQuantity": True, "quantities": [{"inventoryItemId": item_id, "locationId": loc, "quantity": qty}]},
        {**base, "quantities": [{"inventoryItemId": item_id, "locationId": loc, "quantity": qty, "changeFromQuantity": current}]},
        {**base, "quantities": [{"inventoryItemId": item_id, "locationId": loc, "quantity": qty, "compareQuantity": current}]},
    ]
    last = None
    for inp in attempts:  # newer API versions renamed the compare field; try each shape
        try:
            d = gql(SET_QTY_M, {"input": inp})
        except ShopifyError as e:
            last = e
            if re.search(r"ignoreCompareQuantity|changeFromQuantity|compareQuantity|not defined|invalid value", str(e), re.I):
                continue
            raise
        errs = d["inventorySetQuantities"]["userErrors"]
        if errs:
            raise ShopifyError("; ".join(e["message"] for e in errs))
        return
    raise last or ShopifyError("Couldn't set stock")


def set_status(pid, status):
    d = gql(STATUS_M, {"product": {"id": pid, "status": status}})
    errs = d["productUpdate"]["userErrors"]
    if errs:
        raise ShopifyError("; ".join(e["message"] for e in errs))


def run_apply(job_id, changes, opts):
    cfg = load_config()
    loc = opts.get("locationId") or cfg.get("locationId")
    sold_mode = opts.get("soldOut", "draft")          # draft | zero | both
    restock_activate = opts.get("restockActivate", True)
    default_qty = opts.get("restockQty")
    # one entry per product; the later line wins if a product appears twice
    plan = {}
    for c in changes:
        p = find_product(c.get("productId"))
        if p and c.get("action") in ("restock", "soldout"):
            plan[p["id"]] = (p, c)
    total = len(plan)
    log = {"id": job_id, "at": datetime.now().isoformat(timespec="seconds"), "shop": cfg.get("domain"),
           "location": loc, "options": opts, "entries": [], "undone": False}
    try:
        for i, (pid, (p, c)) in enumerate(plan.items(), 1):
            entry = {"productId": pid, "title": p["title"], "action": c["action"], "line": c.get("line", ""),
                     "before": {"status": p["status"], "qty": {}}, "after": {"status": p["status"], "qty": {}}, "done": [], "error": None}
            try:
                want_status = None
                want_qty = None
                if c["action"] == "restock":
                    if restock_activate and p["status"] != "ACTIVE":
                        want_status = "ACTIVE"
                    q = c.get("qty") if c.get("qty") is not None else default_qty
                    want_qty = int(q) if q not in (None, "") else None
                else:
                    if sold_mode in ("draft", "both") and p["status"] != "DRAFT":
                        want_status = "DRAFT"
                    if sold_mode in ("zero", "both"):
                        want_qty = 0
                if want_qty is not None:
                    if not loc:
                        raise ShopifyError("Pick a stock location in Settings to change stock numbers")
                    for v in p["variants"]:
                        if not v.get("itemId") or not v.get("tracked"):
                            entry["done"].append(f"{v['title']}: stock not tracked, skipped")
                            continue
                        cur = get_available(v["itemId"], loc)
                        if cur is None:
                            entry["done"].append(f"{v['title']}: not stocked at this location, skipped")
                            continue
                        entry["before"]["qty"][v["itemId"]] = cur
                        if cur != want_qty:
                            set_available(v["itemId"], loc, want_qty, cur)
                            entry["done"].append(f"stock {cur} → {want_qty}" + ("" if len(p["variants"]) == 1 else f" ({v['title']})"))
                        entry["after"]["qty"][v["itemId"]] = want_qty
                        v["qty"] = want_qty
                if want_status:
                    set_status(pid, want_status)
                    entry["done"].append(f"{p['status'].title()} → {want_status.title()}")
                    p["status"] = want_status
                    entry["after"]["status"] = want_status
                if not entry["done"]:
                    entry["done"].append("Already up to date")
            except ShopifyError as e:
                entry["error"] = str(e)
            log["entries"].append(entry)
            update(job_id, status="applying", progress=round(i / max(total, 1) * 100, 1))
        (LOGS / f"{job_id}.json").write_text(json.dumps(log, indent=2))
        CACHE_FILE.write_text(json.dumps({"synced_at": STATE["synced_at"], "products": STATE["products"]}))
        update(job_id, status="done", progress=100, entries=log["entries"])
    except Exception as e:
        (LOGS / f"{job_id}.json").write_text(json.dumps(log, indent=2))
        update(job_id, status="error", error=str(e)[:400], entries=log["entries"])


def run_undo(job_id, run_id):
    path = LOGS / f"{run_id}.json"
    try:
        log = json.loads(path.read_text())
        if log.get("undone"):
            return update(job_id, status="error", error="That run was already undone")
        loc = log.get("location")
        results = []
        entries = [e for e in log["entries"] if not e.get("error")]
        for i, e in enumerate(entries, 1):
            res = {"title": e["title"], "done": [], "error": None}
            try:
                for item_id, before in e["before"]["qty"].items():
                    after = e["after"]["qty"].get(item_id)
                    if after is not None and after != before:
                        cur = get_available(item_id, loc)
                        set_available(item_id, loc, before, cur)
                        res["done"].append(f"stock back to {before}")
                if e["after"]["status"] != e["before"]["status"]:
                    set_status(e["productId"], e["before"]["status"])
                    p = find_product(e["productId"])
                    if p:
                        p["status"] = e["before"]["status"]
                    res["done"].append(f"status back to {e['before']['status'].title()}")
                if not res["done"]:
                    res["done"].append("Nothing to undo")
            except ShopifyError as ex:
                res["error"] = str(ex)
            results.append(res)
            update(job_id, status="undoing", progress=round(i / max(len(entries), 1) * 100, 1))
        log["undone"] = datetime.now().isoformat(timespec="seconds")
        path.write_text(json.dumps(log, indent=2))
        update(job_id, status="done", progress=100, entries=results)
    except FileNotFoundError:
        update(job_id, status="error", error="Run not found")
    except Exception as ex:
        update(job_id, status="error", error=str(ex)[:400])


def list_runs():
    runs = []
    for f in sorted(LOGS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
        try:
            d = json.loads(f.read_text())
        except ValueError:
            continue
        runs.append({"id": d["id"], "at": d["at"], "undone": d.get("undone"),
                     "count": len(d["entries"]), "errors": sum(1 for e in d["entries"] if e.get("error")),
                     "restocked": sum(1 for e in d["entries"] if e["action"] == "restock"),
                     "soldout": sum(1 for e in d["entries"] if e["action"] == "soldout")})
    return runs


# ------------------------------------------------------------------ web server

def start_job(target, *args):
    job_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    with LOCK:
        JOBS[job_id] = {"id": job_id, "status": "queued", "progress": 0, "error": None}
    threading.Thread(target=target, args=(job_id, *args), daemon=True).start()
    return job_id


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/config":
            self.send_json({**public_config(), "productCount": len(STATE["products"]), "syncedAt": STATE["synced_at"]})
        elif path == "/api/locations":
            try:
                d = gql(LOCATIONS_Q)
                self.send_json([l for l in d["locations"]["nodes"] if l.get("isActive", True)])
            except ShopifyError as e:
                self.send_json({"error": str(e)}, 400)
        elif path == "/api/products":
            self.send_json([{"id": p["id"], "title": p["title"], "status": p["status"]} for p in STATE["products"]])
        elif path == "/api/runs":
            self.send_json(list_runs())
        elif path.startswith("/api/jobs/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            self.send_json(job if job else {"error": "Not found"}, 200 if job else 404)
        else:
            self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5_000_000:
            return self.send_json({"error": "Too large"}, 400)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self.send_json({"error": "Bad request"}, 400)

        if path == "/api/config":
            try:
                cfg = load_config()
                if "domain" in data:
                    cfg["domain"] = clean_domain(data["domain"])
                if data.get("token"):
                    cfg["token"] = data["token"].strip()
                if data.get("apiVersion"):
                    if not re.fullmatch(r"\d{4}-\d{2}|unstable", data["apiVersion"].strip()):
                        raise ValueError("API version looks like 2026-10")
                    cfg["apiVersion"] = data["apiVersion"].strip()
                if "locationId" in data:
                    cfg["locationId"] = data["locationId"]
                if data.get("test", True) and cfg.get("token"):
                    shop = gql(SHOP_Q, cfg=cfg)["shop"]
                    cfg["shopName"] = shop["name"]
                save_config(cfg)
                self.send_json(public_config())
            except (ValueError, ShopifyError) as e:
                self.send_json({"error": str(e)}, 400)
        elif path == "/api/sync":
            self.send_json({"id": start_job(sync_products)})
        elif path == "/api/match":
            if not STATE["products"]:
                return self.send_json({"error": "Load your products first (Sync products)."}, 400)
            rows = parse_lines(str(data.get("text", ""))[:200_000], "soldout" if data.get("mode") == "soldout" else "restock")
            if not rows:
                return self.send_json({"error": "Nothing to match. Paste one product per line."}, 400)
            self.send_json(match_rows(rows[:500]))
        elif path == "/api/apply":
            changes = data.get("changes") or []
            if not changes:
                return self.send_json({"error": "Nothing selected"}, 400)
            self.send_json({"id": start_job(run_apply, changes, data.get("options") or {})})
        elif path == "/api/undo":
            rid = str(data.get("runId", ""))
            if not re.fullmatch(r"[0-9-]+[a-f0-9]{4}", rid):
                return self.send_json({"error": "Bad run id"}, 400)
            self.send_json({"id": start_job(run_undo, rid)})
        else:
            self.send_json({"error": "Not found"}, 404)


def main():
    load_cache()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}"
    print(f"Stockroom is running at {url}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBye!")


if __name__ == "__main__":
    main()
