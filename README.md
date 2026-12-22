# Radiant Solo Pool

A solo mining pool for [Radiant](https://github.com/Radiant-Core/Radiant-Core) (RXD) on your own node: a Stratum v1 server for SHA512/256d miners and a page that shows them. Each miner logs in with its own Radiant address, and a block it finds pays that address the whole reward. It is the app behind the [Radiant Solo Pool for umbrelOS](https://github.com/Radiant-Core/umbrel-app-store), and runs anywhere next to a Radiant Core node.

The stratum handling comes from [radiant-stratum-proxy](https://github.com/Radiant-Core/radiant-stratum-proxy), including what it learned about IceRiver RX0 firmware:

- a share found on the previous job but sent with the new job's id (it keeps the old job's ntime) is matched to the job it belongs to;
- a share sent twice counts once and is not rejected;
- shares down to 40% of the assigned difficulty count, as the RX0 does not filter exactly;
- a job without transactions is always marked clean, which the RX0 needs to start on it;
- vardiff aims at a share every 20 seconds, with the proxy's RX0 tuning.

What is different from the proxy:

- Every connection gets its own coinbase, paying its own address. P2PKH (`1…`) and P2SH (`3…`) addresses are both paid correctly.
- One Python process with one dependency (aiohttp). New blocks are noticed by asking the node every second; there is no ZMQ, database, price lookup or notification service, so the pool makes no connection anywhere but the node.
- Blocks found and the best shares are kept in `pool.json` in the data directory; workers and hashrate start again with the pool.

## Running

```sh
docker run -d -p 54321:54321 -p 3000:3000 -v rxd-pool:/data \
  -e RPC_HOST=radiant-node -e RPC_USER=radiant -e RPC_PASS=change-me \
  ghcr.io/radiant-core/radiant-solo-pool:1.0.0
```

Point miners at `stratum+tcp://HOST:54321` with the username `RXD_ADDRESS.worker`. The password is ignored, except that `d=512` asks for a starting difficulty of 512 (with fixed difficulty on, the difficulty that miner is held at).

| Variable | Default | Meaning |
|---|---|---|
| `RPC_HOST`, `RPC_PORT` | `127.0.0.1`, `7332` | The node's RPC. Radiant Core only answers a host name listed in its `rpcallowhost` (or an IP address) |
| `RPC_USER`, `RPC_PASS` | empty | RPC credentials |
| `NETWORK` | `main` | `main`, `test` or `regtest`; which addresses are accepted |
| `STRATUM_PORT` | `54321` | Port miners connect to |
| `STRATUM_PUBLIC_PORT` | `STRATUM_PORT` | Port the page tells miners to use, if a mapping changes it |
| `WEB_PORT` | `3000` | Port of the page |
| `DATA_DIR` | `/data` | Where `pool.json` and `settings.json` are kept |
| `START_DIFFICULTY` | `256` | Starting difficulty until one is set on the page |
| `FIXED_DIFFICULTY` | `0` | `1` holds miners at the starting difficulty instead of vardiff, until set on the page |
| `MIN_DIFFICULTY` | `0.001` | Lowest difficulty vardiff goes to |
| `NTIME_ROLL` | `120` | Seconds between new jobs within a block, for new transactions and time |
| `MAX_TXS` | `25000` | Most transactions in a job; the rest, and their fees, wait for the next block |
| `TRUSTED_PROXY` | none | Where the proxy in front of the page connects from (host names, or `gateway` for the container's default gateway); only requests from it may change settings |

The page has no login of its own. Run it behind one (umbrelOS puts its login in front of every app) or only on a network you trust. The Settings tab sets the name written into each block's coinbase (`/radiant-solo/NAME/`) the starting difficulty, and whether the difficulty stays fixed at that value (best for an IceRiver RX0); changes apply without a restart.

## Testing

```sh
python -m unittest discover -s tests          # needs aiohttp
```

`tests/regtest_miner.py` is a slow CPU miner for a node on regtest, where almost any hash is a block. It was used to check, against Radiant Core 3.1.2, that blocks with up to 12 transactions, paid to P2PKH and P2SH addresses, with and without version rolling, are accepted.

## Licence

MIT, see [LICENSE](LICENSE). The Inter font in `rxdpool/static/fonts` is under the SIL Open Font License. The pool icon and banner in `rxdpool/static/` (`pool-icon.png`, `pool-banner.jpg`) are Radiant Solo Pool artwork.
