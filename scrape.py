#!/usr/bin/env python3
"""Mirror the public metadata of the HashiCorp Vagrant registry.

Only JSON metadata is fetched from the HCP Vagrant API. Box files are never
requested.

Phases (run in this order by `all`):
  index       search the registry three ways, write data/index.json
  boxes       GET /registry/{r}/box/{b}?expanded=true for every known box
  registries  GET /registry/{r} and /registry/{r}/boxes for every registry
              (finds boxes that search leaves out, e.g. with no release)

Every phase is resumable: files that exist are skipped unless --refresh.
Failures are logged to data/errors.jsonl and never stop the run.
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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

API = "https://api.cloud.hashicorp.com/vagrant/2022-09-30"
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


class Client:
    def __init__(self, data_dir, rate, retries=6):
        self.limiter = Limiter(rate)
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
        for attempt in range(self.retries):
            self.limiter.wait()
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    self.limiter.observe(r.headers.get("X-Hcp-Vagrant-Limit-Global-Remain"))
                    body = r.read()
                with self.count_lock:
                    self.count += 1
                return 200, json.loads(body.decode("utf-8"))
            except urllib.error.HTTPError as e:
                self.limiter.observe(e.headers.get("X-Hcp-Vagrant-Limit-Global-Remain") if e.headers else None)
                last = (e.code, e.reason)
                if e.code in (400, 401, 403, 404):
                    self.log_error(url, e.code, str(e.reason))
                    return e.code, None
                wait = retry_after(e) or min(300, 5 * 2 ** attempt)
                if e.code == 429:
                    self.limiter.back_off(wait)
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, OSError) as e:
                last = (None, repr(e))
                wait = min(120, 3 * 2 ** attempt)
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


RESERVED = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(10)}


def fname(name):
    """A file name Windows can store: '%' and trailing dots/spaces are %-encoded.
    serve.py uses the same rule."""
    s = name.replace("%", "%25")
    tail = len(s) - len(s.rstrip(". "))
    if tail:
        s = s[: len(s) - tail] + "".join("%2E" if c == "." else "%20" for c in s[len(s) - tail:])
    if s.split(".")[0].lower() in RESERVED:
        s = "%" + format(ord(s[0]), "02X") + s[1:]
    return s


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
    before = len(entries)
    for sort in SORTS:
        token, pages, seen = "", 0, 0
        while True:
            params = {"pagination.page_size": page_size, "sort.order_by": sort}
            if token:
                params["pagination.next_page_token"] = token
            status, d = client.get("/search", params)
            if d is None:
                print(f"  [{sort}] page {pages + 1} failed ({status}); moving on", flush=True)
                break
            boxes = d.get("boxes") or []
            for b in boxes:
                entries[(b["registry_name"], b["box_name"])] = b
            pages += 1
            seen += len(boxes)
            token = (d.get("pagination") or {}).get("next_page_token") or ""
            print(f"  [{sort}] page {pages}: +{len(boxes)} (total known {len(entries)})", flush=True)
            if not token or not boxes:
                break
        print(f"  [{sort}] {seen} results", flush=True)
    write_index(data, entries)
    print(f"index: {len(entries)} boxes ({len(entries) - before} new)", flush=True)
    check_case_collisions(entries)


def write_index(data, entries):
    boxes = sorted(entries.values(), key=lambda e: (e["registry_name"].lower(), e["box_name"].lower()))
    write_json(os.path.join(data, "index.json"), {"fetched_at": now_iso(), "source": API, "boxes": boxes})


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
    with ThreadPoolExecutor(workers) as ex:
        futs = [ex.submit(fn, it) for it in items]
        for f in as_completed(futs):
            done += 1
            try:
                ok += 1 if f.result() else 0
            except Exception as e:  # a bug in one item must not stop the run
                print(f"  unexpected error: {e!r}", flush=True)
            if done % 100 == 0 or done == total:
                rate = done / max(1e-9, time.monotonic() - t0)
                eta = (total - done) / rate if rate else 0
                print(f"  {label}: {done}/{total} ok={ok} {rate * 60:.0f}/min eta {eta / 60:.0f} min", flush=True)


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
    todo = [r for r in regs if refresh or not os.path.exists(reg_path(data, r))]
    print(f"registries: {len(regs)} known, {len(regs) - len(todo)} already saved", flush=True)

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


def q(s):
    return urllib.parse.quote(s, safe="")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=["all", "index", "boxes", "registries"])
    ap.add_argument("--data", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
    ap.add_argument("--rate", type=float, default=3.0, help="max requests per second (default 3)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--page-size", type=int, default=1000, help="search page size")
    ap.add_argument("--refresh", action="store_true", help="re-fetch files that already exist")
    ap.add_argument("--limit", type=int, default=0, help="only fetch the first N boxes/registries (testing)")
    a = ap.parse_args()

    os.makedirs(a.data, exist_ok=True)
    client = Client(a.data, a.rate)
    t0 = time.monotonic()

    if a.limit:
        global known_boxes
        full = known_boxes
        known_boxes = lambda d: full(d)[: a.limit]  # noqa: E731

    if a.phase in ("all", "index"):
        phase_index(client, a.data, a.page_size)
    if a.phase in ("all", "boxes"):
        phase_boxes(client, a.data, a.workers, a.refresh)
    if a.phase in ("all", "registries"):
        phase_registries(client, a.data, a.workers, a.refresh)
    if a.phase == "all":
        phase_boxes(client, a.data, a.workers, False)  # boxes found only via registries

    print(f"done: {client.count} requests in {(time.monotonic() - t0) / 60:.1f} min", flush=True)


if __name__ == "__main__":
    sys.exit(main())
