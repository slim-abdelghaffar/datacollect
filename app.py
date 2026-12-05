"""NEXTSTEP DataCollect — plateforme de collecte vCenter et génération de BOM."""
import io
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime

from flask import Flask, jsonify, redirect, render_template, request, send_file, session
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import demo
import mailer
import openshift_collector as osc
import pricing
import vcenter_collector as vc

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_VCENTER = os.environ.get("DATACOLLECT_VCENTER", "https://192.168.99.100/ui/")

# Sites vCenter proposés à la connexion (chacun avec son propre VPN). Libellés modifiables ici.
VCENTER_SITES = [
    {"id": "dx", "label": "Datacenter DX", "url": "https://192.168.99.100/ui/", "vpn": "VPN du datacenter DX"},
    {"id": "site2", "label": "Site 2", "url": "https://192.168.94.100/ui/", "vpn": "VPN du site 2"},
]

app = Flask(__name__)
app.secret_key = os.environ.get("DATACOLLECT_SECRET") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict")

# Sessions en mémoire uniquement (les mots de passe ne sont jamais écrits sur disque)
SESSIONS = {}
LOCK = threading.Lock()
PRICELIST = {"data": pricing.load_pricelist()}
DATE_CACHE = {}  # vCenter -> {moid: date estimée}, conservé entre les recollectes

# Registre PERMANENT des dates de création exactes (saisies ou importées), par plateforme/hôte puis UUID de VM
DATES_FILE = os.path.join(BASE_DIR, "data", "dates_creation.json")
DATES_LOCK = threading.Lock()
EXACT_SOURCES = {"manual", "vm", "attribute", "event", "k8s"}


def _load_registry():
    try:
        with open(DATES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def _save_registry(reg):
    os.makedirs(os.path.dirname(DATES_FILE), exist_ok=True)
    tmp = DATES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATES_FILE)


def _vm_key(v):
    return v.get("uuid") or v.get("id")


def apply_registry(s):
    """La date saisie/importée remplace toute autre source (c'est la date de référence pour la facturation)."""
    data = s.get("data") or {}
    reg = _load_registry().get(s["host"], {})
    for v in data.get("vms", []):
        e = reg.get(_vm_key(v))
        if e and e.get("date"):
            if v.get("created_source") != "manual":
                v["created_auto"], v["created_auto_source"] = v.get("created"), v.get("created_source")
            v["created"], v["created_source"] = e["date"], "manual"
            v["created_note"] = e.get("note") or ""


def current():
    tok = session.get("tok")
    return SESSIONS.get(tok) if tok else None


def _run_collect(s):
    def progress(pct, msg):
        s["job"].update(progress=pct, message=msg)

    s["job"] = {"state": "running", "progress": 1, "message": "Démarrage…", "started": time.time()}
    try:
        if s["demo"]:
            for p, m in ((20, "Lecture de l'arborescence…"), (55, "Collecte des VM…"), (85, "Consolidation…")):
                progress(p, m)
                time.sleep(0.4)
            s["data"] = demo.generate(platform=s["platform"])
        elif s["platform"] == "openshift":
            s["data"] = osc.collect(s["client"], s["site"], progress)
        else:
            if not vc.is_alive(s["si"]):
                progress(2, "Reconnexion à vCenter…")
                s["si"] = vc.connect(s["host"], s["user"], s["pwd"], s["port"])
            cache = DATE_CACHE.setdefault(s["host"], {})
            s["data"] = vc.collect(s["si"], s["host"], s["port"], s["user"], s["pwd"], progress, date_cache=cache)
        apply_registry(s)
        s["job"].update(state="done", progress=100, message=f"{len(s['data']['vms'])} VM collectées")
    except Exception as e:  # noqa: BLE001
        s["job"].update(state="error", message=f"Erreur de collecte : {e}")
        return
    manual_ids = {v["id"] for v in (s.get("data") or {}).get("vms", []) if v.get("created_source") == "manual"}
    pending = [p for p in ((s.get("data") or {}).get("pending_dates") or []) if p["id"] not in manual_ids]
    if pending and not s["demo"] and s.get("platform") == "vmware":
        threading.Thread(target=_run_dates, args=(s, pending), daemon=True).start()
    else:
        s["dates"] = {"state": "done", "done": 0, "total": 0, "found": 0}


def _run_dates(s, pending):
    """Estimation des dates manquantes en arrière-plan : les données sont déjà affichées pendant ce temps."""
    data = s["data"]
    by_id = {v["id"]: v for v in data["vms"]}
    cache = DATE_CACHE.setdefault(s["host"], {})
    st = s["dates"] = {"state": "running", "done": 0, "total": len(pending), "found": 0}
    lock = threading.Lock()

    def on_result(moid, iso):
        with lock:
            st["done"] += 1
            if iso and moid in by_id and by_id[moid].get("created_source") != "manual":
                by_id[moid]["created"], by_id[moid]["created_source"] = iso, "files"
                cache[moid] = iso
                st["found"] += 1

    try:
        vc.estimate_dates(s["si"], pending, on_result, should_stop=lambda: s.get("data") is not data)
        st["state"] = "done"
    except Exception as e:  # noqa: BLE001
        st.update(state="error", message=str(e))


def start_collect(s):
    if s.get("job", {}).get("state") == "running":
        return
    threading.Thread(target=_run_collect, args=(s,), daemon=True).start()


# ------------------------------------------------------------------ pages
@app.get("/")
def index():
    if not current():
        return redirect("/login")
    return render_template("app.html")


@app.get("/login")
def login_page():
    sites = [{**s, "sso_url": osc.token_request_url(s)} for s in osc.SITES]
    return render_template("login.html", default_vcenter=DEFAULT_VCENTER, openshift_sites=sites, vcenter_sites=VCENTER_SITES)


@app.get("/api/openshift/sso-url")
def api_sso_url():
    """URL de la page « Display Token » via SSO (Authfort + OTP), après relecture publique de la console."""
    site = osc.site_by_id(request.args.get("site", ""))
    if not site:
        return jsonify(error="Site inconnu"), 400
    return jsonify(url=osc.token_request_url(osc.discover(site)))


# ------------------------------------------------------------------ API
@app.post("/api/login")
def api_login():
    body = request.get_json(force=True) or {}
    is_demo = bool(body.get("demo"))
    platform = "openshift" if body.get("platform") == "openshift" else "vmware"
    s = {"demo": is_demo, "platform": platform, "job": {}, "data": None, "login_at": datetime.now().isoformat()}
    if is_demo:
        s.update(host="demo-openshift.nextstep.local" if platform == "openshift" else "demo.nextstep.local",
                 port=443, user="demo@nextstep", pwd=None, si=None)
    elif platform == "openshift":
        site = osc.site_by_id(body.get("site", ""))
        if not site:
            return jsonify(error="Choisissez un site OpenShift."), 400
        site = osc.discover(site)
        try:
            if body.get("method") == "local":
                user, pwd = (body.get("username") or "").strip(), body.get("password") or ""
                if not user or not pwd:
                    return jsonify(error="Renseignez l'identifiant et le mot de passe du compte LOCAL."), 400
                # Console publique : session ouverte comme un navigateur, API lue via le relais de la console
                cs = osc.ConsoleSession(site["console"])
                cs.login_local(user, pwd)
                client = osc.Client(console=cs)
            else:
                raw = body.get("token") or ""
                if not raw.strip():
                    return jsonify(error="Collez le cookie de session console ou la commande oc login."), 400
                if osc.looks_like_token(raw):
                    token, api = osc.parse_token_input(raw)
                    client = osc.Client(api or site["api"], token)  # nécessite un accès direct à l'API (VPN)
                else:
                    cs = osc.ConsoleSession(site["console"])
                    cs.use_cookie(raw)
                    client = osc.Client(console=cs)
            user = client.whoami() or "utilisateur OpenShift"
        except osc.OpenShiftError as e:
            return jsonify(error=str(e)), 401
        except Exception as e:  # noqa: BLE001
            return jsonify(error=f"Connexion OpenShift impossible : {e}"), 401
        s.update(host=site["console"].replace("https://", ""), port=443, user=user, pwd=None, si=None,
                 client=client, site=site)
    else:
        host, port = vc.normalize_host(body.get("vcenter") or DEFAULT_VCENTER)
        user, pwd = (body.get("username") or "").strip(), body.get("password") or ""
        if not host or not user or not pwd:
            return jsonify(error="Veuillez renseigner le vCenter, l'identifiant et le mot de passe."), 400
        try:
            si = vc.connect(host, user, pwd, port)
        except Exception as e:  # noqa: BLE001
            msg = str(getattr(e, "msg", "") or e)
            if "incorrect user name or password" in msg.lower() or "InvalidLogin" in type(e).__name__:
                msg = "Identifiant ou mot de passe incorrect."
            elif any(k in msg.lower() for k in ("timed out", "connection", "10060", "10061", "getaddrinfo", "unreachable", "refused", "a échoué")):
                msg = f"vCenter injoignable ({host}). Vérifiez que le VPN est connecté."
            return jsonify(error=msg), 401
        s.update(host=host, port=port, user=user, pwd=pwd, si=si)
    tok = secrets.token_urlsafe(32)
    with LOCK:
        SESSIONS[tok] = s
    session["tok"] = tok
    start_collect(s)
    return jsonify(ok=True)


@app.post("/api/logout")
def api_logout():
    tok = session.pop("tok", None)
    s = SESSIONS.pop(tok, None) if tok else None
    if s and s.get("si"):
        vc.disconnect(s["si"])
    return jsonify(ok=True)


@app.get("/api/me")
def api_me():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    return jsonify(user=s["user"], host=s["host"], demo=s["demo"], login_at=s["login_at"], platform=s["platform"])


@app.post("/api/collect")
def api_collect():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    start_collect(s)
    return jsonify(ok=True)


@app.get("/api/collect/status")
def api_status():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    return jsonify(s.get("job") or {"state": "idle"})


@app.get("/api/dates")
def api_dates():
    """Avancement de l'estimation des dates + dates déjà trouvées (pour mise à jour sans tout recharger)."""
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    st = dict(s.get("dates") or {"state": "idle"})
    data = s.get("data") or {}
    st["dates"] = {v["id"]: v["created"] for v in data.get("vms", []) if v.get("created_source") == "files"}
    return jsonify(st)


def _set_exact_dates(s, items, source_label):
    """items: [{id, date(iso|JJ/MM/AAAA|None), note}] -> registre permanent + données de la session."""
    data = s.get("data") or {}
    by_id = {v["id"]: v for v in data.get("vms", [])}
    changed = []
    with DATES_LOCK:
        reg = _load_registry()
        host_reg = reg.setdefault(s["host"], {})
        for it in items:
            v = by_id.get(it.get("id"))
            if not v:
                continue
            key = _vm_key(v)
            raw = it.get("date")
            if raw in (None, ""):
                host_reg.pop(key, None)
                if v.get("created_source") == "manual":
                    v["created"], v["created_source"] = v.get("created_auto"), v.get("created_auto_source")
                changed.append(v)
                continue
            iso = vc.parse_date(raw)
            if not iso:
                continue
            host_reg[key] = {"date": iso, "vm": v.get("name"), "note": (it.get("note") or "").strip(),
                             "by": s.get("user"), "at": datetime.now().isoformat(timespec="seconds"), "via": source_label}
            if v.get("created_source") != "manual":
                v["created_auto"], v["created_auto_source"] = v.get("created"), v.get("created_source")
            v["created"], v["created_source"], v["created_note"] = iso, "manual", host_reg[key]["note"]
            changed.append(v)
        _save_registry(reg)
    return [{"id": v["id"], "created": v.get("created"), "created_source": v.get("created_source"),
             "created_note": v.get("created_note", "")} for v in changed]


@app.post("/api/dates/manual")
def api_dates_manual():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    items = (request.get_json(force=True) or {}).get("items") or []
    return jsonify(updated=_set_exact_dates(s, items, "saisie"))


@app.post("/api/dates/template")
def api_dates_template():
    """Fichier Excel à compléter : une ligne par VM sans date exacte (ou toutes, selon la demande)."""
    import xlsxwriter
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    rows = (request.get_json(force=True) or {}).get("rows") or []
    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws = wb.add_worksheet("Dates de création")
    head = wb.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#0070C0", "border": 1, "valign": "vcenter", "text_wrap": True})
    todo = wb.add_format({"bg_color": "#FFF2CC", "border": 1, "num_format": "dd/mm/yyyy"})
    txt = wb.add_format({"border": 1})
    title = wb.add_format({"bold": True, "font_size": 14, "font_color": "#1B2F6B"})
    ws.write(0, 0, "NEXTSTEP DataCollect — dates de création exactes à compléter", title)
    ws.write(1, 0, f"{s['host']} · Renseignez la colonne F (JJ/MM/AAAA) puis importez ce fichier dans DataCollect. Ne modifiez pas la colonne C (UUID).")
    headers = ["Projet", "VM", "UUID (ne pas modifier)", "Date actuelle", "Source actuelle", "Date de création exacte", "Remarque / justificatif"]
    for c, h in enumerate(headers):
        ws.write(3, c, h, head)
    for r, row in enumerate(rows, 4):
        ws.write(r, 0, row.get("project") or "", txt)
        ws.write(r, 1, row.get("name") or "", txt)
        ws.write(r, 2, row.get("uuid") or row.get("id") or "", txt)
        ws.write(r, 3, row.get("current") or "", txt)
        ws.write(r, 4, row.get("source") or "", txt)
        ws.write_blank(r, 5, None, todo)
        ws.write_blank(r, 6, None, txt)
    if rows:
        ws.data_validation(4, 5, 3 + len(rows), 5, {"validate": "date", "criteria": "between",
                                                     "minimum": datetime(2000, 1, 1), "maximum": datetime(2100, 12, 31),
                                                     "error_message": "Saisissez une date JJ/MM/AAAA"})
    for c, w in enumerate([26, 34, 40, 14, 22, 22, 40]):
        ws.set_column(c, c, w)
    ws.freeze_panes(4, 2)
    ws.autofilter(3, 0, 3 + max(len(rows), 1), 6)
    wb.close()
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"Dates_creation_a_completer_{datetime.now():%Y%m%d}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/dates/import")
def api_dates_import():
    """Import en masse (Excel .xlsx ou CSV) : rapprochement par UUID, sinon par nom de VM."""
    import csv
    import openpyxl
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    f = request.files.get("file")
    if not f:
        return jsonify(error="Fichier manquant"), 400
    name = f.filename.lower()
    raw_rows = []
    try:
        if name.endswith(".xlsx"):
            wb = openpyxl.load_workbook(io.BytesIO(f.read()), data_only=True, read_only=True)
            for ws in wb.worksheets:
                raw_rows += [list(r) for r in ws.iter_rows(values_only=True)]
        elif name.endswith(".csv"):
            text = f.read().decode("utf-8-sig", "replace")
            dialect = csv.Sniffer().sniff(text[:2000], delimiters=";,\t")
            raw_rows = [list(r) for r in csv.reader(io.StringIO(text), dialect)]
        else:
            return jsonify(error="Format attendu : .xlsx ou .csv"), 400
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Lecture impossible : {e}"), 400

    def norm(x):
        return re.sub(r"[^a-z0-9]", "", str(x or "").lower().replace("é", "e").replace("è", "e"))

    # Repérage des colonnes : UUID, VM, date exacte (sinon toute colonne « date … création »), remarque
    hdr_i, cols = None, {}
    for i, row in enumerate(raw_rows[:30]):
        keys = [norm(c) for c in row]
        found = {}
        for j, k in enumerate(keys):
            if not k or len(k) > 40:  # une phrase d'aide n'est pas un en-tête
                continue
            if "uuid" in k:
                found.setdefault("uuid", j)
            elif k in ("vm", "nomvm", "servername", "nom", "machinevirtuelle", "nomdelavm"):
                found.setdefault("vm", j)
            elif "exacte" in k or ("date" in k and "creation" in k and "actuelle" not in k):
                if "exacte" in k or "date" not in found:
                    found["date"] = j
            elif "remarque" in k or "justificatif" in k or "commentaire" in k:
                found.setdefault("note", j)
        if "date" in found and ({"uuid", "vm"} & found.keys()):
            hdr_i, cols = i, found
            break
    if hdr_i is None or "date" not in cols or not ({"uuid", "vm"} & cols.keys()):
        return jsonify(error="Colonnes introuvables : il faut « VM » ou « UUID » et « Date de création exacte »."), 400

    vms = (s.get("data") or {}).get("vms", [])
    by_uuid = {str(_vm_key(v)).lower(): v for v in vms}
    by_name = {}
    for v in vms:
        by_name.setdefault((v.get("name") or "").lower(), []).append(v)
    items, unmatched, invalid = [], [], []
    for row in raw_rows[hdr_i + 1:]:
        get = lambda k: row[cols[k]] if k in cols and cols[k] < len(row) else None  # noqa: E731
        d = get("date")
        if d in (None, ""):
            continue
        if isinstance(d, datetime):
            d = d.strftime("%Y-%m-%d")
        label = get("vm") or get("uuid")
        v = by_uuid.get(str(get("uuid") or "").strip().lower())
        if not v:
            cands = by_name.get(str(get("vm") or "").strip().lower(), [])
            v = cands[0] if len(cands) == 1 else None
        if not v:
            unmatched.append(str(label))
            continue
        if not vc.parse_date(d):
            invalid.append(f"{label} : {d}")
            continue
        items.append({"id": v["id"], "date": d, "note": get("note") or f"Import {f.filename}"})
    updated = _set_exact_dates(s, items, f"import {f.filename}")
    return jsonify(updated=updated, matched=len(updated), unmatched=unmatched[:50], invalid=invalid[:50])


@app.get("/api/data")
def api_data():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    return jsonify(s.get("data") or {})


@app.get("/api/pricelist")
def api_pricelist():
    if not current():
        return jsonify(error="unauthenticated"), 401
    return jsonify(PRICELIST["data"])


@app.post("/api/pricelist/upload")
def api_pricelist_upload():
    if not current():
        return jsonify(error="unauthenticated"), 401
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".xlsx"):
        return jsonify(error="Fichier .xlsx attendu"), 400
    path = os.path.join(BASE_DIR, "pricelist_uploaded.xlsx")
    f.save(path)
    try:
        data = pricing.load_pricelist(path)
        data["meta"]["file"] = f.filename
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Lecture impossible : {e}"), 400
    PRICELIST["data"] = data
    return jsonify(data)


# ------------------------------------------------------------------ export Excel
NAVY, CYAN, LIGHT = "1B2F6B", "1FA9E1", "EEF4FB"
THIN = Side(style="thin", color="D5DEEA")


def _register_styles(wb):
    """Styles nommés créés une seule fois par classeur : bien plus rapide que de styler cellule par cellule."""
    from openpyxl.styles import NamedStyle
    thin = Side(style="thin")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    defs = {
        "ns_head": dict(font=Font(bold=True, color="FFFFFF"), fill=PatternFill("solid", fgColor=NAVY),
                        alignment=Alignment(vertical="center", wrap_text=True),
                        border=Border(bottom=Side(style="medium", color=CYAN))),
        "ns_num": dict(number_format="#,##0.00"),
        "ns_total": dict(font=Font(bold=True, color=NAVY), fill=PatternFill("solid", fgColor=LIGHT)),
        "ns_total_num": dict(font=Font(bold=True, color=NAVY), fill=PatternFill("solid", fgColor=LIGHT), number_format="#,##0.00"),
        # modèle BOM_ONM
        "bom_head_l": dict(font=Font(name="Cambria", size=14, bold=True, color="FFFFFF"), fill=PatternFill("solid", fgColor=BOM_BLUE),
                           border=box, alignment=Alignment(horizontal="left", vertical="center"), number_format="#,##0.000"),
        "bom_head_c": dict(font=Font(name="Cambria", size=14, bold=True, color="FFFFFF"), fill=PatternFill("solid", fgColor=BOM_BLUE),
                           border=box, alignment=Alignment(horizontal="center", vertical="center"), number_format="#,##0.000"),
        "bom_sect": dict(font=Font(name="Cambria", size=14, bold=True), fill=PatternFill("solid", fgColor=BOM_GREY), border=box),
        "bom_txt": dict(font=Font(name="Cambria", size=14), border=box),
        "bom_ctr": dict(font=Font(name="Cambria", size=14), border=box, alignment=Alignment(horizontal="center")),
        "bom_price": dict(font=Font(name="Cambria", size=14), border=box, alignment=Alignment(horizontal="center"), number_format="#,##0.000"),
        "bom_pct": dict(font=Font(name="Cambria", size=14), border=box, alignment=Alignment(horizontal="center"), number_format="0%"),
    }
    for name, kw in defs.items():
        st = NamedStyle(name=name)
        for k, v in kw.items():
            setattr(st, k, v)
        wb.add_named_style(st)


def _sheet(wb, title, headers, rows, widths=None, subtitle=None, first=False):
    ws = wb.create_sheet()
    ws.title = title[:31]
    ws.sheet_view.showGridLines = False
    ws["A1"] = "NEXTSTEP  ·  DataCollect"
    ws["A1"].font = Font(bold=True, size=16, color=NAVY)
    ws["A2"] = subtitle or title
    ws["A2"].font = Font(size=10, color="5B6B82")
    try:
        from openpyxl.drawing.image import Image as XLImage
        logo = os.path.join(BASE_DIR, "static", "logo.png")
        if os.path.exists(logo):
            img = XLImage(logo)
            img.height, img.width = 38, 106
            ws.add_image(img, f"{get_column_letter(max(len(headers), 4))}1")
    except Exception:
        pass
    ws.row_dimensions[1].height = 30
    hr = 4
    for c, h in enumerate(headers, 1):
        ws.cell(row=hr, column=c, value=h).style = "ns_head"
    ws.row_dimensions[hr].height = 28
    for r, row in enumerate(rows, hr + 1):
        style = None
        if isinstance(row, dict):
            style, row = row.get("style"), row["cells"]
        for c, v in enumerate(row, 1):
            cell = ws.cell(row=r, column=c, value=v)
            if style == "total":
                cell.style = "ns_total_num" if isinstance(v, float) else "ns_total"
            elif isinstance(v, float):
                cell.style = "ns_num"
    for i, w in enumerate(widths or [], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=hr + 1, column=1)
    if rows:
        ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(headers))}{hr + len(rows)}"
    return ws


# Format strictement aligné sur le modèle BOM_ONM.xlsx
BOM_HEAD = ["Produit", "SKU", "Description", "Quantité", "Terme", "Redevance Mensuel Unitaire HT", "Remise"]
BOM_WIDTHS = [31.3, 31.3, 129.3, 23.3, 13.7, 56.7, 15.1]
BOM_BLUE, BOM_GREY = "0070C0", "D9D9D9"


def _safe(name):
    return re.sub(r"[\[\]:*?/\\]", "-", str(name or "")).strip() or "Projet"


def _bom_sheet(wb, b, remise, used):
    base = ("BOM_" + _safe(b["project"]))[:31]
    name, i = base, 2
    while name.lower() in used:
        suffix = f"~{i}"
        name, i = base[:31 - len(suffix)] + suffix, i + 1
    used.add(name.lower())
    ws = wb.create_sheet(name)

    for c, h in enumerate(BOM_HEAD, 1):
        ws.cell(row=1, column=c, value=h).style = "bom_head_l" if c <= 3 else "bom_head_c"
    styles = ["bom_txt", "bom_txt", "bom_txt", "bom_ctr", "bom_ctr", "bom_price", "bom_pct"]
    r, section = 2, None
    for l in b["lines"]:
        if l.get("section") != section:
            section = l.get("section")
            for c in range(1, 8):
                ws.cell(row=r, column=c, value=section if c == 1 else None).style = "bom_sect"
            r += 1
        values = [l["id"], l["id"], l["description"], l["qty"], int(l.get("term") or 12), float(l["pu"]), remise]
        for c, v in enumerate(values, 1):
            ws.cell(row=r, column=c, value=v).style = styles[c - 1]
        r += 1
    for c, w in enumerate(BOM_WIDTHS, 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    for row in range(1, r):
        ws.row_dimensions[row].height = 18
    return ws


# ------------------------------------------------------------------ export Data Collect (modèle INGELINE)
DC_ORANGE, DC_HEAD, DC_TEAL, DC_LIGHT = "FF6600", "FF9900", "33CCCC", "CCFFFF"
DC_WIDTH = {"name": 26.9, "power": 12.4, "function": 30.0, "cpu": 16.6, "ram": 17.3, "disk": 15.7,
            "nvme": 13.3, "ssd": 13.3, "sas": 15.7, "nlsas": 17.3, "disk_type": 15.7, "os": 27.0, "vlan": 12.3,
            "ip": 11.7, "ip2": 14.0, "created": 16.0}
DC_TOTAL_LABEL = {"cpu": "Total CPUs", "ram": "Total RAM", "disk": "Total Disk Space GB", "nvme": "Total NVME Disk Space GB",
                  "ssd": "Total SSD Disk Space GB", "sas": "Total SAS Disk Space GB", "nlsas": "Total NL SAS Disk Space GB"}
MONTHS_FR = ["janv", "févr", "mars", "avr", "mai", "juin", "juil", "août", "sept", "oct", "nov", "déc"]


def _dc_styles(wb):
    from openpyxl.styles import NamedStyle
    thin, med, thick = Side(style="thin"), Side(style="medium"), Side(style="thick")
    defs = {
        "dc_title": dict(font=Font(name="Calibri", size=11, bold=True), fill=PatternFill("solid", fgColor=DC_ORANGE),
                         alignment=Alignment(horizontal="center", vertical="center"), border=Border(left=thick, bottom=med)),
        "dc_head": dict(font=Font(name="Calibri", size=11, bold=True), fill=PatternFill("solid", fgColor=DC_HEAD),
                        alignment=Alignment(horizontal="center", vertical="center", wrap_text=True),
                        border=Border(left=med, right=med, top=med, bottom=thin)),
        "dc_txt": dict(font=Font(name="Calibri", size=11), border=Border(left=thin, right=thin, top=thin, bottom=thin)),
        "dc_num": dict(font=Font(name="Calibri", size=11), border=Border(left=thin, right=thin, top=thin, bottom=thin),
                       alignment=Alignment(horizontal="center", vertical="center")),
        "dc_tlabel": dict(font=Font(name="Calibri", size=11), fill=PatternFill("solid", fgColor=DC_TEAL),
                          border=Border(left=thin, right=thin, top=thin, bottom=thin)),
        "dc_tsum": dict(font=Font(name="Calibri", size=11, bold=True), fill=PatternFill("solid", fgColor=DC_TEAL),
                        border=Border(left=thin, right=thin, bottom=thin), alignment=Alignment(horizontal="center")),
        "dc_tfill": dict(font=Font(name="Calibri", size=11), fill=PatternFill("solid", fgColor=DC_LIGHT),
                         border=Border(left=thin, bottom=thin)),
    }
    for name, kw in defs.items():
        if name in wb.named_styles:
            continue
        st = NamedStyle(name=name)
        for k, v in kw.items():
            setattr(st, k, v)
        wb.add_named_style(st)


DC_EXCLUDABLE = {"ip": "VM IP ADDRESS", "vlan": "Vlan", "created": "Date de création", "function": "Function", "power": "Etat"}


def _dc_sheet_xw(wb, F, project, rows, used, exclude=()):
    """Onglet Data Collect au format INGELINE, écrit avec XlsxWriter :
    les totaux sont des formules =SUM() ENREGISTRÉES AVEC LEUR RÉSULTAT (visibles même en Mode protégé)."""
    has_nvme = any((r.get("nvme") or 0) > 0 for r in rows)
    drop = set(exclude) | ({"ip2"} if "ip" in exclude else set())
    cols = [("name", "Server Name"), ("power", "Etat"), ("function", "Function"),
            ("cpu", "CPUs "), ("ram", "Ram"), ("disk", "Disk Space GB")] + \
           ([("nvme", "NVME Space GB")] if has_nvme else []) + \
           [("ssd", "SSD Space GB"), ("sas", "SAS Space GB"), ("nlsas", "NL SAS Space GB"), ("disk_type", "Disk Type"),
            ("os", "OS"), ("vlan", "Vlan "), ("ip", "VM IP ADDRESS"), ("ip2", None), ("created", "Date de création")]
    cols = [c for c in cols if c[0] not in drop]
    idx = {k: i for i, (k, _) in enumerate(cols)}  # 0-based
    lab = max(idx["cpu"] - 1, 0)  # colonne des libellés de totaux (juste avant CPUs, comme le modèle)
    ncol = len(cols)
    name = _safe(project)[:31] or "Projet"
    base, i = name, 2
    while name.lower() in used:
        name = f"{base[:28]}~{i}"
        i += 1
    used.add(name.lower())
    ws = wb.add_worksheet(name)

    ws.merge_range(0, 0, 0, ncol - 1, project, F["title"])
    for k, label in cols:
        if k not in ("ip", "ip2"):
            ws.write(1, idx[k], label, F["head"])
    if "ip" in idx:
        ws.merge_range(1, idx["ip"], 1, idx["ip2"], "VM IP ADDRESS", F["head"])

    r = 2
    for row in rows:
        for k, _ in cols:
            v = "" if k == "ip2" else row.get(k)
            fmt = F["txt"] if k in ("name", "function", "ip2") else F["num"]
            if v is None or v == "":
                ws.write_blank(r, idx[k], None, fmt)
            else:
                ws.write(r, idx[k], v, fmt)
        r += 1
    first, last = 3, max(3, r)  # lignes Excel (1-based) des données

    # Bloc des totaux : libellé en colonne D, =SUM() dans la colonne correspondante (avec valeur calculée)
    sums = ["cpu", "ram", "disk"] + (["nvme"] if has_nvme else []) + ["ssd", "sas", "nlsas"]
    span = idx["os"]
    for key in sums:
        for c in range(0, span + 1):
            ws.write_blank(r, c, None, F["tlabel"] if c <= lab else F["tfill"])
        ws.write(r, lab, DC_TOTAL_LABEL[key], F["tlabel"])
        col = get_column_letter(idx[key] + 1)
        total = round(sum(float(x.get(key) or 0) for x in rows), 2)
        ws.write_formula(r, idx[key], f"=SUM({col}{first}:{col}{last})", F["tsum"], total)
        r += 1
    for k, _ in cols:
        ws.set_column(idx[k], idx[k], DC_WIDTH.get(k, 14))
    ws.set_row(0, 15.75)
    ws.set_row(1, 15.75)
    return ws


def _dc_formats(wb):
    base = {"font_name": "Calibri", "font_size": 11}
    return {
        "title": wb.add_format({**base, "bold": True, "bg_color": "#" + DC_ORANGE, "align": "center", "valign": "vcenter",
                                "left": 5, "bottom": 2}),
        "head": wb.add_format({**base, "bold": True, "bg_color": "#" + DC_HEAD, "align": "center", "valign": "vcenter",
                               "text_wrap": True, "left": 2, "right": 2, "top": 2, "bottom": 1}),
        "txt": wb.add_format({**base, "border": 1}),
        "num": wb.add_format({**base, "border": 1, "align": "center", "valign": "vcenter"}),
        "tlabel": wb.add_format({**base, "bg_color": "#" + DC_TEAL, "border": 1}),
        "tsum": wb.add_format({**base, "bold": True, "bg_color": "#" + DC_TEAL, "left": 1, "right": 1, "bottom": 1, "align": "center"}),
        "tfill": wb.add_format({**base, "bg_color": "#" + DC_LIGHT, "left": 1, "bottom": 1}),
    }


def build_datacollect(projects, exclude=()):
    """-> (contenu xlsx, nom de fichier). projects = [{name, rows}]"""
    import xlsxwriter
    exclude = [e for e in (exclude or []) if e in DC_EXCLUDABLE]
    projects = [x for x in projects if x.get("rows")]
    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    F = _dc_formats(wb)
    used = set()
    for x in projects:
        _dc_sheet_xw(wb, F, x["name"], x["rows"], used, exclude)
    if not projects:
        wb.add_worksheet("Data Collect")
    wb.close()
    now = datetime.now()
    stamp = f"{now.day} {MONTHS_FR[now.month - 1]} {now.year}"
    prefix = _safe(projects[0]["name"]).upper() if len(projects) == 1 else "NEXTSTEP"
    return buf.getvalue(), f"{prefix}-Datacollect- {stamp}.xlsx"


@app.post("/api/export/datacollect")
def api_export_datacollect():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    p = request.get_json(force=True) or {}
    data, fname = build_datacollect(p.get("projects", []), p.get("exclude"))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=fname,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _dc_mail(projects, fname, message=""):
    n_vm = sum(len(x.get("rows") or []) for x in projects)
    now = datetime.now()
    title = f"Data Collect — {now.day} {MONTHS_FR[now.month - 1]} {now.year}"
    lines = [f"{x['name']} : {len(x.get('rows') or [])} VM" for x in projects if x.get("rows")]
    html, text = mailer.mail_body(title, f"Vous trouverez ci-joint le fichier {fname} ({n_vm} VM) :", lines, message)
    return title, html, text


# ------------------------------------------------------------------ envoi par e-mail
@app.post("/api/send/datacollect")
def api_send_datacollect():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    p = request.get_json(force=True) or {}
    to, bad = mailer.parse_addresses(p.get("to"))
    cc, bad_cc = mailer.parse_addresses(p.get("cc"))
    if bad or bad_cc:
        return jsonify(error="Adresse(s) invalide(s) : " + ", ".join(bad + bad_cc)), 400
    if not to:
        return jsonify(error="Saisissez au moins un destinataire."), 400
    projects = [x for x in p.get("projects", []) if x.get("rows")]
    if not projects:
        return jsonify(error="Aucune VM à envoyer."), 400
    data, fname = build_datacollect(projects, p.get("exclude"))
    title, html, text = _dc_mail(projects, fname, p.get("message") or "")
    try:
        mailer.send(to, (p.get("subject") or "").strip() or title, html, text, [(fname, data)], cc)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 502
    _log_send({"kind": "manuel", "by": s.get("user"), "to": to + cc, "file": fname, "ok": True})
    return jsonify(ok=True, file=fname, to=to + cc)


@app.get("/api/mail/config")
def api_mail_config():
    if not current():
        return jsonify(error="unauthenticated"), 401
    return jsonify(mailer.get_config(public=True))


@app.post("/api/mail/config")
def api_mail_config_save():
    if not current():
        return jsonify(error="unauthenticated"), 401
    return jsonify(mailer.save_config(request.get_json(force=True) or {}))


@app.post("/api/mail/test")
def api_mail_test():
    if not current():
        return jsonify(error="unauthenticated"), 401
    to, bad = mailer.parse_addresses((request.get_json(force=True) or {}).get("to"))
    if bad or not to:
        return jsonify(error="Adresse de test invalide."), 400
    html, text = mailer.mail_body("Test d'envoi", "La configuration SMTP de DataCollect fonctionne.", [])
    try:
        mailer.send(to, "NEXTSTEP DataCollect — test d'envoi", html, text)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 502
    return jsonify(ok=True)


# ------------------------------------------------------------------ envoi mensuel automatique
SCHED_FILE = os.path.join(BASE_DIR, "data", "schedules.json")
CREDS_FILE = os.path.join(BASE_DIR, "data", "comptes_auto.json")
LOG_FILE = os.path.join(BASE_DIR, "data", "envois.json")
SCHED_LOCK = threading.Lock()
EXACT_DC = {"manual", "vm", "attribute", "event", "k8s"}


def _log_send(entry):
    with SCHED_LOCK:
        log = mailer.read_json(LOG_FILE, [])
        log.insert(0, {"at": datetime.now().isoformat(timespec="seconds"), **entry})
        mailer.write_json(LOG_FILE, log[:200])


def _auto_tier(ds):
    n = (ds or "").lower()
    if "nvme" in n:
        return "NVME"
    if re.search(r"nl[-_ ]?sas|sata|archive|nearline", n):
        return "NLSAS"
    if re.search(r"ssd|flash|vsan|af[-_]", n):
        return "SSD"
    if "sas" in n:
        return "SAS"
    return None


def _project_of(vm, g):
    """Copie serveur de projectOf() (app.js) pour l'envoi automatique."""
    fp = vm.get("folder_path") or []
    if g == "folder1":
        return fp[0] if fp else "(Racine)"
    if g == "folder2":
        return " / ".join(fp[:2]) or "(Racine)"
    if g == "folderLast":
        return fp[-1] if fp else "(Racine)"
    if g == "pool":
        return (vm.get("resource_pool") or ["(Sans resource pool)"])[0]
    if g == "vapp":
        return vm.get("vapp") or "(Hors vApp)"
    if g in ("cluster", "datacenter"):
        return vm.get(g) or "(Non classé)"
    if g == "prefix":
        return re.split(r"[-_. ]", vm.get("name") or "")[0].upper() or "(Non classé)"
    if g.startswith("tag:"):
        return ", ".join((vm.get("tags") or {}).get(g[4:], [])) or "(Non classé)"
    if g.startswith("custom:"):
        return (vm.get("custom") or {}).get(g[7:]) or "(Non classé)"
    return "(Non classé)"


def dc_projects_from_data(data, sch):
    """Même contenu que le bouton « Export Data Collect » (app.js exportDataCollect)."""
    ds_tier, default = sch.get("ds_tier") or {}, sch.get("disk_default") or "SAS"
    tier = lambda ds: ds_tier.get(ds) or _auto_tier(ds) or default  # noqa: E731
    num = lambda x: round(float(x or 0), 2)  # noqa: E731
    wanted = set(sch.get("projects") or [])
    groups = {}
    for v in data.get("vms", []):
        if v.get("template"):
            continue
        p = _project_of(v, sch.get("grouping") or "folder1")
        if wanted and p not in wanted:
            continue
        t = {"NVME": 0, "SSD": 0, "SAS": 0, "NLSAS": 0}
        for d in v.get("disks") or []:
            t[tier(d.get("datastore"))] += d.get("size_gb") or 0
        created = v.get("created")
        if created:
            d = vc.parse_date(created) or created[:10]
            created = "/".join(reversed(d[:10].split("-"))) + ("" if v.get("created_source") in EXACT_DC else " (estimée — à confirmer)")
        ips = [v.get("ip")] + [i for i in (v.get("ips") or []) if i != v.get("ip")]
        groups.setdefault(p, []).append({
            "name": v.get("name"), "power": {"on": "Allumée", "off": "Éteinte", "suspended": "Suspendue"}.get(v.get("power"), v.get("power") or ""),
            "function": v.get("annotation") or "", "cpu": v.get("vcpu"), "ram": num(v.get("ram_gb")), "disk": num(v.get("disk_gb")),
            "nvme": num(t["NVME"]), "ssd": num(t["SSD"]), "sas": num(t["SAS"]), "nlsas": num(t["NLSAS"]),
            "disk_type": " + ".join("NL SAS" if k == "NLSAS" else k for k in ("NVME", "SSD", "SAS", "NLSAS") if t[k] > 0),
            "os": re.sub(r"\s*\((32|64)-bit\)", "", v.get("os") or ""), "vlan": ", ".join(v.get("networks") or []),
            "ip": ", ".join(i for i in ips if i), "created": created or "À renseigner",
        })
    return [{"name": k, "rows": sorted(r, key=lambda x: (x["name"] or "").lower())}
            for k, r in sorted(groups.items(), key=lambda kv: kv[0].lower())]


def _due(sch, now):
    """Dû si le mois n'a pas encore été envoyé et que le jour/heure prévus sont passés (rattrapage si serveur arrêté)."""
    if not sch.get("enabled", True) or sch.get("last_month") == now.strftime("%Y-%m"):
        return False
    day, hour = int(sch.get("day") or 1), int(sch.get("hour") or 8)
    return now.day > day or (now.day == day and now.hour >= hour)


def run_schedule(sid, manual=False):
    with SCHED_LOCK:
        scheds = mailer.read_json(SCHED_FILE, [])
        sch = next((x for x in scheds if x["id"] == sid), None)
    if not sch:
        return
    now = datetime.now()
    status = {"at": now.isoformat(timespec="seconds"), "ok": False}
    si = None
    try:
        if sch.get("demo"):
            data = demo.generate(platform="vmware")
        else:
            cred = mailer.read_json(CREDS_FILE, {}).get(sch["host"])
            if not cred:
                raise RuntimeError("Aucun compte vCenter mémorisé pour ce site.")
            pwd = mailer.unprotect(cred["pwd"])
            si = vc.connect(sch["host"], cred["user"], pwd, cred.get("port") or 443)
            data = vc.collect(si, sch["host"], cred.get("port") or 443, cred["user"], pwd,
                              date_cache=DATE_CACHE.setdefault(sch["host"], {}))
            apply_registry({"host": sch["host"], "data": data})
        projects = dc_projects_from_data(data, sch)
        if not projects:
            raise RuntimeError("Aucune VM trouvée pour les projets choisis.")
        xlsx, fname = build_datacollect(projects, sch.get("exclude"))
        title, html, text = _dc_mail(projects, fname, sch.get("message") or "")
        mailer.send(sch["to"], sch.get("subject") or title, html, text, [(fname, xlsx)], sch.get("cc") or [])
        status.update(ok=True, message=f"Envoyé : {fname} ({sum(len(p['rows']) for p in projects)} VM)")
    except Exception as e:  # noqa: BLE001
        status["message"] = str(getattr(e, "msg", "") or e)
    finally:
        if si:
            vc.disconnect(si)
    with SCHED_LOCK:
        scheds = mailer.read_json(SCHED_FILE, [])
        for x in scheds:
            if x["id"] == sid:
                x["last"] = status
                if not manual:  # un envoi manuel (test) ne remplace pas l'envoi du mois
                    x["last_auto_try"] = status["at"]
                    if status["ok"]:
                        x["last_month"], x["fail_count"] = now.strftime("%Y-%m"), 0
                    else:
                        x["fail_count"] = int(x.get("fail_count") or 0) + 1
        mailer.write_json(SCHED_FILE, scheds)
    _log_send({"kind": "manuel (planif.)" if manual else "automatique", "schedule": sch.get("name"),
               "to": sch["to"] + (sch.get("cc") or []), "ok": status["ok"], "message": status["message"]})


RUNNING = set()


def _launch(sid, manual=False):
    if sid in RUNNING:
        return False

    def go():
        try:
            run_schedule(sid, manual)
        finally:
            RUNNING.discard(sid)
    RUNNING.add(sid)
    threading.Thread(target=go, daemon=True).start()
    return True


def scheduler_loop():
    while True:
        try:
            now = datetime.now()
            for sch in mailer.read_json(SCHED_FILE, []):
                # en cas d'échec (VPN coupé…), nouvel essai toutes les heures, au plus 12 fois dans le mois
                last = sch.get("last_auto_try", "")
                retry_ok = not last or (now - datetime.fromisoformat(last)).total_seconds() >= 3600
                if _due(sch, now) and retry_ok and int(sch.get("fail_count") or 0) < 12:
                    _launch(sch["id"])
        except Exception as e:  # noqa: BLE001
            print("Planificateur :", e)
        time.sleep(60)


def _next_run(sch):
    now = datetime.now()
    day, hour = int(sch.get("day") or 1), int(sch.get("hour") or 8)
    y, m = now.year, now.month
    if sch.get("last_month") == now.strftime("%Y-%m") or (now.day, now.hour) >= (day, hour) and not _due(sch, now):
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    elif _due(sch, now):
        return "en cours / nouvel essai sous 1 h"
    return f"{day:02d}/{m:02d}/{y} à {hour:02d}h00"


@app.get("/api/schedules")
def api_schedules():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    creds = mailer.read_json(CREDS_FILE, {})
    out = [{**x, "next": _next_run(x), "running": x["id"] in RUNNING,
            "has_account": bool(x.get("demo")) or x.get("host") in creds} for x in mailer.read_json(SCHED_FILE, [])]
    return jsonify(schedules=out, log=mailer.read_json(LOG_FILE, [])[:20], host=s["host"],
                   platform=s["platform"], demo=s["demo"], account_saved=s["host"] in creds)


@app.post("/api/schedules")
def api_schedule_save():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    if s["platform"] != "vmware":
        return jsonify(error="L'envoi automatique est disponible pour vCenter (le jeton OpenShift expire)."), 400
    p = request.get_json(force=True) or {}
    to, bad = mailer.parse_addresses(p.get("to"))
    cc, bad_cc = mailer.parse_addresses(p.get("cc"))
    if bad or bad_cc:
        return jsonify(error="Adresse(s) invalide(s) : " + ", ".join(bad + bad_cc)), 400
    if not to:
        return jsonify(error="Saisissez au moins un destinataire."), 400
    sch = {"id": p.get("id") or secrets.token_hex(6), "name": (p.get("name") or "").strip() or "Data Collect mensuel",
           "to": to, "cc": cc, "subject": (p.get("subject") or "").strip(), "message": p.get("message") or "",
           "projects": p.get("projects") or [], "grouping": p.get("grouping") or "folder1",
           "grouping_label": p.get("grouping_label") or "", "ds_tier": p.get("ds_tier") or {},
           "disk_default": p.get("disk_default") or "SAS",
           "exclude": [e for e in (p.get("exclude") or []) if e in DC_EXCLUDABLE],
           "day": min(max(int(p.get("day") or 1), 1), 28), "hour": min(max(int(p.get("hour") or 8), 0), 23),
           "enabled": p.get("enabled", True), "host": s["host"], "demo": s["demo"], "created_by": s["user"]}
    if not s["demo"]:
        # Compte vCenter de la session mémorisé (chiffré DPAPI) pour la collecte automatique
        with SCHED_LOCK:
            creds = mailer.read_json(CREDS_FILE, {})
            creds[s["host"]] = {"user": s["user"], "pwd": mailer.protect(s["pwd"]), "port": s["port"],
                                "saved": datetime.now().isoformat(timespec="seconds")}
            mailer.write_json(CREDS_FILE, creds)
    with SCHED_LOCK:
        scheds = mailer.read_json(SCHED_FILE, [])
        old = next((x for x in scheds if x["id"] == sch["id"]), None)
        if old:
            sch.update({k: old[k] for k in ("last", "last_month", "fail_count") if k in old})
            scheds[scheds.index(old)] = sch
        else:
            if _due(sch, datetime.now()):  # date du mois déjà passée : premier envoi le mois prochain
                sch["last_month"] = datetime.now().strftime("%Y-%m")
            scheds.append(sch)
        mailer.write_json(SCHED_FILE, scheds)
    return jsonify(ok=True, id=sch["id"])


@app.post("/api/schedules/<sid>/toggle")
def api_schedule_toggle(sid):
    if not current():
        return jsonify(error="unauthenticated"), 401
    with SCHED_LOCK:
        scheds = mailer.read_json(SCHED_FILE, [])
        for x in scheds:
            if x["id"] == sid:
                x["enabled"] = not x.get("enabled", True)
                x["fail_count"] = 0
        mailer.write_json(SCHED_FILE, scheds)
    return jsonify(ok=True)


@app.delete("/api/schedules/<sid>")
def api_schedule_delete(sid):
    if not current():
        return jsonify(error="unauthenticated"), 401
    with SCHED_LOCK:
        mailer.write_json(SCHED_FILE, [x for x in mailer.read_json(SCHED_FILE, []) if x["id"] != sid])
    return jsonify(ok=True)


@app.post("/api/schedules/<sid>/run")
def api_schedule_run(sid):
    if not current():
        return jsonify(error="unauthenticated"), 401
    if not _launch(sid, manual=True):
        return jsonify(error="Envoi déjà en cours."), 409
    return jsonify(ok=True)


@app.post("/api/export")
def api_export():
    s = current()
    if not s:
        return jsonify(error="unauthenticated"), 401
    p = request.get_json(force=True) or {}
    stamp = datetime.now().strftime("%d/%m/%Y %H:%M")
    sub = f"{'OpenShift' if s.get('platform') == 'openshift' else 'vCenter'} {s['host']} · Regroupement : {p.get('grouping', '')} · {p.get('pricing_label', '')} · Généré le {stamp}"
    wb = Workbook()
    _register_styles(wb)
    default_ws = wb.active
    remise = float(p.get("remise") or 0) / 100
    boms = [b for b in p.get("bom", []) if b.get("lines")]
    proj = p.get("projects", [])

    # 1) Une feuille BOM_<projet> par projet, au format du modèle BOM_ONM
    used_names = set()
    for b in boms:
        _bom_sheet(wb, b, remise, used_names)

    kind = p.get("kind", "bom")
    if kind == "bom":
        # Export BOM : strictement les feuilles BOM_<projet>, comme le modèle BOM_ONM.xlsx
        wb.remove(default_ws)
        if not wb.worksheets:
            wb.create_sheet("BOM")
        wb.active = 0
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        tag = _safe(boms[0]["project"]) if len(boms) == 1 else "Consolide"
        return send_file(buf, as_attachment=True, download_name=f"BOM_{tag}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    # Export justificatif : pas de feuilles BOM, seulement les preuves
    for ws_ in [w for w in wb.worksheets if w is not default_ws]:
        wb.remove(ws_)

    # 2) Justificatif : chaque ligne du BOM rattachée à la Price List et à sa base de calcul
    jrows = []
    for b in boms:
        for l in b["lines"]:
            pu, qty = float(l["pu"]), float(l["qty"])
            monthly = pu * qty * (1 - remise) if l.get("type") == "Mensuel" else 0
            jrows.append([b["project"], l["id"], l["description"], l.get("sheet"), l.get("section"), pu,
                          int(l.get("term") or 12), qty, l.get("basis"), pu * qty * (1 - remise),
                          monthly * 12 if l.get("type") == "Mensuel" else pu * qty * (1 - remise)])
    if boms:
        jrows.append({"style": "total", "cells": ["TOTAL", "", "", "", "", None, None, None,
                                                  f"Remise appliquée : {p.get('remise') or 0} %",
                                                  sum(r[9] for r in jrows if isinstance(r, list)),
                                                  sum(r[10] for r in jrows if isinstance(r, list))]})
    _sheet(wb, "Justificatif", ["Projet", "SKU", "Description (Price List)", "Onglet Price List", "Section Price List",
                                "Prix unitaire Price List (TND)", "Terme (mois)", "Quantité", "Base de calcul (Data Collect)",
                                "Total HT (période)", "Total HT engagement"],
           jrows, [24, 24, 60, 22, 28, 16, 10, 10, 60, 16, 18],
           f"Source des prix : {p.get('pricelist', '')} · {sub}")

    _sheet(wb, "Récapitulatif", ["Projet", "VMs", "Allumées", "vCPU", "RAM (Go)", "Disque provisionné (Go)",
                                 "Disque utilisé (Go)", "Plus ancienne VM", "Mensuel HT (TND)", "Annuel HT (TND)"],
           [[x["name"], x["vms"], x["on"], x["vcpu"], x["ram"], x["disk"], x["used"], x.get("oldest"),
             x["monthly"], x["monthly"] * 12] for x in proj]
           + ([{"style": "total", "cells": ["TOTAL", sum(x["vms"] for x in proj), sum(x["on"] for x in proj),
                                            sum(x["vcpu"] for x in proj), sum(x["ram"] for x in proj),
                                            sum(x["disk"] for x in proj), sum(x["used"] for x in proj), None,
                                            sum(x["monthly"] for x in proj), sum(x["monthly"] for x in proj) * 12]}]
              if proj else []),
           [34, 8, 10, 8, 10, 14, 14, 16, 16, 16], sub)

    vms = p.get("vms", [])
    _sheet(wb, "Data Collect VMs", ["Projet", "VM", "État", "Date de création", "OS", "vCPU", "RAM (Go)",
                                    "Disques (Go)", "Détail disques", "Utilisé (Go)", "Datastores", "Cluster", "Hôte",
                                    "IP", "Dossier", "Resource Pool", "Snapshots", "Annotation", "Formule retenue", "Coût mensuel HT"],
           [[v.get(k) for k in ("project", "name", "power", "created", "os", "vcpu", "ram_gb", "disk_gb",
                                "disks_txt", "used_gb", "datastores_txt", "cluster", "host", "ip", "folder_txt",
                                "pool_txt", "snapshots", "annotation", "formula", "cost")] for v in vms],
           [26, 30, 9, 16, 34, 7, 9, 11, 40, 11, 26, 18, 26, 15, 34, 22, 9, 40, 50, 14], sub)

    wb.remove(default_ws)
    if not wb.worksheets:
        wb.create_sheet("BOM")
    wb.active = 0
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    tag = _safe(boms[0]["project"]) if len(boms) == 1 else "Consolide"
    name = f"Justificatif_BOM_{tag}_{datetime.now():%Y%m%d_%H%M}.xlsx"
    return send_file(buf, as_attachment=True, download_name=name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    threading.Thread(target=scheduler_loop, daemon=True).start()
    print(f"\n  NEXTSTEP DataCollect  ->  http://127.0.0.1:{port}\n")
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
