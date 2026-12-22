"""Read-only public market ticker & volatility alert provider (`market.quotes@1`).

Fetches delayed public quotes (CoinGecko for crypto symbols like BTC/ETH/SOL,
Yahoo Finance chart endpoint for equities like AAPL/NVDA/SPY) every 30 s.
Emits an `alert` event when `abs(change_pct) >= threshold` so Shortcuts can
display a temporary alert page. Strictly read-only: no trading actions.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

_UA = "Neos75MarketTicker/1.0"
_CRYPTO_MAP = {
    "BTC": ("bitcoin", "Bitcoin"),
    "ETH": ("ethereum", "Ethereum"),
    "SOL": ("solana", "Solana"),
    "DOGE": ("dogecoin", "Dogecoin"),
}


def _http_json(url: str, timeout: float = 6.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(256 * 1024).decode("utf-8", errors="replace"))


def fetch_quote(symbol: str) -> dict:
    """Fetch a single symbol's latest price, 24h/day change %, and mini sparkline."""
    sym = symbol.strip().upper()[:16]
    if sym in _CRYPTO_MAP:
        cid, name = _CRYPTO_MAP[sym]
        data = _http_json(
            f"https://api.coingecko.com/api/v3/simple/price?ids={cid}&vs_currencies=usd&include_24hr_change=true"
        )
        row = data.get(cid) or {}
        price = float(row.get("usd") or 0.0)
        chg = round(float(row.get("usd_24h_change") or 0.0), 2)
        return {"symbol": sym, "name": name, "price": price, "change_pct": chg, "sparkline": []}

    encoded = urllib.parse.quote(sym, safe=".-^=")
    data = _http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=1d&interval=15m")
    res = ((data.get("chart") or {}).get("result") or [None])[0] or {}
    meta = res.get("meta") or {}
    price = float(meta.get("regularMarketPrice") or 0.0)
    prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or price or 1.0)
    chg = round(((price - prev) / prev) * 100.0, 2) if prev else 0.0
    closes = ((((res.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or [])
    spark = [round(float(v), 2) for v in closes if isinstance(v, (int, float))][-24:]
    return {
        "symbol": sym,
        "name": str(meta.get("shortName") or sym)[:24],
        "price": price,
        "change_pct": chg,
        "sparkline": spark,
    }


def apply(ctx):
    index = 0
    history: dict[str, list[float]] = {}
    items: list[dict] = []
    alert_seq = 0

    target = None
    above = set()

    def parse_symbols(opts) -> tuple[list[str], float]:
        raw = str(opts.get("symbols") or "BTC,ETH,NVDA,AAPL")
        syms = [s.strip().upper() for s in raw.split(",") if s.strip()][:6] or ["BTC"]
        try:
            thresh = max(0.5, min(50.0, float(opts.get("threshold") or 5.0)))
        except (TypeError, ValueError):
            thresh = 5.0
        return syms, thresh

    def publish(error: str | None = None, alert: dict | None = None):
        nonlocal index
        if not items:
            ctx.publish({"symbol": "—", "name": "行情盯盘", "price": 0.0, "change_pct": 0.0,
                         "sparkline": [], "items": [], "error": error})
            return
        index = index % len(items)
        cur = items[index]
        payload = {
            "symbol": cur["symbol"],
            "name": cur["name"],
            "price": cur["price"],
            "change_pct": cur["change_pct"],
            "sparkline": cur.get("sparkline") or [],
            "items": [{"symbol": i["symbol"], "price": i["price"], "change_pct": i["change_pct"]} for i in items],
            "error": error,
        }
        if alert is not None:
            payload["alert"] = alert
        ctx.publish(payload)

    def poll():
        nonlocal items, alert_seq, target, index
        opts = ctx.options if ctx.page else ctx.cycle_options
        current = parse_symbols(opts) if opts is not None else None
        if current != target:
            index, items, target = 0, [], current
            above.clear()
            history.clear()
        if current is None:
            publish("请在轮播中保留一个行情页")
            return
        syms, thresh = current
        out: list[dict] = []
        crossings = []
        last_err = None
        for sym in syms:
            try:
                q = ctx.run_io(fetch_quote, sym)
                if q["price"] <= 0:
                    raise ValueError("暂无报价")
                pts = q.get("sparkline") or history.get(sym, [])
                if q["price"] > 0 and not q.get("sparkline"):
                    pts = (pts + [q["price"]])[-24:]
                    history[sym] = pts
                q["sparkline"] = pts
                out.append(q)
                if abs(q["change_pct"]) < thresh:
                    above.discard(sym)
                elif sym not in above:
                    above.add(sym)
                    crossings.append(f"{sym} 异动 {q['change_pct']:+.2f}%")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                last_err = f"{sym}: {exc}"[:80]
        if out:
            items = out
            alert = None
            if crossings:
                alert_seq += 1
                alert = {"id": f"mkt-{alert_seq}", "text": " · ".join(crossings)}
            publish(None, alert)
        else:
            items = []
            publish(last_err or "公开行情接口暂不可达")

    def step(delta: int):
        nonlocal index
        if items:
            index = (index + delta) % len(items)
            publish(None)

    ctx.on_action("prev", lambda _ev: step(-1))
    ctx.on_action("next", lambda _ev: step(1))
    ctx.on_action("refresh", lambda _ev: poll())
    ctx.every(30, poll)
