"""
services/jina_scraper.py — motore generico di scraping via Jina AI
====================================================================
Sostituisce l'integrazione Trovaprezzi nella "logica n2": invece di
un'API di aggregazione prezzi, interroghiamo direttamente i siti dei
competitor tramite Jina AI (https://jina.ai), che si occupa di ricerca
e scraping/rendering al posto nostro.

Standardizzato per essere adattabile a QUALSIASI sito e-commerce:
  - la ricerca del prodotto usa la Jina Search API (s.jina.ai) con
    l'operatore site:, quindi non serve conoscere la struttura di
    categorie/URL del sito;
  - l'estrazione di GTIN/prezzo/varianti legge dati strutturati
    standard (JSON-LD schema.org Product/ProductGroup, payload RSC di
    Next.js, endpoint pubblico Shopify .js) presenti sulla maggior
    parte delle piattaforme e-commerce.

Per aggiungere un nuovo competitor basta registrarlo in
COMPETITOR_DOMAINS: nessun parser dedicato da scrivere. Per un sito che
richiede rendering JS/anti-bot, passa un SiteConfig(force_jina_reader=True).

Diagnostica: questo modulo usa il logging standard (log.debug/warning);
per vederla in console durante un test manuale basta alzare il livello
del root logger (vedi il blocco __main__ in fondo al file).

Uso da price_fetcher.py:
    from services.jina_scraper import fetch_candidates, COMPETITOR_DOMAINS
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(ENV_PATH)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# CONFIGURAZIONE
# ---------------------------------------------------------------------------

# La chiave va impostata in .env (mai hardcoded/committata, vedi .env.example).
JINA_API_KEY = os.getenv("JINA_API_KEY", "")

JINA_SEARCH_URL = "https://s.jina.ai/"
JINA_READER_URL = "https://r.jina.ai/"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

REQUEST_TIMEOUT = 20
READER_TIMEOUT = 40
VARIANT_CRAWL_DELAY = 0.3


@dataclass
class SiteConfig:
    """Configurazione minima per abilitare un sito: nome interno + dominio."""
    name: str
    domain: str
    # Se il sito è JS-only / anti-bot, salta la richiesta diretta e passa
    # subito dal Jina Reader per le pagine prodotto.
    force_jina_reader: bool = False


# Domini dei competitor già gestiti dall'app (vedi COMPETITOR_MAP in
# price_fetcher.py). Aggiungere un sito = aggiungere una riga qui.
COMPETITOR_DOMAINS: dict[str, str] = {
    "Notino":    "notino.it",
    "Pinalli":   "pinalli.it",
    "Douglas":   "douglas.it",
    "Sephora":   "sephora.it",
    "Sensation": "sensationprofumerie.it",
}


def _auth_headers(accept: str = "application/json") -> dict:
    if not JINA_API_KEY:
        raise EnvironmentError("JINA_API_KEY mancante: impostala in .env (vedi .env.example)")
    return {"Authorization": f"Bearer {JINA_API_KEY}", "Accept": accept}


def _is_safe_url(url: str, domain: str) -> bool:
    """Valida che l'URL sia http(s) e appartenga davvero al dominio atteso."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def normalize_gtin(value) -> str:
    """
    Normalizza un codice EAN/GTIN per il confronto: solo cifre, zeri
    iniziali rimossi. GTIN-8/12/13/14 sono spesso lo stesso codice con
    padding diverso a seconda della fonte (feed vs. sito competitor).
    """
    digits = re.sub(r"\D", "", str(value or ""))
    return digits.lstrip("0")


# ---------------------------------------------------------------------------
# 1. RICERCA PRODOTTO (Jina Search, adattabile a qualsiasi dominio)
# ---------------------------------------------------------------------------

def search_product_urls(domain: str, query: str, max_results: int = 3) -> list[str]:
    """
    Cerca `query` ristretto al dominio del competitor (operatore site:)
    usando la Search API di Jina. Ritorna gli URL restituiti che
    appartengono davvero al dominio richiesto.
    """
    search_query = f"site:{domain} {query}"
    try:
        resp = requests.get(
            JINA_SEARCH_URL,
            params={"q": search_query},
            headers=_auth_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        results = resp.json().get("data", [])
    except Exception as e:
        log.warning("Jina Search fallita per '%s' su %s: %s", query[:50], domain, e)
        return []

    urls: list[str] = []
    for r in results:
        url = r.get("url", "")
        if url and _is_safe_url(url, domain) and url not in urls:
            urls.append(url)
        if len(urls) >= max_results:
            break
    return urls


# ---------------------------------------------------------------------------
# 2. DOWNLOAD + ESTRAZIONE PAGINA PRODOTTO
# ---------------------------------------------------------------------------

def _fetch_direct(url: str) -> str:
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT, headers={"User-Agent": USER_AGENT})
        if resp.status_code == 200:
            return resp.text
    except Exception as e:
        log.debug("[jina] richiesta diretta fallita per %s: %s", url, e)
    return ""


def _fetch_via_reader(url: str) -> str:
    try:
        resp = requests.get(
            JINA_READER_URL + url,
            headers={**_auth_headers("text/html"), "X-Return-Format": "html"},
            timeout=READER_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.text
    except Exception as e:
        log.debug("[jina] Jina Reader fallito per %s: %s", url, e)
        return ""


def get_product_objects(url: str, cfg: SiteConfig) -> list[dict]:
    """
    Scarica la pagina prodotto e ritorna gli oggetti Product/ProductGroup
    trovati. Prova prima una richiesta diretta (più veloce, sufficiente sui
    siti server-rendered); se non emergono dati strutturati validi (sito
    JS-only, blocco anti-bot, pagina interstitial) — o il sito è
    configurato con force_jina_reader — ripiega sul Jina Reader (rendering
    headless). Il fallback si decide in base ai dati estratti, non su
    euristiche fragili come la lunghezza della risposta: una pagina di
    blocco anti-bot può tranquillamente superare i 500 byte pur non
    contenendo nulla di utile.
    """
    clean_url = url.split("?")[0]

    if not cfg.force_jina_reader:
        html = _fetch_direct(clean_url)
        objs = extract_product_objects(html) if html else []
        if objs:
            return objs

    html = _fetch_via_reader(clean_url)
    return extract_product_objects(html) if html else []


# ---------------------------------------------------------------------------
# 3. ESTRAZIONE DATI STRUTTURATI (generica, multi-piattaforma)
# ---------------------------------------------------------------------------

def _extract_jsonld_objects(html: str) -> list[dict]:
    """Estrae tutti i blocchi <script type="application/ld+json"> come dict."""
    objs: list[dict] = []
    for raw in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html, re.DOTALL | re.IGNORECASE,
    ):
        try:
            data = json.loads(raw.strip())
        except Exception:
            continue
        candidates = data if isinstance(data, list) else [data]
        for c in candidates:
            if isinstance(c, dict) and isinstance(c.get("@graph"), list):
                candidates.extend(c["@graph"])
        objs.extend(c for c in candidates if isinstance(c, dict))
    return objs


def _extract_nextjs_objects(html: str) -> list[dict]:
    """Estrae oggetti Product/ProductGroup dal payload RSC di Next.js."""
    objs: list[dict] = []
    for raw in re.findall(r'self\.__next_f\.push\(\[1,\s*"(.*?)"\]\)', html, re.DOTALL):
        try:
            decoded = json.loads('"' + raw + '"')
        except Exception as e:
            log.debug("[jina] decodifica payload Next.js fallita: %s", e)
            continue
        if '"@type":"Product"' not in decoded and '"@type":"ProductGroup"' not in decoded:
            continue
        for marker in ('{"@context"', '{"@type"'):
            idx = decoded.find(marker)
            if idx == -1:
                continue
            try:
                obj, _ = json.JSONDecoder().raw_decode(decoded[idx:])
            except Exception as e:
                log.debug("[jina] raw_decode payload Next.js fallito: %s", e)
                continue
            if isinstance(obj, dict) and obj.get("@type") in ("Product", "ProductGroup"):
                objs.append(obj)
                break
    return objs


def extract_product_objects(html: str) -> list[dict]:
    """
    Ritorna tutti gli oggetti schema.org Product/ProductGroup trovati nella
    pagina, combinando JSON-LD (standard: Shopify, Magento, PrestaShop,
    WooCommerce, Salesforce Commerce, ecc.) e il payload Next.js (siti
    come Pinalli, dove i dati non sono in un normale <script ld+json>).
    """
    objs = [
        o for o in _extract_jsonld_objects(html)
        if str(o.get("@type", "")) in ("Product", "ProductGroup")
    ]
    objs.extend(_extract_nextjs_objects(html))
    return objs


def _price_from_offers(offers) -> str:
    """Se offers è una lista con più valute, preferisce l'offerta in EUR."""
    if isinstance(offers, dict):
        return offers.get("price", "")
    if isinstance(offers, list) and offers:
        for o in offers:
            if isinstance(o, dict) and o.get("priceCurrency", "EUR") == "EUR":
                return o.get("price", "")
        first = offers[0]
        return first.get("price", "") if isinstance(first, dict) else ""
    return ""


def _first_gtin(d: dict) -> str:
    for key in ("gtin13", "gtin", "gtin8", "gtin12", "gtin14"):
        val = d.get(key)
        if val:
            return str(val)
    return ""


def extract_variants(obj: dict) -> tuple[list[dict], set[str]]:
    """
    Da un oggetto Product/ProductGroup ritorna:
      - lista di varianti {"nome", "gtin", "prezzo"}
      - set di URL delle varianti "sorelle" (hasVariant[].@id) da visitare
    """
    base_name = obj.get("name", "") or ""
    sibling_urls: set[str] = set()
    variants: list[dict] = []

    if obj.get("@type") == "ProductGroup":
        for var in obj.get("hasVariant", []) or []:
            if not isinstance(var, dict):
                continue

            # Variante annidata come ProductGroup (es. raggruppamento per
            # colore e poi per taglia): ricorri invece di scartarla.
            if var.get("@type") == "ProductGroup":
                nested_variants, nested_siblings = extract_variants(var)
                variants.extend(nested_variants)
                sibling_urls |= nested_siblings
                continue

            vid = var.get("@id", "")
            if vid:
                sibling_urls.add(vid.split("#")[0])
            gtin = _first_gtin(var)
            if not gtin:
                continue
            formato = var.get("size") or var.get("name", "")
            nome = f"{base_name} ({formato})" if formato and formato not in base_name else base_name
            variants.append({
                "nome": nome.strip(),
                "gtin": gtin,
                "prezzo": _price_from_offers(var.get("offers", {})),
            })
    else:
        gtin = _first_gtin(obj)
        if gtin:
            formato = obj.get("size", "")
            nome = f"{base_name} ({formato})" if formato and formato not in base_name else base_name
            variants.append({
                "nome": nome.strip(),
                "gtin": gtin,
                "prezzo": _price_from_offers(obj.get("offers", {})),
            })

    return variants, sibling_urls


# ---------------------------------------------------------------------------
# 4. FALLBACK SHOPIFY
# ---------------------------------------------------------------------------

def _fetch_shopify_variants(product_url: str) -> list[dict]:
    """Fallback per store Shopify: endpoint pubblico {product}.js con i barcode."""
    clean_url = product_url.split("?")[0]
    try:
        resp = requests.get(
            f"{clean_url}.js", timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
    except Exception as e:
        log.debug("[jina] fallback Shopify .js fallito per %s: %s", clean_url, e)
        return []

    base_name = data.get("title", "")
    variants: list[dict] = []
    for v in data.get("variants", []):
        raw_price = v.get("price")
        prezzo = f"{raw_price / 100:.2f}" if raw_price else ""
        title = v.get("title", "")
        nome = f"{base_name} ({title})" if title and title != "Default Title" else base_name
        variants.append({
            "nome": nome,
            "gtin": v.get("barcode") or "",
            "prezzo": prezzo,
        })
    return variants


# ---------------------------------------------------------------------------
# 5. ORCHESTRAZIONE: da URL prodotto a tutte le varianti/GTIN
# ---------------------------------------------------------------------------

def get_all_variants(product_url: str, cfg: SiteConfig) -> list[dict]:
    """
    Visita la pagina prodotto (+ eventuali varianti sorelle) e ritorna tutte
    le varianti trovate come {"nome", "gtin", "prezzo"}.
    Fallback automatico sull'endpoint Shopify .js se non emerge nulla.
    """
    visited: set[str] = {product_url.split("?")[0]}
    results: list[dict] = []
    seen_gtins: set[str] = set()

    def _add_all(variants: list[dict]) -> None:
        for v in variants:
            if v["gtin"] not in seen_gtins:
                seen_gtins.add(v["gtin"])
                results.append(v)

    objs = get_product_objects(product_url, cfg)
    sibling_urls: set[str] = set()
    for obj in objs:
        variants, siblings = extract_variants(obj)
        sibling_urls |= siblings
        _add_all(variants)

    for surl in sibling_urls:
        if surl in visited:
            continue
        visited.add(surl)
        time.sleep(VARIANT_CRAWL_DELAY)
        for obj in get_product_objects(surl, cfg):
            variants, _ = extract_variants(obj)
            _add_all(variants)

    if not results:
        results = _fetch_shopify_variants(product_url)

    return results


# ---------------------------------------------------------------------------
# 6. ENTRY POINT: candidati prezzo per UN prodotto su UN competitor
# ---------------------------------------------------------------------------

def _to_float(val) -> Optional[float]:
    if not val:
        return None
    try:
        return round(float(str(val).replace(",", ".")), 2)
    except ValueError:
        return None


def fetch_candidates(
    domain: str,
    query: str,
    max_candidates: int = 3,
    cfg: Optional[SiteConfig] = None,
) -> list[dict]:
    """
    Cerca `query` sul sito `domain` (via Jina Search) e ritorna tutte le
    varianti/prezzi trovati sulle pagine prodotto candidate, come lista di
    dict: {"title", "price", "gtin", "url"}.

    Puro fetch di dati: la decisione su quale candidato accettare (match
    esatto per GTIN/EAN oppure fuzzy sul titolo) resta al chiamante
    (price_fetcher.py), che applica la stessa logica già usata per SerpAPI.
    """
    if not JINA_API_KEY:
        log.warning("JINA_API_KEY non configurata: scraping n2 disattivato (vedi .env.example)")
        return []

    site_cfg = cfg or SiteConfig(name=domain, domain=domain)
    candidate_urls = search_product_urls(domain, query, max_results=max_candidates)
    if not candidate_urls:
        return []

    out: list[dict] = []
    for url in candidate_urls:
        for v in get_all_variants(url, site_cfg):
            price = _to_float(v.get("prezzo"))
            if price is None:
                continue
            out.append({
                "title": v.get("nome", ""),
                "price": price,
                "gtin": v.get("gtin", ""),
                "url": url,
            })
        time.sleep(VARIANT_CRAWL_DELAY)
    return out


# ---------------------------------------------------------------------------
# Esecuzione diretta per test manuale
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    test_domain = COMPETITOR_DOMAINS["Pinalli"]
    for c in fetch_candidates(test_domain, "Dior Sauvage Eau de Toilette 100ml"):
        print(c)
