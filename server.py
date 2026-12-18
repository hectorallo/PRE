"""Comparador de precios de supermercados (Argentina).

Consulta en paralelo:
  - Tiendas VTEX (Carrefour, Jumbo, Disco, Vea, Día, ChangoMás, Toledo), por
    código de barras (EAN) o por nombre.
  - Coto Digital, que usa el buscador Constructor.io (necesita COTO_KEY).

Agrupa los resultados por producto (mismo EAN) para poder comparar.

Uso:  python server.py   ->  http://localhost:8000
"""
import concurrent.futures as cf
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import quote

import requests
from cachetools import TTLCache
from flask import Flask, Response, jsonify, request, send_from_directory
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("comparador")

# ---------- configuración ----------

STORES = {
    "Carrefour": "https://www.carrefour.com.ar",
    "Jumbo": "https://www.jumbo.com.ar",
    "Disco": "https://www.disco.com.ar",
    "Vea": "https://www.vea.com.ar",
    "Día": "https://diaonline.supermercadosdia.com.ar",
    "ChangoMás": "https://www.masonline.com.ar",
    "Toledo": "https://www.toledodigital.com.ar",
}

def _clean_key(raw):
    k = (raw or "").strip().strip("\"'")
    if k.lower().startswith("key="):
        k = k[4:]
    return k.split("&")[0].strip()

COTO_KEY = _clean_key(os.environ.get("COTO_KEY"))
COTO_STORE_ID = os.environ.get("COTO_STORE_ID", "238").strip()
COTO_API = "https://ac.cnstrc.com"
COTO_SITE = "https://www.cotodigital.com.ar/sitios/cdigi/productos/"
COTO_CLIENT_ID = str(uuid.uuid4())

VERSION = os.environ.get("APP_VERSION", "2026-12-18-b")

TIMEOUT = (4, 8)           # (connect, read) por pedido
SEARCH_DEADLINE = 20       # segundos máximos para toda la búsqueda
CACHE_TTL = 600            # 10 minutos
CACHE_MAX = 512
MAX_PER_STORE = 8
RATE_LIMIT = 30            # consultas
RATE_WINDOW = 60           # por minuto, por IP

# ---------- sesión por hilo (requests.Session no es thread-safe) ----------

_local = threading.local()

def get_session():
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        retry = Retry(
            total=1, backoff_factor=0.3,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
            respect_retry_after_header=True,
        )
        s.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=16))
        s.headers.update({
            "User-Agent": "comparador-precios/1.2 (+https://github.com/hectorallo/comparador-precios)",
            "Accept": "application/json",
        })
        _local.session = s
    return s

app = Flask(__name__, static_folder="static")
_cache = TTLCache(maxsize=CACHE_MAX, ttl=CACHE_TTL)

# rate limit simple por IP
_hits = defaultdict(deque)
def rate_ok(ip, limit=RATE_LIMIT, window=RATE_WINDOW):
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True

# ---------- utilidades ----------

def is_ean(q):
    return q.isdigit() and len(q) in (8, 12, 13, 14)

def canon(ean):
    return str(ean or "").strip().lstrip("0") or None

def _s(v):
    if v is None or isinstance(v, (dict, list)):
        return ""
    return str(v).strip()

UNIT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kgs?|grs?|g|lts?|l|ml|cc)\b", re.I)

def unit_price(name, price):
    m = UNIT_RE.search(name or "")
    if not m or not price:
        return None
    qty = float(m.group(1).replace(",", "."))
    unit = m.group(2).lower()
    if unit.startswith("k"):
        base = "kg"
    elif unit.startswith("g"):
        base, qty = "kg", qty / 1000
    elif unit in ("ml", "cc"):
        base, qty = "L", qty / 1000
    else:
        base = "L"
    if qty <= 0:
        return None
    return {"value": round(price / qty, 2), "per": base}

def _num(v):
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = re.sub(r"[^\d.,-]", "", v)
        if "," in s:
            s = s.replace(".", "").replace(",", ".")
        try:
            return float(s)
        except ValueError:
            return None
    return None

def _as_list(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    if isinstance(v, dict):
        return [v]
    return v if isinstance(v, list) else []

# ---------- tiendas VTEX ----------

def parse_products(store, base, data, wanted_ean=None):
    out = []
    for p in data or []:
        best = None
        for item in p.get("items", []):
            ean = _s(item.get("ean")) or None
            if wanted_ean and ean and canon(ean) != canon(wanted_ean):
                continue
            sellers = item.get("sellers") or []
            offer = (sellers[0].get("commertialOffer") or {}) if sellers else {}
            price = offer.get("Price") or 0
            if not price:
                continue
            in_stock = (offer.get("AvailableQuantity") or 0) > 0
            if best is None:
                best = (price, item, ean, offer, in_stock)
            else:
                b_price, _, _, _, b_stock = best
                if (in_stock and not b_stock) or (in_stock == b_stock and price < b_price):
                    best = (price, item, ean, offer, in_stock)
        if not best:
            continue
        price, item, ean, offer, in_stock = best
        images = item.get("images") or []
        link = p.get("link") or ""
        if link.startswith("/"):
            link = base + link
        elif not link and p.get("linkText"):
            link = f"{base}/{p['linkText']}/p"
        name = p.get("productName") or item.get("name") or ""
        list_price = offer.get("ListPrice") or price
        # Jumbo/Disco/Vea a veces mandan un ListPrice sin sentido (100 veces más caro):
        # si no es un descuento creíble, se ignora.
        if not (price <= list_price <= price * 3):
            list_price = price
        out.append({
            "store": store,
            "ean": ean,
            "name": name,
            "brand": p.get("brand"),
            "image": images[0].get("imageUrl") if images else None,
            "price": round(float(price), 2),
            "list_price": round(float(list_price), 2),
            "in_stock": in_stock,
            "url": link or base,
            "promo": None,
            "multi": None,
            "unit_price": unit_price(name, float(price)),
        })
    return out

def _vtex_get(base, params, path_term=None):
    url = f"{base}/api/catalog_system/pub/products/search"
    if path_term:
        url += "/" + quote(path_term, safe="")
    return get_session().get(url, params=params, timeout=TIMEOUT)

def _reason(r):
    try:
        j = r.json()
        msg = (j.get("message") or j.get("Message") or j.get("error") or r.text) if isinstance(j, dict) else r.text
    except ValueError:
        msg = r.text
    return " ".join(str(msg).split())[:90]

def _vtex_try(base, attempts):
    first = None
    for params, term in attempts:
        r = _vtex_get(base, params, term)
        if r.status_code in (200, 206):
            return r.json()
        if first is None:
            first = f"la tienda respondió con error {r.status_code}: {_reason(r)}"
        if r.status_code != 400:
            break
    raise RuntimeError(first)

def _name_attempts(q):
    rng = {"_from": 0, "_to": MAX_PER_STORE - 1}
    return [({"ft": q, **rng}, None), ({"ft": q}, None), (rng, q)]

def fetch_store(store, base, q, by_ean):
    if not by_ean:
        return parse_products(store, base, _vtex_try(base, _name_attempts(q)), None)
    variants = [q]
    if len(q) == 14 and q.startswith("0"):
        variants.append(q[1:])
    if len(q) == 12:
        variants.append("0" + q)
    for v in variants:
        data = _vtex_try(base, [({"fq": f"alternateIds_Ean:{v}"}, None), ({"ft": v}, None)])
        found = parse_products(store, base, data, q)
        if found:
            return found
    return []

# ---------- Coto (Constructor.io) ----------

def _coto_request(term, per_page):
    if not COTO_KEY:
        raise RuntimeError("falta configurar COTO_KEY (ver README)")
    base = {"key": COTO_KEY, "num_results_per_page": per_page, "page": 1}
    attempts = [
        {**base, "i": COTO_CLIENT_ID, "s": 1, "c": "ciojs-client-2.35.2"},
        {**base, "i": COTO_CLIENT_ID},
        {"key": COTO_KEY, "num_results_per_page": per_page},
    ]
    headers = {"Referer": "https://www.cotodigital.com.ar/", "Origin": "https://www.cotodigital.com.ar"}
    url = f"{COTO_API}/search/{quote(term, safe='')}"
    first_problem = None
    for params in attempts:
        r = get_session().get(url, params=params, headers=headers, timeout=TIMEOUT)
        if r.status_code == 200:
            return (r.json().get("response") or {}).get("results") or []
        if r.status_code in (401, 403):
            raise RuntimeError("Coto rechazó la clave; revisá COTO_KEY")
        if first_problem is None:
            try:
                msg = r.json().get("message") or r.text
            except ValueError:
                msg = r.text
            first_problem = f"Coto respondió con error {r.status_code}: {str(msg).strip()[:100]}"
        if r.status_code != 400:
            break
    raise RuntimeError(first_problem)

def _coto_price(data):
    entries = [e for e in _as_list(data.get("price")) if isinstance(e, dict)]
    chosen = next((e for e in entries if str(e.get("store")) == COTO_STORE_ID), None)
    if chosen is None and entries:
        return None
    if chosen:
        for k in ("listPrice", "list_price", "price_list"):
            v = _num(chosen.get(k))
            if v:
                return v
    return _num(data.get("product_list_price"))

def _coto_available(data):
    val = data.get("store_availability")
    if val is None:
        return True
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except ValueError:
            pass
    text = val if isinstance(val, str) else json.dumps(val)
    if text.strip() in ("", "[]", "{}", "null"):
        return False
    return re.search(r"(?<!\d)" + re.escape(COTO_STORE_ID) + r"(?!\d)", text) is not None

def _coto_promo(data):
    for d in _as_list(data.get("discounts")):
        if isinstance(d, dict):
            text = d.get("discountText") or d.get("discount_text")
            if text:
                return str(text)
    return None

def coto_discount(text, price):
    """Interpreta el texto de la promo de Coto.

    Devuelve (precio_unitario_con_descuento, oferta_llevando_varios):
      - "25%Dto"              -> el precio de 1 unidad baja: (5234.25, None)
      - "70% 2da", "2do al 70%" -> llevando 2, cada una sale el promedio
      - "2x1", "3x2"          -> llevando N, cada una sale price*M/N
    Lo que no se entiende se deja como está (solo se muestra el texto).
    """
    t = (text or "").lower().replace(",", ".")
    if not price or not t:
        return None, None
    m = re.search(r"(\d+)\s*x\s*(\d+)", t)
    if m:
        n, pay = int(m.group(1)), int(m.group(2))
        if n > pay > 0:
            return None, {"price": round(price * pay / n, 2), "qty": n}
        return None, None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", t)
    if not m:
        return None, None
    pct = float(m.group(1))
    if not 0 < pct < 100:
        return None, None
    if re.search(r"2\s*(da|do|°|º)|segund", t):          # descuento en la 2da unidad
        return None, {"price": round(price * (1 - pct / 200), 2), "qty": 2}
    m3 = re.search(r"(\d)\s*(ra|ro|ta|to|°|º)\b", t)    # ej. "80% 3ra"
    if m3 and int(m3.group(1)) > 2:
        n = int(m3.group(1))
        return None, {"price": round(price * (1 - pct / 100 / n), 2), "qty": n}
    return round(price * (1 - pct / 100), 2), None

def parse_coto(results, wanted_ean=None):
    out = []
    for item in results:
        data = item.get("data") or {}
        ean = _s(data.get("product_main_ean")) or None
        if wanted_ean and canon(ean) != canon(wanted_ean):
            continue
        price = _coto_price(data)
        if not price:
            continue
        name = (_s(item.get("value")) or _s(data.get("sku_display_name"))
                or _s(data.get("sku_description")))
        url = _s(data.get("url"))
        url = url if url.startswith("http") else COTO_SITE + url.lstrip("/")
        promo = _coto_promo(data)
        regular = round(price, 2)
        single, multi = coto_discount(promo, regular)
        final = single or regular    # con "25%Dto" el precio a comparar es el rebajado
        out.append({
            "store": "Coto",
            "ean": ean,
            "name": name,
            "brand": _s(data.get("product_brand")) or None,
            "image": _s(data.get("product_large_image_url")) or _s(data.get("image_url")) or None,
            "price": final,
            "list_price": regular,
            "in_stock": _coto_available(data),
            "url": url or COTO_SITE,
            "promo": promo,
            "multi": multi,
            "unit_price": unit_price(name, final),
        })
    return out

def fetch_coto(q, by_ean):
    if not by_ean:
        return parse_coto(_coto_request(q, MAX_PER_STORE))
    for term in dict.fromkeys([q, q.zfill(14)]):
        found = parse_coto(_coto_request(term, 20), wanted_ean=q)
        if found:
            return found[:1]
    return []

# ---------- agrupar y buscar ----------

def group_products(results):
    groups = {}
    for r in results:
        key = canon(r["ean"]) or f"{r['store']}::{r['name']}"
        g = groups.setdefault(key, {
            "ean": r["ean"], "name": r["name"], "brand": r["brand"],
            "image": r["image"], "offers": [],
        })
        if not g["image"] and r["image"]:
            g["image"] = r["image"]
        if r["ean"] and (not g["ean"] or len(r["ean"]) < len(g["ean"])):
            g["ean"] = r["ean"]
        g["offers"].append({k: r[k] for k in (
            "store", "price", "list_price", "in_stock", "url", "promo", "multi", "unit_price")})
    out = []
    for g in groups.values():
        g["offers"].sort(key=lambda o: (not o["in_stock"], o["price"]))
        in_stock = [o for o in g["offers"] if o["in_stock"]]
        best = in_stock[0] if in_stock else None
        worst = in_stock[-1] if in_stock else None
        g["best_store"] = best["store"] if best else None
        g["savings_pct"] = (
            round((1 - best["price"] / worst["price"]) * 100, 1)
            if best and worst and len(in_stock) > 1 and worst["price"] else 0
        )
        out.append(g)
    out.sort(key=lambda g: (-len(g["offers"]), g["offers"][0]["price"]))
    return out

def search(q):
    by_ean = is_ean(q)
    key = (q.lower(), by_ean)
    hit = _cache.get(key)
    if hit:
        return {**hit, "cached": True}

    jobs = {s: (fetch_store, (s, b, q, by_ean)) for s, b in STORES.items()}
    jobs["Coto"] = (lambda: fetch_coto(q, by_ean), ())

    stores_status, results = [], []
    ex = cf.ThreadPoolExecutor(max_workers=len(jobs))
    futs = {ex.submit(fn, *args): s for s, (fn, args) in jobs.items()}
    done = set()
    try:
        # Si una tienda tarda demasiado, respondemos igual con las demás
        # (antes una sola tienda lenta dejaba la búsqueda colgada).
        for fut in cf.as_completed(futs, timeout=SEARCH_DEADLINE):
            done.add(fut)
            s = futs[fut]
            try:
                res = fut.result()
                results.extend(res)
                stores_status.append({"store": s, "ok": True, "count": len(res)})
            except Exception as e:
                log.warning("tienda %s falló: %s", s, e)
                stores_status.append({"store": s, "ok": False, "error": str(e)[:140]})
    except cf.TimeoutError:
        for fut, s in futs.items():
            if fut not in done:
                log.warning("tienda %s no respondió a tiempo", s)
                stores_status.append({"store": s, "ok": False, "error": "no respondió a tiempo"})
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    stores_status.sort(key=lambda s: s["store"])

    payload = {
        "query": q,
        "mode": "ean" if by_ean else "name",
        "products": group_products(results),
        "stores": stores_status,
        "cached": False,
    }
    timed_out = any(s.get("error") == "no respondió a tiempo" for s in stores_status)
    if any(s["ok"] for s in stores_status) and not timed_out:
        _cache[key] = {k: v for k, v in payload.items() if k != "cached"}
    return payload

# ---------- rutas ----------

@app.get("/api/search")
def api_search():
    ip = (request.headers.get("X-Forwarded-For", request.remote_addr or "")
          .split(",")[0].strip())
    if not rate_ok(ip):
        return jsonify(error="Demasiadas consultas, esperá un momento."), 429
    q = re.sub(r"\s+", " ", request.args.get("q", "")).strip()
    if len(q) < 2:
        return jsonify(error="Escribí al menos 2 letras o un código de barras."), 400
    return jsonify(search(q))

@app.get("/api/version")
def api_version():
    return jsonify(version=VERSION, coto_key_cargada=bool(COTO_KEY))

@app.get("/api/health")
def api_health():
    return jsonify(ok=True)

@app.get("/api/debug/tienda")
def api_debug_tienda():
    if os.environ.get("DEBUG_COTO") != "1":
        return jsonify(error="desactivado"), 404
    store = request.args.get("store", "Jumbo")
    q = request.args.get("q", "leche")
    base = STORES.get(store)
    if not base:
        return Response("Tiendas: " + ", ".join(STORES), status=400, mimetype="text/plain; charset=utf-8")
    lines = [f"Tienda: {store} | búsqueda: {q}", ""]
    for params, term in _name_attempts(q):
        try:
            r = _vtex_get(base, params, term)
            lines.append(f"{r.status_code} {r.url}")
            lines.append("   " + " ".join(r.text.split())[:240])
        except Exception as e:
            lines.append(f"ERROR de conexión: {e}")
    return Response("\n".join(lines), mimetype="text/plain; charset=utf-8")

@app.get("/api/debug/coto")
def api_debug_coto():
    if os.environ.get("DEBUG_COTO") != "1":
        return jsonify(error="desactivado"), 404
    q = request.args.get("q", "leche")
    try:
        raw = _coto_request(q, 12)
    except Exception as e:
        return Response("Error: " + str(e), status=502, mimetype="text/plain; charset=utf-8")
    lines = [f"Búsqueda: {q} | sucursal de referencia: {COTO_STORE_ID} | resultados: {len(raw)}", ""]
    for it in raw[:12]:
        d = it.get("data") or {}
        entries = [e for e in _as_list(d.get("price")) if isinstance(e, dict)]
        mine = next((e for e in entries if str(e.get("store")) == COTO_STORE_ID), None)
        lines.append(json.dumps({
            "nombre": it.get("value"),
            "ean": d.get("product_main_ean"),
            "precio_app": _coto_price(d),
            "en_sucursal": ({k: mine.get(k) for k in ("listPrice", "formatPrice", "priceWithoutTax")}
                            if mine else "NO ESTÁ EN ESA SUCURSAL"),
            "precios_distintos": sorted({e.get("listPrice") for e in entries if e.get("listPrice") is not None}, key=str),
            "stock_app": _coto_available(d),
            "stock_crudo": str(d.get("store_availability"))[:120],
            "formato": [d.get("product_format"), d.get("product_format_quantity"), d.get("product_unit_of_measure")],
            "descuentos": d.get("discounts"),
        }, ensure_ascii=False))
    return Response("\n".join(lines), mimetype="text/plain; charset=utf-8")

@app.get("/favicon.ico")
def favicon():
    return send_from_directory(Path(app.static_folder), "icon.svg", mimetype="image/svg+xml")

@app.errorhandler(Exception)
def on_error(e):
    code = getattr(e, "code", 500)
    if not isinstance(code, int) or code >= 500:
        log.exception("error no manejado")
        code = 500
    if request.path.startswith("/api/"):
        return jsonify(error="Error del servidor, probá de nuevo."), code
    return Response("Error", status=code)

@app.get("/")
def index():
    return send_from_directory(Path(app.static_folder), "index.html")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), debug=False)