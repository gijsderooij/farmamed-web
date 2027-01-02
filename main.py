"""
Farmamed Recept Agent — FastAPI backend
"""

from __future__ import annotations
import os
import json
import base64
from pathlib import Path

from fastapi import FastAPI, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.requests import Request
from fastapi.responses import JSONResponse, HTMLResponse, Response, PlainTextResponse
from dotenv import load_dotenv
import requests as http_requests
import asyncio
import imaplib as _imaplib
import email as _email_lib
from email.header import decode_header as _decode_header

load_dotenv()

_DATABASE_URL = os.getenv("DATABASE_URL", "")

def _pg_conn():
    import psycopg2
    return psycopg2.connect(_DATABASE_URL)

def _farmamed_db():
    return _pg_conn()

app = FastAPI(title="Farmamed Recept Agent")

# === FARMAMED DATABASE ===
_FARMAMED_DB = os.getenv("FARMAMED_DB", "/app/data/farmamed.db")

# _init_farmamed_db en _farmamed_db zijn vervangen door PostgreSQL versies bovenaan
def _zoek_of_maak_patient(billing: dict, bsn: str = "", geboortedatum: str = "") -> int | None:
    """Zoekt bestaande patiënt op email of maakt nieuwe aan. Geeft patient_id terug.

    Bij een bestaande match worden ontbrekende velden (BSN, geboortedatum,
    telefoon, adres, postcode, plaats) aangevuld met wat nu bekend is —
    zonder bestaande waarden te overschrijven. Zo verrijkt elke nieuwe
    e-mail/order het patiëntdossier automatisch, in plaats van dat verse
    informatie (bijv. een BSN die net van een recept is uitgelezen) alleen
    voor deze ene order gebruikt wordt en daarna weer verloren gaat."""
    email = (billing.get("email") or "").lower().strip()
    if not email or email in ("info@farmamed.nl", "info@apotheekwoerden.nl"):
        return None
    if not _DATABASE_URL:
        return None
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM patienten WHERE LOWER(TRIM(email)) = %s", (email,))
        row = cur.fetchone()
        if row:
            pid = row[0]
            aanvullen = {
                "bsn": bsn,
                "geboortedatum": geboortedatum,
                "telefoon": billing.get("phone", ""),
                "adres": billing.get("address_1", ""),
                "postcode": billing.get("postcode", ""),
                "plaats": billing.get("city", ""),
            }
            for veld, waarde in aanvullen.items():
                if waarde:
                    cur.execute(
                        f"UPDATE patienten SET {veld}=%s, bijgewerkt_op=NOW() WHERE id=%s AND ({veld} IS NULL OR {veld}='')",
                        (waarde, pid)
                    )
            conn.commit()
            return pid
        cur.execute("""
            INSERT INTO patienten (email, bsn, voornaam, achternaam, geboortedatum,
                                   adres, postcode, plaats, telefoon)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (
            email, bsn or None,
            billing.get("first_name",""), billing.get("last_name",""),
            geboortedatum or None,
            billing.get("address_1",""), billing.get("postcode",""),
            billing.get("city",""), billing.get("phone",""),
        ))
        new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    finally:
        cur.close()
        conn.close()


_VOORSCHRIJVER_PLACEHOLDERS = {"onbekende voorschrijver", "onbekend", "specialist", ""}


def _zoek_of_maak_voorschrijver(naam: str, agb_code: str = "") -> int | None:
    """
    Zoekt of maakt een voorschrijver in PostgreSQL. Geeft het id terug, of
    None als er niets bruikbaars is (leeg, of alleen een placeholder als
    'Onbekende voorschrijver' — daar maken we geen rij voor, en dan blijft
    een eventueel al gekoppelde voorschrijver op de order ook staan).

    Volgorde: 1) AGB-code, 2) naam (hoofdletter-/spatie-ongevoelig),
    3) nieuw aanmaken. Eerder werd zonder AGB-code bij ELKE order een nieuwe
    rij met dezelfde naam aangemaakt (NULL botst nooit op de unieke AGB-
    kolom, en de naam-zoekopdracht stond ná de INSERT en werd dus nooit
    bereikt). Een bestaande rij zonder AGB-code krijgt nu alsnog de AGB-code
    zodra die ergens binnenkomt.
    """
    naam = " ".join((naam or "").split())
    agb_code = (agb_code or "").strip()
    if naam.lower() in _VOORSCHRIJVER_PLACEHOLDERS:
        naam = ""
    if not naam and not agb_code:
        return None
    if not _DATABASE_URL:
        return None
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        if agb_code:
            cur.execute("SELECT id FROM voorschrijvers WHERE agb_code = %s", (agb_code,))
            row = cur.fetchone()
            if row:
                return row[0]
        if naam:
            cur.execute(
                "SELECT id, agb_code FROM voorschrijvers "
                "WHERE LOWER(REGEXP_REPLACE(TRIM(naam), '\\s+', ' ', 'g')) = %s ORDER BY id LIMIT 1",
                (naam.lower(),),
            )
            row = cur.fetchone()
            if row:
                if agb_code and not row[1]:
                    cur.execute("UPDATE voorschrijvers SET agb_code = %s WHERE id = %s", (agb_code, row[0]))
                    conn.commit()
                return row[0]
        cur.execute(
            "INSERT INTO voorschrijvers (agb_code, naam) VALUES (%s,%s) "
            "ON CONFLICT (agb_code) DO UPDATE SET naam=voorschrijvers.naam RETURNING id",
            (agb_code or None, naam or "Onbekende voorschrijver")
        )
        row = cur.fetchone()
        conn.commit()
        return row[0] if row else None
    finally:
        cur.close()
        conn.close()

def _zoek_patient_via_telefoon(telefoon: str) -> dict | None:
    """Zoekt een patiënt op via telefoonnummer (genormaliseerd, land-/nul-onafhankelijk)."""
    if not telefoon or not _DATABASE_URL:
        return None
    telefoon_norm = _normaliseer_telefoon(telefoon)
    if not telefoon_norm:
        return None
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, voornaam, achternaam, telefoon FROM patienten WHERE telefoon IS NOT NULL AND telefoon != ''")
        for pid, voornaam, achternaam, tel in cur.fetchall():
            if _normaliseer_telefoon(tel) == telefoon_norm:
                return {"id": pid, "voornaam": voornaam, "achternaam": achternaam}
        return None
    finally:
        cur.close()
        conn.close()


def _whatsapp_auth_headers() -> dict:
    token = os.getenv("WHATSAPP_TOKEN", "")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _whatsapp_verstuur_tekst(telefoon: str, tekst: str) -> bool:
    """Verstuurt een gewoon tekstbericht via de WhatsApp Cloud API."""
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    if not phone_number_id or not os.getenv("WHATSAPP_TOKEN", ""):
        return False
    try:
        resp = http_requests.post(
            f"https://graph.facebook.com/v23.0/{phone_number_id}/messages",
            headers=_whatsapp_auth_headers(),
            json={"messaging_product": "whatsapp", "recipient_type": "individual",
                  "to": telefoon, "type": "text", "text": {"body": tekst}},
            timeout=10,
        )
        return resp.status_code == 200
    except Exception:
        return False


def _whatsapp_verstuur_lijst(telefoon: str, tekst: str, opties: list[tuple[str, str]]) -> bool:
    """
    Verstuurt een keuzemenu (interactive list message) — max 3 knoppen zou
    hier niet volstaan (wij hebben 4 opties), dus een lijst i.p.v. losse
    knoppen. opties = [(id, titel), ...], max 10.
    """
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    if not phone_number_id or not os.getenv("WHATSAPP_TOKEN", ""):
        return False
    rows = [{"id": oid, "title": titel[:24]} for oid, titel in opties[:10]]
    try:
        resp = http_requests.post(
            f"https://graph.facebook.com/v23.0/{phone_number_id}/messages",
            headers=_whatsapp_auth_headers(),
            json={
                "messaging_product": "whatsapp", "recipient_type": "individual", "to": telefoon,
                "type": "interactive",
                "interactive": {
                    "type": "list",
                    "body": {"text": tekst},
                    "action": {"button": "Kies een optie", "sections": [{"title": "Opties", "rows": rows}]},
                },
            },
            timeout=10,
        )
        return resp.status_code == 200
    except Exception:
        return False


def _detecteer_bestandstype(inhoud: bytes) -> str:
    """
    Herkent het WERKELIJKE bestandstype aan de eerste bytes ('magic number'),
    in plaats van te vertrouwen op een content-type-header die een externe
    bron (bijv. de WordPress-plugin) kan meesturen — die bleek soms altijd
    'application/pdf' te claimen, ook als de inhoud feitelijk een JPEG is.
    """
    if not inhoud:
        return "application/octet-stream"
    if inhoud.startswith(b"%PDF-"):
        return "application/pdf"
    if inhoud.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if inhoud.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if inhoud.startswith(b"GIF87a") or inhoud.startswith(b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"


def _afbeelding_naar_pdf(inhoud: bytes, afbeelding_type: str) -> bytes:
    """
    Zet een afbeelding (JPEG/PNG/GIF) om naar een echte, geldige PDF — zodat
    een recept dat als foto is binnengekomen alsnog consistent als PDF
    gedownload/geopend kan worden, in plaats van alleen de bestandsnaam
    'eerlijker' te maken (.jpg i.p.v. .pdf, wat prima werkt maar niet was
    wat gewenst is: altijd een PDF, ongeacht de herkomst).
    """
    import fitz
    doc = fitz.open()
    afbeelding_doc = fitz.open(stream=inhoud, filetype=afbeelding_type.split("/")[-1])
    pagina_afbeelding = afbeelding_doc[0]
    breedte, hoogte = pagina_afbeelding.rect.width, pagina_afbeelding.rect.height
    pagina = doc.new_page(width=breedte, height=hoogte)
    pagina.insert_image(pagina.rect, stream=inhoud)
    pdf_bytes = doc.tobytes()
    doc.close()
    afbeelding_doc.close()
    return pdf_bytes


def _haal_coulance_korting(email: str) -> float:
    """
    Haalt het coulance-kortingsbedrag per tube op voor dit e-mailadres.
    0 (geen korting) als de patiënt niet bekend is of geen korting heeft.
    """
    if not email or not _DATABASE_URL:
        return 0.0
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT coulance_korting_bedrag FROM patienten WHERE LOWER(TRIM(email))=%s ORDER BY bijgewerkt_op DESC LIMIT 1",
            (email.strip().lower(),)
        )
        rij = cur.fetchone()
        return float(rij[0]) if rij and rij[0] else 0.0
    finally:
        cur.close()
        conn.close()


def _zoek_medicijn_id(productnaam: str) -> int | None:
    """
    Zoekt medicijn_id op basis van productnaam via fuzzy matching.

    Gebruikt dezelfde robuuste matchlogica als sync_permutaties.py: exacte
    match eerst, dan alleen kandidaten waarvan het EERSTE woord (de werkzame
    stof) overeenkomt, met DMSO/DIMETHYLSULFOXIDE als hard onderscheid en
    concentratiegetallen die moeten overeenkomen. Voorkomt bijv. dat 'plain
    10%' matcht met de '10% in DMSO'-variant van hetzelfde medicijn, of dat
    'Baclofen' matcht met 'Baclofen/Fenytoïne' puur op gedeelde woorden.
    """
    import re as _re_medid
    from rapidfuzz import fuzz
    if not productnaam or not _DATABASE_URL:
        return None
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, naam_smarthub, naam_woocommerce, naam_canoniek FROM medicijnen")
        rijen = cur.fetchall()

        def _woorden(s):
            genorm = _normaliseer_naam(s or "")
            return [w for w in genorm.split() if w and (len(w) >= 3 or _re_medid.match(r'^[\d.]+$', w))]

        naam_norm = _normaliseer_naam(productnaam)
        woorden_bron = _woorden(productnaam)
        if not woorden_bron:
            return None
        eerste_woord = woorden_bron[0]
        getallen_bron = {w for w in woorden_bron if _re_medid.match(r'^[\d.]+$', w)}

        # Exacte match eerst
        for mid, naam_sh, naam_wc, naam_can in rijen:
            for veld in [naam_can, naam_wc, naam_sh]:
                if veld and _normaliseer_naam(veld) == naam_norm:
                    return mid

        beste_score, beste_id = 0, None
        for mid, naam_sh, naam_wc, naam_can in rijen:
            for veld in [naam_can, naam_wc, naam_sh]:
                if not veld:
                    continue
                woorden_kandidaat = _woorden(veld)
                if not woorden_kandidaat:
                    continue
                eerste_woord_kandidaat = woorden_kandidaat[0]
                if eerste_woord != eerste_woord_kandidaat \
                        and not eerste_woord.startswith(eerste_woord_kandidaat) and not eerste_woord_kandidaat.startswith(eerste_woord):
                    continue
                if ('dmso' in woorden_bron) != ('dmso' in woorden_kandidaat):
                    continue
                getallen_kandidaat = {w for w in woorden_kandidaat if _re_medid.match(r'^[\d.]+$', w)}
                if getallen_bron and getallen_kandidaat and not (getallen_bron & getallen_kandidaat):
                    continue
                score = max(
                    fuzz.token_set_ratio(naam_norm, _normaliseer_naam(veld)),
                    fuzz.partial_ratio(naam_norm, _normaliseer_naam(veld)),
                )
                if score > beste_score:
                    beste_score, beste_id = score, mid
        return beste_id if beste_score >= 80 else None
    finally:
        cur.close()
        conn.close()


def _sla_order_op(wc_order_id: str, patient_id, voorschrijver_id, medicijn_id,
                   hoeveelheid=1, recept_datum="", iter_=0,
                   recept_origineel_naam="", recept_opgeslagen_naam="",
                   recept_geldig_tot="") -> int:
    """Slaat order op in PostgreSQL of werkt bij."""
    if not _DATABASE_URL:
        return 0
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM orders WHERE wc_order_id = %s", (wc_order_id,))
        row = cur.fetchone()
        if row:
            cur.execute("""UPDATE orders SET
                patient_id=COALESCE(%s,patient_id),
                voorschrijver_id=COALESCE(%s,voorschrijver_id),
                medicijn_id=COALESCE(%s,medicijn_id),
                bijgewerkt_op=NOW()
                WHERE wc_order_id=%s""",
                (patient_id, voorschrijver_id, medicijn_id, wc_order_id))
            _zet_patient_voorschrijver(cur, patient_id, voorschrijver_id)
            conn.commit()
            return row[0]
        cur.execute("""INSERT INTO orders
            (wc_order_id, patient_id, voorschrijver_id, medicijn_id, hoeveelheid,
             recept_datum, iter, recept_origineel_naam, recept_opgeslagen_naam, recept_geldig_tot)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (wc_order_id, patient_id, voorschrijver_id, medicijn_id, hoeveelheid,
             recept_datum or None, iter_,
             recept_origineel_naam or None, recept_opgeslagen_naam or None,
             recept_geldig_tot or None))
        order_id = cur.fetchone()[0]
        _zet_patient_voorschrijver(cur, patient_id, voorschrijver_id)
        conn.commit()
        return order_id
    finally:
        cur.close()
        conn.close()


def _zet_patient_voorschrijver(cur, patient_id, voorschrijver_id) -> None:
    """Houdt patienten.voorschrijver_id (de 'laatst bekende voorschrijver' die
    op de patiëntpagina staat) bij met de voorschrijver van de order die we
    net opsloegen. Eerder werd alleen orders.voorschrijver_id gezet, waardoor
    de patiëntpagina bij alle nieuw aangemaakte orders 'Geen voorschrijver
    bekend' liet zien. Alleen bij een echte voorschrijver én patiënt."""
    if not patient_id or not voorschrijver_id:
        return
    cur.execute(
        "UPDATE patienten SET voorschrijver_id = %s, voorschrijver_datum = NOW() "
        "WHERE id = %s AND voorschrijver_id IS DISTINCT FROM %s",
        (voorschrijver_id, patient_id, voorschrijver_id),
    )


def _wc_auth(wc_key: str, wc_secret: str) -> dict:
    """Auth headers voor WooCommerce REST API."""
    import base64 as _b64wc
    token = _b64wc.b64encode(f"{wc_key}:{wc_secret}".encode()).decode()
    return {"Accept": "application/json", "Authorization": f"Basic {token}", "User-Agent": "curl/7.68.0"}

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- HTTP Basic Auth ---
# Beveiligt de hele app achter een gebruikersnaam/wachtwoord, ingesteld via
# de Railway environment variables APP_USER en APP_PASS.
#
# BELANGRIJKE UITZONDERING: /api/wc-webhook moet publiek bereikbaar blijven.
# WooCommerce roept dit endpoint zelf automatisch aan bij elke order-wijziging
# en kan daarbij geen Basic Auth-header meesturen — met auth hierop zou de
# hele order-synchronisatie stilvallen.
#
# Is APP_USER of APP_PASS niet ingesteld (bijv. lokaal ontwikkelen), dan
# wordt er geen auth vereist — dat voorkomt dat je jezelf per ongeluk buitensluit
# tijdens lokaal testen.
@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/api/wc-webhook"):
        return await call_next(request)

    app_user = os.getenv("APP_USER", "")
    app_pass = os.getenv("APP_PASS", "")
    if not app_user or not app_pass:
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Basic "):
        toegestaan = False
        try:
            import base64 as _b64auth
            decoded = _b64auth.b64decode(auth_header[6:]).decode("utf-8")
            gebruiker, _, wachtwoord = decoded.partition(":")
            toegestaan = (gebruiker == app_user and wachtwoord == app_pass)
        except Exception:
            toegestaan = False
        if toegestaan:
            return await call_next(request)

    return Response(
        status_code=401,
        headers={"WWW-Authenticate": "Basic realm=\"Farmamed\""},
        content="Unauthorized",
    )

BASE_DIR = Path(__file__).parent
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
def _anthropic_tekst(resp) -> str:
    """Tekst uit een Anthropic-antwoord. Nieuwere modellen sturen soms eerst een ander blok
    (bijv. 'thinking') of geen tekstblok; daarom alle tekstblokken samenvoegen i.p.v. blindgaand content[0]['text']."""
    data = resp.json()
    if data.get("stop_reason") == "max_tokens":
        raise RuntimeError("Antwoord van het model is afgekapt (max_tokens te laag) — probeer opnieuw of meld dit")
    tekst = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    if not tekst.strip():
        reden = data.get("stop_reason") or "onbekend"
        raise RuntimeError(f"Leeg antwoord van het model (stop_reason: {reden}, blokken: {[b.get('type') for b in data.get('content', [])]})")
    return tekst


def _anthropic_check(resp):
    """Zoals raise_for_status(), maar met de echte foutmelding van Anthropic erbij
    (bijv. 'credit balance is too low' of 'model niet gevonden'), want een kale 400/404 zegt niets."""
    if resp.status_code >= 400:
        detail = ""
        try:
            detail = (resp.json().get("error") or {}).get("message", "") or resp.text[:300]
        except Exception:
            detail = resp.text[:300]
        raise RuntimeError(f"Anthropic API {resp.status_code}: {detail}")


# Model voor recept-OCR en analyses. Eenvoudig te wisselen via de Railway-variabele CLAUDE_MODEL
# (bijv. als Anthropic een model uitfaseert) zonder de code aan te passen.
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = BASE_DIR / "templates" / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/api/debug-vergelijk-orders")
async def debug_vergelijk_orders(order_ids: str):
    """
    TIJDELIJK — vergelijkt voor de opgegeven ordernummers (komma-gescheiden)
    de ruwe WooCommerce-data met onze eigen orders/patienten-tabellen, om te
    zien waar BSN/geboortedatum precies uit elkaar lopen. Verwijderen zodra
    de oorzaak duidelijk is — geen productiefunctie.
    """
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not all([wc_url, wc_key, wc_secret]):
        return JSONResponse(content={"fout": "WooCommerce niet geconfigureerd"})

    resultaten = []
    for order_id in [o.strip() for o in order_ids.split(",") if o.strip()]:
        item = {"order_id": order_id}
        try:
            resp = http_requests.get(
                f"{wc_url}/wp-json/wc/v3/orders/{order_id}",
                headers=_wc_auth(wc_key, wc_secret), timeout=15,
            )
            resp.raise_for_status()
            order = resp.json()
            billing = order.get("billing", {})
            meta = {m["key"]: m["value"] for m in order.get("meta_data", [])}
            item["woocommerce"] = {
                "naam": f"{billing.get('first_name','')} {billing.get('last_name','')}".strip(),
                "email": billing.get("email", ""),
                "customer_id": order.get("customer_id"),
                "alle_bsn_achtige_velden": {k: v for k, v in meta.items() if "bsn" in k.lower()},
                "alle_geboortedatum_achtige_velden": {k: v for k, v in meta.items() if "birth" in k.lower() or "geboorte" in k.lower()},
            }
        except Exception as e:
            item["woocommerce"] = {"fout": str(e)}

        if _DATABASE_URL:
            conn = _pg_conn(); cur = conn.cursor()
            try:
                cur.execute("SELECT id, patient_id, voorschrijver_id FROM orders WHERE wc_order_id = %s", (str(order_id),))
                orderrij = cur.fetchone()
                if orderrij:
                    item["eigen_orders_tabel"] = {"order_pk": orderrij[0], "patient_id": orderrij[1], "voorschrijver_id": orderrij[2]}
                    if orderrij[1]:
                        cur.execute(
                            "SELECT id, voornaam, achternaam, geboortedatum, bsn, email, telefoon, bijgewerkt_op FROM patienten WHERE id = %s",
                            (orderrij[1],),
                        )
                        patrij = cur.fetchone()
                        if patrij:
                            item["eigen_patienten_tabel"] = {
                                "id": patrij[0], "naam": f"{patrij[1]} {patrij[2]}".strip(),
                                "geboortedatum": str(patrij[3]) if patrij[3] else "",
                                "bsn": patrij[4], "email": patrij[5], "telefoon": patrij[6],
                                "bijgewerkt_op": str(patrij[7]) if patrij[7] else "",
                            }
                else:
                    item["eigen_orders_tabel"] = None
            finally:
                cur.close(); conn.close()

        resultaten.append(item)

    return JSONResponse(content={"resultaten": resultaten})


@app.get("/gedeeld.js")
async def gedeeld_js():
    # Gedeelde front-end logica (kandidatenzoek, vergelijkingstabel,
    # order-aanmaak-flow) voor emails.html en straks ook Balie (index.html).
    # Staat in de hoofdmap, naast main.py — vandaar geen "templates/" hier.
    js_path = BASE_DIR / "gedeeld.js"
    return Response(content=js_path.read_text(encoding="utf-8"), media_type="application/javascript")


@app.on_event("startup")
async def startup_event():
    if _DATABASE_URL:
        try:
            _conn = _pg_conn(); _cur = _conn.cursor()
            _cur.execute("ALTER TABLE voorschrijvers ADD COLUMN IF NOT EXISTS telefoon TEXT")
            _cur.execute("ALTER TABLE medicijnen ADD COLUMN IF NOT EXISTS article_code TEXT")
            # Permutatie-schema: canonieke naam (Farmasys, leidend), eenheid-type
            # (tube/tablet) en verpakkingsgrootte (gram per tube, of tabletten per
            # doosje) — samen de basis om D/ betrouwbaar naar een WooCommerce-
            # bestelhoeveelheid te vertalen zonder afronding.
            _cur.execute("ALTER TABLE medicijnen ADD COLUMN IF NOT EXISTS naam_canoniek TEXT")
            _cur.execute("ALTER TABLE medicijnen ADD COLUMN IF NOT EXISTS eenheid_type TEXT")
            _cur.execute("ALTER TABLE medicijnen ADD COLUMN IF NOT EXISTS verpakkingsgrootte INTEGER")
            _cur.execute("ALTER TABLE medicijnen ADD COLUMN IF NOT EXISTS wc_product_id INTEGER")
            # Coulance-korting: een vast bedrag per tube voor een klein aantal
            # klanten (historisch gegroeid, los van een specifiek medicijn).
            # Standaard 0 (geen korting) — alleen expliciet ingesteld voor de
            # klanten die dit krijgen.
            _cur.execute("ALTER TABLE patienten ADD COLUMN IF NOT EXISTS coulance_korting_bedrag NUMERIC DEFAULT 0")
            # WhatsApp-verzoeken: eenvoudige taken die het apotheekteam moet
            # oppakken (géén automatische order/adreswijziging/factuur-actie).
            _cur.execute("""
                CREATE TABLE IF NOT EXISTS whatsapp_verzoeken (
                    id SERIAL PRIMARY KEY,
                    telefoon TEXT NOT NULL,
                    patient_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'wacht_op_keuze',
                    keuze TEXT,
                    bericht_tekst TEXT,
                    aangemaakt_op TIMESTAMP DEFAULT NOW(),
                    bijgewerkt_op TIMESTAMP DEFAULT NOW()
                )
            """)
            _cur.execute("""
                CREATE TABLE IF NOT EXISTS medicijn_hoeveelheden (
                    id SERIAL PRIMARY KEY,
                    medicijn_id INTEGER REFERENCES medicijnen(id) ON DELETE CASCADE,
                    hoeveelheid INTEGER NOT NULL,
                    UNIQUE(medicijn_id, hoeveelheid)
                )
            """)
            _cur.execute("""
                CREATE TABLE IF NOT EXISTS medicijn_gebruik_opties (
                    id SERIAL PRIMARY KEY,
                    medicijn_id INTEGER REFERENCES medicijnen(id) ON DELETE CASCADE,
                    code TEXT NOT NULL,
                    is_standaard BOOLEAN NOT NULL DEFAULT FALSE,
                    UNIQUE(medicijn_id, code)
                )
            """)
            _conn.commit()
            _cur.close(); _conn.close()
        except Exception as e:
            print(f"[startup] Schema-migratie fout: {e}")
        try:
            _backfill_smarthub_codes_naar_db()
        except Exception as e:
            print(f"[startup] Backfill SMARTHUB_MEDICIJNEN -> database fout: {e}")
    asyncio.create_task(_email_poller_loop())
    asyncio.create_task(_zorgmail_poller_loop())
    try:
        _zm_init_db()
    except Exception as e:
        print(f"[startup] Zorgmail-tabel fout: {e}")


def _backfill_smarthub_codes_naar_db():
    """
    Eenmalige (idempotente — vult alleen lege velden, dus veilig om bij elke
    opstart opnieuw te draaien) overzetting van de bestaande, hardgecodeerde
    SMARTHUB_MEDICIJNEN-codes naar medicijnen.article_code. Zo staat die data
    voortaan centraal in de database (en dus beheerbaar via
    sync_artikelcodes.py) in plaats van verstopt in Python-code.
    """
    from rapidfuzz import fuzz
    conn = _pg_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT id, naam_smarthub, naam_woocommerce, article_code FROM medicijnen")
        rijen = cur.fetchall()
        aangevuld = 0
        for mid, naam_sh, naam_wc, bestaande_code in rijen:
            if bestaande_code:
                continue  # al een code (bijv. al gesynchroniseerd vanuit Farmasys) -> nooit overschrijven
            naam_norm = _normaliseer_naam(naam_sh or naam_wc or "")
            if not naam_norm:
                continue
            beste_score, beste_code = 0, None
            for sleutel, artikel in SMARTHUB_MEDICIJNEN.items():
                score = max(
                    fuzz.token_set_ratio(naam_norm, _normaliseer_naam(sleutel)),
                    fuzz.partial_ratio(naam_norm, _normaliseer_naam(sleutel)),
                )
                if score > beste_score:
                    beste_score, beste_code = score, artikel["code"]
            if beste_score >= 70 and beste_code:
                cur.execute("UPDATE medicijnen SET article_code=%s WHERE id=%s AND (article_code IS NULL OR article_code='')", (beste_code, mid))
                aangevuld += 1
        conn.commit()
        if aangevuld:
            print(f"[startup] {aangevuld} article_code(s) overgezet vanuit SMARTHUB_MEDICIJNEN naar de database.")
    finally:
        cur.close()
        conn.close()


@app.post("/api/poll-emails")
async def poll_emails_nu():
    asyncio.create_task(_poll_eenmalig())
    return JSONResponse(content={"ok": True})


@app.post("/api/emails-volledig-herladen")
async def emails_volledig_herladen():
    """Wist de cache en haalt de volledige inbox-map opnieuw op (synchroon)."""
    _init_email_db()
    conn = _sqlite3.connect(_DB_PAD)
    try:
        conn.execute("DELETE FROM emails")
        conn.commit()
    finally:
        conn.close()
    await _poll_eenmalig()
    aantal = len(_haal_emails_op_db(limit=1000))
    return JSONResponse(content={"ok": True, "aantal": aantal})


async def _poll_eenmalig():
    import base64 as _b64
    imap_server = os.getenv("IMAP_SERVER", "")
    imap_port   = int(os.getenv("IMAP_PORT", "993"))
    imap_user   = os.getenv("IMAP_USER", "")
    imap_pass   = os.getenv("IMAP_PASS", "")
    # Instelbaar via env vars (Dovecot/cPanel dot-notatie voor submappen),
    # standaard de submappen van het nieuwe info@farmamed.nl-account:
    # 1_Recepten_inkomend voor binnenkomende recepten, 2_Afgehandeld voor
    # verwerkte e-mails. Was voorheen hardcoded INBOX / INBOX.Afgehandeld
    # (recept@farmamed.nl).
    inbox_map = os.getenv("IMAP_INBOX_FOLDER", "INBOX.1_Recepten_inkomend")
    afgehandeld_map = os.getenv("IMAP_AFGEHANDELD_FOLDER", "INBOX.2_Afgehandeld")
    if not all([imap_server, imap_user, imap_pass]):
        return
    try:
        bestaande = _haal_emails_op_db(limit=1000)
        verwerkt_status = {e["uid"]: e for e in bestaande if e.get("verwerkt")}

        conn = _imaplib.IMAP4_SSL(imap_server, imap_port)
        conn.login(imap_user, imap_pass)
        conn.select(inbox_map)
        try:
            status, sel_data = conn.select(afgehandeld_map)
            print(f"[IMAP] Map '{afgehandeld_map}' select: {status} {sel_data}")
            if status != "OK":
                create_result = conn.create(afgehandeld_map)
                print(f"[IMAP] Map '{afgehandeld_map}' aanmaken: {create_result}")
            conn.select(inbox_map)
        except Exception as e:
            print(f"[IMAP] Fout bij map check/aanmaken: {e}")

        status_uid, berichten = conn.uid("SEARCH", None, "ALL")
        uids = berichten[0].split()
        print(f"[Poll] Inbox bevat {len(uids)} e-mail(s), cache wordt gesynchroniseerd")

        huidige_uids = {u.decode() for u in uids}
        _verwijder_emails_niet_in(huidige_uids)

        for uid in uids:
            uid_str = uid.decode()
            if uid_str in verwerkt_status:
                continue
            try:
                _, data = conn.uid("FETCH", uid, "(RFC822)")
                msg = _email_lib.message_from_bytes(data[0][1])
                onderwerp = "".join(
                    part.decode(enc or "utf-8", errors="replace") if isinstance(part, bytes) else str(part)
                    for part, enc in _decode_header(msg.get("Subject", ""))
                )
                afz_raw = "".join(
                    part.decode(enc or "utf-8", errors="replace") if isinstance(part, bytes) else str(part)
                    for part, enc in _decode_header(msg.get("From", ""))
                )
                if "<" in afz_raw:
                    afz_naam = afz_raw.split("<")[0].strip().strip('"')
                    afz_email = afz_raw.split("<")[1].rstrip(">").strip()
                else:
                    afz_naam, afz_email = "", afz_raw.strip()
                body = ""
                bijlagen = []
                overgeslagen = []   # bijlagen die we niet konden herkennen (voor weergave/diagnose)

                # Verzamel alle parts inclusief geneste doorgestuurde mails
                queue = [msg]
                alle_parts = []
                while queue:
                    huidig = queue.pop(0)
                    for part in huidig.walk():
                        alle_parts.append(part)
                        if part.get_content_type() == "message/rfc822":
                            geneste = part.get_payload()
                            if isinstance(geneste, list):
                                queue.extend(geneste)

                for part in alle_parts:
                    ct = part.get_content_type()
                    cd = " ".join(str(part.get("Content-Disposition", "")).split())
                    cid = part.get("Content-ID", "")
                    if ct == "message/rfc822":
                        continue
                    if ct == "text/plain" and "attachment" not in cd:
                        try:
                            tekst_deel = part.get_payload(decode=True)
                            if tekst_deel and not body:
                                body = tekst_deel.decode("utf-8", errors="replace")
                        except Exception:
                            pass
                    elif ct.startswith("multipart/") or ct.startswith("text/"):
                        continue
                    else:
                        # Bijlage-kandidaat. Het opgegeven type is onbetrouwbaar (veel mailprogramma's, scanners
                        # en webmail sturen een PDF als application/octet-stream, application/x-pdf, binary/...),
                        # dus kijken we naar de werkelijke inhoud (eerste bytes) en de bestandsextensie.
                        naam = part.get_filename() or ""
                        if naam:
                            try:
                                naam = "".join(
                                    p_.decode(enc_ or "utf-8", errors="replace") if isinstance(p_, bytes) else str(p_)
                                    for p_, enc_ in _decode_header(naam)
                                )
                            except Exception:
                                pass
                        if not (("attachment" in cd) or naam or ct == "application/pdf"):
                            continue
                        inhoud = part.get_payload(decode=True) or b""
                        if not inhoud:
                            continue
                        echt = _detecteer_bestandstype(inhoud)
                        if echt == "application/octet-stream" and inhoud[:4] == b"RIFF" and inhoud[8:12] == b"WEBP":
                            echt = "image/webp"
                        if echt == "application/octet-stream":
                            # Niet herkenbaar aan de inhoud: val terug op extensie / opgegeven type
                            ext = naam.lower().rsplit(".", 1)[-1] if "." in naam else ""
                            if ext == "pdf" or ct in ("application/pdf", "application/x-pdf"):
                                echt = "application/pdf"
                        if echt == "application/octet-stream":
                            if ct.startswith("audio/") or ct.startswith("video/"):
                                continue  # voicemail-geluidsbestand e.d.: geen recept, geen waarschuwing nodig
                            overgeslagen.append({"naam": naam or "(zonder naam)", "type": ct, "grootte": len(inhoud)})
                            print(f"[Poll] Bijlage NIET herkend: {naam!r} ({ct}, {len(inhoud)} bytes, begin={inhoud[:8]!r})")
                            continue
                        # Afbeeldingen tellen alleen als echte bijlage (Content-Disposition: attachment), of als het
                        # een flinke foto/scan is zonder Content-ID. Logo's in handtekeningen of mailtemplates
                        # (bijv. Clearvox-voicemailmails) zijn inline/klein en met Content-ID ingesloten: negeren.
                        if echt.startswith("image/") and "attachment" not in cd:
                            if cid or len(inhoud) < 60000:
                                continue
                        b64_data = _b64.b64encode(inhoud).decode()
                        if any(b["data"] == b64_data for b in bijlagen):
                            continue  # dezelfde bijlage (bijv. door doorgestuurde mail) niet dubbel
                        if not naam:
                            naam = f"bijlage_{len(bijlagen)+1}" + {"application/pdf": ".pdf", "image/jpeg": ".jpg",
                                                                  "image/png": ".png", "image/gif": ".gif",
                                                                  "image/webp": ".webp"}.get(echt, "")
                        bijlagen.append({"naam": naam, "type": echt, "data": b64_data})
                        print(f"[Poll] Bijlage gevonden: {naam} (opgegeven {ct}, werkelijk {echt}, {len(inhoud)} bytes)")
                tekst = (onderwerp + " " + body).lower()
                if any(t in tekst for t in ["herhaalrecept", "herhaling", "iter"]):
                    email_type = "herhaalrecept"
                elif any(t in tekst for t in ["recept", "voorschrift", "medicijn", "bijlage"]) or bijlagen:
                    email_type = "nieuw_recept"
                else:
                    email_type = "overig"
                _sla_email_op({
                    "uid": uid_str, "onderwerp": onderwerp or "(geen onderwerp)",
                    "afzender": afz_email, "afzender_naam": afz_naam,
                    "datum": msg.get("Date", "")[:25], "body": body[:2000],
                    "bijlagen": bijlagen, "heeft_bijlage": bool(bijlagen),
                    "overgeslagen_bijlagen": overgeslagen,
                    "ongelezen": True, "type": email_type,
                })
                print(f"[Poll] OK: {onderwerp[:50]}")
            except Exception as e:
                print(f"[Poll] Fout {uid_str}: {e}")
        conn.logout()
    except Exception as e:
        print(f"[Poll] IMAP fout: {e}")


async def _email_poller_loop():
    interval = int(os.getenv("POLL_INTERVAL_SEC", "60"))
    print(f"[Poller] Gestart, interval: {interval}s")
    while True:
        await _poll_eenmalig()
        await asyncio.sleep(interval)


def _verplaats_email_imap(uid_str: str) -> bool:
    imap_server = os.getenv("IMAP_SERVER", "")
    imap_port   = int(os.getenv("IMAP_PORT", "993"))
    imap_user   = os.getenv("IMAP_USER", "")
    imap_pass   = os.getenv("IMAP_PASS", "")
    # Zelfde instelbare mappen als _poll_eenmalig hierboven.
    inbox_map = os.getenv("IMAP_INBOX_FOLDER", "INBOX.1_Recepten_inkomend")
    afgehandeld_map = os.getenv("IMAP_AFGEHANDELD_FOLDER", "INBOX.2_Afgehandeld")
    if not all([imap_server, imap_user, imap_pass]):
        return False
    try:
        conn = _imaplib.IMAP4_SSL(imap_server, imap_port, timeout=15)
        conn.login(imap_user, imap_pass)
        conn.select(inbox_map)
        try:
            status, sel_data = conn.select(afgehandeld_map)
            if status != "OK":
                conn.create(afgehandeld_map)
            conn.select(inbox_map)
        except Exception:
            pass
        uid_bytes = uid_str.encode() if isinstance(uid_str, str) else uid_str
        result, data = conn.uid("COPY", uid_bytes, afgehandeld_map)
        print(f"[IMAP] COPY uid={uid_str} -> {afgehandeld_map}: {result} | server-respons: {data}")
        if result == "OK":
            conn.uid("STORE", uid_bytes, "+FLAGS", "(\\Deleted)")
            conn.expunge()
            conn.logout()
            print(f"[IMAP] Verplaatst: {uid_str}")
            return True
        _, check = conn.uid("SEARCH", None, f"UID {uid_str}")
        print(f"[IMAP] COPY mislukt. UID {uid_str} nog in '{inbox_map}': {check[0] if check else 'onbekend'}")
        conn.logout()
        return False
    except Exception as e:
        print(f"[IMAP] Fout: {e}")
        return False


def _verwijder_emails_niet_in(huidige_uids: set):
    """Verwijdert lokale e-mailrecords waarvan de UID niet meer in de huidige INBOX-set zit."""
    _init_email_db()
    conn = _sqlite3.connect(_DB_PAD)
    try:
        rows = conn.execute("SELECT uid FROM emails").fetchall()
        te_verwijderen = [r[0] for r in rows if r[0] not in huidige_uids]
        for uid in te_verwijderen:
            conn.execute("DELETE FROM emails WHERE uid = ?", (uid,))
        if te_verwijderen:
            conn.commit()
            print(f"[Poll] {len(te_verwijderen)} verouderde e-mail(s) uit cache verwijderd")
    finally:
        conn.close()


# === SMARTHUB INTEGRATIE ===
SMARTHUB_URL = os.getenv("SMARTHUB_URL", "https://smarthub-dev.smartmed.cloud/api/integrations/care/orders")
SMARTHUB_ORG = os.getenv("SMARTHUB_ORG", "SMARTMED")

# PRK-code mapping: WooCommerce productnaam → SmartHUB artikel
SMARTHUB_MEDICIJNEN = {
    "amitriptyline 5% in dimethylsulfoxide 50% saw": {"code": "90981758", "name": "AMITRIPTYLINE 5% IN DIMETHYLSULFOXIDE 50% SAW"},
    "baclofen 5% fenytoine 5% saw": {"code": "90062753", "name": "BACLOFEN 5%/ FENYTOINE 5% SAW CREME 30G"},
    "amitriptyline 10% in dimethylsulfoxide 50% saw": {"code": "90022256", "name": "AMITRIPTYLINE 10% IN DIMETHYLSULFOXIDE 50% SAW 30G"},
    "gabapentine 10% saw": {"code": "90900764", "name": "GABAPENTINE 10% SAW CREME 30G"},
    "clonidine 0,2% saw": {"code": "90860267", "name": "CLONIDINE 0,2% SAW CREME 30G"},
    "amitriptyline 10% saw": {"code": "90536291", "name": "AMITRIPTYLINE 10% SAW CREME 10%"},
    "ketamine 10% saw": {"code": "90576788", "name": "KETAMINE 10% SAW CREME 30G"},
    "tretinoine 0,05% saw": {"code": "90071960", "name": "TRETINOINE 0,05% SAW CREME"},
    "tretinoine 0,02% saw": {"code": "90031463", "name": "TRETINOINE 0,02% SAW CREME"},
    "proefbehandeling kopsky": {"code": "90143747", "name": "PROEFBEHANDELING PIJNSTILLENDE CREMES SAW KOPSKY"},
    "fenytoine 10% saw": {"code": "90698279", "name": "FENYTOINE 10% SAW CREME 30G"},
    "clonidine 0,1% saw": {"code": "90819770", "name": "CLONIDINE 0,1% SAW CREME 30G"},
    "amitriptyline 5% saw": {"code": "90495794", "name": "AMITRIPTYLINE 5% SAW CREME 30g"},
    "proefbehandeling v02": {"code": "90990965", "name": "PROEFBEHANDELING PIJNSTILLENDE CREMES SAW V02"},
    "fenytoine 5% saw": {"code": "90657782", "name": "FENYTOINE 5% SAW CREME 30G"},
    "baclofen 5% saw": {"code": "90617285", "name": "BACLOFEN 5% SAW CREME 30G"},
    "fenytoine 20% saw": {"code": "90738776", "name": "FENYTOINE 20% SAW CREME 30G"},
    "tretinoine 0,1% saw": {"code": "90112457", "name": "TRETINOINE 0,1% SAW CREME"},
    "ketamine 10% in saw": {"code": "90209096", "name": "KETAMINE 10% IN SAW CREME"},
    "amitriptilyne 5% in dsmo 50% saw": {"code": "90249593", "name": "AMITRIPTILYNE 5% IN DSMO 50% SAW"},
}

def _woorden_voor_match(s: str) -> list:
    """
    Zelfde normalisatie/opsplitsing als _woordenVoorMatch in gedeeld.js —
    zodat medicijn-matching in de backend en de frontend-dropdown consistent
    zijn (en dezelfde bug-klasse hier niet opnieuw kan ontstaan).
    """
    import re
    import unicodedata as _ud
    genorm = _ud.normalize('NFD', (s or '').lower())
    genorm = ''.join(c for c in genorm if _ud.category(c) != 'Mn')
    genorm = re.sub(r'(\d+)\s*mg\s*/\s*g\b', lambda m: f"{int(m.group(1)) / 10:g}%", genorm)
    return [w for w in re.split(r'[^a-z0-9]+', genorm) if len(w) >= 3 or w.isdigit()]


def _eerste_woord_komt_overeen(tekst: str, kandidaat: str) -> bool:
    """
    Het eerste woord (bij Nederlandse apotheeknamen vrijwel altijd de
    werkzame stof) moet overeenkomen — voorkomt dat twee totaal verschillende
    medicijnen (bijv. Baclofen en Ketamine) alsnog een hoge fuzzy-score
    krijgen puur omdat ze generieke woorden delen ("SAW", "crème", een
    percentage). Zelfde beveiliging als _besteNaamMatch in gedeeld.js.
    """
    woorden_tekst = _woorden_voor_match(tekst)
    woorden_kandidaat = _woorden_voor_match(kandidaat)
    if not woorden_tekst or not woorden_kandidaat:
        return False
    a, b = woorden_tekst[0], woorden_kandidaat[0]
    return a == b or a.startswith(b) or b.startswith(a)


# Directe koppeling tussen elke MEDICIJN_OPTIES-dropdown-waarde (gedeeld.js,
# exact dezelfde strings — het eerste element van elke rij daar) en de
# bijbehorende SmartHUB-artikelcode. Voor een keuze uit onze eigen,
# gecontroleerde lijst is fuzzy matching niet nodig: we WETEN precies welk
# artikel bedoeld wordt, dus geen risico op een verkeerd artikel (zoals
# Baclofen dat op Ketamine matchte) puur door gedeelde generieke woorden.
MEDICIJN_OPTIES_ARTIKELCODES = {
    "Amitriptyline crème 5% (SAW-crème)": {"code": "90495794", "name": "AMITRIPTYLINE 5% SAW CREME 30g"},
    "Amitriptyline crème 5% in DMSO 50% (SAW-crème)": {"code": "90981758", "name": "AMITRIPTYLINE 5% IN DIMETHYLSULFOXIDE 50% SAW"},
    "Amitriptyline crème 10% (SAW-crème)": {"code": "90536291", "name": "AMITRIPTYLINE 10% SAW CREME 10%"},
    "Amitriptyline crème 10% in DMSO 50% (SAW-crème)": {"code": "90022256", "name": "AMITRIPTYLINE 10% IN DIMETHYLSULFOXIDE 50% SAW 30G"},
    "Baclofen crème 5% (SAW-crème)": {"code": "90617285", "name": "BACLOFEN 5% SAW CREME 30G"},
    "Baclofen 5% / Fenytoïne 5% (SAW-crème)": {"code": "90062753", "name": "BACLOFEN 5%/ FENYTOINE 5% SAW CREME 30G"},
    "Clonidine crème 0,1% (SAW-crème)": {"code": "90819770", "name": "CLONIDINE 0,1% SAW CREME 30G"},
    "Clonidine crème 0,2% (SAW-crème)": {"code": "90860267", "name": "CLONIDINE 0,2% SAW CREME 30G"},
    "Fenytoïne crème 5% (SAW-crème)": {"code": "90657782", "name": "FENYTOINE 5% SAW CREME 30G"},
    "Fenytoïne crème 10% (SAW-crème)": {"code": "90698279", "name": "FENYTOINE 10% SAW CREME 30G"},
    "Fenytoïne crème 20% (SAW-crème)": {"code": "90738776", "name": "FENYTOINE 20% SAW CREME 30G"},
    "Gabapentine crème 10% (SAW-crème)": {"code": "90900764", "name": "GABAPENTINE 10% SAW CREME 30G"},
    "Ketamine crème 10% (SAW-crème)": {"code": "90576788", "name": "KETAMINE 10% SAW CREME 30G"},
    "Ketamine crème 10% in SAW (SAW-crème)": {"code": "90209096", "name": "KETAMINE 10% IN SAW CREME"},
    "Tretinoïne crème 0.02% FNA - tegen huidveroudering (30 gram)": {"code": "90031463", "name": "TRETINOINE 0,02% SAW CREME"},
    "Tretinoïne crème 0.05% FNA - tegen huidveroudering (30 gram)": {"code": "90071960", "name": "TRETINOINE 0,05% SAW CREME"},
    "Tretinoïne crème 0.1% FNA - tegen huidveroudering (30 gram)": {"code": "90112457", "name": "TRETINOINE 0,1% SAW CREME"},
    "Proefbehandeling pijnstillende crèmes SAW Kopsky": {"code": "90143747", "name": "PROEFBEHANDELING PIJNSTILLENDE CREMES SAW KOPSKY"},
    "Proefbehandeling pijnstillende crèmes SAW V02": {"code": "90990965", "name": "PROEFBEHANDELING PIJNSTILLENDE CREMES SAW V02"},
    # Tadalafil + LDN (Naltrexon Low Dose): artikelcodes ontvangen van Gijs op
    # 11 okt 2026 (Permutaties_Farmamed_sjabloon_GDR.xlsx, tabblad
    # 'Veranderen') — deze stonden tot nu toe expres NIET in deze lijst
    # (zie het oude commentaar hieronder), waardoor er 'ONBEKEND' werd
    # verstuurd naar SmartHUB en dat terecht werd afgewezen met
    # "Article ... NotFound". De 'waarde' hier is letterlijk de eerste
    # kolom (dropdown-waarde) uit MEDICIJN_OPTIES in gedeeld.js.
    "Tadalafil 5mg tabletten op recept (Sandoz)": {"code": "90691841", "name": "TADALAFIL TABLET FILMOMHULD SAW 5MG"},
    "Tadalafil 10mg tabletten op recept (Sandoz)": {"code": "90096812", "name": "TADALAFIL TABLET FILMOMHULD SAW 10MG"},
    "Tadalafil 20mg tabletten op recept (Sandoz)": {"code": "90137309", "name": "TADALAFIL TABLET FILMOMHULD SAW 20MG"},
    "LDN (Naltrexon Low Dose) 0,5mg capsules": {"code": "90772835", "name": "LDN SAW CAPSULE 0.5MG"},
    "LDN (Naltrexon Low Dose) 1,0mg capsules": {"code": "90813332", "name": "LDN SAW CAPSULE 1.0MG"},
    "LDN (Naltrexon Low Dose) 1,5mg capsules": {"code": "90853829", "name": "LDN SAW CAPSULE 1.5MG"},
    "LDN (Naltrexon Low Dose) 2,0mg capsules": {"code": "90894326", "name": "LDN SAW CAPSULE 2.0MG"},
    "LDN (Naltrexon Low Dose) 2,5mg capsules": {"code": "90934823", "name": "LDN SAW CAPSULE 2.5MG"},
    "LDN (Naltrexon Low Dose) 3,0mg capsules": {"code": "90975320", "name": "LDN SAW CAPSULE 3.0MG"},
    "LDN (Naltrexon Low Dose) 4,5mg capsules": {"code": "90015818", "name": "LDN SAW CAPSULE 4.5MG"},
    "LDN (Naltrexon Low Dose) druppels 5mg/ml": {"code": "90056315", "name": "LDN SAW DRUPPELS 5MG/ML - 10ML"},
    # 'Isoso in Lidocaine' en 'Oxybutynine' staan bewust NOG STEEDS NIET in
    # deze lijst — die komen niet voor in de Excel hierboven, dus daar is nog
    # steeds geen bekende SmartHUB-artikelcode voor; die vallen terug op de
    # database-opzoeking/fuzzy-match/'ONBEKEND' hieronder, in plaats van dat
    # hier een gok wordt vastgelegd.
}


def _zoek_smarthub_artikel(productnaam: str) -> dict:
    """
    Matcht WooCommerce productnaam aan SmartHUB artikel (code + naam) voor
    het article-veld in de JSON.

    Volgorde: 1) exacte koppeling met een MEDICIJN_OPTIES-dropdownwaarde
    (MEDICIJN_OPTIES_ARTIKELCODES — geen giswerk, want de medewerker koos dit
    letterlijk uit onze eigen, gecontroleerde lijst), 2) database
    (medicijnen.article_code — hier komen zowel eigen SAW-crèmes als
    'gewone' Z-index-artikelen zoals Tadalafil binnen via
    sync_artikelcodes.py), 3) de hardgecodeerde SMARTHUB_MEDICIJNEN-lijst
    (legacy, dekt alleen de eigen crèmes), 4) 'ONBEKEND' als niets matcht.
    Stappen 2-3 gebruiken fuzzy matching (met de eis dat de werkzame stof/
    eerste woord overeenkomt) — alleen relevant voor productnamen die niet
    letterlijk uit de dropdown komen, bijv. nog niet-gereconcilieerde
    OCR-tekst.
    """
    if productnaam in MEDICIJN_OPTIES_ARTIKELCODES:
        return MEDICIJN_OPTIES_ARTIKELCODES[productnaam]

    db_artikel = _zoek_article_code_en_naam(productnaam)
    if db_artikel:
        return db_artikel

    import unicodedata as _ud
    from rapidfuzz import fuzz

    def _norm(s):
        # Verwijder diakritische tekens (ï→i, é→e) en normaliseer
        s = _ud.normalize('NFD', s)
        s = ''.join(c for c in s if _ud.category(c) != 'Mn')
        return s.lower().strip()

    naam_norm = _norm(productnaam)

    # Exacte substring match eerst — ook hier het eerste woord vereisen,
    # anders kan een kort, generiek deel van de naam (bijv. "5% saw") al
    # genoeg zijn voor een verkeerde substring-match.
    for sleutel, artikel in SMARTHUB_MEDICIJNEN.items():
        sleutel_norm = _norm(sleutel)
        if (sleutel_norm in naam_norm or naam_norm in sleutel_norm) and _eerste_woord_komt_overeen(productnaam, sleutel):
            return artikel

    # Fuzzy match met genormaliseerde namen — alleen kandidaten waarvan het
    # eerste woord (de werkzame stof) overeenkomt.
    beste_score = 0
    beste_artikel = None
    for sleutel, artikel in SMARTHUB_MEDICIJNEN.items():
        if not _eerste_woord_komt_overeen(productnaam, sleutel):
            continue
        sleutel_norm = _norm(sleutel)
        score = max(
            fuzz.token_set_ratio(naam_norm, sleutel_norm),
            fuzz.partial_ratio(naam_norm, sleutel_norm),
        )
        if score > beste_score:
            beste_score = score
            beste_artikel = artikel

    if beste_score >= 60:
        return beste_artikel

    return {"code": "ONBEKEND", "name": productnaam.upper()}


def _zoek_article_code_en_naam(productnaam: str) -> dict | None:
    """Zoekt {code, name} op in de database (medicijnen.article_code) via
    dezelfde fuzzy-matchlogica als _zoek_article_code. Geeft None terug als
    er geen code bekend is, zodat de aanroeper op de oude bronnen kan terugvallen."""
    from rapidfuzz import fuzz
    if not productnaam or not _DATABASE_URL:
        return None
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT article_code, naam_smarthub, naam_woocommerce FROM medicijnen WHERE article_code IS NOT NULL AND article_code <> ''")
        rijen = cur.fetchall()
        beste_score, beste = 0, None
        naam_norm = _normaliseer_naam(productnaam)
        for rij in rijen:
            for veld in [rij[1] or "", rij[2] or ""]:
                if not veld or not _eerste_woord_komt_overeen(productnaam, veld):
                    continue
                score = max(
                    fuzz.token_set_ratio(naam_norm, _normaliseer_naam(veld)),
                    fuzz.partial_ratio(naam_norm, _normaliseer_naam(veld)),
                )
                if score > beste_score:
                    beste_score = score
                    beste = {"code": rij[0], "name": (rij[1] or rij[2] or productnaam).upper()}
        return beste if beste_score >= 60 else None
    finally:
        cur.close()
        conn.close()


@app.get("/api/zoek-artikel")
async def zoek_artikel(naam: str = ""):
    """Zoekt de SmartHUB-artikelcode + -naam op voor een medicijnnaam — dezelfde
    matching (medicijnen.article_code, dan SMARTHUB_MEDICIJNEN, dan 'ONBEKEND')
    als /api/verstuur-smarthub daadwerkelijk gebruikt bij het versturen."""
    if not naam:
        return JSONResponse(content={"code": "", "name": ""})
    return JSONResponse(content=_zoek_smarthub_artikel(naam))


async def _bouw_en_bewaar_smarthub_bericht(order_id, client_bericht=None, client_patient_id=None):
    """
    Bouwt het SmartHUB-verstrekkingsverzoek-bericht en slaat de reconciliatie
    (patiënt, voorschrijver, medicijn, order) op in onze eigen database.

    Gedeeld door 'Goedkeuren' (/api/order/{id}/bevestig-verwerking — alleen
    de lokale opslag, geen extern bericht) en 'SmartHUB versturen'
    (/api/verstuur-smarthub — dezelfde opslag, plus het bericht ook echt naar
    SmartHUB sturen). Beide gebruiken dus precies dezelfde brondata en
    dezelfde opslaglogica; geen kans meer dat de twee uit elkaar lopen.

    Idempotent: _zoek_of_maak_patient/_zoek_of_maak_voorschrijver/
    _sla_order_op zijn allemaal find-or-create/upsert, dus meerdere keren
    aanroepen voor dezelfde order (bijv. eerst bij Goedkeuren, later nog een
    keer bij SmartHUB versturen) overschrijft niets verkeerd — het werkt de
    bestaande rij bij in plaats van 'm te dupliceren.

    Retourneert (smarthub_bericht, opslag_fout). opslag_fout is None bij
    succes, anders een leesbare foutmelding — wordt nu ECHT teruggegeven aan
    de aanroeper, niet meer alleen naar de server-log geprint.
    """
    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    resp = http_requests.get(
        f"{wc_url}/wp-json/wc/v3/orders/{order_id}",
        headers=_wc_auth(wc_key, wc_secret),
        timeout=10,
    )
    if resp.status_code != 200:
        return None, f"Order niet gevonden: HTTP {resp.status_code}"

    order = resp.json()
    billing = order.get("billing", {})
    meta = {m["key"]: m["value"] for m in order.get("meta_data", [])}
    items = order.get("line_items", [])

    from datetime import datetime

    if client_bericht:
        smarthub_bericht = client_bericht
        c = smarthub_bericht.get("client", {})
        item0 = (smarthub_bericht.get("items") or [{}])[0]
        voorschrijver = item0.get("prescription", {}).get("prescriber", {})
        artikel = item0.get("article", {})
        geboortedatum = c.get("dateOfBirth", "")
        bsn = c.get("socialSecurityNumber", "")
        voorschrijver_naam = voorschrijver.get("name") or "Onbekende voorschrijver"
        voorschrijver_agb = voorschrijver.get("code") or ""
        productnaam = artikel.get("name", "")
        hoeveelheid = item0.get("quantity", {}).get("value") or 1
        recept_datum = item0.get("prescription", {}).get("date") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # Voor _zoek_of_maak_patient (alleen gebruikt als client_patient_id
        # ontbreekt): naam/email uit het bevestigde bericht, niet uit de
        # mogelijk-nog-onjuiste ruwe WooCommerce-billing.
        contacten = c.get("contacts", [])
        billing = {
            **billing,
            "first_name": c.get("firstname", billing.get("first_name", "")),
            "last_name": c.get("surname", billing.get("last_name", "")),
            "email": next((ct["value"] for ct in contacten if ct.get("type") == "Email"), billing.get("email", "")),
            "phone": next((ct["value"] for ct in contacten if ct.get("type") == "Phone"), billing.get("phone", "")),
        }
    else:
        shipping = order.get("shipping", {})
        adres = shipping if shipping.get("address_1") else billing

        geboortedatum_raw = meta.get("billing_birth") or meta.get("_billing_birth") or ""
        geboortedatum = geboortedatum_raw[:10] if geboortedatum_raw else ""
        bsn = (meta.get("billing_bsn") or meta.get("_billing_bsn") or meta.get("bsn") or "").strip()
        email = billing.get("email", "")
        telefoon = billing.get("phone", "")

        voorschrijver_naam = meta.get("voorschrijver") or "Onbekende voorschrijver"
        voorschrijver_agb = meta.get("agb_code") or ""

        productnaam = items[0]["name"] if items else ""
        artikel = _zoek_smarthub_artikel(productnaam)
        hoeveelheid = int(items[0].get("quantity", 1)) if items else 1

        recept_datum = meta.get("recept_datum") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        smarthub_bericht = {
            "organizationCode": SMARTHUB_ORG,
            "code": str(order_id),
            "system": "Farmamed",
            "client": {
                "code": email or str(order_id),
                "initials": billing.get("first_name", "")[:1] + "." if billing.get("first_name") else "",
                "firstname": billing.get("first_name", ""),
                "surname": billing.get("last_name", ""),
                "name": f"{billing.get('first_name','')} {billing.get('last_name','')}".strip(),
                "dateOfBirth": geboortedatum,
                "socialSecurityNumber": bsn,
                "contacts": [c for c in [
                    {"type": "Email", "value": email} if email else None,
                    {"type": "Phone", "value": telefoon} if telefoon else None,
                ] if c],
            },
            "items": [
                {
                    "article": {
                        "code": artikel["code"],
                        "name": artikel["name"],
                        "system": "CUSTOM.Article",
                    },
                    "quantity": {
                        "type": "Package",
                        "value": hoeveelheid,
                    },
                    "prescription": {
                        "code": str(order_id),
                        "date": recept_datum,
                        "prescriber": {
                            "code": voorschrijver_agb or "00000000",
                            "name": voorschrijver_naam,
                            "system": "NL_AGB",
                        },
                    },
                }
            ],
            "delivery": {
                "type": "Shipper",
                "code": "SendCloud",
                "address": {
                    "line": adres.get("address_1", ""),
                    "postalCode": adres.get("postcode", "").replace(" ", ""),
                    "city": adres.get("city", ""),
                },
            },
        }

    # organizationCode is server-config, geen keuze van de medewerker — altijd
    # hier zetten (ook als de client al een bericht meestuurde), zodat een
    # afwijkende SMARTHUB_ORG-instelling nooit per ongeluk genegeerd wordt.
    smarthub_bericht["organizationCode"] = SMARTHUB_ORG

    # Sla op in eigen Farmamed database
    try:
        patient_id = client_patient_id or _zoek_of_maak_patient(billing, bsn, geboortedatum)
        voorschrijver_id = _zoek_of_maak_voorschrijver(voorschrijver_naam, voorschrijver_agb)
        medicijn_id = _zoek_medicijn_id(productnaam)
        _sla_order_op(
            wc_order_id=str(order_id),
            patient_id=patient_id,
            voorschrijver_id=voorschrijver_id,
            medicijn_id=medicijn_id,
            hoeveelheid=hoeveelheid,
            recept_datum=recept_datum,
        )
        return smarthub_bericht, None
    except Exception as e:
        print(f"[SmartHUB] DB fout: {e}")
        return smarthub_bericht, str(e)


@app.post("/api/order/{order_id}/bevestig-verwerking")
async def bevestig_verwerking(order_id: int, request: Request):
    """
    Hoort bij de 'Goedkeuren'-knop in Orders: slaat de door de medewerker
    bevestigde reconciliatie (patiënt, voorschrijver, medicijn) DIRECT op in
    onze eigen database — onafhankelijk van of er ooit op '📡 SmartHUB'
    gedrukt wordt. Voorheen gebeurde deze opslag alleen als bijeffect van het
    versturen naar SmartHUB, waardoor 'Goedkeuren + recept downloaden'
    zonder ook op SmartHUB te drukken niets opsloeg — terwijl dat wél als
    afgerond aanvoelde.
    """
    body = await request.json()
    client_bericht = body.get("bericht")
    client_patient_id = body.get("patient_id")

    _, opslag_fout = await _bouw_en_bewaar_smarthub_bericht(order_id, client_bericht, client_patient_id)
    if opslag_fout:
        return JSONResponse(content={"ok": False, "fout": opslag_fout})
    return JSONResponse(content={"ok": True})


@app.post("/api/verstuur-smarthub")
async def verstuur_smarthub(request: Request):
    """
    Verstuurt een verstrekkingsverzoek naar SmartHUB.

    Als de client een 'bericht' meestuurt (het exacte JSON-object dat al als
    preview is getoond — opgebouwd uit de door de medewerker bevestigde
    velden in de vergelijkingstabel, incl. eventuele correcties), wordt dát
    ONGEWIJZIGD verstuurd. Zonder 'bericht' (backwards compatible, oudere
    aanroepen) valt deze route terug op de oude aanpak: alles zelf afleiden
    uit de ruwe WooCommerce-order.

    De lokale opslag (patiënt/voorschrijver/order) gebeurt normaliter al bij
    'Goedkeuren' (zie /api/order/{id}/bevestig-verwerking hierboven) — deze
    route doet het hier nog een keer (idempotent, dus onschadelijk) voor het
    geval SmartHUB verstuurd wordt zonder dat Goedkeuren is langsgekomen.
    """
    body = await request.json()
    order_id = body.get("order_id")
    client_bericht = body.get("bericht")
    client_patient_id = body.get("patient_id")

    if not order_id:
        return JSONResponse(content={"ok": False, "fout": "Geen order_id opgegeven"})

    smarthub_bericht, opslag_fout = await _bouw_en_bewaar_smarthub_bericht(order_id, client_bericht, client_patient_id)
    if smarthub_bericht is None:
        return JSONResponse(content={"ok": False, "fout": opslag_fout})
    if opslag_fout:
        print(f"[SmartHUB] Lokale opslag mislukt, bericht wordt wél verstuurd: {opslag_fout}")

    # Verstuur naar SmartHUB
    try:
        smarthub_resp = http_requests.post(
            SMARTHUB_URL,
            json=smarthub_bericht,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=15,
        )
        ok = smarthub_resp.status_code == 200
        print(f"[SmartHUB] HTTP {smarthub_resp.status_code}: {smarthub_resp.text[:500]}")
        print(f"[SmartHUB] Bericht: {json.dumps(smarthub_bericht, ensure_ascii=False)[:500]}")
        # Markeer als verstuurd in DB
        if ok:
            _vk_zet(order_id, "smarthub")
            try:
                conn = _pg_conn()
                cur = conn.cursor()
                cur.execute(
                    "UPDATE orders SET smarthub_verstuurd=1, smarthub_verstuurd_op=NOW(), smarthub_response=%s WHERE wc_order_id=%s",
                    (smarthub_resp.text[:500], str(order_id))
                )
                conn.commit()
                cur.close()
                conn.close()
            except Exception:
                pass
        # Bij een foutstatus (bijv. 400) stuurt SmartHUB vaak een JSON-body
        # terug met de PRECIEZE validatiereden (welk veld, welke regel) — die
        # moet de medewerker te zien krijgen in plaats van alleen "HTTP 400",
        # anders is er niets om op te sturen naar SmartHUB-support of zelf te
        # herleiden. We proberen eerst een leesbaar veld uit de JSON-body te
        # pakken (message/error/title/detail — SmartHUB gebruikt niet overal
        # exact dezelfde sleutel), en vallen terug op de ruwe tekst.
        smarthub_foutdetail = None
        if not ok:
            try:
                foutbody = smarthub_resp.json()
                if isinstance(foutbody, dict):
                    smarthub_foutdetail = (
                        foutbody.get("message") or foutbody.get("error")
                        or foutbody.get("title") or foutbody.get("detail")
                        or foutbody.get("errors")
                    )
                    if isinstance(smarthub_foutdetail, (list, dict)):
                        smarthub_foutdetail = json.dumps(smarthub_foutdetail, ensure_ascii=False)
            except Exception:
                pass
            if not smarthub_foutdetail:
                smarthub_foutdetail = smarthub_resp.text[:500] or None
        return JSONResponse(content={
            "ok": ok,
            "status_code": smarthub_resp.status_code,
            "fout": None if ok else f"HTTP {smarthub_resp.status_code}: {smarthub_foutdetail}" if smarthub_foutdetail else f"HTTP {smarthub_resp.status_code}",
            "bericht": smarthub_bericht,
            "response": smarthub_resp.text[:500],
            "opslag_fout": opslag_fout,
        })
    except Exception as e:
        return JSONResponse(content={"ok": False, "fout": str(e), "bericht": smarthub_bericht, "opslag_fout": opslag_fout})


@app.get("/patient", response_class=HTMLResponse)
async def patient_pagina():
    html_path = BASE_DIR / "templates" / "patient.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/api/zoek-patient")
async def zoek_patient(q: str = ""):
    """Zoekt patiënten op email, naam, telefoon of BSN."""
    if not q or len(q) < 2:
        return JSONResponse(content={"patienten": []})
    if not _DATABASE_URL:
        return JSONResponse(content={"fout": "Geen database verbinding"})
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        zoek = f"%{q.lower()}%"
        # Telefoonnummers kunnen in allerlei notaties staan (spaties, streepjes,
        # +31 vs 06). Vergelijk daarom OOK op alleen-cijfers, naast de normale
        # LIKE-vergelijking (die voor naam/email/BSN blijft werken zoals altijd).
        q_cijfers = _normaliseer_telefoon(q)
        cur.execute("""
            SELECT id, email, voornaam, achternaam, geboortedatum,
                   bsn, telefoon, adres, postcode, plaats
            FROM patienten
            WHERE LOWER(email) LIKE %s
               OR LOWER(achternaam) LIKE %s
               OR LOWER(voornaam || ' ' || achternaam) LIKE %s
               OR telefoon LIKE %s
               OR bsn LIKE %s
               OR (%s <> '' AND regexp_replace(COALESCE(telefoon,''), '[^0-9]', '', 'g') LIKE %s)
            ORDER BY achternaam, voornaam
            LIMIT 20
        """, (zoek, zoek, zoek, zoek, zoek, q_cijfers, f"%{q_cijfers}%"))
        cols = [d[0] for d in cur.description]
        rijen = [dict(zip(cols, r)) for r in cur.fetchall()]
        # Als geen resultaten in PostgreSQL, zoek ook in WooCommerce
        if not rijen and len(q) >= 3:
            wc_url = os.getenv("WC_URL",""); wc_key = os.getenv("WC_KEY",""); wc_secret = os.getenv("WC_SECRET","")
            try:
                resp = http_requests.get(
                    f"{wc_url}/wp-json/wc/v3/orders",
                    headers=_wc_auth(wc_key, wc_secret),
                    params={"search": q, "per_page": 10, "orderby": "date", "order": "desc"},
                    timeout=8,
                )
                if resp.status_code == 200:
                    gezien = set()
                    for o in (resp.json() if isinstance(resp.json(), list) else []):
                        billing = o.get("billing", {})
                        naam_wc = f"{billing.get('first_name','')} {billing.get('last_name','')}".strip()
                        sleutel = naam_wc.lower()
                        if sleutel in gezien or not naam_wc:
                            continue
                        gezien.add(sleutel)
                        rijen.append({
                            "id": None,
                            "email": billing.get("email", ""),
                            "voornaam": billing.get("first_name", ""),
                            "achternaam": billing.get("last_name", ""),
                            "geboortedatum": "",
                            "bsn": "",
                            "telefoon": billing.get("phone", ""),
                            "adres": billing.get("address_1", ""),
                            "postcode": billing.get("postcode", ""),
                            "plaats": billing.get("city", ""),
                            "bron": "woocommerce",
                        })
            except Exception as e:
                print(f"[zoek-patient] WC fout: {e}")

        return JSONResponse(content={"patienten": rijen})
    finally:
        cur.close()
        conn.close()


@app.get("/api/medicijn-permutaties")
async def get_medicijn_permutaties():
    """
    Geeft voor elk medicijn de toegestane D/-hoeveelheden en S/-gebruiksopties
    terug (uit sync_permutaties.py), zodat de vergelijkingstabel deze als
    dropdowns kan tonen i.p.v. vrije tekst. Klein datavolume (~20 medicijnen)
    — bedoeld om één keer opgehaald te worden, niet per medicijnwissel.
    """
    if not _DATABASE_URL:
        return JSONResponse(content={"medicijnen": []})
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT id, naam_smarthub, naam_woocommerce, naam_canoniek, eenheid_type, verpakkingsgrootte
            FROM medicijnen
        """)
        medicijnen_rijen = cur.fetchall()

        cur.execute("SELECT medicijn_id, hoeveelheid FROM medicijn_hoeveelheden ORDER BY hoeveelheid")
        hoeveelheden_per_medicijn = {}
        for mid, hoeveelheid in cur.fetchall():
            hoeveelheden_per_medicijn.setdefault(mid, []).append(hoeveelheid)

        cur.execute("SELECT medicijn_id, code, is_standaard FROM medicijn_gebruik_opties ORDER BY is_standaard DESC, code")
        gebruik_per_medicijn = {}
        for mid, code, is_standaard in cur.fetchall():
            gebruik_per_medicijn.setdefault(mid, []).append({"code": code, "is_standaard": is_standaard})

        resultaat = []
        for mid, naam_sh, naam_wc, naam_can, eenheid_type, verpakkingsgrootte in medicijnen_rijen:
            resultaat.append({
                "naam_smarthub": naam_sh, "naam_woocommerce": naam_wc, "naam_canoniek": naam_can,
                "eenheid_type": eenheid_type, "verpakkingsgrootte": verpakkingsgrootte,
                "hoeveelheden": hoeveelheden_per_medicijn.get(mid, []),
                "gebruik_opties": gebruik_per_medicijn.get(mid, []),
            })
        return JSONResponse(content={"medicijnen": resultaat})
    finally:
        cur.close()
        conn.close()


@app.get("/api/patient/{patient_id}")
async def get_patient(patient_id: int):
    """Haalt volledige patiëntdatasheet op inclusief alle orders."""
    if not _DATABASE_URL:
        return JSONResponse(content={"fout": "Geen database verbinding"})
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        # Patiëntgegevens, inclusief de (laatst bekende) voorschrijver
        cur.execute("""
            SELECT p.id, p.email, p.voornaam, p.achternaam, p.geboortedatum,
                   p.bsn, p.telefoon, p.adres, p.postcode, p.plaats, p.wc_customer_id,
                   p.aangemaakt_op, p.bijgewerkt_op,
                   p.voorschrijver_id, p.voorschrijver_datum,
                   v.agb_code, v.naam, v.email, v.telefoon
            FROM patienten p
            LEFT JOIN voorschrijvers v ON v.id = p.voorschrijver_id
            WHERE p.id = %s
        """, (patient_id,))
        cols = ["id", "email", "voornaam", "achternaam", "geboortedatum",
                "bsn", "telefoon", "adres", "postcode", "plaats", "wc_customer_id",
                "aangemaakt_op", "bijgewerkt_op",
                "voorschrijver_id", "voorschrijver_datum",
                "voorschrijver_agb_code", "voorschrijver_naam", "voorschrijver_email", "voorschrijver_telefoon"]
        row = cur.fetchone()
        if not row:
            return JSONResponse(status_code=404, content={"fout": "Patiënt niet gevonden"})
        patient = dict(zip(cols, row))
        # Datums naar string
        for k in ["aangemaakt_op", "bijgewerkt_op", "voorschrijver_datum"]:
            if patient[k]:
                patient[k] = str(patient[k])[:16]
        # Hoeveel patiënten delen deze voorschrijver? (een wijziging aan de
        # voorschrijver geldt voor al die patiënten — de pagina waarschuwt daarvoor)
        patient["voorschrijver_aantal_patienten"] = 0
        if patient.get("voorschrijver_id"):
            cur.execute("SELECT COUNT(*) FROM patienten WHERE voorschrijver_id = %s", (patient["voorschrijver_id"],))
            patient["voorschrijver_aantal_patienten"] = cur.fetchone()[0]

        # Verrijk patiëntgegevens met meest recente WooCommerce order
        email = patient.get("email", "")
        if email:
            wc_url = os.getenv("WC_URL",""); wc_key = os.getenv("WC_KEY",""); wc_secret = os.getenv("WC_SECRET","")
            try:
                resp = http_requests.get(
                    f"{wc_url}/wp-json/wc/v3/orders",
                    headers=_wc_auth(wc_key, wc_secret),
                    params={"search": email, "per_page": 1, "orderby": "date", "order": "desc"},
                    timeout=8,
                )
                if resp.status_code == 200:
                    orders_wc = resp.json()
                    for o in (orders_wc if isinstance(orders_wc, list) else []):
                        billing = o.get("billing", {})
                        if billing.get("email", "").lower() != email.lower():
                            continue
                        meta = {m["key"]: m["value"] for m in o.get("meta_data", [])}
                        # Velden om aan te vullen vanuit WooCommerce
                        aanvullen = {
                            "voornaam":    billing.get("first_name", ""),
                            "achternaam":  billing.get("last_name", ""),
                            "telefoon":    billing.get("phone", ""),
                            "adres":       billing.get("address_1", ""),
                            "postcode":    billing.get("postcode", ""),
                            "plaats":      billing.get("city", ""),
                            "bsn":         (meta.get("billing_bsn") or meta.get("_billing_bsn") or meta.get("bsn") or "").strip(),
                            "geboortedatum": (meta.get("billing_birth") or meta.get("_billing_birth") or meta.get("_geboortedatum") or "").strip(),
                        }
                        updates = {}
                        for veld, wc_waarde in aanvullen.items():
                            if wc_waarde and not patient.get(veld):
                                patient[veld] = wc_waarde
                                updates[veld] = wc_waarde
                        # Sla aanvullingen op in PostgreSQL
                        if updates:
                            set_clause = ", ".join(f"{k}=%s" for k in updates)
                            vals = list(updates.values()) + [patient_id]
                            cur.execute(f"UPDATE patienten SET {set_clause}, bijgewerkt_op=NOW() WHERE id=%s", vals)
                            conn.commit()
                        break
            except Exception as e:
                print(f"[patient] WC verrijking fout: {e}")

        # Apotheek-velden uit PostgreSQL (smarthub, voorschrijver, recept)
        cur.execute("""
            SELECT o.wc_order_id, o.smarthub_verstuurd, o.smarthub_verstuurd_op,
                   o.recept_datum, o.recept_geldig_tot, o.recept_opgeslagen_naam,
                   m.naam_smarthub as medicijn_db,
                   v.naam as voorschrijver, v.agb_code
            FROM orders o
            LEFT JOIN medicijnen m ON m.id = o.medicijn_id
            LEFT JOIN voorschrijvers v ON v.id = o.voorschrijver_id
            WHERE o.patient_id = %s
        """, (patient_id,))
        cols_o = [d[0] for d in cur.description]
        db_orders = {}
        for r in cur.fetchall():
            d = dict(zip(cols_o, r))
            if d["smarthub_verstuurd_op"]:
                d["smarthub_verstuurd_op"] = str(d["smarthub_verstuurd_op"])[:16]
            db_orders[str(d["wc_order_id"])] = d

        # Orders live uit WooCommerce (status, bedrag, datum, medicijn)
        orders = []

        def _voeg_wc_orders_toe(ruwe_orders, verwacht_email):
            gezien_ids = {o["id"] for o in orders}
            for o in ruwe_orders:
                if o["id"] in gezien_ids:
                    continue
                billing = o.get("billing", {})
                if verwacht_email and billing.get("email", "").lower() != verwacht_email.lower():
                    continue
                meta = {m["key"]: m["value"] for m in o.get("meta_data", [])}
                items = o.get("line_items", [])
                wc_id = str(o["id"])
                db = db_orders.get(wc_id, {})
                # Voorkeur: de exact opgeslagen hoeveelheid (sinds we dit apart als
                # meta zijn gaan bewaren). Oudere orders hebben dit veld nog niet —
                # daarvoor blijft de terugrekening uit aantal tubes (1 tube = 30 gram)
                # als beste-schatting-terugval, al is die bij niet-ronde hoeveelheden
                # (bijv. 50 gram) niet exact.
                if meta.get("hoeveelheid"):
                    hoeveelheid_str = meta["hoeveelheid"]
                else:
                    aantal_tubes = float(items[0].get("quantity", 1)) if items else 1
                    gram_totaal = aantal_tubes * 30
                    hoeveelheid_str = f"{gram_totaal:g} gram"
                orders.append({
                    "id": o["id"],
                    "wc_order_id": wc_id,
                    "wc_status": o.get("status", ""),
                    "wc_datum": o.get("date_created", "")[:10],
                    "wc_totaal": o.get("total", ""),
                    "medicijn": items[0]["name"] if items else (db.get("medicijn_db") or ""),
                    "voorschrijver": db.get("voorschrijver") or meta.get("voorschrijver", ""),
                    "agb_code": db.get("agb_code") or meta.get("agb_code", ""),
                    "hoeveelheid": hoeveelheid_str,
                    "iter": meta.get("iter", ""),
                    "gebruiksaanwijzing": meta.get("gebruiksaanwijzing", ""),
                    "smarthub_verstuurd": db.get("smarthub_verstuurd", 0),
                    "smarthub_verstuurd_op": db.get("smarthub_verstuurd_op", ""),
                    "recept_datum": db.get("recept_datum", ""),
                    "recept_geldig_tot": db.get("recept_geldig_tot", ""),
                    "recept_opgeslagen_naam": db.get("recept_opgeslagen_naam", ""),
                })
                gezien_ids.add(o["id"])

        wc_fouten = []
        if email:
            try:
                resp_o = http_requests.get(
                    f"{wc_url}/wp-json/wc/v3/orders",
                    headers=_wc_auth(wc_key, wc_secret),
                    params={"search": email, "per_page": 20, "orderby": "date", "order": "desc"},
                    timeout=10,
                )
                resp_o.raise_for_status()
                _voeg_wc_orders_toe(resp_o.json() if isinstance(resp_o.json(), list) else [], email)
            except Exception as e:
                wc_fouten.append(f"zoeken op e-mail: {e}")
                print(f"[patient] WC orders (email) fout: {e}")

        # Fallback: als het opgeslagen e-mailadres fout/verouderd is (bijv. per ongeluk
        # info@farmamed.nl, een tikfout, of een oud adres), vind orders alsnog via het
        # WooCommerce klant-ID — dat verandert niet, ook al klopt het e-mailadres niet meer.
        if not orders and patient.get("wc_customer_id"):
            try:
                resp_c = http_requests.get(
                    f"{wc_url}/wp-json/wc/v3/orders",
                    headers=_wc_auth(wc_key, wc_secret),
                    params={"customer": patient["wc_customer_id"], "per_page": 20, "orderby": "date", "order": "desc"},
                    timeout=10,
                )
                resp_c.raise_for_status()
                _voeg_wc_orders_toe(resp_c.json() if isinstance(resp_c.json(), list) else [], "")
            except Exception as e:
                wc_fouten.append(f"zoeken op klant-ID: {e}")
                print(f"[patient] WC orders (customer_id) fout: {e}")

        # Terugval: orders die wél in onze eigen database staan maar niet uit
        # WooCommerce kwamen (WooCommerce traag/onbereikbaar/foutmelding, of
        # afwijkend e-mailadres) tonen we alsnog, met de gegevens die wij zelf
        # hebben. Eerder bleef de lijst dan leeg ('Geen orders gevonden').
        _bekend = {o["wc_order_id"] for o in orders}
        for wc_id, db in db_orders.items():
            if wc_id in _bekend:
                continue
            orders.append({
                "id": int(wc_id) if str(wc_id).isdigit() else None,
                "wc_order_id": wc_id,
                "wc_status": "",
                "wc_datum": str(db.get("recept_datum") or "")[:10],
                "wc_totaal": "",
                "medicijn": db.get("medicijn_db") or "",
                "voorschrijver": db.get("voorschrijver") or "",
                "agb_code": db.get("agb_code") or "",
                "hoeveelheid": "", "iter": "", "gebruiksaanwijzing": "",
                "smarthub_verstuurd": db.get("smarthub_verstuurd", 0),
                "smarthub_verstuurd_op": db.get("smarthub_verstuurd_op", ""),
                "recept_datum": db.get("recept_datum", ""),
                "recept_geldig_tot": db.get("recept_geldig_tot", ""),
                "recept_opgeslagen_naam": db.get("recept_opgeslagen_naam", ""),
                "alleen_lokaal": True,
            })
        orders.sort(key=lambda o: int(o["wc_order_id"]) if str(o["wc_order_id"]).isdigit() else 0, reverse=True)

        patient["orders"] = orders
        patient["wc_fout"] = "; ".join(wc_fouten) if wc_fouten else ""
        return JSONResponse(content=patient)
    finally:
        cur.close()
        conn.close()


@app.put("/api/patient/{patient_id}")
async def update_patient(patient_id: int, request: Request):
    """Werkt patiëntgegevens bij (BSN, voorschrijver email, etc.)."""
    if not _DATABASE_URL:
        return JSONResponse(content={"fout": "Geen database verbinding"})
    data = await request.json()
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        toegestane_velden = ["bsn", "voornaam", "achternaam", "geboortedatum",
                             "telefoon", "email", "adres", "postcode", "plaats"]
        updates = {k: v for k, v in data.items() if k in toegestane_velden and v is not None}
        if not updates:
            return JSONResponse(content={"ok": False, "fout": "Geen geldige velden"})
        set_clause = ", ".join(f"{k}=%s" for k in updates)
        values = list(updates.values()) + [patient_id]
        cur.execute(f"UPDATE patienten SET {set_clause}, bijgewerkt_op=NOW() WHERE id=%s", values)
        conn.commit()
        return JSONResponse(content={"ok": True})
    except Exception as e:
        conn.rollback()
        import traceback
        print(f"[update_patient] Fout: {e}\n{traceback.format_exc()}")
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})
    finally:
        cur.close()
        conn.close()


@app.put("/api/patient/{patient_id}/voorschrijver")
async def update_patient_voorschrijver(patient_id: int, request: Request):
    """
    Maakt/wijzigt de voorschrijver van een patiënt (naam, AGB-code, e-mail,
    telefoon) vanaf de patiëntenpagina.
      - Patiënt heeft nog GEEN voorschrijver: zoek een bestaande (AGB-code,
        daarna naam) of maak er een aan, en koppel die aan de patiënt.
      - Patiënt HEEFT er al een: werk die voorschrijver zelf bij. Let op: die
        rij kan door meer patiënten gedeeld worden — de wijziging geldt voor
        allemaal (dat is bedoeld: je corrigeert de arts, niet één dossier).
    Een AGB-code die al bij een ándere voorschrijver hoort geeft een duidelijke
    fout (dan zijn het in feite twee dubbele rijen: voeg ze samen via de
    bestaande samenvoeg-tools of koppel de patiënt aan die ene voorschrijver).
    """
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"ok": False, "fout": "Geen database verbinding"})
    data = await request.json()
    naam = " ".join((data.get("naam") or "").split())
    agb = (data.get("agb_code") or "").strip()
    email = (data.get("email") or "").strip() or None
    telefoon = (data.get("telefoon") or "").strip() or None
    if not naam and not agb:
        return JSONResponse(content={"ok": False, "fout": "Vul minimaal een naam of een AGB-code in"})

    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT voorschrijver_id FROM patienten WHERE id = %s", (patient_id,))
        rij = cur.fetchone()
        if not rij:
            return JSONResponse(status_code=404, content={"ok": False, "fout": "Patiënt niet gevonden"})
        vid = rij[0]
        gekoppeld_aan_bestaande = False

        if vid is None:
            # Nog geen voorschrijver: zoek of maak (dedupe op AGB-code en naam)
            conn.close(); conn = None
            vid = _zoek_of_maak_voorschrijver(naam, agb)
            if not vid:
                return JSONResponse(content={"ok": False, "fout": "Kon geen voorschrijver aanmaken"})
            conn = _pg_conn(); cur = conn.cursor()
            cur.execute("SELECT naam, email, telefoon FROM voorschrijvers WHERE id = %s", (vid,))
            bestaand = cur.fetchone()
            # Bestond hij al met andere gegevens? Dan alleen LEGE velden aanvullen
            # (niet stilletjes andermans gegevens overschrijven).
            gekoppeld_aan_bestaande = bool(bestaand and bestaand[0] and naam and bestaand[0].strip().lower() != naam.lower())
            cur.execute(
                "UPDATE voorschrijvers SET email = COALESCE(NULLIF(email,''), %s), "
                "telefoon = COALESCE(NULLIF(telefoon,''), %s) WHERE id = %s",
                (email, telefoon, vid))
            cur.execute("UPDATE patienten SET voorschrijver_id = %s, voorschrijver_datum = NOW(), "
                        "bijgewerkt_op = NOW() WHERE id = %s", (vid, patient_id))
        else:
            if agb:
                cur.execute("SELECT id, naam FROM voorschrijvers WHERE agb_code = %s AND id <> %s", (agb, vid))
                andere = cur.fetchone()
                if andere:
                    return JSONResponse(content={"ok": False, "fout":
                        f"AGB-code {agb} hoort al bij een andere voorschrijver ('{andere[1]}', id {andere[0]}). "
                        f"Voeg die twee samen, of laat de AGB-code hier leeg."})
            cur.execute(
                "UPDATE voorschrijvers SET naam = COALESCE(NULLIF(%s,''), naam), agb_code = %s, "
                "email = %s, telefoon = %s WHERE id = %s",
                (naam, agb or None, email, telefoon, vid))
        conn.commit()
        cur.execute("SELECT COUNT(*) FROM patienten WHERE voorschrijver_id = %s", (vid,))
        aantal = cur.fetchone()[0]
        return JSONResponse(content={"ok": True, "voorschrijver_id": vid,
                                     "gekoppeld_aan_bestaande": gekoppeld_aan_bestaande,
                                     "aantal_patienten": aantal})
    except Exception as e:
        if conn: conn.rollback()
        import traceback
        print(f"[update_patient_voorschrijver] Fout: {e}\n{traceback.format_exc()}")
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})
    finally:
        if conn:
            cur.close()
            conn.close()


@app.delete("/api/patient/{patient_id}")
async def delete_patient(patient_id: int, samenvoegen_met: int | None = None):
    """
    Verwijdert een patiëntrecord — bedoeld voor het opschonen van
    duplicaten (bijv. dezelfde persoon met twee verschillende
    @farmamed.nl-adressen).

    Standaard wordt de verwijdering GEWEIGERD zolang er nog orders aan deze
    patiënt gekoppeld zijn (om te voorkomen dat je per ongeluk orderhistorie
    "verweest" achterlaat). Geef `samenvoegen_met=<ander_patient_id>` mee om
    eerst alle gekoppelde orders naar dat andere (canonieke) patiëntrecord
    te verplaatsen, en dan pas te verwijderen.
    """
    if not _DATABASE_URL:
        return JSONResponse(content={"fout": "Geen database verbinding"})
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, email, voornaam, achternaam FROM patienten WHERE id=%s", (patient_id,))
        rij = cur.fetchone()
        if not rij:
            return JSONResponse(status_code=404, content={"ok": False, "fout": "Patiënt niet gevonden"})

        cur.execute("SELECT wc_order_id FROM orders WHERE patient_id=%s", (patient_id,))
        gekoppelde_orders = [r[0] for r in cur.fetchall()]

        if gekoppelde_orders and not samenvoegen_met:
            return JSONResponse(status_code=409, content={
                "ok": False,
                "fout": f"Kan niet verwijderen: {len(gekoppelde_orders)} order(s) zijn nog gekoppeld aan deze patiënt.",
                "gekoppelde_orders": gekoppelde_orders,
                "tip": "Geef samenvoegen_met=<ander_patient_id> mee om de orders eerst te verplaatsen.",
            })

        if gekoppelde_orders and samenvoegen_met:
            cur.execute("SELECT id FROM patienten WHERE id=%s", (samenvoegen_met,))
            if not cur.fetchone():
                return JSONResponse(status_code=400, content={"ok": False, "fout": f"samenvoegen_met patiënt #{samenvoegen_met} bestaat niet"})
            cur.execute("UPDATE orders SET patient_id=%s WHERE patient_id=%s", (samenvoegen_met, patient_id))

        cur.execute("DELETE FROM patienten WHERE id=%s", (patient_id,))
        conn.commit()
        return JSONResponse(content={
            "ok": True,
            "verwijderd": {"id": rij[0], "email": rij[1], "naam": f"{rij[2] or ''} {rij[3] or ''}".strip()},
            "orders_verplaatst": len(gekoppelde_orders) if samenvoegen_met else 0,
        })
    except Exception as e:
        conn.rollback()
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})
    finally:
        cur.close()
        conn.close()


@app.post("/api/wc-webhook")
async def wc_webhook(request: Request):
    """WooCommerce webhook — haalt volledige order op via API voor alle meta-velden."""
    try:
        order = await request.json()
    except Exception:
        return JSONResponse(content={"ok": False})
    order_id = order.get("id")
    if not order_id:
        return JSONResponse(content={"ok": False})
    wc_url = os.getenv("WC_URL",""); wc_key = os.getenv("WC_KEY",""); wc_secret = os.getenv("WC_SECRET","")
    try:
        resp = http_requests.get(f"{wc_url}/wp-json/wc/v3/orders/{order_id}", headers=_wc_auth(wc_key, wc_secret), timeout=8)
        if resp.status_code == 200:
            order = resp.json()
        else:
            print(f"[Webhook] #{order_id} — aanvullende orderdata ophalen mislukt (HTTP {resp.status_code}), ga door met de oorspronkelijke webhook-payload (mogelijk onvolledig)")
    except Exception as e:
        print(f"[Webhook] #{order_id} — aanvullende orderdata ophalen mislukt ({e}), ga door met de oorspronkelijke webhook-payload (mogelijk onvolledig)")
    billing = order.get("billing", {})
    meta = {m["key"]: m["value"] for m in order.get("meta_data", [])}
    items = order.get("line_items", [])
    bsn = (meta.get("billing_bsn") or meta.get("_billing_bsn") or meta.get("bsn") or "").strip()
    geboortedatum = (meta.get("billing_birth") or meta.get("_billing_birth") or meta.get("_geboortedatum") or meta.get("geboortedatum") or "").strip()
    voorschrijver_naam = (meta.get("voorschrijver") or "").strip()
    agb_code = (meta.get("agb_code") or "").strip()
    productnaam = items[0]["name"] if items else ""
    print(f"[Webhook] #{order_id} email={billing.get('email','')} gbd={bool(geboortedatum)} bsn={bool(bsn)}")
    if not _DATABASE_URL:
        return JSONResponse(content={"ok": False})
    try:
        patient_id = _zoek_of_maak_patient(billing, bsn, geboortedatum)
        voorschrijver_id = _zoek_of_maak_voorschrijver(voorschrijver_naam, agb_code) if (voorschrijver_naam or agb_code) else None
        medicijn_id = _zoek_medicijn_id(productnaam) if productnaam else None
        _sla_order_op(wc_order_id=str(order_id), patient_id=patient_id, voorschrijver_id=voorschrijver_id, medicijn_id=medicijn_id, hoeveelheid=int(items[0].get("quantity",1)) if items else 1, recept_datum=meta.get("recept_datum",""))
        return JSONResponse(content={"ok": True, "patient_id": patient_id, "bsn": bool(bsn), "gbd": bool(geboortedatum)})
    except Exception as e:
        print(f"[Webhook] Fout: {e}")
        return JSONResponse(content={"ok": False, "fout": str(e)})


@app.get("/api/whatsapp-webhook")
async def whatsapp_webhook_verify(request: Request):
    """
    Meta's verplichte verificatie-handshake bij het instellen van de webhook:
    stuurt hub.verify_token mee, wij bevestigen door hub.challenge terug te
    geven als het token overeenkomt met onze eigen (geheime) instelling.
    """
    params = request.query_params
    verify_token = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
    if params.get("hub.mode") == "subscribe" and params.get("hub.verify_token") == verify_token and verify_token:
        return PlainTextResponse(content=params.get("hub.challenge", ""))
    return JSONResponse(status_code=403, content={"fout": "Verificatie mislukt"})


# Menu-opties: (id, titel-in-lijst, weergavetekst-in-bevestiging)
_WHATSAPP_MENU = [
    ("herhaalbestelling", "Herhaalbestelling", "een herhaalbestelling"),
    ("factuur", "Factuur ontvangen", "een factuur"),
    ("adreswijziging", "Adreswijziging", "een adreswijziging"),
    ("anders", "Iets anders", "iets anders"),
]


def _whatsapp_stuur_menu(telefoon: str, naam: str = ""):
    aanhef = f"Hallo {naam}, " if naam else "Hallo, "
    tekst = f"{aanhef}waarmee kunnen we u helpen? Kies hieronder een optie."
    opties = [(oid, titel) for oid, titel, _ in _WHATSAPP_MENU]
    _whatsapp_verstuur_lijst(telefoon, tekst, opties)


@app.post("/api/whatsapp-webhook")
async def whatsapp_webhook(request: Request):
    """
    Verwerkt binnenkomende WhatsApp-berichten. Herkent het nummer, toont een
    keuzemenu (max 4 vaste, taakgerichte opties — geen open AI-gesprek, dat
    is sinds 2026 sowieso niet meer toegestaan), en legt de keuze + eventuele
    vervolgtekst vast als taak voor het apotheekteam. Verandert NOOIT
    automatisch een adres, verstuurt geen factuur en maakt geen order aan —
    dat blijft een bewuste, menselijke handeling.
    """
    if not _DATABASE_URL:
        return JSONResponse(content={"ok": False, "fout": "Geen database verbinding"})

    try:
        body = await request.json()
        entry = (body.get("entry") or [{}])[0]
        change = (entry.get("changes") or [{}])[0]
        waarde = change.get("value", {})
        berichten = waarde.get("messages", [])
        if not berichten:
            return JSONResponse(content={"ok": True})  # statusupdate (afgeleverd/gelezen), geen bericht

        bericht = berichten[0]
        telefoon = bericht.get("from", "")
        if not telefoon:
            return JSONResponse(content={"ok": True})

        # Tekst uit een gewoon bericht, of de gekozen list-item-id uit een menukeuze
        if bericht.get("type") == "interactive":
            gekozen_id = (bericht.get("interactive", {}).get("list_reply") or {}).get("id", "")
            tekst_in = gekozen_id
        else:
            tekst_in = (bericht.get("text", {}).get("body") or "").strip()

        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute(
                "SELECT id, status FROM whatsapp_verzoeken WHERE telefoon=%s AND status != 'afgerond' "
                "ORDER BY aangemaakt_op DESC LIMIT 1",
                (telefoon,)
            )
            open_verzoek = cur.fetchone()

            if open_verzoek and open_verzoek[1] == "wacht_op_adres":
                # Dit bericht IS het nieuwe adres — vastleggen als taak, niet automatisch verwerken
                verzoek_id = open_verzoek[0]
                cur.execute(
                    "UPDATE whatsapp_verzoeken SET status='afgerond', bericht_tekst=%s, bijgewerkt_op=NOW() WHERE id=%s",
                    (tekst_in, verzoek_id)
                )
                conn.commit()
                _whatsapp_verstuur_tekst(telefoon, "Dank u, we hebben uw adreswijziging genoteerd. Ons team verwerkt dit voor u.")
                return JSONResponse(content={"ok": True, "afgehandeld": "adreswijziging"})

            if open_verzoek and open_verzoek[1] == "wacht_op_keuze":
                verzoek_id = open_verzoek[0]
                gekozen = next((m for m in _WHATSAPP_MENU if m[0] == tekst_in), None)
                if not gekozen:
                    # Onherkenbare invoer — menu opnieuw sturen i.p.v. giswerk
                    _whatsapp_verstuur_tekst(telefoon, "Sorry, dat begrepen we niet. Kies een van de opties hieronder.")
                    patient = _zoek_patient_via_telefoon(telefoon)
                    _whatsapp_stuur_menu(telefoon, patient["voornaam"] if patient else "")
                    return JSONResponse(content={"ok": True, "actie": "menu_herhaald"})

                oid, _titel, weergave = gekozen
                if oid == "adreswijziging":
                    cur.execute(
                        "UPDATE whatsapp_verzoeken SET status='wacht_op_adres', keuze=%s, bijgewerkt_op=NOW() WHERE id=%s",
                        (oid, verzoek_id)
                    )
                    conn.commit()
                    _whatsapp_verstuur_tekst(telefoon, "Wat is uw nieuwe adres? (straat, huisnummer, postcode en woonplaats)")
                    return JSONResponse(content={"ok": True, "actie": "adres_gevraagd"})
                else:
                    cur.execute(
                        "UPDATE whatsapp_verzoeken SET status='afgerond', keuze=%s, bijgewerkt_op=NOW() WHERE id=%s",
                        (oid, verzoek_id)
                    )
                    conn.commit()
                    _whatsapp_verstuur_tekst(telefoon, f"Dank u, we hebben uw verzoek voor {weergave} genoteerd. Ons team neemt dit voor u op.")
                    return JSONResponse(content={"ok": True, "afgehandeld": oid})

            # Geen open verzoek: nieuw gesprek — patiënt herkennen en menu tonen
            patient = _zoek_patient_via_telefoon(telefoon)
            cur.execute(
                "INSERT INTO whatsapp_verzoeken (telefoon, patient_id, status) VALUES (%s, %s, 'wacht_op_keuze')",
                (telefoon, patient["id"] if patient else None)
            )
            conn.commit()
            _whatsapp_stuur_menu(telefoon, patient["voornaam"] if patient else "")
            return JSONResponse(content={"ok": True, "actie": "menu_gestuurd", "patient_herkend": patient is not None})
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[WhatsApp webhook] Fout: {e}")
        return JSONResponse(content={"ok": False, "fout": str(e)})



async def download_db(request: Request):
    """Download de Farmamed database als SQLite bestand."""
    from fastapi.responses import FileResponse
    import hashlib, hmac
    # Simpele token check via query parameter
    token = request.query_params.get("token", "")
    verwacht = os.getenv("DB_DOWNLOAD_TOKEN", "farmamed2026")
    if not hmac.compare_digest(token, verwacht):
        return JSONResponse(status_code=403, content={"fout": "Geen toegang"})
    if not os.path.exists(_FARMAMED_DB):
        return JSONResponse(status_code=404, content={"fout": "Database niet gevonden"})
    return FileResponse(
        path=_FARMAMED_DB,
        filename="farmamed.db",
        media_type="application/octet-stream"
    )


@app.get("/health")
async def health():
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")
    return {
        "status": "ok",
        "wc_key_prefix": wc_key[:8] + "..." if wc_key else "LEEG",
        "wc_secret_prefix": wc_secret[:8] + "..." if wc_secret else "LEEG",
        "wc_url": os.getenv("WC_URL", "LEEG"),
    }


@app.post("/api/recept-preview")
async def recept_preview(bestand: UploadFile = File(...)):
    """
    Converteert eerste pagina van PDF naar JPEG voor weergave in browser.
    Geeft base64-gecodeerde afbeelding terug.
    """
    inhoud = await bestand.read()
    bestandsnaam = bestand.filename or ""

    if bestandsnaam.lower().endswith(".pdf"):
        try:
            import fitz  # PyMuPDF
            doc = fitz.open(stream=inhoud, filetype="pdf")
            pagina = doc[0]
            mat = fitz.Matrix(1.5, 1.5)
            pix = pagina.get_pixmap(matrix=mat, alpha=False)
            img_bytes = pix.tobytes("jpeg")
            b64 = base64.standard_b64encode(img_bytes).decode()
            return JSONResponse(content={"preview": f"data:image/jpeg;base64,{b64}", "type": "image"})
        except Exception as e:
            return JSONResponse(content={"fout": str(e)})
    else:
        # Afbeelding direct teruggeven
        b64 = base64.standard_b64encode(inhoud).decode()
        mt = "image/png" if bestandsnaam.lower().endswith(".png") else "image/jpeg"
        return JSONResponse(content={"preview": f"data:{mt};base64,{b64}", "type": "image"})


@app.post("/api/test-upload")
async def test_upload(bestand: UploadFile = File(...)):
    """Test endpoint om te controleren of uploads werken."""
    inhoud = await bestand.read()
    return JSONResponse(content={
        "ok": True,
        "bestandsnaam": bestand.filename,
        "grootte_kb": round(len(inhoud) / 1024, 1),
        "type": bestand.content_type,
    })


@app.post("/api/analyseer-recept")
async def analyseer_recept(bestand: UploadFile = File(...)):
    if not ANTHROPIC_API_KEY:
        return JSONResponse(content={"fout": "API-sleutel niet geconfigureerd"})

    try:
        inhoud = await bestand.read()
    except Exception as e:
        return JSONResponse(content={"fout": f"Upload mislukt: {str(e)}"})

    if not inhoud:
        return JSONResponse(content={"fout": "Leeg bestand ontvangen"})

    bestandsnaam = bestand.filename or "recept"
    grootte_kb = len(inhoud) / 1024
    print(f"Upload ontvangen: {bestandsnaam} ({grootte_kb:.0f} KB)")

    if bestandsnaam.lower().endswith(".pdf"):
        media_type = "application/pdf"
    elif bestandsnaam.lower().endswith(".png"):
        media_type = "image/png"
    else:
        media_type = "image/jpeg"

    b64 = base64.standard_b64encode(inhoud).decode("utf-8")

    if media_type == "application/pdf":
        document_blok = {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": b64}
        }
    else:
        document_blok = {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": b64}
        }

    prompt = _recept_ocr_prompt()

    try:
        response = http_requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 4000,
                "messages": [
                    {
                        "role": "user",
                        "content": [document_blok, {"type": "text", "text": prompt}]
                    }
                ],
            },
            timeout=60,
        )
        response.raise_for_status()
        tekst = _anthropic_tekst(response).strip()
        tekst = tekst.replace("```json", "").replace("```", "").strip()
        recept_data = _verwerk_recept_data(json.loads(tekst))
        return JSONResponse(content=recept_data)
    except Exception as e:
        return JSONResponse(content={"fout": str(e)})


@app.post("/api/chat")
async def chat(request: Request):
    body = await request.json()
    berichten = body.get("berichten", [])
    recept_context = body.get("recept_context", {})

    if not ANTHROPIC_API_KEY:
        return JSONResponse(content={"antwoord": "API-sleutel niet geconfigureerd"})

    systeem = f"""Je bent een vriendelijke apotheekassistent van Farmamed Bereidingsapotheek.
Je helpt klanten hun recept te verwerken en een bestelling te plaatsen.

Receptgegevens:
{json.dumps(recept_context, ensure_ascii=False, indent=2)}

Richtlijnen:
- Spreek de klant aan bij naam als je die weet
- Bevestig welk medicijn je hebt gevonden
- Controleer of het recept geldig is
- Verwijs naar farmamed.nl voor de bestelling
- Antwoord altijd in het Nederlands
- Houd antwoorden kort (max 3-4 zinnen)"""

    try:
        response = http_requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 2000,
                "system": systeem,
                "messages": berichten,
            },
            timeout=30,
        )
        _anthropic_check(response)
        antwoord = _anthropic_tekst(response)
        return JSONResponse(content={"antwoord": antwoord})
    except Exception as e:
        return JSONResponse(content={"antwoord": f"Er is een fout opgetreden: {str(e)}"})


def _wc_prijs(wc_url: str, wc_key: str, wc_secret: str, product_id, variation_id=0) -> tuple:
    """(naam, prijs per stuk) van een product of variatie, uit de actuele WooCommerce-catalogus."""
    try:
        pad = f"products/{product_id}/variations/{variation_id}" if variation_id else f"products/{product_id}"
        r = http_requests.get(f"{wc_url}/wp-json/wc/v3/{pad}", headers=_wc_auth(wc_key, wc_secret), timeout=10)
        if r.status_code == 200:
            p = r.json()
            return (p.get("name") or "", float(p.get("price") or 0))
    except Exception:
        pass
    return ("", 0.0)


@app.get("/api/order/{order_id}/kloon-bron")
async def kloon_bron(order_id: int):
    """De te klonen order in zijn geheel: alle line-items (medicijnen, WMG-tarief, coulance, ...) met
    aantal en bedrag, zodat de gebruiker kan zien wat er gekloond wordt vóórdat er iets wordt aangemaakt."""
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(status_code=500, content={"fout": "WooCommerce niet geconfigureerd"})
    try:
        resp = http_requests.get(f"{wc_url}/wp-json/wc/v3/orders/{order_id}", headers=_wc_auth(wc_key, wc_secret), timeout=15)
        resp.raise_for_status()
        o = resp.json()
        regels = []
        for it in o.get("line_items", []):
            qty = int(it.get("quantity", 1) or 1)
            totaal = float(it.get("total") or 0)
            korting = totaal < 0
            if korting:
                prijs, naam = 0.0, it.get("name", "")
                bedrag = totaal
            else:
                n, prijs = _wc_prijs(wc_url, wc_key, wc_secret, it.get("product_id"), it.get("variation_id") or 0)
                naam = it.get("name") or n
                bedrag = round(prijs * qty, 2)
            regels.append({
                "id": it.get("id"),
                "product_id": it.get("product_id"), "variation_id": it.get("variation_id") or 0,
                "naam": naam, "aantal": qty, "prijs": prijs, "bedrag": round(bedrag, 2),
                "korting": korting,
                "total": it.get("total") if korting else None, "subtotal": it.get("subtotal") if korting else None,
                "dosering": _wc_variatie_waarde(it, "dosering"), "verpakking": _wc_variatie_waarde(it, "verpakking"),
            })
        b = o.get("billing", {})
        return JSONResponse(content={
            "order_id": o.get("id"), "status": o.get("status"), "datum": (o.get("date_created") or "")[:10],
            "klant": f"{b.get('first_name', '')} {b.get('last_name', '')}".strip(),
            "regels": regels, "totaal_bron": o.get("total"),
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"fout": str(e)})


@app.post("/api/kloon-regel")
async def kloon_regel(request: Request):
    """Zoekt het product bij een medicijn + hoeveelheid (zelfde logica als 'order aanmaken'), zodat een
    medicijn aan een te klonen order kan worden toegevoegd. Maakt zelf niets aan."""
    data = await request.json()
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    medicijn = (data.get("medicijn") or "").strip()
    if not medicijn:
        return JSONResponse(content={"fout": "Geen medicijn opgegeven"})
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(content={"fout": "WooCommerce niet geconfigureerd"})
    try:
        product_id = await _zoek_product_id(medicijn, wc_url, wc_key, wc_secret)
        if not product_id:
            return JSONResponse(content={"fout": f"Geen WooCommerce-product gevonden voor '{medicijn}'"})
        import re as _re
        m = _re.search(r"[\d.]+", str(data.get("hoeveelheid") or "30").replace(",", "."))
        totaal = float(m.group(0)) if m else 30.0
        grootte = _zoek_verpakkingsgrootte(medicijn) or 30.0
        aantal = max(1, round(totaal / grootte))
        naam, prijs = _wc_prijs(wc_url, wc_key, wc_secret, product_id, 0)
        return JSONResponse(content={
            "product_id": product_id, "variation_id": 0, "naam": naam or medicijn, "aantal": aantal,
            "prijs": prijs, "bedrag": round(prijs * aantal, 2), "korting": False,
            "verpakkingsgrootte": grootte,
        })
    except Exception as e:
        return JSONResponse(content={"fout": str(e)})


@app.post("/api/order/{order_id}/kloon")
async def kloon_order_exact(order_id: int, request: Request):
    """
    Kloont een bestaande WooCommerce-order 1-op-1: kopieert de EXACTE
    line_items (dus ook het exacte aantal tubes, rechtstreeks uit de
    bestelling zelf — geen enkele herberekening of afronding via een
    afgelezen 'hoeveelheid'-tekstveld) en billing/meta-gegevens naar een
    nieuwe order. Dit is de meest betrouwbare manier om te klonen: we
    vertrouwen simpelweg wat er al exact in WooCommerce staat.

    Verstuurt de order NIET automatisch naar de klant — dat blijft een
    aparte, bewuste stap (zie /api/order/{order_id}/verstuur-naar-klant).
    """
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(status_code=500, content={"fout": "WooCommerce niet geconfigureerd"})
    try:
        resp = http_requests.get(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}",
            headers=_wc_auth(wc_key, wc_secret), timeout=15,
        )
        resp.raise_for_status()
        bron_order = resp.json()

        # Eventueel door de gebruiker aangepaste regels (patiëntenpagina: regels weghalen/toevoegen).
        # Zonder body: line items EXACT kopiëren — product_id (+ variatie) + quantity, geen herberekening.
        try:
            _body = await request.json()
        except Exception:
            _body = {}
        aangepast = _body.get("line_items") if isinstance(_body, dict) else None
        if aangepast:
            nieuwe_line_items = []
            for r in aangepast:
                regel = {"product_id": int(r["product_id"]), "quantity": max(1, int(r.get("quantity", 1)))}
                if r.get("variation_id"):
                    regel["variation_id"] = int(r["variation_id"])
                if r.get("total") not in (None, ""):          # korting (negatief bedrag) behouden
                    regel["subtotal"] = str(r.get("subtotal") if r.get("subtotal") not in (None, "") else r["total"])
                    regel["total"] = str(r["total"])
                nieuwe_line_items.append(regel)
        else:
            nieuwe_line_items = []
            for item in bron_order.get("line_items", []):
                regel = {"product_id": item["product_id"], "quantity": item["quantity"]}
                if item.get("variation_id"):
                    regel["variation_id"] = item["variation_id"]
                nieuwe_line_items.append(regel)
        if not nieuwe_line_items:
            return JSONResponse(status_code=400, content={"fout": "Bronorder heeft geen line_items om te klonen"})

        # Meta_data kopiëren (voorschrijver, BSN, geboortedatum, iter, etc.), op een
        # paar technische systeemvelden na die per order opnieuw gezet moeten worden
        _uit_te_sluiten_meta = {"_created_via_farmamed", "oorsprong", "Oorsprong bestelling", "gekloond_van_order"}
        nieuwe_meta = [
            {"key": m["key"], "value": m["value"]}
            for m in bron_order.get("meta_data", [])
            if m["key"] not in _uit_te_sluiten_meta
        ]
        nieuwe_meta.append({"key": "oorsprong", "value": "kloon"})
        nieuwe_meta.append({"key": "Oorsprong bestelling", "value": "kloon"})
        nieuwe_meta.append({"key": "_created_via_farmamed", "value": "Farmamed_apotheek"})
        nieuwe_meta.append({"key": "gekloond_van_order", "value": str(order_id)})

        order_payload = {
            "status": "pending",
            "billing": bron_order.get("billing", {}),
            "shipping": bron_order.get("shipping") or bron_order.get("billing", {}),
            "line_items": nieuwe_line_items,
            "meta_data": nieuwe_meta,
            "customer_note": bron_order.get("customer_note", ""),
        }

        maak_resp = http_requests.post(
            f"{wc_url}/wp-json/wc/v3/orders",
            headers=_wc_auth(wc_key, wc_secret),
            json=order_payload, timeout=20,
        )
        maak_resp.raise_for_status()
        nieuwe_order = maak_resp.json()

        billing = nieuwe_order.get("billing", {})
        meta = {m["key"]: m["value"] for m in nieuwe_order.get("meta_data", [])}
        items = nieuwe_order.get("line_items", [])
        productnaam = items[0]["name"] if items else ""
        aantal_tubes = int(items[0].get("quantity", 1)) if items else 1

        # Lokaal ook vastleggen, net als bij een normale order-aanmaak
        patient_id = None
        if _DATABASE_URL:
            try:
                bsn = meta.get("bsn", "")
                geboortedatum = meta.get("geboortedatum", "")
                voorschrijver_naam = meta.get("voorschrijver", "")
                agb_code = meta.get("agb_code", "")

                patient_id = _zoek_of_maak_patient(billing, bsn, geboortedatum)
                voorschrijver_id = _zoek_of_maak_voorschrijver(voorschrijver_naam, agb_code) if (voorschrijver_naam or agb_code) else None
                medicijn_id = _zoek_medicijn_id(productnaam) if productnaam else None
                _sla_order_op(
                    wc_order_id=str(nieuwe_order["id"]), patient_id=patient_id,
                    voorschrijver_id=voorschrijver_id, medicijn_id=medicijn_id,
                    hoeveelheid=aantal_tubes, recept_datum=meta.get("recept_datum", ""),
                )
            except Exception as e:
                print(f"[kloon-order] DB fout: {e}")

        factuur_mail = _stuur_factuurmail(nieuwe_order["id"], billing.get("email"), wc_url, wc_key, wc_secret)

        return JSONResponse(content={
            "order_id": nieuwe_order["id"],
            "status": nieuwe_order["status"],
            "gekloond_van": order_id,
            "factuur_mail": factuur_mail,
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"fout": str(e)})


@app.post("/api/order/{order_id}/pas-regels-aan")
async def pas_order_regels_aan(order_id: int, request: Request):
    """
    Past de orderregels (line_items) van een BESTAANDE WooCommerce-order aan: aantal wijzigen, regel
    weghalen, medicijn toevoegen. Body: {"regels": [{"id": <WC-regel-id of leeg voor nieuw>, "product_id",
    "variation_id", "aantal", "korting"}]} = de gewenste eindtoestand.

    Een regel waarvan het aantal wijzigt wordt vervangen door een NIEUWE regel (oude weg + nieuwe erbij):
    zo haalt WooCommerce prijs en belasting opnieuw uit het product, in plaats van alleen het aantal te
    wijzigen met het oude bedrag. Onveranderde regels (ook korting-/tariefregels) blijven onaangeroerd.
    Let op: korting-/WMG-regels worden NIET automatisch herberekend — die pas je zo nodig zelf aan.
    Alleen orders met status pending / on-hold / processing kunnen worden aangepast.
    """
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(status_code=500, content={"fout": "WooCommerce niet geconfigureerd"})
    try:
        data = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"fout": "Ongeldige aanvraag"})
    gewenst = data.get("regels") if isinstance(data, dict) else None
    if not isinstance(gewenst, list) or not gewenst:
        return JSONResponse(status_code=400, content={"fout": "Een order moet minstens één regel houden"})
    if not any(not r.get("korting") for r in gewenst):
        return JSONResponse(status_code=400, content={"fout": "Een order moet minstens één medicijn houden"})
    try:
        hdrs = _wc_auth(wc_key, wc_secret)
        resp = http_requests.get(f"{wc_url}/wp-json/wc/v3/orders/{order_id}", headers=hdrs, timeout=15)
        resp.raise_for_status()
        order = resp.json()
        if order.get("status") not in ("pending", "on-hold", "processing"):
            return JSONResponse(status_code=400, content={"fout": f"Een order met status '{order.get('status')}' kan niet meer worden aangepast"})

        huidig = {it["id"]: it for it in order.get("line_items", [])}
        behouden_ids = set()
        wijzigingen = []
        for r in gewenst:
            rid = r.get("id")
            try:
                aantal = max(1, int(r.get("aantal", 1)))
            except (TypeError, ValueError):
                aantal = 1
            oud = huidig.get(rid) if rid else None
            if oud is not None and (r.get("korting") or int(oud.get("quantity", 1) or 1) == aantal):
                behouden_ids.add(rid)          # ongewijzigd: niet aanraken
                continue
            nieuw = {"product_id": int(r["product_id"]), "quantity": aantal}
            if r.get("variation_id"):
                nieuw["variation_id"] = int(r["variation_id"])
            wijzigingen.append(nieuw)
        for rid in huidig:
            if rid not in behouden_ids:        # weggehaald of vervangen
                wijzigingen.append({"id": rid, "product_id": None})

        if not wijzigingen:
            return JSONResponse(content={"ok": True, "gewijzigd": False, "totaal": order.get("total")})

        put = http_requests.put(f"{wc_url}/wp-json/wc/v3/orders/{order_id}", headers=hdrs,
                                json={"line_items": wijzigingen}, timeout=25)
        if not put.ok:
            try:
                detail = put.json().get("message", put.text[:300])
            except Exception:
                detail = put.text[:300]
            return JSONResponse(status_code=502, content={"fout": f"WooCommerce ({put.status_code}): {detail}"})
        nieuwe = put.json()
        regels = [{"id": it.get("id"), "product_id": it.get("product_id"), "variation_id": it.get("variation_id") or 0,
                   "naam": it.get("name"), "aantal": it.get("quantity"), "bedrag": float(it.get("total") or 0),
                   "korting": float(it.get("total") or 0) < 0} for it in nieuwe.get("line_items", [])]
        som = round(sum(r["bedrag"] for r in regels), 2)
        try:
            totaal = float(nieuwe.get("total") or 0)
        except Exception:
            totaal = 0.0
        waarschuwing = None
        if abs(totaal - som) > 0.05 + float(nieuwe.get("shipping_total") or 0) + float(nieuwe.get("total_tax") or 0):
            waarschuwing = (f"Het ordertotaal (€{totaal:.2f}) wijkt af van de som van de regels (€{som:.2f}); "
                            "controleer het totaal in WooCommerce.")
        print(f"[pas-regels-aan] #{order_id}: {len(wijzigingen)} wijziging(en), totaal {totaal}")
        return JSONResponse(content={"ok": True, "gewijzigd": True, "regels": regels, "totaal": nieuwe.get("total"),
                                     "waarschuwing": waarschuwing})
    except Exception as e:
        return JSONResponse(status_code=500, content={"fout": str(e)})


def _stuur_factuurmail(order_id, email, wc_url, wc_key, wc_secret):
    """
    Stuurt WooCommerce's mail 'Bestelgegevens' (klantfactuur, met betaallink) direct na het aanmaken
    van een order, ongeacht of er al is betaald. De PDF-factuur wordt er door de plug-in 'PDF Invoices &
    Packing Slips for WooCommerce' aan gehangen. Staat standaard UIT: zet in Railway
    FACTUUR_MAIL_BIJ_ORDER=1. Geeft None (uit), True (verstuurd) of False (mislukt/overgeslagen) terug
    en breekt het aanmaken van de order nooit af.
    """
    if os.getenv("FACTUUR_MAIL_BIJ_ORDER", "0").strip().lower() not in ("1", "true", "ja", "aan"):
        return None
    email = (email or "").strip().lower()
    if not email or email == "onbekend@farmamed.nl":
        print(f"[factuurmail] #{order_id} geen echt e-mailadres, overgeslagen")
        return False
    try:
        r = http_requests.post(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}/actions/send_order_details",
            headers=_wc_auth(wc_key, wc_secret), timeout=20)
        print(f"[factuurmail] #{order_id}: HTTP {r.status_code} {r.text[:200]}")
        return r.status_code in (200, 201)
    except Exception as e:
        print(f"[factuurmail] #{order_id} mislukt: {e}")
        return False


async def _bereken_order_details(data: dict, wc_url: str, wc_key: str, wc_secret: str) -> dict:
    """
    Berekent alles wat nodig is voor een order (product-ID, aantal eenheden,
    line_items, korting) — GEEN aanroep naar WooCommerce om de order zelf aan
    te maken. Gedeeld door maak_order() en het preview-order-endpoint, zodat
    een preview gegarandeerd exact dezelfde uitkomst laat zien als de
    daadwerkelijke aanmaak — geen los, mogelijk afwijkend rekenpad.
    """
    # Eén of meerdere receptregels in dezelfde order: data["regels"] = [{medicijn, hoeveelheid, ...}, ...].
    # Zonder "regels" (balie, e-mail, oude aanroepen) geldt het oude gedrag met data["medicijn"]/["hoeveelheid"].
    regels_in = [r for r in (data.get("regels") or []) if (r.get("medicijn") or "").strip()]
    if not regels_in:
        regels_in = [{"medicijn": data.get("medicijn", ""), "hoeveelheid": data.get("hoeveelheid")}]
    medicijn = regels_in[0].get("medicijn", "")
    product_id = await _zoek_product_id(medicijn, wc_url, wc_key, wc_secret)

    voornaam, achternaam = _splits_voornaam_achternaam(data.get("patient_naam") or "")

    straat = data.get("straat") or ""
    postcode_plaats = data.get("postcode_plaats") or ""
    import re as _re
    pc_match = _re.match(r"(\d{4}\s*[A-Za-z]{2})\s*(.*)", postcode_plaats.strip())
    postcode = pc_match.group(1).strip() if pc_match else ""
    stad = pc_match.group(2).strip() if pc_match else postcode_plaats

    bron = data.get("bron", "balie")
    oorsprong = {"email": "E-Mail", "zorgmail": "Zorgmail"}.get(bron, "Balie")

    billing = {
        "first_name": voornaam,
        "last_name": achternaam,
        "address_1": straat,
        "city": stad,
        "postcode": postcode,
        "country": "NL",
        "email": data.get("email") or "onbekend@farmamed.nl",
        "phone": data.get("telefoon") or "",
    }

    line_items = []
    regel_details = []
    totaal_tubes = 0
    for idx, rg_in in enumerate(regels_in):
        med = rg_in.get("medicijn", "")
        pid = product_id if idx == 0 else await _zoek_product_id(med, wc_url, wc_key, wc_secret)
        hoeveelheid_str = str(rg_in.get("hoeveelheid") or "30")
        getal_match = _re.search(r"[\d.]+", hoeveelheid_str.replace(",", "."))
        totaal = float(getal_match.group(0)) if getal_match else 30.0
        verpak = _zoek_verpakkingsgrootte(med) or 30.0
        tubes = max(1, round(totaal / verpak))
        totaal_tubes += tubes
        if pid:
            line_items.append({"product_id": pid, "quantity": tubes})
        regel_details.append({"medicijn": med, "product_id": pid, "aantal_tubes": tubes,
                              "verpakkingsgrootte": verpak, "hoeveelheid": rg_in.get("hoeveelheid") or "",
                              "iter": rg_in.get("iter") or "", "gebruiksaanwijzing": rg_in.get("gebruiksaanwijzing") or ""})
    aantal_tubes = regel_details[0]["aantal_tubes"]
    verpakkingsgrootte = regel_details[0]["verpakkingsgrootte"]
    # WMG-tarief: altijd één keer per order, ook bij meerdere receptregels
    line_items.append({"product_id": 1139, "quantity": 1})

    coulance_bedrag = _haal_coulance_korting(data.get("email") or "")
    korting_totaal = 0.0
    if coulance_bedrag > 0:
        korting_totaal = round(coulance_bedrag * totaal_tubes, 2)
        line_items.append({
            "product_id": 1647,  # Coulanceregeling per tube
            "quantity": totaal_tubes,
            "subtotal": f"-{korting_totaal}",
            "total": f"-{korting_totaal}",
        })

    return {
        "medicijn": medicijn, "product_id": product_id, "regel_details": regel_details,
        "aantal_tubes": aantal_tubes, "verpakkingsgrootte": verpakkingsgrootte,
        "billing": billing, "line_items": line_items, "oorsprong": oorsprong,
        "coulance_bedrag": coulance_bedrag, "coulance_totaal": korting_totaal,
        "voornaam": voornaam, "achternaam": achternaam,
    }


@app.post("/api/preview-order")
async def preview_order(request: Request):
    """
    Toont precies wat er zou gebeuren bij het aanmaken van een order —
    zonder de order daadwerkelijk aan te maken. Gebruikt dezelfde
    berekeningsfunctie als maak_order(), dus gegarandeerd dezelfde uitkomst
    als de daadwerkelijke aanmaak. Haalt alleen (read-only) prijzen op bij
    WooCommerce om een correct totaalbedrag te kunnen tonen.
    """
    data = await request.json()

    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")
    if not all([wc_url, wc_key, wc_secret]):
        return JSONResponse(content={"fout": "WooCommerce niet geconfigureerd"})

    berekening = await _bereken_order_details(data, wc_url, wc_key, wc_secret)

    regels = []
    totaal = 0.0
    for item in berekening["line_items"]:
        pid = item["product_id"]
        qty = item["quantity"]
        if "total" in item:
            # Korting: prijs is al expliciet ingesteld, geen catalogusprijs nodig
            bedrag = float(item["total"])
            naam = "Coulanceregeling per tube"
        else:
            naam, prijs_per_stuk = f"Product #{pid}", 0.0
            try:
                resp = http_requests.get(f"{wc_url}/wp-json/wc/v3/products/{pid}", headers=_wc_auth(wc_key, wc_secret), timeout=8)
                if resp.status_code == 200:
                    p = resp.json()
                    naam = p.get("name", naam)
                    prijs_per_stuk = float(p.get("price") or 0)
            except Exception:
                pass
            bedrag = round(prijs_per_stuk * qty, 2)
        regels.append({"naam": naam, "product_id": pid, "aantal": qty, "bedrag": round(bedrag, 2)})
        totaal += bedrag

    return JSONResponse(content={
        "medicijn": berekening["medicijn"],
        "medicijn_gevonden": all(d["product_id"] is not None for d in berekening["regel_details"]),
        "medicijnen": [{"medicijn": d["medicijn"], "gevonden": d["product_id"] is not None,
                        "aantal_tubes": d["aantal_tubes"], "verpakkingsgrootte": d["verpakkingsgrootte"]}
                       for d in berekening["regel_details"]],
        "aantal_tubes": berekening["aantal_tubes"],
        "verpakkingsgrootte": berekening["verpakkingsgrootte"],
        "patient_naam": f"{berekening['voornaam']} {berekening['achternaam']}".strip(),
        "email": berekening["billing"]["email"],
        "coulance_van_toepassing": berekening["coulance_bedrag"] > 0,
        "coulance_bedrag_per_tube": berekening["coulance_bedrag"],
        "regels": regels,
        "totaal": round(totaal, 2),
    })


@app.post("/api/maak-order")
async def maak_order(request: Request):
    """Maak een WooCommerce bestelling aan op basis van de receptgegevens."""
    data = await request.json()

    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    if not all([wc_url, wc_key, wc_secret]):
        return JSONResponse(content={"fout": "WooCommerce niet geconfigureerd"})

    berekening = await _bereken_order_details(data, wc_url, wc_key, wc_secret)
    medicijn = berekening["medicijn"]
    product_id = berekening["product_id"]
    billing = berekening["billing"]
    line_items = berekening["line_items"]
    oorsprong = berekening["oorsprong"]
    # Bij meerdere receptregels in één order: per veld alle regels onder elkaar/achter elkaar zetten
    _rd = berekening["regel_details"]
    if len(_rd) > 1:
        medicijn_tekst = " + ".join(d["medicijn"] for d in _rd)
        hoeveelheid_tekst = " + ".join(str(d["hoeveelheid"]) for d in _rd)
        iter_tekst = " + ".join(str(d["iter"]) for d in _rd)
        gebruik_tekst = "\n".join(f"{d['medicijn']}: {d['gebruiksaanwijzing']}" for d in _rd)
    else:
        medicijn_tekst = data.get("medicijn") or ""
        hoeveelheid_tekst = data.get("hoeveelheid") or ""
        iter_tekst = data.get("iter") or ""
        gebruik_tekst = data.get("gebruiksaanwijzing") or ""

    order_payload = {
        "status": "pending",
        "billing": billing,
        "shipping": billing,
        "line_items": line_items,
        "meta_data": [
            {"key": "geboortedatum",    "value": data.get("geboortedatum") or ""},
            {"key": "_geboortedatum",   "value": data.get("geboortedatum") or ""},
            {"key": "billing_birth",    "value": _nl_naar_amerikaans(data.get("geboortedatum") or "")},
            {"key": "_billing_birth",   "value": _nl_naar_amerikaans(data.get("geboortedatum") or "")},
            {"key": "bsn",              "value": data.get("bsn") or ""},
            {"key": "voorschrijver",    "value": data.get("voorschrijver") or ""},
            {"key": "agb_code",         "value": data.get("agb_code") or ""},
            {"key": "big_nummer",       "value": data.get("big_nummer") or ""},
            {"key": "recept_datum",     "value": data.get("recept_datum") or ""},
            {"key": "medicijn_ocr",     "value": medicijn_tekst},
            {"key": "hoeveelheid",      "value": hoeveelheid_tekst},
            {"key": "gebruiksaanwijzing","value": gebruik_tekst},
            {"key": "iter",             "value": iter_tekst},
            {"key": "oorsprong",        "value": oorsprong},
            {"key": "_created_via_farmamed", "value": "Farmamed_apotheek"},
            {"key": "Oorsprong bestelling", "value": oorsprong},
        ],
        "customer_note": f"Recept ingediend via {oorsprong}. Medicijn: {medicijn_tekst or medicijn}",
    }

    try:
        response = http_requests.post(
            f"{wc_url}/wp-json/wc/v3/orders",
            headers=_wc_auth(wc_key, wc_secret),
            json=order_payload,
            timeout=20,
        )
        print(f"[maak-order] HTTP {response.status_code}: {response.text[:300]}")
        if not response.ok:
            # De generieke 'raise_for_status()'-tekst ("400 Client Error: ...")
            # verbergt de eigenlijke reden die WooCommerce teruggeeft (bijv.
            # een ongeldig product-ID of een afgewezen veld) — die WEL tonen,
            # zodat dit niet elke keer via de server-log hoeft te worden opgezocht.
            try:
                _wc_json = response.json()
                wc_detail = _wc_json.get("message", response.text[:300])
                # Bij 'Ongeldige parameter(s): billing' zegt WooCommerce pas in
                # data.params WELK veld fout is (bijv. "billing[email] is geen
                # geldig e-mailadres") — dat erbij tonen.
                _params = (_wc_json.get("data") or {}).get("params") or {}
                if _params:
                    wc_detail += " — " + "; ".join(f"{k}: {v}" for k, v in _params.items())
            except Exception:
                wc_detail = response.text[:300]
            return JSONResponse(content={"fout": f"WooCommerce ({response.status_code}): {wc_detail}"})
        order = response.json()

        # Sla patiënt + order + voorschrijver op in PostgreSQL. Eerder gebeurde dit
        # alléén als er een patiënt gevonden/aangemaakt kon worden — een Balie-klant
        # zonder e-mailadres gaf dus GEEN opslag van order en voorschrijver. Nu wordt
        # de order altijd opgeslagen (patient_id mag dan leeg zijn), en een mislukte
        # opslag wordt in de response teruggegeven in plaats van alleen geprint.
        db_fout = None
        if _DATABASE_URL:
            try:
                import re as _re2
                _voornaam_lokaal, _achternaam_lokaal = _splits_voornaam_achternaam(data.get("patient_naam") or "")
                _pcm = _re2.match(r"(\d{4}\s*[A-Za-z]{2})\s*(.*)", (data.get("postcode_plaats") or "").strip())
                _bil = {"email": data.get("email", ""), "first_name": _voornaam_lokaal, "last_name": _achternaam_lokaal,
                        "phone": data.get("telefoon", ""), "address_1": data.get("straat", ""),
                        "postcode": _pcm.group(1).strip() if _pcm else data.get("postcode", ""),
                        "city": _pcm.group(2).strip() if _pcm else (data.get("woonplaats", "") or "")}
                _gbd = _nl_naar_amerikaans(data.get("geboortedatum", ""))
                _pid = _zoek_of_maak_patient(_bil, data.get("bsn", ""), _gbd)
                _vid = _zoek_of_maak_voorschrijver(data.get("voorschrijver", ""), data.get("agb_code", ""))
                _sla_order_op(wc_order_id=str(order["id"]), patient_id=_pid, voorschrijver_id=_vid,
                              medicijn_id=_zoek_medicijn_id(data.get("medicijn", "")),
                              hoeveelheid=1, recept_datum=data.get("recept_datum", ""))
                print(f"[maak-order] #{order['id']} opgeslagen: patient={_pid} voorschrijver={_vid} "
                      f"(naam={data.get('voorschrijver','')!r}, agb={data.get('agb_code','')!r})")
            except Exception as _e:
                db_fout = str(_e)
                print(f"[maak-order] DB fout: {_e}")

        # Sla order_id op bij e-mail maar markeer NIET als verwerkt
        # Verwerkt wordt pas gezet als apotheker op "E-mail verwerkt" klikt
        if data.get("bron") == "email" and data.get("email_uid"):
            email_cached = _zoek_email_op_uid(data["email_uid"])
            if email_cached:
                email_cached["order_id"] = order["id"]
                _sla_email_op(email_cached)

        # Order vanuit een Zorgmail-bericht: koppel het order-nummer aan het bericht
        if data.get("bron") == "zorgmail" and data.get("zorgmail_id"):
            try:
                _zm_init_db()
                _zc = _pg_conn(); _zcur = _zc.cursor()
                _zcur.execute("""UPDATE zorgmail_berichten SET wc_order_ids = COALESCE(wc_order_ids,'[]'::jsonb) || to_jsonb(%s::text)
                                 WHERE id=%s AND NOT (COALESCE(wc_order_ids,'[]'::jsonb) ? %s)""",
                              (str(order["id"]), int(data["zorgmail_id"]), str(order["id"])))
                _zc.commit(); _zcur.close(); _zc.close()
            except Exception as _e:
                print(f"[maak-order] Zorgmail-koppeling mislukt: {_e}")
            # Het Zorgmail-bericht ÍS de verstrekking: leg dat vast met het bericht-ID
            try:
                _vk_zet(order["id"], "zorgmail", int(data["zorgmail_id"]))
            except Exception as _e:
                print(f"[maak-order] Verstrekking (zorgmail) vastleggen mislukt: {_e}")

        # Factuurmail: WooCommerce's 'Bestelgegevens'-mail (klantfactuur, met betaallink) direct na het
        # aanmaken, ongeacht of er al betaald is. De PDF-factuur wordt er door de WooCommerce-plug-in
        # "PDF Invoices & Packing Slips" aan gehangen (instelling bij die plug-in: e-mail 'Klantfactuur /
        # Bestelgegevens'). Staat standaard UIT: zet in Railway FACTUUR_MAIL_BIJ_ORDER=1 zodra de plug-in
        # staat. Een mislukte mail breekt het aanmaken van de order nooit af.
        factuur_mail = _stuur_factuurmail(order["id"], billing.get("email"), wc_url, wc_key, wc_secret)

        return JSONResponse(content={
            "order_id": order["id"],
            "status": order["status"],
            "db_fout": db_fout,
            "factuur_mail": factuur_mail,
        })
    except Exception as e:
        return JSONResponse(content={"fout": str(e)})


@app.post("/api/order/{order_id}/verstuur-naar-klant")
async def verstuur_order_naar_klant(order_id: int):
    """
    Verstuurt de bestelgegevens naar de klant, ZONDER de orderstatus te
    wijzigen — de klant moet mogelijk nog betalen, dus een order naar
    'processing' zetten puur om een e-mail te versturen zou (nu we
    'processing' expliciet als 'betaald' behandelen, zie de
    betalingen-verwerken-flow) een verkeerd signaal afgeven.

    Probeert eerst het speciale WooCommerce-endpoint hiervoor
    (POST .../actions/send_order_details, beschikbaar vanaf WooCommerce 9.5)
    — valt terug op een klantnotitie (die WooCommerce automatisch als e-mail
    verstuurt) als dat endpoint niet bestaat op een oudere WooCommerce-versie.
    """
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(status_code=500, content={"ok": False, "fout": "WooCommerce niet geconfigureerd"})

    try:
        resp = http_requests.post(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}/actions/send_order_details",
            headers=_wc_auth(wc_key, wc_secret),
            timeout=15,
        )
        if resp.status_code in (200, 201):
            return JSONResponse(content={"ok": True, "methode": "send_order_details"})
        if resp.status_code != 404:
            # Endpoint bestaat wel, maar iets anders ging mis — niet stilzwijgend
            # doorvallen naar de terugval, want dat zou de echte fout verbergen.
            return JSONResponse(status_code=500, content={"ok": False, "fout": f"HTTP {resp.status_code}: {resp.text[:200]}"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})

    # Terugval: oudere WooCommerce zonder send_order_details — een klantnotitie
    # activeert WooCommerce's eigen 'Notitie van de klant'-e-mail, ook zonder statuswijziging.
    try:
        resp2 = http_requests.post(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}/notes",
            headers=_wc_auth(wc_key, wc_secret),
            json={
                "note": "Uw bestelgegevens: zie het overzicht in uw account of neem contact op voor details.",
                "customer_note": True,
            },
            timeout=15,
        )
        resp2.raise_for_status()
        return JSONResponse(content={"ok": True, "methode": "klantnotitie (terugval)"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})


@app.post("/api/order/{order_id}/verstuur-in-behandeling-mail")
async def verstuur_in_behandeling_mail(order_id: int):
    """
    Verstuurt WooCommerce's eigen standaardmail 'Bestelling in behandeling'
    (template customer_processing_order, de inhoud uit de WooCommerce
    e-mailcustomizer) naar de klant — via het WooCommerce-endpoint
    POST .../orders/{id}/actions/send_email (WooCommerce 9.5+). Verving op
    verzoek van Gijs (8 nov 2026) de eigen SMTP-mail vanaf info@farmamed.nl;
    de SMTP-code is daarmee overbodig en verwijderd.

    Geen statuswijziging: de order staat in deze flow al op 'processing'
    (betaald), dus alleen de mail wordt (opnieuw) getriggerd. Let op: WooCommerce
    triggert hiervoor de hook woocommerce_order_status_pending_to_processing_
    notification, waar standaard ook de 'Nieuwe bestelling'-mail aan de
    winkeleigenaar aan hangt — die kan dus ook (opnieuw) binnenkomen.
    """
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(status_code=500, content={"ok": False, "fout": "WooCommerce niet geconfigureerd"})

    try:
        resp = http_requests.post(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}/actions/send_email",
            headers=_wc_auth(wc_key, wc_secret),
            json={"template_id": "customer_processing_order"},
            timeout=20,
        )
    except Exception as e:
        return JSONResponse(content={"ok": False, "fout": f"Kon WooCommerce niet bereiken: {e}"})

    print(f"[in-behandeling-mail] order {order_id}: HTTP {resp.status_code}: {resp.text[:300]}")
    if resp.status_code in (200, 201):
        try:
            melding = resp.json().get("message", "")
        except Exception:
            melding = ""
        return JSONResponse(content={"ok": True, "melding": melding})

    try:
        detail = resp.json()
        wc_code = detail.get("code", "")
        wc_bericht = detail.get("message", resp.text[:300])
    except Exception:
        wc_code, wc_bericht = "", resp.text[:300]

    if resp.status_code == 404 and wc_code in ("rest_no_route", ""):
        fout = ("Dit WooCommerce kent het endpoint 'send_email' niet (nodig: WooCommerce 9.5 of nieuwer) "
                f"— {wc_bericht}")
    elif wc_code == "woocommerce_rest_invalid_email_template":
        fout = ("WooCommerce staat de mail 'Bestelling in behandeling' voor deze order niet toe "
                f"(staat de order op 'in behandeling' en is die mail ingeschakeld bij WooCommerce > "
                f"Instellingen > E-mails?) — {wc_bericht}")
    else:
        fout = f"WooCommerce ({resp.status_code}): {wc_bericht}"
    return JSONResponse(content={"ok": False, "fout": fout})


# Volledige productcatalogus Farmamed
FARMAMED_PRODUCTEN = [
    (3430, "Tretinoïne crème 0.1% FNA - tegen huidveroudering (30 gram)"),
    (2760, "Tadalafil 5mg tabletten op recept (Sandoz)"),
    (2734, "Oxybutynine"),
    # 90-grams-varianten bewust verwijderd (26-8-2026): Tretinoïne 0,02% en
    # 0,05% bestaan alleen nog als 30-grams-product in WooCommerce. 90 gram
    # wordt voortaan gewoon quantity=3 op datzelfde 30-grams-product — geen
    # apart WC-product meer nodig, en voorkomt de dubbelzinnigheid die eerder
    # ontstond bij het koppelen van wc_product_id per medicijn.
    (1994, "Isoso in Lidocaine"),
    (1947, "Gabapentine crème 10% (SAW-crème)"),
    (1666, "Tretinoïne crème 0.05% FNA - tegen huidveroudering (30 gram)"),
    (1658, "Clonidine crème 0,1% (SAW-crème)"),
    (1185, "Proefbehandeling pijnstillende crèmes"),
    (1167, "Tretinoïne crème 0.02% FNA - tegen huidveroudering (30 gram)"),
    (1157, "Naltrexon (Low Dose) - LDN 1.0 - 4.5 mg"),
    (946,  "Clonidine crème 0,2% (SAW-crème)"),
    (945,  "Ketamine crème 10% (SAW-crème)"),
    (944,  "Baclofen crème 5% (SAW-crème)"),
    (943,  "Fenytoïne crème 5% (SAW-crème)"),
    (942,  "Fenytoïne crème 10% (SAW-crème)"),
    (940,  "Fenytoïne crème 20% (SAW-crème)"),
    (939,  "Amitriptyline crème 5% (SAW-crème)"),
    (937,  "Amitriptyline crème 10% (SAW-crème)"),
]


def _zoek_wc_product_id_via_database(medicijn_naam: str) -> int | None:
    """
    Zoekt het WooCommerce product-ID rechtstreeks op via medicijnen.wc_product_id
    (gezet door sync_permutaties.py) — deterministisch, geen fuzzy-gok.

    Het meegegeven 'medicijn_naam' is de door de apotheker GEKOZEN waarde uit
    de medicijn-dropdown (o-medicijn), niet vrije OCR-tekst — dus alleen een
    exacte (genormaliseerde) match is hier op zijn plaats. Een fuzzy-fallback
    stond hier eerder wél, en matchte het gekozen medicijn soms foutief aan
    een heel ander medicijn met een toevallig gelijkende naam (bijv. Baclofen
    → Ketamine) — veiligheidsrisico voor een apotheek-applicatie, dus
    verwijderd. Geeft None terug als dit medicijn nog niet gekoppeld is in de
    database, zodat de aanroeper op de AI-matching kan terugvallen.
    """
    if not medicijn_naam or not _DATABASE_URL:
        return None
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT wc_product_id, naam_smarthub, naam_woocommerce, naam_canoniek FROM medicijnen WHERE wc_product_id IS NOT NULL")
        rijen = cur.fetchall()
        naam_norm = _normaliseer_naam(medicijn_naam)

        # Alleen exacte match (het normale geval: de dropdown levert de
        # canonieke naam al letterlijk) — geen fuzzy-gok meer.
        for wc_id, naam_sh, naam_wc, naam_can in rijen:
            for veld in [naam_can, naam_wc, naam_sh]:
                if veld and _normaliseer_naam(veld) == naam_norm:
                    return wc_id

        return None
    finally:
        cur.close()
        conn.close()


def _zoek_verpakkingsgrootte(medicijn_naam: str) -> int | None:
    """
    Zoekt de daadwerkelijke verpakkingsgrootte van een medicijn op (gram per
    tube, of tabletten per doosje — via sync_permutaties.py). Gebruikt om de
    WooCommerce-bestelhoeveelheid correct te berekenen, i.p.v. altijd blind
    'gram / 30' aan te nemen — dat klopt niet voor tabletten (bijv. 28 per
    doosje) of afwijkende verpakkingen (bijv. Proefbehandeling, 25 gram).
    Geeft None terug als dit medicijn nog niet gekoppeld is, zodat de
    aanroeper op de oude /30-aanname kan terugvallen.
    """
    from rapidfuzz import fuzz
    if not medicijn_naam or not _DATABASE_URL:
        return None
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT verpakkingsgrootte, naam_smarthub, naam_woocommerce, naam_canoniek FROM medicijnen WHERE verpakkingsgrootte IS NOT NULL")
        rijen = cur.fetchall()
        naam_norm = _normaliseer_naam(medicijn_naam)

        for grootte, naam_sh, naam_wc, naam_can in rijen:
            for veld in [naam_can, naam_wc, naam_sh]:
                if veld and _normaliseer_naam(veld) == naam_norm:
                    return grootte

        beste_score, beste_grootte = 0, None
        for grootte, naam_sh, naam_wc, naam_can in rijen:
            for veld in [naam_can, naam_wc, naam_sh]:
                if not veld:
                    continue
                score = max(
                    fuzz.token_set_ratio(naam_norm, _normaliseer_naam(veld)),
                    fuzz.partial_ratio(naam_norm, _normaliseer_naam(veld)),
                )
                if score > beste_score:
                    beste_score, beste_grootte = score, grootte
        return beste_grootte if beste_score >= 80 else None
    finally:
        cur.close()
        conn.close()


async def _zoek_product_id(medicijn_naam: str, wc_url: str, wc_key: str, wc_secret: str) -> int | None:
    """
    Zoek het beste WooCommerce product-ID op basis van medicijnnaam.

    Volgorde: 1) exacte database-koppeling (medicijnen.wc_product_id — gezet
    via sync_permutaties.py, deterministisch, geen gok nodig), 2) AI-matching
    op de FARMAMED_PRODUCTEN-lijst als terugval voor medicijnen die nog niet
    gekoppeld zijn. Dit maakt 'order aanmaken' voor gekoppelde medicijnen
    net zo betrouwbaar als klonen — geen AI-onzekerheid meer in de weg.
    """
    if not medicijn_naam:
        return None

    db_product_id = _zoek_wc_product_id_via_database(medicijn_naam)
    if db_product_id:
        return db_product_id

    # Bouw productlijst op als tekst voor Claude
    producten_tekst = "\n".join([f"ID {pid}: {naam}" for pid, naam in FARMAMED_PRODUCTEN])

    prompt = f"""Je bent een farmaceutisch assistent. Zoek het best passende product-ID uit de lijst.

Uitgelezen medicijn van recept: "{medicijn_naam}"

Beschikbare producten:
{producten_tekst}

Regels:
- Match op werkzame stof (bijv. tretinoïne = tretinoine = retinoïnezuur)
- Match op concentratie (0.02% = 0,02% = 0.2 mg/g)
- Bij meerdere hoeveelheden (30g vs 90g): kies 30 gram tenzij recept anders aangeeft
- Geef ALLEEN het getal van het product-ID terug, niets anders
- Als er geen match is geef je: 0"""

    try:
        resp = http_requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 200,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=15,
        )
        _anthropic_check(resp)
        product_id_str = _anthropic_tekst(resp).strip()
        product_id = int(product_id_str)
        if product_id > 0:
            return product_id
    except Exception:
        pass

    # Fallback: fuzzy matching
    from rapidfuzz import fuzz
    beste_score = 0
    beste_id = None
    medicijn_norm = _normaliseer_medicijn(medicijn_naam)
    for pid, naam in FARMAMED_PRODUCTEN:
        naam_norm = _normaliseer_medicijn(naam)
        score = fuzz.token_sort_ratio(medicijn_norm, naam_norm)
        if score > beste_score:
            beste_score = score
            beste_id = pid
    return beste_id if beste_score > 50 else None


# ------------------------------------------------------------------
# Orders pagina
# ------------------------------------------------------------------

@app.get("/bestellingen")
async def haal_bestellingen_op():
    headers={"Accept": "application/json"},
    from datetime import datetime, timedelta
    """Haalt openstaande WooCommerce orders op met betaal- en verzendstatus."""
    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")
    sc_public = os.getenv("SENDCLOUD_PUBLIC_KEY", "")
    sc_secret = os.getenv("SENDCLOUD_SECRET_KEY", "")
    paynl_token = os.getenv("PAYNL_API_TOKEN", "")
    paynl_service = os.getenv("PAYNL_SERVICE_ID", "")

    if not all([wc_url, wc_key, wc_secret]):
        return JSONResponse(content={"fout": "WooCommerce niet geconfigureerd"})

    # Haal openstaande orders op
    try:
        # Haal alle pagina's op (WooCommerce max 100 per pagina)
        orders_raw = []
        from datetime import datetime as _dt, timedelta as _td
        twee_weken_geleden = (_dt.now() - _td(weeks=2)).strftime("%Y-%m-%dT00:00:00")
        pagina = 1
        while True:
            resp = http_requests.get(
                f"{wc_url}/wp-json/wc/v3/orders",
                headers=_wc_auth(wc_key, wc_secret),
                params={"status": "processing,pending,on-hold", "per_page": 100, "orderby": "date", "order": "desc", "page": pagina, "after": twee_weken_geleden},
                timeout=20,
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            orders_raw.extend(batch)
            if len(batch) < 100:
                break
            pagina += 1
    except Exception as e:
        return JSONResponse(content={"fout": str(e)})

    # Haal SendCloud zendingen op als credentials beschikbaar
    sendcloud_zendingen = {}
    if sc_public and sc_secret:
        try:
            sc_resp = http_requests.get(
                "https://panel.sendcloud.sc/api/v2/parcels",
                auth=(sc_public, sc_secret),
                params={"after": twee_weken_geleden,},
                timeout=10,
            )
            if sc_resp.status_code == 200:
                for p in sc_resp.json().get("parcels", []):
                    ref = str(p.get("order_number") or p.get("external_reference") or "")
                    if ref:
                        sendcloud_zendingen[ref] = {
                            "status": p.get("status", {}).get("message", ""),
                            "tracking": p.get("tracking_number", ""),
                            "tracking_url": p.get("tracking_url", ""),
                        }
        except Exception:
            pass

    # Verwerk orders
    orders = []
    _ids = [o["id"] for o in orders_raw]
    vk = _vk_haal(_ids)      # verstrekking (eigen tabel)
    vz = _vz_haal(_ids)      # verzending (eigen tabel)
    for o in orders_raw:
        billing = o.get("billing", {})
        meta = {m["key"]: m["value"] for m in o.get("meta_data", [])}
        items = o.get("line_items", [])
        naam = f"{billing.get('first_name','')} {billing.get('last_name','')}".strip()
        medicijn = items[0]["name"] if items else "—"
        order_id = str(o["id"])
        v = vk.get(order_id)
        if not v and meta.get("_farmamed_verstrekking", "") == "1":
            _vk_zet(order_id, "woocommerce-meta")
            v = {"op": "", "bron": "woocommerce-meta", "zorgmail_id": None}

        # Betaalstatus: Pay, Bank, Anders of Niet betaald
        betaal_methode = o.get("payment_method", "")
        datum_betaald = o.get("date_paid")
        bank_betaald = meta.get("_farmamed_bank_betaald", "") == "1"
        order_status_val = o.get("status", "")

        if order_status_val == "pending":
            betaal_status = "Niet betaald"
            betaal_type = "onbetaald"
        elif datum_betaald and o.get("transaction_id") and ("pay" in betaal_methode.lower() or "paynl" in betaal_methode.lower()):
            betaal_status = "Pay"
            betaal_type = "pay"
        elif bank_betaald:
            betaal_status = "Bank"
            betaal_type = "bank"
        else:
            betaal_status = "Anders"
            betaal_type = "anders"

        # Verzendstatus: haal ordernotities op voor SendCloud tracking
        zending = sendcloud_zendingen.get(order_id) or sendcloud_zendingen.get(f"#{order_id}")
        verzend_status = "Niet verzonden"
        tracking_url = ""
        tracking_nr = ""

        if zending:
            verzend_status = zending["status"]
            tracking_url = zending["tracking_url"]
            tracking_nr = zending["tracking"]
        else:
            pass  # Ordernotities worden niet opgehaald voor snelheid

        # Verzonden: SendCloud-zending of eerder vastgelegd in de eigen tabel (ordernotitie met tracking)
        verzonden = bool(zending) or (order_id in vz)
        if zending and order_id not in vz:
            _vz_zet(order_id, tracking_url, "sendcloud")
        if not zending and order_id in vz:
            verzend_status = "Verzonden"
            tracking_url = vz[order_id].get("tracking_url", "")

        # Oorsprong
        oorsprong = meta.get("oorsprong", "")
        if not oorsprong:
            via = o.get("created_via", "")
            oorsprong = "Webshop" if via == "checkout" else "API"
        if v and v.get("bron") == "zorgmail":
            oorsprong = "Zorgmail"

        heeft_v = bool(v)
        # Fase: wat moet er nu met deze order gebeuren (volgorde = prioriteit)
        if not heeft_v:
            fase = "verstrekking"
        elif betaal_type == "onbetaald":
            fase = "betaling"
        elif not verzonden:
            fase = "verzenden"
        else:
            fase = "klaar"

        # Haal ordernotities op
        o["order_notes"] = []

        orders.append({
            "id": o["id"],
            "status": o.get("status", ""),
            "datum": o.get("date_created", "")[:10],
            "klant_naam": naam,
            "medicijn": medicijn[:40],
            "totaal": o.get("total", "0"),
            "betaal_status": betaal_status,
            "betaal_type": betaal_type,
            "verzend_status": verzend_status,
            "tracking_url": tracking_url,
            "tracking_nr": tracking_nr,
            "oorsprong": oorsprong,
            "verzonden": verzonden,
            "heeft_verstrekking": heeft_v,
            "verstrekking_bron": (v or {}).get("bron", ""),
            "verstrekking_op": (v or {}).get("op", ""),
            "zorgmail_id": (v or {}).get("zorgmail_id"),
            "fase": fase,
        })

    return JSONResponse(content={"orders": orders})


@app.post("/api/verwerk-mt940")
async def verwerk_mt940(bestand: UploadFile = File(...), request: Request = None):
    """MT940 parser: gaat door betalingen (0-350 euro) en zoekt per betaling een order.
    Stap 1: ordernummer in omschrijving (4 cijfers) → directe match
    Stap 2: achternaam fuzzy match + zelfde bedrag → naam match
    """
    import re as _re
    from rapidfuzz import fuzz

    inhoud = await bestand.read()
    tekst = inhoud.decode("utf-8", errors="replace")
    FARMAMED_AGB = "02009907"

    # --- Stap 1: parse MT940 betalingen ---
    betalingen = []
    for blok in _re.split(r":61:", tekst)[1:]:
        try:
            header = _re.match(r"(\d{6})(\d{4})?([CD])(\d+),(\d*)", blok)
            if not header or header.group(3) == "D":
                continue
            d = header.group(1)
            datum = f"20{d[:2]}-{d[2:4]}-{d[4:6]}"
            bedrag = float(f"{header.group(4)}.{header.group(5) or '00'}")
            if bedrag <= 0 or bedrag > 350:
                continue
            oms_match = _re.search(r":86:(.*?)(?=:6[12]:|:62|$)", blok, _re.DOTALL)
            if not oms_match:
                continue
            oms_raw = oms_match.group(1)
            if any(w in oms_raw for w in ["Pay.nl", "CLEARING", "Stichting Pay"]):
                continue

            naam = ""
            oms_naam = oms_raw.replace("/NA\r\nME/", "/NAME/").replace("/NA\nME/", "/NAME/")
            nm = _re.search(r"/NAME/([^/]+)", oms_naam)
            if nm:
                naam = _re.sub(r"\s+", " ", nm.group(1)).strip()
                naam = _re.sub(r"^(De heer|Mevr?\.?|Dhr\.?|Mw\.?)\s+", "", naam, flags=_re.IGNORECASE).strip()
                naam = _re.sub(r"\s+(cj|eo|e/o)\s*$", "", naam, flags=_re.IGNORECASE).strip()

            remi = ""
            rm = _re.search(r"/REMI/(.+?)(?=/EREF/|/CSID/|$)", oms_raw, _re.DOTALL)
            if rm:
                remi = _re.sub(r"\s+", " ", rm.group(1)).strip()

            # Zoek 4-cijferig ordernummer in omschrijving
            order_nr = ""
            if remi:
                rc = remi.replace(FARMAMED_AGB, "")
                rc_nospace = _re.sub(r"\s+", "", rc)
                nm2 = _re.search(
                    r"(?:ordernummer|ordernr|order|fact(?:uur)?|bestelling)[nr\.#]*(\d{3,5})",
                    rc_nospace, _re.IGNORECASE
                )
                if nm2:
                    order_nr = nm2.group(1)
                    if not (3 <= len(order_nr) <= 5):
                        order_nr = ""
                if not order_nr:
                    # Zoek los 4-cijferig getal dat een ordernummer kan zijn
                    for m in _re.finditer(r"\b(\d{4})\b", rc):
                        c = m.group(1)
                        if c != FARMAMED_AGB[:4] and not c.startswith("020"):
                            order_nr = c
                            break

            betalingen.append({
                "datum": datum, "bedrag": bedrag, "naam": naam,
                "remi": remi[:80], "order_nr": order_nr
            })
        except Exception:
            continue

    if not betalingen:
        return JSONResponse(content={"fout": "Geen betalingen gevonden (0-350 euro) in MT940 bestand"})

    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    # --- Stap 2: haal pending orders op ---
    orders = []
    try:
        pagina = 1
        while True:
            resp = http_requests.get(
                f"{wc_url}/wp-json/wc/v3/orders",
                headers=_wc_auth(wc_key, wc_secret),
                params={"status": "pending", "per_page": 100, "page": pagina},
                timeout=20,
            )
            if resp.status_code != 200:
                break
            batch = resp.json()
            if not batch:
                break
            orders.extend(batch)
            if len(batch) < 100:
                break
            pagina += 1
    except Exception:
        pass

    # Bouw order-index: id → order info
    order_index = {}
    for o in orders:
        billing = o.get("billing", {})
        order_index[str(o["id"])] = {
            "id": o["id"],
            "klant_naam": f"{billing.get('first_name','')} {billing.get('last_name','')}".strip(),
            "achternaam": billing.get("last_name", ""),
            "totaal": o.get("total", "0"),
            "datum": o.get("date_created", "")[:10],
            "status": o.get("status", ""),
        }

    # --- Stap 3: match betalingen aan orders ---
    resultaten = []
    gebruikt_order_ids = set()

    for b in betalingen:
        match = None
        methode = "geen"

        # Stap 3a: ordernummer match
        if b.get("order_nr") and b["order_nr"] in order_index:
            o = order_index[b["order_nr"]]
            bedrag_klopt = abs(b["bedrag"] - float(o["totaal"])) < 0.02
            match = {"order": o, "methode": "ordernummer", "bedrag_klopt": bedrag_klopt, "score": 100}
            gebruikt_order_ids.add(b["order_nr"])

        # Stap 3b: naam fuzzy + bedrag match
        if not match and b.get("naam"):
            b_naam = _normaliseer_naam(b["naam"])
            beste_score = 0
            beste_order = None
            for oid, o in order_index.items():
                if oid in gebruikt_order_ids:
                    continue
                wc_naam = _normaliseer_naam(o["achternaam"])
                if not wc_naam:
                    continue
                score = fuzz.token_sort_ratio(b_naam, wc_naam)
                bedrag_klopt = abs(b["bedrag"] - float(o["totaal"])) < 0.02
                if score >= 70 and bedrag_klopt and score > beste_score:
                    beste_score = score
                    beste_order = o
            if beste_order:
                match = {"order": beste_order, "methode": "naam+bedrag", "bedrag_klopt": True, "score": beste_score}
                gebruikt_order_ids.add(str(beste_order["id"]))

        resultaten.append({
            "betaling": b,
            "match": match,
        })

    gematcht = sum(1 for r in resultaten if r["match"])

    return JSONResponse(content={
        "betalingen": len(betalingen),
        "orders_totaal": len(orders),
        "gematcht": gematcht,
        "resultaten": resultaten,
    })
def _is_order_verzonden(oid, wc_url: str, wc_key: str, wc_secret: str) -> tuple[bool, str]:
    """
    Checkt of een order al verzonden is, via dezelfde detectie als
    /api/verzend-status: een ordernotitie die 'sendcloud', 'postnl' of
    'tracking' bevat, mét een URL erin. Geeft (verzonden, tracking_url) terug.
    """
    import re as _re_verzonden
    try:
        resp = http_requests.get(
            f"{wc_url}/wp-json/wc/v3/orders/{oid}/notes",
            headers=_wc_auth(wc_key, wc_secret),
            timeout=5,
        )
        if resp.status_code == 200:
            for note in resp.json():
                note_tekst = note.get("note", "")
                if "sendcloud" in note_tekst.lower() or "postnl" in note_tekst.lower() or "tracking" in note_tekst.lower():
                    url_match = _re_verzonden.search(r'(https?://\S+)', note_tekst)
                    if url_match:
                        return True, url_match.group(1).replace("&amp;", "&").rstrip(".")
    except Exception:
        pass
    return False, ""


@app.post("/api/betalingen-verwerken")
async def betalingen_verwerken(request: Request):
    """
    Markeert geselecteerde orders als betaald in WooCommerce.

    Zet naar 'processing' (betaald, nog niet verzonden), of direct naar
    'completed' als er al een SendCloud-verzendnotitie op de order staat
    (betaald én verzonden — beide voorwaarden voor volledig afgerond).
    """
    body = await request.json()
    order_ids = body.get("order_ids", [])
    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    resultaten = []
    for oid in order_ids:
        try:
            verzonden, _ = _is_order_verzonden(oid, wc_url, wc_key, wc_secret)
            nieuwe_status = "completed" if verzonden else "processing"
            resp = http_requests.put(
                f"{wc_url}/wp-json/wc/v3/orders/{oid}",
                headers=_wc_auth(wc_key, wc_secret),
                json={
                    "status": nieuwe_status,
                    "meta_data": [{"key": "_farmamed_bank_betaald", "value": "1"}]
                },
                timeout=10,
            )
            resultaten.append({"order_id": oid, "ok": resp.status_code == 200, "status": nieuwe_status})
        except Exception as e:
            resultaten.append({"order_id": oid, "ok": False, "fout": str(e)})

    return JSONResponse(content={"resultaten": resultaten})


@app.post("/api/verzend-status")
async def haal_verzend_status(request: Request):
    """Haalt verzendstatus op uit ordernotities voor een lijst order IDs."""
    body = await request.json()
    order_ids = body.get("order_ids", [])
    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    resultaten = {}
    for oid in order_ids:
        verzonden, tracking_url = _is_order_verzonden(oid, wc_url, wc_key, wc_secret)
        resultaten[str(oid)] = {"verzonden": verzonden, "tracking_url": tracking_url}
        if verzonden:
            _vz_zet(oid, tracking_url, "ordernotitie")   # vastleggen: één bron voor kolom én filter

    return JSONResponse(content={"resultaten": resultaten})


@app.post("/api/order-afronden")
async def order_afronden(request: Request):
    """Markeert een of meerdere WooCommerce orders als completed."""
    body = await request.json()
    order_ids = body.get("order_ids", [])
    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    resultaten = []
    for oid in order_ids:
        try:
            resp = http_requests.put(
                f"{wc_url}/wp-json/wc/v3/orders/{oid}",
                headers=_wc_auth(wc_key, wc_secret),
                json={"status": "completed"},
                timeout=10,
            )
            resultaten.append({"order_id": oid, "ok": resp.status_code == 200})
        except Exception as e:
            resultaten.append({"order_id": oid, "ok": False, "fout": str(e)})

    return JSONResponse(content={"resultaten": resultaten})


@app.get("/status", response_class=HTMLResponse)
async def status_pagina():
    html_path = BASE_DIR / "templates" / "status.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/orders", response_class=HTMLResponse)
async def orders_pagina():
    html_path = BASE_DIR / "templates" / "orders.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.post("/api/zoek-herhaalorder")
async def zoek_herhaalorder(request: Request):
    """
    Zoekt een eerdere WooCommerce order op basis van e-mailadres en/of naam
    uit de e-mailbody. Geeft de beste match terug als kloonvoorstel.
    """
    body = await request.json()
    afzender_email = body.get("afzender_email", "")
    afzender_naam = body.get("afzender_naam", "")
    email_body = body.get("email_body", "")

    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    if not all([wc_url, wc_key, wc_secret]):
        return JSONResponse(content={"fout": "WooCommerce niet geconfigureerd"})

    # Laat Claude de echte afzender en inhoud uit de (doorgestuurde) mail extraheren
    prompt = f"""Analyseer deze e-mail. Het kan een doorgestuurde (forwarded) mail zijn.
Geef ALLEEN JSON terug, geen uitleg.

Directe afzender: {afzender_email}
Naam directe afzender: {afzender_naam}
Volledige e-mailinhoud:
{email_body[:2000]}

Instructies:
- Als dit een doorgestuurde mail is, gebruik dan het e-mailadres en naam van de ORIGINELE afzender (niet de doorsturende partij zoals info@farmamed.nl)
- De originele afzender staat meestal na "Van:", "From:", "Afzender:" of "-------- Oorspronkelijk bericht --------"
- Extraheer het medicijn en eventuele hoeveelheid uit de gehele inhoud inclusief het doorgestuurde deel
- BELANGRIJK: e-mails naar recept@farmamed.nl bevatten vaak een e-mailhandtekening van de apotheekmedewerker zelf onderaan de mail (naam, telefoonnummer, e-mailadres, functietitel). Dit is NOOIT de patiënt — negeer deze handtekeninginformatie volledig, ook als het de meest recente naam/contactgegevens in de mail lijkt.
- LET OP: sommige Nederlandse achternamen zijn ook gewone woorden of lijken op medische termen (bijv. "Stuitje", "Bakker", "Visser"). Neem bij een kort/dubbelzinnig bericht toch aan dat het een achternaam is, ook bij een mogelijke tikfout — behandel het niet als lichaamsdeel/medische term. Een verkeerde gok wordt later gecorrigeerd via een kandidatenlijst; een gemiste naam (null) blokkeert het verzoek helemaal.

{{
  "patient_naam": "naam van de originele patient/arts",
  "patient_email": "e-mailadres van de originele afzender",
  "geboortedatum": "geboortedatum van de patiënt in DD-MM-YYYY formaat, of null als niet genoemd",
  "medicijn": "gevraagd medicijn of null",
  "hoeveelheid": "hoeveelheid of null",
  "is_herhaalverzoek": true of false,
  "is_doorgestuurd": true of false,
  "notitie": "korte samenvatting van het verzoek"
}}"""

    try:
        resp = http_requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 1000,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=15,
        )
        _anthropic_check(resp)
        tekst = _anthropic_tekst(resp).strip().replace("```json","").replace("```","").strip()
        email_data = json.loads(tekst)
        if isinstance(email_data, list):   # model gaf een lijst i.p.v. één object
            email_data = next((d for d in email_data if isinstance(d, dict)), None)
        if not isinstance(email_data, dict):
            raise ValueError("onverwacht antwoordformaat")
    except Exception as e:
        email_data = {"patient_naam": afzender_naam, "is_herhaalverzoek": True}

    # Verzamel alle e-mailadressen: Claude-analyse, afzender, en uit de body
    _eigen_domeinen = ["farmamed.nl", "apotheekwoerden.nl"]
    def _is_eigen_mail(e):
        if not e: return True
        return any(str(e).lower().strip().endswith("@" + d) for d in _eigen_domeinen)

    import re as _re_mail
    email_kandidaten = []
    for k in [email_data.get("patient_email"), afzender_email]:
        if k and "@" in str(k) and not _is_eigen_mail(k):
            e = str(k).strip().lower()
            if e not in email_kandidaten:
                email_kandidaten.append(e)
    # Zoek ook in de e-mailbody
    if email_body:
        for gevonden in _re_mail.findall(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", email_body):
            if not _is_eigen_mail(gevonden) and gevonden.lower() not in email_kandidaten:
                email_kandidaten.append(gevonden.lower())

    zoek_email = email_kandidaten[0] if email_kandidaten else None
    zoek_naam = email_data.get("patient_naam") or afzender_naam

    # Zoek eerdere orders op e-mailadres
    beste_order = None
    beste_score = 0
    huidige_order_id = str(body.get("huidige_order_id", ""))

    try:
        # Zoek op e-mailadres — probeer alle gevonden adressen (afzender + body)
        for _email_kandidaat in email_kandidaten[:5]:  # max 5 pogingen
            if beste_order:
                break
            resp = http_requests.get(
                f"{wc_url}/wp-json/wc/v3/orders",
                headers=_wc_auth(wc_key, wc_secret),
                params={"search": _email_kandidaat, "per_page": 5, "orderby": "date", "order": "desc"},
                timeout=10,
            )
            orders = resp.json() if resp.status_code == 200 else []
            for order in (orders if isinstance(orders, list) else []):
                if str(order.get("id")) == huidige_order_id:
                    continue
                billing = order.get("billing", {})
                if billing.get("email", "").lower() == _email_kandidaat:
                    beste_order = order
                    beste_score = 100
                    zoek_email = _email_kandidaat
                    break

        # Fallback: lokale fuzzy matching op alle recente orders
        # Werkt ook bij spellingsfouten (Wilbrink vs Wilberink) en DDMMJJJJ geboortedatum
        if not beste_order:
            naam = zoek_naam
            import re as _re_gbd
            from rapidfuzz import fuzz

            # Normaliseer geboortedatum
            zoek_geboortedatum = email_data.get("geboortedatum") or ""
            if zoek_geboortedatum and _re_gbd.match(r"^\d{8}$", str(zoek_geboortedatum).strip()):
                g = str(zoek_geboortedatum).strip()
                zoek_geboortedatum = f"{g[0:2]}-{g[2:4]}-{g[4:8]}"
            # Zoek ook in e-mailbody
            if not zoek_geboortedatum and email_body:
                for pat in [r"(\d{2})[.\-/](\d{2})[.\-/](\d{4})", r"(\d{2})(\d{2})(\d{4})"]:
                    m_gbd = _re_gbd.search(pat, email_body)
                    if m_gbd:
                        d, mn, y = m_gbd.groups()
                        if 1 <= int(mn) <= 12 and 1 <= int(d) <= 31 and 1900 <= int(y) <= 2020:
                            zoek_geboortedatum = f"{d}-{mn}-{y}"
                            break

            zoek_achternaam = _normaliseer_naam(naam)
            zoek_woonplaats = (email_data.get("woonplaats") or "").lower().strip()

            if zoek_achternaam and len(zoek_achternaam) >= 3:
                # Haal laatste 500 orders lokaal op voor fuzzy matching
                alle_orders = []
                for _pag in range(1, 6):
                    _resp = http_requests.get(
                        f"{wc_url}/wp-json/wc/v3/orders",
                        headers=_wc_auth(wc_key, wc_secret),
                        params={"per_page": 100, "page": _pag, "orderby": "date", "order": "desc"},
                        timeout=15,
                    )
                    if _resp.status_code != 200:
                        break
                    _batch = _resp.json()
                    if not _batch:
                        break
                    alle_orders.extend(_batch)
                    if len(_batch) < 100:
                        break

                for order in alle_orders:
                    if str(order.get("id")) == huidige_order_id:
                        continue
                    billing = order.get("billing", {})
                    meta = {m["key"]: m["value"] for m in order.get("meta_data", [])}
                    wc_achternaam = _normaliseer_naam(billing.get("last_name", ""))
                    if not wc_achternaam:
                        continue

                    # Gebruik beste van token_sort en token_set — de laatste werkt
                    # beter voor samengestelde namen (Beemster vs Beemster-Venema)
                    naam_score = max(
                        fuzz.token_sort_ratio(zoek_achternaam, wc_achternaam),
                        fuzz.token_set_ratio(zoek_achternaam, wc_achternaam),
                    )
                    if naam_score < 55:
                        continue

                    wc_geboortedatum = _amerikaans_naar_nederlands(
                        meta.get("billing_birth") or meta.get("_billing_birth") or ""
                    )
                    geboortedatum_klopt = bool(
                        zoek_geboortedatum and wc_geboortedatum and
                        zoek_geboortedatum == wc_geboortedatum
                    )
                    wc_woonplaats = (billing.get("city") or "").lower().strip()
                    woonplaats_klopt = bool(
                        zoek_woonplaats and wc_woonplaats and
                        (zoek_woonplaats in wc_woonplaats or wc_woonplaats in zoek_woonplaats)
                    )

                    if geboortedatum_klopt and naam_score >= 70:
                        score = max(naam_score, 95)
                    elif geboortedatum_klopt and naam_score >= 55:
                        score = max(naam_score, 80)
                    elif woonplaats_klopt and naam_score >= 75:
                        score = max(naam_score, 82)
                    else:
                        score = naam_score

                    if score > beste_score:
                        beste_score = score
                        beste_order = order

    except Exception as e:
        return JSONResponse(content={"fout": str(e), "email_data": email_data})

    if not beste_order or beste_score < 60:
        return JSONResponse(content={
            "gevonden": False,
            "email_data": email_data,
            "bericht": "Geen eerdere order gevonden — vul handmatig in",
        })

    # Bouw kloonvoorstel op
    billing = beste_order.get("billing", {})
    meta = {m["key"]: m["value"] for m in beste_order.get("meta_data", [])}
    items = beste_order.get("line_items", [])
    medicijn = items[0]["name"] if items else ""
    product_id = items[0]["product_id"] if items else None

    # Gebruik productnaam uit catalogus
    productnaam = medicijn
    for pid, naam in FARMAMED_PRODUCTEN:
        if pid == product_id:
            productnaam = naam
            break

    kloon = {
        "order_id": beste_order["id"],
        "match_score": beste_score,
        "patient_naam": f"{billing.get('first_name','')} {billing.get('last_name','')}".strip(),
        "email": billing.get("email", ""),
        "telefoon": billing.get("phone", ""),
        "straat": billing.get("address_1", ""),
        "postcode_plaats": f"{billing.get('postcode','')} {billing.get('city','')}".strip(),
        "geboortedatum": _amerikaans_naar_nederlands(meta.get("billing_birth") or meta.get("_billing_birth") or ""),
        "bsn": meta.get("bsn", ""),
        "medicijn": productnaam,
        "hoeveelheid": "30 gram",
        "product_id": product_id,
        "iter": "1x iter",
        "gebruiksaanwijzing": meta.get("gebruiksaanwijzing", ""),
        "voorschrijver": meta.get("voorschrijver", ""),
        "agb_code": meta.get("agb_code", ""),
        # Extra gegevens van de gevonden order, voor de vergelijkingstabel in de e-mailstroom
        "aantal": int(items[0].get("quantity", 1)) if items else 1,
        "datum": str(beste_order.get("date_created", ""))[:10],
        "totaal": beste_order.get("total", ""),
        "status": beste_order.get("status", ""),
        "recept_datum": meta.get("recept_datum", ""),
    }

    return JSONResponse(content={
        "gevonden": True,
        "kloon": kloon,
        "email_data": email_data,
        "bericht": f"Eerdere order #{beste_order['id']} gevonden (match: {beste_score}%)",
    })


@app.post("/api/kloon-order")
async def kloon_order(request: Request):
    """Maakt een nieuwe WooCommerce order aan op basis van een gekloonde order."""
    data = await request.json()
    data["bron"] = "email"
    # Hergebruik maak-order logica
    return await maak_order(request.__class__(request._scope, request._receive))


# ---------------------------------------------------------------------
# VERSTREKKING + VERZENDING — één vaste plek per ding, in eigen tabellen
# ---------------------------------------------------------------------
# order_verstrekking: "is er voor deze order een verstrekkingsverzoek?"
#   bron: 'smarthub' (geslaagde SmartHUB-verzending) | 'handmatig' (aangevinkt) |
#         'zorgmail' (order gemaakt uit een Zorgmail-bericht: het bericht ÍS de verstrekking;
#                     zorgmail_id verwijst naar zorgmail_berichten.id) |
#         'verzonden' (automatisch: verzending gezien) | 'woocommerce-meta' / 'admin' (oude data)
# order_verzending: "is deze order verzonden?" (SendCloud-zending of ordernotitie met tracking)
_VK_KLAAR = False


def _vk_init():
    global _VK_KLAAR
    if _VK_KLAAR or not _DATABASE_URL:
        return
    conn = _pg_conn(); cur = conn.cursor()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS order_verstrekking (
            wc_order_id TEXT PRIMARY KEY,
            aangemaakt_op TIMESTAMPTZ DEFAULT NOW(),
            bron TEXT
        )""")
        cur.execute("ALTER TABLE order_verstrekking ADD COLUMN IF NOT EXISTS zorgmail_id INTEGER")
        cur.execute("""CREATE TABLE IF NOT EXISTS order_verzending (
            wc_order_id TEXT PRIMARY KEY,
            verzonden_op TIMESTAMPTZ DEFAULT NOW(),
            tracking_url TEXT,
            bron TEXT
        )""")
        conn.commit()
        _VK_KLAAR = True
    finally:
        cur.close(); conn.close()


def _vk_haal(order_ids: list) -> dict:
    """{order_id(str): {"op", "bron", "zorgmail_id"}} voor orders met verstrekking."""
    uit = {}
    ids = [str(i) for i in order_ids]
    if not ids or not _DATABASE_URL:
        return uit
    try:
        _vk_init()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("SELECT wc_order_id, aangemaakt_op, bron, zorgmail_id FROM order_verstrekking WHERE wc_order_id = ANY(%s)", (ids,))
            for oid, op, bron, zid in cur.fetchall():
                uit[str(oid)] = {"op": str(op)[:16] if op else "", "bron": bron or "", "zorgmail_id": zid}
            cur.execute("SELECT wc_order_id::text, smarthub_verstuurd_op FROM orders WHERE smarthub_verstuurd = 1 AND wc_order_id::text = ANY(%s)", (ids,))
            for oid, op in cur.fetchall():
                uit.setdefault(str(oid), {"op": str(op)[:16] if op else "", "bron": "smarthub", "zorgmail_id": None})
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[verstrekking] lezen mislukt: {e}")
    return uit


def _vk_zet(order_id, bron: str = "handmatig", zorgmail_id=None) -> bool:
    if not _DATABASE_URL:
        return False
    try:
        _vk_init()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("""INSERT INTO order_verstrekking (wc_order_id, bron, zorgmail_id) VALUES (%s, %s, %s)
                           ON CONFLICT (wc_order_id) DO UPDATE
                           SET zorgmail_id = COALESCE(order_verstrekking.zorgmail_id, EXCLUDED.zorgmail_id)""",
                        (str(order_id), bron, zorgmail_id))
            conn.commit()
            _TELLERS_CACHE["t"] = 0.0
            return True
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[verstrekking] zetten mislukt voor {order_id}: {e}")
        return False


def _vk_wis(order_id) -> bool:
    if not _DATABASE_URL:
        return False
    try:
        _vk_init()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("DELETE FROM order_verstrekking WHERE wc_order_id = %s", (str(order_id),))
            # Een SmartHUB-verzending telt ook mee; bij 'ongedaan maken' die vlag ook terugzetten
            cur.execute("UPDATE orders SET smarthub_verstuurd = 0 WHERE wc_order_id::text = %s", (str(order_id),))
            conn.commit()
            _TELLERS_CACHE["t"] = 0.0
            return True
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[verstrekking] wissen mislukt voor {order_id}: {e}")
        return False


def _vz_haal(order_ids: list) -> dict:
    """{order_id(str): {"op", "tracking_url"}} voor orders die als verzonden zijn vastgelegd."""
    uit = {}
    ids = [str(i) for i in order_ids]
    if not ids or not _DATABASE_URL:
        return uit
    try:
        _vk_init()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("SELECT wc_order_id, verzonden_op, tracking_url FROM order_verzending WHERE wc_order_id = ANY(%s)", (ids,))
            for oid, op, url in cur.fetchall():
                uit[str(oid)] = {"op": str(op)[:16] if op else "", "tracking_url": url or ""}
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[verzending] lezen mislukt: {e}")
    return uit


def _vz_zet(order_id, tracking_url: str = "", bron: str = "") -> bool:
    if not _DATABASE_URL:
        return False
    try:
        _vk_init()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("""INSERT INTO order_verzending (wc_order_id, tracking_url, bron) VALUES (%s, %s, %s)
                           ON CONFLICT (wc_order_id) DO UPDATE
                           SET tracking_url = CASE WHEN COALESCE(order_verzending.tracking_url,'') = '' THEN EXCLUDED.tracking_url ELSE order_verzending.tracking_url END""",
                        (str(order_id), tracking_url or "", bron))
            conn.commit()
            return True
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[verzending] zetten mislukt voor {order_id}: {e}")
        return False


def _wc_variatie_waarde(item: dict, naam: str) -> str:
    """Leest een variatie-eigenschap (bijv. 'Dosering', 'Verpakking') uit de meta_data van een WooCommerce-orderregel."""
    for m in item.get("meta_data", []) or []:
        sleutel = str(m.get("display_key") or m.get("key") or "").strip().lower().replace("pa_", "")
        if sleutel == naam.lower():
            waarde = m.get("display_value") if m.get("display_value") not in (None, "") else m.get("value")
            return str(waarde or "").strip()
    return ""


@app.get("/api/orders")
async def haal_orders_op(toon_alle: bool = False):
    """Haalt openstaande WooCommerce orders op (pending + processing)."""
    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    if not all([wc_url, wc_key, wc_secret]):
        return JSONResponse(content={"fout": "WooCommerce niet geconfigureerd"})

    try:
        orders_raw = []
        statussen = ["pending", "processing"] if toon_alle else ["processing"]
        for status in statussen:
            pagina = 1
            while True:
                response = http_requests.get(
                    f"{wc_url}/wp-json/wc/v3/orders",
                    headers=_wc_auth(wc_key, wc_secret),
                    params={"status": status, "per_page": 100, "orderby": "date", "order": "desc", "page": pagina},
                    timeout=20,
                )
                if response.status_code != 200:
                    print(f"[ORDERS] {status} HTTP {response.status_code}: {response.text[:200]}")
                    break
                batch = response.json()
                if not batch:
                    break
                orders_raw.extend(batch)
                if len(batch) < 100:
                    break
                pagina += 1

        orders = []
        vk = _vk_haal([o["id"] for o in orders_raw])
        for o in orders_raw:
            billing = o.get("billing", {})
            meta = {m["key"]: m["value"] for m in o.get("meta_data", [])}
            items = o.get("line_items", [])
            medicijn = items[0]["name"] if items else "Onbekend"
            naam = f"{billing.get('first_name','')} {billing.get('last_name','')}".strip()
            geboortedatum = meta.get("billing_birth") or meta.get("_billing_birth", "")
            recept_url = o.get("recept_url") or meta.get("recept_url", "")
            created_via = o.get("created_via", "")
            v = vk.get(str(o["id"]))
            # Oude WooCommerce-meta overnemen in de eigen tabel (eenmalig per order)
            if not v and meta.get("_farmamed_verstrekking", "") == "1":
                _vk_zet(o["id"], "woocommerce-meta")
                v = {"op": "", "bron": "woocommerce-meta", "zorgmail_id": None}
            heeft_verstrekking = bool(v)
            # Admin-orders altijd als verstrekt markeren
            if created_via == "admin" and not v:
                heeft_verstrekking = True
                v = {"op": "", "bron": "admin", "zorgmail_id": None}

            # Filter admin-orders tenzij toon_alle
            if created_via == "admin" and not toon_alle:
                continue

            # Orders die wij zelf via de applicatie hebben aangemaakt (Balie, E-mail, Zorgmail, klonen) horen
            # niet in de Orders-stroom: daar hebben we de verstrekking al zelf geregeld. Alleen zolang ze nog
            # niet betaald zijn (pending) tonen we ze op verzoek; zodra de klant betaalt (processing) blijven
            # ze weg, anders duiken ze daarna verwarrend opnieuw in de lijst op.
            if meta.get("_created_via_farmamed") and o.get("status") != "pending":
                continue

            orders.append({
                "id": o["id"],
                "status": o.get("status", ""),
                "datum": o.get("date_created", "")[:10],
                "klant_naam": naam,
                "email": billing.get("email", ""),
                "telefoon": billing.get("phone", ""),
                "adres": billing.get("address_1", ""),
                "postcode": billing.get("postcode", ""),
                "plaats": billing.get("city", ""),
                "bsn": meta.get("billing_bsn") or meta.get("_billing_bsn") or meta.get("bsn") or "",
                "geboortedatum": _amerikaans_naar_nederlands(geboortedatum),
                "medicijn": medicijn,
                "dosering": _wc_variatie_waarde(items[0] if items else {}, "dosering"),
                "verpakking": _wc_variatie_waarde(items[0] if items else {}, "verpakking"),
                "datum_tijd": o.get("date_created", ""),
                "hoeveelheid": float(items[0].get("quantity", 1)) * 30 if items else 30,
                "aantal": int(items[0].get("quantity", 1)) if items else 1,
                "totaal": o.get("total", "0"),
                "heeft_recept": bool(recept_url),
                "recept_url": recept_url,
                "heeft_verstrekking": heeft_verstrekking,
                "verstrekking_bron": (v or {}).get("bron", ""),
                "verstrekking_op": (v or {}).get("op", ""),
            })

        orders.sort(key=lambda o: o["id"], reverse=True)
        return JSONResponse(content={"orders": orders})

    except Exception as e:
        return JSONResponse(content={"fout": str(e)})


@app.post("/api/recept-preview-url")
async def recept_preview_url(request: Request):
    """Haalt recept op via URL en converteert naar afbeelding voor weergave."""
    body = await request.json()
    url = body.get("url", "")

    if not url:
        return JSONResponse(content={"fout": "Geen URL opgegeven"})

    try:
        response = http_requests.get(url, timeout=20, headers={"User-Agent": "curl/7.68.0"})
        response.raise_for_status()
        inhoud = response.content

        if url.lower().endswith(".pdf") or response.headers.get("content-type", "").startswith("application/pdf"):
            import fitz
            doc = fitz.open(stream=inhoud, filetype="pdf")
            pagina = doc[0]
            mat = fitz.Matrix(1.5, 1.5)
            pix = pagina.get_pixmap(matrix=mat, alpha=False)
            img_bytes = pix.tobytes("jpeg")
            b64 = base64.standard_b64encode(img_bytes).decode()
            return JSONResponse(content={"preview": f"data:image/jpeg;base64,{b64}"})
        else:
            b64 = base64.standard_b64encode(inhoud).decode()
            ct = response.headers.get("content-type", "image/jpeg").split(";")[0]
            return JSONResponse(content={"preview": f"data:{ct};base64,{b64}"})

    except Exception as e:
        return JSONResponse(content={"fout": str(e)})


@app.post("/api/analyseer-order")
async def analyseer_order(request: Request):
    """Analyseert recept van een WooCommerce order en vergelijkt met besteldata."""
    body = await request.json()
    order_id = body.get("order_id")
    recept_url = body.get("recept_url", "")

    if not recept_url:
        return JSONResponse(content={"fout": "Geen recept-URL"})

    # Download recept
    try:
        resp = http_requests.get(recept_url, timeout=20, headers={"User-Agent": "curl/7.68.0"})
        resp.raise_for_status()
        recept_bytes = resp.content
    except Exception as e:
        return JSONResponse(content={"fout": f"Kon recept niet downloaden: {str(e)}"})

    # Bestandstype aan de werkelijke bytes herkennen (niet aan de URL-
    # extensie) — een telefoon-screenshot heeft zelden een .pdf-extensie én
    # is zelden JPEG, meestal PNG. Het verkeerde media_type opgeven laat
    # Claude's API het verzoek afwijzen met een 400 Bad Request.
    media_type = _detecteer_bestandstype(recept_bytes)
    if media_type == "application/octet-stream":
        return JSONResponse(content={"fout": "Onherkenbaar bestandstype (geen PDF, JPEG, PNG of GIF) — kan dit recept niet uitlezen."})

    b64 = base64.standard_b64encode(recept_bytes).decode()
    document_blok = {
        "type": "document" if media_type == "application/pdf" else "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": b64
        }
    }

    prompt = _recept_ocr_prompt()

    try:
        api_resp = http_requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 4000,
                "messages": [{"role": "user", "content": [document_blok, {"type": "text", "text": prompt}]}],
            },
            timeout=60,
        )
        _anthropic_check(api_resp)
        tekst = _anthropic_tekst(api_resp).strip().replace("```json","").replace("```","").strip()
        recept_data = _verwerk_recept_data(json.loads(tekst))
    except Exception as e:
        return JSONResponse(content={"fout": f"OCR mislukt: {str(e)}"})

    # Haal WooCommerce order op voor vergelijking
    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")
    wc_order = {}

    try:
        wc_resp = http_requests.get(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}",
            headers=_wc_auth(wc_key, wc_secret),
            timeout=15,
        )
        wc_order = wc_resp.json()
    except Exception:
        pass

    # Vergelijking
    vergelijking = _vergelijk_order_recept(wc_order, recept_data)

    return JSONResponse(content={"recept": recept_data, "vergelijking": vergelijking})


async def _verrijk_met_woocommerce(recept: dict, wc_url: str, wc_key: str, wc_secret: str) -> dict:
    """
    Zoekt eerdere WooCommerce orders van dezelfde patiënt en vult
    ontbrekende velden aan vanuit die orders.
    Geeft verrijkt recept-dict terug met bronvermelding per veld.
    """
    if not all([wc_url, wc_key, wc_secret]):
        return recept

    verrijkt = dict(recept)
    verrijkt["_verrijking"] = {}  # bijhoudt welke velden verrijkt zijn

    # Zoekterm: achternaam van patiënt
    naam = recept.get("patient_naam") or ""
    achternaam = naam.split()[-1] if naam.split() else ""
    if not achternaam or len(achternaam) < 3:
        return verrijkt

    try:
        # Zoek orders op naam
        resp = http_requests.get(
            f"{wc_url}/wp-json/wc/v3/orders",
            headers=_wc_auth(wc_key, wc_secret),
            params={"search": achternaam, "per_page": 10, "orderby": "date", "order": "desc"},
            timeout=10,
        )
        resp.raise_for_status()
        orders = resp.json()

        if not orders or not isinstance(orders, list):
            return verrijkt

        # Zoek beste match op geboortedatum of naam
        from rapidfuzz import fuzz
        beste_order = None
        beste_score = 0
        # Was 'body.get(...)' — 'body' bestond niet in deze functie (alleen
        # 'recept' is een parameter), dus dit gooide hier ALTIJD een
        # NameError, die stilzwijgend werd opgevangen door de except hieronder
        # (verrijkt["_verrijking_fout"]). Daardoor deed deze hele verrijking
        # vanuit eerdere WooCommerce-orders (e-mail/telefoon/BSN/adres
        # aanvullen) het in de praktijk nooit, zonder dat dat ooit zichtbaar
        # werd. 'recept' is de juiste dict om uit te lezen.
        huidige_order_id = str(recept.get("huidige_order_id", ""))

        for order in orders:
            # Sla huidige order zelf over
            if str(order.get("id")) == huidige_order_id:
                continue
            billing = order.get("billing", {})
            meta = {m["key"]: m["value"] for m in order.get("meta_data", [])}

            # Naam vergelijken
            wc_naam = f"{billing.get('first_name','')} {billing.get('last_name','')}".strip()
            naam_score = fuzz.token_sort_ratio(
                _normaliseer_naam(naam),
                _normaliseer_naam(wc_naam)
            )

            # Geboortedatum vergelijken (extra zekerheid)
            geb_score = 0
            recept_geb = recept.get("geboortedatum") or ""
            wc_geb = _amerikaans_naar_nederlands(meta.get("billing_birth") or meta.get("_billing_birth") or "")
            if recept_geb and wc_geb and recept_geb == wc_geb:
                geb_score = 50  # bonus bij exacte match

            totaal = naam_score + geb_score
            if totaal > beste_score and naam_score >= 70:
                beste_score = totaal
                beste_order = order

        if not beste_order:
            return verrijkt

        # Verrijk ontbrekende velden
        billing = beste_order.get("billing", {})
        meta = {m["key"]: m["value"] for m in beste_order.get("meta_data", [])}
        order_id = beste_order.get("id")
        bron = f"WooCommerce order #{order_id}"

        def vul_aan(veld_recept, waarde, label):
            if not recept.get(veld_recept) and waarde:
                verrijkt[veld_recept] = waarde
                verrijkt["_verrijking"][label] = f"{waarde} (uit {bron})"

        vul_aan("email",    billing.get("email"), "E-mail")
        vul_aan("telefoon", billing.get("phone"), "Telefoon")
        vul_aan("bsn",      meta.get("bsn"), "BSN")
        vul_aan("geboortedatum",
                _amerikaans_naar_nederlands(meta.get("billing_birth") or meta.get("_billing_birth") or ""),
                "Geboortedatum")

        # Adres
        adres1 = billing.get("address_1", "")
        postcode = billing.get("postcode", "")
        stad = billing.get("city", "")
        if adres1:
            vul_aan("straat", adres1, "Straat")
        if postcode and stad:
            vul_aan("postcode_plaats", f"{postcode} {stad}", "Postcode & plaats")

        verrijkt["_match_score"] = beste_score
        verrijkt["_match_order"] = order_id

    except Exception as e:
        verrijkt["_verrijking_fout"] = str(e)

    return verrijkt


def _normaliseer_hoeveelheid(tekst: str) -> str:
    """
    Normaliseert hoeveelheden voor betere vergelijking.
    - g, G, gram, grammen → gram
    - mg, milligram → milligram
    - 1 stuk, 1 tube, 1x 30g → 30 gram
    - 2 stuks, 2 tubes → 60 gram
    - Verwijdert spaties tussen getal en eenheid
    """
    import re

    tekst = tekst.lower().strip()

    # Tubes/stuks omzetten naar gram (1 tube = 30 gram)
    tube_match = re.search(r'(\d+)\s*(?:tube[s]?|stuk[s]?|stuks?|x)', tekst)
    gram_match = re.search(r'(\d+)\s*(?:g|gram)', tekst)

    if tube_match and gram_match:
        # "3 tubes van 30 gram" → "90 gram"
        aantal = int(tube_match.group(1))
        gram = int(gram_match.group(1))
        return f"{aantal * gram} gram"
    elif tube_match and not gram_match:
        # "2 tubes" → "60 gram" (1 tube = 30 gram)
        aantal = int(tube_match.group(1))
        return f"{aantal * 30} gram"
    elif re.search(r'^\d+\s*(?:stuk[s]?|tube[s]?)$', tekst):
        aantal = int(re.search(r'(\d+)', tekst).group(1))
        return f"{aantal * 30} gram"

    # Normaliseer eenheden
    tekst = re.sub(r'(\d+)\s*(?:gram|grammen|gr|g)', r' gram', tekst)
    tekst = re.sub(r'(\d+)\s*(?:milligram|mg)', r' milligram', tekst)

    # Verwijder extra spaties
    tekst = re.sub(r'\s+', ' ', tekst).strip()

    return tekst


def _splits_voornaam_achternaam(volledige_naam: str) -> tuple[str, str]:
    """
    Splitst een volledige naam in voornaam/achternaam volgens de gangbare
    Nederlandse conventie: het LAATSTE woord (met eventuele aaneengesloten
    tussenvoegsels ervoor, zoals 'van der') is de achternaam, de rest is
    voornaam/tussennamen.

    Voorkomt dat bijv. 'Hermana Eliza Theodora Woensel' verkeerd wordt
    opgesplitst in voornaam='Hermana', achternaam='Eliza Theodora Woensel'
    (zoals de oude '.split(" ", 1)'-aanpak deed) — wat de patiëntherkenning
    bij een volgend recept ernstig verzwakt, omdat de opgeslagen achternaam
    dan drie extra woorden bevat die niets met de werkelijke achternaam te maken hebben.

    Herkent ook de 'Achternaam-eerst'-notatie met een komma (bijv.
    'H. Woensel, Hermana Eliza Theodora' — gangbaar op recepten/in het AIS):
    het deel VÓÓR de komma wordt dan als achternaam behandeld, de rest als voornaam.
    """
    naam = (volledige_naam or "").strip()
    if not naam:
        return "", ""

    if "," in naam:
        voor_komma, _, na_komma = naam.partition(",")
        achternaam = voor_komma.strip()
        voornaam = na_komma.strip()
        # Losse voorletters (bijv. 'H.') vóór de komma horen niet bij de
        # achternaam zelf — die horen bij de voornaam, als die daar nog niet staat.
        achternaam_woorden = achternaam.split()
        voorletter_woorden = [w for w in achternaam_woorden if len(w.rstrip('.')) <= 2]
        if voorletter_woorden and len(voorletter_woorden) < len(achternaam_woorden):
            achternaam = " ".join(w for w in achternaam_woorden if w not in voorletter_woorden)
            if not voornaam:
                voornaam = " ".join(voorletter_woorden)
        return voornaam, achternaam

    woorden = naam.split()
    if len(woorden) == 1:
        return woorden[0], ""
    _tussenvoegsels = {"van", "de", "den", "der", "het", "'t", "ten", "ter", "in", "op", "aan", "onder", "over", "bij"}
    achternaam_start = len(woorden) - 1
    while achternaam_start > 0 and woorden[achternaam_start - 1].lower() in _tussenvoegsels:
        achternaam_start -= 1
    voornaam = " ".join(woorden[:achternaam_start])
    achternaam = " ".join(woorden[achternaam_start:])
    return voornaam, achternaam


def _normaliseer_naam(naam: str) -> str:
    """
    Normaliseert patiëntnamen voor betere vergelijking.
    - Verwijdert tussenvoegsels (van, de, den, der, het, 't)
    - Verwijdert voorletters (J. of J.M.)
    - Verwijdert koppeltekens tussen dubbele namen
    - Zet om naar lowercase
    - Verwijdert mevrouw/dhr/de heer titels
    """
    import re

    naam = naam.lower().strip()

    # Verwijder titels
    naam = re.sub(r'\b(mw\.?|dhr\.?|de heer|mevrouw|drs\.?|dr\.?|mr\.?)\s*', '', naam)

    # Afgekorte tussenvoegsels zoals "v.d" of "v/d" (= "van de") vóór de
    # voorletters-regex omzetten, anders wordt alleen de "v." herkend en
    # blijft er een losse "d" achter.
    naam = re.sub(r"\bv[./]d\b\.?", 'van de', naam)
    naam = re.sub(r"\bv[./]d[./]", 'van der ', naam)

    # Verwijder voorletters (bijv. "J." of "J.M.")
    naam = re.sub(r'\b[a-z]\.(?:[a-z]\.)*\s*', '', naam)

    # Vervang koppeltekens door spatie (meisjesnaam koppeling)
    naam = naam.replace('-', ' ')

    # Verwijder tussenvoegsels
    tussenvoegsels = r'\b(van|de|den|der|het|ten|ter|\'t|d\'|von|van der|van den|van de)\b'
    naam = re.sub(tussenvoegsels, '', naam)

    # Verwijder extra spaties
    naam = re.sub(r'\s+', ' ', naam).strip()

    return naam



async def _identificeer_patient(email="", naam="", telefoon="", bsn="", geboortedatum="", woonplaats=""):
    from rapidfuzz import fuzz
    _eigen = ["farmamed.nl", "apotheekwoerden.nl"]

    # Filter eigen handtekening (apotheek-medewerker) eruit vóórdat er iets mee gezocht wordt
    naam, email, telefoon = _filter_eigen_identiteit(naam, email, telefoon)

    email = (email or "").lower().strip()
    if any(email.endswith("@"+d) for d in _eigen): email = ""
    naam = (naam or "").strip()
    bsn = (bsn or "").strip()
    geboortedatum = (geboortedatum or "").strip()
    woonplaats = (woonplaats or "").strip()
    patient = None; match_methode = "nieuw"; match_score = 0; wc_orders = []
    _debug = {"email_input": email, "naam_input": naam, "bsn_input": bsn}
    wc_url = os.getenv("WC_URL",""); wc_key = os.getenv("WC_KEY",""); wc_secret = os.getenv("WC_SECRET","")

    if _DATABASE_URL:
        try:
            conn = _pg_conn(); cur = conn.cursor()
            if bsn and len(bsn)==9:
                cur.execute("SELECT id,email,voornaam,achternaam,geboortedatum,bsn,telefoon,adres,postcode,plaats,wc_customer_id FROM patienten WHERE bsn=%s",(bsn,))
                row=cur.fetchone()
                if row: cols=[d[0] for d in cur.description]; patient=dict(zip(cols,row)); match_methode="bsn"; match_score=100
            if not patient and email:
                cur.execute("SELECT id,email,voornaam,achternaam,geboortedatum,bsn,telefoon,adres,postcode,plaats,wc_customer_id FROM patienten WHERE LOWER(TRIM(email))=%s",(email,))
                row=cur.fetchone()
                if row: cols=[d[0] for d in cur.description]; patient=dict(zip(cols,row)); match_methode="email"; match_score=100
            if not patient and naam:
                zoek_ach=_normaliseer_naam(naam.split()[-1] if naam.split() else naam)
                fragment = zoek_ach[:4] if len(zoek_ach) >= 4 else zoek_ach
                cur.execute(
                    "SELECT id,email,voornaam,achternaam,geboortedatum,bsn,telefoon,adres,postcode,plaats,wc_customer_id "
                    "FROM patienten WHERE LENGTH(COALESCE(achternaam,''))>=3 AND achternaam ILIKE %s "
                    "ORDER BY achternaam, voornaam LIMIT 500",
                    (f"%{fragment}%",)
                )
                cols=[d[0] for d in cur.description]; rijen=[dict(zip(cols,r)) for r in cur.fetchall()]
                beste_score=0; beste_rij=None
                for rij in rijen:
                    wc_ach=_normaliseer_naam(rij.get("achternaam",""))
                    ns=max(fuzz.token_sort_ratio(zoek_ach,wc_ach),fuzz.token_set_ratio(zoek_ach,wc_ach))
                    if zoek_ach and zoek_ach in wc_ach: ns=max(ns,90)
                    if geboortedatum and rij.get("geboortedatum")==geboortedatum and ns>=60: ns=max(ns,95)
                    elif woonplaats and rij.get("plaats","").lower()==woonplaats.lower() and ns>=70: ns=max(ns,85)
                    if ns>beste_score: beste_score=ns; beste_rij=rij
                if beste_rij and beste_score>=75: patient=beste_rij; match_methode="naam"; match_score=beste_score
            cur.close(); conn.close()
        except Exception as e: print(f"[Identificeer] DB fout: {e}")

    if not patient and (email or naam):
        try:
            zoek_term = email or (max(naam.split(), key=len) if naam.split() else naam)
            resp=http_requests.get(f"{wc_url}/wp-json/wc/v3/orders",headers=_wc_auth(wc_key,wc_secret),params={"search":zoek_term,"per_page":20,"orderby":"date","order":"desc"},timeout=10)
            resp.raise_for_status()
            for o in (resp.json() if isinstance(resp.json(),list) else []):
                    billing=o.get("billing",{}); wc_email=billing.get("email","").lower()
                    meta={m["key"]:m["value"] for m in o.get("meta_data",[])}
                    if email and wc_email==email: match_methode="email_wc"; match_score=100
                    elif naam:
                        wc_naam=f"{billing.get('first_name','')} {billing.get('last_name','')}".strip()
                        score=fuzz.token_sort_ratio(_normaliseer_naam(naam),_normaliseer_naam(wc_naam))
                        if score<65: continue
                        match_methode="naam_wc"; match_score=score
                    else: continue
                    patient={"id":None,"email":wc_email,"voornaam":billing.get("first_name",""),"achternaam":billing.get("last_name",""),"geboortedatum":meta.get("billing_birth") or meta.get("_billing_birth") or "","bsn":meta.get("billing_bsn") or meta.get("_billing_bsn") or meta.get("bsn") or "","telefoon":billing.get("phone",""),"adres":billing.get("address_1",""),"postcode":billing.get("postcode",""),"plaats":billing.get("city",""),"wc_customer_id":str(o.get("customer_id",""))}
                    if _DATABASE_URL and wc_email:
                        try:
                            conn_db=_pg_conn(); cur_db=conn_db.cursor()
                            cur_db.execute("SELECT id,bsn,geboortedatum,telefoon,adres,postcode,plaats FROM patienten WHERE LOWER(TRIM(email))=%s",(wc_email,))
                            db_row=cur_db.fetchone()
                            if db_row:
                                db_cols=[d[0] for d in cur_db.description]; db_data=dict(zip(db_cols,db_row))
                                patient["id"]=db_data["id"]
                                for v in ["bsn","geboortedatum","telefoon","adres","postcode","plaats"]:
                                    if db_data.get(v): patient[v]=db_data[v]
                            cur_db.close(); conn_db.close()
                        except Exception as e: print(f"[Identificeer] DB verrijking fout: {e}")
                    break
        except Exception as e:
            import traceback; print(f"[Identificeer] WC fout: {e}\n{traceback.format_exc()}")

    if patient and patient.get("email"):
        _debug["order_zoek_email"] = patient["email"]
        _debug["patient_id"] = patient.get("id")
        _debug["wc_customer_id"] = patient.get("wc_customer_id")
        try:
            pid = patient.get("id")
            db_orders = {}
            if pid and _DATABASE_URL:
                try:
                    conn_o = _pg_conn(); cur_o = conn_o.cursor()
                    cur_o.execute("""
                        SELECT o.wc_order_id, o.smarthub_verstuurd, o.smarthub_verstuurd_op,
                               o.recept_datum, o.recept_geldig_tot, o.recept_opgeslagen_naam,
                               m.naam_smarthub as medicijn_db,
                               v.naam as voorschrijver, v.agb_code
                        FROM orders o
                        LEFT JOIN medicijnen m ON m.id = o.medicijn_id
                        LEFT JOIN voorschrijvers v ON v.id = o.voorschrijver_id
                        WHERE o.patient_id = %s
                    """, (pid,))
                    cols_o = [d[0] for d in cur_o.description]
                    for r in cur_o.fetchall():
                        d = dict(zip(cols_o, r))
                        db_orders[str(d["wc_order_id"])] = d
                    cur_o.close(); conn_o.close()
                    _debug["lokale_orders_gevonden"] = len(db_orders)
                except Exception as e:
                    print(f"[Identificeer] DB orders fout: {e}")
                    _debug["lokale_orders_fout"] = str(e)

            def _voeg_orders_toe(resultaten, label):
                _debug[f"wc_resultaten_{label}"] = len(resultaten)
                _debug[f"wc_emails_{label}"] = [ (o.get("billing",{}).get("email","") or "") for o in resultaten[:5] ]
                gezien_ids = {o["id"] for o in wc_orders}
                toegevoegd = 0
                for o in resultaten:
                    if o["id"] in gezien_ids:
                        continue
                    billing = o.get("billing", {})
                    if billing.get("email", "").lower() != patient["email"].lower():
                        continue
                    meta = {m["key"]: m["value"] for m in o.get("meta_data", [])}
                    items = o.get("line_items", [])
                    wc_id = str(o["id"])
                    db = db_orders.get(wc_id, {})
                    wc_orders.append({
                        "id": o["id"],
                        "datum": o.get("date_created", "")[:10],
                        "status": o.get("status", ""),
                        "medicijn": items[0]["name"] if items else (db.get("medicijn_db") or ""),
                        "totaal": o.get("total", ""),
                        "voorschrijver": db.get("voorschrijver") or meta.get("voorschrijver", ""),
                        "agb_code": db.get("agb_code") or meta.get("agb_code", ""),
                        "bsn": meta.get("billing_bsn") or meta.get("bsn") or "",
                    })
                    gezien_ids.add(o["id"])
                    toegevoegd += 1
                _debug[f"wc_toegevoegd_{label}"] = toegevoegd

            resp = http_requests.get(
                f"{wc_url}/wp-json/wc/v3/orders", headers=_wc_auth(wc_key, wc_secret),
                params={"search": patient["email"], "per_page": 20, "orderby": "date", "order": "desc"},
                timeout=10,
            )
            _debug["wc_search_status"] = resp.status_code
            resp.raise_for_status()
            _voeg_orders_toe(resp.json() if isinstance(resp.json(), list) else [], "search")

            # Fallback: zoeken via wc_customer_id (exacte match) als search-op-email niets
            # opleverde. Tekst-search op WooCommerce-orders is minder betrouwbaar dan
            # filteren op klant-ID.
            if not wc_orders and patient.get("wc_customer_id"):
                try:
                    resp2 = http_requests.get(
                        f"{wc_url}/wp-json/wc/v3/orders", headers=_wc_auth(wc_key, wc_secret),
                        params={"customer": patient["wc_customer_id"], "per_page": 20, "orderby": "date", "order": "desc"},
                        timeout=10,
                    )
                    _debug["wc_customer_status"] = resp2.status_code
                    resp2.raise_for_status()
                    _voeg_orders_toe(resp2.json() if isinstance(resp2.json(), list) else [], "customer")
                except Exception as e:
                    import traceback; print(f"[Identificeer] WC orders (customer_id) fout: {e}\n{traceback.format_exc()}")
                    _debug["wc_customer_fout"] = str(e)
        except Exception as e:
            import traceback; print(f"[Identificeer] WC orders fout: {e}\n{traceback.format_exc()}")
            _debug["wc_search_fout"] = str(e)

    verplichte=["voornaam","achternaam","email","geboortedatum","bsn","adres","postcode","plaats"]
    ontbrekende=[v for v in verplichte if not (patient or {}).get(v)] if patient else verplichte
    laatste_voors={}
    for o in wc_orders:
        if o.get("voorschrijver"): laatste_voors={"naam":o["voorschrijver"],"agb_code":o.get("agb_code","")}; break
    return {"gevonden":bool(patient),"patient":patient or {},"wc_orders":wc_orders,"ontbrekende_velden":ontbrekende,"match_methode":match_methode,"match_score":match_score,"suggestie":"kloon" if patient and wc_orders else "nieuw","laatste_voorschrijver":laatste_voors,"_debug":_debug}


@app.post("/api/identificeer-patient")
async def identificeer_patient_endpoint(request: Request):
    data = await request.json()
    resultaat = await _identificeer_patient(email=data.get("email",""),naam=data.get("naam",""),telefoon=data.get("telefoon",""),bsn=data.get("bsn",""),geboortedatum=data.get("geboortedatum",""),woonplaats=data.get("woonplaats",""))
    return JSONResponse(content=resultaat)


_MAAND_NAMEN = {
    "januari": 1, "februari": 2, "maart": 3, "april": 4, "mei": 5, "juni": 6,
    "juli": 7, "augustus": 8, "september": 9, "oktober": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mrt": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "okt": 10, "nov": 11, "dec": 12,
}

def _normaliseer_geboortedatum(ruw: str) -> str | None:
    """
    Zet een geboortedatum in willekeurig herkenbaar formaat om naar een
    kanonieke 'DD-MM-YYYY'-string, zodat verschillende schrijfwijzen
    (04091937 / 4 september 1937 / 04-09-1937 / 4-9-1937 / 04/09/1937 /
    1937-09-04) onderling vergelijkbaar worden. Geeft None terug als het
    niet te interpreteren is.
    """
    import re as _re
    if not ruw:
        return None
    tekst = ruw.strip().lower()

    def _geldig(d, m_, j):
        return 1 <= d <= 31 and 1 <= m_ <= 12 and 1900 <= j <= 2099

    # "4 september 1937" / "4 sept 1937"
    m = _re.match(r"^(\d{1,2})\s+([a-zé]+)\s+(\d{4})$", tekst)
    if m:
        dag, maand_naam, jaar = m.groups()
        maand = _MAAND_NAMEN.get(maand_naam)
        if maand:
            try:
                d, j = int(dag), int(jaar)
                if _geldig(d, maand, j):
                    return f"{d:02d}-{maand:02d}-{j:04d}"
            except ValueError:
                pass
        return None

    # "4-9-1937" / "04-09-1937" / "4/9/1937" / "04.09.1937" (DD-MM-YYYY, flexibele scheiding en voorloopnullen)
    m = _re.match(r"^(\d{1,2})[\-/.](\d{1,2})[\-/.](\d{4})$", tekst)
    if m:
        dag, maand, jaar = m.groups()
        try:
            d, m_, j = int(dag), int(maand), int(jaar)
            if _geldig(d, m_, j):
                return f"{d:02d}-{m_:02d}-{j:04d}"
        except ValueError:
            pass
        return None

    # "1937-09-04" (ISO-achtig YYYY-MM-DD)
    m = _re.match(r"^(\d{4})[\-/.](\d{1,2})[\-/.](\d{1,2})$", tekst)
    if m:
        jaar, maand, dag = m.groups()
        try:
            d, m_, j = int(dag), int(maand), int(jaar)
            if _geldig(d, m_, j):
                return f"{d:02d}-{m_:02d}-{j:04d}"
        except ValueError:
            pass
        return None

    # Puur cijfers zonder scheidingstekens: "04091937" (DDMMYYYY, met YYYYMMDD als fallback)
    cijfers = _re.sub(r"[^0-9]", "", tekst)
    if len(cijfers) == 8:
        dag, maand, jaar = cijfers[0:2], cijfers[2:4], cijfers[4:8]
        try:
            d, m_, j = int(dag), int(maand), int(jaar)
            if _geldig(d, m_, j):
                return f"{d:02d}-{m_:02d}-{j:04d}"
        except ValueError:
            pass
        jaar2, maand2, dag2 = cijfers[0:4], cijfers[4:6], cijfers[6:8]
        try:
            d, m_, j = int(dag2), int(maand2), int(jaar2)
            if _geldig(d, m_, j):
                return f"{d:02d}-{m_:02d}-{j:04d}"
        except ValueError:
            pass
    return None

def _normaliseer_telefoon(ruw: str) -> str:
    """
    Normaliseert een telefoonnummer naar alleen cijfers, met +31/0031
    omgezet naar een leidende 0 (Nederlandse notatie), zodat '06 12345678',
    '0612345678' en '+31612345678' allemaal hetzelfde normaliseren.
    """
    import re as _re
    if not ruw:
        return ""
    cijfers = _re.sub(r"[^0-9]", "", ruw)
    if cijfers.startswith("0031"):
        cijfers = "0" + cijfers[4:]
    elif cijfers.startswith("31") and len(cijfers) in (10, 11):
        cijfers = "0" + cijfers[2:]
    return cijfers


# Eigen (apotheek-medewerker) handtekeninginfo — deze mag NOOIT als patiëntgegeven
# worden gebruikt bij het zoeken naar patiënten, ook al staat het letterlijk in de
# e-mail (bijv. onderaan een handtekening bij mails naar recept@farmamed.nl).
# Configureerbaar via env vars (komma-gescheiden voor meerdere medewerkers), met
# de bekende waarden als standaard zodat het meteen werkt.
_EIGEN_NAMEN = [n.strip() for n in os.getenv("EIGEN_SIGNATURE_NAMEN", "Gijs de Rooij").split(",") if n.strip()]
_EIGEN_EMAILS = [e.strip().lower() for e in os.getenv("EIGEN_SIGNATURE_EMAILS", "gijs@gijsderooij.com").split(",") if e.strip()]
_EIGEN_TELEFOONS = [_normaliseer_telefoon(t) for t in os.getenv("EIGEN_SIGNATURE_TELEFOONS", "0622791979").split(",") if t.strip()]

def _filter_eigen_identiteit(naam="", email="", telefoon=""):
    """
    Verwijdert de eigen (apotheek-)handtekening uit geëxtraheerde 'patiënt'-gegevens,
    zodat een e-mailhandtekening (naam, e-mail, telefoon van de apotheker/medewerker
    zelf) nooit wordt gebruikt om naar patiënten te zoeken.
    """
    from rapidfuzz import fuzz
    naam_out, email_out, tel_out = naam or "", email or "", telefoon or ""

    if email_out and email_out.lower().strip() in _EIGEN_EMAILS:
        email_out = ""

    if tel_out and _normaliseer_telefoon(tel_out) in _EIGEN_TELEFOONS:
        tel_out = ""

    if naam_out:
        naam_norm = _normaliseer_naam(naam_out)
        for eigen in _EIGEN_NAMEN:
            if fuzz.token_sort_ratio(naam_norm, _normaliseer_naam(eigen)) >= 90:
                naam_out = ""
                break

    return naam_out, email_out, tel_out


async def _zoek_patient_kandidaten(email="", naam="", telefoon="", bsn="", geboortedatum="", woonplaats="", medicijn="", max_kandidaten=8, _debug=None):
    """
    Zoekt ALLE plausibele patiënten op basis van de beschikbare informatie
    (net als de zoekbalk op de patiëntenpagina), in plaats van er automatisch
    één te kiezen. Bij veelvoorkomende namen of dubbelzinnige plaatsnamen
    (bijv. 'Jansen', of 'Elst' dat ook in 'Helst' voorkomt) kunnen er dus
    meerdere kandidaten teruskomen — de gebruiker kiest vervolgens de juiste.

    Matching-signalen en gewicht:
      - email (uniek)        -> score 100
      - bsn (9 cijfers)       -> score 100
      - telefoon (genorm.)    -> score 95
      - naam (fuzzy)          -> score 60-90, geboosted door geboortedatum/woonplaats
      - woonplaats            -> extra boost bovenop naam-match
      - medicijn              -> extra boost als een eerdere order dit medicijn bevat
    """
    import re as _re
    from rapidfuzz import fuzz
    _eigen = ["farmamed.nl", "apotheekwoerden.nl"]

    naam_ruw, email_ruw, telefoon_ruw = naam, email, telefoon
    # Filter eigen handtekening (apotheek-medewerker) eruit vóórdat er iets mee gezocht wordt
    naam, email, telefoon = _filter_eigen_identiteit(naam, email, telefoon)

    email = (email or "").lower().strip()
    if any(email.endswith("@"+d) for d in _eigen): email = ""
    naam = (naam or "").strip()
    bsn = _re.sub(r"[^0-9]", "", (bsn or ""))
    telefoon_clean = _normaliseer_telefoon(telefoon or "")
    geboortedatum_norm = _normaliseer_geboortedatum(geboortedatum or "")
    woonplaats = (woonplaats or "").strip()
    medicijn = (medicijn or "").strip()

    if _debug is not None:
        _debug["input_ruw"] = {"naam": naam_ruw, "email": email_ruw, "telefoon": telefoon_ruw, "bsn": bsn, "geboortedatum": geboortedatum, "woonplaats": woonplaats, "medicijn": medicijn}
        _debug["na_handtekening_filter"] = {"naam": naam, "email": email, "telefoon": telefoon}
        _debug["na_normalisatie"] = {"email": email, "naam": naam, "bsn": bsn, "telefoon_clean": telefoon_clean, "geboortedatum_norm": geboortedatum_norm, "woonplaats": woonplaats}

    if not _DATABASE_URL:
        if _debug is not None: _debug["fout"] = "geen _DATABASE_URL"
        return []

    kolommen = "id,email,voornaam,achternaam,geboortedatum,bsn,telefoon,adres,postcode,plaats,wc_customer_id"
    kandidaten = {}  # patient_id -> dict met match_methode/match_score

    def _kandidaat_toevoegen(rij, methode, score):
        bestaand = kandidaten.get(rij["id"])
        if not bestaand or score > bestaand["match_score"]:
            kandidaten[rij["id"]] = {**rij, "match_methode": methode, "match_score": score}

    conn = _pg_conn(); cur = conn.cursor()
    try:
        # 1. Exacte BSN-match
        if bsn and len(bsn) == 9:
            cur.execute(f"SELECT {kolommen} FROM patienten WHERE bsn=%s", (bsn,))
            cols = [d[0] for d in cur.description]
            for r in cur.fetchall():
                _kandidaat_toevoegen(dict(zip(cols, r)), "bsn", 100)

        # 2. Exacte e-mailmatch
        if email:
            cur.execute(f"SELECT {kolommen} FROM patienten WHERE LOWER(TRIM(email))=%s", (email,))
            cols = [d[0] for d in cur.description]
            for r in cur.fetchall():
                _kandidaat_toevoegen(dict(zip(cols, r)), "email", 100)

        # 3. Exacte telefoonmatch (genormaliseerd, alleen cijfers)
        if telefoon_clean and len(telefoon_clean) >= 8:
            cur.execute(
                f"SELECT {kolommen} FROM patienten WHERE regexp_replace(COALESCE(telefoon,''), '[^0-9]', '', 'g') = %s",
                (telefoon_clean,)
            )
            cols = [d[0] for d in cur.description]
            for r in cur.fetchall():
                _kandidaat_toevoegen(dict(zip(cols, r)), "telefoon", 95)

        # 4. Fuzzy naam-match — hier bewust MEERDERE resultaten toegestaan
        if naam:
            # Splits de naam in losse woorden i.p.v. blind op het LAATSTE woord te
            # vertrouwen als achternaam. Bij een compacte/aaneengesloten brontekst
            # zonder duidelijke scheiding (bijv. "JG van de Kraats 20011949
            # Amitriptyline 10% 5 tubes Soest 0642171184") kan de AI-extractie
            # net iets te veel of te weinig meepakken in het naam-veld, waardoor
            # het laatste woord niet meer de werkelijke achternaam is.
            #
            # LET OP: een komma betekent 'Achternaam-eerst'-notatie (bijv.
            # "H. Woensel, Hermana Eliza Theodora" — gangbaar op recepten/in
            # het AIS). In dat geval is het deel VÓÓR de komma de achternaam
            # met volledig vertrouwen, niet het laatste woord van de hele string
            # (dat zou dan juist een voornaam zijn, met averechts effect).
            _tussenvoegsels = {"van", "de", "den", "der", "het", "'t", "ten", "ter", "in"}

            def _filter_naamwoorden(tekst):
                resultaat = []
                for w in _re.split(r"\s+", (tekst or "").strip()):
                    if not w:
                        continue
                    w_schoon = _re.sub(r"[^a-zA-ZÀ-ÿ\-]", "", w)
                    if len(w_schoon) < 3:
                        continue  # voorletters/te kort (bijv. 'JG')
                    if w_schoon.lower() in _tussenvoegsels:
                        continue
                    if w_schoon.isupper() and len(w_schoon) <= 3:
                        continue  # vermoedelijk initialen
                    genorm = _normaliseer_naam(w_schoon)
                    if genorm:
                        resultaat.append(genorm)
                return resultaat

            if "," in naam:
                _voor_komma, _, _na_komma = naam.partition(",")
                vertrouwde_woorden = _filter_naamwoorden(_voor_komma)
                overige_woorden = _filter_naamwoorden(_na_komma)
            else:
                _alle_woorden = _filter_naamwoorden(naam)
                # Zonder komma: gangbare 'Voornaam(en) Achternaam'-volgorde —
                # alleen het LAATSTE woord krijgt vol vertrouwen.
                vertrouwde_woorden = _alle_woorden[-1:] if _alle_woorden else []
                overige_woorden = _alle_woorden[:-1]

            kandidaat_woorden = list(dict.fromkeys(vertrouwde_woorden + overige_woorden))  # dedupe, vertrouwde eerst
            if not kandidaat_woorden and naam.split():
                kandidaat_woorden = [_normaliseer_naam(naam.split()[-1])]
                vertrouwde_woorden = list(kandidaat_woorden)

            fragmenten = list({w[:4] if len(w) >= 4 else w for w in kandidaat_woorden if w})
            if _debug is not None:
                _debug["naam_kandidaat_woorden"] = kandidaat_woorden
                _debug["naam_vertrouwde_woorden"] = vertrouwde_woorden
                _debug["naam_sql_fragmenten"] = fragmenten
            if fragmenten:
                voorwaarden = " OR ".join(["achternaam ILIKE %s"] * len(fragmenten))
                params = tuple(f"%{f}%" for f in fragmenten)
                cur.execute(
                    f"SELECT {kolommen} FROM patienten WHERE LENGTH(COALESCE(achternaam,''))>=2 "
                    f"AND ({voorwaarden}) ORDER BY achternaam, voornaam LIMIT 3000",
                    params
                )
                cols = [d[0] for d in cur.description]
                sql_rijen = cur.fetchall()
                if _debug is not None:
                    _debug["naam_sql_rijen_gevonden"] = len(sql_rijen)
                for r in sql_rijen:
                    rij = dict(zip(cols, r))
                    wc_ach = _normaliseer_naam(rij.get("achternaam", ""))
                    score = 0
                    for zoek_ach in kandidaat_woorden:
                        s = max(
                            fuzz.token_sort_ratio(zoek_ach, wc_ach),
                            fuzz.token_set_ratio(zoek_ach, wc_ach),
                        )
                        if zoek_ach and zoek_ach in wc_ach:
                            s = max(s, 88)
                        # Positie-gewicht: bij 'Voornaam(en) Achternaam' (de
                        # gangbare volgorde) is het LAATSTE woord verreweg het
                        # meest waarschijnlijk de echte achternaam. Eerdere
                        # woorden (voornaam/tussennamen) krijgen een korting,
                        # zodat een toevallige klank-overeenkomst met een
                        # voornaam (bijv. 'Hermana' ~ 'Hermans') niet de
                        # echte achternaam (bijv. 'Woensel') kan overstemmen.
                        # Positie-/notatie-gewicht: bij 'Voornaam(en) Achternaam'
                        # is het LAATSTE woord het meest waarschijnlijk de
                        # achternaam; bij een komma ('Achternaam, Voornamen')
                        # is dat juist het deel VÓÓR de komma. Woorden buiten
                        # deze 'vertrouwde' groep krijgen een korting, zodat
                        # een toevallige klank-overeenkomst met een voornaam
                        # (bijv. 'Hermana' ~ 'Hermans') niet de echte
                        # achternaam (bijv. 'Woensel') kan overstemmen.
                        if zoek_ach not in vertrouwde_woorden:
                            s = max(0, s - 20)
                        score = max(score, s)
                    # Voornaam als tiebreaker: bij veelvoorkomende achternamen (Jansen, De Vries) hebben
                    # veel patiënten dezelfde achternaam-score; een passende voornaam zet de juiste bovenaan.
                    _vn = _normaliseer_naam(rij.get("voornaam", "") or "")
                    if _vn and len(_vn) >= 2 and score >= 60:
                        for _w in overige_woorden:
                            if _w and (_w == _vn or (len(_vn) >= 3 and (_w.startswith(_vn) or _vn.startswith(_w)))
                                       or fuzz.ratio(_w, _vn) >= 80):
                                score = min(99, score + 5)
                                break
                    if geboortedatum_norm and _normaliseer_geboortedatum(rij.get("geboortedatum") or "") == geboortedatum_norm:
                        score = max(score, 93)
                    if woonplaats and (rij.get("plaats") or "").lower() == woonplaats.lower():
                        score = max(score, 80)
                    if score >= 60:
                        _kandidaat_toevoegen(rij, "naam", score)
    except Exception as e:
        import traceback
        print(f"[KandidatenZoek] SQL fout: {e}\n{traceback.format_exc()}")
        if _debug is not None:
            _debug["sql_fout"] = str(e)
    finally:
        cur.close(); conn.close()

    if _debug is not None:
        _debug["kandidaten_na_db_stap"] = len(kandidaten)

    # 4b. Medicijn als extra score-signaal: als een kandidaat een eerdere order
    # heeft met een medicijn dat overeenkomt met wat er in de e-mail/het recept
    # staat, is dat extra bevestiging dat het de juiste patiënt is.
    if medicijn and kandidaten:
        lokale_ids = [pid for pid in kandidaten if pid is not None]
        if lokale_ids:
            try:
                conn2 = _pg_conn(); cur2 = conn2.cursor()
                try:
                    cur2.execute(
                        """SELECT o.patient_id, m.naam_smarthub, m.naam_woocommerce
                           FROM orders o JOIN medicijnen m ON m.id = o.medicijn_id
                           WHERE o.patient_id = ANY(%s)""",
                        (lokale_ids,)
                    )
                    medicijn_norm = _normaliseer_medicijn(medicijn)
                    for pid, naam_sh, naam_wc in cur2.fetchall():
                        beste = 0
                        for veld in (naam_sh, naam_wc):
                            if veld:
                                beste = max(beste, fuzz.token_set_ratio(medicijn_norm, _normaliseer_medicijn(veld)))
                        if beste >= 70 and pid in kandidaten:
                            kandidaten[pid]["match_score"] = min(99, kandidaten[pid]["match_score"] + 8)
                            kandidaten[pid]["medicijn_match"] = True
                finally:
                    cur2.close(); conn2.close()
            except Exception as e:
                print(f"[KandidatenZoek] medicijn-boost fout: {e}")

    resultaten = sorted(kandidaten.values(), key=lambda p: -p["match_score"])

    # 5. Als de lokale database niets oplevert: zoek als laatste redmiddel ook
    # in WooCommerce zelf (bijv. gloednieuwe klant die nog niet lokaal is opgeslagen).
    if not resultaten and (email or naam):
        wc_url = os.getenv("WC_URL",""); wc_key = os.getenv("WC_KEY",""); wc_secret = os.getenv("WC_SECRET","")
        try:
            zoek_term = email or (max(naam.split(), key=len) if naam.split() else naam)
            resp = http_requests.get(
                f"{wc_url}/wp-json/wc/v3/orders", headers=_wc_auth(wc_key, wc_secret),
                params={"search": zoek_term, "per_page": 20, "orderby": "date", "order": "desc"},
                timeout=10,
            )
            resp.raise_for_status()
            gezien = set()
            for o in (resp.json() if isinstance(resp.json(), list) else []):
                billing = o.get("billing", {})
                wc_email = billing.get("email", "").lower()
                wc_naam = f"{billing.get('first_name','')} {billing.get('last_name','')}".strip()
                sleutel = wc_email or wc_naam.lower()
                if not sleutel or sleutel in gezien:
                    continue
                score = 100 if email and wc_email == email else (
                    fuzz.token_sort_ratio(_normaliseer_naam(naam), _normaliseer_naam(wc_naam)) if naam else 0
                )
                if score < 60:
                    continue
                gezien.add(sleutel)
                meta = {m["key"]: m["value"] for m in o.get("meta_data", [])}
                resultaten.append({
                    "id": None, "email": wc_email,
                    "voornaam": billing.get("first_name", ""), "achternaam": billing.get("last_name", ""),
                    "geboortedatum": meta.get("billing_birth") or meta.get("_billing_birth") or "",
                    "bsn": meta.get("billing_bsn") or meta.get("_billing_bsn") or meta.get("bsn") or "",
                    "telefoon": billing.get("phone", ""), "adres": billing.get("address_1", ""),
                    "postcode": billing.get("postcode", ""), "plaats": billing.get("city", ""),
                    "wc_customer_id": str(o.get("customer_id", "")),
                    "match_methode": "woocommerce", "match_score": score,
                })
            resultaten.sort(key=lambda p: -p["match_score"])
        except Exception as e:
            print(f"[KandidatenZoek] WC fout: {e}")

    return resultaten[:max_kandidaten]


@app.post("/api/identificeer-patient-kandidaten")
async def identificeer_patient_kandidaten_endpoint(request: Request):
    """Geeft ALLE plausibele patiëntmatches terug, zodat de gebruiker kan kiezen
    (i.p.v. dat de applicatie er automatisch één selecteert)."""
    data = await request.json()
    _debug = {}
    kandidaten = await _zoek_patient_kandidaten(
        email=data.get("email", ""), naam=data.get("naam", ""),
        telefoon=data.get("telefoon", ""), bsn=data.get("bsn", ""),
        geboortedatum=data.get("geboortedatum", ""), woonplaats=data.get("woonplaats", ""),
        medicijn=data.get("medicijn", ""), max_kandidaten=40, _debug=_debug,
    )
    _debug["aantal_kandidaten_totaal"] = len(kandidaten)
    return JSONResponse(content={"kandidaten": kandidaten, "_debug": _debug})


def _normaliseer_medicijn(naam: str) -> str:
    """
    Verwijdert ruis uit medicijnnamen voor betere vergelijking.
    - Verwijdert: FNA, SAW creme, tegen huidveroudering, (saw-creme), in saw creme
    - Converteert mg/g naar % (bijv. 0.5 mg/g -> 0.05%)
    - Verwijdert extra spaties
    """
    import re

    naam = naam.lower().strip()

    # Verwijder bekende suffixen en toevoegingen
    te_verwijderen = [
        r'fna',
        r'\(saw[\s\-]?creme?\)',
        r'in\s+saw[\s\-]?creme?',
        r'saw[\s\-]?creme?',
        r'tegen\s+huidveroudering',
        r'tegen\s+acne',
        r'\(?\d+\s*gram\)?',      # (30 gram) weglaten
        r'crème',
        r'creme',
        r'zalf',
        r'gel',
        r'oplossing',
    ]
    for patroon in te_verwijderen:
        naam = re.sub(patroon, '', naam, flags=re.IGNORECASE)

    # Converteer mg/g naar % (0.5 mg/g = 0.05%)
    def mgpg_naar_procent(match):
        waarde = float(match.group(1).replace(',', '.'))
        procent = waarde / 10
        return f"{procent:g}%"

    naam = re.sub(r'(\d+[.,]?\d*)\s*mg/g', mgpg_naar_procent, naam, flags=re.IGNORECASE)

    # Normaliseer decimalen (0,02 en 0.02 zijn hetzelfde)
    naam = naam.replace(',', '.')

    # Verwijder extra spaties
    naam = re.sub(r'\s+', ' ', naam).strip()

    return naam


def _nl_naar_amerikaans(datum: str) -> str:
    """Converteert DD-MM-YYYY naar YYYY-MM-DD voor WooCommerce billing_birth."""
    if not datum:
        return ""
    try:
        from datetime import datetime
        if len(datum) == 10 and datum[2] == '-':
            dt = datetime.strptime(datum, "%d-%m-%Y")
            return dt.strftime("%Y-%m-%d")
    except ValueError:
        pass
    return datum


def _amerikaans_naar_nederlands(datum: str) -> str:
    """Converteert YYYY-MM-DD naar DD-MM-YYYY."""
    if not datum:
        return ""
    try:
        from datetime import datetime
        # Probeer YYYY-MM-DD formaat
        if len(datum) == 10 and datum[4] == '-':
            dt = datetime.strptime(datum, "%Y-%m-%d")
            return dt.strftime("%d-%m-%Y")
    except ValueError:
        pass
    return datum  # Geef origineel terug als conversie mislukt


def _vergelijk_order_recept(wc_order: dict, recept: dict) -> dict:
    """Vergelijkt WooCommerce besteldata met OCR-receptdata."""
    from rapidfuzz import fuzz

    billing = wc_order.get("billing", {})
    meta = {m["key"]: m["value"] for m in wc_order.get("meta_data", [])}
    items = wc_order.get("line_items", [])

    wc_naam = f"{billing.get('first_name','')} {billing.get('last_name','')}".strip()
    wc_medicijn = items[0]["name"] if items else ""
    wc_geboortedatum_raw = meta.get("billing_birth") or meta.get("_billing_birth", "")
    wc_geboortedatum = _amerikaans_naar_nederlands(wc_geboortedatum_raw)
    wc_aantal = int(items[0].get("quantity", 1)) if items else 1
    wc_hoeveelheid_gram = wc_aantal * 30
    wc_hoeveelheid = f"{wc_hoeveelheid_gram} gram ({wc_aantal}x 30g)" if wc_aantal > 1 else "30 gram"
    wc_order["_hoeveelheid"] = wc_hoeveelheid_gram

    velden = []
    aandachtspunten = []

    def vergelijk_veld(naam, wc_waarde, recept_waarde):
        wc_str = str(wc_waarde or "").strip().lower()
        rec_str = str(recept_waarde or "").strip().lower()
        if not wc_str or not rec_str:
            score = 40
        else:
            score = fuzz.token_sort_ratio(wc_str, rec_str)
        return {"veld": naam, "wc_waarde": wc_waarde or "—", "recept_waarde": recept_waarde or "—", "score": score}

    wc_naam_norm = _normaliseer_naam(wc_naam)
    recept_naam_norm = _normaliseer_naam(recept.get("patient_naam") or "")
    veld_naam = vergelijk_veld("Naam", wc_naam, recept.get("patient_naam"))
    from rapidfuzz import fuzz as _fuzz2
    veld_naam["score"] = _fuzz2.token_sort_ratio(wc_naam_norm, recept_naam_norm)
    velden.append(veld_naam)
    velden.append(vergelijk_veld("Geboortedatum", wc_geboortedatum, recept.get("geboortedatum")))
    wc_medicijn_norm = _normaliseer_medicijn(wc_medicijn)
    recept_medicijn_norm = _normaliseer_medicijn(recept.get("medicijn") or "")
    veld = vergelijk_veld("Medicijn", wc_medicijn, recept.get("medicijn"))
    # Herbereken score op genormaliseerde waarden
    from rapidfuzz import fuzz as _fuzz
    veld["score"] = _fuzz.token_sort_ratio(wc_medicijn_norm, recept_medicijn_norm)
    velden.append(veld)
    wc_hoev_norm = _normaliseer_hoeveelheid(wc_hoeveelheid)
    recept_hoev_norm = _normaliseer_hoeveelheid(recept.get("hoeveelheid") or "")
    veld_hoev = vergelijk_veld("Hoeveelheid", wc_hoeveelheid, recept.get("hoeveelheid"))
    from rapidfuzz import fuzz as _fuzz3
    veld_hoev["score"] = _fuzz3.token_sort_ratio(wc_hoev_norm, recept_hoev_norm)
    velden.append(veld_hoev)

    # Receptdatum geldigheid
    recept_datum = recept.get("recept_datum", "")
    geldig = recept.get("geldig", True)
    if not geldig:
        aandachtspunten.append("⛔ Recept mogelijk verlopen — ouder dan 1 jaar")
        velden.append({"veld": "Receptdatum", "wc_waarde": "Geldig", "recept_waarde": recept_datum, "score": 0})
    else:
        velden.append({"veld": "Receptdatum", "wc_waarde": "Geldig", "recept_waarde": recept_datum, "score": 100})

    scores = [v["score"] for v in velden]
    totaal = round(sum(scores) / len(scores)) if scores else 0

    if totaal < 60:
        aandachtspunten.append("⚠ Lage overeenkomst tussen bestelling en recept")

    return {"velden": velden, "totaal_score": totaal, "aandachtspunten": aandachtspunten}


@app.post("/api/order-verstrekking")
async def order_verstrekking(request: Request):
    """Zet (of wist) de status 'verstrekkingsverzoek aangemaakt' voor een order — in de eigen database.
    Body: {order_id, aangemaakt: true|false (standaard true), bron: 'handmatig'|'verzonden'|...}"""
    body = await request.json()
    order_id = body.get("order_id")
    if not order_id:
        return JSONResponse(content={"ok": False, "fout": "Geen order_id opgegeven"})
    if not _DATABASE_URL:
        return JSONResponse(content={"ok": False, "fout": "Geen database verbinding"})
    if body.get("aangemaakt", True):
        ok = _vk_zet(order_id, str(body.get("bron") or "handmatig")[:30])
    else:
        ok = _vk_wis(order_id)
    return JSONResponse(content={"ok": ok, "fout": None if ok else "Opslaan in database mislukt (zie log)"})


@app.get("/bank", response_class=HTMLResponse)
async def bank_pagina():
    html_path = BASE_DIR / "templates" / "bank.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.post("/api/order/{order_id}/vraag-recept-op")
async def vraag_recept_op(order_id: int, request: Request):
    """
    Voor het pad 'onbekende klant, geen recept aangeleverd': er is geen
    enkele bron (geen recept, geen bekend dossier) om de order op te
    verwerken. Vraagt het recept alsnog op bij de klant — via een
    klantnotitie (net als /api/order/{id}/verstuur-naar-klant hierboven),
    zodat WooCommerce automatisch een e-mail stuurt, geen aparte SMTP-code
    nodig — en zet de order tegelijk op 'on-hold': deze staat na betaling op
    'processing' ('in behandeling'), en hoort niet zo te blijven staan
    terwijl we op het recept wachten.
    """
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(status_code=500, content={"ok": False, "fout": "WooCommerce niet geconfigureerd"})

    body = await request.json()
    bericht = (body.get("bericht") or "").strip()
    if not bericht:
        return JSONResponse(status_code=400, content={"ok": False, "fout": "Geen berichttekst opgegeven"})

    try:
        resp_note = http_requests.post(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}/notes",
            headers=_wc_auth(wc_key, wc_secret),
            json={"note": bericht, "customer_note": True},
            timeout=15,
        )
        resp_note.raise_for_status()
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "fout": f"Versturen mislukt: {e}"})

    try:
        resp_status = http_requests.put(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}",
            headers=_wc_auth(wc_key, wc_secret),
            json={"status": "on-hold"},
            timeout=15,
        )
        status_ok = resp_status.status_code == 200
    except Exception as e:
        # De e-mail is al onderweg — dat niet als fout terugmelden, alleen de
        # (niet-kritieke) statuswijziging expliciet als mislukt markeren.
        return JSONResponse(content={"ok": True, "verstuurd": True, "on_hold": False, "fout_status": str(e)})

    return JSONResponse(content={"ok": True, "verstuurd": True, "on_hold": status_ok})


@app.get("/admin/dubbele-patienten", response_class=HTMLResponse)
async def admin_dubbele_patienten():
    """Simpel uploadschermpje voor /api/dubbele-patienten/samenvoegen — geen curl/Postman nodig."""
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="nl"><head><meta charset="UTF-8">
<title>Dubbele patiënten samenvoegen</title>
<style>
  body { font-family: 'DM Sans', Arial, sans-serif; max-width: 720px; margin: 40px auto; padding: 0 20px; color: #2c2c2c; }
  h1 { font-size: 22px; font-weight: 600; }
  p { color: #555; line-height: 1.5; }
  .kaart { background: #fff; border: 1px solid #ddd; border-radius: 10px; padding: 20px; margin-top: 20px; }
  input[type=file] { display: block; margin: 12px 0; }
  button { padding: 10px 18px; background: #5a9898; color: white; border: none; border-radius: 8px;
           font-size: 14px; cursor: pointer; font-weight: 600; }
  button:disabled { background: #aac; cursor: not-allowed; }
  table { width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 13px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #eee; }
  th { background: #e8f4f4; }
  .ok { color: #2a9d5c; font-weight: 600; }
  .skip { color: #b8860b; font-weight: 600; }
  .fout { color: #c0392b; font-weight: 600; }
  #samenvatting { font-weight: 600; margin-top: 16px; }
</style></head>
<body>
  <h1>Dubbele patiënten samenvoegen</h1>
  <p>Upload hier het (volledig ingevulde, met 'Ja'/'Nee' op tabblad 'DUBBELINGEN' en
  'Placeholder → kandidaat') rapport. Dit voert de samenvoegingen direct door op de database —
  er is geen aparte controlestap.</p>
  <div class="kaart">
    <input type="file" id="bestand" accept=".xlsx">
    <button onclick="samenvoegen()" id="btn">Samenvoegen uitvoeren</button>
    <div id="resultaat"></div>
  </div>
<script>
async function samenvoegen() {
  const input = document.getElementById('bestand');
  const btn = document.getElementById('btn');
  const resultaat = document.getElementById('resultaat');
  if (!input.files[0]) { alert('Kies eerst een bestand.'); return; }
  btn.disabled = true; btn.textContent = 'Bezig…';
  resultaat.innerHTML = '';
  const formData = new FormData();
  formData.append('bestand', input.files[0]);
  try {
    const res = await fetch('/api/dubbele-patienten/samenvoegen', { method: 'POST', body: formData });
    const data = await res.json();
    if (data.fout) {
      resultaat.innerHTML = '<p class="fout">Fout: ' + data.fout + '</p>';
      return;
    }
    let html = `<div id="samenvatting">${data.samengevoegd} samengevoegd, ${data.overgeslagen} overgeslagen, ${data.mislukt} mislukt (van ${data.totaal_groepen} groepen)</div>`;
    html += '<table><tr><th>Leden</th><th>Status</th><th>Details</th></tr>';
    data.resultaten.forEach(r => {
      let klasse = r.status === 'samengevoegd' ? 'ok' : (r.status === 'overgeslagen' ? 'skip' : 'fout');
      let details = '';
      if (r.status === 'samengevoegd') {
        details = `hoofd: ${r.hoofd_patient_id}, e-mail: ${r.gekozen_email}, orders verplaatst: ${r.orders_verplaatst}`;
      } else if (r.status === 'overgeslagen') {
        details = r.reden;
      } else {
        details = r.fout;
      }
      html += `<tr><td>${r.leden.join(', ')}</td><td class="${klasse}">${r.status}</td><td>${details}</td></tr>`;
    });
    html += '</table>';
    resultaat.innerHTML = html;
  } catch(e) {
    resultaat.innerHTML = '<p class="fout">Onverwachte fout: ' + e.message + '</p>';
  } finally {
    btn.disabled = false; btn.textContent = 'Samenvoegen uitvoeren';
  }
}
</script>
</body></html>""")


@app.post("/api/dubbele-patienten/samenvoegen")
async def samenvoeg_dubbele_patienten(bestand: UploadFile = File(...)):
    """
    Voert de in /api/rapport/dubbele-patienten bevestigde samenvoegingen
    daadwerkelijk door. Verwacht hetzelfde .xlsx-bestand terug, met op
    tabblad 'DUBBELINGEN' de kolom 'Dubbel' en op tabblad
    'Placeholder → kandidaat' de kolom 'MATCH?' ingevuld met 'Ja'/'Nee' —
    en eventueel het E-mail-veld gecorrigeerd naar het juiste adres (dat
    gecorrigeerde adres wordt als bron van waarheid gebruikt).

    Per groep (patiënten die via tabblad 1 en/of 2 met 'Ja' aan elkaar
    gekoppeld zijn — ook transitief over beide tabbladen heen, want een
    patiënt kan in allebei voorkomen):
      - De patiënt met de meeste orders wordt de hoofdpatiënt (bij een
        gelijke stand: laagste patiënt-ID, dus het oudste dossier).
      - Het e-mailadres: als alle niet-placeholder e-mails in de groep het
        eens zijn, of er een duidelijke meerderheid is, wordt die gebruikt.
        Bij een gelijke stand wordt die ENE groep overgeslagen (blijft
        ongewijzigd) — geen giswerk op een e-mailadres.
      - Ontbrekende velden op de hoofdpatiënt (bsn, geboortedatum, telefoon,
        adres, postcode, plaats) worden aangevuld vanuit de andere leden.
      - orders.patient_id ÉN whatsapp_verzoeken.patient_id van de andere
        leden gaan naar de hoofdpatiënt — er gaat dus geen order- of
        WhatsApp-geschiedenis verloren, alleen de dossier-koppeling
        verandert. WooCommerce zelf wordt niet aangeraakt (orders zijn daar
        losse gast-orders, zie eerdere toelichting).
      - De andere (nu lege) patiëntrijen worden verwijderd.

    Elke groep in een EIGEN transactie: gaat er bij één groep iets mis, dan
    blijven de al gelukte groepen gewoon staan.
    """
    import openpyxl
    from collections import defaultdict
    from io import BytesIO

    inhoud = await bestand.read()
    try:
        wb = openpyxl.load_workbook(BytesIO(inhoud), data_only=True)
    except Exception as e:
        return JSONResponse(status_code=400, content={"fout": f"Kon het bestand niet lezen: {e}"})

    if "DUBBELINGEN" not in wb.sheetnames or "Placeholder → kandidaat" not in wb.sheetnames:
        return JSONResponse(status_code=400, content={
            "fout": "Verwacht tabbladen 'DUBBELINGEN' en 'Placeholder → kandidaat' — is dit het rapport uit /api/rapport/dubbele-patienten?"
        })

    # --- Groepen + gekozen e-mail per patiënt-ID uit het bestand halen ---
    email_per_id = {}
    koppelingen = []

    ws1 = wb["DUBBELINGEN"]
    groepen_tab1 = defaultdict(list)
    for row in ws1.iter_rows(min_row=2, values_only=True):
        if not row or row[0] is None:
            continue
        groep, dubbel, pid = row[0], row[1], row[2]
        email_per_id[pid] = (row[7] or "").strip()
        if dubbel and str(dubbel).strip().lower() == "ja":
            groepen_tab1[groep].append(pid)
    for leden in groepen_tab1.values():
        for i in range(1, len(leden)):
            koppelingen.append((leden[0], leden[i]))

    ws2 = wb["Placeholder → kandidaat"]
    for row in ws2.iter_rows(min_row=2, values_only=True):
        if not row or row[3] is None:
            continue
        match, pid_ph, pid_k, email_k = row[2], row[3], row[9], row[11]
        email_per_id.setdefault(pid_k, (email_k or "").strip())
        if match and str(match).strip().lower() == "ja":
            koppelingen.append((pid_ph, pid_k))

    if not koppelingen:
        return JSONResponse(content={"fout": "Geen enkele rij met 'Ja' gevonden — niets om samen te voegen."})

    alle_ids = set()
    for a, b in koppelingen:
        alle_ids.add(a); alle_ids.add(b)

    parent = {pid: pid for pid in alle_ids}

    def _vind(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _voeg_samen(a, b):
        ra, rb = _vind(a), _vind(b)
        if ra != rb:
            parent[ra] = rb

    for a, b in koppelingen:
        _voeg_samen(a, b)

    groepen_dict = defaultdict(list)
    for pid in alle_ids:
        groepen_dict[_vind(pid)].append(pid)
    groepen = list(groepen_dict.values())

    PLACEHOLDER_DOMEINEN = ("@farmamed.nl", "@apotheekwoerden.nl")

    def _is_placeholder(email):
        e = (email or "").strip().lower()
        return not e or e.endswith(PLACEHOLDER_DOMEINEN)

    # --- Uitvoeren, per groep een eigen transactie ---
    resultaten = []
    for leden_ids in groepen:
        leden_ids = sorted(set(leden_ids))
        conn = _pg_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT id, email, voornaam, achternaam, geboortedatum, bsn, telefoon, adres, postcode, plaats, "
                "(SELECT COUNT(*) FROM orders o WHERE o.patient_id = p.id) AS aantal_orders "
                "FROM patienten p WHERE id = ANY(%s)",
                (leden_ids,),
            )
            kolommen = ["id", "email", "voornaam", "achternaam", "geboortedatum", "bsn", "telefoon",
                        "adres", "postcode", "plaats", "aantal_orders"]
            leden = [dict(zip(kolommen, r)) for r in cur.fetchall()]

            if len(leden) < 2:
                resultaten.append({"leden": leden_ids, "status": "overgeslagen",
                                    "reden": "een of meer patiënt-ID's bestaan niet meer in de database"})
                conn.rollback(); cur.close(); conn.close()
                continue

            canonical = sorted(leden, key=lambda p: (-p["aantal_orders"], p["id"]))[0]

            echte_emails = [email_per_id.get(l["id"], l["email"]) for l in leden]
            echte_emails = [e for e in echte_emails if not _is_placeholder(e)]
            if not echte_emails:
                gekozen_email = canonical["email"] or ""
            else:
                telling = defaultdict(int)
                for e in echte_emails:
                    telling[e.lower()] += 1
                gesorteerd = sorted(telling.items(), key=lambda kv: -kv[1])
                if len(gesorteerd) >= 2 and gesorteerd[0][1] == gesorteerd[1][1]:
                    resultaten.append({"leden": leden_ids, "status": "overgeslagen",
                                        "reden": f"gelijke stand tussen e-mailadressen: {[e for e, _ in gesorteerd]}"})
                    conn.rollback(); cur.close(); conn.close()
                    continue
                gekozen_email = next(e for e in echte_emails if e.lower() == gesorteerd[0][0])

            andere_ids = [l["id"] for l in leden if l["id"] != canonical["id"]]

            aanvullingen = {}
            for veld in ("voornaam", "achternaam", "geboortedatum", "bsn", "telefoon", "adres", "postcode", "plaats"):
                if not canonical.get(veld):
                    for l in leden:
                        if l.get(veld):
                            aanvullingen[veld] = l[veld]
                            break

            zet_velden = {**aanvullingen, "email": gekozen_email}
            set_clause = ", ".join(f"{k} = %s" for k in zet_velden)
            cur.execute(f"UPDATE patienten SET {set_clause} WHERE id = %s",
                        (*zet_velden.values(), canonical["id"]))

            cur.execute("UPDATE orders SET patient_id = %s WHERE patient_id = ANY(%s)",
                        (canonical["id"], andere_ids))
            verplaatste_orders = cur.rowcount
            cur.execute("UPDATE whatsapp_verzoeken SET patient_id = %s WHERE patient_id = ANY(%s)",
                        (canonical["id"], andere_ids))

            cur.execute("DELETE FROM patienten WHERE id = ANY(%s)", (andere_ids,))

            conn.commit()
            resultaten.append({
                "leden": leden_ids, "status": "samengevoegd", "hoofd_patient_id": canonical["id"],
                "verwijderde_ids": andere_ids, "gekozen_email": gekozen_email,
                "aangevulde_velden": aanvullingen, "orders_verplaatst": verplaatste_orders,
            })
        except Exception as e:
            conn.rollback()
            resultaten.append({"leden": leden_ids, "status": "mislukt", "fout": str(e)})
        finally:
            cur.close(); conn.close()

    return JSONResponse(content={
        "totaal_groepen": len(groepen),
        "samengevoegd": len([r for r in resultaten if r["status"] == "samengevoegd"]),
        "overgeslagen": len([r for r in resultaten if r["status"] == "overgeslagen"]),
        "mislukt": len([r for r in resultaten if r["status"] == "mislukt"]),
        "resultaten": resultaten,
    })


@app.post("/api/voorschrijvers-koppelen/rapport")
async def voorschrijvers_koppelen_rapport(bestand: UploadFile = File(...)):
    """
    Rapport (wijzigt niets in de database). Verwacht een .xlsx met een
    tabblad 'Export' en kolommen PrescriberName, DateofBirth, Initials,
    Surname, Contact[Phone], Contact[Email], Contact[Address] — elke rij
    koppelt een patiënt (geboortedatum/initialen/achternaam/contact) aan
    diens voorschrijver (PrescriberName).

    Matcht elke rij tegen onze eigen patiënten-database met dezelfde
    beproefde matching als de patiëntherkenning elders in de app
    (_zoek_patient_kandidaten — BSN/e-mail/naam+geboortedatum). Download het
    resultaat, controleer/corrigeer de 'Actie'-kolom (Ja/Nee — al voorgesteld
    bij een eenduidige match), en upload het terug naar
    /api/voorschrijvers-koppelen/uitvoeren om de voorschrijvers daadwerkelijk
    aan de database toe te voegen.
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from io import BytesIO

    inhoud = await bestand.read()
    try:
        wb_in = openpyxl.load_workbook(BytesIO(inhoud), data_only=True)
    except Exception as e:
        return JSONResponse(status_code=400, content={"fout": f"Kon het bestand niet lezen: {e}"})

    if "Export" not in wb_in.sheetnames:
        return JSONResponse(status_code=400, content={"fout": "Verwacht een tabblad 'Export' — is dit het juiste bestand?"})
    ws_in = wb_in["Export"]

    rijen = []
    for row in ws_in.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        prescriber_naam, geboortedatum, initials, surname, phone, email, adres = (list(row) + [None] * 7)[:7]
        geboortedatum_str = geboortedatum.strftime("%d-%m-%Y") if hasattr(geboortedatum, "strftime") else str(geboortedatum or "").strip()
        # Contact[Phone] kan meerdere, komma-gescheiden nummers bevatten met
        # een 'Personal :'/'Other :'-prefix — eerste nummer eruit halen.
        telefoon = ""
        if phone:
            eerste = str(phone).split(",")[0]
            telefoon = eerste.split(":")[-1].strip() if ":" in eerste else eerste.strip()
        rijen.append({
            "voorschrijver_naam": (prescriber_naam or "").strip(),
            "geboortedatum": geboortedatum_str,
            "initials": (initials or "").strip(),
            "surname": (surname or "").strip(),
            "telefoon": telefoon,
            "email": (email or "").strip(),
            "adres": (adres or "").strip(),
        })

    resultaten = []
    for r in rijen:
        if r["voorschrijver_naam"].upper() == "SPECIALIST":
            resultaten.append({**r, "match_status": "overgeslagen", "reden": "'SPECIALIST' is een generieke categorie, geen naam",
                                "patient_id": "", "patient_naam_db": "", "actie": ""})
            continue
        try:
            kandidaten = await _zoek_patient_kandidaten(
                email=r["email"], naam=r["surname"], telefoon=r["telefoon"],
                geboortedatum=r["geboortedatum"], max_kandidaten=3,
            )
        except Exception as e:
            resultaten.append({**r, "match_status": "fout bij zoeken", "reden": str(e),
                                "patient_id": "", "patient_naam_db": "", "actie": ""})
            continue

        if len(kandidaten) == 1:
            k = kandidaten[0]
            resultaten.append({**r, "match_status": "eenduidig", "reden": f'{k.get("match_methode","")} ({k.get("match_score","")}%)',
                                "patient_id": k["id"], "patient_naam_db": f'{k.get("voornaam","")} {k.get("achternaam","")}'.strip(),
                                "actie": "Ja"})
        elif len(kandidaten) > 1:
            for k in kandidaten:
                resultaten.append({**r, "match_status": f"meerdere kandidaten ({len(kandidaten)})",
                                    "reden": f'{k.get("match_methode","")} ({k.get("match_score","")}%)',
                                    "patient_id": k["id"], "patient_naam_db": f'{k.get("voornaam","")} {k.get("achternaam","")}'.strip(),
                                    "actie": ""})
        else:
            resultaten.append({**r, "match_status": "geen match", "reden": "",
                                "patient_id": "", "patient_naam_db": "", "actie": ""})

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Voorschrijvers koppelen"
    headers = ["Actie (Ja/Nee)", "Match-status", "Match-reden", "Patient ID", "Patiëntnaam in database",
               "Voorschrijver (uit bestand)", "Geboortedatum", "Initialen pat.", "Achternaam pat.",
               "Telefoon pat.", "E-mail pat.", "Adres pat."]
    ws.append(headers)
    for cel in ws[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
        cel.alignment = Alignment(horizontal="left")
    for r in resultaten:
        ws.append([r["actie"], r["match_status"], r["reden"], r["patient_id"], r["patient_naam_db"],
                   r["voorschrijver_naam"], r["geboortedatum"], r["initials"], r["surname"],
                   r["telefoon"], r["email"], r["adres"]])
    for kolom, breedte in zip("ABCDEFGHIJKL", [12, 22, 26, 10, 22, 20, 13, 10, 16, 14, 24, 32]):
        ws.column_dimensions[kolom].width = breedte
    for row in ws.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws.freeze_panes = "A2"

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=voorschrijvers_koppelen_rapport.xlsx"},
    )


@app.post("/api/voorschrijvers-koppelen/uitvoeren")
async def voorschrijvers_koppelen_uitvoeren(bestand: UploadFile = File(...)):
    """
    Voert de in het rapport bevestigde koppelingen ('Ja' in de Actie-kolom)
    daadwerkelijk door: zet patienten.voorschrijver_id (en voorschrijver_datum)
    voor elke bevestigde rij. Eén voorschrijver-naam wordt maar één keer
    aangemaakt/opgezocht (lokale cache in dit verzoek), ook als dezelfde
    voorschrijver bij tientallen patiënten voorkomt.
    """
    import openpyxl
    from io import BytesIO

    inhoud = await bestand.read()
    try:
        wb = openpyxl.load_workbook(BytesIO(inhoud), data_only=True)
    except Exception as e:
        return JSONResponse(status_code=400, content={"fout": f"Kon het bestand niet lezen: {e}"})

    ws = wb["Voorschrijvers koppelen"] if "Voorschrijvers koppelen" in wb.sheetnames else wb.active

    voorschrijver_cache = {}
    resultaten = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or len(row) < 6:
            continue
        actie, status, reden, patient_id, patient_naam_db, voorschrijver_naam = row[:6]
        if not actie or str(actie).strip().lower() != "ja":
            continue
        if not patient_id:
            resultaten.append({"patient_id": None, "status": "mislukt", "fout": "geen patient_id in deze rij"})
            continue
        naam = (voorschrijver_naam or "").strip()
        if not naam:
            resultaten.append({"patient_id": patient_id, "status": "mislukt", "fout": "geen voorschrijvernaam in deze rij"})
            continue

        if naam not in voorschrijver_cache:
            voorschrijver_cache[naam] = _zoek_of_maak_voorschrijver(naam, "")
        voorschrijver_id = voorschrijver_cache[naam]

        conn = _pg_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                "UPDATE patienten SET voorschrijver_id = %s, voorschrijver_datum = NOW() WHERE id = %s",
                (voorschrijver_id, int(patient_id)),
            )
            conn.commit()
            resultaten.append({"patient_id": patient_id, "voorschrijver_id": voorschrijver_id,
                                "voorschrijver_naam": naam, "status": "bijgewerkt"})
        except Exception as e:
            conn.rollback()
            resultaten.append({"patient_id": patient_id, "status": "mislukt", "fout": str(e)})
        finally:
            cur.close()
            conn.close()

    return JSONResponse(content={
        "totaal": len(resultaten),
        "bijgewerkt": len([r for r in resultaten if r["status"] == "bijgewerkt"]),
        "mislukt": len([r for r in resultaten if r["status"] == "mislukt"]),
        "unieke_voorschrijvers": len(voorschrijver_cache),
        "resultaten": resultaten,
    })


@app.get("/admin/voorschrijvers-koppelen", response_class=HTMLResponse)
async def admin_voorschrijvers_koppelen():
    """Uploadschermpje voor de twee routes hierboven — rapport genereren, dan (na controle) uitvoeren."""
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="nl"><head><meta charset="UTF-8">
<title>Voorschrijvers koppelen</title>
<style>
  body { font-family: 'DM Sans', Arial, sans-serif; max-width: 720px; margin: 40px auto; padding: 0 20px; color: #2c2c2c; }
  h1 { font-size: 22px; font-weight: 600; }
  h2 { font-size: 16px; font-weight: 600; margin-top: 0; }
  p { color: #555; line-height: 1.5; }
  .kaart { background: #fff; border: 1px solid #ddd; border-radius: 10px; padding: 20px; margin-top: 20px; }
  input[type=file] { display: block; margin: 12px 0; }
  button { padding: 10px 18px; background: #5a9898; color: white; border: none; border-radius: 8px;
           font-size: 14px; cursor: pointer; font-weight: 600; }
  button:disabled { background: #aac; cursor: not-allowed; }
  table { width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 13px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #eee; }
  th { background: #e8f4f4; }
  .ok { color: #2a9d5c; font-weight: 600; }
  .fout { color: #c0392b; font-weight: 600; }
  #samenvatting2 { font-weight: 600; margin-top: 16px; }
</style></head>
<body>
  <h1>Voorschrijvers koppelen</h1>

  <div class="kaart">
    <h2>Stap 1 — Rapport genereren</h2>
    <p>Upload het originele bestand (tabblad 'Export'). Wijzigt niets — download het rapport,
    controleer/corrigeer de kolom 'Actie', en ga daarna naar stap 2.</p>
    <input type="file" id="bestand1" accept=".xlsx">
    <button onclick="genereerRapport()" id="btn1">Rapport genereren &amp; downloaden</button>
    <div id="status1"></div>
  </div>

  <div class="kaart">
    <h2>Stap 2 — Uitvoeren</h2>
    <p>Upload het (gecontroleerde) rapport terug. Dit koppelt daadwerkelijk de voorschrijvers aan de patiënten.</p>
    <input type="file" id="bestand2" accept=".xlsx">
    <button onclick="voerUit()" id="btn2">Koppelingen uitvoeren</button>
    <div id="resultaat2"></div>
  </div>

<script>
async function genereerRapport() {
  const input = document.getElementById('bestand1');
  const btn = document.getElementById('btn1');
  const status = document.getElementById('status1');
  if (!input.files[0]) { alert('Kies eerst een bestand.'); return; }
  btn.disabled = true; btn.textContent = 'Bezig…';
  status.innerHTML = '';
  const formData = new FormData();
  formData.append('bestand', input.files[0]);
  try {
    const res = await fetch('/api/voorschrijvers-koppelen/rapport', { method: 'POST', body: formData });
    if (!res.ok) {
      const data = await res.json();
      status.innerHTML = '<p class="fout">Fout: ' + (data.fout || res.status) + '</p>';
      return;
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = 'voorschrijvers_koppelen_rapport.xlsx'; a.click();
    URL.revokeObjectURL(url);
    status.innerHTML = '<p class="ok">✓ Rapport gedownload — controleer de kolom \\'Actie\\' voor je naar stap 2 gaat.</p>';
  } catch(e) {
    status.innerHTML = '<p class="fout">Onverwachte fout: ' + e.message + '</p>';
  } finally {
    btn.disabled = false; btn.textContent = 'Rapport genereren & downloaden';
  }
}

async function voerUit() {
  const input = document.getElementById('bestand2');
  const btn = document.getElementById('btn2');
  const resultaat = document.getElementById('resultaat2');
  if (!input.files[0]) { alert('Kies eerst een bestand.'); return; }
  btn.disabled = true; btn.textContent = 'Bezig…';
  resultaat.innerHTML = '';
  const formData = new FormData();
  formData.append('bestand', input.files[0]);
  try {
    const res = await fetch('/api/voorschrijvers-koppelen/uitvoeren', { method: 'POST', body: formData });
    const data = await res.json();
    if (data.fout) {
      resultaat.innerHTML = '<p class="fout">Fout: ' + data.fout + '</p>';
      return;
    }
    let html = `<div id="samenvatting2">${data.bijgewerkt} bijgewerkt, ${data.mislukt} mislukt (van ${data.totaal} bevestigde rijen, ${data.unieke_voorschrijvers} unieke voorschrijvers)</div>`;
    html += '<table><tr><th>Patient ID</th><th>Status</th><th>Details</th></tr>';
    data.resultaten.forEach(r => {
      const klasse = r.status === 'bijgewerkt' ? 'ok' : 'fout';
      const details = r.status === 'bijgewerkt' ? `voorschrijver: ${r.voorschrijver_naam} (id ${r.voorschrijver_id})` : r.fout;
      html += `<tr><td>${r.patient_id ?? '—'}</td><td class="${klasse}">${r.status}</td><td>${details}</td></tr>`;
    });
    html += '</table>';
    resultaat.innerHTML = html;
  } catch(e) {
    resultaat.innerHTML = '<p class="fout">Onverwachte fout: ' + e.message + '</p>';
  } finally {
    btn.disabled = false; btn.textContent = 'Koppelingen uitvoeren';
  }
}
</script>
</body></html>""")


@app.get("/api/rapport/bsn-corruptie")
async def rapport_bsn_corruptie():
    """
    Rapport (wijzigt niets) dat zoekt naar het patroon dat bij Berkel-Post/
    Robben is gevonden: hetzelfde BSN gekoppeld aan twee patiënten met een
    duidelijk ANDERE achternaam. Een BSN is uniek per persoon — als twee
    overduidelijk verschillende mensen (andere achternaam) hetzelfde BSN
    delen, is dat geen toeval maar een teken van datacorruptie (bijv. bij
    een migratie), in tegenstelling tot 'gewone' dubbele patiënten (waar een
    gedeeld BSN júist normaal is, want dezelfde persoon — zie
    /api/rapport/dubbele-patienten voor dat scenario).
    """
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from io import BytesIO
    from collections import defaultdict

    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT p.id, p.email, p.voornaam, p.achternaam, p.geboortedatum, p.bsn,
                   p.telefoon, p.bijgewerkt_op,
                   (SELECT COUNT(*) FROM orders o WHERE o.patient_id = p.id) AS aantal_orders
            FROM patienten p
            WHERE p.bsn IS NOT NULL AND p.bsn <> ''
            ORDER BY p.bsn, p.id
        """)
        cols = ["id", "email", "voornaam", "achternaam", "geboortedatum", "bsn",
                "telefoon", "bijgewerkt_op", "aantal_orders"]
        patienten = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()

    per_bsn = defaultdict(list)
    for p in patienten:
        bsn_digits = "".join(ch for ch in (p["bsn"] or "") if ch.isdigit())
        if len(bsn_digits) == 9:
            per_bsn[bsn_digits].append(p)

    verdacht = []
    voor_info = []
    for bsn, leden in per_bsn.items():
        if len(leden) < 2:
            continue
        # Verschillende achternamen binnen dezelfde BSN-groep?
        achternamen_norm = set(_normaliseer_naam(l["achternaam"] or "") for l in leden)
        if len(achternamen_norm) > 1:
            verdacht.append((bsn, leden))
        else:
            voor_info.append((bsn, leden))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Mogelijke BSN-corruptie"
    headers = ["BSN", "Patient ID", "Naam", "Geboortedatum", "E-mail", "Telefoon",
               "Aantal orders", "Laatst bijgewerkt"]
    ws.append(headers)
    for cel in ws[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="C0392B")
        cel.alignment = Alignment(horizontal="left")

    lichte_fill = PatternFill("solid", fgColor="FDECEA")
    for i, (bsn, leden) in enumerate(sorted(verdacht, key=lambda t: t[0])):
        for p in leden:
            ws.append([
                bsn, p["id"], f'{p["voornaam"] or ""} {p["achternaam"] or ""}'.strip(),
                str(p["geboortedatum"]) if p["geboortedatum"] else "",
                p["email"] or "", p["telefoon"] or "", p["aantal_orders"],
                str(p["bijgewerkt_op"])[:16] if p["bijgewerkt_op"] else "",
            ])
            if i % 2 == 0:
                for cel in ws[ws.max_row]:
                    cel.fill = lichte_fill
    for kolom, breedte in zip("ABCDEFGH", [11, 10, 24, 13, 26, 14, 12, 16]):
        ws.column_dimensions[kolom].width = breedte
    for row in ws.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws.freeze_panes = "A2"

    # Tweede tabblad: de 'onschuldige' gevallen (zelfde BSN, zelfde achternaam
    # — gewone dubbele patiënten, geen corruptie) — ter referentie, niet de hoofdzaak.
    ws2 = wb.create_sheet("Ter info — zelfde achternaam")
    ws2.append(headers)
    for cel in ws2[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
    for bsn, leden in sorted(voor_info, key=lambda t: t[0]):
        for p in leden:
            ws2.append([
                bsn, p["id"], f'{p["voornaam"] or ""} {p["achternaam"] or ""}'.strip(),
                str(p["geboortedatum"]) if p["geboortedatum"] else "",
                p["email"] or "", p["telefoon"] or "", p["aantal_orders"],
                str(p["bijgewerkt_op"])[:16] if p["bijgewerkt_op"] else "",
            ])
    for kolom, breedte in zip("ABCDEFGH", [11, 10, 24, 13, 26, 14, 12, 16]):
        ws2.column_dimensions[kolom].width = breedte
    for row in ws2.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws2.freeze_panes = "A2"

    # Samenvatting
    ws3 = wb.create_sheet("Samenvatting")
    ws3.append(["Totaal patiënten met BSN", len(patienten)])
    ws3.append(["Aantal BSN's gedeeld door 2+ patiënten", len(verdacht) + len(voor_info)])
    ws3.append(["  waarvan met VERSCHILLENDE achternaam (waarschijnlijk corruptie)", len(verdacht)])
    ws3.append(["  waarvan met DEZELFDE achternaam (waarschijnlijk gewone dubbeling)", len(voor_info)])
    ws3.append(["Betrokken patiëntrijen bij mogelijke corruptie", sum(len(l) for _, l in verdacht)])
    for row in ws3.iter_rows():
        row[0].font = Font(name="Arial", bold=True)
        row[1].font = Font(name="Arial")
    ws3.column_dimensions["A"].width = 55
    ws3.column_dimensions["B"].width = 12

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=bsn_corruptie_rapport.xlsx"},
    )


@app.get("/api/rapport/patienten-met-voorschrijver")
async def rapport_patienten_met_voorschrijver():
    """
    Rapport (wijzigt niets): overzicht van patiënten die al een gekoppelde
    voorschrijver hebben (naam en/of AGB-code), zodat je kunt zien wat er nu
    daadwerkelijk in de database staat — en, via het tweede tabblad, wat er
    nog ontbreekt.
    """
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from io import BytesIO

    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT p.id, p.voornaam, p.achternaam, p.email, p.geboortedatum,
                   p.voorschrijver_datum, p.bijgewerkt_op,
                   v.naam, v.agb_code,
                   (SELECT COUNT(*) FROM orders o WHERE o.patient_id = p.id) AS aantal_orders
            FROM patienten p
            LEFT JOIN voorschrijvers v ON v.id = p.voorschrijver_id
            ORDER BY p.voorschrijver_id IS NULL, v.naam, p.achternaam
        """)
        cols = ["id", "voornaam", "achternaam", "email", "geboortedatum", "voorschrijver_datum",
                "bijgewerkt_op", "voorschrijver_naam", "voorschrijver_agb_code", "aantal_orders"]
        alle = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()

    met = [p for p in alle if p["voorschrijver_naam"] or p["voorschrijver_agb_code"]]
    zonder = [p for p in alle if not (p["voorschrijver_naam"] or p["voorschrijver_agb_code"])]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Met voorschrijver"
    headers = ["Patient ID", "Naam", "Geboortedatum", "E-mail", "Voorschrijver", "AGB-code",
               "Voorschrijver gekoppeld op", "Aantal orders", "Laatst bijgewerkt"]
    ws.append(headers)
    for cel in ws[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
        cel.alignment = Alignment(horizontal="left")

    for p in met:
        ws.append([
            p["id"], f'{p["voornaam"] or ""} {p["achternaam"] or ""}'.strip(),
            str(p["geboortedatum"]) if p["geboortedatum"] else "", p["email"] or "",
            p["voorschrijver_naam"] or "", p["voorschrijver_agb_code"] or "",
            str(p["voorschrijver_datum"])[:16] if p["voorschrijver_datum"] else "",
            p["aantal_orders"], str(p["bijgewerkt_op"])[:16] if p["bijgewerkt_op"] else "",
        ])
    for kolom, breedte in zip("ABCDEFGHI", [10, 24, 13, 26, 22, 11, 18, 12, 16]):
        ws.column_dimensions[kolom].width = breedte
    for row in ws.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws.freeze_panes = "A2"

    # Tweede tabblad: patiënten ZONDER voorschrijver — ter referentie
    ws2 = wb.create_sheet("Zonder voorschrijver")
    ws2.append(["Patient ID", "Naam", "Geboortedatum", "E-mail", "Aantal orders", "Laatst bijgewerkt"])
    for cel in ws2[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="9C9890")
        cel.alignment = Alignment(horizontal="left")
    for p in zonder:
        ws2.append([
            p["id"], f'{p["voornaam"] or ""} {p["achternaam"] or ""}'.strip(),
            str(p["geboortedatum"]) if p["geboortedatum"] else "", p["email"] or "",
            p["aantal_orders"], str(p["bijgewerkt_op"])[:16] if p["bijgewerkt_op"] else "",
        ])
    for kolom, breedte in zip("ABCDEF", [10, 24, 13, 26, 12, 16]):
        ws2.column_dimensions[kolom].width = breedte
    for row in ws2.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws2.freeze_panes = "A2"

    # Samenvatting
    ws3 = wb.create_sheet("Samenvatting")
    unieke_voorschrijvers = len(set(p["voorschrijver_naam"] for p in met if p["voorschrijver_naam"]))
    zonder_agb = len([p for p in met if p["voorschrijver_naam"] and not p["voorschrijver_agb_code"]])
    rijen = [
        ("Totaal patiënten", len(alle)),
        ("Met gekoppelde voorschrijver", len(met)),
        ("Zonder gekoppelde voorschrijver", len(zonder)),
        ("Percentage met voorschrijver", f"{round(len(met) / len(alle) * 100, 1) if alle else 0}%"),
        ("Unieke voorschrijvers (op naam)", unieke_voorschrijvers),
        ("  waarvan met voorschrijvernaam maar zonder AGB-code", zonder_agb),
    ]
    for label, waarde in rijen:
        ws3.append([label, waarde])
    for row in ws3.iter_rows():
        row[0].font = Font(name="Arial", bold=True)
        row[1].font = Font(name="Arial")
    ws3.column_dimensions["A"].width = 48
    ws3.column_dimensions["B"].width = 14

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=patienten_met_voorschrijver.xlsx"},
    )


@app.get("/api/rapport/voorschrijver-orders")
async def rapport_voorschrijver_orders(naam: str = "kopsky", formaat: str = "xlsx"):
    """
    Rapport (wijzigt niets): alle patiënten + hun bestellingen waarbij de
    voorschrijver (deel van de) naam `naam` heeft — standaard "kopsky" (Dr.
    Kopsky, hoofdletterongevoelig). Match op de voorschrijver van de ORDER
    zelf óf op de gekoppelde voorschrijver van de patiënt, zodat ook orders
    zonder eigen voorschrijver-koppeling meekomen.
      /api/rapport/voorschrijver-orders                -> Excel (Kopsky)
      /api/rapport/voorschrijver-orders?formaat=json   -> JSON, om te controleren
      /api/rapport/voorschrijver-orders?naam=andere    -> andere voorschrijver
    """
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})

    zoek = f"%{naam.strip()}%"
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT p.id, p.voornaam, p.achternaam, p.geboortedatum, p.email, p.telefoon,
                   p.adres, p.postcode, p.plaats,
                   o.wc_order_id, m.naam_smarthub, o.recept_datum, o.recept_geldig_tot,
                   o.smarthub_verstuurd, o.smarthub_verstuurd_op,
                   COALESCE(vo.naam, vp.naam) AS voorschrijver,
                   COALESCE(vo.agb_code, vp.agb_code) AS agb_code
            FROM patienten p
            JOIN orders o ON o.patient_id = p.id
            LEFT JOIN medicijnen m ON m.id = o.medicijn_id
            LEFT JOIN voorschrijvers vo ON vo.id = o.voorschrijver_id
            LEFT JOIN voorschrijvers vp ON vp.id = p.voorschrijver_id
            WHERE vo.naam ILIKE %s OR vp.naam ILIKE %s
            ORDER BY p.achternaam, p.voornaam, o.wc_order_id
        """, (zoek, zoek))
        cols = ["patient_id", "voornaam", "achternaam", "geboortedatum", "email", "telefoon",
                "adres", "postcode", "plaats", "wc_order_id", "medicijn", "recept_datum",
                "recept_geldig_tot", "smarthub_verstuurd", "smarthub_verstuurd_op",
                "voorschrijver", "agb_code"]
        rijen = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()

    if formaat == "json":
        return JSONResponse(content={"naam_filter": naam, "aantal_orders": len(rijen),
                                     "aantal_patienten": len({r["patient_id"] for r in rijen}),
                                     "rijen": [{k: (str(v) if v is not None and not isinstance(v, (int, bool)) else v)
                                                for k, v in r.items()} for r in rijen]})

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from io import BytesIO

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Patiënten en orders"
    headers = ["Patient ID", "Naam", "Geboortedatum", "E-mail", "Telefoon", "Adres", "Postcode",
               "Plaats", "Order #", "Medicijn", "Receptdatum", "Recept geldig tot",
               "Naar SmartHUB", "Voorschrijver", "AGB-code"]
    ws.append(headers)
    for cel in ws[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
        cel.alignment = Alignment(horizontal="left")
    for r in rijen:
        ws.append([
            r["patient_id"], f'{r["voornaam"] or ""} {r["achternaam"] or ""}'.strip(),
            str(r["geboortedatum"]) if r["geboortedatum"] else "", r["email"] or "",
            r["telefoon"] or "", r["adres"] or "", r["postcode"] or "", r["plaats"] or "",
            r["wc_order_id"], r["medicijn"] or "",
            str(r["recept_datum"]) if r["recept_datum"] else "",
            str(r["recept_geldig_tot"]) if r["recept_geldig_tot"] else "",
            "ja" if r["smarthub_verstuurd"] else "nee",
            r["voorschrijver"] or "", r["agb_code"] or "",
        ])
    for kolom, breedte in zip("ABCDEFGHIJKLMNO", [10, 24, 13, 28, 14, 24, 10, 16, 10, 38, 12, 14, 12, 22, 11]):
        ws.column_dimensions[kolom].width = breedte
    for row in ws.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=orders_voorschrijver_{naam.strip().lower() or 'alle'}.xlsx"},
    )


@app.get("/api/debug-tabel-structuur")
async def debug_tabel_structuur(tabel: str = "voorschrijvers"):
    """TIJDELIJK — toont de daadwerkelijke kolommen (naam, type, nullable) van een tabel."""
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = %s ORDER BY ordinal_position",
            (tabel,),
        )
        kolommen = [{"naam": r[0], "type": r[1], "nullable": r[2]} for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()
    return JSONResponse(content={"tabel": tabel, "kolommen": kolommen})


@app.post("/api/voorschrijvers-samenvoegen-handmatig")
async def voorschrijvers_samenvoegen_handmatig(request: Request):
    """
    Direct, gericht twee of meer bekende voorschrijver-ID's samenvoegen —
    voor als je de ID's al zeker weet (bijv. uit een rapport) en niet het
    hele bestand-upload-traject opnieuw wilt doorlopen. Body:
    {"hoofd_id": 555, "andere_ids": [166], "canonieke_naam": "R LIEBREGTS"}
    'canonieke_naam' is optioneel — zonder dat veld blijft de naam van de
    hoofdrij ongewijzigd.
    """
    body = await request.json()
    hoofd_id = body.get("hoofd_id")
    andere_ids = body.get("andere_ids") or []
    canonieke_naam = body.get("canonieke_naam")

    if not hoofd_id or not andere_ids:
        return JSONResponse(status_code=400, content={"fout": "hoofd_id en andere_ids (niet-leeg) zijn verplicht"})
    if hoofd_id in andere_ids:
        return JSONResponse(status_code=400, content={"fout": "hoofd_id mag niet ook in andere_ids staan"})

    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, naam, agb_code FROM voorschrijvers WHERE id = %s", (hoofd_id,))
        hoofd = cur.fetchone()
        if not hoofd:
            return JSONResponse(status_code=404, content={"fout": f"voorschrijver {hoofd_id} niet gevonden"})

        cur.execute("SELECT id, naam, agb_code FROM voorschrijvers WHERE id = ANY(%s)", (andere_ids,))
        andere = cur.fetchall()
        gevonden_ids = [r[0] for r in andere]
        ontbrekend = [i for i in andere_ids if i not in gevonden_ids]

        nieuwe_naam = canonieke_naam or hoofd[1]
        nieuwe_agb = hoofd[2] or next((r[2] for r in andere if r[2]), None)
        cur.execute("UPDATE orders SET voorschrijver_id = %s WHERE voorschrijver_id = ANY(%s)", (hoofd_id, gevonden_ids))
        orders_verplaatst = cur.rowcount
        cur.execute("UPDATE patienten SET voorschrijver_id = %s WHERE voorschrijver_id = ANY(%s)", (hoofd_id, gevonden_ids))
        verplaatst = cur.rowcount
        cur.execute("UPDATE voorschrijvers SET agb_code = NULL WHERE id = ANY(%s)", (gevonden_ids,))
        cur.execute("UPDATE voorschrijvers SET naam = %s, agb_code = COALESCE(%s, agb_code), bijgewerkt_op = NOW() WHERE id = %s",
                    (nieuwe_naam, nieuwe_agb, hoofd_id))
        cur.execute("DELETE FROM voorschrijvers WHERE id = ANY(%s)", (gevonden_ids,))
        conn.commit()

        return JSONResponse(content={
            "ok": True, "hoofd_id": hoofd_id, "naam": nieuwe_naam, "agb_code": nieuwe_agb,
            "verwijderde_ids": gevonden_ids, "niet_gevonden_ids": ontbrekend,
            "patienten_verplaatst": verplaatst, "orders_verplaatst": orders_verplaatst,
        })
    except Exception as e:
        conn.rollback()
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})
    finally:
        cur.close()
        conn.close()


@app.post("/api/voorschrijvers-dedupliceren/uitvoeren")
async def voorschrijvers_dedupliceren_uitvoeren(bestand: UploadFile = File(...)):
    """
    Voert de op tabblad 'Zelfde achternaam' bevestigde voorschrijver-
    samenvoegingen door. Groepeert de rijen op kolom B (Canonieke naam) —
    rijen met dezelfde canonieke naam zijn dezelfde persoon en worden
    samengevoegd; rijen met een eigen, andere canonieke naam blijven apart
    (hooguit de spelling wordt gelijkgetrokken).

    Per canonieke-naam-groep:
      - Zoek voor elke naam-variant (kolom C) de bijbehorende rij in onze
        eigen voorschrijvers-tabel (exacte naam-match). Een variant die
        alleen uit het AIS-bestand komt (nooit bij ons aangemaakt) heeft
        vaak geen eigen rij — die wordt overgeslagen, er is dan niets om
        samen te voegen.
      - 2+ gevonden rijen -> samenvoegen: de rij met de meeste gekoppelde
        patiënten wordt de hoofdrij (naam bijgewerkt naar de canonieke
        spelling, AGB-code aangevuld als die nog ontbrak), de andere
        rij(en) se patiënten.voorschrijver_id wordt omgezet naar de
        hoofdrij, en de nu lege rij(en) worden verwijderd.
      - 0-1 gevonden rijen -> geen samenvoeging nodig, alleen de spelling
        bijwerken naar de canonieke naam (als die afwijkt).
    """
    import openpyxl
    from io import BytesIO

    inhoud = await bestand.read()
    try:
        wb = openpyxl.load_workbook(BytesIO(inhoud), data_only=True)
    except Exception as e:
        return JSONResponse(status_code=400, content={"fout": f"Kon het bestand niet lezen: {e}"})

    if "Zelfde achternaam" not in wb.sheetnames:
        return JSONResponse(status_code=400, content={"fout": "Tabblad 'Zelfde achternaam' niet gevonden — is dit het juiste rapport?"})
    ws = wb["Zelfde achternaam"]

    from collections import defaultdict
    per_canoniek = defaultdict(list)
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not row[1] or not row[2]:
            continue
        canoniek, variant = str(row[1]).strip(), str(row[2]).strip()
        per_canoniek[canoniek].append(variant)

    resultaten = []
    for canoniek, varianten in per_canoniek.items():
        varianten = list(dict.fromkeys(varianten))  # dubbelen in het bestand zelf eruit, volgorde behouden
        conn = _pg_conn()
        cur = conn.cursor()
        try:
            gevonden = []
            niet_exact = []
            for variant in varianten:
                cur.execute(
                    "SELECT id, naam, agb_code, praktijk, email, telefoon, "
                    "(SELECT COUNT(*) FROM patienten p WHERE p.voorschrijver_id = voorschrijvers.id) AS aantal_patienten "
                    "FROM voorschrijvers WHERE naam = %s",
                    (variant,),
                )
                rij = cur.fetchone()
                if not rij:
                    # Terugval: spaties/hoofdletters-ongevoelig — vangt kleine
                    # tekstverschillen op die de exacte match zou missen.
                    cur.execute(
                        "SELECT id, naam, agb_code, praktijk, email, telefoon, "
                        "(SELECT COUNT(*) FROM patienten p WHERE p.voorschrijver_id = voorschrijvers.id) AS aantal_patienten "
                        "FROM voorschrijvers WHERE LOWER(TRIM(naam)) = LOWER(TRIM(%s))",
                        (variant,),
                    )
                    rij = cur.fetchone()
                    if rij:
                        niet_exact.append({"variant": variant, "gevonden_als": rij[1]})
                if rij:
                    gevonden.append({
                        "id": rij[0], "naam": rij[1], "agb_code": rij[2], "praktijk": rij[3],
                        "email": rij[4], "telefoon": rij[5], "aantal_patienten": rij[6],
                    })
            # Dubbele database-rijen (zelfde id via twee varianten gevonden) eruit
            gevonden = list({v["id"]: v for v in gevonden}.values())

            if not gevonden:
                resultaten.append({"canoniek": canoniek, "varianten": varianten, "status": "overgeslagen",
                                    "reden": "geen van de varianten bestaat als voorschrijver-rij in onze database"})
                conn.rollback(); cur.close(); conn.close()
                continue

            if len(gevonden) == 1:
                hoofd = gevonden[0]
                if hoofd["naam"] != canoniek:
                    cur.execute("UPDATE voorschrijvers SET naam = %s, bijgewerkt_op = NOW() WHERE id = %s",
                                (canoniek, hoofd["id"]))
                    conn.commit()
                    resultaten.append({"canoniek": canoniek, "varianten": varianten, "status": "naam bijgewerkt",
                                        "hoofd_id": hoofd["id"], "niet_exact": niet_exact})
                else:
                    resultaten.append({"canoniek": canoniek, "varianten": varianten, "status": "ongewijzigd (al correct)",
                                        "hoofd_id": hoofd["id"], "niet_exact": niet_exact})
                cur.close(); conn.close()
                continue

            # 2+ gevonden -> samenvoegen. Hoofdrij = de meeste gekoppelde patiënten.
            gevonden.sort(key=lambda v: (-v["aantal_patienten"], v["id"]))
            hoofd = gevonden[0]
            andere = gevonden[1:]
            andere_ids = [v["id"] for v in andere]

            nieuwe_agb = hoofd["agb_code"] or next((v["agb_code"] for v in andere if v["agb_code"]), None)

            # Volgorde is belangrijk: eerst alle verwijzingen ÉN de AGB-code
            # van de rijen die verdwijnen opruimen, pas dán de hoofdrij
            # bijwerken en de oude rijen verwijderen — anders wijst
            # 'orders' nog naar een rij die niet meer bestaat (foreign key),
            # of botsen twee rijen even kort op dezelfde AGB-code (unique).
            cur.execute("UPDATE orders SET voorschrijver_id = %s WHERE voorschrijver_id = ANY(%s)",
                        (hoofd["id"], andere_ids))
            verplaatste_orders = cur.rowcount
            cur.execute("UPDATE patienten SET voorschrijver_id = %s WHERE voorschrijver_id = ANY(%s)",
                        (hoofd["id"], andere_ids))
            verplaatste_patienten = cur.rowcount
            cur.execute("UPDATE voorschrijvers SET agb_code = NULL WHERE id = ANY(%s)", (andere_ids,))
            cur.execute(
                "UPDATE voorschrijvers SET naam = %s, agb_code = COALESCE(%s, agb_code), bijgewerkt_op = NOW() WHERE id = %s",
                (canoniek, nieuwe_agb, hoofd["id"]),
            )
            cur.execute("DELETE FROM voorschrijvers WHERE id = ANY(%s)", (andere_ids,))
            conn.commit()

            resultaten.append({
                "canoniek": canoniek, "varianten": varianten, "status": "samengevoegd",
                "hoofd_id": hoofd["id"], "verwijderde_ids": andere_ids, "agb_code": nieuwe_agb,
                "patienten_verplaatst": verplaatste_patienten, "orders_verplaatst": verplaatste_orders,
                "niet_exact": niet_exact,
            })
        except Exception as e:
            conn.rollback()
            resultaten.append({"canoniek": canoniek, "varianten": varianten, "status": "mislukt", "fout": str(e)})
        finally:
            cur.close()
            conn.close()

    return JSONResponse(content={
        "totaal_groepen": len(resultaten),
        "samengevoegd": len([r for r in resultaten if r["status"] == "samengevoegd"]),
        "naam_bijgewerkt": len([r for r in resultaten if r["status"] == "naam bijgewerkt"]),
        "ongewijzigd": len([r for r in resultaten if r["status"] == "ongewijzigd (al correct)"]),
        "overgeslagen": len([r for r in resultaten if r["status"] == "overgeslagen"]),
        "mislukt": len([r for r in resultaten if r["status"] == "mislukt"]),
        "resultaten": resultaten,
    })


@app.get("/admin/voorschrijvers-dedupliceren", response_class=HTMLResponse)
async def admin_voorschrijvers_dedupliceren():
    """Uploadschermpje voor /api/voorschrijvers-dedupliceren/uitvoeren."""
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="nl"><head><meta charset="UTF-8">
<title>Voorschrijvers dedupliceren</title>
<style>
  body { font-family: 'DM Sans', Arial, sans-serif; max-width: 760px; margin: 40px auto; padding: 0 20px; color: #2c2c2c; }
  h1 { font-size: 22px; font-weight: 600; }
  p { color: #555; line-height: 1.5; }
  .kaart { background: #fff; border: 1px solid #ddd; border-radius: 10px; padding: 20px; margin-top: 20px; }
  input[type=file] { display: block; margin: 12px 0; }
  button { padding: 10px 18px; background: #5a9898; color: white; border: none; border-radius: 8px;
           font-size: 14px; cursor: pointer; font-weight: 600; }
  button:disabled { background: #aac; cursor: not-allowed; }
  table { width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 13px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #eee; }
  th { background: #e8f4f4; }
  .ok { color: #2a9d5c; font-weight: 600; }
  .skip { color: #b8860b; font-weight: 600; }
  .fout { color: #c0392b; font-weight: 600; }
  #samenvatting { font-weight: 600; margin-top: 16px; }
</style></head>
<body>
  <h1>Voorschrijvers dedupliceren</h1>
  <p>Upload het gecontroleerde rapport (tabblad 'Zelfde achternaam' met ingevulde canonieke namen in kolom B).
  Dit voert de samenvoegingen direct door — er is geen aparte controlestap.</p>
  <div class="kaart">
    <input type="file" id="bestand" accept=".xlsx">
    <button onclick="voerUit()" id="btn">Samenvoegen uitvoeren</button>
    <div id="resultaat"></div>
  </div>
<script>
async function voerUit() {
  const input = document.getElementById('bestand');
  const btn = document.getElementById('btn');
  const resultaat = document.getElementById('resultaat');
  if (!input.files[0]) { alert('Kies eerst een bestand.'); return; }
  btn.disabled = true; btn.textContent = 'Bezig…';
  resultaat.innerHTML = '';
  const formData = new FormData();
  formData.append('bestand', input.files[0]);
  try {
    const res = await fetch('/api/voorschrijvers-dedupliceren/uitvoeren', { method: 'POST', body: formData });
    const data = await res.json();
    if (data.fout) {
      resultaat.innerHTML = '<p class="fout">Fout: ' + data.fout + '</p>';
      return;
    }
    let html = `<div id="samenvatting">${data.samengevoegd} samengevoegd, ${data.naam_bijgewerkt} naam bijgewerkt, ${data.ongewijzigd} al correct, ${data.overgeslagen} overgeslagen, ${data.mislukt} mislukt (${data.totaal_groepen} canonieke namen totaal)</div>`;
    html += '<table><tr><th>Canonieke naam</th><th>Status</th><th>Details</th></tr>';
    data.resultaten.forEach(r => {
      let klasse = r.status === 'samengevoegd' || r.status === 'naam bijgewerkt' ? 'ok' : (r.status.includes('overgeslagen') || r.status.includes('ongewijzigd') ? 'skip' : 'fout');
      let details = '';
      if (r.status === 'samengevoegd') {
        details = `hoofd-id: ${r.hoofd_id}, verwijderd: ${r.verwijderde_ids.join(', ')}, AGB: ${r.agb_code || '—'}, patiënten verplaatst: ${r.patienten_verplaatst}`;
      } else if (r.status === 'naam bijgewerkt') {
        details = `hoofd-id: ${r.hoofd_id}`;
      } else if (r.status === 'mislukt') {
        details = r.fout;
      } else {
        details = r.reden || '';
      }
      html += `<tr><td>${r.canoniek}</td><td class="${klasse}">${r.status}</td><td>${details}</td></tr>`;
    });
    html += '</table>';
    resultaat.innerHTML = html;
  } catch(e) {
    resultaat.innerHTML = '<p class="fout">Onverwachte fout: ' + e.message + '</p>';
  } finally {
    btn.disabled = false; btn.textContent = 'Samenvoegen uitvoeren';
  }
}
</script>
</body></html>""")


@app.get("/api/rapport/voorschrijvers-dedupliceren")
async def rapport_voorschrijvers_dedupliceren():
    """
    Rapport (wijzigt niets): zoekt in de ACTUELE voorschrijvers-tabel naar
    mogelijke dubbelingen — dezelfde kern-achternaam (na verwijderen van
    punten/streepjes/tussenvoegsels) met andere voorletters, plus een apart
    tabblad met alleen-gelijkende (mogelijke tikfout) achternamen.

    Zelfde aanpak/detectielogica als het eerdere handmatige rapport
    (patienten_met_voorschrijver.xlsx + AIS-export samengevoegd), nu als
    vaste route rechtstreeks op de database — dus herhaalbaar zonder
    bestanden te hoeven exporteren/uploaden, bijvoorbeeld na een
    samenvoeg-ronde om te zien wat er nog overblijft.

    Vul kolom B ('Canonieke naam') in en upload het resultaat naar
    /api/voorschrijvers-dedupliceren/uitvoeren om te bevestigen — exact
    dezelfde vervolgstap als eerder.
    """
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from io import BytesIO
    from collections import defaultdict
    from rapidfuzz import fuzz
    import unicodedata as _ud
    import re

    def _normaliseer(s):
        s = _ud.normalize('NFD', s or '')
        s = ''.join(c for c in s if _ud.category(c) != 'Mn')
        return s.lower().strip()

    def _splits_naam(naam):
        delen = naam.split(None, 1)
        return (delen[0], delen[1]) if len(delen) == 2 else ("", naam)

    def _kern_achternaam(achternaam):
        n = _normaliseer(achternaam)
        n = re.sub(r'[.\-]', ' ', n)
        n = re.sub(r'\b(van der|van den|van de|van|de|den|der|het|\'t)\b', ' ', n)
        return re.sub(r'\s+', ' ', n).strip()

    def _kern_voorletters(voorletters):
        return re.sub(r'[^a-z]', '', _normaliseer(voorletters))

    def _voorletters_verenigbaar(a, b):
        ka, kb = _kern_voorletters(a), _kern_voorletters(b)
        if not ka or not kb:
            return True
        return ka.startswith(kb) or kb.startswith(ka)

    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT v.id, v.naam, v.agb_code,
                   (SELECT COUNT(*) FROM patienten p WHERE p.voorschrijver_id = v.id) AS aantal_patienten
            FROM voorschrijvers v
            ORDER BY v.naam
        """)
        voorschrijvers = [{"id": r[0], "naam": r[1], "agb_code": r[2], "aantal_patienten": r[3]} for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()

    per_naam = {v["naam"]: v for v in voorschrijvers}  # naam is uniek (zie _zoek_of_maak_voorschrijver)
    unieke_namen = list(per_naam.keys())

    per_kern = defaultdict(list)
    for naam in unieke_namen:
        _, achternaam = _splits_naam(naam)
        per_kern[_kern_achternaam(achternaam)].append(naam)
    groep1 = {k: v for k, v in per_kern.items() if len(v) > 1}

    gezien = set(n for namen in groep1.values() for n in namen)
    data = [(naam, _splits_naam(naam)[1]) for naam in unieke_namen]
    paren = []
    for i in range(len(data)):
        for j in range(i + 1, len(data)):
            naam_a, ach_a = data[i]
            naam_b, ach_b = data[j]
            if naam_a in gezien and naam_b in gezien:
                continue
            ka, kb = _kern_achternaam(ach_a), _kern_achternaam(ach_b)
            if not ka or not kb or ka == kb:
                continue
            score = fuzz.ratio(ka, kb)
            if score >= 75:
                paren.append((score, naam_a, naam_b))
    paren.sort(key=lambda t: -t[0])

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Zelfde achternaam"
    headers = ["Groep", "Canonieke naam (invullen)", "Naam-variant", "Voorletters verenigbaar?",
               "AGB-code bekend", "Aantal patiënten", "Voorschrijver-ID"]
    ws.append(headers)
    for cel in ws[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
        cel.alignment = Alignment(horizontal="left")

    groep_nr = 0
    lichte_fill = PatternFill("solid", fgColor="E8F4F4")
    for kern, namen in sorted(groep1.items(), key=lambda kv: -sum(per_naam[n]["aantal_patienten"] for n in kv[1])):
        groep_nr += 1
        namen_gesorteerd = sorted(namen, key=lambda n: -per_naam[n]["aantal_patienten"])
        hoofd = namen_gesorteerd[0]
        alle_verenigbaar = all(_voorletters_verenigbaar(hoofd, n) for n in namen_gesorteerd[1:])
        for i, naam in enumerate(namen_gesorteerd):
            v = per_naam[naam]
            ws.append([
                groep_nr,
                hoofd if (alle_verenigbaar and i == 0) else "",
                naam,
                "Ja" if _voorletters_verenigbaar(hoofd, naam) else "Twijfel — controleer",
                v["agb_code"] or "",
                v["aantal_patienten"],
                v["id"],
            ])
            if groep_nr % 2 == 0:
                for cel in ws[ws.max_row]:
                    cel.fill = lichte_fill
    for kolom, breedte in zip("ABCDEFG", [7, 26, 22, 20, 16, 14, 12]):
        ws.column_dimensions[kolom].width = breedte
    for row in ws.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws.freeze_panes = "A2"

    ws2 = wb.create_sheet("Gelijkende achternaam")
    ws2.append(["Score", "Naam A", "Naam B", "Zelfde persoon (Ja/Nee)", "AGB A", "AGB B"])
    for cel in ws2[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="854F0B")
        cel.alignment = Alignment(horizontal="left")
    for score, a, b in paren:
        ws2.append([round(score), a, b, "", per_naam[a]["agb_code"] or "", per_naam[b]["agb_code"] or ""])
    for kolom, breedte in zip("ABCDEF", [8, 24, 24, 22, 14, 14]):
        ws2.column_dimensions[kolom].width = breedte
    for row in ws2.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws2.freeze_panes = "A2"

    ws3 = wb.create_sheet("Samenvatting")
    ws3.append(["Totaal voorschrijvers", len(voorschrijvers)])
    ws3.append(["Groepen met zelfde kern-achternaam", len(groep1)])
    ws3.append(["  betrokken namen", sum(len(v) for v in groep1.values())])
    ws3.append(["Mogelijke tikfout-paren (tabblad 2)", len(paren)])
    for row in ws3.iter_rows():
        row[0].font = Font(name="Arial", bold=True)
        row[1].font = Font(name="Arial")
    ws3.column_dimensions["A"].width = 40
    ws3.column_dimensions["B"].width = 12

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=voorschrijvers_dedupliceren.xlsx"},
    )


@app.get("/api/debug-zoek-voorschrijver")
async def debug_zoek_voorschrijver(fragment: str):
    """TIJDELIJK — zoekt voorschrijvers waarvan de naam 'fragment' bevat, en
    toont de RUWE repr() van de naam (zodat onzichtbare tekens, zoals een
    speciale spatie, zichtbaar worden in plaats van gewoon een spatie te lijken)."""
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT id, naam, agb_code, "
            "(SELECT COUNT(*) FROM patienten p WHERE p.voorschrijver_id = voorschrijvers.id) AS aantal_patienten "
            "FROM voorschrijvers WHERE naam ILIKE %s ORDER BY naam",
            (f"%{fragment}%",),
        )
        resultaten = [
            {"id": r[0], "naam_repr": repr(r[1]), "lengte": len(r[1]), "agb_code": r[2], "aantal_patienten": r[3]}
            for r in cur.fetchall()
        ]
    finally:
        cur.close()
        conn.close()
    return JSONResponse(content={"fragment": fragment, "aantal": len(resultaten), "resultaten": resultaten})


@app.get("/api/statistieken/voorschrijvers")
async def statistieken_voorschrijvers():
    """Telt hoeveel patiënten er zijn en hoeveel daarvan een gekoppelde voorschrijver hebben."""
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT COUNT(*) FROM patienten")
        totaal = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM patienten WHERE voorschrijver_id IS NOT NULL")
        met_voorschrijver = cur.fetchone()[0]
    finally:
        cur.close()
        conn.close()
    return JSONResponse(content={
        "totaal_patienten": totaal,
        "met_voorschrijver": met_voorschrijver,
        "zonder_voorschrijver": totaal - met_voorschrijver,
        "percentage_met_voorschrijver": round(met_voorschrijver / totaal * 100, 1) if totaal else 0,
    })


@app.get("/api/rapport/dubbele-patienten")
async def rapport_dubbele_patienten():
    """
    Rapport (puur ter inzage — wijzigt niets) van patiënten die vermoedelijk
    dezelfde persoon zijn onder verschillende e-mailadressen.

    Oorzaak: _zoek_of_maak_patient() hierboven matcht uitsluitend op exact
    e-mailadres. Een patiënt zonder eigen e-mailadres krijgt bij elke nieuwe
    order een net iets ander (zelf ingevuld) adres en dus telkens een nieuwe
    rij in 'patienten', ook al bestaat er al een dossier met dezelfde BSN of
    naam+geboortedatum.

    Groepeert op:
      - exact BSN (sterkste signaal, als 9 cijfers aanwezig), of anders
      - geboortedatum + genormaliseerde achternaam (dezelfde normalisatie als
        elders in de patiëntherkenning: _normaliseer_naam)
    Groepen van 3+ varianten die via een keten verbonden zijn (bijv. A+B delen
    een BSN, B+C delen alleen naam+geboortedatum) komen in dezelfde groep.
    Alleen groepen met 2 of meer patiënten worden opgenomen — dit rapport
    verandert niets aan de database, dat is een aparte, latere stap.
    """
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from io import BytesIO

    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT p.id, p.email, p.voornaam, p.achternaam, p.geboortedatum, p.bsn,
                   p.telefoon, p.adres, p.postcode, p.plaats, p.aangemaakt_op,
                   (SELECT COUNT(*) FROM orders o WHERE o.patient_id = p.id) AS aantal_orders
            FROM patienten p
            ORDER BY p.id
        """)
        cols = ["id", "email", "voornaam", "achternaam", "geboortedatum", "bsn", "telefoon",
                "adres", "postcode", "plaats", "aangemaakt_op", "aantal_orders"]
        patienten = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()

    # Union-find: koppelt patiënten die via BSN ÓF naam+geboortedatum met
    # elkaar verbonden zijn, ook via een keten van meerdere varianten.
    parent = {p["id"]: p["id"] for p in patienten}

    def _vind(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _voeg_samen(a, b):
        ra, rb = _vind(a), _vind(b)
        if ra != rb:
            parent[ra] = rb

    bsn_groepen, naam_groepen = {}, {}
    for p in patienten:
        bsn_digits = "".join(ch for ch in (p["bsn"] or "") if ch.isdigit())
        if len(bsn_digits) == 9:
            bsn_groepen.setdefault(bsn_digits, []).append(p["id"])
        if p["geboortedatum"] and p["achternaam"]:
            sleutel = (str(p["geboortedatum"]), _normaliseer_naam(p["achternaam"]))
            naam_groepen.setdefault(sleutel, []).append(p["id"])

    redenen = {}
    for ids in bsn_groepen.values():
        if len(ids) >= 2:
            for pid in ids:
                _voeg_samen(pid, ids[0])
                redenen.setdefault(pid, set()).add("BSN")
    for ids in naam_groepen.values():
        if len(ids) >= 2:
            for pid in ids:
                _voeg_samen(pid, ids[0])
                redenen.setdefault(pid, set()).add("Naam + geboortedatum")

    groepen = {}
    for p in patienten:
        groepen.setdefault(_vind(p["id"]), []).append(p)
    groepen = {root: leden for root, leden in groepen.items() if len(leden) >= 2}

    # --- Excel opbouwen ---
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Mogelijke dubbelingen"

    headers = ["Groep", "Patient ID", "Voornaam", "Achternaam", "Geboortedatum", "BSN",
               "E-mail", "Telefoon", "Adres", "Postcode", "Plaats", "Aantal orders",
               "Aangemaakt op", "Match-reden"]
    ws.append(headers)
    for cel in ws[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
        cel.alignment = Alignment(horizontal="left")

    lichte_fill = PatternFill("solid", fgColor="E8F4F4")
    groep_nr = 0
    for root, leden in sorted(groepen.items(), key=lambda kv: -len(kv[1])):
        groep_nr += 1
        for p in sorted(leden, key=lambda p: -p["aantal_orders"]):
            reden = " + ".join(sorted(redenen.get(p["id"], []))) or "—"
            ws.append([
                groep_nr, p["id"], p["voornaam"] or "", p["achternaam"] or "",
                str(p["geboortedatum"]) if p["geboortedatum"] else "",
                p["bsn"] or "", p["email"] or "", p["telefoon"] or "",
                p["adres"] or "", p["postcode"] or "", p["plaats"] or "",
                p["aantal_orders"], str(p["aangemaakt_op"])[:16] if p["aangemaakt_op"] else "",
                reden,
            ])
            if groep_nr % 2 == 0:
                for cel in ws[ws.max_row]:
                    cel.fill = lichte_fill

    for kolom, breedte in zip("ABCDEFGHIJKLMN", [7, 10, 14, 16, 13, 11, 26, 13, 22, 10, 14, 12, 15, 22]):
        ws.column_dimensions[kolom].width = breedte
    for row in ws.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws.freeze_panes = "A2"

    # Tweede tabblad: korte samenvatting, zodat meteen duidelijk is hoe groot
    # het probleem is zonder de hele lijst door te hoeven scrollen.
    placeholder_domeinen = ("@farmamed.nl", "@apotheekwoerden.nl")
    placeholder_patienten = [
        p for p in patienten
        if not (p["email"] or "").strip()
        or (p["email"] or "").strip().lower().endswith(placeholder_domeinen)
    ]

    ws2 = wb.create_sheet("Samenvatting")
    totaal_dubbel_rijen = sum(len(l) for l in groepen.values())
    samen_rijen = [
        ("Totaal patiënten in database", len(patienten)),
        ("Aantal gevonden groepen", len(groepen)),
        ("Totaal betrokken patiëntrijen", totaal_dubbel_rijen),
        ("Naar schatting samen te voegen (rijen − groepen)", totaal_dubbel_rijen - len(groepen)),
        ("Patiënten zonder eigen e-mailadres (leeg of @farmamed.nl/@apotheekwoerden.nl)", len(placeholder_patienten)),
    ]
    for label, waarde in samen_rijen:
        ws2.append([label, waarde])
    for cel in ws2["A"]:
        cel.font = Font(name="Arial", bold=True)
    for row in ws2.iter_rows():
        for cel in row:
            if cel.column_letter != "A":
                cel.font = Font(name="Arial")
    ws2.column_dimensions["A"].width = 42
    ws2.column_dimensions["B"].width = 12

    # Derde tabblad: patiënten zonder eigen e-mailadres (leeg, of een eigen
    # @farmamed.nl/@apotheekwoerden.nl-placeholder) — dit zijn precies de
    # rijen waar bij een volgende order een nieuwe, net-iets-andere placeholder
    # ontstaat en dus een verkapte dubbeling van een ander dossier kan zijn.
    ws3 = wb.create_sheet("Placeholder e-mails")
    ws3.append(headers[1:])  # zelfde kolommen als hoofdtabblad, zonder 'Groep'
    for cel in ws3[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
        cel.alignment = Alignment(horizontal="left")

    # (placeholder_patienten is hierboven al berekend, voor de samenvatting)
    for p in sorted(placeholder_patienten, key=lambda p: (p["achternaam"] or "").lower()):
        reden = " + ".join(sorted(redenen.get(p["id"], []))) or "—"
        ws3.append([
            p["id"], p["voornaam"] or "", p["achternaam"] or "",
            str(p["geboortedatum"]) if p["geboortedatum"] else "",
            p["bsn"] or "", p["email"] or "(leeg)", p["telefoon"] or "",
            p["adres"] or "", p["postcode"] or "", p["plaats"] or "",
            p["aantal_orders"], str(p["aangemaakt_op"])[:16] if p["aangemaakt_op"] else "",
            reden,
        ])
    for kolom, breedte in zip("ABCDEFGHIJKLM", [10, 14, 16, 13, 11, 26, 13, 22, 10, 14, 12, 15, 22]):
        ws3.column_dimensions[kolom].width = breedte
    for row in ws3.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws3.freeze_panes = "A2"

    # Vierde tabblad: voor elke placeholder-e-mail-patiënt, de best passende
    # kandidaat ONDER de patiënten mét een eigen e-mailadres — op BSN,
    # geboortedatum, naam (fuzzy) en adres (alleen als extra ondersteunend
    # signaal, nooit als enige reden: een adres wordt vaak door een heel
    # gezin gedeeld). Zelfde rapidfuzz-bibliotheek en aanpak als de bestaande
    # patiëntherkenning in _zoek_patient_kandidaten, nu toegepast tussen twee
    # database-rijen in plaats van tussen een e-mail/recept en de database.
    from rapidfuzz import fuzz

    _placeholder_ids = {p["id"] for p in placeholder_patienten}
    echte_email_patienten = [p for p in patienten if p["id"] not in _placeholder_ids]

    def _match_score(p, q):
        score = 0
        redenen = []

        p_bsn = "".join(ch for ch in (p["bsn"] or "") if ch.isdigit())
        q_bsn = "".join(ch for ch in (q["bsn"] or "") if ch.isdigit())
        if len(p_bsn) == 9 and p_bsn == q_bsn:
            score = max(score, 99)
            redenen.append("BSN")

        p_gbd = _normaliseer_geboortedatum(str(p["geboortedatum"]) if p["geboortedatum"] else "")
        q_gbd = _normaliseer_geboortedatum(str(q["geboortedatum"]) if q["geboortedatum"] else "")
        if p_gbd and p_gbd == q_gbd:
            score = max(score, 93)
            redenen.append("Geboortedatum")

        p_naam = _normaliseer_naam(f'{p["voornaam"] or ""} {p["achternaam"] or ""}'.strip())
        q_naam = _normaliseer_naam(f'{q["voornaam"] or ""} {q["achternaam"] or ""}'.strip())
        if p_naam and q_naam:
            naam_score = max(fuzz.token_set_ratio(p_naam, q_naam), fuzz.token_sort_ratio(p_naam, q_naam))
            if naam_score >= 85:
                score = max(score, naam_score)
                redenen.append(f"Naam ({round(naam_score)}%)")

        p_adres = _normaliseer_naam(f'{p["adres"] or ""} {p["postcode"] or ""}'.strip())
        q_adres = _normaliseer_naam(f'{q["adres"] or ""} {q["postcode"] or ""}'.strip())
        if p_adres and q_adres and score > 0:
            adres_score = fuzz.token_set_ratio(p_adres, q_adres)
            if adres_score >= 85:
                score = min(99, score + 5)
                redenen.append(f"Adres ({round(adres_score)}%, ondersteunend)")

        return score, redenen

    ws4 = wb.create_sheet("Placeholder → kandidaat")
    ws4_headers = [
        "Score", "Match-redenen",
        "Placeholder ID", "Placeholder naam", "Placeholder geboortedatum", "Placeholder BSN",
        "Placeholder adres", "Placeholder orders",
        "Kandidaat ID", "Kandidaat naam", "Kandidaat e-mail", "Kandidaat geboortedatum",
        "Kandidaat BSN", "Kandidaat adres", "Kandidaat orders",
    ]
    ws4.append(ws4_headers)
    for cel in ws4[1]:
        cel.font = Font(name="Arial", bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="5A9898")
        cel.alignment = Alignment(horizontal="left")

    matches_gevonden = []
    for p in placeholder_patienten:
        beste, beste_score, beste_redenen = None, 0, []
        for q in echte_email_patienten:
            score, redenen = _match_score(p, q)
            if score > beste_score:
                beste, beste_score, beste_redenen = q, score, redenen
        if beste and beste_score >= 60:
            matches_gevonden.append((beste_score, beste_redenen, p, beste))

    for score, redenen, p, q in sorted(matches_gevonden, key=lambda t: -t[0]):
        ws4.append([
            score, " + ".join(redenen),
            p["id"], f'{p["voornaam"] or ""} {p["achternaam"] or ""}'.strip(),
            str(p["geboortedatum"]) if p["geboortedatum"] else "", p["bsn"] or "",
            f'{p["adres"] or ""} {p["postcode"] or ""}'.strip(), p["aantal_orders"],
            q["id"], f'{q["voornaam"] or ""} {q["achternaam"] or ""}'.strip(), q["email"] or "",
            str(q["geboortedatum"]) if q["geboortedatum"] else "", q["bsn"] or "",
            f'{q["adres"] or ""} {q["postcode"] or ""}'.strip(), q["aantal_orders"],
        ])
    for kolom, breedte in zip(
        "ABCDEFGHIJKLMNO",
        [7, 28, 12, 20, 16, 11, 24, 8, 12, 20, 26, 16, 11, 24, 8]
    ):
        ws4.column_dimensions[kolom].width = breedte
    for row in ws4.iter_rows(min_row=2):
        for cel in row:
            cel.font = Font(name="Arial", size=10)
    ws4.freeze_panes = "A2"

    # Aantal in de samenvatting erbij (na berekening, dus los toegevoegd)
    ws2.append(["Placeholder-patiënten met een gevonden kandidaat (score ≥ 60)", len(matches_gevonden)])
    ws2.append(["Placeholder-patiënten zonder duidelijke kandidaat", len(placeholder_patienten) - len(matches_gevonden)])
    for row in ws2.iter_rows(min_row=ws2.max_row - 1):
        row[0].font = Font(name="Arial", bold=True)
        row[1].font = Font(name="Arial")

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)

    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=dubbele_patienten_rapport.xlsx"},
    )


@app.post("/api/order-status")
async def update_order_status(request: Request):
    """Werkt WooCommerce orderstatus bij na beslissing apotheker."""
    body = await request.json()
    order_id = body.get("order_id")
    status = body.get("status", "completed")

    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    try:
        resp = http_requests.put(
            f"{wc_url}/wp-json/wc/v3/orders/{order_id}",
            headers=_wc_auth(wc_key, wc_secret),
            json={"status": status},
            timeout=15,
        )
        return JSONResponse(content={"ok": resp.status_code == 200})
    except Exception as e:
        return JSONResponse(content={"fout": str(e)})


# ------------------------------------------------------------------
# Bulk: lijst ordernummers op 'afgehandeld' (completed) zetten
# ------------------------------------------------------------------

# Statussen waarvan we een order WEL naar 'completed' zetten. Alles anders
# (al afgehandeld, geannuleerd, terugbetaald, mislukt, prullenbak) laten we
# bewust staan en melden we terug, zodat een typfout in de lijst niets sloopt.
_BULK_AFHANDELBARE_STATUSSEN = {"processing", "pending", "on-hold"}


@app.post("/api/orders-afhandelen")
async def orders_afhandelen(request: Request):
    """
    Zet een lijst WooCommerce-orders op 'afgehandeld' (completed).
    Body: {"ordernummers": [4053, ...], "uitvoeren": false}
      uitvoeren=false (standaard) -> alleen controleren: toont per order de
                                     huidige status, wijzigt NIETS.
      uitvoeren=true              -> zet de afhandelbare orders echt op completed.
    De pagina /orders-afhandelen roept dit in stukjes van 10 aan.
    """
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not (wc_url and wc_key and wc_secret):
        return JSONResponse(status_code=500, content={"fout": "WooCommerce niet geconfigureerd"})

    body = await request.json()
    uitvoeren = bool(body.get("uitvoeren"))
    nummers = []
    for n in body.get("ordernummers", []):
        try:
            n = int(str(n).strip())
        except ValueError:
            continue
        if n not in nummers:
            nummers.append(n)

    resultaten = []
    for n in nummers:
        r = {"order": n, "naam": "", "status_voor": "", "actie": "", "ok": False}
        try:
            resp = http_requests.get(f"{wc_url}/wp-json/wc/v3/orders/{n}",
                                     headers=_wc_auth(wc_key, wc_secret), timeout=15)
            if resp.status_code == 404:
                r["actie"] = "niet gevonden"
            elif resp.status_code != 200:
                r["actie"] = f"fout bij ophalen: HTTP {resp.status_code}"
            else:
                o = resp.json()
                b = o.get("billing", {})
                r["naam"] = f'{b.get("first_name", "")} {b.get("last_name", "")}'.strip()
                r["status_voor"] = o.get("status", "")
                if r["status_voor"] == "completed":
                    r["actie"] = "al afgehandeld"; r["ok"] = True
                elif r["status_voor"] not in _BULK_AFHANDELBARE_STATUSSEN:
                    r["actie"] = f'overgeslagen (status "{r["status_voor"]}")'
                elif not uitvoeren:
                    r["actie"] = "wordt afgehandeld"; r["ok"] = True
                else:
                    put = http_requests.put(f"{wc_url}/wp-json/wc/v3/orders/{n}",
                                            headers=_wc_auth(wc_key, wc_secret),
                                            json={"status": "completed"}, timeout=30)
                    if put.status_code == 200:
                        r["actie"] = "afgehandeld"; r["ok"] = True
                    else:
                        try: det = put.json().get("message", put.text[:150])
                        except Exception: det = put.text[:150]
                        r["actie"] = f"mislukt: HTTP {put.status_code} {det}"
                        # Een fatale fout in een WordPress-plugin kan NA het opslaan van de
                        # status optreden: dan staat de order wél op completed. Opnieuw nalezen.
                        try:
                            na = http_requests.get(f"{wc_url}/wp-json/wc/v3/orders/{n}",
                                                   headers=_wc_auth(wc_key, wc_secret), timeout=15)
                            if na.status_code == 200:
                                r["status_na"] = na.json().get("status", "")
                                if r["status_na"] == "completed":
                                    r["actie"] = f"afgehandeld, maar WooCommerce gaf HTTP {put.status_code} (plugin-fout na opslaan)"
                                    r["ok"] = True
                                else:
                                    r["actie"] += f' — status blijft "{r["status_na"]}"'
                        except Exception:
                            pass
        except Exception as e:
            r["actie"] = f"fout: {e}"
        resultaten.append(r)
    return JSONResponse(content={"uitgevoerd": uitvoeren, "resultaten": resultaten})


@app.get("/orders-afhandelen", response_class=HTMLResponse)
async def orders_afhandelen_pagina():
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="nl"><head><meta charset="UTF-8"><title>Farmamed — Orders afhandelen</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:860px;margin:24px auto;padding:0 16px;color:#2c3e50}
 textarea{width:100%;height:160px;font-family:monospace;padding:8px;box-sizing:border-box}
 button{padding:8px 16px;border:0;border-radius:8px;background:#2a7f7f;color:#fff;cursor:pointer;margin-right:8px}
 button:disabled{opacity:.4;cursor:default} button.rood{background:#c0392b}
 table{border-collapse:collapse;width:100%;margin-top:14px;font-size:13px}
 td,th{border-bottom:1px solid #dde8e8;padding:6px 8px;text-align:left}
 .ok{color:#27ae60}.nee{color:#c0392b}.mid{color:#e67e22}
</style></head><body>
<h2>Orders afhandelen (completed)</h2>
<p>Plak ordernummers (één per regel, of gescheiden door spaties/komma's). Eerst <b>Controleren</b>: dat wijzigt niets.</p>
<textarea id="inv" placeholder="4053&#10;4056&#10;..."></textarea><br><br>
<button id="bc" onclick="run(false)">1. Controleren</button>
<button id="bu" class="rood" onclick="run(true)" disabled>2. Afhandelen</button>
<span id="st"></span>
<table id="tb"></table>
<script>
let laatste = "";
function nummers(){ return [...new Set((document.getElementById('inv').value.match(/\\d{3,6}/g)||[]))]; }
async function run(uitvoeren){
  const nrs = nummers(); if(!nrs.length) return;
  if(uitvoeren && !confirm(nrs.length+" orders op 'afgehandeld' zetten?")) return;
  document.getElementById('bc').disabled = document.getElementById('bu').disabled = true;
  const tb = document.getElementById('tb');
  tb.innerHTML = '<tr><th>Order</th><th>Klant</th><th>Status nu</th><th>Resultaat</th></tr>';
  let tel = {ok:0, rest:0};
  for(let i=0;i<nrs.length;i+=10){
    document.getElementById('st').textContent = (uitvoeren?'Bezig: ':'Controleren: ')+Math.min(i+10,nrs.length)+' / '+nrs.length;
    const res = await fetch('/api/orders-afhandelen',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({ordernummers:nrs.slice(i,i+10),uitvoeren})});
    const d = await res.json();
    (d.resultaten||[]).forEach(r=>{
      r.ok?tel.ok++:tel.rest++;
      const cls = r.ok?'ok':(r.actie.startsWith('overgeslagen')?'mid':'nee');
      tb.insertAdjacentHTML('beforeend',`<tr><td>${r.order}</td><td>${r.naam}</td><td>${r.status_voor}</td><td class="${cls}">${r.actie}</td></tr>`);
    });
    if(d.fout){ document.getElementById('st').textContent = d.fout; break; }
  }
  document.getElementById('st').textContent = (uitvoeren?'Klaar: ':'Gecontroleerd: ')+tel.ok+' in orde/afgehandeld, '+tel.rest+' niet';
  laatste = nrs.join(',');
  document.getElementById('bc').disabled = false;
  document.getElementById('bu').disabled = uitvoeren;
}
document.getElementById('inv').addEventListener('input',()=>{document.getElementById('bu').disabled=true;});
</script></body></html>""")


# ------------------------------------------------------------------
# E-mail pagina en IMAP endpoints
# ------------------------------------------------------------------

# =====================================================================
# ZORGMAIL (EDI) — inbox via het ZorgMail SOAP 1.2 MTOM webservice
# =====================================================================
# Stroom: List → Retrieve → OPSLAAN in PostgreSQL → pas daarná Delete.
# (De ZorgMail-inbox is een wachtrij, geen opslag: berichten moeten direct na
# het ophalen verwijderd worden — daarom wordt een bericht nooit verwijderd
# voordat het aantoonbaar in onze eigen database staat.)
# Binnenkomende MEDREC-berichten (receptaanvragen, EDIFACT) worden uitgelezen
# tot patiënt / voorschrijver / medicijnregels, zodat er vanaf de pagina
# /zorgmail een order van gemaakt kan worden — net als bij de Balie vanuit PDF.
#
# Omgevingsvariabelen (Railway):
#   ZORGMAIL_USER, ZORGMAIL_PASSWORD   – gebruikersnaam/EDI-wachtwoord (HTTP Basic)
#   ZORGMAIL_ACCOUNT_ID                – 9-cijferig ZorgMail klantnummer (inbox)
#   ZORGMAIL_URL                       – optioneel, standaard de productie-URL
#   ZORGMAIL_POLL_SECONDS              – optioneel, standaard 60 (minimaal 15)
#   ZORGMAIL_AUTO_POLL                 – "0" zet de achtergrond-poller uit
#   ZORGMAIL_CLIENT_CERT / _CLIENT_KEY – optioneel, pad naar X.509 clientcertificaat
import threading as _zm_threading
import re as _zm_re
from xml.sax.saxutils import escape as _zm_xml_escape
import xml.etree.ElementTree as _zm_ET

_ZM_NS = "http://www.enovation.nl/ems/mailwebservice"
_ZM_STANDAARD_URL = "https://lms.lifeline.nl/mailwebservice/mtom/"
_ZM_LOCK = _zm_threading.Lock()
_ZM_STATE = {"laatste_poll": None, "laatste_succes": None, "laatste_fout": None, "bezig": False}
_ZM_DB_KLAAR = False


class _ZorgmailFout(Exception):
    pass


def _zm_cfg() -> dict:
    return {
        "url": os.getenv("ZORGMAIL_URL", "").strip() or _ZM_STANDAARD_URL,
        "user": os.getenv("ZORGMAIL_USER", "").strip(),
        "password": os.getenv("ZORGMAIL_PASSWORD", ""),
        "account": os.getenv("ZORGMAIL_ACCOUNT_ID", "").strip(),
        "cert": os.getenv("ZORGMAIL_CLIENT_CERT", "").strip(),
        "key": os.getenv("ZORGMAIL_CLIENT_KEY", "").strip(),
    }


def _zm_geconfigureerd() -> bool:
    c = _zm_cfg()
    return bool(c["account"] and ((c["user"] and c["password"]) or c["cert"]))


# ---------------------------------------------------------------------
# SOAP-client
# ---------------------------------------------------------------------
def _zm_soap(body_xml: str, verwacht_antwoord: bool = True):
    """Stuurt één SOAP 1.2-request. Geeft het requests-antwoord terug.
    Gooit _ZorgmailFout bij een HTTP- of SOAP-fout (met de reden van ZorgMail)."""
    c = _zm_cfg()
    envelope = (
        '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" '
        f'xmlns:mail="{_ZM_NS}"><soap:Header/><soap:Body>{body_xml}</soap:Body></soap:Envelope>'
    )
    headers = {
        "Content-Type": "application/soap+xml; charset=utf-8",
        "Accept": "multipart/related, application/soap+xml, text/xml, */*",
        "User-Agent": "Farmamed-Zorgmail/1.0",
    }
    kwargs = {"headers": headers, "data": envelope.encode("utf-8"), "timeout": 40}
    if c["user"] and c["password"]:
        kwargs["auth"] = (c["user"], c["password"])
    if c["cert"]:
        kwargs["cert"] = (c["cert"], c["key"]) if c["key"] else c["cert"]
    try:
        r = http_requests.post(c["url"], **kwargs)
    except Exception as e:
        raise _ZorgmailFout(f"Geen verbinding met ZorgMail: {e}")
    if r.status_code >= 400:
        raise _ZorgmailFout(_zm_fault_tekst(r) or f"HTTP {r.status_code}")
    # Een SOAP-fault kan ook met HTTP 200 terugkomen
    ct = (r.headers.get("Content-Type") or "").lower()
    if "multipart" not in ct and b"Fault" in r.content[:4000]:
        t = _zm_fault_tekst(r)
        if t:
            raise _ZorgmailFout(t)
    return r


def _zm_fault_tekst(r) -> str:
    """Haalt de leesbare reden uit een SOAP-fault of HTTP-fout."""
    try:
        root = _zm_ET.fromstring(r.content)
        teksten = [(e.text or "").strip() for e in root.iter() if e.tag.split("}")[-1] in ("Text", "faultstring") and (e.text or "").strip()]
        if teksten:
            return " | ".join(teksten)
    except Exception:
        pass
    return (r.text or "")[:200].strip()


def _zm_xml_root(r):
    """Parseert een SOAP-antwoord (ook als ZorgMail het als multipart/MTOM verpakt).
    Bij een onleesbaar antwoord een foutmelding MET status, content-type en beginstuk van het antwoord."""
    ct = r.headers.get("Content-Type", "") or ""
    data = r.content
    try:
        if "multipart" in ct.lower():
            import email as _em
            msg = _em.message_from_bytes(b"Content-Type: " + ct.encode("latin-1", "replace") + b"\r\nMIME-Version: 1.0\r\n\r\n" + data)
            delen = [p for p in msg.walk() if not p.is_multipart()]
            deel = next((p for p in delen if "xml" in (p.get_content_type() or "").lower()), delen[0] if delen else None)
            data = deel.get_payload(decode=True) if deel is not None else b""
        return _zm_ET.fromstring(data.lstrip(b"\xef\xbb\xbf \r\n\t"))
    except Exception as e:
        begin = r.content[:300].decode("utf-8", errors="replace").replace("\r", " ").replace("\n", " ")
        raise _ZorgmailFout(f"Onleesbaar antwoord van ZorgMail (HTTP {r.status_code}, {ct or 'geen content-type'}; {e}). "
                            f"URL: {r.url} — begin van het antwoord: {begin!r}")


def _zm_stat() -> int:
    r = _zm_soap(f"<mail:StatRequest><mail:accountId>{_zm_xml_escape(_zm_cfg()['account'])}</mail:accountId></mail:StatRequest>")
    root = _zm_xml_root(r)
    for e in root.iter():
        if e.tag.split("}")[-1] == "count":
            return int((e.text or "0").strip())
    raise _ZorgmailFout("Onverwacht antwoord op Stat (geen count) — controleer ZORGMAIL_URL en inloggegevens.")


def _zm_list() -> list:
    r = _zm_soap(f"<mail:ListRequest><mail:accountId>{_zm_xml_escape(_zm_cfg()['account'])}</mail:accountId></mail:ListRequest>")
    root = _zm_xml_root(r)
    if not any(e.tag.split("}")[-1] == "ListResponse" for e in root.iter()):
        begin = r.content[:200].decode("utf-8", errors="replace").replace("\n", " ")
        raise _ZorgmailFout(f"Onverwacht antwoord op List (geen ListResponse) — controleer ZORGMAIL_URL en inloggegevens. Begin: {begin!r}")
    return [(e.text or "").strip() for e in root.iter() if e.tag.split("}")[-1] == "uniqueIds" and (e.text or "").strip()]


def _zm_parse_retrieve(content_type: str, body: bytes) -> tuple:
    """Leest een Retrieve-antwoord (SOAP + MTOM-bijlage). Geeft (metadata, inhoud_bytes).
    Werkt voor zowel multipart/related (MTOM) als een gewoon SOAP-antwoord met base64-inhoud."""
    import email as _em
    from urllib.parse import unquote as _unq
    delen = []
    if "multipart" in (content_type or "").lower():
        msg = _em.message_from_bytes(b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
        delen = [p for p in msg.walk() if not p.is_multipart()]
        if not delen:
            raise _ZorgmailFout("Leeg MTOM-antwoord van ZorgMail")
        root_deel = None
        for p in delen:
            if "xml" in (p.get_content_type() or "").lower():
                root_deel = p
                break
        root_deel = root_deel or delen[0]
        xml_bytes = root_deel.get_payload(decode=True) or b""
    else:
        xml_bytes = body
    try:
        root = _zm_ET.fromstring(xml_bytes.lstrip(b"\xef\xbb\xbf \r\n\t"))
    except Exception as e:
        raise _ZorgmailFout(f"Onleesbaar Retrieve-antwoord ({e}); begin: {xml_bytes[:200]!r}")

    meta, content_el = {}, None
    for e in root.iter():
        naam = e.tag.split("}")[-1]
        if naam == "content":
            content_el = e
        elif naam in ("messageId", "sourceAccountId", "sourceAddress", "receiveTimestamp", "headerMessageId",
                      "headerSubject", "headerFrom", "headerTo", "documentFormat", "documentType", "documentCount",
                      "documentItemCount", "documentId", "documentTimestamp", "documentSender", "documentRecipient",
                      "documentSubject", "documentTypeVersion", "documentSubType", "contentType"):
            meta[naam] = (e.text or "").strip()

    inhoud = None
    if content_el is not None:
        include = next((c for c in content_el if c.tag.split("}")[-1] == "Include"), None)
        if include is not None and (include.get("href") or "").lower().startswith("cid:"):
            cid = _unq(include.get("href")[4:]).strip("<>")
            for p in delen:
                pcid = (p.get("Content-ID") or "").strip().strip("<>")
                if pcid == cid:
                    inhoud = p.get_payload(decode=True)
                    break
            if inhoud is None:
                # Terugval: eerste niet-XML deel
                for p in delen:
                    if "xml" not in (p.get_content_type() or "").lower():
                        inhoud = p.get_payload(decode=True)
                        break
        elif (content_el.text or "").strip():
            inhoud = base64.b64decode("".join(content_el.text.split()))
    if inhoud is None:
        raise _ZorgmailFout("Geen berichtinhoud gevonden in het ZorgMail-antwoord")
    return meta, inhoud


def _zm_retrieve(unique_id: str, rfc822: bool = False) -> tuple:
    soort = "RetrieveRfc822Request" if rfc822 else "RetrieveRequest"
    r = _zm_soap(f"<mail:{soort}><mail:uniqueId>{_zm_xml_escape(unique_id)}</mail:uniqueId></mail:{soort}>")
    return _zm_parse_retrieve(r.headers.get("Content-Type", ""), r.content)


def _zm_delete(unique_id: str):
    _zm_soap(f"<mail:DeleteRequest><mail:uniqueId>{_zm_xml_escape(unique_id)}</mail:uniqueId></mail:DeleteRequest>")


# ---------------------------------------------------------------------
# EDIFACT-parser (MEDREC 3.2H aanvraagbericht)
# ---------------------------------------------------------------------
def _edi_splits(tekst: str) -> list:
    """Splitst EDIFACT in segmenten: [(tag, [element=[component,...], ...]), ...].
    Respecteert UNA-header en het release-teken (standaard '?')."""
    comp, elem, rel, term = ":", "+", "?", "'"
    t = tekst.lstrip("﻿ \r\n\t")
    if t.startswith("UNA") and len(t) >= 9:
        comp, elem, rel, term = t[3], t[4], t[6], t[8]
        t = t[9:]
    segmenten, elementen, comps, buf, esc = [], [], [], [], False
    for ch in t:
        if esc:
            buf.append(ch); esc = False
        elif ch == rel:
            esc = True
        elif ch == comp:
            comps.append("".join(buf)); buf = []
        elif ch == elem:
            comps.append("".join(buf)); buf = []
            elementen.append(comps); comps = []
        elif ch == term:
            comps.append("".join(buf)); buf = []
            elementen.append(comps)
            tag = elementen[0][0].strip() if elementen and elementen[0] else ""
            if tag:
                segmenten.append((tag, elementen[1:]))
            elementen, comps = [], []
        else:
            buf.append(ch)
    return segmenten


def _e(elementen, i, j=0) -> str:
    """Veilige toegang: element i, component j (leeg als het er niet is)."""
    try:
        return (elementen[i][j] or "").strip()
    except (IndexError, TypeError):
        return ""


def _edi_datum(waarde: str) -> str:
    """CCYYMMDD[HHMM] → DD-MM-YYYY."""
    w = _zm_re.sub(r"\D", "", waarde or "")
    return f"{w[6:8]}-{w[4:6]}-{w[0:4]}" if len(w) >= 8 else ""


def _edi_unit_label(code: str) -> str:
    return {"245": "stuk(s)", "222": "ml"}.get(code, "")


def _edi_adres(elementen) -> dict:
    """ADR: [functie] [formaat:straat:huisnr(:locatie)] [plaats] [postcode]."""
    straat = _e(elementen, 1, 1)
    nr = _e(elementen, 1, 2)
    if "*" in nr:
        n, toev = nr.split("*", 1)
        nr = n + (("-" + toev) if toev.isdigit() else toev)
    postcode, plaats = "", ""
    for el in elementen[2:]:
        for c in el:
            c = (c or "").strip()
            if not c:
                continue
            if _zm_re.fullmatch(r"\d{4}\s?[A-Za-z]{2}", c):
                postcode = c.replace(" ", "").upper()
            elif not plaats:
                plaats = c
    return {"straat": f"{straat} {nr}".strip(), "postcode": postcode, "plaats": plaats}


def _edi_ftx_tekst(elementen) -> str:
    delen = []
    for el in elementen[3:] if len(elementen) > 3 else elementen[1:]:
        delen += [c.strip() for c in el if c and c.strip()]
    return " ".join(delen).strip()


def _edi_persoonsnaam(achter: str, voorletters: str, voornaam: str, organisatie: bool) -> str:
    if organisatie:
        return " ".join(x for x in (achter, voorletters) if x).strip()
    initialen, voorvoegsel = voorletters, ""
    if "*" in voorletters:
        initialen, voorvoegsel = voorletters.split("*", 1)
    return " ".join(x for x in (initialen or voornaam, voorvoegsel, achter) if x).strip()


def _edi_dosering(dsg_lijsten: list, ftx_s07: list) -> str:
    """Zet DSG-codes (WCIA tabel 25) om in leesbare tekst, bijv. '1 tabletten per dag voor de nacht'."""
    zinnen = []
    for groep in dsg_lijsten:
        d = {}
        bijz = []
        for soort, tekst in groep:
            if soort == "B":
                bijz.append(tekst.lower())
            else:
                d[soort] = tekst
        x, y = d.get("X", ""), d.get("Y", "")
        try:
            if y and x and float(y.replace(",", ".")) > float(x.replace(",", ".")):
                x = f"{x}-{y}"
        except ValueError:
            pass
        delen = [x, d.get("A", "").lower(), d.get("T", "").lower()] + bijz
        zin = " ".join(p for p in delen if p).strip()
        if zin:
            zinnen.append(zin)
    zinnen += [t for t in ftx_s07 if t]
    return "; ".join(zinnen)


def _edi_parse_medrec(tekst: str) -> dict:
    """Leest een MEDREC-bericht (receptaanvraag). Geeft een dict met 'ondersteund',
    'partijen', en 'recepten' (elk met patiënt + 'regels')."""
    segs = _edi_splits(tekst)
    res = {"ondersteund": False, "berichttype": "", "bericht_naam": "", "bronsysteem": "",
           "functie": "", "functie_tekst": "", "bericht_datum": "", "afzender_id": "", "ontvanger_id": "",
           "partijen": [], "recepten": [], "waarschuwingen": []}
    partijen = {}            # sequentie → partij
    huidige_partij = None
    recept = None
    patient = None
    regel = None
    comp_groep = None        # lopende S06-component
    dsg_groepen = []
    huidige_dsg = None
    ftx_s07 = []
    groep = ""

    def sluit_regel():
        nonlocal regel, dsg_groepen, huidige_dsg, ftx_s07
        if regel is not None and recept is not None:
            if huidige_dsg:
                dsg_groepen.append(huidige_dsg)
            regel["gebruiksaanwijzing"] = _edi_dosering(dsg_groepen, ftx_s07)
            recept["regels"].append(regel)
        regel, dsg_groepen, huidige_dsg, ftx_s07 = None, [], None, []

    def sluit_recept():
        nonlocal recept, patient
        sluit_regel()
        if recept is not None:
            res["recepten"].append(recept)
        recept, patient = None, None

    for tag, el in segs:
        if tag == "UNB":
            res["afzender_id"] = _e(el, 1, 0)
            res["ontvanger_id"] = _e(el, 2, 0)
        elif tag == "UNH":
            res["berichttype"] = _e(el, 1, 0)
            res["ondersteund"] = res["berichttype"].upper() == "MEDREC"
        elif tag == "BGM":
            res["bericht_naam"] = _e(el, 0, 0)
            res["bronsysteem"] = _e(el, 0, 3)
            res["functie"] = _e(el, 2, 0)
            res["functie_tekst"] = {"1": "Annulering", "2": "Aanvulling", "4": "Wijziging", "9": "Origineel"}.get(res["functie"], "")
        elif tag == "DTM" and not recept and _e(el, 0, 0) == "137":
            res["bericht_datum"] = _edi_datum(_e(el, 0, 1))
        elif tag == "S01":
            sluit_recept()
            groep = "S01"
            huidige_partij = {"seq": _e(el, 0, 0), "rol": "", "agb": "", "codelijst": "", "naam": "",
                              "straat": "", "postcode": "", "plaats": "", "telefoon": "", "email": "", "contact": ""}
            partijen[huidige_partij["seq"]] = huidige_partij
            res["partijen"].append(huidige_partij)
        elif tag == "NAD" and huidige_partij is not None and groep == "S01":
            huidige_partij["rol"] = _e(el, 0, 0)
            huidige_partij["agb"] = _e(el, 1, 0)
            huidige_partij["codelijst"] = _e(el, 1, 1)
            achter, vl, vn = _e(el, 3, 0), _e(el, 3, 1), _e(el, 3, 2)
            org = huidige_partij["codelijst"] in ("PHA", "ZVI") or (not vn and not vl.replace(".", "").replace("*", "").isalpha()) or (not vn and len(vl) > 6)
            if huidige_partij["codelijst"] in ("CGP", "CMS") and (vn or vl):
                org = False
            huidige_partij["naam"] = _edi_persoonsnaam(achter, vl, vn, org)
        elif tag == "ADR" and groep == "S01" and huidige_partij is not None:
            a = _edi_adres(el)
            huidige_partij.update({"straat": a["straat"], "postcode": a["postcode"], "plaats": a["plaats"]})
        elif tag == "CTA" and groep == "S01" and huidige_partij is not None:
            huidige_partij["contact"] = " ".join(x for x in (_e(el, 1, 1), _e(el, 1, 0)) if x)
        elif tag == "COM" and groep == "S01" and huidige_partij is not None:
            if _e(el, 0, 1) in ("TE", ""):
                huidige_partij["telefoon"] = huidige_partij["telefoon"] or _e(el, 0, 0)
        elif tag == "FTX" and groep == "S01" and huidige_partij is not None:
            tkst = _edi_ftx_tekst(el)
            m = _zm_re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", tkst)
            if m:
                huidige_partij["email"] = m.group(0)
        elif tag == "S02":
            sluit_recept()
            groep = "S02"
            recept = {"referentie": "", "locatie": "", "bezorgadres": None, "patient": None,
                      "verzekering": None, "contra_indicaties": [], "regels": [], "huisarts_ref": ""}
            patient = None
        elif tag == "RFF" and recept is not None and groep == "S02":
            if _e(el, 0, 0) == "ROI":
                recept["referentie"] = _e(el, 0, 1)
        elif tag == "LOC" and recept is not None and groep == "S02":
            recept["locatie"] = {"D": "Afhalen (uitdeelpost)", "H": "Thuis", "N": "Verpleeghuis"}.get(_e(el, 1, 0), _e(el, 1, 0))
        elif tag == "ADR" and recept is not None and groep == "S02":
            recept["bezorgadres"] = _edi_adres(el)
        elif tag == "S03":
            groep = "S03"
            patient = {"lokaal_id": "", "bsn": "", "achternaam": "", "voorletters": "", "voorvoegsel": "", "voornaam": "",
                       "partner_achternaam": "", "partner_voorvoegsel": "", "geboortedatum": "", "geslacht": "",
                       "straat": "", "postcode": "", "plaats": "", "naam": "", "voornaam_volledig": "", "achternaam_volledig": ""}
            if recept is not None:
                recept["patient"] = patient
        elif tag == "RFF" and groep == "S03" and recept is not None:
            recept["huisarts_ref"] = _e(el, 0, 1)
        elif tag == "PNA" and patient is not None:
            patient["lokaal_id"] = _e(el, 1, 0)
            patient["bsn"] = _zm_re.sub(r"\D", "", _e(el, 1, 2))
            for c in el[4:]:
                q, v = (c[0] if c else "").strip(), (c[1] if len(c) > 1 else "").strip()
                if q == "NAN": patient["achternaam"] = v
                elif q == "NVV":
                    if "*" in v:
                        patient["voorletters"], patient["voorvoegsel"] = v.split("*", 1)
                    else:
                        patient["voorletters"] = v
                elif q == "NVN": patient["voornaam"] = v
                elif q == "NEA": patient["partner_achternaam"] = v
                elif q == "NEV": patient["partner_voorvoegsel"] = v
            vn = patient["voornaam"] or patient["voorletters"]
            eigen = " ".join(x for x in (patient["voorvoegsel"], patient["achternaam"]) if x)
            if patient["partner_achternaam"]:
                partner = " ".join(x for x in (patient["partner_voorvoegsel"], patient["partner_achternaam"]) if x)
                achter = f"{partner}-{eigen}" if eigen else partner
            else:
                achter = eigen
            patient["voornaam_volledig"], patient["achternaam_volledig"] = vn, achter
            patient["naam"] = f"{vn} {achter}".strip()
        elif tag == "ADR" and patient is not None and groep == "S03":
            a = _edi_adres(el)
            patient.update({"straat": a["straat"], "postcode": a["postcode"], "plaats": a["plaats"]})
        elif tag == "DTM" and patient is not None and groep == "S03" and _e(el, 0, 0) == "329":
            patient["geboortedatum"] = _edi_datum(_e(el, 0, 1))
        elif tag == "PDI" and patient is not None and groep == "S03":
            patient["geslacht"] = {"1": "M", "2": "V"}.get(_e(el, 0, 0), "")
        elif tag == "FCA" and recept is not None and groep == "S03":
            recept["verzekering"] = {"soort": _e(el, 0, 0), "verzekeraar_agb": _e(el, 1, 0), "polisnummer": _e(el, 1, 3)}
        elif tag == "S04":
            groep = "S04"
        elif tag == "CIN" and recept is not None and groep == "S04":
            recept["contra_indicaties"].append({"soort": _e(el, 0, 0), "code": _e(el, 1, 0), "omschrijving": _e(el, 1, 3)})
        elif tag == "S05":
            sluit_regel()
            groep = "S05"
            comp_groep = None
            regel = {"regel": "", "soort": "", "code": "", "codelijst": "", "naam": "", "hoeveelheid": "", "eenheid": "",
                     "eenheid_code": "", "herhalingen": "", "startdatum": "", "einddatum": "", "gebruiksaanwijzing": "",
                     "opmerkingen": "", "componenten": [], "voorschrijver_ref": ""}
        elif regel is not None and groep == "S05":
            if tag == "LIN":
                regel["regel"] = _e(el, 0, 0)
            elif tag == "RFF":
                regel["voorschrijver_ref"] = _e(el, 0, 1) or _e(el, 0, 0)
            elif tag == "CLI":
                regel["soort"] = _e(el, 0, 0)
                regel["code"] = _e(el, 1, 0)
                regel["codelijst"] = _e(el, 1, 1)
                regel["naam"] = _e(el, 1, 3)
            elif tag == "QTY":
                q, v = _e(el, 0, 0), _e(el, 0, 1)
                if q == "143":
                    regel["herhalingen"] = v
                elif q in ("AED", "46"):
                    try:
                        getal = float(v) / (1000.0 if q == "AED" else 1.0)
                        regel["hoeveelheid"] = ("%g" % round(getal, 3))
                    except ValueError:
                        regel["hoeveelheid"] = v
                    regel["eenheid_code"] = _e(el, 1, 0)
                    regel["eenheid"] = _edi_unit_label(regel["eenheid_code"])
            elif tag == "FTX":
                t2 = _edi_ftx_tekst(el)
                if t2:
                    regel["opmerkingen"] = (regel["opmerkingen"] + " " + t2).strip()
            elif tag == "DTM":
                q, d = _e(el, 0, 0), _edi_datum(_e(el, 0, 1))
                if q == "7": regel["startdatum"] = d
                elif q in ("36", "206"): regel["einddatum"] = regel["einddatum"] or d
            elif tag == "S06":
                groep = "S06"
                comp_groep = {"naam": "", "hoeveelheid": "", "eenheid": ""}
                regel["componenten"].append(comp_groep)
            elif tag == "S07":
                if huidige_dsg:
                    dsg_groepen.append(huidige_dsg)
                huidige_dsg = []
                groep = "S07"
        elif regel is not None and groep == "S06" and comp_groep is not None:
            if tag == "CLI":
                comp_groep["naam"] = _e(el, 1, 3) or comp_groep["naam"]
            elif tag == "FTX":
                comp_groep["naam"] = comp_groep["naam"] or _edi_ftx_tekst(el)
            elif tag == "QTY":
                comp_groep["hoeveelheid"] = _e(el, 0, 1)
                comp_groep["eenheid"] = _edi_unit_label(_e(el, 1, 0)) or _e(el, 1, 0)
            elif tag == "S06":
                comp_groep = {"naam": "", "hoeveelheid": "", "eenheid": ""}
                regel["componenten"].append(comp_groep)
            elif tag == "S07":
                if huidige_dsg:
                    dsg_groepen.append(huidige_dsg)
                huidige_dsg = []
                groep = "S07"; comp_groep = None
            elif tag == "S05":
                pass
        elif regel is not None and groep == "S07":
            if tag == "DSG":
                huidige_dsg.append((_e(el, 0, 0), _e(el, 1, 3) or _e(el, 1, 0)))
            elif tag == "FTX":
                t2 = _edi_ftx_tekst(el)
                if t2:
                    ftx_s07.append(t2)
            elif tag == "S07":
                if huidige_dsg:
                    dsg_groepen.append(huidige_dsg)
                huidige_dsg = []
        elif tag == "S08":
            groep = "S08"
        elif tag in ("UNT", "UNZ"):
            sluit_recept()
    sluit_recept()

    # Magistrale receptuur: naam uit de componenten opbouwen als CLI geen tekst bevat
    for r in res["recepten"]:
        for rg in r["regels"]:
            if rg["soort"] == "MAG" or (not rg["naam"] and rg["componenten"]):
                comps = [" ".join(x for x in (c["naam"], c["hoeveelheid"], c["eenheid"]) if x) for c in rg["componenten"] if c["naam"]]
                if not rg["naam"] and comps:
                    rg["naam"] = "Magistraal: " + ", ".join(comps)
                elif comps:
                    rg["naam"] = rg["naam"] + " (" + ", ".join(comps) + ")"
    if not res["ondersteund"]:
        res["waarschuwingen"].append(f"Berichttype '{res['berichttype'] or 'onbekend'}' is geen receptaanvraag (MEDREC) — alleen de inhoud wordt getoond, er kan geen order van worden gemaakt.")
    elif not res["recepten"]:
        res["waarschuwingen"].append("Geen recepten gevonden in dit bericht.")
    return res


def _zm_kies_voorschrijver(res: dict, regel: dict | None = None) -> dict:
    """Bepaalt wie de voorschrijver is: zender (MS) als dat een persoon is; anders de 'BV'-partij
    (contactpersoon/huisarts); anders de zender-organisatie. Een verwijzing op regelniveau gaat voor."""
    partijen = res.get("partijen") or []
    if regel and regel.get("voorschrijver_ref"):
        for p in partijen:
            if p["seq"] and p["seq"] == regel["voorschrijver_ref"]:
                return p
    zender = next((p for p in partijen if p["rol"] == "MS"), None)
    bv = next((p for p in partijen if p["rol"] == "BV"), None)
    if zender and zender["codelijst"] in ("CGP", "CMS"):
        return zender
    return bv or zender or {}


def _zm_samenvatting(parsed: dict) -> dict:
    """Korte samenvatting voor in de inbox-lijst."""
    if not parsed:
        return {}
    recepten = parsed.get("recepten") or []
    pat = (recepten[0].get("patient") or {}) if recepten else {}
    medicijnen = [rg["naam"] for r in recepten for rg in r.get("regels", []) if rg.get("naam")]
    vs = _zm_kies_voorschrijver(parsed)
    return {"patient": pat.get("naam", ""), "geboortedatum": pat.get("geboortedatum", ""),
            "medicijnen": medicijnen[:3], "aantal_regels": len(medicijnen),
            "aantal_recepten": len(recepten), "voorschrijver": vs.get("naam", ""),
            "functie": parsed.get("functie_tekst", ""), "ondersteund": parsed.get("ondersteund", False)}


# ---------------------------------------------------------------------
# Opslag
# ---------------------------------------------------------------------
def _zm_init_db():
    global _ZM_DB_KLAAR
    if _ZM_DB_KLAAR or not _DATABASE_URL:
        return
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS zorgmail_berichten (
                id SERIAL PRIMARY KEY,
                unique_id TEXT UNIQUE,
                bron TEXT DEFAULT 'zorgmail',
                ontvangen_op TIMESTAMPTZ DEFAULT NOW(),
                zorgmail_tijd TEXT,
                onderwerp TEXT,
                afzender TEXT,
                document_type TEXT,
                document_format TEXT,
                content_type TEXT,
                metadata JSONB,
                inhoud_b64 TEXT,
                parsed JSONB,
                parse_fout TEXT,
                status TEXT DEFAULT 'nieuw',
                wc_order_ids JSONB DEFAULT '[]'::jsonb,
                gezien_op TIMESTAMPTZ,
                verwerkt_op TIMESTAMPTZ
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS zorgmail_berichten_status_idx ON zorgmail_berichten (status)")
        conn.commit()
        _ZM_DB_KLAAR = True
    finally:
        cur.close(); conn.close()


def _zm_tekst(inhoud: bytes) -> str:
    try:
        return inhoud.decode("utf-8")
    except UnicodeDecodeError:
        return inhoud.decode("iso-8859-1", errors="replace")


def _zm_bewaar(unique_id: str, meta: dict, inhoud: bytes, bron: str = "zorgmail") -> int | None:
    """Slaat een bericht op (en parseert het). Geeft id terug, of None als het al bestond."""
    _zm_init_db()
    tekst = _zm_tekst(inhoud)
    parsed, parse_fout = None, None
    herkend = (meta.get("documentType", "").upper() == "MEDREC" or tekst.lstrip("﻿ \r\n").startswith(("UNA", "UNB")))
    if herkend:
        try:
            parsed = _edi_parse_medrec(tekst)
        except Exception as e:
            parse_fout = f"Uitlezen mislukt: {e}"
            print(f"[zorgmail] parse-fout: {e}")
    conn = _pg_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO zorgmail_berichten (unique_id, bron, zorgmail_tijd, onderwerp, afzender, document_type,
                                            document_format, content_type, metadata, inhoud_b64, parsed, parse_fout)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (unique_id) DO NOTHING
            RETURNING id
        """, (unique_id, bron, meta.get("receiveTimestamp"), meta.get("headerSubject") or meta.get("documentSubject"),
              meta.get("headerFrom") or meta.get("sourceAddress") or meta.get("sourceAccountId"),
              meta.get("documentType"), meta.get("documentFormat"), meta.get("contentType"),
              json.dumps(meta), base64.b64encode(inhoud).decode("ascii"),
              json.dumps(parsed) if parsed is not None else None, parse_fout))
        rij = cur.fetchone()
        conn.commit()
        return rij[0] if rij else None
    finally:
        cur.close(); conn.close()


def _zm_ophalen_eenmalig(max_berichten: int = 100) -> dict:
    """Haalt alle berichten uit de ZorgMail-inbox: ophalen → opslaan → verwijderen.
    Veilig tegen parallelle aanroepen. Verwijdert NOOIT vóór een geslaagde opslag."""
    resultaat = {"opgehaald": 0, "nieuw": 0, "fouten": [], "geconfigureerd": _zm_geconfigureerd()}
    if not resultaat["geconfigureerd"]:
        resultaat["fouten"].append("ZorgMail niet geconfigureerd (ZORGMAIL_ACCOUNT_ID + ZORGMAIL_USER/ZORGMAIL_PASSWORD)")
        return resultaat
    if not _DATABASE_URL:
        resultaat["fouten"].append("Geen database verbinding")
        return resultaat
    if not _ZM_LOCK.acquire(blocking=False):
        resultaat["fouten"].append("Er loopt al een ophaalronde")
        return resultaat
    import datetime as _dt
    try:
        _ZM_STATE["bezig"] = True
        _ZM_STATE["laatste_poll"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        try:
            uids = _zm_list()
        except Exception as e:
            _ZM_STATE["laatste_fout"] = str(e)
            resultaat["fouten"].append(f"Inbox ophalen mislukt: {e}")
            return resultaat
        for uid in uids[:max_berichten]:
            try:
                try:
                    meta, inhoud = _zm_retrieve(uid)
                except _ZorgmailFout as e1:
                    if "decode" in str(e1).lower():
                        meta, inhoud = _zm_retrieve(uid, rfc822=True)   # multipart: volledig RFC822-bericht
                    else:
                        raise
                nieuw_id = _zm_bewaar(uid, meta, inhoud)
                resultaat["opgehaald"] += 1
                if nieuw_id:
                    resultaat["nieuw"] += 1
                _zm_delete(uid)          # pas NA geslaagde opslag
            except Exception as e:
                msg = f"{uid}: {e}"
                print(f"[zorgmail] bericht mislukt — blijft in de ZorgMail-inbox: {msg}")
                resultaat["fouten"].append(msg)
        resultaat["nog_in_inbox"] = max(0, len(uids) - max_berichten)
        if resultaat["fouten"]:
            _ZM_STATE["laatste_fout"] = resultaat["fouten"][-1]
        else:
            _ZM_STATE["laatste_fout"] = None
            _ZM_STATE["laatste_succes"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        return resultaat
    finally:
        _ZM_STATE["bezig"] = False
        _ZM_LOCK.release()


async def _zorgmail_poller_loop():
    """Achtergrond-poller. ZorgMail verbiedt vaker dan elke 10 seconden pollen — wij doen minimaal 15."""
    if os.getenv("ZORGMAIL_AUTO_POLL", "1") == "0":
        print("[zorgmail] automatisch ophalen staat uit (ZORGMAIL_AUTO_POLL=0)")
        return
    try:
        interval = max(15, int(os.getenv("ZORGMAIL_POLL_SECONDS", "60")))
    except ValueError:
        interval = 60
    await asyncio.sleep(20)
    while True:
        if _zm_geconfigureerd():
            try:
                await asyncio.to_thread(_zm_ophalen_eenmalig)
            except Exception as e:
                print(f"[zorgmail] poller-fout: {e}")
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------
@app.middleware("http")
async def _zorgmail_json_fouten(request: Request, call_next):
    """Een onverwachte fout in een Zorgmail-endpoint geeft JSON met de echte reden terug
    (in plaats van de platte tekst 'Internal Server Error') — en komt in de log."""
    try:
        return await call_next(request)
    except Exception as e:
        if request.url.path.startswith("/api/zorgmail"):
            import traceback
            print(f"[zorgmail] onverwachte fout in {request.url.path}: {e}\n{traceback.format_exc()}")
            return JSONResponse(status_code=500, content={"ok": False, "fout": f"{type(e).__name__}: {e}"})
        raise


@app.get("/zorgmail", response_class=HTMLResponse)
async def zorgmail_pagina():
    return HTMLResponse(content=(BASE_DIR / "templates" / "zorgmail.html").read_text(encoding="utf-8"))


@app.get("/api/zorgmail/status")
async def zorgmail_status():
    uit = {"geconfigureerd": _zm_geconfigureerd(), "nieuw": 0, "totaal": 0, "nieuwste_id": 0,
           "laatste_poll": _ZM_STATE["laatste_poll"], "laatste_succes": _ZM_STATE["laatste_succes"],
           "laatste_fout": _ZM_STATE["laatste_fout"], "bezig": _ZM_STATE["bezig"]}
    if not _DATABASE_URL:
        return JSONResponse(content=uit)
    try:
        _zm_init_db()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("""SELECT COUNT(*) FILTER (WHERE status='nieuw'),
                                   COUNT(*) FILTER (WHERE status IN ('nieuw','gelezen')),
                                   COUNT(*), COALESCE(MAX(id),0) FROM zorgmail_berichten""")
            n, o, t, m = cur.fetchone()
            # 'open' = nog niet verwerkt/genegeerd (nieuw + al geopend maar nog niet afgehandeld): dit staat in het rode bolletje
            uit.update({"nieuw": n, "open": o, "totaal": t, "nieuwste_id": m})
        finally:
            cur.close(); conn.close()
    except Exception as e:
        uit["fout"] = str(e)
    return JSONResponse(content=uit)


@app.post("/api/zorgmail/ophalen")
async def zorgmail_ophalen():
    """Nu handmatig de inbox ophalen (naast de automatische poller)."""
    res = await asyncio.to_thread(_zm_ophalen_eenmalig)
    return JSONResponse(content=res)


@app.post("/api/zorgmail/test")
async def zorgmail_test():
    """Test inloggegevens/verbinding met een Stat-request (verandert niets in de inbox)."""
    if not _zm_geconfigureerd():
        return JSONResponse(content={"ok": False, "fout": "Niet geconfigureerd: zet ZORGMAIL_ACCOUNT_ID en ZORGMAIL_USER + ZORGMAIL_PASSWORD (of een clientcertificaat) in Railway."})
    try:
        n = await asyncio.to_thread(_zm_stat)
        return JSONResponse(content={"ok": True, "berichten_in_inbox": n})
    except Exception as e:
        return JSONResponse(content={"ok": False, "fout": str(e)})


@app.get("/api/zorgmail/berichten")
async def zorgmail_berichten(status: str = "", limit: int = 100):
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})
    _zm_init_db()
    conn = _pg_conn(); cur = conn.cursor()
    try:
        where, params = "", []
        if status in ("nieuw", "gelezen", "verwerkt", "genegeerd"):
            where, params = "WHERE status = %s", [status]
        elif status == "open":
            where = "WHERE status IN ('nieuw','gelezen')"
        cur.execute(f"""
            SELECT id, ontvangen_op, zorgmail_tijd, onderwerp, afzender, document_type, status, parsed, parse_fout, wc_order_ids, bron
            FROM zorgmail_berichten {where} ORDER BY ontvangen_op DESC, id DESC LIMIT %s
        """, params + [max(1, min(limit, 500))])
        uit = []
        for (i, ont, zt, ond, afz, dt, st, parsed, pf, wcs, bron) in cur.fetchall():
            uit.append({"id": i, "ontvangen_op": ont.isoformat() if ont else None, "zorgmail_tijd": zt, "onderwerp": ond,
                        "afzender": afz, "document_type": dt, "status": st, "parse_fout": pf, "bron": bron,
                        "wc_order_ids": wcs or [], "samenvatting": _zm_samenvatting(parsed)})
        return JSONResponse(content={"berichten": uit})
    finally:
        cur.close(); conn.close()


_ZM_MAIL_RE = _zm_re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_ZM_TEL_RE = _zm_re.compile(r"(?<!\d)(?:\+\s?31|0031|\(?0\)?)[\s.\-]*\(?\d{1,3}\)?(?:[\s.\-]*\d){6,8}(?!\d)")
_ZM_LABEL_RE = _zm_re.compile(r"(?i)\b(?:e-?mail(?:adres)?|mail|tel(?:efoon)?(?:\.?\s*(?:nr|nummer))?\.?|mob(?:iel)?|gsm|contact(?:gegevens)?|pati[eë]nt)\b\s*[:=]?")


def _zm_telefoon_normaal(ruw: str) -> str:
    """Nederlandse nummers naar 10 cijfers (0612345678); anders leeg."""
    t = _zm_re.sub(r"\(0\)", "", ruw)
    d = _zm_re.sub(r"\D", "", t)
    if d.startswith("0031"):
        d = "0" + d[4:]
    elif d.startswith("31") and "+" in ruw:
        d = "0" + d[2:]
    return d if (len(d) == 10 and d.startswith("0")) else ""


def _zm_vrije_tekst(gebruik: str, opmerkingen: str) -> dict:
    """Zoekt in BEIDE vrije-tekstvelden (opmerkingen + gebruiksaanwijzing) naar e-mailadres,
    telefoonnummer en de tekst die overblijft (vaak het echt voorgeschreven medicijn: artsen zetten
    dat daar neer omdat het niet in de Z-index staat). Geeft per veld de resterende tekst terug."""
    uit = {"emails": [], "telefoons": [], "delen": []}
    for bron, tekst in (("opmerkingen", opmerkingen or ""), ("gebruiksaanwijzing", gebruik or "")):
        tekst = " ".join(tekst.split())
        if not tekst:
            continue
        # Typfouten in e-mailadressen herstellen: "naam@gmail. com", "naam @gmail.com", "naam@gmail .com"
        tekst = _zm_re.sub(r"(?<=\w)\s*@\s*(?=\w)", "@", tekst)
        tekst = _zm_re.sub(r"(@[\w-]+(?:\.[\w-]+)*)\s*\.\s*(com|nl|be|de|org|net|eu|info|co\.uk|me|nu|email)\b",
                           r"\1.\2", tekst, flags=_zm_re.I)
        # Uitgang door een spatie gesplitst: "gmail.co m" -> "gmail.com", "x.n l" -> "x.nl"
        for tld in ("com", "nl", "be", "de", "org", "net", "eu"):
            gesplitst = r"\s*".join(tld)
            tekst = _zm_re.sub(r"(@[\w-]+(?:\.[\w-]+)*\.)" + gesplitst + r"\b(?![\w-])", r"\1" + tld, tekst, flags=_zm_re.I)
        for m in _ZM_MAIL_RE.findall(tekst):
            m = m.strip(".,;:").lower()
            if m not in uit["emails"]:
                uit["emails"].append(m)
        rest = _ZM_MAIL_RE.sub(" ", tekst)

        def _tel(mm):
            n = _zm_telefoon_normaal(mm.group(0))
            if not n:
                return mm.group(0)          # geen telefoonnummer (bijv. een datum): laten staan
            if n not in uit["telefoons"]:
                uit["telefoons"].append(n)
            return " "
        rest = _ZM_TEL_RE.sub(_tel, rest)
        rest = _ZM_LABEL_RE.sub(" ", rest)
        rest = _zm_re.sub(r"\(\s*\)", " ", rest)
        rest = _zm_re.sub(r"\s+", " ", rest).strip(" \t,;:/|-–—()")
        heeft_tekst = len(_zm_re.findall(r"[A-Za-zÀ-ÿ]", rest)) >= 3
        uit["delen"].append({"bron": bron, "tekst": tekst, "rest": rest if heeft_tekst else ""})
    return uit


def _zm_zoek_patient_match(bsn: str, achternaam: str, voornaam: str, geboortedatum_nl: str) -> list:
    """Zoekt bestaande patiënten bij BSN, of anders achternaam + geboortedatum."""
    if not _DATABASE_URL:
        return []
    conn = _pg_conn(); cur = conn.cursor()
    try:
        kandidaten = []
        if bsn:
            cur.execute("""SELECT id, email, voornaam, achternaam, geboortedatum::text, bsn, telefoon, adres, postcode, plaats
                           FROM patienten WHERE bsn = %s LIMIT 5""", (bsn,))
            kandidaten += [("bsn", r) for r in cur.fetchall()]
        if not kandidaten and achternaam and geboortedatum_nl:
            d, m, j = geboortedatum_nl.split("-") if geboortedatum_nl.count("-") == 2 else ("", "", "")
            varianten = [f"{j}-{m}-{d}", f"{d}-{m}-{j}", f"{m}/{d}/{j}", f"{j}/{m}/{d}"] if d else []
            if varianten:
                cur.execute("""SELECT id, email, voornaam, achternaam, geboortedatum::text, bsn, telefoon, adres, postcode, plaats
                               FROM patienten
                               WHERE LOWER(achternaam) = LOWER(%s) AND LEFT(COALESCE(geboortedatum::text,''), 10) = ANY(%s) LIMIT 5""",
                            (achternaam.split()[-1] if achternaam else "", varianten))
                kandidaten += [("naam+geboortedatum", r) for r in cur.fetchall()]
        uit = []
        for hoe, r in kandidaten:
            cur.execute("SELECT COUNT(*) FROM orders WHERE patient_id = %s", (r[0],))
            aantal = cur.fetchone()[0]
            uit.append({"match_op": hoe, "id": r[0], "email": r[1] or "", "voornaam": r[2] or "", "achternaam": r[3] or "",
                        "geboortedatum": r[4] or "", "bsn": r[5] or "", "telefoon": r[6] or "", "adres": r[7] or "",
                        "postcode": r[8] or "", "plaats": r[9] or "", "aantal_orders": aantal})
        return uit
    except Exception as e:
        print(f"[zorgmail] patiëntmatch fout: {e}")
        return []
    finally:
        cur.close(); conn.close()


@app.get("/api/zorgmail/bericht/{bericht_id}")
async def zorgmail_bericht(bericht_id: int):
    if not _DATABASE_URL:
        return JSONResponse(status_code=500, content={"fout": "Geen database verbinding"})
    _zm_init_db()
    conn = _pg_conn(); cur = conn.cursor()
    try:
        cur.execute("""SELECT id, ontvangen_op, zorgmail_tijd, onderwerp, afzender, document_type, document_format, content_type,
                              metadata, inhoud_b64, parsed, parse_fout, status, wc_order_ids, bron
                       FROM zorgmail_berichten WHERE id = %s""", (bericht_id,))
        r = cur.fetchone()
        if not r:
            return JSONResponse(status_code=404, content={"fout": "Bericht niet gevonden"})
        (i, ont, zt, ond, afz, dt, df, ct, meta, b64, parsed, pf, st, wcs, bron) = r
        if st == "nieuw":
            cur.execute("UPDATE zorgmail_berichten SET status='gelezen', gezien_op=NOW() WHERE id=%s", (bericht_id,))
            conn.commit(); st = "gelezen"
        inhoud = base64.b64decode(b64) if b64 else b""
        is_tekst = (df or "").lower() in ("edifact", "xml", "hl7v2", "email", "") or (ct or "").lower().startswith(("text/", "application/edifact", "application/xml"))
        # Per regel de voorschrijver vooraf bepalen (de pagina toont/bewerkt die)
        patient_matches = []
        if parsed:
            for rec in parsed.get("recepten", []):
                p = rec.get("patient") or {}
                rec["patient_matches"] = _zm_zoek_patient_match(p.get("bsn", ""), p.get("achternaam", ""), p.get("voornaam", ""), p.get("geboortedatum", ""))
                for rg in rec.get("regels", []):
                    rg["voorschrijver"] = _zm_kies_voorschrijver(parsed, rg)
                    rg["vrije_tekst"] = _zm_vrije_tekst(rg.get("gebruiksaanwijzing", ""), rg.get("opmerkingen", ""))
        return JSONResponse(content={
            "id": i, "ontvangen_op": ont.isoformat() if ont else None, "zorgmail_tijd": zt, "onderwerp": ond, "afzender": afz,
            "document_type": dt, "document_format": df, "content_type": ct, "metadata": meta, "status": st,
            "wc_order_ids": wcs or [], "bron": bron, "parsed": parsed, "parse_fout": pf,
            "ruwe_tekst": _zm_tekst(inhoud) if (is_tekst and len(inhoud) < 2_000_000) else None,
            "grootte_bytes": len(inhoud),
        })
    finally:
        cur.close(); conn.close()


@app.get("/api/zorgmail/bericht/{bericht_id}/ruw")
async def zorgmail_bericht_ruw(bericht_id: int):
    """Download de onbewerkte inhoud van het bericht."""
    conn = _pg_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT inhoud_b64, document_type, content_type FROM zorgmail_berichten WHERE id=%s", (bericht_id,))
        r = cur.fetchone()
        if not r:
            return JSONResponse(status_code=404, content={"fout": "Niet gevonden"})
        data = base64.b64decode(r[0] or "")
        ext = "edi" if (r[1] or "").upper().startswith("MED") else "bin"
        return Response(content=data, media_type=r[2] or "application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="zorgmail_{bericht_id}.{ext}"'})
    finally:
        cur.close(); conn.close()


@app.post("/api/zorgmail/bericht/{bericht_id}/status")
async def zorgmail_bericht_status(bericht_id: int, request: Request):
    """Zet status (nieuw/gelezen/verwerkt/genegeerd) en/of koppelt een aangemaakte WC-order."""
    data = await request.json()
    status = data.get("status")
    order_id = data.get("wc_order_id")
    if status and status not in ("nieuw", "gelezen", "verwerkt", "genegeerd"):
        return JSONResponse(status_code=400, content={"ok": False, "fout": "Ongeldige status"})
    conn = _pg_conn(); cur = conn.cursor()
    try:
        if order_id:
            cur.execute("""UPDATE zorgmail_berichten SET wc_order_ids = COALESCE(wc_order_ids,'[]'::jsonb) || to_jsonb(%s::text)
                           WHERE id=%s AND NOT (COALESCE(wc_order_ids,'[]'::jsonb) ? %s)""", (str(order_id), bericht_id, str(order_id)))
        if status:
            cur.execute("UPDATE zorgmail_berichten SET status=%s, verwerkt_op = CASE WHEN %s='verwerkt' THEN NOW() ELSE verwerkt_op END WHERE id=%s",
                        (status, status, bericht_id))
        conn.commit()
        return JSONResponse(content={"ok": True})
    except Exception as e:
        conn.rollback()
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})
    finally:
        cur.close(); conn.close()


@app.post("/api/zorgmail/importeer")
async def zorgmail_importeer(bestand: UploadFile = File(...)):
    """Importeert handmatig een .edi-bestand in de inbox (voor testen, of een bericht dat per e-mail/USB binnenkwam)."""
    inhoud = await bestand.read()
    if not inhoud:
        return JSONResponse(content={"ok": False, "fout": "Leeg bestand"})
    import hashlib, uuid as _uuid
    uid = "upload:" + hashlib.sha1(inhoud).hexdigest()[:16] + ":" + _uuid.uuid4().hex[:6]
    meta = {"documentFormat": "Edifact", "documentType": "MEDREC", "contentType": "application/edifact",
            "headerSubject": bestand.filename or "geüpload bestand", "headerFrom": "handmatige import"}
    try:
        nieuw_id = _zm_bewaar(uid, meta, inhoud, bron="upload")
        return JSONResponse(content={"ok": True, "id": nieuw_id})
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})


@app.post("/api/zorgmail/bericht/{bericht_id}/opnieuw-uitlezen")
async def zorgmail_opnieuw_uitlezen(bericht_id: int):
    """Leest het opgeslagen bericht opnieuw uit (na een verbetering van de parser)."""
    conn = _pg_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT inhoud_b64 FROM zorgmail_berichten WHERE id=%s", (bericht_id,))
        r = cur.fetchone()
        if not r:
            return JSONResponse(status_code=404, content={"ok": False, "fout": "Niet gevonden"})
        try:
            parsed = _edi_parse_medrec(_zm_tekst(base64.b64decode(r[0] or "")))
            cur.execute("UPDATE zorgmail_berichten SET parsed=%s, parse_fout=NULL WHERE id=%s", (json.dumps(parsed), bericht_id))
            conn.commit()
            return JSONResponse(content={"ok": True})
        except Exception as e:
            return JSONResponse(content={"ok": False, "fout": str(e)})
    finally:
        cur.close(); conn.close()


@app.get("/emails", response_class=HTMLResponse)
async def emails_pagina():
    html_path = BASE_DIR / "templates" / "emails.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


def _imap_verbinding():
    """Maakt IMAP-verbinding met de geconfigureerde mailbox."""
    import imaplib
    imap_server = os.getenv("IMAP_SERVER", "")
    imap_port = int(os.getenv("IMAP_PORT", "993"))
    imap_user = os.getenv("IMAP_USER", "")
    imap_pass = os.getenv("IMAP_PASS", "")

    if not all([imap_server, imap_user, imap_pass]):
        raise ValueError("IMAP niet geconfigureerd — voeg IMAP_SERVER, IMAP_USER en IMAP_PASS toe")

    conn = imaplib.IMAP4_SSL(imap_server, imap_port)
    conn.login(imap_user, imap_pass)
    return conn


def _classificeer_email(onderwerp: str, body: str) -> str:
    """Classificeert het type e-mail op basis van onderwerp en inhoud."""
    tekst = (onderwerp + " " + body).lower()
    herhaal_termen = ["herhaalrecept", "herhaling", "iter", "verlenging", "opnieuw", "nogmaals", "herhaal"]
    recept_termen = ["recept", "voorschrift", "medicijn", "medicatie", "bijlage", "zie bijlage"]

    if any(t in tekst for t in herhaal_termen):
        return "herhaalrecept"
    elif any(t in tekst for t in recept_termen):
        return "nieuw_recept"
    return "overig"


# SQLite persistente e-mailopslag
import sqlite3 as _sqlite3
from email.utils import parsedate_to_datetime as _parsedate_to_datetime

_DB_PAD = "/app/data/emails.db"

def _init_email_db():
    """Maak database aan als die nog niet bestaat."""
    import os
    os.makedirs("/app/data", exist_ok=True)
    conn = _sqlite3.connect(_DB_PAD)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS emails (
            uid TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            ontvangen TEXT DEFAULT (datetime('now')),
            email_datum TEXT
        )
    """)
    # Migratie voor bestaande databases zonder email_datum kolom
    try:
        conn.execute("ALTER TABLE emails ADD COLUMN email_datum TEXT")
    except _sqlite3.OperationalError:
        pass  # kolom bestaat al
    conn.commit()
    conn.close()

def _parse_email_datum(email_data: dict) -> str | None:
    """Zet de Date-header van de e-mail om naar een sorteerbare ISO-datum (UTC)."""
    ruw = (email_data.get("datum") or "").strip()
    if not ruw:
        return None
    try:
        dt = _parsedate_to_datetime(ruw)
        if dt is None:
            return None
        if dt.tzinfo is None:
            # Geen tijdzone in header: als naive tijd behandelen, geen conversie
            return dt.isoformat()
        import datetime as _dt
        return dt.astimezone(_dt.timezone.utc).isoformat()
    except Exception:
        return None

def _sla_email_op(email_data: dict):
    """Sla e-mail op in SQLite."""
    _init_email_db()
    conn = _sqlite3.connect(_DB_PAD)
    try:
        # email_datum wordt alleen bij eerste keer opslaan bepaald en blijft daarna
        # ongewijzigd, zodat de volgorde stabiel blijft ook als de e-mail later
        # (bv. bij verwerken of bijlage uitlezen) opnieuw wordt opgeslagen.
        bestaande = conn.execute(
            "SELECT email_datum FROM emails WHERE uid = ?", (email_data["uid"],)
        ).fetchone()
        if bestaande and bestaande[0]:
            email_datum = bestaande[0]
        else:
            email_datum = _parse_email_datum(email_data)
        conn.execute(
            "INSERT OR REPLACE INTO emails (uid, data, email_datum) VALUES (?, ?, ?)",
            (email_data["uid"], json.dumps(email_data), email_datum)
        )
        conn.commit()
    finally:
        conn.close()

def _haal_emails_op_db(limit: int = 50) -> list:
    """Haal e-mails op uit SQLite, nieuwste eerst (op echte e-maildatum)."""
    _init_email_db()
    conn = _sqlite3.connect(_DB_PAD)
    try:
        rows = conn.execute(
            "SELECT data FROM emails ORDER BY COALESCE(email_datum, ontvangen) DESC LIMIT ?", (limit,)
        ).fetchall()
        return [json.loads(r[0]) for r in rows]
    finally:
        conn.close()

def _zoek_email_op_uid(uid: str) -> dict:
    """Zoek één e-mail op uid."""
    _init_email_db()
    conn = _sqlite3.connect(_DB_PAD)
    try:
        row = conn.execute("SELECT data FROM emails WHERE uid = ?", (uid,)).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        conn.close()

# Backwards compat helper
def _email_cache_get(uid: str):
    return _zoek_email_op_uid(uid)


@app.post("/api/email-inkomend")
async def email_inkomend(request: Request):
    """Ontvangt een e-mail van de lokale poller en slaat hem op in SQLite."""
    data = await request.json()
    if not data.get("uid"):
        return JSONResponse(content={"fout": "Geen UID"})
    _sla_email_op(data)
    alle = _haal_emails_op_db()
    return JSONResponse(content={"ok": True, "totaal": len(alle)})


from fastapi.responses import StreamingResponse
import io

@app.post("/api/download-recept")
async def download_recept(request: Request):
    """
    Haalt recept op via WordPress plugin endpoint en stuurt als download.
    Gebruikt het beveiligde farmamed/v1/download-recept endpoint.
    """
    body = await request.json()
    order_id = body.get("order_id")
    bestandsnaam = body.get("bestandsnaam", "recept.pdf")

    wc_url = os.getenv("WC_URL", "")
    wc_key = os.getenv("WC_KEY", "")
    wc_secret = os.getenv("WC_SECRET", "")

    if not order_id or not wc_url:
        return JSONResponse(content={"fout": "Onvoldoende gegevens"}, status_code=400)

    try:
        # Gebruik het WordPress plugin endpoint
        download_url = f"{wc_url}/wp-json/farmamed/v1/download-recept"
        resp = http_requests.get(
            download_url,
            params={"order_id": order_id, "bestandsnaam": bestandsnaam},
            headers=_wc_auth(wc_key, wc_secret),
            timeout=30,
            stream=True,
        )
        resp.raise_for_status()
        inhoud = resp.content

        # Het WERKELIJKE bestandstype bepalen aan de bytes zelf — de
        # content-type-header van de WordPress-plugin bleek onbetrouwbaar
        # (claimde 'application/pdf' ook bij een JPEG-inhoud).
        werkelijk_type = _detecteer_bestandstype(inhoud)

        if werkelijk_type in ("image/jpeg", "image/png", "image/gif"):
            # Recept kwam als foto binnen — omzetten naar een echte PDF,
            # zodat het downloadresultaat altijd consistent een PDF is,
            # ongeacht hoe het origineel is binnengekomen.
            try:
                inhoud = _afbeelding_naar_pdf(inhoud, werkelijk_type)
                ct = "application/pdf"
            except Exception as e:
                print(f"[download-recept] Omzetten naar PDF mislukt, geef origineel terug: {e}")
                ct = werkelijk_type
        else:
            ct = werkelijk_type if werkelijk_type != "application/octet-stream" else "application/pdf"

        _extensie_per_type = {
            "application/pdf": ".pdf",
            "image/jpeg": ".jpg", "image/jpg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
        }
        juiste_extensie = _extensie_per_type.get(ct, ".pdf")
        basisnaam = bestandsnaam.rsplit(".", 1)[0] if "." in bestandsnaam else bestandsnaam
        bestandsnaam = basisnaam + juiste_extensie

        return StreamingResponse(
            io.BytesIO(inhoud),
            media_type=ct,
            headers={
                "Content-Disposition": f'attachment; filename="{bestandsnaam}"',
                "Content-Length": str(len(inhoud)),
            }
        )
    except Exception as e:
        return JSONResponse(content={"fout": str(e)}, status_code=500)


@app.post("/api/download-bijlage")
async def download_bijlage(request: Request):
    """Haalt een e-mailbijlage op uit de cache en stuurt het terug als download."""
    body = await request.json()
    email_uid = body.get("email_uid", "")
    bijlage_index = body.get("bijlage_index", 0)
    bestandsnaam = body.get("bestandsnaam", "recept.pdf")

    email = _zoek_email_op_uid(email_uid)
    if not email:
        return JSONResponse(content={"fout": "E-mail niet gevonden"}, status_code=404)

    bijlagen = email.get("bijlagen", [])
    if bijlage_index >= len(bijlagen):
        return JSONResponse(content={"fout": "Bijlage niet gevonden"}, status_code=404)

    bijlage = bijlagen[bijlage_index]
    try:
        data = bijlage.get("data", "")
        if not data:
            return JSONResponse(content={"fout": "Geen bijlagedata"}, status_code=404)
        # Voeg padding toe als nodig
        padding = 4 - len(data) % 4
        if padding != 4:
            data += "=" * padding
        inhoud = base64.b64decode(data, validate=False)

        # Zelfde aanpak als bij /api/download-recept: het WERKELIJKE
        # bestandstype uit de bytes zelf bepalen (het opgeslagen 'type' komt
        # oorspronkelijk wel uit de e-mail zelf en is doorgaans betrouwbaar,
        # maar we controleren het toch consistent op dezelfde manier), en een
        # foto omzetten naar een echte PDF zodat het resultaat altijd
        # consistent een PDF is.
        werkelijk_type = _detecteer_bestandstype(inhoud)
        if werkelijk_type in ("image/jpeg", "image/png", "image/gif"):
            try:
                inhoud = _afbeelding_naar_pdf(inhoud, werkelijk_type)
                ct = "application/pdf"
            except Exception as e:
                print(f"[download-bijlage] Omzetten naar PDF mislukt, geef origineel terug: {e}")
                ct = werkelijk_type
        else:
            ct = werkelijk_type if werkelijk_type != "application/octet-stream" else bijlage.get("type", "application/pdf")

        # Extensie van de bestandsnaam corrigeren naar het WERKELIJKE
        # bestandstype — niet blind vertrouwen op wat de aanroeper als
        # bestandsnaam heeft meegestuurd.
        _extensie_per_type = {
            "application/pdf": ".pdf",
            "image/jpeg": ".jpg", "image/jpg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
        }
        juiste_extensie = _extensie_per_type.get(ct, ".pdf")
        basisnaam = bestandsnaam.rsplit(".", 1)[0] if "." in bestandsnaam else bestandsnaam
        bestandsnaam = basisnaam + juiste_extensie

        return StreamingResponse(
            io.BytesIO(inhoud),
            media_type=ct,
            headers={"Content-Disposition": f'attachment; filename="{bestandsnaam}"'}
        )
    except Exception as e:
        return JSONResponse(content={"fout": str(e)}, status_code=500)


@app.delete("/api/emails-wissen")
async def wis_emails():
    """Leegmaken van de e-mailcache (SQLite)."""
    _init_email_db()
    conn = _sqlite3.connect(_DB_PAD)
    try:
        conn.execute("DELETE FROM emails")
        conn.commit()
        return JSONResponse(content={"ok": True, "bericht": "Alle e-mails gewist"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "fout": str(e)})
    finally:
        conn.close()


@app.get("/api/emails")
async def haal_emails_op(verwerkt: str = "nee"):
    """Geeft opgeslagen e-mails terug vanuit SQLite. verwerkt=nee toont alleen onverwerkte."""
    emails = _haal_emails_op_db()
    if not emails:
        return JSONResponse(content={"emails": [], "info": "Nog geen e-mails ontvangen — start de lokale email_poller.py"})
    # Filter verwerkte e-mails tenzij expliciet gevraagd
    if verwerkt == "nee":
        emails = [e for e in emails if not e.get("verwerkt")]
    emails_zonder_data = []
    for e in emails:
        email_slim = {k: v for k, v in e.items() if k != "bijlagen"}
        email_slim["bijlagen"] = [{"naam": b["naam"], "type": b["type"], "heeft_data": bool(b.get("data"))} for b in e.get("bijlagen", [])]
        emails_zonder_data.append(email_slim)
    return JSONResponse(content={"emails": emails_zonder_data})


_TELLERS_CACHE = {"t": 0.0, "orders": 0}


def _tel_orders_te_doen() -> int:
    """Aantal WooCommerce-orders (status processing) zonder verstrekking = het 'Te doen'-aantal
    in de Orders-stroom. Maximaal 1x per 60 sec berekend (WooCommerce-aanroep)."""
    import time as _t
    if _t.time() - _TELLERS_CACHE["t"] < 60:
        return _TELLERS_CACHE["orders"]
    wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
    if not wc_url:
        return _TELLERS_CACHE["orders"]
    try:
        orders_raw, pagina = [], 1
        while True:
            r = http_requests.get(f"{wc_url}/wp-json/wc/v3/orders", headers=_wc_auth(wc_key, wc_secret),
                                  params={"status": "processing", "per_page": 100, "page": pagina}, timeout=20)
            if r.status_code != 200:
                break
            batch = r.json()
            if not batch:
                break
            orders_raw.extend(batch)
            if len(batch) < 100:
                break
            pagina += 1
        vk = _vk_haal([o["id"] for o in orders_raw])
        n = 0
        for o in orders_raw:
            meta = {m["key"]: m["value"] for m in o.get("meta_data", [])}
            if (str(o["id"]) in vk or meta.get("_farmamed_verstrekking", "") == "1" or o.get("created_via") == "admin"
                    or meta.get("_created_via_farmamed")):
                continue   # eigen (door de applicatie aangemaakte) orders tellen niet mee als 'te doen'
            n += 1
        _TELLERS_CACHE.update({"t": _t.time(), "orders": n})
    except Exception as e:
        print(f"[tellers] orders tellen mislukt: {e}")
    return _TELLERS_CACHE["orders"]


@app.get("/api/tellers")
async def api_tellers():
    """Aantallen voor de rode bolletjes in het menu: orders zonder verstrekking, e-mails in de inbox."""
    try:
        emails = len([e for e in _haal_emails_op_db(500) if not e.get("verwerkt")])
    except Exception as e:
        print(f"[tellers] e-mails tellen mislukt: {e}")
        emails = 0
    return JSONResponse(content={"orders": await asyncio.to_thread(_tel_orders_te_doen), "emails": emails})


def _excel_medicijnnaam(wc_naam: str, dosering: str) -> str:
    """Medicijnnaam voor het Excel-bestand, bijv. 'MINOXIDIL TABLET SAW 2.5 MG'.
    WooCommerce-productnamen van variabele producten bevatten alle doseringen en de gekozen variatie
    ('MINOXIDIL TABLET SAW 1,0 MG / 1,25 MG / 2,5 MG - 2,5 mg, 365 tabletten'): die staart wordt eraf gehaald
    en de gekozen dosering uit de variatie (dosering) erachter gezet."""
    naam = (wc_naam or "").split(" - ")[0].strip()
    dos = (dosering or "").strip()
    if dos:
        naam = _zm_re.sub(r"\s+\d[\d.,]*\s*(?:MG|MCG|µG|UG|G|ML|%|IE)\b.*$", "", naam, flags=_zm_re.I).strip()
        naam = f"{naam} {dos}"
    return _zm_re.sub(r"\s+", " ", naam.replace(",", ".") if dos else naam).strip().upper()


@app.post("/api/order-excel")
async def order_naar_excel(request: Request):
    """Schrijft één order naar een Excel-bestand in het vaste formaat (Order / Patiënt / Medicatie & voorschrijver / Bezorgadres)."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from fastapi.responses import Response as _Resp
    from datetime import datetime as _dt
    d = await request.json()

    def tekst(k):
        return str(d.get(k) or "").strip()

    def datum(s, tijd=False):
        s = (s or "").strip()
        for fmt in (("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S") if tijd else ()) + ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                return _dt.strptime(s[:19] if tijd else s[:10], fmt)
            except ValueError:
                continue
        return s or None

    bsn = _zm_re.sub(r"\D", "", tekst("bsn"))
    voornaam = tekst("voornaam")
    achternaam = tekst("achternaam")
    volledig = tekst("naam") or f"{voornaam} {achternaam}".strip()
    email = tekst("email")
    # Met een gekozen dosering (variabel product) gaat de WooCommerce-variatie voor; anders de SmartHUB-artikelnaam
    if tekst("dosering"):
        medicijn = _excel_medicijnnaam(tekst("medicijn"), tekst("dosering"))
    else:
        medicijn = (tekst("artikel_naam") or _excel_medicijnnaam(tekst("medicijn"), "")).upper()
    hoeveelheid = (tekst("verpakking") or tekst("hoeveelheid")).upper()

    rijen = [
        ("Order", "Order", "kop"),
        ("Ordernummer", int(d["order_id"]) if str(d.get("order_id", "")).isdigit() else tekst("order_id"), None),
        ("Organisatie ", "RAB", None),
        ("Systeem ", "Farmamed", None),
        ("Patiënt", "Patiënt", "kop"),
        ("Code ", email, None),
        ("Voorletters ", (voornaam[:1].upper() + ".") if voornaam else "", None),
        ("Voornaam ", voornaam, None),
        ("Achternaam ", achternaam, None),
        ("Volledige naam ", volledig, None),
        ("Geboortedatum ", datum(tekst("geboortedatum")), "datum"),
        ("BSN ", int(bsn) if bsn else "", None),
        ("E-mail ", email, None),
        ("Telefoon ", tekst("telefoon"), None),
        ("Medicatie & voorschrijver", "Medicatie & voorschrijver", "kop"),
        ("Medicijn ", medicijn, None),
        ("Artikelcode ", tekst("artikel_code"), None),
        ("Hoveelheid / Aantal ", hoeveelheid, None),
        ("Gebruik", tekst("gebruiksaanwijzing"), None),
        ("Voorschrift-nummer ", int(d["order_id"]) if str(d.get("order_id", "")).isdigit() else tekst("order_id"), None),
        ("Voorschriftdatum ", datum(tekst("voorschriftdatum"), tijd=True), "datumtijd"),
        ("Voorschrijver ", tekst("voorschrijver"), None),
        ("AGB-code ", int(_zm_re.sub(r"\D", "", tekst("agb_code"))) if _zm_re.sub(r"\D", "", tekst("agb_code")) else "", None),
        ("Bezorgadres", "Bezorgadres", "kop"),
        ("Straat ", tekst("straat"), None),
        ("Postcode ", tekst("postcode").replace(" ", "").upper(), None),
        ("Plaats ", tekst("plaats"), None),
        ("Verzendmethode ", tekst("verzendmethode"), None),
    ]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    kopvulling = PatternFill("solid", fgColor="D9E2F3")
    for i, (label, waarde, soort) in enumerate(rijen, start=1):
        a, b = ws.cell(row=i, column=1, value=label), ws.cell(row=i, column=2, value=waarde if waarde != "" else None)
        if soort == "kop":
            for c in (a, b):
                c.font = Font(bold=True); c.fill = kopvulling
        elif soort == "datum":
            b.number_format = "DD-MM-YYYY"
        elif soort == "datumtijd":
            b.number_format = "DD-MM-YYYY HH:MM:SS"
        if soort != "kop":
            b.alignment = Alignment(horizontal="left")
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 48
    uit = io.BytesIO()
    wb.save(uit)
    bestandsnaam = f"{tekst('order_id')}_Farmamed_{_zm_re.sub(r'[^A-Za-z0-9]+', '_', achternaam) or 'order'}_RAB.xlsx"
    return _Resp(content=uit.getvalue(),
                 media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                 headers={"Content-Disposition": f'attachment; filename="{bestandsnaam}"'})


# ---------------------------------------------------------------------
# WERK-OPMERKINGEN — "actie nodig"-markering op een order of e-mail
# ---------------------------------------------------------------------
# Eén actieve opmerking per order/e-mail (tabel werk_opmerkingen). Verwijderen ('opgelost') verplaatst
# de opmerking naar werk_opmerkingen_log, zodat achteraf te zien blijft wat er speelde en wie het oploste.
_VRAAG_RECEPT_TEKST = (
    "Beste {naam},\n\n"
    "Bedankt voor uw bestelling #{order_id} bij Farmamed. Voor deze bestelling hebben wij helaas nog geen "
    "recept van u ontvangen. Zonder geldig recept kunnen wij uw medicijn niet verstrekken.\n\n"
    "Wilt u ons het recept zo spoedig mogelijk toesturen? Dat kan door een duidelijke foto of scan te mailen "
    "naar info@farmamed.nl, graag met uw ordernummer #{order_id} in het onderwerp.\n\n"
    "Wij zetten uw bestelling in de wacht totdat wij het recept hebben ontvangen. Zodra het recept binnen is, "
    "gaan wij direct verder met de verwerking van uw bestelling.\n\n"
    "Heeft u vragen? Dan kunt u gewoon op deze mail reageren.\n\n"
    "Met vriendelijke groet,\nFarmamed"
)


@app.post("/api/order/{order_id}/vraag-recept-mail")
async def vraag_recept_mail(order_id: int):
    """Stuurt de klant (via WooCommerce: 'notitie aan klant') een vriendelijke vraag om een recept.
    WooCommerce verstuurt de mail zelf met de e-mailinstellingen/-sjabloon van de webshop; de notitie
    blijft ook bij de order staan. De bestelstatus wordt hier bewust NIET gewijzigd."""
    def _doe():
        wc_url = os.getenv("WC_URL", ""); wc_key = os.getenv("WC_KEY", ""); wc_secret = os.getenv("WC_SECRET", "")
        if not (wc_url and wc_key and wc_secret):
            return {"ok": False, "fout": "WooCommerce niet geconfigureerd"}
        basis = f"{wc_url}/wp-json/wc/v3"
        hdrs = _wc_auth(wc_key, wc_secret)   # zelfde headers als de rest van de app (o.a. User-Agent)
        r = http_requests.get(f"{basis}/orders/{order_id}", headers=hdrs, timeout=30)
        r.raise_for_status()
        billing = (r.json().get("billing") or {})
        email = (billing.get("email") or "").strip()
        if not email:
            return {"ok": False, "fout": "Geen e-mailadres bij deze order bekend"}
        naam = (billing.get("first_name") or "").strip() or "klant"
        tekst = _VRAAG_RECEPT_TEKST.format(naam=naam, order_id=order_id)
        n = http_requests.post(f"{basis}/orders/{order_id}/notes", headers=hdrs,
                               json={"note": tekst, "customer_note": True}, timeout=30)
        n.raise_for_status()
        return {"ok": True, "email": email}
    try:
        return await asyncio.to_thread(_doe)
    except Exception as e:
        return {"ok": False, "fout": f"Mail versturen mislukt: {e}"}


_OPM_KLAAR = False


def _opm_init():
    global _OPM_KLAAR
    if _OPM_KLAAR or not _DATABASE_URL:
        return
    conn = _pg_conn(); cur = conn.cursor()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS werk_opmerkingen (
            item_type TEXT NOT NULL, item_id TEXT NOT NULL,
            categorie TEXT, tekst TEXT, door TEXT,
            geplaatst_op TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (item_type, item_id))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS werk_opmerkingen_log (
            id SERIAL PRIMARY KEY, item_type TEXT, item_id TEXT, categorie TEXT, tekst TEXT, door TEXT,
            geplaatst_op TIMESTAMPTZ, opgelost_door TEXT, opgelost_op TIMESTAMPTZ DEFAULT NOW())""")
        conn.commit()
        _OPM_KLAAR = True
    finally:
        cur.close(); conn.close()


def _opm_oplossen(item_type: str, item_id: str, door: str = "") -> bool:
    """Haalt de actieve opmerking weg (en bewaart hem in het logboek)."""
    if not _DATABASE_URL:
        return False
    try:
        _opm_init()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("""INSERT INTO werk_opmerkingen_log (item_type, item_id, categorie, tekst, door, geplaatst_op, opgelost_door)
                           SELECT item_type, item_id, categorie, tekst, door, geplaatst_op, %s
                           FROM werk_opmerkingen WHERE item_type=%s AND item_id=%s""", (door, item_type, item_id))
            cur.execute("DELETE FROM werk_opmerkingen WHERE item_type=%s AND item_id=%s", (item_type, item_id))
            conn.commit()
            return True
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[opmerking] oplossen mislukt: {e}")
        return False


@app.get("/api/opmerkingen")
async def api_opmerkingen(type: str = "order"):
    """Alle actieve opmerkingen van één soort ('order' of 'email'): {id: {categorie, tekst, door, op}}."""
    uit = {}
    if _DATABASE_URL:
        try:
            _opm_init()
            conn = _pg_conn(); cur = conn.cursor()
            try:
                cur.execute("SELECT item_id, categorie, tekst, door, geplaatst_op FROM werk_opmerkingen WHERE item_type=%s", (type,))
                for iid, cat, tekst, door, op in cur.fetchall():
                    uit[str(iid)] = {"categorie": cat or "", "tekst": tekst or "", "door": door or "",
                                     "op": op.astimezone().strftime("%d-%m %H:%M") if op else ""}
            finally:
                cur.close(); conn.close()
        except Exception as e:
            print(f"[opmerking] lezen mislukt: {e}")
            return JSONResponse(content={"opmerkingen": {}, "fout": str(e)})
    return JSONResponse(content={"opmerkingen": uit})


@app.post("/api/opmerking")
async def api_opmerking_plaatsen(request: Request):
    """Plaatst (of overschrijft) de opmerking bij een order/e-mail. Body: {type, id, categorie, tekst, door}."""
    d = await request.json()
    item_type = str(d.get("type") or "").strip()
    item_id = str(d.get("id") or "").strip()
    categorie = str(d.get("categorie") or "").strip()[:80]
    tekst = str(d.get("tekst") or "").strip()[:500]
    door = str(d.get("door") or "").strip()[:40]
    if item_type not in ("order", "email") or not item_id:
        return JSONResponse(content={"ok": False, "fout": "Onbekende order/e-mail"})
    if not categorie and not tekst:
        return JSONResponse(content={"ok": False, "fout": "Kies een reden of typ een opmerking"})
    if not _DATABASE_URL:
        return JSONResponse(content={"ok": False, "fout": "Geen database verbinding"})
    try:
        _opm_init()
        conn = _pg_conn(); cur = conn.cursor()
        try:
            cur.execute("""INSERT INTO werk_opmerkingen (item_type, item_id, categorie, tekst, door) VALUES (%s,%s,%s,%s,%s)
                           ON CONFLICT (item_type, item_id) DO UPDATE
                           SET categorie=EXCLUDED.categorie, tekst=EXCLUDED.tekst, door=EXCLUDED.door, geplaatst_op=NOW()""",
                        (item_type, item_id, categorie, tekst, door))
            conn.commit()
        finally:
            cur.close(); conn.close()
        return JSONResponse(content={"ok": True})
    except Exception as e:
        print(f"[opmerking] plaatsen mislukt: {e}")
        return JSONResponse(content={"ok": False, "fout": str(e)})


@app.post("/api/opmerking/oplossen")
async def api_opmerking_oplossen(request: Request):
    """Haalt de opmerking weg ('opgelost'). Body: {type, id, door}."""
    d = await request.json()
    ok = _opm_oplossen(str(d.get("type") or ""), str(d.get("id") or ""), str(d.get("door") or "")[:40])
    return JSONResponse(content={"ok": ok, "fout": None if ok else "Verwijderen mislukt (zie log)"})


@app.post("/api/email-verwerkt")
async def markeer_email_verwerkt(request: Request):
    """Markeert een e-mail als verwerkt (order aangemaakt) in de database."""
    body = await request.json()
    email_uid = body.get("email_uid", "")
    order_id = body.get("order_id")
    email = _zoek_email_op_uid(email_uid)
    if email:
        email["verwerkt"] = True
        email["order_id"] = order_id
        _sla_email_op(email)
    verplaatst = _verplaats_email_imap(email_uid)
    _opm_oplossen("email", str(email_uid), "afgehandeld")   # een afgehandelde e-mail heeft geen openstaande actie meer
    return JSONResponse(content={"ok": True, "verplaatst": verplaatst})


@app.post("/api/open-email")
async def open_email(request: Request):
    """Haalt volledige e-mailinhoud op uit de cache."""
    body_req = await request.json()
    email_uid = body_req.get("email_uid", "")

    email = _zoek_email_op_uid(email_uid)
    if not email:
        return JSONResponse(content={"fout": "E-mail niet gevonden in cache"})

    return JSONResponse(content={
        "body": email.get("body", ""),
        "bijlagen": [{"naam": b["naam"], "type": b["type"], "heeft_data": bool(b.get("data"))} for b in email.get("bijlagen", [])],
        "type": email.get("type", "overig"),
    })


@app.post("/api/analyseer-email-body")
async def analyseer_email_body(request: Request):
    """Analyseert e-mail body met Claude om patiënt/medicijn info te extraheren."""
    body = await request.json()
    uid = body.get("uid", "")
    email_body = body.get("body", "")
    onderwerp = body.get("onderwerp", "")
    afzender = body.get("afzender", "")

    anthropic_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not anthropic_key:
        return JSONResponse(content={"fout": "Anthropic API niet geconfigureerd"})

    prompt = f"""Analyseer deze e-mail en extraheer de volgende informatie in JSON formaat.

Afzender: {afzender}
Onderwerp: {onderwerp}
Body:
{email_body[:2000]}

BELANGRIJK: e-mails naar recept@farmamed.nl bevatten soms onderaan een
e-mailhandtekening van de apotheekmedewerker zelf (na een afsluiting zoals
"Met vriendelijke groet" / "Groeten" / "Kind regards", meestal met functietitel
of bedrijfsnaam erbij). Als je zo'n handtekeningblok herkent, is dat NOOIT de
patiënt — negeer die specifieke naam/telefoon/e-mail dan.
Extraheer verder gewoon vol vertrouwen wat je ziet: een aparte technische
filter verwijdert automatisch alsnog de bekende namen/e-mailadressen/
telefoonnummers van apotheekmedewerkers uit je antwoord, dus jij hoeft niet
zelf voorzichtig te zijn of iets weg te laten enkel omdat het de enige naam
in de mail is — een korte mail met alleen een achternaam (en evt. woonplaats)
is heel normaal voor een herhaalverzoek en moet gewoon als patiëntnaam
worden geëxtraheerd.

LET OP bij compacte/aaneengesloten regels zonder duidelijke leestekens
(bijv. "JG van de Kraats 20011949 Amitriptyline 10% 5 tubes Soest
0642171184"): segmenteer dit zorgvuldig per informatietype. In dit
voorbeeld is "JG van de Kraats" de naam, "20011949" de geboortedatum
(20-01-1949), "Amitriptyline 10%" het medicijn, "5 tubes" de hoeveelheid,
"Soest" de woonplaats en "0642171184" het telefoonnummer. Zet in
"patient_naam" ALLEEN de naam zelf — geen geboortedatum, medicijn,
plaats of telefoonnummer erin meenemen.

LET OP: sommige Nederlandse achternamen zijn ook gewone woorden (bijv.
"Stuitje", "Bakker", "Visser", "de Boer"). Als een e-mail kort en
dubbelzinnig is (bijv. alleen een los woord, mogelijk met een tikfout),
neem dan toch aan dat het een achternaam is en vul die in bij
"patient_naam" — behandel het niet als een medische term of lichaamsdeel
enkel omdat het woord daar toevallig op lijkt. Twijfel je, kies dan voor
"het is een naam": een verkeerde gok wordt later gecorrigeerd doordat de
apotheker zelf uit een kandidatenlijst kiest, terwijl een gemiste naam
(null) het verzoek helemaal blokkeert.

Geef ALLEEN een JSON object terug, geen uitleg:
{{
  "patient_naam": "volledige naam van de patiënt (niet de apotheek/arts/medewerker), of null",
  "patient_email": "e-mailadres van de patiënt (niet eindigend op @farmamed.nl of @apotheekwoerden.nl, en niet de afzenderhandtekening), of null",
  "geboortedatum": "geboortedatum in DD-MM-YYYY formaat, of null",
  "telefoon": "telefoonnummer van de patiënt indien vermeld (niet het telefoonnummer uit de handtekening), of null",
  "bsn": "BSN-nummer van de patiënt indien vermeld, of null",
  "woonplaats": "woonplaats van de patiënt indien vermeld, of null",
  "medicijn": "gevraagd medicijn of preparaat, of null",
  "hoeveelheid": "hoeveelheid of verpakkingsgrootte, of null",
  "is_herhaalverzoek": true of false,
  "notitie": "korte samenvatting van het verzoek in max 15 woorden"
}}"""

    try:
        import requests as _req
        resp = _req.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": anthropic_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": CLAUDE_MODEL, "max_tokens": 2000, "messages": [{"role": "user", "content": prompt}]},
            timeout=15,
        )
        _anthropic_check(resp)

        tekst = _anthropic_tekst(resp).strip()
        tekst = tekst.replace("```json", "").replace("```", "").strip()
        import json as _json
        return JSONResponse(content=_json.loads(tekst))
    except Exception as e:
        return JSONResponse(content={"fout": str(e)})


def _check_proefpakket_override(recept_data: dict) -> dict:
    """
    Sommige recepten (van specifieke voorschrijvers) noemen 'proefpakket' of
    'proefpakket topicale analgetica' in de opmerkingen — dit medicijn komt
    vaak niet voor in de standaard medicatielijst van de arts, waardoor de
    AI-uitlezing het niet als een concreet medicijn herkent. Een keiharde
    tekstcontrole is hier betrouwbaarder dan een AI-instructie proberen te
    laten onthouden: dit werkt altijd hetzelfde, ongeacht wat het model die
    dag toevallig doet met de instructie in de prompt.
    """
    _trefwoorden = ("proefpakket topicale analgetica", "proefpakket")
    _te_doorzoeken_velden = ("opmerkingen", "gebruiksaanwijzing", "medicijn")
    volledige_tekst = " ".join(str(recept_data.get(veld) or "") for veld in _te_doorzoeken_velden).lower()
    if any(trefwoord in volledige_tekst for trefwoord in _trefwoorden):
        recept_data["medicijn"] = "PROEFBEHANDELING PIJNSTILLENDE CREMES SAW KOPSKY"
    return recept_data


def _recept_ocr_prompt() -> str:
    """
    Prompt voor het uitlezen van een recept — gedeeld door /api/analyseer-recept
    (Balie-upload) en /api/lees-bijlage (e-mailbijlage). Was voorheen in beide
    functies apart uitgeschreven en op een gegeven moment uit elkaar gaan
    lopen (Balie miste de Afzender/Contactpersoon-herkenning en de
    dubbelzinnige-achternamen-instructie) — vandaar nu één centrale versie.
    """
    return """Analyseer dit recept en extraheer de velden als JSON.
Geef ALLEEN JSON terug, geen uitleg of markdown.

BELANGRIJK — structuur van een Nederlands recept (AIS/apotheeksysteem-printout):
- Bovenaan staat vrijwel altijd de ARTS/PRAKTIJK: naam, adres, telefoonnummer,
  AGB-code van de PRAKTIJK. Dit is NOOIT de patiënt, ook al staat het bovenaan.
- Onderaan (vaak na de medicatieregel(s), soms bij een handtekening) staat het
  PATIËNTBLOK: naam, straat + huisnummer, postcode + woonplaats, en vaak ook
  een geboortedatum, BSN, telefoonnummer en/of e-mailadres van de PATIËNT
  (niet van de praktijk). Dit patiëntblok kan een aanhef bevatten zoals "Dhr.",
  "Mevrouw", "Mevr.", gevolgd door een voorletter en achternaam (bijv.
  "Dhr. D. van Dijk" of "Mevrouw G. v. Leeuwen-Damen") — de aanhef zelf hoort
  niet in patient_naam, maar de voorletter(s) en achternaam wel.
- Volgorde binnen het patiëntblok: naam → straat + huisnummer → postcode + woonplaats
  → (indien aanwezig) geboortedatum/BSN/telefoon/e-mail.

BELANGRIJK — telefoon en e-mail van de patiënt: zoek hier ALTIJD apart en
door het GEHELE document naar (niet alleen in het patiëntblok vlak bij de
naam — soms staan ze los, bijv. bij een losse aantekening of onderaan bij
opmerkingen). Vul "telefoon" en "email" NOOIT als null in enkel omdat je ze
niet meteen bij de naam ziet staan: blijf de rest van het document scannen.
De aanwezigheid van woorden als "proefbehandeling" of "proefpakket" (of
andere inhoud) ergens in de opmerkingen is GEEN reden om telefoon of e-mail
over te slaan — die blijven, indien ze ergens op het document staan,
gewoon gezocht en ingevuld worden.

BELANGRIJK — naam-notatie: soms staat de naam als "Achternaam, Voornamen"
(bijv. "H. Woensel, Hermana Eliza Theodora") — herken dit aan de komma, en
neem de VOLLEDIGE naam over zoals die er staat (voorletter(s) + achternaam
vóór de komma, volledige voornamen erna); wij ontleden dit zelf verder.

BELANGRIJK — verwar de patiënt niet met de arts/voorschrijver: een
voorschrijver-naam gaat vaak vooraf door "Arts:", een functietitel
("huisarts", "specialist"), of staat in het praktijk-briefhoofd bovenaan.
Gebruik die naam voor "voorschrijver", nooit voor "patient_naam". Let op:
sommige recepten noemen de arts niet onder het label "Arts:", maar onder
"Afzender" of "Contactpersoon" (vaak met "(huisarts)" erachter) — herken dit
net zo goed als voorschrijver.

BELANGRIJK — dubbelzinnige achternamen: sommige Nederlandse achternamen zijn
ook gewone woorden (bijv. "Stuitje", "Bakker", "Visser", "de Boer"). Behandel
zo'n woord in het patiëntblok gewoon als achternaam, niet als iets anders.
Twijfel je tussen een gok en null? Kies de gok — "patient_naam": null
blokkeert de hele verwerking, terwijl een verkeerde gok later gewoon
gecorrigeerd wordt doordat de apotheker uit een kandidatenlijst kiest.

{
  "recept_datum": "DD-MM-YYYY of null",
  "medicijn": "volledige naam inclusief concentratie",
  "hoeveelheid": "bijv. 30 gram",
  "iter": "herhalingen of null",
  "gebruiksaanwijzing": "instructie na S:",
  "opmerkingen": "eventuele losse opmerkingen/aantekeningen elders op het recept, of null",
  "patient_naam": "volledige naam van de PATIËNT (niet de arts/apotheek), of null",
  "geboortedatum": "DD-MM-YYYY of null",
  "bsn": "BSN-nummer of null",
  "straat": "straat + huisnummer patiënt",
  "postcode_plaats": "postcode + woonplaats patiënt",
  "email": "email patiënt of null",
  "telefoon": "telefoon patiënt of null",
  "voorschrijver": "naam arts (ook als die alleen onder Afzender/Contactpersoon staat)",
  "agb_code": "AGB-code of null",
  "big_nummer": "BIG-nummer of null",
  "geldig": true,
  "vertrouwen": 85
}"""


def _verwerk_recept_data(recept_data: dict) -> dict:
    """
    Nabewerking na het uitlezen van een recept — gedeeld door dezelfde twee
    endpoints als _recept_ocr_prompt() hierboven, om dezelfde reden.
    Proefpakket-detectie (keiharde tekstcontrole), BSN opschonen, en
    spaties uit het e-mailadres verwijderen (OCR leest een e-mailadres soms
    met een spatie erin, bijv. rond de @ of een regelafbreking).
    """
    # Soms antwoordt het model met een LIJST ([{...}, {...}]) i.p.v. één object, bijv. bij een PDF met
    # meerdere recepten/pagina's of als het antwoord toch in blokhaken staat. Neem dan het eerste
    # object met inhoud en bewaar de overige als 'extra_recepten', i.p.v. te crashen op .get().
    if isinstance(recept_data, list):
        objecten = [d for d in recept_data if isinstance(d, dict)]
        if not objecten:
            raise ValueError("onverwacht antwoordformaat van het model (lijst zonder recept)")
        recept_data = objecten[0]
        if len(objecten) > 1:
            recept_data["extra_recepten"] = objecten[1:]
            print(f"[OCR] Model gaf {len(objecten)} recepten terug in één antwoord; eerste gebruikt")
    if not isinstance(recept_data, dict):
        raise ValueError("onverwacht antwoordformaat van het model")
    recept_data = _check_proefpakket_override(recept_data)
    if recept_data.get("bsn"):
        import re as _re
        bsn_clean = _re.sub(r"[^0-9]", "", str(recept_data["bsn"]))
        recept_data["bsn"] = bsn_clean if len(bsn_clean) == 9 else ""
        recept_data["bsn_fout"] = len(bsn_clean) != 9 and len(bsn_clean) > 0
    if recept_data.get("email"):
        recept_data["email"] = "".join(str(recept_data["email"]).split())
    return recept_data


@app.post("/api/lees-bijlage")
async def lees_bijlage(request: Request):
    """Haalt bijlage op uit e-mailcache, genereert preview en leest recept uit."""
    body = await request.json()
    email_uid = body.get("email_uid", "")
    bijlage_index = body.get("bijlage_index", 0)

    email = _zoek_email_op_uid(email_uid)
    if not email:
        return JSONResponse(content={"fout": "E-mail niet gevonden in cache"})

    bijlagen = email.get("bijlagen", [])
    if bijlage_index >= len(bijlagen):
        return JSONResponse(content={"fout": "Bijlage niet gevonden"})

    bijlage = bijlagen[bijlage_index]
    try:
        inhoud = base64.b64decode(bijlage["data"])
    except Exception:
        return JSONResponse(content={"fout": "Bijlagedata onleesbaar"})

    ct = bijlage.get("type", "application/pdf")
    naam = bijlage.get("naam", "recept")

    # Alleen PDF en gangbare afbeeldingsformaten zijn een leesbaar recept voor
    # Claude's vision. Andere bijlagetypes (bijv. audio/* van een voicemail-
    # bericht) kunnen geen recept bevatten — sla de (dure en gegarandeerd
    # mislukkende) OCR-aanroep dan over en geef dat expliciet door, zodat de
    # front-end kan terugvallen op het analyseren van de e-mailtekst zelf.
    _ONDERSTEUNDE_TYPES = ("application/pdf", "image/jpeg", "image/jpg", "image/png", "image/gif", "image/webp")
    is_ondersteund = ct in _ONDERSTEUNDE_TYPES or naam.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp"))
    if not is_ondersteund:
        return JSONResponse(content={
            "fout": f"Bijlage '{naam}' ({ct}) is geen leesbaar recept — waarschijnlijk een voicemail of ander bestandstype.",
            "niet_ondersteund": True,
        })

    # Preview genereren
    preview = None
    if ct == "application/pdf" or naam.lower().endswith(".pdf"):
        try:
            import fitz
            doc = fitz.open(stream=inhoud, filetype="pdf")
            pix = doc[0].get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
            preview = f"data:image/jpeg;base64,{base64.standard_b64encode(pix.tobytes('jpeg')).decode()}"
        except Exception:
            pass
    else:
        preview = f"data:{ct};base64,{base64.standard_b64encode(inhoud).decode()}"

    # OCR via Claude
    is_pdf = ct == "application/pdf" or naam.lower().endswith(".pdf")
    b64 = base64.standard_b64encode(inhoud).decode()
    document_blok = {
        "type": "document" if is_pdf else "image",
        "source": {
            "type": "base64",
            "media_type": "application/pdf" if is_pdf else ct,
            "data": b64
        }
    }

    prompt = _recept_ocr_prompt()

    try:
        api_resp = http_requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 4000,
                "messages": [{"role": "user", "content": [document_blok, {"type": "text", "text": prompt}]}],
            },
            timeout=60,
        )
        _anthropic_check(api_resp)
        tekst = _anthropic_tekst(api_resp).strip().replace("```json", "").replace("```", "").strip()
        recept_data = json.loads(tekst)
        recept_data = _verwerk_recept_data(recept_data)

        # Verrijk met WooCommerce-data
        wc_url = os.getenv("WC_URL", "")
        wc_key = os.getenv("WC_KEY", "")
        wc_secret = os.getenv("WC_SECRET", "")
        if all([wc_url, wc_key, wc_secret]):
            recept_data = await _verrijk_met_woocommerce(recept_data, wc_url, wc_key, wc_secret)

        # Sla bijlagedata op in cache voor latere download
        email_cached = _zoek_email_op_uid(email_uid)
        if email_cached:
            bijlagen_cache = email_cached.get("bijlagen", [])
            if bijlage_index < len(bijlagen_cache):
                bijlagen_cache[bijlage_index]["data"] = b64
                email_cached["bijlagen"] = bijlagen_cache
                _sla_email_op(email_cached)

        return JSONResponse(content={"preview": preview, "recept": recept_data})
    except Exception as e:
        return JSONResponse(content={"preview": preview, "fout": str(e)})
