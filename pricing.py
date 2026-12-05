"""Lecture de la Price List NEXTSTEP (xlsx) -> catalogue de produits."""
import glob
import os
import re

import openpyxl

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Valeurs de secours si un Product ID est absent de la price list
FALLBACK = {
    "NSVPC-Vmw-VMS": 115, "NSVPC-Vmw-VMM": 220, "NSVPC-Vmw-VML": 370, "NSVPC-Vmw-VMXL": 640,
    "NSVPC-Vmw-vCPU": 13.6, "NSVPC-Vmw-vRAM": 14.5,
    "NS-vDisk-NVME-Vmw": 0.7, "NS-vDisk-SSD-Vmw": 0.45, "NS-vDisk-SAS-Vmw": 0.25, "NS-vDisk-NLSAS-Vmw": 0.18,
    "NSVDC-Vmw-vCPU": 14.7, "NS-VDC-Vmw-vRAM": 15.6,
    "NS-SS3-2VM": 30, "NSVPC-Vmw-CRE": 350,
}

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_.]*[A-Za-z0-9\-]$")


def find_pricelist():
    files = [f for f in glob.glob(os.path.join(BASE_DIR, "*.xlsx")) if not os.path.basename(f).startswith("~$")]
    files.sort(key=lambda f: ("price" not in f.lower(), -os.path.getmtime(f)))
    return files[0] if files else None


def load_pricelist(path=None):
    path = path or find_pricelist()
    items, seen = [], set()
    meta = {"file": os.path.basename(path) if path else None, "currency": "TND"}
    if not path:
        for pid, price in FALLBACK.items():
            items.append({"id": pid, "description": pid, "price": price, "term": 12, "sheet": "Défaut", "section": ""})
        return {"meta": meta, "items": items}

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    for ws in wb.worksheets:
        if ws.title.upper() == "SOMMAIRE":
            continue
        section = ""
        for row in ws.iter_rows(values_only=True):
            cells = list(row) + [None] * 6
            a, b, c, d, e = cells[0], cells[1], cells[2], cells[3], cells[4]
            if a is None:
                continue
            a_s = str(a).strip()
            if isinstance(e, (int, float)) and isinstance(b, str) and " " not in a_s and _ID_RE.match(a_s):
                key = (ws.title, a_s)
                if key in seen:
                    continue
                seen.add(key)
                items.append({
                    "id": a_s,
                    "description": " ".join(b.split()),
                    "price": round(float(e), 4),
                    "unit": c if isinstance(c, (int, float)) else 1,
                    "term": int(d) if isinstance(d, (int, float)) else 12,
                    "sheet": ws.title.strip(),
                    "section": section,
                })
            elif a_s not in ("Product ID", "SKU") and (b is None or isinstance(b, str)) and not isinstance(e, (int, float)):
                if len(a_s) < 80 and not a_s.lower().startswith(("existance", "backup et", "destination")):
                    section = a_s
    wb.close()

    ids = {i["id"] for i in items}
    for pid, price in FALLBACK.items():
        if pid not in ids:
            items.append({"id": pid, "description": pid + " (valeur par défaut)", "price": price,
                          "term": 12, "sheet": "Défaut", "section": ""})
    return {"meta": meta, "items": items}
