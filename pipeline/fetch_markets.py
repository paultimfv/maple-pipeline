"""SYRUP and syrup pool token markets, read from Ethereum.

- syrup_staked: stSYRUP's SYRUP balance and SYRUP total supply, one row a day (eth_call).
- token_holders: the top holders of SYRUP, syrupUSDC and syrupUSDT today, with each address's public name tag
  and a type (staking, treasury, exchange, DEX, lending, bridge, contract, wallet). Holder lists come from the
  Ethereum Blockscout index of the chain (balances are the tokens' own balanceOf); no analytics provider.
- syrup_venues: where SYRUP trades, one snapshot a day (rewritten each run): spot books from CoinGecko tickers
  (24h volume, cost to move the price 2% up / down, bid-ask spread), perpetuals from CoinGecko derivatives
  (open interest, 24h volume, funding rate in % per period as CoinGecko reports it) and DEX pools from
  GeckoTerminal (liquidity). Binance and Bybit block US servers, so their figures come through CoinGecko.
"""
import time, datetime as dt, re, requests
from common import db, w3

SYRUP = "0x643c4e15d7d62ad0abec4a9bd4b001aa3ef52d66"
STSYRUP = "0xc7e8b36e0766d9b04c93de68a9d47dd11f260b45"
TOKENS = {  # token -> (address, decimals)
    "SYRUP": (SYRUP, 18),
    "syrupUSDC": ("0x80ac24aa929eaf5013f6436cda2a7ba190f5cc0b", 6),
    "syrupUSDT": ("0x356b8d89c1e1239cbbb9de4815c39a1474d5ba7d", 6),
}
MAPLE = {STSYRUP: "staking", "0xa9466eabd096449d650d5aeb0dd3da6f52fd0b19": "treasury"}
BS = "https://eth.blockscout.com/api/v2"

# name tag -> type; first match wins
KINDS = [
    (r"stsyrup|staked syrup|staking", "staking"),
    (r"maple|syrup strategic|treasury", "treasury"),
    (r"lockreleasetokenpool|ccip|bridge|layerzero|oft|wormhole|portal", "bridge"),
    (r"safeproxy|gnosis|multisig", "multisig"),
    (r"binance|coinbase|kraken|okx|bybit|gate|kucoin|mexc|bitget|bitvavo|htx|huobi|upbit|bithumb|crypto\.com|falcon|coinspot|bingx|wintermute|cumberland", "exchange"),
    (r"uniswap|curve|balancer|arrakis|poolmanager|aerodrome|velodrome|fluid|\bamm\b", "dex"),
    (r"morpho|spark|almproxy|aave|^a[a-z]{2,4}syrup|euler|pendle|kamino|vault|silo|compound", "lending"),
]
GENERIC = re.compile(r"proxy|^$", re.I)

def token_name(addr):
    """ERC-20 name() of a contract holder, for proxies Blockscout only knows by their proxy type (e.g. an Aave aToken)."""
    try:
        raw = w3("ethereum").eth.call({"to": w3("ethereum").to_checksum_address(addr), "data": "0x06fdde03"})
        n = int.from_bytes(raw[32:64], "big"); return raw[64:64 + n].decode("utf-8", "ignore") or None
    except Exception:
        return None

def call(to, sig, *args):
    sel = w3("ethereum").keccak(text=sig)[:4].hex().removeprefix("0x")
    data = "0x" + sel + "".join(a.lower().removeprefix("0x").rjust(64, "0") for a in args)
    return int(w3("ethereum").eth.call({"to": w3("ethereum").to_checksum_address(to), "data": data}).hex(), 16)

def kind_of(addr, name, is_contract):
    if addr in MAPLE: return MAPLE[addr]
    n = (name or "").lower()
    for pat, k in KINDS:
        if re.search(pat, n): return k
    return "contract" if is_contract else "wallet"

UA = {"User-Agent": "maple-pipeline"}

def derivatives():
    """All CoinGecko perp tickers. The endpoint is paginated (250 a page, by volume), so SYRUP is several pages in."""
    out = []
    for page in range(1, 60):
        for wait in (0, 20, 40, 60, 90):
            time.sleep(wait or 2)
            r = requests.get("https://api.coingecko.com/api/v3/derivatives", params={"per_page": 250, "page": page}, headers=UA, timeout=120)
            if r.status_code != 429: break
        d = r.json()
        if not isinstance(d, list): raise RuntimeError(f"derivatives page {page}: {str(d)[:120]}")
        if not d: break
        out += d
    return out

def venues(conn, day):
    rows = []
    t = requests.get("https://api.coingecko.com/api/v3/coins/syrup/tickers", params={"depth": "true", "order": "volume_desc"}, headers=UA, timeout=60).json()
    for x in t.get("tickers", []):
        if x.get("is_anomaly") or x.get("is_stale") or not x["base"].upper().startswith(("SYRUP", "0X643C")): continue
        pair = f"SYRUP/{x['target']}" if len(x["target"]) < 12 else "SYRUP/ETH"
        rows.append((day, x["market"]["name"], pair, "spot", x["converted_volume"]["usd"], x.get("cost_to_move_up_usd"),
                     x.get("cost_to_move_down_usd"), x.get("bid_ask_spread_percentage"), None, None, None))
    # The full derivatives list takes ~15 min to page through on the free API: fetch it once a day, keep it for the rest of the day.
    perps = conn.execute("SELECT * FROM syrup_venues WHERE day=%s AND kind='perp'", (day,)).fetchall()
    if perps: rows += [tuple(r) for r in perps]
    else:
        for x in derivatives():
            if (x.get("index_id") or "").upper() != "SYRUP" or not x.get("open_interest"): continue
            rows.append((day, x["market"], x["symbol"], "perp", x.get("volume_24h"), None, None, x.get("spread"),
                         x["open_interest"], x.get("funding_rate"), None))
    g = requests.get(f"https://api.geckoterminal.com/api/v2/networks/eth/tokens/{SYRUP}/pools", headers=UA, timeout=60).json()
    for x in g.get("data", []):
        a = x["attributes"]; liq = float(a.get("reserve_in_usd") or 0)
        if liq < 1000: continue
        rows.append((day, x["relationships"]["dex"]["data"]["id"], a["name"], "pool", float(a["volume_usd"]["h24"] or 0), None, None, None, None, None, liq))
    keep = {}
    for r in rows: keep[r[1:4]] = r   # one row per venue/pair/kind
    conn.execute("DELETE FROM syrup_venues WHERE day=%s", (day,))
    conn.cursor().executemany("INSERT INTO syrup_venues VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", list(keep.values()))
    print(f"syrup_venues {day}: {len(keep)} rows")

def main():
    conn = db(); day = dt.datetime.now(dt.timezone.utc).date()
    staked = call(SYRUP, "balanceOf(address)", STSYRUP) / 1e18
    supply = call(SYRUP, "totalSupply()") / 1e18
    conn.execute("""INSERT INTO syrup_staked VALUES (%s,%s,%s) ON CONFLICT (day) DO UPDATE
                    SET staked=EXCLUDED.staked, total_supply=EXCLUDED.total_supply""", (day, staked, supply))
    print(f"syrup_staked {day}: {staked/1e6:,.1f}M of {supply/1e6:,.1f}M")
    try:
        venues(conn, day); conn.commit()
    except Exception as e:
        conn.rollback(); print(f"syrup_venues skipped: {e}")
    for token, (addr, dec) in TOKENS.items():
        r = requests.get(f"{BS}/tokens/{addr}/holders", timeout=60).json()
        if not isinstance(r, dict) or not r.get("items"):   # Blockscout sometimes answers with an error string
            print(f"token_holders {token}: skipped (bad response: {str(r)[:80]})"); continue
        rows = []
        for i, h in enumerate(r.get("items", [])[:50]):
            a = h["address"]; ha = a["hash"].lower()
            tags = (a.get("metadata") or {}).get("tags") or []
            name = (tags[0].get("name") if tags else None) or a.get("name")
            if a.get("is_contract") and GENERIC.search(name or "") and not re.search(r"safe", name or "", re.I):
                name = token_name(ha) or name
            rows.append((day, token, i + 1, ha, int(h["value"]) / 10 ** dec, name, kind_of(ha, name, a.get("is_contract"))))
        conn.execute("DELETE FROM token_holders WHERE day=%s AND token=%s", (day, token))
        conn.cursor().executemany("INSERT INTO token_holders VALUES (%s,%s,%s,%s,%s,%s,%s)", rows)
        print(f"token_holders {token}: {len(rows)}")
    conn.commit()

if __name__ == "__main__":
    main()
