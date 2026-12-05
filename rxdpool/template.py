"""Block templates from the node, turned into stratum jobs.

One job serves every miner: the merkle branch from the coinbase never includes the coinbase's
own hash, so each connection builds its own coinbase, paying its own address, on the same job."""
import asyncio
import logging
import time
from dataclasses import dataclass, field

from . import consensus as c
from .rpc import RpcError

log = logging.getLogger("template")

JOBS_KEPT = 10


@dataclass
class Job:
    id: str
    height: int
    prev_hash: str  # as the node shows it
    version: int
    bits: str
    target: int
    ntime: int
    value: int
    tag: bytes
    txs: list  # raw transactions, hex
    branch: list  # merkle branch, bytes
    clean: bool
    issued_at: float = field(default_factory=time.time)
    _coinbases: dict = field(default_factory=dict)

    @property
    def prev_le(self) -> bytes:
        return bytes.fromhex(self.prev_hash)[::-1]

    @property
    def prev_stratum(self) -> str:
        # Stratum sends the header-order hash with each 4-byte word reversed
        le = self.prev_le
        return b"".join(le[i:i + 4][::-1] for i in range(0, 32, 4)).hex()

    @property
    def network_diff(self) -> float:
        return c.target_to_diff(self.target)

    def coinbase(self, script: bytes):
        if script not in self._coinbases:
            self._coinbases[script] = c.coinbase_parts(self.height, self.tag, self.value, script)
        return self._coinbases[script]

    def notify_params(self, script: bytes) -> list:
        cb1, cb2 = self.coinbase(script)
        return [
            self.id, self.prev_stratum, cb1.hex(), cb2.hex(), [h.hex() for h in self.branch],
            self.version.to_bytes(4, "big").hex(), self.bits, self.ntime.to_bytes(4, "big").hex(), self.clean,
        ]


class Templates:
    def __init__(self, rpc, settings, ntime_roll: int = 120, max_txs: int = 25000):
        self.rpc = rpc
        self.settings = settings
        self.ntime_roll = ntime_roll
        self.max_txs = max_txs
        self.jobs: dict[str, Job] = {}
        self.current: Job | None = None
        self.counter = 0
        self.listeners = []  # async callables taking the new job
        self.error: str | None = None
        self.chain: dict = {}
        self._refresh = asyncio.Event()

    def job(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def jobs_with_ntime(self, ntime: int, exclude: str) -> list:
        """Held jobs with this ntime, newest first, other than `exclude`."""
        found = [j for j in self.jobs.values() if j.ntime == ntime and j.id != exclude]
        return sorted(found, key=lambda j: int(j.id, 16), reverse=True)

    def refresh_soon(self):
        self._refresh.set()

    async def _make_job(self) -> Job:
        t = await self.rpc.call("getblocktemplate", {})
        txs = t["transactions"]
        value = int(t["coinbasevalue"])
        if self.max_txs and len(txs) > self.max_txs:
            # Leave the rest for the next block; their fees leave the coinbase with them
            dropped = txs[self.max_txs:]
            if all("fee" in tx for tx in dropped):
                value -= sum(int(tx["fee"]) for tx in dropped)
                txs = txs[:self.max_txs]
        new_block = self.current is None or self.current.prev_hash != t["previousblockhash"]
        self.counter += 1
        job = Job(
            id=format(self.counter, "x"),
            height=t["height"],
            prev_hash=t["previousblockhash"],
            version=t["version"],
            bits=t["bits"],
            target=int(t["target"], 16),
            ntime=max(int(time.time()), t.get("mintime", 0)),
            value=value,
            tag=self.settings.coinbase_tag(),
            txs=[tx["data"] for tx in txs],
            branch=c.merkle_branch([bytes.fromhex(tx["txid"])[::-1] for tx in txs]),
            # A new block makes older work worthless. Some ASIC firmware also ignores a job
            # without transactions unless it is marked clean.
            clean=new_block or not txs,
        )
        return job

    async def _publish(self, job: Job):
        self.current = job
        self.jobs[job.id] = job
        for old in sorted(self.jobs, key=lambda k: int(k, 16))[:-JOBS_KEPT]:
            del self.jobs[old]
        log.info("Job %s: height %d, %d transactions%s", job.id, job.height, len(job.txs), ", clean" if job.clean else "")
        for listener in self.listeners:
            await listener(job)

    async def run(self):
        """Keeps a current job: a new one at each new block (checked every second), each
        ntime_roll seconds for new transactions and time, and when asked to."""
        last_job_at = 0.0
        while True:
            try:
                info = await self.rpc.call("getblockchaininfo")
                self.chain = info
                best = info["bestblockhash"]
                if info.get("initialblockdownload"):
                    self.error = "The node is still synchronising; mining starts once it has caught up."
                elif (self.current is None or best != self.current.prev_hash or self._refresh.is_set()
                        or time.time() - last_job_at >= self.ntime_roll):
                    self._refresh.clear()
                    await self._publish(await self._make_job())
                    last_job_at = time.time()
                    self.error = None
            except RpcError as e:
                self.error = str(e)
                log.warning("Node: %s", e)
                await asyncio.sleep(4)
            except Exception:
                log.exception("Template update failed")
                self.error = "Block templates cannot be built; the log says why."
                await asyncio.sleep(4)
            try:
                await asyncio.wait_for(self._refresh.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
