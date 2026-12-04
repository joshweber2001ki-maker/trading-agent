"""Async Alpaca REST client (trading + market data)."""
import asyncio
import time

import httpx

DATA = "https://data.alpaca.markets"
FEED = "iex"  # free plan; switch to "sip" with the paid data plan
LIVE_PER_MIN = 40   # price checks for open positions; together with the data budget below Alpaca's 200 per minute


class AlpacaError(Exception):
    def __init__(self, status, body, url):
        super().__init__(f"{status} {url}: {str(body)[:300]}")
        self.status, self.body = status, body


class Alpaca:
    def __init__(self, key: str, secret: str, base: str, feed: str = FEED, max_per_min: int = 150):
        self.base = base.rstrip("/")
        if self.base.endswith("/v2"):
            self.base = self.base[:-3]
        self.feed = feed
        self.http = httpx.AsyncClient(
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}, timeout=15
        )
        # Trading and market-data calls have separate limits at Alpaca; keeping two budgets
        # means a burst of data requests can never delay order management.
        # A third, small budget ("live") is reserved for the prices of open positions: a long
        # measurement run that uses up the data budget must not make a stop wait.
        self._stamps = {"trading": [], "data": [], "live": []}
        self._max = {"trading": max_per_min, "data": max_per_min, "live": LIVE_PER_MIN}
        self._locks = {k: asyncio.Lock() for k in self._stamps}

    async def _throttle(self, url, kind=None):
        kind = kind or ("data" if url.startswith(DATA) else "trading")
        async with self._locks[kind]:
            while True:
                t = time.monotonic()
                self._stamps[kind] = [s for s in self._stamps[kind] if t - s < 60]
                if len(self._stamps[kind]) < self._max[kind]:
                    self._stamps[kind].append(t)
                    return
                await asyncio.sleep(0.5)

    async def _req(self, method, url, ok404=False, budget=None, **kw):
        last = None
        for attempt in range(3):
            await self._throttle(url, budget)
            try:
                r = await self.http.request(method, url, **kw)
            except httpx.HTTPError as e:
                last = AlpacaError("network", repr(e), url)
                await asyncio.sleep(1 + attempt)
                continue
            if r.status_code == 404 and ok404:
                return None
            if r.status_code == 429 or r.status_code >= 500:
                last = AlpacaError(r.status_code, r.text, url)
                await asyncio.sleep(1 + 2 * attempt)
                continue
            if r.status_code >= 400:
                raise AlpacaError(r.status_code, r.text, url)
            return r.json() if r.content else None
        raise last

    # ── trading ──────────────────────────────────────────────────────────────
    def _t(self, path):
        return f"{self.base}/v2{path}"

    async def account(self):
        return await self._req("GET", self._t("/account"))

    async def clock(self):
        return await self._req("GET", self._t("/clock"))

    async def calendar(self, day: str, end: str = None):
        return await self._req("GET", self._t("/calendar"), params={"start": day, "end": end or day})

    async def asset(self, symbol):
        return await self._req("GET", self._t(f"/assets/{symbol}"), ok404=True)

    async def assets(self):
        """All active US stocks in one call (a few MB)."""
        return await self._req(
            "GET", self._t("/assets"), params={"status": "active", "asset_class": "us_equity"}, timeout=60
        )

    async def positions(self):
        return await self._req("GET", self._t("/positions"))

    async def position(self, symbol):
        return await self._req("GET", self._t(f"/positions/{symbol}"), ok404=True)

    async def open_orders(self):
        return await self._req("GET", self._t("/orders"), params={"status": "open", "limit": 200})

    async def closed_orders(self, symbol, after):
        """Finished orders (filled, cancelled, ...) of one symbol submitted after `after`, newest first."""
        return await self._req(
            "GET", self._t("/orders"),
            params={"status": "closed", "symbols": symbol, "after": after, "limit": 50, "direction": "desc"},
        ) or []

    async def order(self, order_id):
        return await self._req("GET", self._t(f"/orders/{order_id}"), params={"nested": "true"})

    async def order_by_client_id(self, client_id):
        return await self._req(
            "GET", self._t("/orders:by_client_order_id"),
            params={"client_order_id": client_id, "nested": "true"}, ok404=True,
        )

    async def submit(self, payload: dict):
        return await self._req("POST", self._t("/orders"), json=payload)

    async def cancel(self, order_id):
        try:
            await self._req("DELETE", self._t(f"/orders/{order_id}"), ok404=True)
        except AlpacaError as e:
            if e.status != 422:  # 422 = already filled/cancelled
                raise

    async def cancel_all(self):
        return await self._req("DELETE", self._t("/orders"))

    async def close_position(self, symbol):
        return await self._req("DELETE", self._t(f"/positions/{symbol}"), ok404=True)

    # ── market data ──────────────────────────────────────────────────────────
    async def snapshot(self, symbol):
        return await self._req(
            "GET", f"{DATA}/v2/stocks/{symbol}/snapshot", params={"feed": self.feed}, ok404=True
        )

    async def live_snapshot(self, symbol):
        """The same snapshot from the budget reserved for open positions and entries."""
        return await self._req(
            "GET", f"{DATA}/v2/stocks/{symbol}/snapshot", params={"feed": self.feed}, ok404=True, budget="live"
        )

    async def snapshots(self, symbols):
        if not symbols:
            return {}
        return await self._req(
            "GET", f"{DATA}/v2/stocks/snapshots",
            params={"symbols": ",".join(symbols), "feed": self.feed},
        ) or {}

    async def bars(self, symbol, timeframe, start, end=None, limit=1000):
        params = {"timeframe": timeframe, "start": start, "feed": self.feed, "limit": limit}
        if end:
            params["end"] = end
        d = await self._req("GET", f"{DATA}/v2/stocks/{symbol}/bars", params=params)
        return (d or {}).get("bars") or []

    async def bars_multi(self, symbols, timeframe, start, end, feed=None, adjustment=None):
        """Bars for many symbols in one request (paged). Returns {symbol: [bars]}.

        feed="sip" (the whole market) also works on the free plan as long as `end` is in the past.
        adjustment="split" gives prices that can be compared across a stock split.
        """
        out, tok = {}, None
        if not symbols:
            return out
        while True:
            params = {"symbols": ",".join(symbols), "timeframe": timeframe, "start": start, "end": end,
                      "feed": feed or self.feed, "limit": 10000}
            if adjustment:
                params["adjustment"] = adjustment
            if tok:
                params["page_token"] = tok
            d = await self._req("GET", f"{DATA}/v2/stocks/bars", params=params) or {}
            for sym, bars in (d.get("bars") or {}).items():
                out.setdefault(sym, []).extend(bars)
            tok = d.get("next_page_token")
            if not tok:
                return out

    async def last_bar(self, symbol, start, end, feed="sip"):
        """The newest one-minute bar of one symbol between two times, or None.
        Whole-market data ("sip") is free on the basic plan once it is 15 minutes old."""
        d = await self._req(
            "GET", f"{DATA}/v2/stocks/{symbol}/bars",
            params={"timeframe": "1Min", "start": start, "end": end, "limit": 1, "sort": "desc", "feed": feed},
        ) or {}
        bars = d.get("bars") or []
        return bars[0] if bars else None

    async def trades(self, symbol, start, end, limit=10000, sort="asc", feed="sip"):
        """Individual trades of one symbol between two times, at most `limit` of them.

        Whole-market data ("sip") is free on the basic plan once it is 15 minutes old.
        Returns (trades, truncated): truncated means there were more than `limit`.
        """
        d = await self._req(
            "GET", f"{DATA}/v2/stocks/{symbol}/trades",
            params={"start": start, "end": end, "limit": limit, "sort": sort, "feed": feed},
        ) or {}
        return d.get("trades") or [], bool(d.get("next_page_token"))

    async def quotes(self, symbol, start, end, limit=1, sort="desc", feed="sip"):
        """Best bid and offer of the whole market between two times, newest first by default
        (like the trades: free on the basic plan once 15 minutes old)."""
        d = await self._req(
            "GET", f"{DATA}/v2/stocks/{symbol}/quotes",
            params={"start": start, "end": end, "limit": limit, "sort": sort, "feed": feed},
        ) or {}
        return d.get("quotes") or []

    async def movers(self, top=20):
        return await self._req(
            "GET", f"{DATA}/v1beta1/screener/stocks/movers", params={"top": top}
        ) or {}

    async def most_actives(self, top=20):
        d = await self._req(
            "GET", f"{DATA}/v1beta1/screener/stocks/most-actives", params={"by": "volume", "top": top}
        )
        return (d or {}).get("most_actives") or []

    async def news(self, limit=10, start=None):
        params = {"limit": limit, "sort": "desc"}
        if start:
            params["start"] = start
        d = await self._req("GET", f"{DATA}/v1beta1/news", params=params)
        return (d or {}).get("news") or []
