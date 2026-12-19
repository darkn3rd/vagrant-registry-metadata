#!/usr/bin/env python3
"""Mirror the public metadata of a Vagrant registry.

Only JSON metadata is fetched, from the site's HCP Vagrant API. Box files are
never requested. The site is the HashiCorp registry unless --site (or
VRM_SITE, or sites.toml) names another. Its data goes in a dated snapshot
folder, data/<api host>/<date>/, with a snapshot.json saying where and when
it came from. Without --snapshot or --new, an unfinished snapshot of the
site is resumed; otherwise a new one is started.

Phases (run in this order by `all`):
  index       search the registry three ways, write data/index.json
  boxes       GET /registry/{r}/box/{b}?expanded=true for every known box
  registries  GET /registry/{r} and /registry/{r}/boxes for every registry
              (finds boxes that search leaves out, e.g. with no release)

Every phase is resumable: files that exist are skipped unless --refresh,
and a registry whose box listing was cut short is fetched again.
When the network or the API goes away, all workers pause until it answers
again instead of failing item after item. Requests that still fail are
logged to data/errors.jsonl and never stop the run.
"""
import argparse
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone

import sites
from sites import fname

API = sites.BUILTIN["hashicorp"]["api_url"]  # set from --site in main()
UA = "vagrant-registry-metadata-mirror/1.0 (metadata only)"


class Limiter:
    """Token bucket, slowed further when the server says the budget is low."""

    def __init__(self, rate):
        self.rate = rate
        self.lock = threading.Lock()
        self.next_at = time.monotonic()
        self.pause_until = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next_at, self.pause_until)
            self.next_at = start + 1.0 / self.rate
        delay = start - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def observe(self, remain_header):
        if not remain_header:
            return
        try:
            left, total = (int(x) for x in remain_header.split("/"))
        except ValueError:
            return
        if left < max(10, total // 10):
            with self.lock:
                self.pause_until = max(self.pause_until, time.monotonic() + 20)

    def back_off(self, seconds):
        with self.lock:
            self.pause_until = max(self.pause_until, time.monotonic() + seconds)


class Network:
    """Pauses every worker while the API is unreachable.

    After `threshold` network failures in a row (from any worker), requests
    stop and one thread probes the API, waiting longer each time, until it
    answers. Attempts made during an outage do not count against an item's
    retries, so a long outage costs time, not data.
    """

    def __init__(self, probe, threshold=5, first_wait=15, max_wait=300):
        self.probe, self.threshold = probe, threshold
        self.first_wait, self.max_wait = first_wait, max_wait
        self.up = threading.Event()
        self.up.set()
        self.lock = threading.Lock()
        self.fails = 0
        self.outages = 0

    def wait(self):
        self.up.wait()

    def ok(self):
        with self.lock:
            self.fails = 0

    def failed(self, why):
        """Record a failure; True if the network is now considered down."""
        with self.lock:
            self.fails += 1
            if self.fails >= self.threshold and self.up.is_set():
                self.up.clear()
                self.outages += 1
                threading.Thread(target=self._recover, args=(why,), daemon=True).start()
            return not self.up.is_set()

    def _recover(self, why):
        t0 = time.monotonic()
        print(f"  network: API unreachable ({why}); pausing until it answers", flush=True)
        delay = self.first_wait
        while True:
            time.sleep(delay)
            if self.probe():
                break
            print(f"  network: still unreachable after {(time.monotonic() - t0) / 60:.1f} min", flush=True)
            delay = min(self.max_wait, delay * 2)
        with self.lock:
            self.fails = 0
            self.up.set()
        print(f"  network: back after {(time.monotonic() - t0) / 60:.1f} min; resuming", flush=True)


def probe_api():
    """True if the API answers at all (any status below 500)."""
    req = urllib.request.Request(API + "/search?pagination.page_size=1", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30):
            return True
    except urllib.error.HTTPError as e:
        return e.code < 500
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        return False


class Client:
    def __init__(self, data_dir, rate, retries=6, network=None):
        self.limiter = Limiter(rate)
        self.net = network or Network(probe_api)
        self.retries = retries
        self.err_path = os.path.join(data_dir, "errors.jsonl")
        self.err_lock = threading.Lock()
        self.count = 0
        self.count_lock = threading.Lock()

    def log_error(self, url, status, message):
        rec = {"time": now_iso(), "url": url, "status": status, "error": message}
        with self.err_lock, open(self.err_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")

    def get(self, path, params=None):
        """Return (status, json_or_None). Never raises for HTTP/network errors."""
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        last = None
        attempt = 0
        while attempt < self.retries:
            self.net.wait()
            self.limiter.wait()
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    self.limiter.observe(r.headers.get("X-Hcp-Vagrant-Limit-Global-Remain"))
                    body = r.read()
                doc = json.loads(body.decode("utf-8"))
                self.net.ok()
                with self.count_lock:
                    self.count += 1
                return 200, doc
            except urllib.error.HTTPError as e:
                self.limiter.observe(e.headers.get("X-Hcp-Vagrant-Limit-Global-Remain") if e.headers else None)
                last = (e.code, e.reason)
                if e.code in (400, 401, 403, 404):
                    self.net.ok()
                    self.log_error(url, e.code, str(e.reason))
                    return e.code, None
                wait = retry_after(e) or min(300, 5 * 2 ** attempt)
                if e.code == 429:
                    self.net.ok()
                    self.limiter.back_off(wait)
                elif self.net.failed(f"HTTP {e.code}"):
                    continue
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, OSError) as e:
                last = (None, repr(e))
                wait = min(120, 3 * 2 ** attempt)
                if self.net.failed(type(e).__name__):
                    continue
            attempt += 1
            time.sleep(wait + random.random())
        self.log_error(url, last[0], f"gave up after {self.retries} tries: {last[1]}")
        return last[0] or 0, None


def retry_after(e):
    try:
        return float(e.headers.get("Retry-After"))
    except (TypeError, ValueError, AttributeError):
        return None


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def box_path(data, reg, box):
    return os.path.join(data, "boxes", fname(reg), fname(box) + ".json")


def reg_path(data, reg):
    return os.path.join(data, "registries", fname(reg) + ".json")


# ---------------------------------------------------------------- index

SORTS = ["created_at", "created_at desc", "downloads desc", "updated_at desc"]


def phase_index(client, data, page_size):
    path = os.path.join(data, "index.json")
    entries = {}
    if os.path.exists(path):
        for e in read_json(path)["boxes"]:
            entries[(e["registry_name"], e["box_name"])] = e
    prev = read_json(path) if os.path.exists(path) else None
    before = len(entries)
    complete, fetched = True, 0
    for sort in SORTS:
        token, pages, seen = "", 0, 0
        while True:
            params = {"pagination.page_size": page_size, "sort.order_by": sort}
            if token:
                params["pagination.next_page_token"] = token
            status, d = client.get("/search", params)
            if d is None:
                print(f"  [{sort}] page {pages + 1} failed ({status}); moving on", flush=True)
                complete = False
                break
            boxes = d.get("boxes") or []
            for b in boxes:
                entries[(b["registry_name"], b["box_name"])] = b
            pages += 1
            fetched += 1
            seen += len(boxes)
            token = (d.get("pagination") or {}).get("next_page_token") or ""
            print(f"  [{sort}] page {pages}: +{len(boxes)} (total known {len(entries)})", flush=True)
            if not token or not boxes:
                break
        print(f"  [{sort}] {seen} results", flush=True)
    if not fetched:
        print("index: no search page could be fetched; index.json left unchanged", flush=True)
        return
    if complete:
        fetched_at = now_iso()
    else:
        fetched_at = (prev or {}).get("fetched_at")
        print("index: WARNING some searches stopped early; new boxes were merged in, but "
              "fetched_at keeps its last complete value and complete=false", flush=True)
    write_index(data, entries, fetched_at, complete)
    print(f"index: {len(entries)} boxes ({len(entries) - before} new)", flush=True)
    check_case_collisions(entries)


def write_index(data, entries, fetched_at, complete):
    boxes = sorted(entries.values(), key=lambda e: (e["registry_name"].lower(), e["box_name"].lower()))
    write_json(os.path.join(data, "index.json"),
               {"fetched_at": fetched_at, "complete": complete, "source": API, "boxes": boxes})


def check_case_collisions(entries):
    seen = {}
    for reg, box in entries:
        k = (reg.lower(), box.lower())
        if k in seen and seen[k] != (reg, box):
            print(f"  WARNING: names differ only by case: {seen[k]} vs {(reg, box)}", flush=True)
        seen[k] = (reg, box)


def known_boxes(data):
    """All (registry, box) pairs from the index and from registry listings."""
    pairs = set()
    path = os.path.join(data, "index.json")
    if os.path.exists(path):
        for e in read_json(path)["boxes"]:
            pairs.add((e["registry_name"], e["box_name"]))
    rdir = os.path.join(data, "registries")
    if os.path.isdir(rdir):
        for fn in os.listdir(rdir):
            if fn.endswith(".json"):
                try:
                    r = read_json(os.path.join(rdir, fn))
                except (OSError, json.JSONDecodeError):
                    continue
                for b in r.get("boxes") or []:
                    pairs.add((r["registry"]["name"], b["name"]))
    return sorted(pairs, key=lambda p: (p[0].lower(), p[1].lower()))


# ---------------------------------------------------------------- per-item phases

def run_items(label, items, fn, workers):
    total = len(items)
    if not total:
        print(f"{label}: nothing to do", flush=True)
        return
    print(f"{label}: {total} to fetch", flush=True)
    done = ok = 0
    t0 = time.monotonic()
    ex = ThreadPoolExecutor(workers)
    pending = {ex.submit(fn, it) for it in items}
    while pending:
        # poll with a timeout so Ctrl+C is handled, also on Windows
        finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
        for f in finished:
            done += 1
            try:
                ok += 1 if f.result() else 0
            except Exception as e:  # a bug in one item must not stop the run
                print(f"  unexpected error: {e!r}", flush=True)
            if done % 100 == 0 or done == total:
                rate = done / max(1e-9, time.monotonic() - t0)
                eta = (total - done) / rate if rate else 0
                print(f"  {label}: {done}/{total} ok={ok} {rate * 60:.0f}/min eta {eta / 60:.0f} min", flush=True)
    ex.shutdown()


def phase_boxes(client, data, workers, refresh):
    pairs = known_boxes(data)
    todo = [p for p in pairs if refresh or not os.path.exists(box_path(data, *p))]
    print(f"boxes: {len(pairs)} known, {len(pairs) - len(todo)} already saved", flush=True)

    def fetch(p):
        reg, box = p
        status, d = client.get(f"/registry/{q(reg)}/box/{q(box)}", {"expanded": "true"})
        if d is None:
            return False
        d["_fetched_at"] = now_iso()
        write_json(box_path(data, reg, box), d)
        return True

    run_items("boxes", todo, fetch, workers)


def phase_registries(client, data, workers, refresh):
    regs = sorted({r for r, _ in known_boxes(data)}, key=str.lower)
    todo, partial = [], 0
    for r in regs:
        p = reg_path(data, r)
        if refresh or not os.path.exists(p):
            todo.append(r)
        elif is_incomplete(p):
            todo.append(r)
            partial += 1
    print(f"registries: {len(regs)} known, {len(regs) - len(todo)} already saved, "
          f"{partial} incomplete to fetch again", flush=True)

    def fetch(reg):
        status, d = client.get(f"/registry/{q(reg)}")
        if d is None:
            return False
        out = {"registry": d.get("registry") or {"name": reg}, "boxes": [], "_fetched_at": now_iso()}
        token = ""
        while True:
            params = {"pagination.page_size": 100}
            if token:
                params["pagination.next_page_token"] = token
            status, page = client.get(f"/registry/{q(reg)}/boxes", params)
            if page is None:
                out["_incomplete"] = True
                break
            out["boxes"].extend(page.get("boxes") or [])
            token = (page.get("pagination") or {}).get("next_page_token") or ""
            if not token or not page.get("boxes"):
                break
        out["registry"]["name"] = out["registry"].get("name") or reg
        write_json(reg_path(data, reg), out)
        return True

    run_items("registries", todo, fetch, workers)


def is_incomplete(path):
    try:
        return bool(read_json(path).get("_incomplete"))
    except (OSError, json.JSONDecodeError):
        return True


def q(s):
    return urllib.parse.quote(s, safe="")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=["all", "index", "boxes", "registries"])
    ap.add_argument("--site", "--url", dest="site",
                    help="site to scrape: its HCP API URL, or a name from sites.toml "
                         "(default: VRM_SITE, else the sites.toml default, else hashicorp)")
    ap.add_argument("--sites", metavar="FILE", help="site list (default: sites.toml next to this script)")
    ap.add_argument("--data", default=sites.DEFAULT_DATA,
                    help="data root; files go in <data>/<site>/<snapshot>/ (default: ./data)")
    ap.add_argument("--snapshot", metavar="NAME",
                    help="snapshot folder to write, created if missing (default: resume the newest "
                         "unfinished one, else a new one named after today's date)")
    ap.add_argument("--new", action="store_true", help="start a new dated snapshot even if one is unfinished")
    ap.add_argument("--rate", type=float, default=3.0, help="max requests per second (default 3)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--page-size", type=int, default=1000, help="search page size")
    ap.add_argument("--refresh", action="store_true", help="re-fetch files that already exist")
    ap.add_argument("--limit", type=int, default=0, help="only fetch the first N boxes/registries (testing)")
    a = ap.parse_args()

    global API
    try:
        site = sites.resolve(a.site, a.sites)
        root = sites.claim(a.data, site)
        data, meta, how = sites.open_snapshot(root, site, a.snapshot, a.new, limited=bool(a.limit))
    except (sites.SiteError, OSError, ValueError) as e:
        sites.fail(e)
    API = site["api_url"]
    print(f"site: {site.get('name') or '(url)'} {API}", flush=True)
    print(f"snapshot: {how} {meta['snapshot']} -> {data}", flush=True)
    client = Client(data, a.rate)
    t0 = time.monotonic()

    if a.limit:
        global known_boxes
        full = known_boxes
        known_boxes = lambda d: full(d)[: a.limit]  # noqa: E731

    if a.phase in ("all", "index"):
        phase_index(client, data, a.page_size)
    if a.phase in ("all", "boxes"):
        phase_boxes(client, data, a.workers, a.refresh)
    if a.phase in ("all", "registries"):
        phase_registries(client, data, a.workers, a.refresh)
    if a.phase == "all":
        phase_boxes(client, data, a.workers, False)  # boxes found only via registries

    print(f"done: {client.count} requests in {(time.monotonic() - t0) / 60:.1f} min, "
          f"{client.net.outages} network outage(s)", flush=True)
    if a.phase == "all" and not a.limit:
        errors = 0
        if os.path.exists(client.err_path):
            with open(client.err_path, encoding="utf-8") as f:
                errors = sum(1 for _ in f)
        sites.finish_snapshot(data, errors_logged=errors,
                              boxes=sum(len(fs) for _, _, fs in os.walk(os.path.join(data, "boxes"))),
                              registries=len(os.listdir(os.path.join(data, "registries")))
                              if os.path.isdir(os.path.join(data, "registries")) else 0)
        print(f"snapshot {meta['snapshot']} finished ({errors} errors logged)", flush=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # every file is written to .tmp and renamed, so stopping here loses nothing
        print("\ninterrupted; files saved so far are kept, run the same command to resume", flush=True)
        os._exit(130)
