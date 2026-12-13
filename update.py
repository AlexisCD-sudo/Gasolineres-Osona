#!/usr/bin/env python3
"""Descarrega els preus de tota Espanya del Ministeri i desa data.json en format compacte.

Per a Catalunya afegeix també la comarca de cada gasolinera.
"""
import json
import csv
import io
import email.utils
import math
from datetime import datetime
import re
import ssl
import subprocess
import time
import unicodedata
import urllib.request

# El Ministeri ha mogut el servei a una adreça nova. Es prova primer la nova i, si falla, l'antiga.
APIS = [
    "https://energia.serviciosmin.gob.es/ServiciosRESTCarburantes/PreciosCarburantes/EstacionesTerrestres/",
    "https://sedeaplicaciones.minetur.gob.es/ServiciosRESTCarburantes/PreciosCarburantes/EstacionesTerrestres/",
]
XLS_URLS = [
    "https://geoportalgasolineras.es/resources/files/preciosEESS_es.xls",
    "https://geoportalgasolineras.es/geoportal/resources/files/preciosEESS_es.xls",
]
PREUS_CSV_URL = "https://preciosgasolina.es/datos/gasolineras-hoy.csv"
COMARQUES_URL = ("https://raw.githubusercontent.com/jorvixsky/geocatalunya/"
                 "main/comarques_municipis.json")

FUELS = [
    "Precio Gasolina 95 E5",
    "Precio Gasolina 98 E5",
    "Precio Gasoleo A",
    "Precio Gasoleo Premium",
]
PROV_CAT = {"barcelona", "girona", "gerona", "lleida", "lerida", "tarragona"}
MAX_KM_VEI = 15  # una gasolinera sense nom reconegut agafa la comarca de la més propera


def num(v):
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return None


def norm(s):
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]", "", s)


def reordena(nom):
    """'Hospitalet de Llobregat (L')' o 'Hospitalet de Llobregat, L'' -> "L'Hospitalet de Llobregat"."""
    nom = (nom or "").strip()
    m = re.match(r"^(.*?)\s*\(\s*(els|les|el|la|l['’´]?)\s*\)$", nom, re.I)
    if not m:
        m = re.match(r"^(.*?),\s*(els|les|el|la|l['’´]?)$", nom, re.I)
    if not m:
        return nom
    base, art = m.group(1), m.group(2)
    return art + base if art[-1] in "'’´" else art + " " + base


def construeix_mapa(raw):
    """{'Vallès Oriental (41)': [{'city_name': 'Granollers', ...}]} -> {nom normalitzat: comarca}"""
    mapa = {}
    for clau, munis in raw.items():
        comarca = re.sub(r"\s*\(\d+\)\s*$", "", clau).strip()
        for m in munis:
            mapa[norm(reordena(m["city_name"]))] = comarca
    return mapa


def carrega_comarques():
    try:
        req = urllib.request.Request(COMARQUES_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            mapa = construeix_mapa(json.loads(r.read().decode("utf-8")))
        if len(mapa) < 500:
            raise ValueError("massa pocs municipis: %d" % len(mapa))
        return mapa
    except Exception as ex:
        print("Comarques no disponibles (es continua només amb províncies):", ex)
        return {}


def km(a, b, c, d):
    r = math.pi / 180
    x = math.sin((c - a) * r / 2) ** 2 + math.cos(a * r) * math.cos(c * r) * math.sin((d - b) * r / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


def assigna_comarques(estacions, provincies, mapa):
    """Omple e[11] amb el nom de la comarca (o None). Retorna la llista de comarques."""
    if not mapa:
        return []
    cat = [e for e in estacions if norm(provincies[e[3]]) in PROV_CAT]
    for e in cat:
        e[11] = mapa.get(norm(reordena(e[2])))
    conegudes = [e for e in cat if e[11]]
    per_veinat = 0
    for e in cat:
        if e[11]:
            continue
        millor, dist = None, MAX_KM_VEI
        for o in conegudes:
            d = km(e[5], e[6], o[5], o[6])
            if d <= dist:
                millor, dist = o, d
        if millor:
            e[11] = millor[11]
            per_veinat += 1
    sense = sum(1 for e in cat if not e[11])
    print("Catalunya: %d gasolineres, %d per nom, %d per veïnatge, %d sense comarca"
          % (len(cat), len(conegudes), per_veinat, sense))
    return sorted({e[11] for e in cat if e[11]}, key=norm)


def fetch_xls():
    """Fallback oficial: descarrega i converteix l'Excel públic del Geoportal."""
    import xlrd

    contingut = None
    errors = []
    for base_url in XLS_URLS:
        # Evita que una caché intermèdia retorni un XLS antic amb el mateix nom.
        url = base_url + ("&" if "?" in base_url else "?") + "nocache=" + str(time.time_ns())
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; BenzineresOsona/1.0)",
                "Accept": "application/vnd.ms-excel,application/octet-stream,*/*",
                "Cache-Control": "no-cache, no-store, max-age=0",
                "Pragma": "no-cache",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                contingut = r.read()
            if len(contingut) >= 100_000:
                print("XLS descarregat des de", base_url, "-", len(contingut), "bytes")
                break
            raise ValueError("fitxer massa petit (%d bytes)" % len(contingut))
        except Exception as ex:
            errors.append("%s: %s" % (base_url, ex))
            contingut = None
    if contingut is None:
        raise ValueError("no s'ha pogut descarregar cap XLS: " + " | ".join(errors))
    if len(contingut) < 100_000:
        raise ValueError("el fitxer XLS és massa petit (%d bytes)" % len(contingut))

    llibre = xlrd.open_workbook(file_contents=contingut)
    full = llibre.sheet_by_index(0)

    def capcalera(v):
        return norm(str(v or ""))

    aliases = {
        "provincia": ("provincia",),
        "municipio": ("municipio",),
        "direccion": ("direccion",),
        "rotulo": ("rotulo",),
        "horario": ("horario",),
        "latitud": ("latitud",),
        "longitud": ("longitud", "longitudwgs84"),
        "g95": ("preciogasolina95e5",),
        "g98": ("preciogasolina98e5",),
        "diesel": ("preciogasoleoa",),
        "dieselpremium": ("preciogasoleopremium",),
        "fecha": ("tomadedatos", "fecha"),
    }

    cap, indices = None, {}
    for fila in range(min(full.nrows, 25)):
        valors = [capcalera(full.cell_value(fila, c)) for c in range(full.ncols)]
        trobats = {}
        for nom, opcions in aliases.items():
            for opcio in opcions:
                if opcio in valors:
                    trobats[nom] = valors.index(opcio)
                    break
        requerits = ("provincia", "municipio", "direccion", "rotulo", "horario",
                     "latitud", "longitud", "g95", "g98", "diesel", "dieselpremium")
        if all(k in trobats for k in requerits):
            cap, indices = fila, trobats
            break
    if cap is None:
        raise ValueError("no s'han reconegut les columnes de l'Excel oficial")

    def valor(fila, camp):
        c = full.cell(fila, indices[camp])
        if c.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
            return ""
        if camp == "fecha" and c.ctype == xlrd.XL_CELL_DATE:
            return xlrd.xldate_as_datetime(c.value, llibre.datemode).strftime("%d/%m/%Y %H:%M:%S")
        return c.value

    estacions, data = [], ""
    for fila in range(cap + 1, full.nrows):
        prov = str(valor(fila, "provincia") or "").strip()
        municipi = str(valor(fila, "municipio") or "").strip()
        lat, lon = num(valor(fila, "latitud")), num(valor(fila, "longitud"))
        if not prov or not municipi or lat is None or lon is None:
            continue
        if not data and "fecha" in indices:
            data = str(valor(fila, "fecha") or "").strip()
        estacions.append({
            "Provincia": prov,
            "Municipio": municipi,
            "Dirección": str(valor(fila, "direccion") or "").strip(),
            "Rótulo": str(valor(fila, "rotulo") or "").strip(),
            "Horario": str(valor(fila, "horario") or "").strip(),
            "Latitud": str(lat).replace(".", ","),
            "Longitud (WGS84)": str(lon).replace(".", ","),
            "Precio Gasolina 95 E5": valor(fila, "g95"),
            "Precio Gasolina 98 E5": valor(fila, "g98"),
            "Precio Gasoleo A": valor(fila, "diesel"),
            "Precio Gasoleo Premium": valor(fila, "dieselpremium"),
        })

    if len(estacions) < 1000:
        raise ValueError("l'Excel només conté %d estacions vàlides; no es publica" % len(estacions))
    if not data:
        raise ValueError("l'Excel no inclou cap data de presa de dades; no es publica per evitar una data inventada")
    from datetime import datetime
    data_dt = None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            data_dt = datetime.strptime(data, fmt)
            break
        except ValueError:
            pass
    if data_dt is None:
        raise ValueError("format de data de l'Excel no reconegut: %r" % data)
    antiguitat_h = (datetime.now() - data_dt).total_seconds() / 3600
    if antiguitat_h > 36 or antiguitat_h < -3:
        raise ValueError("l'Excel conté dades massa antigues o una data futura: %s (%.1f hores)" % (data, antiguitat_h))
    print("Descàrrega OK des del Geoportal oficial (XLS):", len(estacions), "estacions; data", data)
    return {"Fecha": data, "ListaEESSPrecio": estacions}



def fetch_preciosgasolina():
    """Fallback nacional: CSV complet de Gasolina hoy, basat en dades del Ministeri."""
    req = urllib.request.Request(
        PREUS_CSV_URL + "?nocache=" + str(time.time_ns()),
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; BenzineresOsona/1.0)",
            "Accept": "text/csv,text/plain,*/*",
            "Cache-Control": "no-cache, no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        contingut = r.read().decode("utf-8-sig")
        last_modified = r.headers.get("Last-Modified")

    data_dt = None
    if last_modified:
        try:
            data_dt = email.utils.parsedate_to_datetime(last_modified)
        except (TypeError, ValueError):
            data_dt = None

    if data_dt is None:
        for linia in contingut.splitlines()[:5]:
            if not linia.lstrip().startswith("#"):
                continue
            candidats = re.findall(
                r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?",
                linia,
            )
            for candidat in candidats:
                try:
                    data_dt = datetime.fromisoformat(candidat.replace("Z", "+00:00"))
                    break
                except ValueError:
                    pass
            if data_dt:
                break

    if data_dt is None:
        raise ValueError("el CSV de Gasolina hoy no inclou una data d'actualització verificable")

    from zoneinfo import ZoneInfo
    if data_dt.tzinfo is None:
        data_dt = data_dt.replace(tzinfo=ZoneInfo("Europe/Madrid"))
    data_dt = data_dt.astimezone(ZoneInfo("Europe/Madrid"))
    antiguitat_h = (datetime.now(ZoneInfo("Europe/Madrid")) - data_dt).total_seconds() / 3600
    data = data_dt.strftime("%d/%m/%Y %H:%M")
    if antiguitat_h > 36 or antiguitat_h < -3:
        raise ValueError("el CSV de Gasolina hoy conté dades massa antigues o una data futura: %s (%.1f hores)" % (data, antiguitat_h))

    files_csv = [linia for linia in contingut.splitlines() if linia.strip() and not linia.lstrip().startswith("#")]
    lector = csv.DictReader(io.StringIO("\n".join(files_csv)))
    if not lector.fieldnames:
        raise ValueError("el CSV de Gasolina hoy no conté cap capçalera")

    def camp(fila, nom, *alternatives):
        normalitzada = {norm(str(k).lstrip("\ufeff")): v for k, v in fila.items() if k is not None}
        for clau in (nom,) + alternatives:
            valor = normalitzada.get(norm(clau))
            if valor is not None:
                return str(valor).strip()
        return ""

    estacions = []
    for fila in lector:
        prov = camp(fila, "provincia")
        municipi = camp(fila, "municipio", "municipi")
        lat = num(camp(fila, "latitud"))
        lon = num(camp(fila, "longitud"))
        if not prov or not municipi or lat is None or lon is None:
            continue
        oberta24 = norm(camp(fila, "abierta_24h", "oberta_24h")) in ("si", "sí", "true", "1", "yes")
        estacions.append({
            "Provincia": prov,
            "Municipio": municipi,
            "Dirección": camp(fila, "direccion", "direcció"),
            "Rótulo": camp(fila, "rotulo", "rótulo", "marca"),
            "Horario": camp(fila, "horario", "horari") or ("L-D: 24H" if oberta24 else "Horari no informat"),
            "Latitud": str(lat),
            "Longitud (WGS84)": str(lon),
            "Precio Gasolina 95 E5": camp(fila, "gasolina_95_eur_l"),
            "Precio Gasolina 98 E5": camp(fila, "gasolina_98_eur_l"),
            "Precio Gasoleo A": camp(fila, "gasoleo_a_eur_l"),
            "Precio Gasoleo Premium": camp(fila, "gasoleo_premium_eur_l"),
        })

    if len(estacions) < 1000:
        raise ValueError("el CSV de Gasolina hoy només conté %d estacions vàlides; no es publica" % len(estacions))
    print("Descàrrega OK des de Gasolina hoy (CSV nacional):", len(estacions), "estacions; data", data)
    return {"Fecha": data, "ListaEESSPrecio": estacions}


def fetch():
    ctx = ssl.create_default_context()
    ctx.options |= 0x4  # OP_LEGACY_SERVER_CONNECT
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    for url in APIS:
        host = url.split("/")[2]
        for attempt in range(2):
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=90, context=ctx) as r:
                    dades = json.loads(r.read().decode("utf-8-sig"))
                if dades.get("ListaEESSPrecio"):
                    print("Descàrrega OK des de", host)
                    return dades
                print(host, "ha respost sense gasolineres")
            except Exception as ex:
                print(host, "urllib intent", attempt + 1, "ha fallat:", ex)
            try:
                out = subprocess.run(
                    ["curl", "-sS", "--fail", "-L", "-A", "Mozilla/5.0", "-m", "120", url],
                    capture_output=True, check=True)
                dades = json.loads(out.stdout.decode("utf-8-sig"))
                if dades.get("ListaEESSPrecio"):
                    print("Descàrrega OK (curl) des de", host)
                    return dades
            except Exception as ex:
                print(host, "curl intent", attempt + 1, "ha fallat:", ex)
            time.sleep(5)

    try:
        return fetch_xls()
    except Exception as ex:
        print("Geoportal XLS també ha fallat:", ex)
    try:
        return fetch_preciosgasolina()
    except Exception as ex:
        print("Gasolina hoy CSV també ha fallat:", ex)
    raise SystemExit("No s'han pogut descarregar les dades (API, XLS i CSV alternatiu no disponibles)")


def main():
    raw = fetch()
    provincies = []
    estacions = []
    for e in raw.get("ListaEESSPrecio", []):
        lat = num(e.get("Latitud"))
        lon = num(e.get("Longitud (WGS84)"))
        if lat is None or lon is None:
            continue
        prov = (e.get("Provincia") or "").title()
        if prov not in provincies:
            provincies.append(prov)
        estacions.append([
            (e.get("Rótulo") or "").title(),
            (e.get("Dirección") or "").title(),
            (e.get("Municipio") or "").title(),
            provincies.index(prov),
            e.get("Horario") or "",
            round(lat, 5),
            round(lon, 5),
        ] + [num(e.get(f)) for f in FUELS] + [None])  # e[11] = comarca

    comarques = assigna_comarques(estacions, provincies, carrega_comarques())
    idx = {c: i for i, c in enumerate(comarques)}
    for e in estacions:
        e[11] = idx.get(e[11], -1)

    ordre = sorted(range(len(provincies)), key=lambda i: provincies[i])
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump({"actualitzat": raw.get("Fecha"), "provincies": provincies, "ordre": ordre,
                   "comarques": comarques, "e": estacions},
                  f, ensure_ascii=False, separators=(",", ":"))
    print(len(estacions), "gasolineres desades,", len(comarques), "comarques")


if __name__ == "__main__":
    main()
