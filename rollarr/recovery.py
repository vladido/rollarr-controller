"""Conservative handoff of a verified partial season to a complete pack."""

import json, os, re, time
from pathlib import Path
from .metainfo import parse_metainfo


class Hold(Exception):
    pass


def require(ok, why):
    if not ok:
        raise Hold(why)


def coord(name, season):
    require(
        Path(name).name == name and not re.search(r"[\\\x00-\x1f]", name), "unsafe_name"
    )
    hits = re.findall(
        r"(?i)(?<!\w)S(\d{1,2})[ ._-]*E(\d{1,3})(?!\d)", name.replace("_", " ")
    )
    require(
        len(hits) == 1
        and int(hits[0][0]) == season
        and not re.search(r"(?i)E\d+(?:-\d|[ ._-]*E\d)", name)
        and name.lower().endswith((".mkv", ".mp4", ".avi", ".m4v", ".ts")),
        "ambiguous_member",
    )
    return int(hits[0][1])


def disk_matches(son, pairs):
    cache = {}
    for path, size in pairs:
        folder = str(Path(path).parent)
        if folder not in cache:
            cache[folder] = son.disk(folder)
        require(size > 0 and cache[folder].get(path) == size, "file_not_confirmed")


def library(son, s, n):
    series = son.series(s)
    require(
        series["monitored"]
        and any(x["seasonNumber"] == n and x["monitored"] for x in series["seasons"]),
        "unmonitored",
    )
    rows = [x for x in son.episodes(s) if x["seasonNumber"] == n]
    eps = {x["episodeNumber"]: x for x in rows}
    require(
        n > 0 and len(rows) == len(eps) and all(x["monitored"] for x in rows), "scope"
    )
    files = {
        x["id"]: x
        for x in son.episode_files(s)
        if x["seriesId"] == s and x["seasonNumber"] == n
    }
    have = {k: files[v["episodeFileId"]] for k, v in eps.items() if v["hasFile"]}
    require(
        len({x["path"] for x in have.values()}) == len(have)
        and all(
            Path(x["path"]).is_relative_to(series["path"])
            and ".." not in Path(x["path"]).parts
            for x in have.values()
        ),
        "library_mapping",
    )
    disk_matches(son, [(x["path"], x["size"]) for x in have.values()])
    return eps, have


def group(rows, s, n):
    return [x for x in rows if x.get("seriesId") == s and x.get("seasonNumber") == n]


def plan(e, s, n, r, m):
    rows = e.sonarr.queue()
    g = group(rows, s, n)
    require(
        g
        and all(
            i.get("trackedDownloadState") == "importBlocked"
            and i.get("trackedDownloadStatus") == "warning"
            and i.get("status") == "completed"
            and i.get("downloadClient") == "qBittorrent"
            for i in g
        ),
        "not_stale",
    )
    h = g[0]["downloadId"].lower()
    require(
        re.fullmatch("[a-f0-9]{40}", h)
        and [x for x in rows if (x.get("downloadId") or "").lower() == h] == g,
        "mixed_queue",
    )
    ts = e.qbit.torrents()
    by = {x["hash"].lower(): x for x in ts}
    t = by[h]
    require(
        t["category"] == e.config.category
        and t["state"] in ("uploading", "stalledUP", "forcedUP", "queuedUP")
        and t["progress"] == 1
        and m.infohash not in by,
        "torrent_state",
    )
    eps, have = library(e.sonarr, s, n)
    require(
        0 < len(have) < len(eps) and set(eps) == set(range(1, len(eps) + 1)), "no_gap"
    )
    require(
        r.get("mappedSeriesId") == s
        and r.get("fullSeason")
        and r.get("seasonNumber") == n
        and r.get("downloadAllowed")
        and r["size"] == sum(z for _, z in m.files)
        and r["seeders"] >= e.config.min_seeders,
        "release_scope",
    )
    require(
        all(
            x.startswith(
                (
                    "Release in queue has an equal or higher Custom Format score:",
                    "Release in queue has a equal or higher Custom Format score:",
                )
            )
            for x in r["rejections"]
        ),
        "other_rejection",
    )
    require(
        len(m.files) == len(eps)
        and {coord(p, n) for p, z in m.files if z > 0} == set(eps),
        "incomplete_pack",
    )
    history = e.sonarr.request(
        "GET", f"/api/v3/history/series?seriesId={s}&seasonNumber={n}"
    )
    imported = {
        x["episodeId"]
        for x in history
        if x["eventType"] == "downloadFolderImported"
        and (x.get("downloadId") or "").lower() == h
    }
    require(imported == {eps[k]["id"] for k in have}, "history_mismatch")
    src = e.qbit.files(h)
    base = Path(t["save_path"])
    root = Path(t["content_path"]).name
    require(
        base.is_absolute()
        and root
        and str(base / root) == t["content_path"]
        and 0 < len(src) == len(have),
        "source_scope",
    )
    require(
        all(
            x["progress"] == 1
            and Path(x["name"]).parent == Path(root)
            and not Path(x["name"]).is_absolute()
            for x in src
        ),
        "source_layout",
    )
    names = {Path(x["name"]).name: x["size"] for x in src}
    require(
        len(names) == len(src)
        and {coord(k, n): v for k, v in names.items()}
        == {k: v["size"] for k, v in have.items()},
        "source_mismatch",
    )
    disk_matches(e.sonarr, [(str(base / root / k), z) for k, z in names.items()])
    for row in g:
        msgs = row["statusMessages"]
        require(
            msgs
            and msgs[0]["title"]
            == "One or more episodes expected in this release were not imported or missing from the release"
            and not msgs[0]["messages"],
            "unrelated_warning",
        )
        require(
            {x["title"] for x in msgs[1:]} == set(names)
            and all(
                x["messages"]
                and all(
                    y.startswith("Episode file already imported at ")
                    for y in x["messages"]
                )
                for x in msgs[1:]
            ),
            "import_problem",
        )
    dest = root + ".retained-" + h[:12]
    for p in (root, dest, m.name):
        require(
            p not in ("", ".", "..")
            and len(p.encode()) <= 245
            and not re.search(r"[/\\\x00-\x1f]", p),
            "unsafe_root",
        )
    require(m.name != dest, "collision")
    roots = {base / root, base / dest, base / m.name}
    if t.get("download_path"):
        roots.add(Path(t["download_path"]) / m.name)
    for x in ts:
        if x["hash"].lower() != h:
            path = Path(x["content_path"])
            require(
                path.is_absolute()
                and not any(
                    path.is_relative_to(a) or a.is_relative_to(path) for a in roots
                ),
                "shared_path",
            )
    for a in roots - {base / root}:
        require(str(a) not in e.sonarr.disk(str(a.parent)), "occupied_path")
    return h, g[0]["id"], root, dest, sorted(eps), sorted(have), str(base)


def lock(e, s, n):
    return e.config.state_dir / f"pack-{s}-{n}.json"


def blocked(e, s, n):
    return lock(e, s, n).exists()


def reconcile(e):
    for f in e.config.state_dir.glob("pack-*-*.json"):
        try:
            j = json.loads(f.read_text())
            s, n = j["series_id"], j["season"]
            h = j["new"]
            ts = {x["hash"].lower(): x for x in e.qbit.torrents()}
            if (
                h not in ts
                or ts[h]["progress"] != 1
                or ts[h]["state"]
                not in (
                    "uploading",
                    "stalledUP",
                    "forcedUP",
                    "queuedUP",
                    "stoppedUP",
                    "pausedUP",
                )
            ):
                continue
            _, have = library(e.sonarr, s, n)
            if not set(j["episodes"]) <= have.keys():
                continue
            history = e.sonarr.request(
                "GET", f"/api/v3/history/series?seriesId={s}&seasonNumber={n}"
            )
            ids = {
                x["episodeId"]
                for x in history
                if x["eventType"] == "downloadFolderImported"
                and (x.get("downloadId") or "").lower() == h
            }
            if not set(j["missing_ids"]) <= ids:
                continue
            e._audit(dict(event="pack_verified", series_id=s, season=n, hash=h[:12]))
            if not e.config.dry_run:
                f.replace(f.with_suffix(".verified"))
        except Exception as exc:
            e._audit(dict(event="pack_check_failed", reason=type(exc).__name__))


def recover(e, s, n, r, m):
    def log(kind, **extra):
        e._audit(dict(event=kind, series_id=s, season=n, hash=m.infohash[:12], **extra))

    try:
        require(not blocked(e, s, n), "pending")
        h, i, root, dest, episodes, have, base = plan(e, s, n, r, m)
        if e.config.dry_run:
            log("pack_proposed")
            return None
        missing = [
            x["id"]
            for x in e.sonarr.episodes(s)
            if x["seasonNumber"] == n
            and x["episodeNumber"] in episodes
            and not x["hasFile"]
        ]
        require(len(missing) == len(episodes) - len(have), "changed")
        with lock(e, s, n).open("x") as out:
            json.dump(
                dict(
                    series_id=s,
                    season=n,
                    old=h,
                    new=m.infohash,
                    episodes=episodes,
                    missing_ids=missing,
                ),
                out,
            )
            out.flush()
            os.fsync(out.fileno())
        if root == m.name:
            e.qbit.rename_root(h, root, dest)
            for _ in range(20):
                if any(
                    x["hash"].lower() == h
                    and x["content_path"] == str(Path(base) / dest)
                    for x in e.qbit.torrents()
                ):
                    break
                time.sleep(1)
            else:
                raise Hold("rename_pending")
            log("pack_retained")
        second = plan(e, s, n, r, m)
        require(
            second[:2] == (h, i)
            and second[2] == (dest if root == m.name else root)
            and second[4:] == (episodes, have, base),
            "changed",
        )
        e.sonarr.dismiss(i)
        log("pack_dismissed")
        require(not group(e.sonarr.queue(), s, n), "queue_changed")
        fresh = [
            x
            for x in e.sonarr.releases(s, n)
            if x["guid"] == r["guid"] and x["indexerId"] == r["indexerId"]
        ]
        require(len(fresh) == 1, "release_changed")
        a = fresh[0]
        require(
            a.get("approved")
            and not a.get("rejections")
            and a.get("downloadAllowed")
            and a.get("mappedSeriesId") == s
            and a.get("seasonNumber") == n
            and a.get("fullSeason")
            and a["size"] == r["size"]
            and a["seeders"] >= e.config.min_seeders,
            "not_approved",
        )
        require(
            parse_metainfo(e.sonarr.download(a["downloadUrl"])).infohash == m.infohash,
            "hash_changed",
        )
        require(
            not group(e.sonarr.queue(), s, n)
            and not any(x["hash"].lower() == m.infohash for x in e.qbit.torrents()),
            "already_started",
        )
        require(sorted(library(e.sonarr, s, n)[1]) == have, "library_changed")
        torrents = e.qbit.torrents()
        retained = [x for x in torrents if x["hash"].lower() == h]
        require(
            len(retained) == 1
            and retained[0]["content_path"] == str(Path(base) / second[2])
            and retained[0]["progress"] == 1
            and retained[0]["state"]
            in ("uploading", "stalledUP", "forcedUP", "queuedUP"),
            "source_changed",
        )
        for folder in {base, retained[0].get("download_path") or base}:
            target = Path(folder) / m.name
            require(
                target.is_absolute() and str(target) not in e.sonarr.disk(folder),
                "occupied_path",
            )
            for t in torrents:
                p = Path(t["content_path"])
                require(
                    p.is_absolute()
                    and not p.is_relative_to(target)
                    and not target.is_relative_to(p),
                    "shared_path",
                )
        log("pack_ready")
        return a
    except Exception as exc:
        log(
            "pack_held",
            reason=str(exc) if isinstance(exc, Hold) else type(exc).__name__,
        )
        return None
