"""Collecte OpenShift / OpenShift Virtualization (KubeVirt) — LECTURE SEULE.

Toutes les requêtes vers l'API passent par `_get` : uniquement des HTTP GET.
Aucune création, modification ou suppression n'est possible depuis ce module.
"""
import base64
import json
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SITES = [
    {"id": "vdc-rh", "label": "VDC Red Hat — Site 1 (OVE)", "console": "https://vdc-rh.nextstep-it.com",
     "api": "https://api.ove-tt.nextstep-it.com:6443", "oauth": "https://oauth-rh.nextstep-it.com"},
    {"id": "vdc-rh-02", "label": "VDC Red Hat — Site 2 (DX)", "console": "https://vdc-rh-02.nextstep-it.com",
     "api": "https://api.prod-cluster-dx.nextstep-it.com:6443", "oauth": "https://oauth-vdc02.nextstep-it.com"},
]
UA = "NEXTSTEP-DataCollect/1.0 (read-only)"
GiB = 1024 ** 3


class OpenShiftError(Exception):
    pass


def _ctx():
    return ssl._create_unverified_context()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def site_by_id(site_id):
    return next((s for s in SITES if s["id"] == site_id), None)


def discover(site):
    """Relit l'URL d'API et l'OAuth depuis la console publique (GET, sans identifiants)."""
    out = dict(site)
    try:
        req = urllib.request.Request(site["console"] + "/", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, context=_ctx(), timeout=10) as r:
            html = r.read(400000).decode("utf-8", "replace")
        m = re.search(r'"kubeAPIServerURL"\s*:\s*"([^"]+)"', html)
        if m:
            out["api"] = m.group(1).rstrip("/")
        m = re.search(r'"kubeAdminLogoutURL"\s*:\s*"(https://[^/"]+)', html)
        if m:
            out["oauth"] = m.group(1)
        m = re.search(r'"releaseVersion"\s*:\s*"([^"]+)"', html)
        if m:
            out["version"] = m.group(1)
    except Exception:
        pass
    return out


def token_request_url(site):
    """Page OpenShift « Display Token » via le fournisseur SSO (Authfort + OTP)."""
    q = urllib.parse.urlencode({"client_id": "openshift-browser-client", "idp": "SSO", "response_type": "code",
                                "redirect_uri": site["oauth"] + "/oauth/token/display"})
    return f"{site['oauth']}/oauth/authorize?{q}"


def login_local(site, username, password):
    """Compte LOCAL : flux OAuth « challenging client » (équivalent de `oc login -u -p`). Retourne un jeton."""
    q = urllib.parse.urlencode({"client_id": "openshift-challenging-client", "response_type": "token", "idp": "LOCAL"})
    req = urllib.request.Request(f"{site['oauth']}/oauth/authorize?{q}", method="GET")
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode())
    req.add_header("X-CSRF-Token", "1")
    req.add_header("User-Agent", UA)
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_ctx()))
    try:
        opener.open(req, timeout=20)
        raise OpenShiftError("Réponse inattendue du serveur OAuth.")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") or ""
        if e.code in (301, 302, 303) and "access_token=" in loc:
            frag = urllib.parse.urlparse(loc).fragment
            tok = urllib.parse.parse_qs(frag).get("access_token", [None])[0]
            if tok:
                return tok
        if e.code == 401:
            raise OpenShiftError("Identifiant ou mot de passe LOCAL incorrect.")
        raise OpenShiftError(f"Échec d'authentification OAuth (HTTP {e.code}).")
    except urllib.error.URLError as e:
        raise OpenShiftError(f"Serveur OAuth injoignable ({site['oauth']}) : {e.reason}")


def looks_like_token(text):
    t = (text or "").strip()
    return t.startswith("oc ") or "--token" in t or t.startswith("sha256~")


def parse_token_input(text):
    """Accepte un jeton brut ou la commande « oc login --token=… --server=… »."""
    text = (text or "").strip()
    tok = re.search(r"--token[= ]\s*(\S+)", text)
    srv = re.search(r"--server[= ]\s*(\S+)", text)
    token = tok.group(1) if tok else (text.split()[0] if text else "")
    token = token.strip("'\"")
    m = re.search(r"(sha256~[A-Za-z0-9_\-]+)", token)
    if m:
        token = m.group(1)
    return token, (srv.group(1).strip("'\"").rstrip("/") if srv else None)


class ConsoleSession:
    """Session sur la console OpenShift PUBLIQUE, ouverte comme le ferait un navigateur.
    L'API Kubernetes est ensuite lue via le relais de la console (/api/kubernetes/…),
    ce qui évite d'avoir besoin d'un accès direct à api.<cluster>:6443 (non public)."""

    def __init__(self, console):
        import http.cookiejar
        self.console = console.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_ctx()),
                                              urllib.request.HTTPCookieProcessor(self.jar))

    def _req(self, method, url, data=None):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("User-Agent", UA)
        req.add_header("Accept", "application/json, text/html")
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            r = self.op.open(req, timeout=60)
            return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()
        except urllib.error.URLError as e:
            raise OpenShiftError(f"Console OpenShift injoignable ({self.console}) : {e.reason}")

    def _follow(self, url, hops=12):
        for _ in range(hops):
            st, h, b = self._req("GET", url)
            if st in (301, 302, 303, 307, 308) and h.get("Location"):
                url = urllib.parse.urljoin(url, h.get("Location"))
                continue
            return st, h, b, url
        raise OpenShiftError("Trop de redirections pendant la connexion.")

    def authorize_url(self, idp):
        st, h, _ = self._req("GET", self.console + "/auth/login")
        loc = h.get("Location")
        if st not in (301, 302, 303) or not loc:
            raise OpenShiftError("La console n'a pas renvoyé vers le serveur OAuth.")
        return loc + "&" + urllib.parse.urlencode({"idp": idp})

    def login_local(self, username, password):
        import html as _html
        st, h, body, url = self._follow(self.authorize_url("LOCAL"))
        page = body.decode("utf-8", "replace")
        form = re.search(r"<form[^>]*action=\"([^\"]*)\"[^>]*>(.*?)</form>", page, re.S)
        if not form:
            raise OpenShiftError("Formulaire de connexion LOCAL introuvable sur le serveur OAuth.")
        fields = {}
        for inp in re.findall(r"<input[^>]*>", form.group(2)):
            attrs = dict(re.findall(r"(\w+)=\"([^\"]*)\"", inp))
            if attrs.get("type") == "hidden" and attrs.get("name"):
                fields[attrs["name"]] = _html.unescape(attrs.get("value", ""))
        fields.update(username=username, password=password)
        action = urllib.parse.urljoin(url, _html.unescape(form.group(1)))
        st, h, _ = self._req("POST", action, urllib.parse.urlencode(fields).encode())  # envoi du formulaire de connexion
        loc = h.get("Location") or ""
        if st not in (301, 302, 303) or "reason=" in loc or loc.startswith("/login"):
            raise OpenShiftError("Identifiant ou mot de passe LOCAL incorrect.")
        self._follow(urllib.parse.urljoin(action, loc))  # OAuth -> /auth/callback -> session console
        if not self.alive():
            raise OpenShiftError("Connexion refusée par la console (session non créée).")

    def use_cookie(self, cookie_text):
        """Session SSO déjà ouverte dans le navigateur : valeur de l'en-tête « Cookie » de la console."""
        import http.cookiejar
        host = urllib.parse.urlparse(self.console).hostname
        secure = self.console.startswith("https://")
        for part in (cookie_text or "").replace("\n", ";").split(";"):
            if "=" not in part:
                continue
            name, value = part.strip().split("=", 1)
            if not name:
                continue
            self.jar.set_cookie(http.cookiejar.Cookie(
                0, name.strip(), value.strip(), None, False, host, False, False, "/", True, secure,
                None, False, None, None, {}))
        if not self.alive():
            raise OpenShiftError("Cookie de session console invalide ou expiré. Reconnectez-vous à la console puis recopiez-le.")

    def alive(self):
        st, _, _ = self._req("GET", self.console + "/api/kubernetes/apis/user.openshift.io/v1/users/~")
        return st == 200

    def get_json(self, path, params=None):
        url = self.console + "/api/kubernetes" + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        st, _, body = self._req("GET", url)  # lecture seule
        if st == 200:
            return json.loads(body)
        if st == 401:
            raise OpenShiftError("Session console expirée. Reconnectez-vous.")
        raise urllib.error.HTTPError(url, st, "HTTP %s" % st, None, None)


class Client:
    def __init__(self, api=None, token=None, console=None):
        self.api, self.token, self.console = (api or "").rstrip("/"), token, console
        self.mode = "console" if console else "api"

    def _get(self, path, params=None):
        if self.console is not None:
            return self.console.get_json(path, params)
        url = self.api + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        req = urllib.request.Request(url, method="GET")  # lecture seule
        req.add_header("Authorization", "Bearer " + self.token)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", UA)
        try:
            with urllib.request.urlopen(req, context=_ctx(), timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise OpenShiftError("Jeton OpenShift invalide ou expiré. Reconnectez-vous.")
            raise
        except urllib.error.URLError as e:
            host = urllib.parse.urlparse(self.api).netloc
            if isinstance(e.reason, socket.gaierror):
                raise OpenShiftError(f"API OpenShift introuvable ({host}). Vérifiez que le VPN est connecté.")
            raise OpenShiftError(f"API OpenShift injoignable ({host}) : {e.reason}")

    def list(self, path):
        items, cont = [], None
        while True:
            params = {"limit": 500}
            if cont:
                params["continue"] = cont
            data = self._get(path, params)
            items.extend(data.get("items") or [])
            cont = (data.get("metadata") or {}).get("continue")
            if not cont:
                return items

    def try_list(self, path):
        try:
            return self.list(path)
        except urllib.error.HTTPError:
            return None

    def whoami(self):
        return (self._get("/apis/user.openshift.io/v1/users/~").get("metadata") or {}).get("name")

    def version(self):
        try:
            return self._get("/version").get("gitVersion")
        except Exception:
            return None


# ---------------------------------------------------------------- utilitaires
_UNITS = {"Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4, "Pi": 1024 ** 5,
          "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "m": 1e-3, "": 1}


def qty_bytes(q):
    if q is None:
        return 0
    m = re.match(r"^\s*([0-9.]+)\s*([A-Za-z]*)\s*$", str(q))
    if not m:
        return 0
    return float(m.group(1)) * _UNITS.get(m.group(2), 1)


def qty_cpu(q):
    if q is None:
        return 0
    s = str(q)
    return float(s[:-1]) / 1000 if s.endswith("m") else float(s)


def _ns_list(client, path_tpl, namespaces):
    out = []
    for ns in namespaces:
        part = client.try_list(path_tpl.format(ns=ns))
        if part:
            out.extend(part)
    return out


def _all(client, cluster_path, ns_path_tpl, namespaces):
    """Liste à l'échelle du cluster, sinon projet par projet (selon les droits de l'utilisateur)."""
    items = client.try_list(cluster_path)
    if items is not None:
        return items
    return _ns_list(client, ns_path_tpl, namespaces)


INTERNAL_LABEL = re.compile(r"(kubevirt\.io|kubernetes\.io|openshift\.io|app\.kubernetes|^vm\.|^flavor\.|^os\.|^workload\.)")


# ---------------------------------------------------------------- collecte
def collect(client, site, progress=lambda pct, msg: None):
    progress(5, "Vérification de l'identité OpenShift…")
    user = client.whoami()
    version = client.version()

    progress(10, "Lecture des projets OpenShift…")
    projects = client.list("/apis/project.openshift.io/v1/projects")
    namespaces = [p["metadata"]["name"] for p in projects]

    progress(25, f"{len(namespaces)} projets — lecture des machines virtuelles…")
    vms = _all(client, "/apis/kubevirt.io/v1/virtualmachines", "/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachines", namespaces)
    progress(45, f"{len(vms)} VM — lecture des instances en cours d'exécution…")
    vmis = _all(client, "/apis/kubevirt.io/v1/virtualmachineinstances", "/apis/kubevirt.io/v1/namespaces/{ns}/virtualmachineinstances", namespaces)
    progress(60, "Lecture des volumes (PVC) et classes de stockage…")
    pvcs = _all(client, "/api/v1/persistentvolumeclaims", "/api/v1/namespaces/{ns}/persistentvolumeclaims", namespaces)
    scs = client.try_list("/apis/storage.k8s.io/v1/storageclasses") or []
    progress(70, "Lecture des types d'instance et snapshots…")
    cit = {i["metadata"]["name"]: i for i in (client.try_list("/apis/instancetype.kubevirt.io/v1beta1/virtualmachineclusterinstancetypes") or [])}
    nit = {(i["metadata"]["namespace"], i["metadata"]["name"]): i
           for i in (_all(client, "/apis/instancetype.kubevirt.io/v1beta1/virtualmachineinstancetypes",
                          "/apis/instancetype.kubevirt.io/v1beta1/namespaces/{ns}/virtualmachineinstancetypes", namespaces) or [])}
    snaps = _all(client, "/apis/snapshot.kubevirt.io/v1beta1/virtualmachinesnapshots",
                 "/apis/snapshot.kubevirt.io/v1beta1/namespaces/{ns}/virtualmachinesnapshots", namespaces) or []

    progress(85, "Consolidation des données…")
    vmi_by = {(i["metadata"]["namespace"], i["metadata"]["name"]): i for i in vmis}
    pvc_by = {(p["metadata"]["namespace"], p["metadata"]["name"]): p for p in pvcs}
    snap_count = {}
    for s in snaps:
        src = ((s.get("spec") or {}).get("source") or {}).get("name")
        k = (s["metadata"]["namespace"], src)
        snap_count[k] = snap_count.get(k, 0) + 1
    proj_meta = {p["metadata"]["name"]: p for p in projects}

    out = []
    for vm in vms:
        md, spec, st = vm["metadata"], vm.get("spec") or {}, vm.get("status") or {}
        ns, name = md["namespace"], md["name"]
        tpl = ((spec.get("template") or {}).get("spec") or {})
        dom = tpl.get("domain") or {}
        vmi = vmi_by.get((ns, name))
        vdom = (vmi or {}).get("spec", {}).get("domain") or {}

        # vCPU / RAM : instance en cours > type d'instance > définition de la VM
        it = None
        itref = spec.get("instancetype") or {}
        if itref.get("name"):
            it = cit.get(itref["name"]) if itref.get("kind", "").lower().startswith("virtualmachinecluster") or not itref.get("kind") else nit.get((ns, itref["name"]))
            it = it or cit.get(itref["name"]) or nit.get((ns, itref["name"]))
        cpu_src = vdom.get("cpu") or dom.get("cpu") or {}
        if it and not vmi:
            vcpu = int(((it.get("spec") or {}).get("cpu") or {}).get("guest") or 0)
        else:
            vcpu = int((cpu_src.get("cores") or 1) * (cpu_src.get("sockets") or 1) * (cpu_src.get("threads") or 1))
            if not cpu_src and it:
                vcpu = int(((it.get("spec") or {}).get("cpu") or {}).get("guest") or 0)
            if not cpu_src and not it:
                req = ((dom.get("resources") or {}).get("requests") or {}).get("cpu")
                vcpu = max(1, round(qty_cpu(req))) if req else 1
        mem = ((vdom.get("memory") or {}).get("guest") or (dom.get("memory") or {}).get("guest")
               or ((dom.get("resources") or {}).get("requests") or {}).get("memory")
               or (((it or {}).get("spec") or {}).get("memory") or {}).get("guest"))
        ram_gb = round(qty_bytes(mem) / GiB, 2)

        # Disques : volumes PVC / DataVolume -> taille et classe de stockage
        dvt = {d["metadata"]["name"]: d for d in (spec.get("dataVolumeTemplates") or [])}
        disks = []
        for vol in tpl.get("volumes") or []:
            claim = (vol.get("persistentVolumeClaim") or {}).get("claimName") or (vol.get("dataVolume") or {}).get("name")
            if not claim:
                continue
            pvc = pvc_by.get((ns, claim))
            if pvc:
                size = (pvc.get("status") or {}).get("capacity", {}).get("storage") or \
                       ((pvc.get("spec") or {}).get("resources") or {}).get("requests", {}).get("storage")
                sc = (pvc.get("spec") or {}).get("storageClassName")
                mode = (pvc.get("spec") or {}).get("volumeMode")
            else:
                d = dvt.get(claim, {}).get("spec") or {}
                stor = d.get("storage") or d.get("pvc") or {}
                size = ((stor.get("resources") or {}).get("requests") or {}).get("storage")
                sc, mode = stor.get("storageClassName"), stor.get("volumeMode")
            disks.append({"label": vol.get("name") or claim, "size_gb": round(qty_bytes(size) / GiB, 2),
                          "datastore": sc or "(classe par défaut)", "thin": True, "pvc": claim, "volume_mode": mode})

        status = st.get("printableStatus") or ("Running" if vmi else "Stopped")
        power = {"Running": "on", "Stopped": "off", "Paused": "suspended", "Stopping": "on", "Starting": "on",
                 "Migrating": "on"}.get(status, "off")
        vst = (vmi or {}).get("status") or {}
        ifaces = vst.get("interfaces") or []
        ips = [ip for i in ifaces for ip in (i.get("ipAddresses") or ([i.get("ipAddress")] if i.get("ipAddress") else [])) if ip and ":" not in ip]
        agent = any(c.get("type") == "AgentConnected" and c.get("status") == "True" for c in vst.get("conditions") or [])
        labels = md.get("labels") or {}
        ann = md.get("annotations") or {}
        os_name = ((vst.get("guestOSInfo") or {}).get("prettyName") or ann.get("vm.kubevirt.io/os")
                   or labels.get("vm.kubevirt.io/template") or (spec.get("preference") or {}).get("name") or "")
        pdisp = ((proj_meta.get(ns) or {}).get("metadata", {}).get("annotations") or {}).get("openshift.io/display-name")

        out.append({
            "id": md.get("uid") or f"{ns}/{name}", "name": name, "uuid": md.get("uid"), "template": False,
            "power": power, "status_text": status,
            "created": md.get("creationTimestamp"), "created_source": "k8s",
            "os": os_name, "annotation": ann.get("description") or ann.get("openshift.io/description") or "",
            "vcpu": vcpu, "cores_per_socket": cpu_src.get("cores") or 1, "ram_gb": ram_gb,
            "disks": disks, "disk_gb": round(sum(d["size_gb"] for d in disks), 2), "used_gb": None,
            "cpu_usage_mhz": 0, "cpu_max_mhz": 0, "mem_usage_mb": 0, "uptime_s": 0, "boot_time": None,
            "host": vst.get("nodeName"), "cluster": site["label"], "datacenter": site["id"],
            "folder_path": [ns], "resource_pool": [], "vapp": None, "namespace": ns, "project_display": pdisp,
            "ip": ips[0] if ips else None, "ips": ips, "hostname": (vst.get("guestOSInfo") or {}).get("hostname"),
            "tools": "guestAgentConnected" if agent else ("guestAgentNotConnected" if vmi else ""),
            "networks": [n.get("name") for n in tpl.get("networks") or []],
            "datastores": sorted({d["datastore"] for d in disks}),
            "snapshots": snap_count.get((ns, name), 0), "hw_version": (tpl.get("domain") or {}).get("machine", {}).get("type"),
            "custom": {"Instance type": itref["name"]} if itref.get("name") else {},
            "tags": {k: [v] for k, v in labels.items() if not INTERNAL_LABEL.search(k)},
        })

    used_sc = {d["datastore"] for v in out for d in v["disks"]}
    datastores = [{"name": s["metadata"]["name"], "type": s.get("provisioner"), "capacity_gb": 0, "free_gb": 0} for s in scs]
    known = {d["name"] for d in datastores}
    datastores += [{"name": n, "type": "storage class", "capacity_gb": 0, "free_gb": 0} for n in sorted(used_sc - known)]
    progress(100, "Collecte terminée")
    return {
        "platform": "openshift",
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "vcenter": {"host": site["console"].replace("https://", ""), "version": site.get("version") or version,
                    "build": version, "name": f"Red Hat OpenShift — {site['label']}", "user": user,
                    "api": client.api or f"{site['console']}/api/kubernetes (via console)"},
        "datastores": datastores,
        "custom_fields": ["Instance type"],
        "tag_categories": sorted({k for v in out for k in v["tags"]}),
        "projects_total": len(namespaces),
        "vms": out,
    }
