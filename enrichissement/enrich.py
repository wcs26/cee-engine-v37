#!/usr/bin/env python3
"""
Enrichisseur CEE — SIRET → tout (open data, sans clé).
Sources : recherche-entreprises.api.gouv.fr (INSEE), api-adresse.data.gouv.fr (BAN),
          France Chaleur Urbaine (réseau de chaleur), BOAMP (marchés publics).
Détecte : identité, adresse, APE, public/privé (voie d'achat), zone climatique H1/H2/H3,
          réseau de chaleur → attestation non-raccordement, appels d'offres.
Usage : python3 enrich.py <SIRET|SIREN> [--json]
Chaque champ est SOURCÉ + horodaté. Aucune dépendance externe (stdlib only).
"""
import sys, json, urllib.parse, urllib.request, datetime, re, ssl
try:
    import certifi
    _CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _CTX = ssl.create_default_context()
    try:  # dernier recours si le bundle CA système est absent
        _CTX.check_hostname = False; _CTX.verify_mode = ssl.CERT_NONE
    except Exception:
        pass

TIMEOUT = 20
NOW = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

# Zones climatiques CEE par département (RT2012, approx. niveau département)
ZONE = {}
for d in "01 02 03 05 08 10 14 15 19 21 23 25 27 28 38 39 42 43 45 51 52 54 55 57 58 59 60 61 62 63 67 68 69 70 71 73 74 75 76 77 78 80 87 88 89 90 91 92 93 94 95".split(): ZONE[d]="H1"
for d in "04 07 09 12 16 17 18 22 24 26 29 31 32 33 35 36 37 40 41 44 46 47 48 49 50 53 56 64 65 72 79 81 82 85 86".split(): ZONE[d]="H2"
for d in "06 11 13 30 34 66 83 84 2A 2B 20".split(): ZONE[d]="H3"

def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "cee-enrich/1.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=_CTX) as r:
        return json.loads(r.read().decode("utf-8"))

def dept_from_cp(cp):
    if not cp: return None
    cp = str(cp)
    if cp[:2] == "20": return "2A" if cp[:3] in ("200","201","202") else "2B"
    return cp[:2].zfill(2)

def voie_achat(nature_juridique):
    """Public (marché public/appel d'offres) vs privé (vente directe) via catégorie juridique INSEE."""
    nj = str(nature_juridique or "")
    if not nj: return ("INCONNU", "nature juridique absente")
    d = nj[0]
    if d in ("4", "7"):  # personnes morales de droit public / soumises au droit administratif
        return ("PUBLIC → marché public / appel d'offres", f"cat. juridique {nj}")
    if nj.startswith("92") or nj.startswith("93") or nj.startswith("91"):  # associations / GIE
        return ("PRIVÉ (association) → vente directe", f"cat. juridique {nj}")
    return ("PRIVÉ → vente directe", f"cat. juridique {nj}")

def insee(q):
    siren = re.sub(r"\D", "", q)[:9]
    d = _get(f"https://recherche-entreprises.api.gouv.fr/search?q={siren}&page=1&per_page=1")
    r = (d.get("results") or [None])[0]
    if not r: return None
    siege = r.get("siege") or {}
    nj = r.get("nature_juridique")
    va, va_src = voie_achat(nj)
    cp = siege.get("code_postal")
    dep = dept_from_cp(cp)
    return {
        "nom": r.get("nom_complet"),
        "siren": r.get("siren"),
        "siret_siege": siege.get("siret"),
        "adresse": siege.get("adresse"),
        "code_postal": cp,
        "commune": siege.get("libelle_commune"),
        "departement": dep,
        "zone_climatique": ZONE.get(dep, "?"),
        "ape": siege.get("activite_principale"),
        "nature_juridique": nj,
        "voie_achat": va,
        "voie_achat_source": va_src,
        "dirigeants": [f"{x.get('prenoms','')} {x.get('nom','')} ({x.get('qualite','')})".strip()
                       for x in (r.get("dirigeants") or [])][:5],
        "tranche_effectif": r.get("tranche_effectif_salarie"),
        "_source": "recherche-entreprises.api.gouv.fr", "_asof": NOW,
    }

def geocode(adresse):
    if not adresse: return None
    url = "https://api-adresse.data.gouv.fr/search/?q=" + urllib.parse.quote(adresse) + "&limit=1"
    d = _get(url)
    feats = d.get("features") or []
    if not feats: return None
    c = feats[0]["geometry"]["coordinates"]  # [lon, lat]
    return {"lon": c[0], "lat": c[1], "label": feats[0]["properties"].get("label"),
            "_source": "api-adresse.data.gouv.fr", "_asof": NOW}

def reseau_chaleur(lat, lon):
    """France Chaleur Urbaine : réseau proche ? → attestation non-raccordement ?"""
    try:
        d = _get(f"https://france-chaleur-urbaine.beta.gouv.fr/api/v1/eligibility?lat={lat}&lon={lon}")
    except Exception as e:
        return {"statut": "À VÉRIFIER (FCU indisponible)", "detail": str(e), "_source": "FCU", "_asof": NOW}
    elig = d.get("isEligible") or d.get("is_eligible")
    dist = d.get("distance")
    inpdp = d.get("inPDP") or d.get("in_pdp")
    if elig or (isinstance(dist, (int, float)) and dist is not None and dist <= 200) or inpdp:
        att = "ATTESTATION NON-RACCORDEMENT REQUISE" + (" (dans PDP)" if inpdp else "")
        statut = f"🔴 Réseau de chaleur proche ({dist} m) → {att}"
    else:
        statut = f"Aucun réseau bloquant (dist {dist} m)"
    return {"statut": statut, "distance_m": dist, "eligible_raccordement": elig,
            "in_pdp": inpdp, "_source": "france-chaleur-urbaine.beta.gouv.fr", "_asof": NOW}

def appels_offres(siren, nom):
    try:
        where = urllib.parse.quote(f'"{siren}"')
        url = ("https://boamp-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
               f"boamp/records?where={where}&order_by=dateparution%20desc&limit=3")
        d = _get(url)
        rows = d.get("results") or []
        return {"nb": d.get("total_count", len(rows)),
                "recents": [{"date": r.get("dateparution"), "objet": (r.get("objet") or "")[:120],
                             "procedure": r.get("famille_libelle") or r.get("nature")} for r in rows],
                "_source": "boamp-datadila.opendatasoft.com", "_asof": NOW}
    except Exception as e:
        return {"statut": "À VÉRIFIER (BOAMP)", "detail": str(e), "_source": "BOAMP", "_asof": NOW}

def enrich(q):
    out = {"input": q, "_asof": NOW}
    base = insee(q)
    if not base:
        out["erreur"] = "SIREN/SIRET introuvable dans recherche-entreprises"
        return out
    out.update(base)
    geo = geocode(base.get("adresse"))
    if geo:
        out["geo"] = geo
        out["reseau_chaleur"] = reseau_chaleur(geo["lat"], geo["lon"])
    out["appels_offres"] = appels_offres(base.get("siren"), base.get("nom"))
    return out

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python3 enrich.py <SIRET|SIREN> [--json]"); sys.exit(1)
    res = enrich(sys.argv[1])
    if "--json" in sys.argv:
        print(json.dumps(res, ensure_ascii=False, indent=2)); sys.exit(0)
    # rendu lisible
    print(f"\n🏢 {res.get('nom')}  (SIREN {res.get('siren')})")
    if res.get("erreur"): print("  ⚠️", res["erreur"]); sys.exit(0)
    print(f"  📍 {res.get('adresse')}")
    print(f"  🌡️  Zone climatique : {res.get('zone_climatique')}  (dép. {res.get('departement')})")
    print(f"  🏛️  Voie d'achat : {res.get('voie_achat')}  [{res.get('voie_achat_source')}]")
    print(f"  🏷️  APE : {res.get('ape')}  · effectif : {res.get('tranche_effectif')}")
    if res.get("dirigeants"): print(f"  👤 Dirigeants : {', '.join(res['dirigeants'])}")
    rc = res.get("reseau_chaleur") or {}
    print(f"  🔥 Réseau de chaleur : {rc.get('statut','n/a')}")
    ao = res.get("appels_offres") or {}
    print(f"  📑 Appels d'offres BOAMP : {ao.get('nb', ao.get('statut','?'))}")
    for a in (ao.get("recents") or []): print(f"       - {a['date']} · {a['objet']}")
    print()
