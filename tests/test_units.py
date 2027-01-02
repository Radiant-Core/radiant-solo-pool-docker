"""Unit tests: python -m unittest discover -s tests (needs aiohttp installed)."""
import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rxdpool import consensus as c  # noqa: E402
from rxdpool.settings import Settings  # noqa: E402
from rxdpool.vardiff import VarDiff  # noqa: E402
from rxdpool.stats import Stats  # noqa: E402
from rxdpool import stratum  # noqa: E402
from rxdpool.stratum import Session, StratumError, StratumServer  # noqa: E402
from rxdpool.template import Job, Templates  # noqa: E402


def naive_root(leaves):
    level = list(leaves)
    while len(level) > 1:
        if len(level) & 1:
            level.append(level[-1])
        level = [c.dsha256(level[i] + level[i + 1]) for i in range(0, len(level), 2)]
    return level[0]


class Consensus(unittest.TestCase):
    def test_addresses(self):
        # Well-known Bitcoin addresses; Radiant uses the same version bytes
        p2pkh = c.address_script("1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "main")
        self.assertEqual(p2pkh[:3], b"\x76\xa9\x14")
        self.assertEqual(p2pkh[-2:], b"\x88\xac")
        p2sh = c.address_script("3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy", "main")
        self.assertEqual(p2sh.hex(), "a914b472a266d0bd89c13706a4132ccfb16f7c3b9fcb87")
        for bad, net in [("mtfL4ypejP9kpoybKRgpnNkJHqu5BZC33t", "main"), ("1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN3", "main"),
                         ("1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "regtest"), ("", "main"), ("0OIl", "main")]:
            with self.assertRaises(ValueError):
                c.address_script(bad, net)

    def test_script_height(self):
        self.assertEqual(c.script_height(1), b"\x51")
        self.assertEqual(c.script_height(16), b"\x60")
        self.assertEqual(c.script_height(17), b"\x01\x11")
        self.assertEqual(c.script_height(111), b"\x01\x6f")  # as the node built it on regtest
        self.assertEqual(c.script_height(128), b"\x02\x80\x00")
        self.assertEqual(c.script_height(470312), bytes([3]) + (470312).to_bytes(3, "little"))

    def test_merkle(self):
        for n in range(0, 12):
            txids = [c.dsha256(bytes([i])) for i in range(n)]
            cb = c.dsha256(b"coinbase")
            self.assertEqual(c.merkle_root(cb, c.merkle_branch(txids)), naive_root([cb] + txids), n)

    def test_coinbase_limit(self):
        c.coinbase_parts(470312, b"/radiant-solo/" + b"x" * 32 + b"/", 1, b"\x51")
        with self.assertRaises(ValueError):
            c.coinbase_parts(470312, b"x" * 90, 1, b"\x51")


class FakeWriter:
    def __init__(self):
        self.lines = []

    def write(self, b):
        self.lines.append(b)

    async def drain(self):
        pass

    def get_extra_info(self, _):
        return ("127.0.0.1", 1)

    def close(self):
        pass


class FakeRpc:
    def __init__(self):
        self.submitted = []

    async def call(self, method, *params, timeout=30):
        if method == "submitblock":
            self.submitted.append(params[0])
            return None
        raise AssertionError(method)


class Shares(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.settings = Settings(os.path.join(self.dir, "s.json"), 1.0)
        self.stats = Stats(os.path.join(self.dir, "p.json"))
        self.rpc = FakeRpc()
        self.templates = Templates(self.rpc, self.settings)
        self.pool = StratumServer(self.templates, self.stats, self.settings, "main", 1e-12)
        self.addr = "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2"

    def job(self, jid, ntime, target=1):
        j = Job(id=jid, height=470312, prev_hash="00" * 32, version=0x20000000, bits="1d00ffff", target=target,
                ntime=ntime, value=5000000000, tag=b"/t/", txs=[], branch=[], clean=True)
        self.templates.jobs[jid] = j
        self.templates.current = j
        return j

    def session(self):
        s = Session(self.pool, None, FakeWriter(), bytes.fromhex("00000001"))
        asyncio.run(s.authorize(self.addr + ".rig", "d=1e-12"))
        return s

    def find_nonce(self, s, job, ntime, min_diff):
        for n in range(1 << 20):
            nonce_le = n.to_bytes(4, "little")
            *_, diff = s._check(job, bytes(4), ntime, nonce_le, job.version)
            if diff >= min_diff:
                return nonce_le[::-1].hex(), diff
        raise AssertionError("no nonce")

    def test_fixed_difficulty(self):
        # Held: quick shares, a long silence and a low network difficulty all leave it alone
        v = VarDiff(256, minimum=0.001, fixed=True)
        for t in range(100):
            self.assertIsNone(v.record(1000 + t * 0.1))
        self.assertIsNone(v.idle_check(10 ** 6))
        self.assertIsNone(v.cap(100))
        self.assertEqual(v.difficulty, 256)
        self.assertIsNotNone(VarDiff(256, minimum=0.001).cap(100))

    def test_fixed_setting(self):
        path = os.path.join(self.dir, "old.json")
        with open(path, "w") as f:
            json.dump({"name": "rig", "startDifficulty": 512.0}, f)  # saved before the option existed
        loaded = Settings(path, 256.0)
        self.assertEqual((loaded.start_difficulty(), loaded.fixed_difficulty()), (512.0, False))
        self.assertIsNotNone(loaded.save({"name": "", "startDifficulty": 512, "fixedDifficulty": "yes"}))
        self.assertIsNone(loaded.save({"name": "", "startDifficulty": 512, "fixedDifficulty": True}))
        self.assertTrue(Settings(path, 256.0).fixed_difficulty())

    def test_fixed_applies_to_connected_miners(self):
        s = Session(self.pool, None, FakeWriter(), bytes.fromhex("00000001"))
        asyncio.run(s.authorize(self.addr + ".rig", "x"))
        s.vardiff.difficulty = 3.0  # where vardiff had taken it
        self.pool.sessions.add(s)
        self.settings.save({"name": "", "startDifficulty": 64, "fixedDifficulty": True})
        asyncio.run(self.pool.apply_settings())
        self.assertEqual((s.vardiff.difficulty, s.vardiff.fixed, s.worker.difficulty), (64, True, 64))
        # a miner that asked for its own with d= is held at that
        t = self.session()
        self.pool.sessions.add(t)
        asyncio.run(self.pool.apply_settings())
        self.assertEqual(t.vardiff.difficulty, 1e-12)
        self.settings.save({"name": "", "startDifficulty": 64, "fixedDifficulty": False})
        asyncio.run(self.pool.apply_settings())
        self.assertFalse(s.vardiff.fixed)

    def test_bad_address(self):
        s = Session(self.pool, None, FakeWriter(), b"\0\0\0\1")
        with self.assertRaises(StratumError) as e:
            asyncio.run(s.authorize("not-an-address.rig", "x"))
        self.assertEqual(e.exception.code, 24)

    def test_unknown_job_and_duplicate(self):
        s = self.session()
        with self.assertRaises(StratumError) as e:
            asyncio.run(s.submit("w", "ff", "00000000", "5f5e1000", "00000000"))
        self.assertEqual(e.exception.code, 21)
        j = self.job("1", 0x5F5E1000)
        nonce, _ = self.find_nonce(s, j, j.ntime, 1e-12)
        self.assertTrue(asyncio.run(s.submit("w", "1", "00000000", "5f5e1000", nonce)))
        self.assertTrue(asyncio.run(s.submit("w", "1", "00000000", "5f5e1000", nonce)))
        self.assertEqual(s.worker.accepted, 1)

    def test_low_difficulty(self):
        s = self.session()
        j = self.job("1", 0x5F5E1000)
        s.vardiff.difficulty = 1e6
        with self.assertRaises(StratumError) as e:
            asyncio.run(s.submit("w", "1", "00000000", "5f5e1000", "00000000"))
        self.assertEqual(e.exception.code, 23)
        self.assertEqual(s.worker.rejected, 1)

    def test_block_submitted_with_own_payout(self):
        s = self.session()
        j = self.job("1", 0x5F5E1000, target=(1 << 256) - 1)
        nonce, _ = self.find_nonce(s, j, j.ntime, 1e-12)
        self.assertTrue(asyncio.run(s.submit("w", "1", "00000000", "5f5e1000", nonce)))
        self.assertEqual(len(self.rpc.submitted), 1)
        self.assertIn(c.address_script(self.addr, "main").hex(), self.rpc.submitted[0])
        self.assertEqual(self.stats.blocks[0]["status"], "pending")

    def test_job_switch_correction(self):
        """A share found on job 1 but labelled with job 2's id, with job 1's ntime, is credited."""
        # A lower garbage threshold keeps the search for a fitting nonce short
        saved = stratum.GARBAGE_DIFF
        stratum.GARBAGE_DIFF = 1e-9
        try:
            s = self.session()
            old = self.job("1", 0x5F5E1000)
            new = self.job("2", 0x5F5E1078)
            new.prev_hash = "11" * 32
            for n in range(1 << 16):
                nonce_le = n.to_bytes(4, "little")
                on_old = s._check(old, bytes(4), old.ntime, nonce_le, old.version)[4]
                on_new = s._check(new, bytes(4), old.ntime, nonce_le, new.version)[4]
                if on_old >= 1e-9 > on_new:
                    break
            self.assertTrue(asyncio.run(s.submit("w", "2", "00000000", "5f5e1000", nonce_le[::-1].hex())))
            self.assertEqual(s.worker.accepted, 1)
            self.assertEqual(s.worker.rejected, 0)
        finally:
            stratum.GARBAGE_DIFF = saved


class BlockPages(unittest.TestCase):
    def stats(self):
        return Stats(os.path.join(tempfile.mkdtemp(), "pool.json"))

    def test_pages_newest_first(self):
        stats = self.stats()
        w = stats.worker("addr.rig", "addr")
        for h in range(1, 138):
            stats.block(w, h, "%064x" % h, 100, "pending", None)
        p1 = stats.blocks_page(1, 50)
        self.assertEqual((p1["page"], p1["pages"], p1["total"], len(p1["blocks"])), (1, 3, 137, 50))
        self.assertEqual(p1["blocks"][0]["height"], 137)
        p3 = stats.blocks_page(3, 50)
        self.assertEqual([b["height"] for b in p3["blocks"]], list(range(37, 0, -1)))
        # Out of range pages are clamped
        self.assertEqual(stats.blocks_page(99, 50)["page"], 3)
        self.assertEqual(stats.blocks_page(0, 50)["page"], 1)
        empty = self.stats().blocks_page(1, 50)
        self.assertEqual((empty["page"], empty["pages"], empty["blocks"]), (1, 1, []))

    def test_best_share_keeps_its_jobs_network_difficulty(self):
        stats = self.stats()
        w = stats.worker("addr.rig", "addr")
        stats.share(w, 0.004, 0.299, True, 100, 0.31)
        stats.share(w, 0.004, 0.1, True, 109, 0.2867)
        self.assertEqual((stats.best_since_block["difficulty"], stats.best_since_block["networkDifficulty"]), (0.299, 0.31))

    def test_filter_on_and_off_the_chain(self):
        stats = self.stats()
        w = stats.worker("addr.rig", "addr")
        statuses = ["pending", "stale", "mature", "orphaned", "stale", "rejected", "mature"] * 20
        for h, status in enumerate(statuses):
            stats.block(w, h, "%064x" % h, 100, status, None)
        chain = stats.blocks_page(1, 50, "chain")
        self.assertEqual(chain["counts"], {"all": 140, "chain": 60, "off": 80})
        self.assertEqual((chain["total"], chain["pages"]), (60, 2))
        self.assertTrue(all(b["status"] in ("pending", "mature") for b in chain["blocks"]))
        off = stats.blocks_page(2, 50, "off")
        self.assertEqual((off["total"], len(off["blocks"])), (80, 30))
        self.assertTrue(all(b["status"] in ("stale", "orphaned", "rejected") for b in off["blocks"]))
        self.assertEqual(stats.blocks_page(1, 50, "bogus")["show"], "all")

    def test_earned(self):
        stats = self.stats()
        w = stats.worker("addr.rig", "addr")
        for h, status in enumerate(["pending", "mature", "stale", "rejected", "mature"]):
            stats.block(w, h, "%064x" % h, 100, status, None)
        self.assertEqual(stats.summary(0)["earned"], {"pending": 100, "mature": 200})

    def test_blocks_by_worker(self):
        stats = self.stats()
        a, b = stats.worker("addr.a", "addr"), stats.worker("addr.b", "addr")
        a.connections = b.connections = 1
        for h, (w, status) in enumerate([(a, "mature"), (a, "pending"), (b, "mature"), (b, "stale"), (a, "orphaned")]):
            stats.block(w, h, "%064x" % h, 100, status, None)
        stats.blocks[-1]["time"] -= 2 * 86400  # the first block found, two days ago
        now = stats.blocks[0]["time"]
        rows = stats.blocks_by_worker(now)
        self.assertEqual([r["worker"] for r in rows], ["addr.a", "addr.b"])
        self.assertEqual(rows[0]["counts"], {"1h": 1, "6h": 1, "12h": 1, "24h": 1, "7d": 2, "all": 2})
        self.assertEqual((rows[0]["earned"], rows[1]["counts"]["all"]), (200, 1))
        self.assertEqual({w["name"]: w["blocks"] for w in stats.summary(now)["workers"]}, {"addr.a": 2, "addr.b": 1})



class HistoryTests(unittest.TestCase):
    def test_series_and_reload(self):
        from rxdpool.history import History
        path = os.path.join(tempfile.mkdtemp(), "h.json")
        h = History(path)
        for i in range(7):  # seven workers: five named, two folded into Other
            h.record(f"addr.w{i}", 100.0 * (i + 1), 500.0, True, 9e6)
        h.record("addr.w0", 100.0, 3.0, False, 9e6)
        h.save()
        s = History(path).series("24h")
        self.assertEqual(s["bucket"], 900)
        self.assertEqual(len(s["buckets"]), 96)
        self.assertEqual(s["workers"], ["addr.w6", "addr.w5", "addr.w4", "addr.w3", "addr.w2"])
        last = s["buckets"][-1]
        self.assertEqual((last["accepted"], last["rejected"]), (7, 1))
        self.assertEqual(last["best"], 500.0)
        self.assertEqual(last["net"], 9e6)
        self.assertGreater(last["other"], 0)

    def test_averages_count_only_running_time(self):
        import time
        from rxdpool.history import History, STEP
        h = History(os.path.join(tempfile.mkdtemp(), "h.json"))
        now = time.time()
        h.runs = [[now - 2 * 3600, now]]  # up for the last 2 hours only
        h.record("addr.rig", 1000.0, 1000.0, True, None)
        old = int(now - 1.5 * 3600) // STEP * STEP
        h.steps[old] = {"net": None, "w": {"addr.rig": [5000.0, 1, 0, 1.0]}}
        a = h.averages()
        start = int(now - 3600) // STEP * STEP
        self.assertAlmostEqual(a[3600], 1000.0 * 2**32 / (now - start), delta=a[3600] * 0.01)
        # 6 h and 24 h divide by the 2 hours the pool ran, not the whole span
        self.assertAlmostEqual(a[6 * 3600], 6000.0 * 2**32 / 7200, delta=a[6 * 3600] * 0.01)
        self.assertEqual(a[6 * 3600], a[86400])
        self.assertIsNone(History(os.path.join(tempfile.mkdtemp(), "e.json")).averages()[3600])


if __name__ == "__main__":
    unittest.main()
