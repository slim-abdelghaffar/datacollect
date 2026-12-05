"""Envoi d'e-mails (SMTP) + chiffrement des secrets stockés sur disque (DPAPI Windows)."""
import base64
import json
import os
import re
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formataddr, getaddresses

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
MAIL_FILE = os.path.join(DATA_DIR, "mail.json")
_LOCK = threading.Lock()
XLSX = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


# ------------------------------------------------------------------ secrets (DPAPI : lisibles seulement par ce compte Windows)
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _dpapi(data, protect):
        buf = ctypes.create_string_buffer(data, len(data))
        inp = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out = _Blob()
        fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
        if not fn(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
            raise ctypes.WinError()
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(text):
    if not text:
        return ""
    if os.name == "nt":
        return "dpapi:" + base64.b64encode(_dpapi(text.encode("utf-8"), True)).decode()
    return "b64:" + base64.b64encode(text.encode("utf-8")).decode()


def unprotect(value):
    if not value:
        return ""
    kind, _, raw = value.partition(":")
    data = base64.b64decode(raw)
    return (_dpapi(data, False) if kind == "dpapi" else data).decode("utf-8")


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ------------------------------------------------------------------ configuration SMTP
DEFAULTS = {"host": "", "port": 587, "security": "starttls", "user": "", "password": "",
            "from_addr": "", "from_name": "NEXTSTEP DataCollect"}


def get_config(public=False):
    cfg = {**DEFAULTS, **read_json(MAIL_FILE, {})}
    if public:
        cfg["has_password"] = bool(cfg.pop("password"))
    return cfg


def save_config(body):
    with _LOCK:
        cfg = get_config()
        for k in ("host", "security", "user", "from_addr", "from_name"):
            if k in body:
                cfg[k] = str(body[k] or "").strip()
        if "port" in body:
            cfg["port"] = int(body["port"] or 587)
        if body.get("password"):  # vide = conserver l'ancien
            cfg["password"] = protect(body["password"])
        if body.get("clear_password"):
            cfg["password"] = ""
        write_json(MAIL_FILE, cfg)
    return get_config(public=True)


def parse_addresses(raw):
    """« a@x.com; b@y.tn » ou liste -> (valides, invalides)."""
    if isinstance(raw, (list, tuple)):
        raw = ",".join(raw)
    addrs = [a for _, a in getaddresses([str(raw or "").replace(";", ",")]) if a]
    return [a for a in addrs if EMAIL_RE.match(a)], [a for a in addrs if not EMAIL_RE.match(a)]


def send(to, subject, html, text, attachments=(), cc=()):
    """attachments : [(nom_fichier, bytes)]. Lève une exception explicite en cas d'échec."""
    cfg = get_config()
    if not cfg["host"] or not cfg["from_addr"]:
        raise RuntimeError("Serveur d'envoi non configuré (menu « Envoi par e-mail » → Serveur SMTP).")
    if not to:
        raise RuntimeError("Aucun destinataire valide.")
    msg = EmailMessage()
    msg["From"] = formataddr((cfg["from_name"] or "", cfg["from_addr"]))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    for name, data in attachments:
        msg.add_attachment(data, maintype=XLSX[0], subtype=XLSX[1], filename=name)

    port, sec = int(cfg["port"] or 587), cfg["security"]
    ctx = ssl.create_default_context()
    try:
        if sec == "ssl":
            smtp = smtplib.SMTP_SSL(cfg["host"], port, timeout=30, context=ctx)
        else:
            smtp = smtplib.SMTP(cfg["host"], port, timeout=30)
        with smtp:
            smtp.ehlo()
            if sec == "starttls":
                smtp.starttls(context=ctx)
                smtp.ehlo()
            if cfg["user"]:
                smtp.login(cfg["user"], unprotect(cfg["password"]))
            smtp.send_message(msg, to_addrs=list(to) + list(cc))
    except smtplib.SMTPAuthenticationError as e:
        raise RuntimeError(f"Authentification SMTP refusée ({e.smtp_code}). Vérifiez le compte / mot de passe d'application.") from e
    except (OSError, smtplib.SMTPException) as e:
        raise RuntimeError(f"Envoi impossible via {cfg['host']}:{port} — {e}") from e


def mail_body(title, intro, lines, message=""):
    """Corps HTML sobre aux couleurs NEXTSTEP + version texte."""
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    items = "".join(f"<li>{esc(l)}</li>" for l in lines)
    msg_html = "".join(f"<p style='margin:0 0 10px'>{esc(p)}</p>" for p in message.splitlines() if p.strip())
    html = f"""<div style="font-family:Segoe UI,Arial,sans-serif;color:#1d2a44;max-width:640px">
  <div style="border-bottom:3px solid #1FA9E1;padding:14px 0;margin-bottom:16px">
    <b style="font-size:20px;color:#1B2F6B;letter-spacing:.5px">NEXTSTEP</b>
    <span style="color:#5B6B82;font-size:13px">&nbsp;·&nbsp;DataCollect</span></div>
  <h2 style="color:#1B2F6B;font-size:17px;margin:0 0 10px">{esc(title)}</h2>
  {msg_html}<p style="margin:0 0 10px">{esc(intro)}</p>
  <ul style="padding-left:18px;margin:0 0 16px">{items}</ul>
  <p style="color:#5B6B82;font-size:12px;border-top:1px solid #E3E9F2;padding-top:10px">Fichier Excel en pièce jointe · envoyé par NEXTSTEP DataCollect</p>
</div>"""
    text = "\n".join([title, "", message, intro, *[f" - {l}" for l in lines], "", "Fichier Excel en pièce jointe."])
    return html, text
