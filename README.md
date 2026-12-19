# Vagrant registry metadata mirror

A copy of the public metadata of the HashiCorp Vagrant registry, and a
read-only mock server that serves it through the same APIs. Box files are
never downloaded.

Only Python 3 is needed; both scripts use the standard library alone.

## Sites and snapshots

Each registry scraped gets its own folder under `data/`, named after its API
host, and each scrape goes in a dated snapshot folder inside it. Two sites, or
two scrapes of one site, never write over each other.

```
data/
  api.cloud.hashicorp.com/
    site.json               the API this folder belongs to
    2026-12-18/
      snapshot.json         site, date, started_at, finished_at, counts
      index.json  boxes/  registries/  errors.jsonl
    2026-12-19-test/        a --limit run
  localhost_8080/
    ...
```

* **Site:** `--site NAME_OR_URL` (or `--url URL`), else `VRM_SITE`, else
  `default` in [sites.toml](sites.toml), which is `hashicorp`. `NAME` is an
  entry in `sites.toml`; a URL is the site's HCP API base, and a bare host
  means `host/vagrant/2022-09-30`. A folder's `site.json` must name the same
  API, or the scrape stops.
* **Snapshot:** `--snapshot NAME` writes to that folder, creating it if
  needed. `--new` starts a new one named after today's date (local time),
  with `-2`, `-3`... when the name is taken. With neither, the newest
  unfinished snapshot is resumed, else a new one is started.
* A run with `--limit` is a test: its snapshot is named `<date>-test` and
  marked `"limited": true`, and plain reruns never resume it.
* A snapshot is finished when `scrape.py all` without `--limit` completes;
  `snapshot.json` then gets `finished_at`, the counts, and the number of
  errors logged. Adding to it later clears `finished_at` again.

## Fetch the metadata

```sh
python scrape.py all                                  # HashiCorp, into data/api.cloud.hashicorp.com/<date>/
python scrape.py all --url http://localhost:8080      # another registry, into data/localhost_8080/<date>/
python scrape.py all --site local-ovr                 # a site named in sites.toml
python scrape.py boxes --limit 20                     # quick test, into <date>-test/
python scrape.py all --new                            # a new snapshot even if one is unfinished
python scrape.py boxes --refresh --snapshot 2026-12-18   # re-fetch every box of that snapshot
```

| Phase | Requests | Writes, in the snapshot folder |
|---|---|---|
| `index` | `/search`, sorted by `created_at` both ways, `downloads` and `updated_at` | `index.json` |
| `boxes` | `/registry/{r}/box/{b}?expanded=true`, one per box | `boxes/{r}/{b}.json` |
| `registries` | `/registry/{r}` and `/registry/{r}/boxes` | `registries/{r}.json` |

`all` runs `index`, `boxes`, `registries`, then `boxes` again for boxes that
only the registry listings showed (boxes with no released version are left
out of search).

* The API allows about 200 requests a minute. The scraper defaults to 3 a
  second (`--rate`), pauses when the `X-Hcp-Vagrant-Limit-Global-Remain`
  header runs low, and backs off on 429 and 5xx. A full run is roughly
  6–7 hours.
* A request that still fails is logged in the snapshot's `errors.jsonl`. It never stops
  the run; run the phase again to retry what is missing.

### Interrupted runs

Running the same command again picks up where the last run stopped.

* Files are written to a `.tmp` file and renamed, so a box or registry file
  is either complete or absent, even after a crash or power loss.
* Existing box and registry files are skipped. A registry whose box listing
  was cut short (`"_incomplete": true`) is fetched again.
* When the network or the API goes down (5 network errors or 5xx answers in
  a row), every worker pauses and the scraper checks the API every 15 s, up
  to every 5 min, until it answers. Requests made during the outage don't
  count against an item's retries, so items aren't written off while offline.
* `index.json` has `fetched_at` and `complete`. `fetched_at` changes only when
  every search ran to the end. If some stopped early, new boxes are still
  merged in and `complete` is `false`. If no search page could be fetched,
  the file is left as it was.
* Ctrl+C stops at once; what is saved stays saved.

Without `--refresh`, a rerun only adds what is missing; it never updates
files it already has. For fresh data, start a new snapshot with `--new`.
* Search sorted by `downloads` alone misses boxes: its page cursor is the
  download count, so ties at page edges and most boxes with 0 downloads are
  skipped. The `created_at` sort is the complete one.
* File names are the registry and box names, except that `%` and trailing
  dots or spaces are %-encoded (`box1.` → `box1%2E`), since Windows drops
  them.

Each box file is the upstream response unchanged, plus `_fetched_at`. It
holds every public version, provider and architecture, with checksum, size,
and `box_data.download_url` (null for files hosted on the registry, the
external URL otherwise).

## Serve the mock API

```sh
python serve.py                       # newest finished HashiCorp snapshot on http://127.0.0.1:8090
python serve.py --list-sites          # every site and snapshot scraped
python serve.py --site localhost_8080 --snapshot 2026-12-19-test --port 8091
python serve.py --host 0.0.0.0 --port 8080 --base-url http://myhost:8080
python serve.py --downloads upstream  # box file URLs redirect to the real files
```

The server serves one snapshot of one site. `--site` takes a name from
`sites.toml`, an API URL, or a folder name under `data/`, and defaults like
the scraper's. `--snapshot` defaults to the newest finished snapshot, else
the newest. `GET /` shows which site and snapshot are being served.
`--downloads upstream` redirects to the site's `box_url` from `sites.toml`
(`https://vagrantcloud.com` for HashiCorp), or to the API host.

| Surface | Paths |
|---|---|
| HCP 2022-09-30 | `/vagrant/2022-09-30/search`, `/registries`, `/registry/{r}[/boxes]`, `/registry/{r}/box/{b}[?expanded=true]`, `.../versions`, `.../version/{v}`, `.../providers`, `.../provider/{p}`, `.../architectures`, `.../architecture/{a}[/download]` |
| Vagrant Cloud v1/v2 | `/api/v{1,2}/search`, `/api/v{1,2}/user/{r}`, `/api/v{1,2}/box/{r}/{b}`, `.../version/{v}`, `.../provider/{p}[/{arch}]` |
| Box metadata | `/api/v2/vagrant/{r}/{b}` and `/{r}/{b}`, as read by `vagrant box add` |
| Box files | `/{r}/boxes/{b}/versions/{v}/providers/{p}/{arch}/vagrant.box`: 404 unless `--downloads upstream` |

* Names are matched case-insensitively, as upstream does.
* Search supports `q`, `providers`, `architectures`, `sort.order_by` and
  `pagination.page_size` / `next_page_token` (HCP), and `q`, `provider`,
  `sort`, `order`, `limit`, `page` (v1/v2).
* Every response allows any origin, so a browser app on another port can call it.
* POST, PUT and DELETE answer 405.
* The Vagrant Cloud v1/v2 responses are built from the HCP data, since only
  the HCP API was crawled. Their field names follow upstream; download URLs
  point at the mock.
* Boxes or registries not crawled yet are answered from `index.json`, with no
  versions.

To try the `vagrant` CLI against it:

```sh
VAGRANT_SERVER_URL=http://127.0.0.1:8090 vagrant box add laravel/homestead --provider virtualbox
```

It resolves the version from the mock and then stops with a 404 for the box file.

## What the data leaves out

Only what an anonymous client sees: no private boxes, no unreleased or
revoked versions unless upstream shows them publicly. Download counts are a
snapshot from the time of the crawl.
