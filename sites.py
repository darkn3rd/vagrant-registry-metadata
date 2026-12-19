"""Which registry a data set comes from, and where its files live.

Each site has its own folder under the data directory, named after the
site's API host (and port, and path when it is not the usual HCP one). Each
scrape goes in a dated snapshot folder inside it:

    data/api.cloud.hashicorp.com/
        site.json                 which API this folder is for
        2026-12-18/
            snapshot.json         site, snapshot name, started_at, finished_at
            index.json  boxes/  registries/  errors.jsonl
        2026-12-19-test/
    data/localhost_8080/
        ...

A site is chosen, first match wins, by:
  1. --site NAME_OR_URL
  2. the VRM_SITE environment variable
  3. `default` in sites.toml
  4. the built-in "hashicorp" site
NAME is a [sites.NAME] entry in sites.toml; a URL is the site's HCP API base.
"""
import json
import os
import re
import sys
import tomllib
import urllib.parse
from datetime import datetime, timezone

HCP_PATH = "/vagrant/2022-09-30"
BUILTIN = {
    "hashicorp": {
        "api_url": "https://api.cloud.hashicorp.com" + HCP_PATH,
        "box_url": "https://vagrantcloud.com",
    },
}
DEFAULT_SITE = "hashicorp"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "sites.toml")
DEFAULT_DATA = os.path.join(HERE, "data")


class SiteError(Exception):
    pass


def load_config(path=None):
    """(sites, default_name) from sites.toml merged over the built-in sites."""
    sites = {k: dict(v) for k, v in BUILTIN.items()}
    default = DEFAULT_SITE
    path = path or DEFAULT_CONFIG
    if os.path.exists(path):
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
        for name, entry in (cfg.get("sites") or {}).items():
            if "api_url" not in entry:
                raise SiteError(f"{path}: [sites.{name}] needs api_url")
            sites[name] = dict(entry)
        default = cfg.get("default", default)
    return sites, default


def resolve(choice=None, config=None):
    """The chosen site as {name, api_url, box_url}."""
    sites, default = load_config(config)
    choice = choice or os.environ.get("VRM_SITE") or default
    if re.match(r"^https?://", choice):
        site = {"name": None, "api_url": choice}
        for name, s in sites.items():  # a URL of a named site gets its name and box_url
            if norm(s["api_url"]) == norm(choice):
                site = dict(s, name=name)
    elif choice in sites:
        site = dict(sites[choice], name=choice)
    else:
        raise SiteError(f"unknown site {choice!r}: not a URL, and not one of {', '.join(sorted(sites))}")
    site["api_url"] = norm(site["api_url"])
    if not site.get("box_url"):  # box files are usually served by the same host
        u = urllib.parse.urlsplit(site["api_url"])
        site["box_url"] = f"{u.scheme}://{u.netloc}"
    site["box_url"] = site["box_url"].rstrip("/")
    return site


def norm(url):
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme not in ("http", "https") or not u.netloc:
        raise SiteError(f"not an http(s) URL: {url!r}")
    path = u.path.rstrip("/")
    if not path:
        path = HCP_PATH  # a bare host means its HCP API
    return urllib.parse.urlunsplit((u.scheme, u.netloc.lower(), path, "", ""))


def slug(api_url):
    """Folder name for a site: host, _port when not the default, +path when unusual."""
    u = urllib.parse.urlsplit(norm(api_url))
    name = u.hostname
    if u.port and u.port != {"http": 80, "https": 443}[u.scheme]:
        name += f"_{u.port}"
    if u.path != HCP_PATH:
        name += "+" + re.sub(r"[^A-Za-z0-9._-]+", "_", u.path.strip("/"))
    return name


def site_dir(data_root, site):
    return os.path.join(data_root, slug(site["api_url"]))


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def claim(data_root, site):
    """Create or check the site's folder and its site.json; return the folder.

    Refuses a folder whose site.json names another API, so two sites can never
    write into one folder.
    """
    d = site_dir(data_root, site)
    path = os.path.join(d, "site.json")
    rec = {"api_url": site["api_url"], "box_url": site["box_url"], "name": site.get("name")}
    created = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        if norm(old.get("api_url", "")) != site["api_url"]:
            raise SiteError(f"{d} holds data from {old.get('api_url')}, not {site['api_url']}")
        if all(old.get(k) == v for k, v in rec.items()):
            return d
        created = old.get("created_at")
    os.makedirs(d, exist_ok=True)
    rec["created_at"] = created or now_iso()
    write_json(path, rec)
    return d


def read_site(d):
    """site.json of an existing site folder."""
    path = os.path.join(d, "site.json")
    if not os.path.exists(path):
        raise SiteError(f"no site.json in {d}: nothing has been scraped there")
    return read_json(path)


def list_sites(data_root):
    """[(folder name, site.json)] for every site folder under data_root."""
    out = []
    if os.path.isdir(data_root):
        for n in sorted(os.listdir(data_root)):
            p = os.path.join(data_root, n, "site.json")
            if os.path.exists(p):
                out.append((n, read_json(p)))
    return out


# ---------------------------------------------------------------- snapshots

SNAPSHOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def list_snapshots(site_root):
    """[(name, snapshot.json)] oldest first."""
    out = []
    if os.path.isdir(site_root):
        for n in os.listdir(site_root):
            p = os.path.join(site_root, n, "snapshot.json")
            if os.path.exists(p):
                try:
                    out.append((n, read_json(p)))
                except (OSError, json.JSONDecodeError):
                    continue
    return sorted(out, key=lambda x: (x[1].get("started_at") or "", x[0]))


def today():
    """Local date, the day the person running the scrape sees."""
    return datetime.now().strftime("%Y-%m-%d")


def open_snapshot(site_root, site, name=None, new=False, limited=False):
    """Pick the snapshot folder a scrape writes to; return (folder, snapshot.json, how).

    name   that snapshot, created if missing
    new    a new snapshot named after today's date (-2, -3... if taken)
    else   resume the newest unfinished full snapshot, or start a new one
    """
    if name:
        if not SNAPSHOT_NAME.match(name):
            raise SiteError(f"bad snapshot name {name!r}: letters, digits, '.', '_' and '-' only")
        how = "resuming" if os.path.exists(os.path.join(site_root, name, "snapshot.json")) else "starting"
    else:
        open_ones = [n for n, m in list_snapshots(site_root) if not m.get("finished_at") and not m.get("limited")]
        if open_ones and not new:
            name, how = open_ones[-1], "resuming unfinished"
        else:
            base = today() + ("-test" if limited else "")
            name, i = base, 1
            while os.path.exists(os.path.join(site_root, name)):
                i += 1
                name = f"{base}-{i}"
            how = "starting"
    d = os.path.join(site_root, name)
    path = os.path.join(d, "snapshot.json")
    if os.path.exists(path):
        meta = read_json(path)
        if meta.get("finished_at"):
            meta["finished_at"] = None  # adding to a finished snapshot reopens it
            meta["reopened_at"] = now_iso()
    else:
        os.makedirs(d, exist_ok=True)
        meta = {"snapshot": name, "date": name[:10] if re.match(r"\d{4}-\d\d-\d\d", name) else today(),
                "site": {k: site.get(k) for k in ("name", "api_url", "box_url")},
                "started_at": now_iso(), "finished_at": None, "limited": bool(limited)}
    meta["limited"] = bool(meta.get("limited")) or bool(limited)
    write_json(path, meta)
    return d, meta, how


def finish_snapshot(d, **extra):
    path = os.path.join(d, "snapshot.json")
    meta = read_json(path)
    meta["finished_at"] = now_iso()
    meta.update(extra)
    write_json(path, meta)
    return meta


def pick_snapshot(site_root, name=None):
    """For serving: the named snapshot, else the newest finished one, else the newest."""
    snaps = list_snapshots(site_root)
    if name:
        for n, m in snaps:
            if n == name:
                return os.path.join(site_root, n), m
        raise SiteError(f"no snapshot {name!r} in {site_root}; have: {', '.join(n for n, _ in snaps) or 'none'}")
    if not snaps:
        raise SiteError(f"no snapshots in {site_root}; run scrape.py for that site first, or see --list-sites")
    done = [s for s in snaps if s[1].get("finished_at")]
    n, m = (done or snaps)[-1]
    return os.path.join(site_root, n), m


def fail(e):
    print(f"error: {e}", file=sys.stderr)
    sys.exit(2)


RESERVED = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(10)}


def fname(name):
    """A file name Windows can store: '%' and trailing dots/spaces are %-encoded,
    and a reserved device name gets its first letter encoded."""
    s = name.replace("%", "%25")
    tail = len(s) - len(s.rstrip(". "))
    if tail:
        s = s[: len(s) - tail] + "".join("%2E" if c == "." else "%20" for c in s[len(s) - tail:])
    if s.split(".")[0].lower() in RESERVED:
        s = "%" + format(ord(s[0]), "02X") + s[1:]
    return s
