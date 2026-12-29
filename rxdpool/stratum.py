"""Stratum v1 for SHA512/256d miners. Each connection is paid to the address in its username
(ADDRESS.worker); IceRiver RX0 firmware quirks are handled as radiant-stratum-proxy found them."""
import asyncio
import json
import logging
import time
from collections import deque

from . import consensus as c
from .rpc import RpcError
from .vardiff import VarDiff

log = logging.getLogger("stratum")

MAX_LINE = 16384
MAX_CONNECTIONS = 256
# Version bits a miner may roll (BIP320's range)
VERSION_MASK = 0x1FFFE000
# Shares down to this fraction of the assigned difficulty count: IceRiver ASICs do not filter
# exactly by the difficulty they were given
TOLERANCE = 0.40
# Below this a hash is not work at all (an IceRiver firmware fault), not a low share
GARBAGE_DIFF = 0.001


class StratumError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class Session:
    def __init__(self, pool, reader, writer, extranonce1: bytes):
        self.pool, self.reader, self.writer = pool, reader, writer
        self.peer = writer.get_extra_info("peername")
        self.extranonce1 = extranonce1
        self.script: bytes | None = None
        self.worker = None
        self.vardiff: VarDiff | None = None
        self.requested: float | None = None  # difficulty asked for with d= in the password
        self.version_mask = 0
        self.software = ""
        self.submitted: deque = deque(maxlen=200)
        self.last_activity = time.time()
        self.closed = False

    # --- sending ---
    async def send(self, obj: dict):
        if self.closed:
            return
        try:
            self.writer.write((json.dumps(obj, separators=(",", ":")) + "\n").encode())
            await asyncio.wait_for(self.writer.drain(), 10)
        except (ConnectionError, asyncio.TimeoutError, RuntimeError):
            self.close()

    async def notify(self, method: str, params: list):
        await self.send({"id": None, "method": method, "params": params})

    async def set_difficulty(self, diff: float):
        self.worker.difficulty = diff
        await self.notify("mining.set_difficulty", [diff])

    async def send_job(self, job):
        if self.script is None:
            return
        if self.vardiff:
            capped = self.vardiff.cap(job.network_diff)
            if capped:
                await self.set_difficulty(capped)
        await self.notify("mining.notify", job.notify_params(self.script))
        self.last_activity = time.time()

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.writer.close()
            except Exception:
                pass

    # --- the connection ---
    async def run(self):
        try:
            while not self.closed:
                try:
                    line = await asyncio.wait_for(self.reader.readline(), 600)
                except (asyncio.TimeoutError, asyncio.LimitOverrunError, ValueError):
                    break
                if not line:
                    break
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError
                except ValueError:
                    break
                await self.handle(msg)
        except ConnectionError:
            pass
        finally:
            self.close()
            self.pool.gone(self)

    async def handle(self, msg: dict):
        method, params, mid = msg.get("method"), msg.get("params") or [], msg.get("id")
        handler = {
            "mining.subscribe": self.subscribe,
            "mining.authorize": self.authorize,
            "mining.submit": self.submit,
            "mining.configure": self.configure,
            "mining.extranonce.subscribe": self.extranonce_subscribe,
        }.get(method)
        try:
            if handler is None:
                raise StratumError(20, "Unknown method")
            result = await handler(*params) if isinstance(params, list) else await handler(**params)
            await self.send({"id": mid, "result": result, "error": None})
            if method == "mining.authorize" and result is True:
                await self.start_mining()
        except StratumError as e:
            await self.send({"id": mid, "result": None, "error": [e.code, str(e), None]})
        except TypeError:
            await self.send({"id": mid, "result": None, "error": [20, "Wrong parameters", None]})

    async def subscribe(self, software="", *_, **__):
        self.software = str(software)[:64]
        sid = self.extranonce1.hex()
        return [[["mining.set_difficulty", sid], ["mining.notify", sid]], self.extranonce1.hex(), c.EXTRANONCE2_SIZE]

    async def configure(self, extensions=None, params=None, *_, **__):
        result = {}
        if isinstance(extensions, list) and "version-rolling" in extensions:
            asked = VERSION_MASK
            if isinstance(params, dict):
                try:
                    asked = int(str(params.get("version-rolling.mask", "1fffe000")), 16)
                except ValueError:
                    pass
            self.version_mask = asked & VERSION_MASK
            result["version-rolling"] = True
            result["version-rolling.mask"] = format(self.version_mask, "08x")
        return result

    async def extranonce_subscribe(self, *_, **__):
        return True

    async def authorize(self, username="", password="", *_, **__):
        username = str(username).strip()
        address, _, worker = username.partition(".")
        try:
            script = c.address_script(address, self.pool.network)
        except ValueError:
            raise StratumError(24, f"Log in with a Radiant address, as ADDRESS.worker ({address or 'none given'} is not one)")
        name = f"{address}.{worker}" if worker else address
        self.script = script
        self.worker = self.pool.stats.worker(name[:80], address)
        self.worker.software = self.software
        if self.worker.connections == 0:
            self.worker.active_since = time.time()
            # A new run: shares from before it would be divided by its short span
            self.worker.window.clear()
        self.worker.connections += 1
        # "d=512" in the password asks for a starting difficulty
        start = self.pool.settings.start_difficulty()
        for part in str(password).split(","):
            k, _, v = part.partition("=")
            if k.strip() == "d":
                try:
                    start = self.requested = float(v)
                except ValueError:
                    pass
        self.vardiff = VarDiff(start, minimum=self.pool.min_difficulty, fixed=self.pool.settings.fixed_difficulty())
        log.info("%s authorised from %s (%s)", name, self.peer[0] if self.peer else "?", self.software or "unknown miner")
        return True

    async def start_mining(self):
        job = self.pool.templates.current
        await self.set_difficulty(self.vardiff.difficulty)
        if job:
            await self.send_job_clean(job)

    async def send_job_clean(self, job):
        params = job.notify_params(self.script)
        params[-1] = True
        await self.notify("mining.notify", params)

    async def keepalive(self):
        """Lowers the difficulty of a miner that has gone quiet, and keeps the line busy."""
        if self.vardiff is None:
            return
        lowered = self.vardiff.idle_check()
        if lowered:
            await self.set_difficulty(lowered)
        elif time.time() - self.last_activity > 45:
            await self.set_difficulty(self.vardiff.difficulty)
            self.last_activity = time.time()

    # --- shares ---
    def _check(self, job, en2: bytes, ntime: int, nonce_le: bytes, version: int):
        cb1, cb2 = job.coinbase(self.script)
        coinbase = cb1 + self.extranonce1 + en2 + cb2
        root = c.merkle_root(c.dsha256(coinbase), job.branch)
        header = c.header80(version, job.prev_le, root, ntime, job.bits, nonce_le)
        h = c.pow_hash(header)
        value = int.from_bytes(h, "little")
        return header, coinbase, h, value, c.DIFF1 / max(1, value)

    async def submit(self, worker="", job_id="", extranonce2="", ntime="", nonce="", version_bits=None, *_, **__):
        if self.script is None:
            raise StratumError(24, "Not authorised")
        self.last_activity = time.time()
        try:
            en2 = bytes.fromhex(extranonce2)
            ntime_i = int(ntime, 16)
            nonce_le = bytes.fromhex(nonce)[::-1]
            if len(en2) != c.EXTRANONCE2_SIZE or len(nonce_le) != 4:
                raise ValueError
        except (ValueError, TypeError):
            raise StratumError(20, "Malformed share")
        key = (job_id, extranonce2, ntime, nonce, version_bits)
        if key in self.submitted:
            # IceRiver firmware sends some shares twice; the first one counted
            return True
        templates = self.pool.templates
        job = templates.job(job_id)
        if job is None:
            self.pool.stats.share(self.worker, self.vardiff.difficulty, 0, False, 0, templates.current.network_diff if templates.current else None)
            raise StratumError(21, "Job not found (stale)")

        def version_for(j):
            if version_bits and self.version_mask:
                try:
                    rolled = int(version_bits, 16)
                except ValueError:
                    return j.version
                return (j.version & ~self.version_mask) | (rolled & self.version_mask)
            return j.version

        header, coinbase, h, value, share_diff = self._check(job, en2, ntime_i, nonce_le, version_for(job))
        if share_diff < GARBAGE_DIFF:
            # IceRiver job-switch race: right after a new job the RX0 can report a nonce found on
            # the previous job under the new job's id, keeping that job's ntime
            for alt in templates.jobs_with_ntime(ntime_i, exclude=job.id):
                result = self._check(alt, en2, ntime_i, nonce_le, version_for(alt))
                if result[4] >= GARBAGE_DIFF:
                    job = alt
                    header, coinbase, h, value, share_diff = result
                    key = (job.id, extranonce2, ntime, nonce, version_bits)
                    if key in self.submitted:
                        return True
                    break
        assigned = self.vardiff.difficulty
        is_block = value <= job.target
        if not is_block and share_diff < assigned * TOLERANCE:
            self.pool.stats.share(self.worker, assigned, share_diff, False, job.height, job.network_diff)
            if share_diff < GARBAGE_DIFF:
                log.debug("Garbage hash from %s on job %s", self.worker.name, job_id)
            raise StratumError(23, f"Low difficulty share ({share_diff:.3g} < {assigned:.3g})")

        self.submitted.append(key)
        self.pool.stats.share(self.worker, assigned, share_diff, True, job.height, job.network_diff)
        if is_block:
            await self.pool.found_block(self, job, header, coinbase, h)
        changed = self.vardiff.record()
        if changed:
            await self.set_difficulty(changed)
        return True


class StratumServer:
    def __init__(self, templates, stats, settings, network: str, min_difficulty: float):
        self.templates, self.stats, self.settings = templates, stats, settings
        self.network, self.min_difficulty = network, min_difficulty
        self.sessions: set[Session] = set()
        self.counter = int(time.time()) & 0xFFFF0000  # extranonce1 differs across restarts
        templates.listeners.append(self.broadcast)

    async def serve(self, host: str, port: int):
        server = await asyncio.start_server(self.accept, host, port, limit=MAX_LINE)
        log.info("Stratum on port %d", port)
        asyncio.create_task(self._keepalive())
        async with server:
            await server.serve_forever()

    async def accept(self, reader, writer):
        if len(self.sessions) >= MAX_CONNECTIONS:
            writer.close()
            return
        self.counter = (self.counter + 1) & 0xFFFFFFFF
        s = Session(self, reader, writer, self.counter.to_bytes(4, "big"))
        self.sessions.add(s)
        await s.run()

    def gone(self, s: Session):
        self.sessions.discard(s)
        if s.worker:
            s.worker.connections = max(0, s.worker.connections - 1)
            if s.worker.connections == 0:
                s.worker.disconnected_at = time.time()
            log.info("%s disconnected", s.worker.name)

    async def apply_settings(self):
        """Fixed difficulty, or its value, changed on the page: apply it to connected miners at once."""
        fixed, start = self.settings.fixed_difficulty(), self.settings.start_difficulty()
        for s in list(self.sessions):
            if s.vardiff is None:
                continue
            changed = s.vardiff.hold(s.requested if s.requested is not None else start, fixed)
            if changed:
                try:
                    await s.set_difficulty(changed)
                except Exception:
                    log.exception("Could not send the new difficulty")

    async def broadcast(self, job):
        await asyncio.gather(*(s.send_job(job) for s in list(self.sessions)), return_exceptions=True)

    async def _keepalive(self):
        while True:
            await asyncio.sleep(30)
            for s in list(self.sessions):
                try:
                    await s.keepalive()
                except Exception:
                    log.exception("Keepalive failed")

    async def found_block(self, session: Session, job, header: bytes, coinbase: bytes, pow_le: bytes):
        block_hash = pow_le[::-1].hex()
        block = header + c.var_int(1 + len(job.txs)) + coinbase + b"".join(bytes.fromhex(t) for t in job.txs)
        log.info("Block candidate at height %d from %s: %s", job.height, session.worker.name, block_hash)
        reason = None
        try:
            result = await self.templates.rpc.call("submitblock", block.hex(), timeout=60)
            if result is None or result == "duplicate":
                status = "pending"
            elif result in ("inconclusive", "duplicate-inconclusive"):
                # Valid, but another block at this height came first: it stays off the chain
                # unless the chain later builds on it
                status, reason = "stale", "Another block at this height came first."
            else:
                status, reason = "rejected", str(result)
        except RpcError as e:
            status, reason = "rejected", str(e)
        if status == "pending":
            log.info("Block %d accepted: %s", job.height, block_hash)
        else:
            log.warning("Block %d %s: %s", job.height, status, reason)
        self.stats.block(session.worker, job.height, block_hash, job.value, status, reason)
        self.templates.refresh_soon()
