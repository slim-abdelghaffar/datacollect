"""Collecte de l'inventaire VM depuis vCenter (pyVmomi + API REST pour les tags)."""
import base64
import json
import re
import ssl
import urllib.request
from datetime import datetime, timezone

from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim, vmodl

GB = 1024 ** 3


def normalize_host(raw):
    raw = (raw or "").strip()
    raw = re.sub(r"^https?://", "", raw, flags=re.I).split("/")[0]
    port = 443
    if ":" in raw:
        h, p = raw.rsplit(":", 1)
        if p.isdigit():
            raw, port = h, int(p)
    return raw, port


def _ctx():
    # vCenter utilise généralement un certificat auto-signé
    return ssl._create_unverified_context()


def connect(host, user, pwd, port=443):
    return SmartConnect(host=host, user=user, pwd=pwd, port=port, sslContext=_ctx(), connectionPoolTimeout=120)


def disconnect(si):
    try:
        Disconnect(si)
    except Exception:
        pass


def is_alive(si):
    try:
        return si.content.sessionManager.currentSession is not None
    except Exception:
        return False


def _key(o):
    return f"{o._wsdlName}:{o._moId}" if o is not None else None


def _retrieve(content, obj_type, props, skipped=None):
    """Lit les propriétés ; celles non supportées par la version de vCenter sont retirées puis la requête est relancée."""
    props = list(props)
    while True:
        try:
            return _retrieve_once(content, obj_type, props)
        except vmodl.query.InvalidProperty as e:
            bad = getattr(e, "name", None)
            if not bad or bad not in props:
                raise
            props.remove(bad)
            if skipped is not None:
                skipped.append(bad)


def _retrieve_once(content, obj_type, props):
    view = content.viewManager.CreateContainerView(content.rootFolder, [obj_type], True)
    try:
        PC = vmodl.query.PropertyCollector
        ts = PC.TraversalSpec(name="tv", path="view", skip=False, type=vim.view.ContainerView)
        ospec = PC.ObjectSpec(obj=view, skip=True, selectSet=[ts])
        pspec = PC.PropertySpec(type=obj_type, pathSet=props, all=False)
        fspec = PC.FilterSpec(objectSet=[ospec], propSet=[pspec])
        pc = content.propertyCollector
        res = pc.RetrievePropertiesEx([fspec], PC.RetrieveOptions(maxObjects=500))
        out = []
        while res:
            for oc in res.objects:
                d = {"_obj": oc.obj, "_key": _key(oc.obj), "_moid": oc.obj._moId}
                for p in oc.propSet or []:
                    d[p.name] = p.val
                out.append(d)
            res = pc.ContinueRetrievePropertiesEx(res.token) if res.token else None
        return out
    finally:
        view.Destroy()


def _iso(dt):
    if not dt:
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt.year < 1980:  # createDate absent sur anciennes VM (valeur epoch)
            return None
        return dt.isoformat()
    except Exception:
        return None


def _count_snapshots(snap_info):
    if not snap_info or not getattr(snap_info, "rootSnapshotList", None):
        return 0
    stack, n = list(snap_info.rootSnapshotList), 0
    while stack:
        s = stack.pop()
        n += 1
        stack.extend(s.childSnapshotList or [])
    return n


# ---------------------------------------------------------------- tags REST
def fetch_tags(host, port, user, pwd, log=lambda m: None):
    """Retourne {vm_moid: {categorie: [tags]}} — best effort (vSphere 6.5+ / 7+)."""
    base = f"https://{host}:{port}"
    ctx = _ctx()
    auth = "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()

    def call(method, path, token=None, body=None, basic=False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if basic:
            req.add_header("Authorization", auth)
        if token:
            req.add_header("vmware-api-session-id", token)
        with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else None

    result = {}
    # API moderne (/api) puis ancienne (/rest)
    for flavor in ("api", "rest"):
        try:
            if flavor == "api":
                token = call("POST", "/api/session", basic=True)
                cat_ids = call("GET", "/api/cis/tagging/category", token)
                cats = {c: call("GET", f"/api/cis/tagging/category/{c}", token)["name"] for c in cat_ids}
                tag_ids = call("GET", "/api/cis/tagging/tag", token)
                tags = {t: call("GET", f"/api/cis/tagging/tag/{t}", token) for t in tag_ids}
                assoc = call("POST", "/api/cis/tagging/tag-association?action=list-attached-objects-on-tags",
                             token, {"tag_ids": tag_ids}) if tag_ids else []
                end = lambda: call("DELETE", "/api/session", token)
            else:
                token = call("POST", "/rest/com/vmware/cis/session", basic=True)["value"]
                cat_ids = call("GET", "/rest/com/vmware/cis/tagging/category", token)["value"]
                cats = {c: call("GET", f"/rest/com/vmware/cis/tagging/category/id:{c}", token)["value"]["name"]
                        for c in cat_ids}
                tag_ids = call("GET", "/rest/com/vmware/cis/tagging/tag", token)["value"]
                tags = {t: call("GET", f"/rest/com/vmware/cis/tagging/tag/id:{t}", token)["value"] for t in tag_ids}
                assoc = call("POST", "/rest/com/vmware/cis/tagging/tag-association?~action=list-attached-objects-on-tags",
                             token, {"tag_ids": tag_ids})["value"] if tag_ids else []
                end = lambda: call("DELETE", "/rest/com/vmware/cis/session", token)
            for a in assoc or []:
                t = tags.get(a["tag_id"])
                if not t:
                    continue
                cat = cats.get(t.get("category_id"), "Tag")
                for o in a.get("object_ids", []):
                    if o.get("type") == "VirtualMachine":
                        result.setdefault(o["id"], {}).setdefault(cat, []).append(t["name"])
            try:
                end()
            except Exception:
                pass
            log(f"{len(tag_ids)} tags récupérés")
            return result
        except Exception as e:  # noqa: BLE001
            log(f"Tags via /{flavor} indisponibles ({e.__class__.__name__})")
    return result


# ---------------------------------------------------------------- dates de création (vCenter < 6.7)
CREATION_EVENTS = ["VmCreatedEvent", "VmClonedEvent", "VmDeployedEvent", "VmRegisteredEvent",
                   "VmDiscoveredEvent", "VmBeingCreatedEvent", "VmUuidAssignedEvent", "VmInstanceUuidAssignedEvent"]

# Attribut personnalisé vCenter contenant la date de création saisie par l'équipe (date exacte)
ATTR_DATE_RE = re.compile(r"(date.*(cr[ée]a|mise en service|provision|d[ée]ploi))|(cr[ée]a\w*.*date)|(^created?$)|(creation.?date)", re.I)


def parse_date(value):
    """Date saisie à la main : 25/11/2024, 25-11-2024, 2024-11-25, 25/11/24 (jour en premier)."""
    s = str(value or "").strip()
    for rx, order in ((r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", "ymd"), (r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", "dmy")):
        m = re.match(rx, s)
        if not m:
            continue
        a, b, c = (int(x) for x in m.groups())
        y, mo, d = (a, b, c) if order == "ymd" else (c if c > 99 else 2000 + c, b, a)
        try:
            return datetime(y, mo, d, tzinfo=timezone.utc).isoformat()
        except ValueError:
            return None
    return None


def fetch_creation_events(content, log=lambda m: None, max_events=200000):
    """{vm_moid: date ISO} = plus ancien événement de création connu (limité à la rétention des événements vCenter)."""
    out = {}
    collector = None
    for types in (CREATION_EVENTS, CREATION_EVENTS[:6], CREATION_EVENTS[:4]):
        try:
            collector = content.eventManager.CreateCollectorForEvents(vim.event.EventFilterSpec(eventTypeId=types))
            break
        except Exception as e:  # noqa: BLE001
            log(f"Événements indisponibles ({e.__class__.__name__})")
    if collector is None:
        return out
    try:
        collector.SetCollectorPageSize(1000)
        collector.RewindCollector()
        seen = 0
        while seen < max_events:
            page = collector.ReadNextEvents(1000)
            if not page:
                break
            seen += len(page)
            for ev in page:
                vm = getattr(getattr(ev, "vm", None), "vm", None)
                if vm is None or not ev.createdTime:
                    continue
                iso = _iso(ev.createdTime)
                if iso and (vm._moId not in out or iso < out[vm._moId]):
                    out[vm._moId] = iso
            log(f"{seen} événements de création analysés…")
    finally:
        try:
            collector.DestroyCollector()
        except Exception:
            pass
    return out


def estimate_dates(si, pending, on_result, should_stop=lambda: False, workers=4, timeout_s=45):
    """Estimation de la date de création, en ARRIÈRE-PLAN après la collecte :
    plus ancienne date des fichiers de la VM (.vmx, .vmsd, .vmxf, .nvram, .vmdk) dans SON dossier.
    Recherche de fichiers en lecture seule (HostDatastoreBrowser.SearchDatastore), un petit dossier par VM."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    content = si.RetrieveContent()
    browsers = {}
    for d in _retrieve(content, vim.Datastore, ["name", "browser"]):
        browsers[d.get("name")] = d.get("browser")
    spec = vim.host.DatastoreBrowser.SearchSpec(
        details=vim.host.DatastoreBrowser.FileInfo.Details(fileType=True, modification=True),
        matchPattern=["*.vmx", "*.vmsd", "*.vmxf", "*.nvram", "*.vmdk"])

    def one(item):
        if should_stop():
            return
        m = re.match(r"\[(.+?)\]\s*(.*)/[^/]+$", item.get("path") or "")
        br = browsers.get(m.group(1)) if m else None
        if not br:
            on_result(item["id"], None)
            return
        iso = None
        try:
            task = br.SearchDatastore_Task(f"[{m.group(1)}] {m.group(2)}", spec)
            start = time.time()
            while task.info.state in ("queued", "running") and time.time() - start < timeout_s:
                time.sleep(0.5)
            if task.info.state == "success" and task.info.result:
                dates = [f.modification for f in (task.info.result.file or []) if getattr(f, "modification", None)]
                iso = _iso(min(dates)) if dates else None
        except Exception:  # noqa: BLE001
            iso = None
        on_result(item["id"], iso)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, pending))


# ---------------------------------------------------------------- collecte
def collect(si, host, port, user, pwd, progress=lambda pct, msg: None, date_cache=None):
    content = si.RetrieveContent()
    about = content.about
    progress(5, "Lecture de l'arborescence vCenter…")

    names, parents = {}, {}
    for d in _retrieve(content, vim.Datacenter, ["name", "parent"]):
        names[d["_key"]] = d.get("name")
        parents[d["_key"]] = _key(d.get("parent"))
    for f in _retrieve(content, vim.Folder, ["name", "parent"]):
        names[f["_key"]] = f.get("name")
        parents[f["_key"]] = _key(f.get("parent"))
    datacenters = {k for k in names if k.startswith("Datacenter:")}

    progress(12, "Lecture des clusters, hôtes et pools…")
    compute = {c["_key"]: c.get("name") for c in _retrieve(content, vim.ComputeResource, ["name"])}
    hosts = {}
    for h in _retrieve(content, vim.HostSystem, ["name", "parent"]):
        hosts[h["_key"]] = {"name": h.get("name"), "cluster": compute.get(_key(h.get("parent")))}
    pools = {}
    for p in _retrieve(content, vim.ResourcePool, ["name", "parent"]):
        pools[p["_key"]] = {"name": p.get("name"), "parent": _key(p.get("parent"))}

    progress(18, "Lecture des datastores et réseaux…")
    datastores = {}
    for d in _retrieve(content, vim.Datastore, ["name", "summary.type", "summary.capacity", "summary.freeSpace"]):
        datastores[d["_key"]] = {
            "name": d.get("name"), "type": d.get("summary.type"),
            "capacity_gb": round((d.get("summary.capacity") or 0) / GB, 1),
            "free_gb": round((d.get("summary.freeSpace") or 0) / GB, 1),
        }
    networks = {n["_key"]: n.get("name") for n in _retrieve(content, vim.Network, ["name"])}
    fields = {}
    try:
        fields = {f.key: f.name for f in (content.customFieldsManager.field or [])}
    except Exception:
        pass

    progress(25, "Collecte des machines virtuelles (peut prendre un moment)…")
    vm_props = [
        "name", "parent", "parentVApp", "resourcePool", "datastore", "network", "customValue", "snapshot",
        "config.uuid", "config.template", "config.createDate", "config.guestFullName", "config.annotation",
        "config.hardware.numCPU", "config.hardware.numCoresPerSocket", "config.hardware.memoryMB",
        "config.hardware.device", "config.version", "config.files.vmPathName",
        "runtime.powerState", "runtime.host", "runtime.bootTime", "runtime.maxCpuUsage",
        "summary.quickStats.overallCpuUsage", "summary.quickStats.guestMemoryUsage",
        "summary.quickStats.uptimeSeconds", "summary.storage.committed", "summary.storage.uncommitted",
        "guest.ipAddress", "guest.hostName", "guest.toolsRunningStatus", "guest.guestFullName", "guest.net",
    ]
    skipped = []
    raw_vms = _retrieve(content, vim.VirtualMachine, vm_props, skipped)
    # Date exacte saisie dans un attribut personnalisé vCenter (ex. « Date de création »)
    date_fields = {k for k, n in fields.items() if ATTR_DATE_RE.search(n or "")}
    attr_dates = {}
    for r in raw_vms:
        for cv in r.get("customValue") or []:
            if cv.key in date_fields and getattr(cv, "value", None):
                iso = parse_date(cv.value)
                if iso:
                    attr_dates[r["_moid"]] = iso
                    break
    creation_events = {}
    if any(not _iso(r.get("config.createDate")) and r["_moid"] not in attr_dates for r in raw_vms):
        progress(60, f"{len(raw_vms)} VM — vCenter {about.version} : recherche des événements de création…")
        creation_events = fetch_creation_events(content, lambda m: progress(65, m))
    # Dates manquantes : reprises du cache, sinon estimées APRÈS la collecte, en arrière-plan (voir estimate_dates)
    file_dates = {m: d for m, d in (date_cache or {}).items()}
    pending = [{"id": r["_moid"], "path": r.get("config.files.vmPathName")} for r in raw_vms
               if not _iso(r.get("config.createDate")) and r["_moid"] not in creation_events and r["_moid"] not in attr_dates
               and r["_moid"] not in file_dates and r.get("config.files.vmPathName")]
    progress(70, f"{len(raw_vms)} VM trouvées — récupération des tags…")
    tags = fetch_tags(host, port, user, pwd, log=lambda m: progress(75, m))

    progress(85, "Consolidation des données…")

    def folder_chain(k):
        chain, dc = [], None
        guard = 0
        while k and guard < 50:
            guard += 1
            if k in datacenters:
                dc = names.get(k)
                break
            nm = names.get(k)
            if nm is not None:
                chain.append(nm)
            k = parents.get(k)
        chain.reverse()
        if chain and chain[0] == "vm":  # dossier racine VM caché du datacenter
            chain = chain[1:]
        return chain, dc

    def pool_chain(k):
        chain, guard = [], 0
        while k in pools and guard < 50:
            guard += 1
            chain.append(pools[k]["name"])
            k = pools[k]["parent"]
        chain.reverse()
        if chain and chain[0] == "Resources":
            chain = chain[1:]
        return chain

    vms = []
    for r in raw_vms:
        disks = []
        for dev in r.get("config.hardware.device") or []:
            if isinstance(dev, vim.vm.device.VirtualDisk):
                b = dev.backing
                ds = datastores.get(_key(getattr(b, "datastore", None)), {}).get("name")
                if not ds:
                    m = re.match(r"\[(.+?)\]", getattr(b, "fileName", "") or "")
                    ds = m.group(1) if m else None
                size = getattr(dev, "capacityInBytes", None) or (dev.capacityInKB or 0) * 1024
                disks.append({
                    "label": dev.deviceInfo.label if dev.deviceInfo else "Disk",
                    "size_gb": round(size / GB, 2),
                    "datastore": ds,
                    "thin": bool(getattr(b, "thinProvisioned", False)),
                })

        parent_key = _key(r.get("parent"))
        vapp = None
        if not parent_key and r.get("parentVApp"):
            vapp = r["parentVApp"].name if hasattr(r["parentVApp"], "name") else None
            parent_key = None
        chain, dc = folder_chain(parent_key)
        rp_chain = pool_chain(_key(r.get("resourcePool")))
        host_info = hosts.get(_key(r.get("runtime.host")), {})

        ips = []
        for nic in r.get("guest.net") or []:
            for ip in nic.ipAddress or []:
                if ":" not in ip:
                    ips.append(ip)
        custom = {}
        for cv in r.get("customValue") or []:
            if getattr(cv, "value", None):
                custom[fields.get(cv.key, str(cv.key))] = cv.value

        power = str(r.get("runtime.powerState") or "")
        power = {"poweredOn": "on", "poweredOff": "off", "suspended": "suspended"}.get(power, power)
        vms.append({
            "id": r["_moid"],
            "name": r.get("name"),
            "uuid": r.get("config.uuid"),
            "template": bool(r.get("config.template")),
            "power": power,
            "created": (_iso(r.get("config.createDate")) or attr_dates.get(r["_moid"]) or creation_events.get(r["_moid"])
                        or file_dates.get(r["_moid"])),
            "created_source": "vm" if _iso(r.get("config.createDate")) else (
                "attribute" if r["_moid"] in attr_dates else (
                    "event" if r["_moid"] in creation_events else ("files" if r["_moid"] in file_dates else None))),
            "os": r.get("guest.guestFullName") or r.get("config.guestFullName"),
            "annotation": (r.get("config.annotation") or "").strip(),
            "vcpu": r.get("config.hardware.numCPU") or 0,
            "cores_per_socket": r.get("config.hardware.numCoresPerSocket") or 1,
            "ram_gb": round((r.get("config.hardware.memoryMB") or 0) / 1024, 2),
            "disks": disks,
            "disk_gb": round(sum(d["size_gb"] for d in disks), 2),
            "used_gb": round((r.get("summary.storage.committed") or 0) / GB, 2),
            "cpu_usage_mhz": r.get("summary.quickStats.overallCpuUsage") or 0,
            "cpu_max_mhz": r.get("runtime.maxCpuUsage") or 0,
            "mem_usage_mb": r.get("summary.quickStats.guestMemoryUsage") or 0,
            "uptime_s": r.get("summary.quickStats.uptimeSeconds") or 0,
            "boot_time": _iso(r.get("runtime.bootTime")),
            "host": host_info.get("name"),
            "cluster": host_info.get("cluster"),
            "datacenter": dc,
            "folder_path": chain,
            "resource_pool": rp_chain,
            "vapp": vapp,
            "ip": r.get("guest.ipAddress"),
            "ips": ips,
            "hostname": r.get("guest.hostName"),
            "tools": str(r.get("guest.toolsRunningStatus") or ""),
            "networks": [networks.get(_key(n)) for n in (r.get("network") or []) if networks.get(_key(n))],
            "datastores": [datastores.get(_key(d), {}).get("name") for d in (r.get("datastore") or [])],
            "snapshots": _count_snapshots(r.get("snapshot")),
            "hw_version": r.get("config.version"),
            "custom": custom,
            "tags": tags.get(r["_moid"], {}),
        })

    progress(100, "Collecte terminée")
    return {
        "platform": "vmware",
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "vcenter": {"host": host, "version": about.version, "build": about.build, "name": about.fullName},
        "datastores": sorted(datastores.values(), key=lambda d: d["name"] or ""),
        "custom_fields": sorted(set(fields.values())),
        "tag_categories": sorted({c for t in tags.values() for c in t}),
        "unsupported_properties": skipped,
        "date_attributes": sorted(fields[k] for k in date_fields),
        "pending_dates": pending,
        "vms": vms,
    }
