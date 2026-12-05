"""Jeu de données de démonstration (sans connexion vCenter)."""
import random
from datetime import datetime, timedelta, timezone

CLIENTS = [
    ("BANQUE-ATB", "Prod"), ("BANQUE-ATB", "Recette"), ("TUNISIE-TELECOM", "Prod"), ("STEG", "Prod"),
    ("ASSURANCES-STAR", "Prod"), ("ASSURANCES-STAR", "DR"), ("POULINA", "Prod"), ("MINISTERE-SANTE", "Prod"),
    ("OOREDOO", "Dev"), ("TUNISAIR", "Prod"), ("CNSS", "Prod"), ("BIAT", "Prod"), ("SOTETEL", "Test"),
    ("UTICA", "Prod"), ("DELICE", "Prod"), ("INTERNE-NEXTSTEP", "Infra"),
]
ROLES = ["web", "app", "db", "ad", "file", "backup", "proxy", "erp", "mail", "k8s", "elk", "sql"]
OS = ["Microsoft Windows Server 2022 (64-bit)", "Microsoft Windows Server 2019 (64-bit)",
      "Red Hat Enterprise Linux 9 (64-bit)", "Ubuntu Linux (64-bit)", "CentOS 7 (64-bit)",
      "Debian GNU/Linux 12 (64-bit)", "Oracle Linux 8 (64-bit)"]
DATASTORES = [
    {"name": "DS-NVME-01", "type": "VMFS", "capacity_gb": 15360, "free_gb": 4210},
    {"name": "DS-SSD-01", "type": "VMFS", "capacity_gb": 30720, "free_gb": 9800},
    {"name": "DS-SSD-02", "type": "VMFS", "capacity_gb": 30720, "free_gb": 12040},
    {"name": "DS-SAS-01", "type": "VMFS", "capacity_gb": 61440, "free_gb": 20500},
    {"name": "DS-NLSAS-ARCHIVE", "type": "NFS", "capacity_gb": 122880, "free_gb": 60100},
]
SIZES = [(1, 2), (2, 4), (2, 8), (4, 8), (4, 16), (6, 32), (8, 32), (8, 64), (16, 64)]


OS_STORAGE = {"DS-NVME-01": "lvms-nvme", "DS-SSD-01": "ocs-ssd-ceph-rbd", "DS-SSD-02": "ocs-ssd-ceph-rbd",
              "DS-SAS-01": "ceph-rbd-sas", "DS-NLSAS-ARCHIVE": "nfs-nlsas-archive"}


def generate(seed=42, platform="vmware"):
    data = _generate(seed)
    if platform != "openshift":
        data["platform"] = "vmware"
        return data
    # Variante OpenShift Virtualization : namespaces, classes de stockage, labels
    vms = [v for v in data["vms"] if not v["template"]]
    for v in vms:
        client = v["tags"]["Client"][0]
        env = v["tags"]["Environnement"][0]
        ns = f"{client.lower()}-{env.lower()}"
        for d in v["disks"]:
            d["datastore"] = OS_STORAGE[d["datastore"]]
            d["label"] = d["label"].replace("Hard disk ", "disk-")
        v.update(folder_path=[ns], namespace=ns, resource_pool=[], cluster="VDC Red Hat — Site 1 (OVE)",
                 datacenter="vdc-rh", created_source="k8s", status_text="Running" if v["power"] == "on" else "Stopped",
                 host=v["host"].replace("esx-dx", "worker"), datastores=sorted({d["datastore"] for d in v["disks"]}),
                 tools="guestAgentConnected" if v["power"] == "on" else "", hw_version="pc-q35-rhel9.4.0",
                 name=v["name"].lower().replace("_", "-"), used_gb=None,
                 tags={"client": [client.lower()], "env": [env.lower()]}, custom={"Instance type": "u1.medium"})
    data.update(platform="openshift", vms=vms,
                vcenter={"host": "demo-openshift.nextstep.local", "version": "4.22.3", "build": "v1.35",
                         "name": "Red Hat OpenShift — démo"},
                datastores=[{"name": n, "type": "openshift-storage", "capacity_gb": 0, "free_gb": 0} for n in sorted(set(OS_STORAGE.values()))],
                custom_fields=["Instance type"], tag_categories=["client", "env"])
    return data


def _generate(seed=42):
    rnd = random.Random(seed)
    now = datetime.now(timezone.utc)
    vms, n = [], 0
    for client, env in CLIENTS:
        count = rnd.randint(3, 18)
        pool = f"RP-{client}"
        for i in range(count):
            n += 1
            role = rnd.choice(ROLES)
            cpu, ram = rnd.choice(SIZES)
            disks, ds_main = [], rnd.choice(DATASTORES[:4])["name"]
            disks.append({"label": "Hard disk 1", "size_gb": rnd.choice([40, 60, 80, 100]), "datastore": ds_main, "thin": True})
            for k in range(rnd.randint(0, 2)):
                disks.append({"label": f"Hard disk {k + 2}", "size_gb": rnd.choice([100, 200, 500, 1024]),
                              "datastore": rnd.choice(DATASTORES)["name"], "thin": rnd.random() > .5})
            disk_gb = sum(d["size_gb"] for d in disks)
            power = rnd.choices(["on", "off", "suspended"], [86, 12, 2])[0]
            created = now - timedelta(days=rnd.randint(5, 1400), hours=rnd.randint(0, 23))
            osn = rnd.choice(OS)
            name = f"{client.split('-')[0][:6]}-{env[:3].upper()}-{role.upper()}{i + 1:02d}"
            vms.append({
                "id": f"vm-{1000 + n}", "name": name, "uuid": f"4211{n:04d}-demo", "template": False,
                "power": power, "created": created.isoformat(), "os": osn,
                "created_source": rnd.choice(["vm", "vm", "event", "files"]),
                "annotation": f"{client} — {env} — {role}",
                "vcpu": cpu, "cores_per_socket": 1, "ram_gb": ram, "disks": disks,
                "disk_gb": disk_gb, "used_gb": round(disk_gb * rnd.uniform(.25, .9), 1),
                "cpu_usage_mhz": rnd.randint(50, cpu * 1800) if power == "on" else 0,
                "cpu_max_mhz": cpu * 2600,
                "mem_usage_mb": int(ram * 1024 * rnd.uniform(.2, .85)) if power == "on" else 0,
                "uptime_s": rnd.randint(3600, 9_000_000) if power == "on" else 0,
                "boot_time": None, "host": f"esx-dx-{rnd.randint(1, 12):02d}.nextstep.local",
                "cluster": rnd.choice(["CL-DX-PROD-01", "CL-DX-PROD-02"]) if env != "DR" else "CL-DX-DR",
                "datacenter": "DC-DX", "folder_path": ["Clients", client, env], "resource_pool": [pool],
                "vapp": None, "ip": f"10.{rnd.randint(10, 60)}.{rnd.randint(0, 254)}.{rnd.randint(2, 254)}" if power == "on" else None,
                "ips": [], "hostname": name.lower(),
                "tools": "guestToolsRunning" if power == "on" else "guestToolsNotRunning",
                "networks": [f"VLAN-{rnd.randint(100, 900)}-{client[:4]}"],
                "datastores": sorted({d["datastore"] for d in disks}),
                "snapshots": rnd.choice([0, 0, 0, 1, 2]), "hw_version": "vmx-19",
                "custom": {"Projet": client, "Contrat": f"CT-{rnd.randint(2021, 2026)}-{rnd.randint(100, 999)}"},
                "tags": {"Client": [client], "Environnement": [env]},
            })
        if rnd.random() > .7:
            vms.append({**vms[-1], "id": f"vm-t{n}", "name": f"TPL-{client[:6]}-{rnd.choice(OS)[:7]}",
                        "template": True, "power": "off"})
    return {
        "collected_at": now.isoformat(),
        "vcenter": {"host": "demo.nextstep.local", "version": "8.0.3", "build": "demo", "name": "VMware vCenter Server 8.0.3 (démo)"},
        "datastores": DATASTORES,
        "custom_fields": ["Contrat", "Projet"],
        "tag_categories": ["Client", "Environnement"],
        "vms": vms,
    }
