import tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from rollarr.recovery import plan, Hold, recover, blocked, reconcile

H = "a" * 40
N = "b" * 40


class Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = SimpleNamespace(
            category="tv-sonarr",
            dry_run=False,
            state_dir=Path(self.tmp.name),
            min_seeders=1,
        )
        self.qbit = self.sonarr = self
        self.events = []
        self.ops = []
        self.eps = [
            dict(
                id=i,
                episodeNumber=i,
                seasonNumber=1,
                monitored=True,
                hasFile=i == 1,
                episodeFileId=11 if i == 1 else 0,
            )
            for i in [1, 2]
        ]
        self.names = ["Rain.S01E01.mkv", "Rain.S01E02.mkv"]
        self.root = "Rain.S01"
        self.old = dict(
            hash=H,
            category="tv-sonarr",
            progress=1,
            state="stalledUP",
            save_path="/dl",
            content_path="/dl/" + self.root,
            download_path="/tmpdl",
        )
        self.ts = [self.old]
        self.src = [dict(name=self.root + "/" + self.names[0], size=23, progress=1)]
        self.lib = [
            dict(id=11, seasonNumber=1, path="/lib/one.mkv", size=23, seriesId=7)
        ]
        self.msg = [
            dict(
                title="One or more episodes expected in this release were not imported or missing from the release",
                messages=[],
            ),
            dict(
                title=self.names[0], messages=["Episode file already imported at 12:00"]
            ),
        ]
        self.rows = [
            dict(
                id=77,
                seriesId=7,
                seasonNumber=1,
                downloadId=H,
                trackedDownloadState="importBlocked",
                trackedDownloadStatus="warning",
                status="completed",
                statusMessages=self.msg,
                downloadClient="qBittorrent",
            )
        ]
        self.r = dict(
            fullSeason=True,
            seasonNumber=1,
            mappedSeriesId=7,
            approved=True,
            rejections=[],
            indexerId=3,
            guid="x",
            size=46,
            title="Rain",
            seeders=2,
            downloadAllowed=True,
        )
        self.m = SimpleNamespace(
            name=self.root, files=[(n, 23) for n in self.names], infohash=N
        )

    def request(self, *args):
        return [dict(eventType="downloadFolderImported", episodeId=1, downloadId=H)]

    def queue(self):
        return self.rows

    def torrents(self):
        return self.ts

    def files(self, h):
        return self.src

    def episodes(self, s):
        return self.eps

    def series(self, s):
        return dict(
            monitored=True, path="/lib", seasons=[dict(seasonNumber=1, monitored=True)]
        )

    def episode_files(self, s):
        return self.lib

    def disk(self, p):
        return {"/lib/one.mkv": 23, "/dl/" + self.src[0]["name"]: 23}

    def _audit(self, x):
        self.events.append(x)

    def rename_root(self, h, a, b):
        self.ops.append("rename")
        self.src[0]["name"] = b + "/" + self.names[0]
        self.old["content_path"] = "/dl/" + b

    def dismiss(self, i):
        self.ops.append("dismiss")
        self.rows = []

    def releases(self, s, n):
        return [self.r]

    def download(self, u):
        return b""

    def runplan(self):
        return plan(self, 7, 1, self.r, self.m)

    def test_valid(self):
        self.assertEqual(self.runplan()[0], H)

    def test_bad(self):
        for key, v in [("progress", 0.9), ("category", "other"), ("state", "moving")]:
            prev = self.old[key]
            self.old[key] = v
            with self.assertRaises(Hold):
                self.runplan()
            self.old[key] = prev
        self.msg[1]["messages"].append("TBA")
        with self.assertRaises(Hold):
            self.runplan()

    def test_absent(self):
        self.disk = lambda p: {}
        with self.assertRaises(Hold):
            self.runplan()

    def test_conflict(self):
        self.ts.append(dict(self.old, hash="c" * 40))
        with self.assertRaises(Hold):
            self.runplan()

    def test_partial(self):
        self.m.files.pop()
        with self.assertRaises(Hold):
            self.runplan()

    def test_observe(self):
        self.config.dry_run = True
        self.assertIsNone(recover(self, 7, 1, self.r, self.m))
        self.assertFalse(self.ops)

    def test_changed(self):
        self.releases = lambda s, n: []
        self.assertIsNone(recover(self, 7, 1, self.r, self.m))
        self.assertEqual(self.ops, ["rename", "dismiss"])
        self.assertTrue(blocked(self, 7, 1))
        reconcile(self)
        self.assertTrue(blocked(self, 7, 1))

    def test_roundtrip(self):
        from unittest.mock import patch

        self.r["downloadUrl"] = "https://example.invalid/release"
        with patch("rollarr.recovery.parse_metainfo", return_value=self.m):
            self.assertIs(recover(self, 7, 1, self.r, self.m), self.r)
            self.assertIsNone(recover(self, 7, 1, self.r, self.m))
        self.assertEqual(self.ops, ["rename", "dismiss"])
        self.assertTrue(blocked(self, 7, 1))
        self.ts.append(dict(self.old, hash=N, content_path="/dl/Rain.S01"))
        self.eps[1].update(hasFile=True, episodeFileId=12)
        self.lib.append(dict(self.lib[0], id=12, path="/lib/two.mkv"))
        self.disk = lambda p: {"/lib/one.mkv": 23, "/lib/two.mkv": 23}
        self.request = lambda *args: []
        reconcile(self)
        self.assertTrue(blocked(self, 7, 1))
        self.request = lambda *args: [
            dict(eventType="downloadFolderImported", episodeId=2, downloadId=N.upper())
        ]
        reconcile(self)
        self.assertFalse(blocked(self, 7, 1))

    def test_delete(self):
        from rollarr.api import SonarrClient
        from unittest.mock import Mock

        c = SonarrClient("http://example.invalid", "")
        c.request = Mock()
        c.dismiss(77)
        c.request.assert_called_once_with(
            "DELETE",
            "/api/v3/queue/77?removeFromClient=false&blocklist=false&changeCategory=false&skipRedownload=true",
        )

    def test_foreign(self):
        self.rows.append(dict(self.rows[0], seriesId=8, id=78))
        self.assertIsNone(recover(self, 7, 1, self.r, self.m))
        self.assertFalse(self.ops)

    def test_tba(self):
        self.msg[1]["messages"] = ["Episode has a TBA title and recently aired"]
        self.assertIsNone(recover(self, 7, 1, self.r, self.m))
        self.assertFalse(self.ops)

    def test_race(self):
        from unittest.mock import patch

        self.r["downloadUrl"] = "https://example.invalid/release"

        def race(u):
            self.ts.append(dict(self.old, hash="c" * 40, content_path="/dl/Rain.S01"))
            return b""

        self.download = race
        with patch("rollarr.recovery.parse_metainfo", return_value=self.m):
            self.assertIsNone(recover(self, 7, 1, self.r, self.m))
