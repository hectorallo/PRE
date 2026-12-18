// Comparador de precios de supermercados (Argentina) — versión Cloudflare Workers.
// Consulta en paralelo las tiendas VTEX (Carrefour, Jumbo, Disco, Vea, Día, ChangoMás, Toledo)
// y Coto (Constructor.io, necesita la variable secreta COTO_KEY).
const STORES = {
  Carrefour: "https://www.carrefour.com.ar", Jumbo: "https://www.jumbo.com.ar",
  Disco: "https://www.disco.com.ar", Vea: "https://www.vea.com.ar",
  "Día": "https://diaonline.supermercadosdia.com.ar", "ChangoMás": "https://www.masonline.com.ar",
  Toledo: "https://www.toledodigital.com.ar",
};
const cleanKey = (raw) => { let k = (raw || "").trim().replace(/^["']+|["']+$/g, ""); if (/^key=/i.test(k)) k = k.slice(4); return k.split("&")[0].trim(); };
let COTO_KEY = "", COTO_STORE = "238";   // se cargan desde las variables del Worker en cada pedido
const COTO_API = "https://ac.cnstrc.com", COTO_SITE = "https://www.cotodigital.com.ar/sitios/cdigi/productos/";
let CLIENT_ID = null;   // se genera en el primer pedido (Cloudflare no permite hacerlo al cargar)
const MAX_PER_STORE = 8, TTL = 600000, CACHE_MAX = 256, SEARCH_DEADLINE = 20000;
const cache = new Map();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------- utilidades ----------
const isEan = (q) => /^\d+$/.test(q) && [8, 12, 13, 14].includes(q.length);
const canon = (e) => String(e ?? "").trim().replace(/^0+/, "") || null;
const s = (v) => (v == null || typeof v === "object") ? "" : String(v).trim();
const UNIT_RE = /(\d+(?:[.,]\d+)?)\s*(kgs?|grs?|g|lts?|l|ml|cc)\b/i;
function unitPrice(name, price) {
  const m = UNIT_RE.exec(name || "");
  if (!m || !price) return null;
  let qty = parseFloat(m[1].replace(",", ".")), per; const u = m[2].toLowerCase();
  if (u.startsWith("k")) per = "kg";
  else if (u.startsWith("g")) { per = "kg"; qty /= 1000; }
  else if (u === "ml" || u === "cc") { per = "L"; qty /= 1000; }
  else per = "L";
  return qty > 0 ? { value: Math.round((price / qty) * 100) / 100, per } : null;
}
function num(v) {
  if (typeof v === "number") return v;
  if (typeof v !== "string") return null;
  let t = v.replace(/[^\d.,-]/g, "");
  if (t.includes(",")) t = t.replace(/\./g, "").replace(",", ".");
  const n = parseFloat(t); return isNaN(n) ? null : n;
}
function asList(v) {
  if (typeof v === "string") { try { v = JSON.parse(v); } catch { return []; } }
  if (v && typeof v === "object" && !Array.isArray(v)) return [v];
  return Array.isArray(v) ? v : [];
}

// ---------- HTTP con reintentos (429/5xx) ----------
async function getJson(url, headers) {
  let last;
  for (let i = 0; i < 2; i++) {
    const ctl = new AbortController(), t = setTimeout(() => ctl.abort(), 9000);
    try {
      const r = await fetch(url, { headers: { Accept: "application/json", "User-Agent": "comparador-precios/2.0", ...headers }, signal: ctl.signal });
      if ([429, 500, 502, 503, 504].includes(r.status) && i < 1) { await sleep(300); continue; }
      const text = await r.text(); let json = null; try { json = JSON.parse(text); } catch {}
      return { status: r.status, json, text };
    } catch (e) { last = e; if (i < 1) await sleep(300); }
    finally { clearTimeout(t); }
  }
  throw last || new Error("sin conexión");
}
const reason = (r) => {
  const j = r.json; const msg = (j && typeof j === "object" && !Array.isArray(j)) ? (j.message || j.Message || j.error || r.text) : r.text;
  return String(msg).split(/\s+/).join(" ").slice(0, 90);
};

// ---------- tiendas VTEX ----------
function parseProducts(store, base, data, wanted) {
  const out = [];
  for (const p of data || []) {
    let best = null;
    for (const item of p.items || []) {
      const ean = s(item.ean) || null;
      if (wanted && ean && canon(ean) !== canon(wanted)) continue;
      const sellers = item.sellers || [];
      const offer = (sellers[0] && sellers[0].commertialOffer) || {};
      const price = offer.Price || 0; if (!price) continue;
      const inStock = (offer.AvailableQuantity || 0) > 0;
      if (!best || (inStock && !best.inStock) || (inStock === best.inStock && price < best.price)) best = { price, item, ean, offer, inStock };
    }
    if (!best) continue;
    const { price, item, ean, offer, inStock } = best;
    const imgs = item.images || []; let link = p.link || "";
    if (link.startsWith("/")) link = base + link; else if (!link && p.linkText) link = `${base}/${p.linkText}/p`;
    const name = p.productName || item.name || "";
    let listPrice = offer.ListPrice || price;
    // Jumbo/Disco/Vea a veces mandan un ListPrice sin sentido (100 veces más caro): se ignora.
    if (!(listPrice >= price && listPrice <= price * 3)) listPrice = price;
    out.push({ store, ean, name, brand: p.brand, image: imgs[0] ? imgs[0].imageUrl : null,
      price: Math.round(price * 100) / 100, list_price: Math.round(listPrice * 100) / 100,
      in_stock: inStock, url: link || base, promo: null, multi: null, unit_price: unitPrice(name, Number(price)) });
  }
  return out;
}
async function vtexTry(base, attempts) {
  let first = null;
  for (const [params, term] of attempts) {
    const url = `${base}/api/catalog_system/pub/products/search${term ? "/" + encodeURIComponent(term) : ""}?${new URLSearchParams(params)}`;
    const r = await getJson(url);
    if (r.status === 200 || r.status === 206) return r.json;
    if (first === null) first = `la tienda respondió con error ${r.status}: ${reason(r)}`;
    if (r.status !== 400) break;
  }
  throw new Error(first);
}
async function fetchStore(store, base, q, byEan) {
  if (!byEan) {
    const rng = { _from: 0, _to: MAX_PER_STORE - 1 };
    return parseProducts(store, base, await vtexTry(base, [[{ ft: q, ...rng }, null], [{ ft: q }, null], [rng, q]]), null);
  }
  const variants = [q];
  if (q.length === 14 && q.startsWith("0")) variants.push(q.slice(1));
  if (q.length === 12) variants.push("0" + q);
  for (const v of variants) {
    const found = parseProducts(store, base, await vtexTry(base, [[{ fq: `alternateIds_Ean:${v}` }, null], [{ ft: v }, null]]), q);
    if (found.length) return found;
  }
  return [];
}

// ---------- Coto (Constructor.io) ----------
async function cotoRequest(term, perPage) {
  if (!COTO_KEY) throw new Error("falta configurar COTO_KEY (ver README)");
  const base = { key: COTO_KEY, num_results_per_page: perPage, page: 1 };
  if (!CLIENT_ID) CLIENT_ID = crypto.randomUUID();
  const attempts = [{ ...base, i: CLIENT_ID, s: 1, c: "ciojs-client-2.35.2" }, { ...base, i: CLIENT_ID }, { key: COTO_KEY, num_results_per_page: perPage }];
  const headers = { Referer: "https://www.cotodigital.com.ar/", Origin: "https://www.cotodigital.com.ar" };
  let first = null;
  for (const params of attempts) {
    const r = await getJson(`${COTO_API}/search/${encodeURIComponent(term)}?${new URLSearchParams(params)}`, headers);
    if (r.status === 200) return ((r.json || {}).response || {}).results || [];
    if (r.status === 401 || r.status === 403) throw new Error("Coto rechazó la clave; revisá COTO_KEY");
    if (first === null) first = `Coto respondió con error ${r.status}: ${String((r.json && r.json.message) || r.text).trim().slice(0, 100)}`;
    if (r.status !== 400) break;
  }
  throw new Error(first);
}
function cotoPrice(d) {
  const entries = asList(d.price).filter((e) => e && typeof e === "object");
  const chosen = entries.find((e) => String(e.store) === COTO_STORE);
  if (!chosen && entries.length) return null;
  if (chosen) for (const k of ["listPrice", "list_price", "price_list"]) { const v = num(chosen[k]); if (v) return v; }
  return num(d.product_list_price);
}
function cotoAvailable(d) {
  let val = d.store_availability;
  if (val == null) return true;
  if (typeof val === "boolean") return val;
  if (typeof val === "string") { try { val = JSON.parse(val); } catch {} }
  const text = typeof val === "string" ? val : JSON.stringify(val);
  if (["", "[]", "{}", "null"].includes(text.trim())) return false;
  return new RegExp(`(?<!\\d)${COTO_STORE.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?!\\d)`).test(text);
}
function cotoPromo(d) {
  for (const x of asList(d.discounts)) if (x && typeof x === "object") { const t = x.discountText || x.discount_text; if (t) return String(t); }
  return null;
}
// Interpreta la promo de Coto: "25%Dto" baja el precio de 1 unidad;
// "70% 2da", "2do al 70%", "80% 3ra", "3x2", "2x1" dan el precio c/u llevando varias.
const r2 = (n) => Math.round(n * 100) / 100;
function cotoDiscount(text, price) {
  const t = String(text || "").toLowerCase().replace(/,/g, ".");
  if (!price || !t) return [null, null];
  let m = t.match(/(\d+)\s*x\s*(\d+)/);
  if (m) { const n = +m[1], pay = +m[2]; return n > pay && pay > 0 ? [null, { price: r2(price * pay / n), qty: n }] : [null, null]; }
  m = t.match(/(\d+(?:\.\d+)?)\s*%/);
  if (!m) return [null, null];
  const pct = +m[1];
  if (!(pct > 0 && pct < 100)) return [null, null];
  if (/2\s*(da|do|°|º)|segund/.test(t)) return [null, { price: r2(price * (1 - pct / 200)), qty: 2 }];
  const m3 = t.match(/(\d)\s*(ra|ro|ta|to|°|º)\b/);
  if (m3 && +m3[1] > 2) { const n = +m3[1]; return [null, { price: r2(price * (1 - pct / 100 / n)), qty: n }]; }
  return [r2(price * (1 - pct / 100)), null];
}
function parseCoto(results, wanted) {
  const out = [];
  for (const item of results) {
    const d = item.data || {}; const ean = s(d.product_main_ean) || null;
    if (wanted && canon(ean) !== canon(wanted)) continue;
    const price = cotoPrice(d); if (!price) continue;
    const name = s(item.value) || s(d.sku_display_name) || s(d.sku_description);
    let url = s(d.url); url = url.startsWith("http") ? url : COTO_SITE + url.replace(/^\/+/, "");
    const promo = cotoPromo(d), regular = Math.round(price * 100) / 100;
    const [single, multi] = cotoDiscount(promo, regular);
    const final = single || regular;   // con "25%Dto" el precio a comparar es el rebajado
    out.push({ store: "Coto", ean, name, brand: s(d.product_brand) || null,
      image: s(d.product_large_image_url) || s(d.image_url) || null,
      price: final, list_price: regular,
      in_stock: cotoAvailable(d), url: url || COTO_SITE, promo, multi, unit_price: unitPrice(name, final) });
  }
  return out;
}
async function fetchCoto(q, byEan) {
  if (!byEan) return parseCoto(await cotoRequest(q, MAX_PER_STORE));
  for (const term of new Set([q, q.padStart(14, "0")])) {
    const found = parseCoto(await cotoRequest(term, 20), q);
    if (found.length) return found.slice(0, 1);
  }
  return [];
}

// ---------- agrupar y buscar ----------
function groupProducts(results) {
  const groups = new Map();
  for (const r of results) {
    const key = canon(r.ean) || `${r.store}::${r.name}`;
    if (!groups.has(key)) groups.set(key, { ean: r.ean, name: r.name, brand: r.brand, image: r.image, offers: [] });
    const g = groups.get(key);
    if (!g.image && r.image) g.image = r.image;
    if (r.ean && (!g.ean || r.ean.length < g.ean.length)) g.ean = r.ean;
    const { store, price, list_price, in_stock, url, promo, multi, unit_price } = r;
    g.offers.push({ store, price, list_price, in_stock, url, promo, multi, unit_price });
  }
  const out = [];
  for (const g of groups.values()) {
    g.offers.sort((a, b) => (!a.in_stock - !b.in_stock) || a.price - b.price);
    const inStock = g.offers.filter((o) => o.in_stock), best = inStock[0], worst = inStock[inStock.length - 1];
    g.best_store = best ? best.store : null;
    g.savings_pct = best && inStock.length > 1 && worst.price ? Math.round((1 - best.price / worst.price) * 1000) / 10 : 0;
    out.push(g);
  }
  return out.sort((a, b) => (b.offers.length - a.offers.length) || a.offers[0].price - b.offers[0].price);
}


const withDeadline = (p, ms) => Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error("no respondió a tiempo")), ms))]);

async function searchPrecios(q) {
  const byEan = isEan(q), key = q.toLowerCase() + "|" + byEan, hit = cache.get(key);
  if (hit && Date.now() - hit.t < TTL) return { ...hit.v, cached: true };
  const jobs = Object.entries(STORES).map(([n, b]) => [n, () => fetchStore(n, b, q, byEan)]);
  jobs.push(["Coto", () => fetchCoto(q, byEan)]);
  // Si una tienda tarda demasiado, se responde igual con las demás.
  const settled = await Promise.allSettled(jobs.map(([, fn]) => withDeadline(fn(), SEARCH_DEADLINE)));
  const results = [], stores = [];
  settled.forEach((r, i) => {
    const name = jobs[i][0];
    if (r.status === "fulfilled") { results.push(...r.value); stores.push({ store: name, ok: true, count: r.value.length }); }
    else stores.push({ store: name, ok: false, error: String((r.reason && r.reason.message) || r.reason).slice(0, 140) });
  });
  stores.sort((a, b) => a.store.localeCompare(b.store));
  const payload = { query: q, mode: byEan ? "ean" : "name", products: groupProducts(results), stores, cached: false };
  const timedOut = stores.some((x) => x.error === "no respondió a tiempo");
  if (stores.some((x) => x.ok) && !timedOut) {
    if (cache.size >= CACHE_MAX) cache.delete(cache.keys().next().value);
    const { cached, ...v } = payload; cache.set(key, { t: Date.now(), v });
  }
  return payload;
}

// límite simple de consultas por IP (30 por minuto)
const hits = new Map();
function rateOk(ip) {
  const now = Date.now(), q = (hits.get(ip) || []).filter((t) => now - t < 60000);
  if (q.length >= 30) { hits.set(ip, q); return false; }
  q.push(now); hits.set(ip, q);
  if (hits.size > 5000) hits.clear();
  return true;
}

const VERSION = "2026-12-18-cf";
const json = (obj, status = 200) => new Response(JSON.stringify(obj), {
  status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
});

export default {
  async fetch(request, env) {
    COTO_KEY = cleanKey(env.COTO_KEY);
    COTO_STORE = String(env.COTO_STORE_ID || "238").trim();
    const url = new URL(request.url);
    const path = url.pathname;
    try {
      if (path === "/api/health") return json({ ok: true });
      if (path === "/api/version") return json({ version: VERSION, coto_key_cargada: !!COTO_KEY });
      if (path === "/api/search") {
        const ip = request.headers.get("CF-Connecting-IP") || "";
        if (!rateOk(ip)) return json({ error: "Demasiadas consultas, esperá un momento." }, 429);
        const q = String(url.searchParams.get("q") || "").replace(/\s+/g, " ").trim();
        if (q.length < 2) return json({ error: "Escribí al menos 2 letras o un código de barras." }, 400);
        return json(await searchPrecios(q));
      }
      if (path.startsWith("/api/")) return json({ error: "No existe." }, 404);
      // Archivos de la página: la app los pide como /static/..., en Cloudflare están en la raíz.
      if (path === "/favicon.ico") return env.ASSETS.fetch(new URL("/icon.svg", url));
      if (path.startsWith("/static/")) return env.ASSETS.fetch(new URL(path.slice(7) + url.search, url));
      return env.ASSETS.fetch(request);
    } catch (e) {
      console.error(e);
      return path.startsWith("/api/") ? json({ error: "Error del servidor, probá de nuevo." }, 500) : new Response("Error", { status: 500 });
    }
  },
};
