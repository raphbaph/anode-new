#!/usr/bin/env python3
"""Build burn/data.json behind the /burn/ dashboard on anode.gg.

Sources (all verifiable):
  * Ethereum JSON-RPC Transfer logs into the burn address. When
    ALCHEMY_ETH_RPC_URL is set, Alchemy is tried first via
    alchemy_getAssetTransfers, then chunked eth_getLogs.
  * Public Ethereum RPCs as a fallback for the same logs.
  * Blockscout v2 token-transfer feed, used only if RPC sources fail.
  * The RSR contract for totalSupply.
  * The SlowerWallet for treasury withdrawal timings.
  * Snapshot hub for the burn gauge vote result.

Classification of a burn transfer:
  * treasury  - sent by the SlowerWallet (the treasury withdrawal path)
  * protocol  - sent by a protocol burn executor (the buyback-and-burn series)
  * other     - dust, tests, unrelated third parties

The gauge rule: under the September 2026 vote the setting chosen was High burn,
under which each 1 RSR burned by the protocol also burns 4 treasury RSR. Any
protocol burn dated after the vote closed should therefore be followed by a
treasury burn of exactly 4x its size. This script measures that.

Usage:  python3 scripts/build_burn_data.py [--offline]
"""

import json
import os
import tempfile
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "burn", "data.json")
CACHE = os.path.join(tempfile.gettempdir(), "anode-burn-cache")

RSR = "0x320623b8e4ff03373931769a31fc52a4e78b5d70"
BURN_ADDR = "0x000000000000000000000000000000000000dEaD"
SLOWER_WALLET = "0x0774dF07205a5E9261771b19afa62B6e757f7eF8"
# The wallet that executes the protocol buyback burns. It receives USDC, swaps it
# for RSR through an intents settler, receives additional RSR from the Safe, and
# sends the sum to the burn address.
BURN_EXECUTOR = "0x870fbd1AC1f5ffaf69217668054857C070216b2d"
TREASURY_SAFE = "0xcbca96091f43c024730a020e57515a18b5dc633b"
# RevenueTraderP1: converts protocol fees and forwards RSR to the Safe and to a
# second distributor. Its inflow is the read on protocol revenue reaching burns.
REVENUE_TRADER = "0x6E20823cA50aA026b99789c8D468a01f8aA3581C"

# The four November 2026 wind-down RFCs, per their authors' own figures.
DEPRECATION = {"dtf_count": 4, "tvl_usd": 268000, "annual_fees_usd": 9350}

# Executors of the protocol buyback-and-burn series.
PROTOCOL_EXECUTORS = {
    "0x870fbd1ac1f5ffaf69217668054857c070216b2d": "Protocol executor",
    "0xcbca96091f43c024730a020e57515a18b5dc633b": "Protocol executor (Safe)",
}

BLOCKSCOUT = "https://eth.blockscout.com/api/v2"
RPC_FALLBACKS = [
    "https://rpc.mevblocker.io",
    "https://cloudflare-eth.com",
    "https://ethereum-rpc.publicnode.com",
    "https://eth.merkle.io",
]
SNAPSHOT = "https://hub.snapshot.org/graphql"

# Transfer(address,address,uint256)
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
BURN_TOPIC = "0x" + BURN_ADDR.lower().replace("0x", "").rjust(64, "0")
# Current RSR token deployment on Ethereum mainnet.
RSR_FROM_BLOCK = 13947046
# Alchemy free-tier eth_getLogs is capped at 10 blocks, so a full history scan
# is only practical when a node accepts a wider window.
MIN_GETLOGS_RANGE = 50
DEFAULT_GETLOGS_RANGE = 2000

METHOD_SELECTORS = {
    "a9059cbb": "transfer",
    "23b872dd": "transferFrom",
    "6a761202": "execTransaction",
    "4f0cb5f3": "completeWithdrawal",
}

GAUGE_MULTIPLE = 4          # High burn
GAUGE_LABEL = "High burn"
TREASURY_TOLERANCE = 5      # wei; rounding in the executor


def get_json(url, tries=4):
    last = None
    for delay in (1, 3, 6, 10)[:tries]:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "anode-rsr-burn-dashboard/1.0", "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read())
        except Exception as e:
            last = e
            time.sleep(delay)
    raise RuntimeError(f"fetch failed {url}: {last}")


def post_json(url, payload, timeout=45):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "anode-rsr-burn-dashboard/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def rpc_label(url):
    """Keep Alchemy credentials out of logs and error messages."""
    if is_alchemy_url(url):
        return "ALCHEMY_ETH_RPC_URL"
    return url


def is_alchemy_url(url):
    host = (url or "").lower()
    return "alchemy.com" in host or "alchemyapi.io" in host


def rpc_urls():
    urls = []
    alchemy = (os.environ.get("ALCHEMY_ETH_RPC_URL") or "").strip()
    if alchemy:
        urls.append(alchemy)
    for url in RPC_FALLBACKS:
        if url not in urls:
            urls.append(url)
    return urls


def rpc_call(url, method, params, tries=4, timeout=45):
    last = None
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for delay in (0, 1, 3, 6)[:tries]:
        if delay:
            time.sleep(delay)
        try:
            d = post_json(url, payload, timeout=timeout)
            if not isinstance(d, dict):
                raise RuntimeError("non-object JSON-RPC response")
            if d.get("error"):
                raise RuntimeError(d["error"])
            if "result" not in d:
                raise RuntimeError("JSON-RPC response missing result")
            return d["result"]
        except Exception as e:
            last = e
            text = str(e).lower()
            if parse_range_limit(e) is not None or "range" in text or "403" in text or "401" in text:
                break
    raise RuntimeError(f"{rpc_label(url)} {method} failed: {last}")


def rpc(method, params):
    last = None
    for url in rpc_urls():
        try:
            return rpc_call(url, method, params)
        except Exception as e:
            last = e
    raise RuntimeError(f"rpc failed: {last}")


def total_supply():
    sel = "0x18160ddd"  # totalSupply()
    res = rpc("eth_call", [{"to": RSR, "data": sel}, "latest"])
    return int(res, 16) / 1e18


def format_ts(unix_ts):
    return datetime.fromtimestamp(int(unix_ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def amount_from_wei(wei):
    return round(float(wei) / 1e18, 6)


def method_from_input(tx_input):
    selector = (tx_input or "0x")[2:10].lower()
    return METHOD_SELECTORS.get(selector) or (selector or None)


def topic_address(topic):
    return "0x" + (topic or "")[-40:].lower()


def parse_log_index(value):
    if value is None or value == "":
        return 0
    if isinstance(value, int):
        return value
    text = str(value)
    if text.startswith("0x"):
        return int(text, 16)
    if text.isdigit():
        return int(text)
    if ":log:" in text:
        tail = text.rsplit(":log:", 1)[-1]
        if tail.isdigit():
            return int(tail)
    return 0


def burn_row(block, ts, sender, amount, tx, method, log_index=0):
    return {
        "block": block,
        "ts": ts,
        "date": (ts or "")[:10],
        "from": (sender or "").lower(),
        "amount": amount,
        "tx": tx,
        "method": method,
        "_log_index": log_index,
    }


def sort_burn_rows(rows):
    # Blockscout lists newest first, so equal timestamps keep the later log first.
    rows.sort(key=lambda r: (r["ts"] or "", r["block"] or 0, -(r.get("_log_index") or 0)))
    for r in rows:
        r.pop("_log_index", None)
    return rows


def parse_range_limit(err):
    text = str(err).lower()
    for marker in ("max range: ", "up to a ", "ranges over ", "limited to 0 - ", "limited to "):
        if marker in text:
            tail = text.split(marker, 1)[1]
            digits = ""
            for ch in tail:
                if ch.isdigit():
                    digits += ch
                elif digits:
                    break
            if digits:
                n = int(digits)
                if "ranges over " in text:
                    return max(n - 1, 1)
                return max(n, 1)
    return None


def fetch_block_timestamp(url, block, cache):
    if block not in cache:
        info = rpc_call(url, "eth_getBlockByNumber", [hex(block), False])
        cache[block] = format_ts(int(info["timestamp"], 16))
    return cache[block]


def fetch_tx_method(url, tx, cache):
    if tx not in cache:
        info = rpc_call(url, "eth_getTransactionByHash", [tx])
        cache[tx] = method_from_input((info or {}).get("input"))
    return cache[tx]


def rows_from_logs(url, logs):
    block_ts = {}
    methods = {}
    rows = []
    for lg in logs:
        if (lg.get("address") or "").lower() != RSR.lower():
            continue
        topics = lg.get("topics") or []
        if len(topics) < 3 or topics[0].lower() != TRANSFER_TOPIC or topics[2].lower() != BURN_TOPIC:
            continue
        block = int(lg["blockNumber"], 16)
        tx = lg["transactionHash"]
        rows.append(
            burn_row(
                block,
                fetch_block_timestamp(url, block, block_ts),
                topic_address(topics[1]),
                amount_from_wei(int(lg.get("data") or "0x0", 16)),
                tx,
                fetch_tx_method(url, tx, methods),
                parse_log_index(lg.get("logIndex")),
            )
        )
    return sort_burn_rows(rows)


def fetch_burn_transfers_alchemy(url):
    """Alchemy Transfers API: one paginated query instead of a full log scan."""
    transfers = []
    page_key = None
    while True:
        params = {
            "fromBlock": "0x0",
            "toBlock": "latest",
            "toAddress": BURN_ADDR,
            "contractAddresses": [RSR],
            "category": ["erc20"],
            "withMetadata": True,
            "excludeZeroValue": False,
            "maxCount": "0x3e8",
            "order": "asc",
        }
        if page_key:
            params["pageKey"] = page_key
        result = rpc_call(url, "alchemy_getAssetTransfers", [params]) or {}
        transfers.extend(result.get("transfers") or [])
        page_key = result.get("pageKey")
        if not page_key:
            break

    block_ts = {}
    methods = {}
    rows = []
    for item in transfers:
        token = ((item.get("rawContract") or {}).get("address") or "").lower()
        if token and token != RSR.lower():
            continue
        if (item.get("to") or "").lower() != BURN_ADDR.lower():
            continue
        raw = (item.get("rawContract") or {}).get("value") or "0x0"
        wei = int(raw, 16) if isinstance(raw, str) else int(raw)
        block = int(item["blockNum"], 16) if isinstance(item.get("blockNum"), str) else int(item["blockNum"])
        tx = item.get("hash")
        ts = None
        meta_ts = ((item.get("metadata") or {}).get("blockTimestamp") or "").strip()
        if meta_ts:
            try:
                parsed = datetime.fromisoformat(meta_ts.replace("Z", "+00:00"))
                ts = parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
            except Exception:
                ts = None
        if not ts:
            ts = fetch_block_timestamp(url, block, block_ts)
        log_index = parse_log_index(item.get("uniqueId"))
        if not log_index:
            log_index = fetch_burn_log_index(url, tx, methods)
        rows.append(
            burn_row(
                block,
                ts,
                item.get("from"),
                amount_from_wei(wei),
                tx,
                fetch_tx_method(url, tx, methods),
                log_index,
            )
        )
    if not rows:
        raise RuntimeError("alchemy_getAssetTransfers returned no RSR burns")
    return sort_burn_rows(rows)


def fetch_burn_log_index(url, tx, cache):
    key = ("log", tx)
    if key not in cache:
        receipt = rpc_call(url, "eth_getTransactionReceipt", [tx]) or {}
        idx = 0
        for lg in receipt.get("logs") or []:
            topics = lg.get("topics") or []
            if (
                (lg.get("address") or "").lower() == RSR.lower()
                and len(topics) >= 3
                and topics[0].lower() == TRANSFER_TOPIC
                and topics[2].lower() == BURN_TOPIC
            ):
                idx = parse_log_index(lg.get("logIndex"))
                break
        cache[key] = idx
    return cache[key]


def fetch_getlogs_chunk(url, start, end):
    last = None
    for attempt, delay in enumerate((0, 1, 2), 1):
        if delay:
            time.sleep(delay)
        try:
            return rpc_call(
                url,
                "eth_getLogs",
                [{
                    "fromBlock": hex(start),
                    "toBlock": hex(end),
                    "address": RSR,
                    "topics": [TRANSFER_TOPIC, None, BURN_TOPIC],
                }],
                tries=1,
                timeout=20,
            ) or []
        except Exception as e:
            last = e
            text = str(e).lower()
            if parse_range_limit(e) is not None or "range" in text or "403" in text or "401" in text:
                raise
            if ("timed out" in text or "timeout" in text) and start != end:
                raise
            if attempt == 3:
                raise
    raise last


def fetch_burn_transfers_getlogs(url):
    """Chunked eth_getLogs scan that shrinks the window when a node rejects the range."""
    latest = int(rpc_call(url, "eth_blockNumber", []), 16)
    start = RSR_FROM_BLOCK
    chunk = DEFAULT_GETLOGS_RANGE
    logs = []
    scanned = 0
    while start <= latest:
        end = min(start + chunk - 1, latest)
        try:
            batch = fetch_getlogs_chunk(url, start, end)
        except Exception as e:
            text = str(e).lower()
            limit = parse_range_limit(e)
            range_like = limit is not None or "range" in text or "too large" in text
            timeout_like = "timed out" in text or "timeout" in text
            if range_like and limit and limit < chunk:
                chunk = limit
                if chunk < MIN_GETLOGS_RANGE and (latest - RSR_FROM_BLOCK) > 100000:
                    raise RuntimeError(
                        f"{rpc_label(url)} eth_getLogs range {chunk} is too small for a history scan"
                    )
                continue
            if (range_like or timeout_like) and chunk > MIN_GETLOGS_RANGE:
                chunk = max(chunk // 2, MIN_GETLOGS_RANGE)
                continue
            raise
        logs.extend(batch)
        scanned += 1
        if scanned == 1 or scanned % 100 == 0 or end == latest:
            print(
                f"  {rpc_label(url)} eth_getLogs {start}-{end} chunk={chunk} burns={len(logs)}",
                file=sys.stderr,
            )
        start = end + 1
    if not logs:
        raise RuntimeError(f"{rpc_label(url)} eth_getLogs returned no RSR burns")
    return rows_from_logs(url, logs)


def fetch_burn_transfers_rpc():
    """RSR Transfer logs into the burn address, preferring Alchemy when configured."""
    errors = []
    for url in rpc_urls():
        if is_alchemy_url(url):
            try:
                rows = fetch_burn_transfers_alchemy(url)
                print(f"  burn transfers from {rpc_label(url)} alchemy_getAssetTransfers: {len(rows)}", file=sys.stderr)
                return rows
            except Exception as e:
                errors.append(f"{rpc_label(url)} alchemy_getAssetTransfers: {e}")
                print(f"warning: {errors[-1]}", file=sys.stderr)
        try:
            rows = fetch_burn_transfers_getlogs(url)
            print(f"  burn transfers from {rpc_label(url)} eth_getLogs: {len(rows)}", file=sys.stderr)
            return rows
        except Exception as e:
            errors.append(f"{rpc_label(url)} eth_getLogs: {e}")
            print(f"warning: {errors[-1]}", file=sys.stderr)
    raise RuntimeError("rpc burn transfer fetch failed: " + "; ".join(errors))


def fetch_burn_transfers_blockscout():
    """All RSR transfers into the burn address, from Blockscout."""
    url = f"{BLOCKSCOUT}/addresses/{BURN_ADDR}/token-transfers?token={RSR}"
    d = get_json(url)
    if d.get("next_page_params"):
        raise RuntimeError("unexpected pagination on burn transfers; extend the fetcher")
    rows = []
    for i in d.get("items") or []:
        sender = ((i.get("from") or {}).get("hash") or "").lower()
        rows.append(
            {
                "block": i.get("block_number"),
                "ts": i.get("timestamp"),
                "date": (i.get("timestamp") or "")[:10],
                "from": sender,
                "amount": round(float(i.get("total", {}).get("value", "0")) / 1e18, 6),
                "tx": i.get("transaction_hash"),
                "method": i.get("method"),
            }
        )
    rows.sort(key=lambda r: (r["ts"] or "", r["block"] or 0))
    if not rows:
        raise RuntimeError("blockscout returned no RSR burns")
    return rows


def fetch_burn_transfers():
    """All RSR transfers into the burn address."""
    errors = []
    try:
        return fetch_burn_transfers_rpc()
    except Exception as e:
        errors.append(str(e))
        print(f"warning: RPC burn transfer fetch failed ({e}); trying Blockscout", file=sys.stderr)
    try:
        rows = fetch_burn_transfers_blockscout()
        print(f"  burn transfers from Blockscout: {len(rows)}", file=sys.stderr)
        return rows
    except Exception as e:
        errors.append(f"blockscout: {e}")
    raise RuntimeError("all burn transfer sources failed: " + "; ".join(errors))


def classify(rows):
    for r in rows:
        if r["from"] == SLOWER_WALLET.lower():
            r["kind"] = "treasury"
            r["sender_label"] = "Treasury (SlowerWallet)"
        elif r["from"] in PROTOCOL_EXECUTORS:
            r["kind"] = "protocol"
            r["sender_label"] = PROTOCOL_EXECUTORS[r["from"]]
        else:
            r["kind"] = "other"
            r["sender_label"] = "Other / dust"
    return rows


def fetch_gauge_vote():
    q = """
    { proposals(first: 12, where: {space_in: ["reserveprotocol.eth"]}, orderBy: "created", orderDirection: desc) {
        id title state created end choices scores votes } }
    """
    try:
        d = post_json(SNAPSHOT, {"query": q})
        for p in (d.get("data") or {}).get("proposals") or []:
            if "Burn Gauge Setting" in (p.get("title") or ""):
                scores = dict(zip(p.get("choices") or [], p.get("scores") or []))
                ranked = sorted(scores.items(), key=lambda kv: -kv[1])
                return {
                    "title": p["title"],
                    "id": p.get("id"),
                    "votes": p.get("votes"),
                    "opened": datetime.fromtimestamp(p["created"], tz=timezone.utc).strftime("%Y-%m-%d"),
                    "closed": datetime.fromtimestamp(p["end"], tz=timezone.utc).strftime("%Y-%m-%d"),
                    "scores": {k: round(v) for k, v in scores.items()},
                    "winner": ranked[0][0] if ranked else None,
                    "winner_share": round(100 * ranked[0][1] / sum(scores.values()), 2) if ranked and sum(scores.values()) else None,
                }
    except Exception as e:
        print(f"warning: snapshot fetch failed ({e}); gauge setting taken from the on-chain ratio", file=sys.stderr)
    return None


def fetch_executor_flows(max_pages=30):
    """Every token transfer touching the burn executor, fully paginated."""
    import urllib.parse

    rows = []
    params = {}
    for _ in range(max_pages):
        url = f"{BLOCKSCOUT}/addresses/{BURN_EXECUTOR}/token-transfers"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        d = get_json(url)
        rows.extend(d.get("items") or [])
        params = d.get("next_page_params") or {}
        if not params:
            break
        time.sleep(0.4)
    return rows


def decompose_burns(burns, flows):
    """Split each protocol burn into market-bought RSR and Safe-contributed RSR.

    A burn reconciles when bought + safe equals the amount sent to the burn
    address to within a wei. Older burns do not always reconcile because the
    funding transfer predates the window this feed exposes, so they are left
    unlabelled rather than guessed at.
    """
    from collections import defaultdict

    by = defaultdict(lambda: defaultdict(float))
    usdc_sources = defaultdict(float)
    for i in flows:
        tok = i.get("token") or {}
        sym = (tok.get("symbol") or "").upper()
        try:
            dec = int(tok.get("decimals") or 18)
            amt = int(i.get("total", {}).get("value", "0")) / 10 ** dec
        except Exception:
            continue
        frm = ((i.get("from") or {}).get("hash") or "").lower()
        to = ((i.get("to") or {}).get("hash") or "").lower()
        date = (i.get("timestamp") or "")[:10]
        if not date:
            continue
        ex = BURN_EXECUTOR.lower()
        if sym == "RSR" and to == BURN_ADDR.lower():
            by[date]["burned"] += amt
        elif sym == "RSR" and to == ex:
            if frm == TREASURY_SAFE:
                by[date]["safe"] += amt
            elif amt > 1000:
                by[date]["bought"] += amt
        elif sym == "USDC" and frm == ex:
            by[date]["usdc"] += amt
        elif sym == "USDC" and to == ex:
            usdc_sources[frm] += amt

    reconciled = 0
    tot = defaultdict(float)
    for b in burns:
        if b["kind"] != "protocol":
            continue
        d = by.get(b["date"])
        b["decomposed"] = False
        if not d:
            continue
        bought, safe = d["bought"], d["safe"]
        if abs(bought + safe - b["amount"]) < 1 and bought + safe > 0:
            b["bought"] = round(bought, 6)
            b["safe"] = round(safe, 6)
            b["usdc"] = round(d["usdc"], 2)
            b["decomposed"] = True
            reconciled += 1
            for k in ("burned", "bought", "safe", "usdc"):
                tot[k] += d[k]

    sources = [
        {"address": a, "usdc": round(v, 2)}
        for a, v in sorted(usdc_sources.items(), key=lambda kv: -kv[1])[:5]
        if v > 0
    ]
    return {
        "reconciled_burns": reconciled,
        "totals": {k: round(v, 6) for k, v in tot.items()},
        "safe_share_pct": round(100 * tot["safe"] / tot["burned"], 2) if tot["burned"] else None,
        "avg_buy_price": round(tot["usdc"] / tot["bought"], 8) if tot["bought"] else None,
        "usdc_sources": sources,
    }


def fetch_revenue_leg(max_pages=24):
    """Monthly RSR sent into the RevenueTrader, the leg that collapsed in July.

    The trader forwards RSR to the treasury Safe and to a second distributor, so
    the inflow is the cleanest read on how much protocol revenue is reaching the
    burn path in RSR form.
    """
    import urllib.parse
    from collections import defaultdict

    rows = []
    params = {}
    for _ in range(max_pages):
        url = f"{BLOCKSCOUT}/addresses/{REVENUE_TRADER}/token-transfers"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        d = get_json(url)
        rows.extend(d.get("items") or [])
        params = d.get("next_page_params") or {}
        if not params:
            break
        time.sleep(0.4)

    monthly = defaultdict(float)
    for i in rows:
        tok = i.get("token") or {}
        if (tok.get("symbol") or "").upper() != "RSR":
            continue
        to = ((i.get("to") or {}).get("hash") or "").lower()
        if to != REVENUE_TRADER.lower():
            continue
        try:
            amt = int(i.get("total", {}).get("value", "0")) / 1e18
        except Exception:
            continue
        m = (i.get("timestamp") or "")[:7]
        if m:
            monthly[m] += amt
    return dict(monthly)


def fetch_price_monthly():
    """Average RSR price per month, for converting the RSR leg to dollars."""
    from datetime import datetime, timezone

    try:
        req = urllib.request.Request(
            "https://api.coingecko.com/api/v3/coins/reserve-rights-token/market_chart"
            "?vs_currency=usd&days=365&interval=daily",
            headers={"User-Agent": "anode-rsr-burn-dashboard/1.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=45) as r:
            d = json.loads(r.read())
        buckets = {}
        for ts, p in d.get("prices") or []:
            m = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m")
            buckets.setdefault(m, []).append(p)
        return {m: round(sum(v) / len(v), 8) for m, v in sorted(buckets.items())}
    except Exception as e:
        print(f"warning: price fetch failed ({e})", file=sys.stderr)
        return {}


def build_revenue(burns, leg, prices):
    """Monthly revenue reaching the burn path, plus the deprecation comparison."""
    usdc_by_month = {}
    for b in burns:
        if b["kind"] == "protocol" and b.get("decomposed"):
            usdc_by_month[b["date"][:7]] = usdc_by_month.get(b["date"][:7], 0) + (b.get("usdc") or 0)

    months = sorted(m for m in leg if m >= "2026-01")
    rows = []
    for m in months:
        px = prices.get(m)
        leg_rsr = leg[m]
        rows.append({
            "month": m,
            "rsr_leg": round(leg_rsr, 6),
            "rsr_leg_usd": round(leg_rsr * px, 2) if px else None,
            "usdc_buys": round(usdc_by_month.get(m, 0), 2),
            "price": px,
        })

    # the collapse: compare the run before July with the run after
    early = [r["rsr_leg_usd"] for r in rows if r["month"] in ("2026-03", "2026-04", "2026-05", "2026-06") and r["rsr_leg_usd"]]
    late = [r["rsr_leg_usd"] for r in rows if r["month"] in ("2026-08", "2026-09", "2026-10", "2026-11") and r["rsr_leg_usd"]]
    avg_early = round(sum(early) / len(early), 2) if early else None
    avg_late = round(sum(late) / len(late), 2) if late else None
    drop = round(avg_early - avg_late, 2) if (avg_early and avg_late) else None

    dep = DEPRECATION
    monthly_fees = round(dep["annual_fees_usd"] / 12, 2)
    share = round(100 * monthly_fees / drop, 2) if drop else None

    return {
        "trader": REVENUE_TRADER,
        "monthly": rows,
        "leg_avg_usd_pre": avg_early,
        "leg_avg_usd_post": avg_late,
        "leg_drop_usd": drop,
        "deprecation": {
            "dtf_count": dep["dtf_count"],
            "tvl_usd": dep["tvl_usd"],
            "annual_fees_usd": dep["annual_fees_usd"],
            "monthly_fees_usd": monthly_fees,
            "share_of_drop_pct": share,
        },
    }


def treasury_timings():
    """Initiation and completion dates for the treasury withdrawals."""
    try:
        d = get_json(f"{BLOCKSCOUT}/addresses/{SLOWER_WALLET}/logs")
    except Exception:
        return {}
    out = {}
    for it in d.get("items") or []:
        dec = it.get("decoded") or {}
        name = (dec.get("method_call") or "").split("(")[0]
        params = {p["name"]: p["value"] for p in dec.get("parameters") or []}
        if name == "WithdrawalInitiated":
            out.setdefault(str(params.get("nonce")), {})["initiated"] = (it.get("block_timestamp") or "")[:10]
        elif name == "WithdrawalCompleted":
            out.setdefault(str(params.get("nonce")), {})["completed"] = (it.get("block_timestamp") or "")[:10]
    return out


def build_compliance(burns, policy_start):
    """Pair each post-policy protocol burn with the treasury burn it implies."""
    proto = [b for b in burns if b["kind"] == "protocol" and b["date"] >= policy_start]
    treas = [b for b in burns if b["kind"] == "treasury"]

    used = set()
    rows = []
    for p in proto:
        expected = p["amount"] * GAUGE_MULTIPLE
        match = None
        for i, t in enumerate(treas):
            if i in used:
                continue
            if abs(t["amount"] - expected) <= TREASURY_TOLERANCE:
                match = (i, t)
                break
        row = {
            "protocol_date": p["date"],
            "protocol_amount": p["amount"],
            "protocol_tx": p["tx"],
            "expected_treasury": round(expected, 6),
            "actual_treasury": None,
            "treasury_date": None,
            "treasury_tx": None,
            "delta": None,
            "days_protocol_to_treasury": None,
            "status": "missing",
        }
        if match:
            i, t = match
            used.add(i)
            row.update(
                actual_treasury=t["amount"],
                treasury_date=t["date"],
                treasury_tx=t["tx"],
                delta=round(t["amount"] - expected, 6),
                days_protocol_to_treasury=(
                    datetime.fromisoformat(t["date"]) - datetime.fromisoformat(p["date"])
                ).days,
                status="executed",
            )
        rows.append(row)
    return rows


def cadence(burns):
    """Median gap in days across the protocol burn series (last 12 months)."""
    proto = [b for b in burns if b["kind"] == "protocol"]
    dated = sorted(datetime.fromisoformat(b["date"]) for b in proto if b.get("date"))
    if len(dated) < 3:
        return None, None
    gaps = [(b - a).days for a, b in zip(dated, dated[1:]) if (b - a).days > 7]
    if not gaps:
        return None, None
    med = statistics.median(gaps)
    return med, (dated[-1] + timedelta_days(med)).strftime("%Y-%m-%d")


def timedelta_days(n):
    from datetime import timedelta

    return timedelta(days=n)


def main():
    offline = "--offline" in sys.argv
    os.makedirs(CACHE, exist_ok=True)

    if offline and os.path.exists(os.path.join(CACHE, "burns.json")):
        burns = json.load(open(os.path.join(CACHE, "burns.json")))
    else:
        try:
            burns = classify(fetch_burn_transfers())
        except Exception as e:
            print(f"error: could not refresh burn transfers ({e})", file=sys.stderr)
            if os.path.exists(OUT):
                print(f"preserving existing {OUT}; leaving it unchanged", file=sys.stderr)
            else:
                print(f"{OUT} is missing and could not be rebuilt", file=sys.stderr)
            sys.exit(1)
        json.dump(burns, open(os.path.join(CACHE, "burns.json"), "w"), indent=1)

    gau = fetch_gauge_vote()
    policy_start = gau["closed"] if gau else "2026-09-25"

    # Decompose protocol burns into market purchase and Safe contribution.
    decomp = {"reconciled_burns": 0, "totals": {}, "safe_share_pct": None,
              "avg_buy_price": None, "usdc_sources": []}
    try:
        flows = fetch_executor_flows()
        decomp = decompose_burns(burns, flows)
        print(f"  decomposed {decomp['reconciled_burns']} protocol burns", file=sys.stderr)
    except Exception as e:
        print(f"warning: executor decomposition failed ({e})", file=sys.stderr)

    timings = treasury_timings()
    for b in burns:
        if b["kind"] == "treasury":
            b["timing"] = {k: v for k, v in timings.items() if v.get("completed") == b["date"]} or None

    # Revenue context: the RSR leg that feeds the burn path, and what deprecation costs.
    revenue = {"monthly": [], "deprecation": {}}
    try:
        leg = fetch_revenue_leg()
        prices = fetch_price_monthly()
        revenue = build_revenue(burns, leg, prices)
        print(f"  revenue leg months: {len(revenue['monthly'])}", file=sys.stderr)
    except Exception as e:
        print(f"warning: revenue leg failed ({e})", file=sys.stderr)

    compliance = build_compliance(burns, policy_start)
    med_gap, next_expected = cadence(burns)

    totals = {
        "all": round(sum(b["amount"] for b in burns), 6),
        "protocol": round(sum(b["amount"] for b in burns if b["kind"] == "protocol"), 6),
        "treasury": round(sum(b["amount"] for b in burns if b["kind"] == "treasury"), 6),
        "other": round(sum(b["amount"] for b in burns if b["kind"] == "other"), 6),
    }
    supply = total_supply()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    proto_after = [b for b in burns if b["kind"] == "protocol" and b["date"] >= policy_start]
    expected_since = sum(b["amount"] for b in proto_after) * GAUGE_MULTIPLE
    actual_since = sum(b["amount"] for b in burns if b["kind"] == "treasury" and b["date"] >= policy_start)
    last_proto = max((b["date"] for b in burns if b["kind"] == "protocol"), default=None)
    overdue_days = None
    if next_expected and today > next_expected:
        overdue_days = (datetime.fromisoformat(today) - datetime.fromisoformat(next_expected)).days

    data = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "token": {
            "symbol": "RSR",
            "address": RSR,
            "chain": "Ethereum mainnet",
            "decimals": 18,
            "total_supply": round(supply, 2),
            "burn_address": BURN_ADDR,
        },
        "gauge": {
            "label": GAUGE_LABEL,
            "multiple": GAUGE_MULTIPLE,
            "policy_start": policy_start,
            "rule": "Each 1 RSR burned by the protocol also burns 4 treasury RSR",
            "vote": gau,
            "reset": "Quarterly, after the quarterly report and community call",
        },
        "totals": totals,
        "supply": {
            "burned_pct_of_total": round(100 * totals["all"] / supply, 4) if supply else None,
            "burned_pct_ex_treasury": round(100 * totals["protocol"] / supply, 4) if supply else None,
        },
        "policy": {
            "expected_treasury_since_start": round(expected_since, 6),
            "actual_treasury_since_start": round(actual_since, 6),
            "shortfall": round(expected_since - actual_since, 6),
            "compliance_pct": round(100 * actual_since / expected_since, 2) if expected_since else None,
            "protocol_burns_since_start": len(proto_after),
            "treasury_burns_since_start": len([b for b in burns if b["kind"] == "treasury" and b["date"] >= policy_start]),
        },
        "cadence": {
            "median_gap_days": med_gap,
            "last_protocol_burn": last_proto,
            "next_expected": next_expected,
            "overdue_days": overdue_days,
        },
        "compliance": compliance,
        "decomposition": decomp,
        "revenue": revenue,
        "burns": burns,
    }
    json.dump(data, open(OUT, "w"), indent=1)
    print(f"wrote {OUT}")
    print(f"  total burned      {totals['all']:,.0f} RSR")
    print(f"  protocol          {totals['protocol']:,.0f} RSR")
    print(f"  treasury          {totals['treasury']:,.0f} RSR")
    print(f"  expected/actual   {expected_since:,.0f} / {actual_since:,.0f} RSR")
    print(f"  next burn expected {next_expected} (overdue {overdue_days}d)")


if __name__ == "__main__":
    main()
