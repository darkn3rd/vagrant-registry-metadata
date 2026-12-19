#!/usr/bin/env python3
"""Read-only mock of the Vagrant registry APIs, served from scrape.py's data.

Surfaces (same paths as upstream):
  /vagrant/2022-09-30/...          HCP Vagrant Box Registry API
  /api/v1/..., /api/v2/...         Vagrant Cloud API (box, version, provider, user, search)
  /api/v2/vagrant/{r}/{b}, /{r}/{b}  box metadata used by `vagrant box add`
  /{r}/boxes/{b}/versions/{v}/providers/{p}/{arch}/vagrant.box
                                   404 by default: box files are not mirrored
                                   (--downloads upstream redirects to the real file)

It serves one snapshot of one site: data/<site>/<snapshot>/. The site is
chosen with --site (a name from sites.toml, an API URL, or the folder name),
else VRM_SITE, else the sites.toml default (hashicorp). The snapshot is
--snapshot NAME, else the newest finished one, else the newest.
--list-sites shows what has been scraped.

Every response allows any origin (CORS), so a browser app on another port can call it.
Writes (POST/PUT/DELETE) answer 405.
"""
import argparse
import base64
import json
import os
import re
import sys
import threading
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sites
from sites import fname

HCP = "/vagrant/2022-09-30"
BOX_PATH = "/{r}/boxes/{b}/versions/{v}/providers/{p}/{a}/vagrant.box"


class NotFound(Exception):
    pass


class LRU:
    def __init__(self, size):
        self.size, self.d, self.lock = size, OrderedDict(), threading.Lock()

    def get(self, key, load):
        with self.lock:
            if key in self.d:
                self.d.move_to_end(key)
                return self.d[key]
        val = load()
        with self.lock:
            self.d[key] = val
            if len(self.d) > self.size:
                self.d.popitem(last=False)
        return val


class Store:
    def __init__(self, data, snapshot):
        self.data = data
        self.snapshot = snapshot
        self.site = snapshot["site"]
        with open(os.path.join(data, "index.json"), encoding="utf-8") as f:
            idx = json.load(f)
        self.fetched_at = idx.get("fetched_at")
        self.index = idx["boxes"]
        self.by_key = {(e["registry_name"].lower(), e["box_name"].lower()): e for e in self.index}
        self.reg_names = {}  # lower -> canonical name
        for e in self.index:
            self.reg_names.setdefault(e["registry_name"].lower(), e["registry_name"])
        rdir = os.path.join(data, "registries")
        if os.path.isdir(rdir):
            for fn in os.listdir(rdir):
                if fn.endswith(".json"):
                    n = urllib.parse.unquote(fn[:-5])
                    self.reg_names.setdefault(n.lower(), n)
        self.box_cache = LRU(4096)
        self.reg_cache = LRU(1024)
        self.dir_cache = LRU(4096)

    # -- lookups (case-insensitive like upstream)

    def registry_name(self, r):
        n = self.reg_names.get(r.lower())
        if not n:
            raise NotFound("registry not found")
        return n

    def registry(self, r):
        n = self.registry_name(r)

        def load():
            p = os.path.join(self.data, "registries", fname(n) + ".json")
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            # not crawled yet: build what search knows
            boxes = [e for e in self.index if e["registry_name"] == n]
            reg = {"name": n, "location": None, "activated": True, "created_at": None, "updated_at": None,
                   "description": "", "description_html": "",
                   "gravatar_url": boxes[0].get("avatar") if boxes else None, "boxes": []}
            return {"registry": reg, "boxes": [index_to_hcp_box(e) for e in boxes], "_synthesized": True}

        return self.reg_cache.get(n, load)

    def box_files(self, reg):
        def load():
            d = os.path.join(self.data, "boxes", fname(reg))
            try:
                return {urllib.parse.unquote(f[:-5]).lower(): f for f in os.listdir(d) if f.endswith(".json")}
            except OSError:
                return {}

        return self.dir_cache.get(reg, load)

    def box(self, r, b):
        """The expanded HCP box object, or a version-less one built from search."""
        reg = self.registry_name(r)
        key = (reg, b.lower())

        def load():
            f = self.box_files(reg).get(b.lower())
            if f:
                with open(os.path.join(self.data, "boxes", fname(reg), f), encoding="utf-8") as fh:
                    return json.load(fh)["box"]
            e = self.by_key.get((reg.lower(), b.lower()))
            if e:
                return index_to_hcp_box(e)
            for rb in self.registry(reg)["boxes"]:
                if rb["name"].lower() == b.lower():
                    return dict(rb, versions=[])
            return None

        box = self.box_cache.get(key, load)
        if box is None:
            raise NotFound("box not found")
        return reg, box


def index_to_hcp_box(e):
    return {"name": e["box_name"], "description": e.get("description", ""),
            "short_description": e.get("short_description", ""), "is_private": False,
            "created_at": e.get("created_at"), "updated_at": e.get("updated_at"),
            "summary": {"versions_count": None, "provider_names": e.get("provider_names", []),
                        "latest_released_at": e.get("version_updated_at")},
            "downloads": e.get("downloads", "0"), "state": "AVAILABLE",
            "description_html": e.get("description", ""), "versions": []}


def find(items, key, name, what):
    for it in items:
        if str(it.get(key, "")).lower() == name.lower():
            return it
    raise NotFound(f"{what} not found")


# ---------------------------------------------------------------- Vagrant Cloud shapes

STATUS = {"ACTIVE": "active", "UNRELEASED": "unreleased", "REVOKED": "revoked"}


class Views:
    def __init__(self, store, base, downloads):
        self.s, self.base, self.downloads = store, base, downloads

    def dl_url(self, reg, box, ver, prov, arch):
        q = urllib.parse.quote
        return (f"{self.base}/{q(reg)}/boxes/{q(box)}/versions/{q(ver)}"
                f"/providers/{q(prov)}/{q(arch)}/vagrant.box")

    def vc_provider(self, reg, box, ver, p, a):
        bd = a.get("box_data") or {}
        external = bd.get("download_url")
        return {"name": p["name"], "hosted": not external, "hosted_token": "",
                "original_url": external or "", "created_at": a.get("created_at"),
                "updated_at": a.get("updated_at"),
                "download_url": self.dl_url(reg, box["name"], ver["name"], p["name"], a["architecture_type"]),
                "checksum": bd.get("checksum"), "checksum_type": (bd.get("checksum_type") or "").lower() or None,
                "architecture": a["architecture_type"], "default_architecture": bool(a.get("default"))}

    def vc_version(self, reg, box, v, v1=False):
        q = urllib.parse.quote
        provs = []
        for p in v.get("providers") or []:
            archs = p.get("architectures") or []
            if v1 and archs:
                archs = [next((a for a in archs if a.get("default")), archs[0])]
            for a in archs:
                pv = self.vc_provider(reg, box, v, p, a)
                if v1:
                    pv.pop("architecture"), pv.pop("default_architecture")
                provs.append(pv)
        vurl = f"{self.base}/api/v1/box/{q(reg)}/{q(box['name'])}/version/{q(v['name'])}"
        return {"version": v["name"], "status": STATUS.get(v.get("state"), (v.get("state") or "").lower()),
                "description_html": v.get("description_html", ""), "description_markdown": v.get("description", ""),
                "created_at": v.get("created_at"), "updated_at": v.get("updated_at"), "number": v["name"],
                "release_url": vurl + "/release", "revoke_url": vurl + "/revoke", "providers": provs}

    def vc_box(self, reg, box, v1=False, with_versions=True):
        versions = [self.vc_version(reg, box, v, v1) for v in box.get("versions") or []]
        current = next((v for v in versions if v["status"] == "active"), None)
        out = {"tag": f"{reg}/{box['name']}", "username": reg, "name": box["name"],
               "private": bool(box.get("is_private")), "downloads": box.get("downloads", "0"),
               "created_at": box.get("created_at"), "updated_at": box.get("updated_at"),
               "short_description": box.get("short_description", ""),
               "description_markdown": box.get("description", ""),
               "description_html": box.get("description_html", ""), "current_version": current}
        if with_versions:
            out["versions"] = versions
        return out

    def metadata(self, reg, box):
        """The document `vagrant box add` reads: released versions only."""
        versions = []
        for v in box.get("versions") or []:
            if v.get("state") != "ACTIVE":
                continue
            vv = self.vc_version(reg, box, v)
            versions.append({"version": vv["version"], "status": vv["status"],
                             "description_html": vv["description_html"],
                             "description_markdown": vv["description_markdown"],
                             "providers": [{"name": p["name"], "architecture": p["architecture"],
                                            "default_architecture": p["default_architecture"],
                                            "checksum": p["checksum"], "checksum_type": p["checksum_type"],
                                            "url": p["download_url"]} for p in vv["providers"]]})
        return {"name": f"{reg}/{box['name']}", "description": box.get("description", ""),
                "short_description": box.get("short_description", ""), "versions": versions}


# ---------------------------------------------------------------- search

def search(store, q="", providers=(), archs=(), order_by="downloads", desc=True):
    q = q.lower().strip()
    providers = {p.lower() for p in providers if p}
    archs = {a.lower() for a in archs if a}
    out = []
    for e in store.index:
        if q and q not in e["registry_name"].lower() and q not in e["box_name"].lower() \
                and q not in (e.get("short_description") or "").lower() \
                and q not in f'{e["registry_name"]}/{e["box_name"]}'.lower():
            continue
        if providers and not providers & {p.lower() for p in e.get("provider_names") or []}:
            continue
        if archs and not archs & {a.lower() for a in e.get("architecture_types") or []}:
            continue
        out.append(e)
    field = {"created": "created_at", "updated": "updated_at"}.get(order_by, order_by)
    if field == "downloads":
        keyf = lambda e: int(e.get("downloads") or 0)  # noqa: E731
    else:
        keyf = lambda e: e.get(field) or ""  # noqa: E731
    out.sort(key=keyf, reverse=desc)
    return out


def tok(n):
    return base64.urlsafe_b64encode(str(n).encode()).decode() if n is not None else ""


def untok(t):
    try:
        return int(base64.urlsafe_b64decode(t.encode()).decode())
    except Exception:
        return 0


def paginate(items, qs, default_size=10):
    size = max(1, min(1000, int(first(qs, "pagination.page_size", default_size) or default_size)))
    start = untok(first(qs, "pagination.next_page_token", "")) if first(qs, "pagination.next_page_token") else \
        untok(first(qs, "pagination.previous_page_token", "")) if first(qs, "pagination.previous_page_token") else 0
    page = items[start:start + size]
    nxt = start + size if start + size < len(items) else None
    prv = max(0, start - size) if start > 0 else None
    return page, {"next_page_token": tok(nxt), "previous_page_token": tok(prv)}


def first(qs, k, default=None):
    v = qs.get(k)
    return v[0] if v else default


def multi(qs, k):
    out = []
    for v in qs.get(k, []):
        out.extend(x.strip() for x in v.split(","))
    return [x for x in out if x]


# ---------------------------------------------------------------- HTTP

SEG = r"([^/]+)"


class Handler(BaseHTTPRequestHandler):
    server_version = "vagrant-registry-mock/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if not self.server.quiet:
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    # -- responses

    def send(self, status, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith(("application/json", "text/")) else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def hcp_error(self, status, code, msg):
        self.send(status, {"code": code, "message": msg, "details": []})

    def vc_error(self, status, msg):
        self.send(status, {"errors": [msg], "success": False})

    # -- verbs

    def do_OPTIONS(self):
        self.send(204, b"")

    def do_HEAD(self):
        self.do_GET()

    def read_only(self):
        if self.path.startswith(HCP):
            self.hcp_error(405, 12, "this mock is read-only")
        else:
            self.vc_error(405, "this mock is read-only")

    do_POST = do_PUT = do_DELETE = do_PATCH = read_only

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(u.path).rstrip("/") or "/"
        qs = urllib.parse.parse_qs(u.query)
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost"
        proto = self.headers.get("X-Forwarded-Proto") or "http"
        self.views = Views(self.server.store, self.server.base_url or f"{proto}://{host}", self.server.downloads)
        try:
            for rx, fn in ROUTES:
                m = rx.fullmatch(path)
                if m:
                    return fn(self, qs, *m.groups())
            self.send(404, {"errors": ["not found"], "path": path})
        except NotFound as e:
            if path.startswith(HCP):
                self.hcp_error(404, 5, str(e))
            else:
                self.vc_error(404, f"Resource not found: {e}")

    # -- root

    def r_root(self, qs):
        s = self.server.store
        self.send(200, {"mock": "vagrant registry metadata", "site": s.site, "snapshot": s.snapshot, "fetched_at": s.fetched_at,
                        "boxes": len(s.index), "registries": len(s.reg_names),
                        "downloads": self.server.downloads,
                        "surfaces": [HCP + "/search", HCP + "/registry/{r}/box/{b}?expanded=true",
                                     "/api/v2/search?q=", "/api/v2/box/{r}/{b}", "/api/v1/user/{r}",
                                     "/api/v2/vagrant/{r}/{b}", "/{r}/{b}"]})

    # -- HCP

    def h_search(self, qs):
        order = (first(qs, "sort.order_by") or "downloads desc").split()
        if len(order) > 1:
            desc = order[1].lower() == "desc"
        else:
            desc = order[0] == "downloads"  # upstream: downloads high-first, dates oldest-first
        if order[0] not in ("downloads", "created_at", "updated_at", "created", "updated"):
            return self.hcp_error(400, 3, f"field '{order[0]}' is invalid. valid fields are: "
                                          "created_at, updated_at, updated, created, downloads")
        res = search(self.server.store, first(qs, "q", ""), multi(qs, "providers"), multi(qs, "architectures"),
                     order[0], desc)
        page, pag = paginate(res, qs)
        self.send(200, {"boxes": page, "pagination": pag})

    def h_registries(self, qs):
        names = sorted(self.server.store.reg_names.values(), key=str.lower)
        page, pag = paginate(names, qs)
        self.send(200, {"registries": [self.server.store.registry(n)["registry"] for n in page], "pagination": pag})

    def h_registry(self, qs, r):
        d = self.server.store.registry(r)
        reg = dict(d["registry"])
        if first(qs, "expanded") == "true":
            reg["boxes"] = d["boxes"]
        self.send(200, {"registry": reg})

    def h_boxes(self, qs, r):
        page, pag = paginate(self.server.store.registry(r)["boxes"], qs)
        self.send(200, {"boxes": page, "pagination": pag})

    def h_box(self, qs, r, b):
        _, box = self.server.store.box(r, b)
        if first(qs, "expanded") != "true":
            box = dict(box, versions=[])
        self.send(200, {"box": box})

    def h_versions(self, qs, r, b):
        _, box = self.server.store.box(r, b)
        vs = [dict(v, providers=[]) for v in box.get("versions") or []]
        page, pag = paginate(vs, qs)
        self.send(200, {"versions": page, "pagination": pag})

    def h_version(self, qs, r, b, v):
        _, box = self.server.store.box(r, b)
        ver = find(box.get("versions") or [], "name", v, "version")
        self.send(200, {"version": ver if first(qs, "expanded") == "true" else dict(ver, providers=[])})

    def h_providers(self, qs, r, b, v):
        _, box = self.server.store.box(r, b)
        ver = find(box.get("versions") or [], "name", v, "version")
        self.send(200, {"providers": [dict(p, architectures=[]) for p in ver.get("providers") or []]})

    def _prov(self, r, b, v, p):
        reg, box = self.server.store.box(r, b)
        ver = find(box.get("versions") or [], "name", v, "version")
        return reg, box, ver, find(ver.get("providers") or [], "name", p, "provider")

    def h_provider(self, qs, r, b, v, p):
        prov = self._prov(r, b, v, p)[3]
        self.send(200, {"provider": prov if first(qs, "expanded") == "true" else dict(prov, architectures=[])})

    def h_archs(self, qs, r, b, v, p):
        self.send(200, {"architectures": self._prov(r, b, v, p)[3].get("architectures") or []})

    def h_arch(self, qs, r, b, v, p, a):
        prov = self._prov(r, b, v, p)[3]
        self.send(200, {"architecture": find(prov.get("architectures") or [], "architecture_type", a, "architecture")})

    def h_download(self, qs, r, b, v, p, a):
        reg, box, ver, prov = self._prov(r, b, v, p)
        arch = find(prov.get("architectures") or [], "architecture_type", a, "architecture")
        bd = arch.get("box_data") or {}
        self.send(200, {"url": self.views.dl_url(reg, box["name"], ver["name"], prov["name"], arch["architecture_type"]),
                        "checksum": bd.get("checksum"), "checksum_type": bd.get("checksum_type")})

    # -- Vagrant Cloud

    def v_search(self, qs, apiver):
        sort = first(qs, "sort", "downloads")
        desc = (first(qs, "order", "desc") or "desc").lower() != "asc"
        res = search(self.server.store, first(qs, "q", ""), multi(qs, "provider"), multi(qs, "architecture"),
                     sort if sort in ("downloads", "created", "updated") else "downloads", desc)
        limit = max(1, min(100, int(first(qs, "limit", 10) or 10)))
        page = max(1, int(first(qs, "page", 1) or 1))
        out = []
        for e in res[(page - 1) * limit: page * limit]:
            reg, box = self.server.store.box(e["registry_name"], e["box_name"])
            vb = self.views.vc_box(reg, box, v1=apiver == "1", with_versions=False)
            cur = vb["current_version"]
            if cur:
                vb["current_version"] = {"version": cur["version"],
                                         "providers": [{"name": p["name"], "architecture": p.get("architecture")}
                                                       for p in cur["providers"]]}
            elif e.get("current_version_name"):
                vb["current_version"] = {"version": e["current_version_name"],
                                         "providers": [{"name": n, "architecture": "unknown"}
                                                       for n in e.get("provider_names") or []]}
            out.append(vb)
        self.send(200, {"boxes": out})

    def v_user(self, qs, apiver, r):
        d = self.server.store.registry(r)
        reg = d["registry"]
        boxes = []
        for b in d["boxes"]:
            try:
                rn, box = self.server.store.box(reg["name"], b["name"])
            except NotFound:
                continue
            boxes.append(self.views.vc_box(rn, box, v1=apiver == "1", with_versions=False))
        self.send(200, {"username": reg["name"], "avatar_url": reg.get("gravatar_url"),
                        "profile_html": reg.get("description_html", ""),
                        "profile_markdown": reg.get("description", ""), "boxes": boxes})

    def v_box(self, qs, apiver, r, b):
        reg, box = self.server.store.box(r, b)
        self.send(200, self.views.vc_box(reg, box, v1=apiver == "1"))

    def v_version(self, qs, apiver, r, b, v):
        reg, box = self.server.store.box(r, b)
        ver = find(box.get("versions") or [], "name", v, "version")
        self.send(200, self.views.vc_version(reg, box, ver, v1=apiver == "1"))

    def v_provider(self, qs, apiver, r, b, v, p, a=None):
        reg, box = self.server.store.box(r, b)
        ver = find(box.get("versions") or [], "name", v, "version")
        prov = find(ver.get("providers") or [], "name", p, "provider")
        archs = prov.get("architectures") or []
        if a:
            arch = find(archs, "architecture_type", a, "architecture")
        else:
            if not archs:
                raise NotFound("provider not found")
            arch = next((x for x in archs if x.get("default")), archs[0])
        out = self.views.vc_provider(reg, box, ver, prov, arch)
        if apiver == "1":
            out.pop("architecture"), out.pop("default_architecture")
        self.send(200, out)

    def v_metadata(self, qs, r, b):
        reg, box = self.server.store.box(r, b)
        self.send(200, self.views.metadata(reg, box))

    def v_boxfile(self, qs, r, b, v, p, a):
        reg, box = self.server.store.box(r, b)
        ver = find(box.get("versions") or [], "name", v, "version")
        prov = find(ver.get("providers") or [], "name", p, "provider")
        arch = find(prov.get("architectures") or [], "architecture_type", a, "architecture")
        if self.server.downloads != "upstream":
            return self.vc_error(404, "box files are not mirrored by this mock (start it with --downloads upstream "
                                      "to redirect to the real file)")
        q = urllib.parse.quote
        url = (arch.get("box_data") or {}).get("download_url") or self.server.store.site["box_url"] + BOX_PATH.format(
            r=q(reg), b=q(box["name"]), v=q(ver["name"]), p=q(prov["name"]), a=q(arch["architecture_type"]))
        self.send(302, b"", headers={"Location": url})


def R(pattern):
    return re.compile(pattern.replace("{}", SEG))


B = HCP + "/registry/{}/box/{}"
V = B + "/version/{}"
P = V + "/provider/{}"
VC = r"/api/v([12])/box/{}/{}"
ROUTES = [
    (R(r"/"), Handler.r_root),
    (R(HCP + "/search"), Handler.h_search),
    (R(HCP + "/registries"), Handler.h_registries),
    (R(HCP + "/registry/{}"), Handler.h_registry),
    (R(HCP + "/registry/{}/boxes"), Handler.h_boxes),
    (R(B), Handler.h_box),
    (R(B + "/versions"), Handler.h_versions),
    (R(V), Handler.h_version),
    (R(V + "/providers"), Handler.h_providers),
    (R(P), Handler.h_provider),
    (R(P + "/architectures"), Handler.h_archs),
    (R(P + "/architecture/{}"), Handler.h_arch),
    (R(P + "/architecture/{}/download"), Handler.h_download),
    (R(r"/api/v([12])/search"), Handler.v_search),
    (R(r"/api/v([12])/user/{}"), Handler.v_user),
    (R(VC), Handler.v_box),
    (R(VC + "/version/{}"), Handler.v_version),
    (R(VC + "/version/{}/provider/{}"), Handler.v_provider),
    (R(VC + "/version/{}/provider/{}/{}"), Handler.v_provider),
    (R(r"/api/v2/vagrant/{}/{}"), Handler.v_metadata),
    (R(r"/{}/boxes/{}/versions/{}/providers/{}/{}/vagrant\.box"), Handler.v_boxfile),
    (R(r"/{}/{}"), Handler.v_metadata),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--site", help="site to serve: a name from sites.toml, its API URL, or its folder "
                                   "under the data root (default: VRM_SITE, else the sites.toml default)")
    ap.add_argument("--sites", metavar="FILE", help="site list (default: sites.toml next to this script)")
    ap.add_argument("--data", default=sites.DEFAULT_DATA, help="data root (default: ./data)")
    ap.add_argument("--snapshot", metavar="NAME", help="snapshot to serve (default: newest finished, else newest)")
    ap.add_argument("--list-sites", action="store_true", help="list the scraped sites and snapshots, and exit")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--base-url", help="URL clients use to reach this server (default: from the Host header)")
    ap.add_argument("--downloads", choices=["off", "upstream"], default="off",
                    help="box file URLs: 404 (off, default) or redirect to the real file (upstream)")
    ap.add_argument("--quiet", action="store_true", help="no request log")
    a = ap.parse_args()

    if a.list_sites:
        found = sites.list_sites(a.data)
        for folder, rec in found:
            print(f"{folder}  ({rec.get('name') or 'no name'}: {rec.get('api_url')})")
            for n, m in sites.list_snapshots(os.path.join(a.data, folder)):
                state = f"finished {m['finished_at']}" if m.get("finished_at") else "unfinished"
                print(f"    {n:24} started {m.get('started_at')}  {state}{'  (limited test)' if m.get('limited') else ''}")
        if not found:
            print(f"no scraped sites under {a.data}")
        return 0
    try:
        if a.site and os.path.exists(os.path.join(a.data, a.site, "site.json")):
            root = os.path.join(a.data, a.site)  # a folder name
        else:
            root = sites.site_dir(a.data, sites.resolve(a.site, a.sites))
        data, snap = sites.pick_snapshot(root, a.snapshot)
        if not os.path.exists(os.path.join(data, "index.json")):
            raise sites.SiteError(f"snapshot {data} has no index.json yet")
        store = Store(data, snap)
    except (sites.SiteError, OSError, ValueError) as e:
        sites.fail(e)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.store, srv.downloads, srv.quiet = store, a.downloads, a.quiet
    srv.base_url = a.base_url.rstrip("/") if a.base_url else None
    print(f"site: {store.site.get('name') or '-'} {store.site['api_url']}", flush=True)
    print(f"snapshot: {snap['snapshot']} ({'finished' if snap.get('finished_at') else 'unfinished'}) {data}",
          flush=True)
    print(f"serving {len(store.index)} boxes / {len(store.reg_names)} registries "
          f"on http://{a.host}:{a.port} (downloads: {a.downloads})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
