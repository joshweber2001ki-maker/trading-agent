"""What the reader of an announcement should know about the stock, and what the market is doing.

Approved by Josh on 4.12.2026. Until then the model saw the company's name, how much of the stock
is traded per day and how far it usually swings. It did not know what the company is worth, how the
stock has done lately, or whether the price had moved already before the announcement reached the
bot (on 30.11.2026 three filings arrived after the stock had run 5 to 10 %; a takeover at 41 $ was
rated "very large" with the stock already at 40.60 $).

Three things are added to what the model is told beforehand:
1. what the price did before the announcement: against the last close and within the hour before;
2. the size of the company: market value and sales of the last twelve months (Finnhub, free plan);
3. how the stock has done: over 5 trading days, over a month, and against its 52-week high.

And one thing for the trading rule in bot/fast.py: how far the whole market (a fund on the S&P 500)
has moved in the last minutes, so that the bot does not buy into a market that is falling fast.

All of it is free data. Whole-market prices are free once they are 15 minutes old, so before the
open and after the close the newest price here is a quarter of an hour old; during the session the
free feed's own last minute counts when it is newer. None of this may hold up a rating: what is
not there within a moment is left out, and so is everything when the bot is busy.
"""
import asyncio
import time
from datetime import timedelta

from .common import iso, now, parse_ts

FREE_DELAY_MIN = 16     # whole-market prices are free once they are 15 minutes old
YEAR_BARS = 252         # trading days in a year
SAMPLES_PER_DAY = 5     # so many of the day's answers are written to the journal in full, to check them by eye


def trend(bars) -> dict:
    """From completed daily bars, oldest first: the last close and its day, the change over 5 and
    over 21 trading days, and the distance from the highest price of the last year. What the bars
    do not cover is left out."""
    bars = [b for b in bars or [] if b.get("c")]
    if not bars:
        return {}
    close = bars[-1]["c"]
    out = {"close": close, "close_day": str(bars[-1].get("t", ""))[:10]}
    if len(bars) > 5:
        out["chg_5d"] = round((close / bars[-6]["c"] - 1) * 100, 1)
    if len(bars) > 21:
        out["chg_1m"] = round((close / bars[-22]["c"] - 1) * 100, 1)
    year = bars[-YEAR_BARS:]
    if len(year) >= 120:        # half a year at least, or "the year's high" would not mean much
        high = max(b.get("h") or b["c"] for b in year)
        out["off_high"] = round((close / high - 1) * 100, 1)
    return out


def company_size(profile, metric) -> dict:
    """Market value and sales of the last twelve months, in millions of dollars, from Finnhub's
    company profile and key figures. Only what is plainly there. A company from abroad reports its
    sales in its own currency: for it only the market value of the US listing is given."""
    profile, m = profile or {}, (metric or {}).get("metric") or {}
    out = {}
    if profile.get("currency") != "USD":        # no profile, or figures in another currency: say nothing
        return out
    cap = profile.get("marketCapitalization")
    if isinstance(cap, (int, float)) and cap > 0:
        out["market_cap_m"] = round(cap)
    sales = m.get("revenueTTM")
    shares = profile.get("shareOutstanding")
    if not sales and m.get("revenuePerShareTTM") and shares:
        sales = m["revenuePerShareTTM"] * shares
    if isinstance(sales, (int, float)) and sales > 0 and profile.get("country") == "US":
        out["revenue_m"] = round(sales)
    return out


def money(millions) -> str:
    return "$%.1fbn" % (millions / 1000) if millions >= 1000 else "$%.0fm" % millions


def describe(facts: dict):
    """The facts as the lines the model reads, or None if there is nothing to say."""
    lines, size, was = [], [], []
    if facts.get("market_cap_m"):
        size.append("market value about " + money(facts["market_cap_m"]))
    if facts.get("revenue_m"):
        size.append("sales of the last twelve months about " + money(facts["revenue_m"]))
    if facts.get("close"):
        day = " on %s" % facts["close_day"] if facts.get("close_day") else ""
        was.append("last close $%.2f%s" % (facts["close"], day))
    if facts.get("chg_5d") is not None:
        was.append("%+.1f %% over 5 trading days" % facts["chg_5d"])
    if facts.get("chg_1m") is not None:
        was.append("%+.1f %% over a month" % facts["chg_1m"])
    if facts.get("off_high") is not None:
        was.append("at its 52-week high" if facts["off_high"] > -0.5 else "%.1f %% below its 52-week high" % -facts["off_high"])
    if size or was:
        lines.append("About the stock: " + "; ".join(size + was) + ".")
    if facts.get("since_close") is not None:
        line = ("Before this announcement the stock last traded at $%.2f (%d minutes before now): %+.1f %% against that close"
                % (facts["last"], round(facts["last_age_min"]), facts["since_close"]))
        if facts.get("last_hour") is not None:
            line += ", %+.1f %% within the hour before that trade" % facts["last_hour"]
        lines.append(line + ".")
    return "\n".join(lines) or None


class About:
    def __init__(self, api, cfg=None, finnhub=None, journal=None, market_cfg=None):
        self.api, self.cfg, self.fh, self.journal = api, cfg or {}, finnhub, journal
        self.market_cfg = market_cfg or {}
        self.enabled = bool(self.cfg.get("enabled"))
        self.timeout_s = float(self.cfg.get("timeout_s", 1.5))
        self.daily, self.day = {}, None             # stock -> trend, for today
        self.sizes = {}                             # stock -> (when asked, figures)
        self._stamps = []                           # this module's own price requests of the last minute
        self._market = {}                           # live or delayed -> (when asked, move)
        self.samples = 0
        self.stats = {"asked": 0, "with_size": 0, "with_trend": 0, "with_move": 0, "busy": 0}

    def reset_day(self):
        self.stats = {k: 0 for k in self.stats}
        self.samples = 0

    def _room(self, n: int) -> bool:
        """Whether this module may send n more price requests this minute. The price data has one
        budget for the whole bot, and the entry itself needs a price from it: the extras step back."""
        t = time.monotonic()
        self._stamps = [s for s in self._stamps if t - s < 60]
        if len(self._stamps) + n > int(self.cfg.get("max_per_min", 60)):
            return False
        self._stamps += [t] * n
        return True

    async def _trend(self, sym) -> dict:
        today = now().strftime("%Y-%m-%d")
        if today != self.day:
            self.daily, self.day = {}, today
        if sym not in self.daily:
            if not self._room(1):
                self.stats["busy"] += 1
                return {}
            # Completed days only, and nothing newer than the free data allows (just after midnight UTC).
            end = min(now().replace(hour=0, minute=0, second=0, microsecond=0), now() - timedelta(minutes=FREE_DELAY_MIN))
            bars = await self.api.bars_multi([sym], "1Day", iso(end - timedelta(days=380)), iso(end), feed="sip",
                                             adjustment="split")     # or a split would look like a crash
            self.daily[sym] = trend(bars.get(sym) or [])
        return self.daily[sym]

    async def _size(self, sym) -> dict:
        if not self.fh or not self.fh.available:
            return {}
        kept = self.sizes.get(sym)
        if kept and time.time() - kept[0] < float(self.cfg.get("size_ttl_days", 7)) * 86400:
            return kept[1]
        profile, metric = await asyncio.gather(self.fh.get("/stock/profile2", symbol=sym),
                                               self.fh.get("/stock/metric", symbol=sym, metric="all"),
                                               return_exceptions=True)
        if isinstance(profile, Exception):
            return {}
        figures = company_size(profile, None if isinstance(metric, Exception) else metric)
        if not isinstance(metric, Exception):       # half an answer is asked for again next time
            self.sizes[sym] = (time.time(), figures)
        return figures

    async def _last(self, sym, published, phase) -> dict:
        """The last price before the announcement and the one an hour before that, as far as free
        data shows them: {"last", "last_age_min", "hour_before"}, or {} if the stock has not traded."""
        if not self._room(3 if phase == "regular" else 2):
            self.stats["busy"] += 1
            return {}
        end = min(now() - timedelta(minutes=FREE_DELAY_MIN), published)
        bar = await self.api.last_bar(sym, iso(end - timedelta(hours=18)), iso(end))
        if phase == "regular":
            try:
                own = await self.api.last_bar(sym, iso(published - timedelta(minutes=FREE_DELAY_MIN)),
                                              iso(published - timedelta(minutes=1)), feed=getattr(self.api, "feed", "iex"))
            except Exception:
                own = None
            if own and (not bar or parse_ts(own["t"]) > parse_ts(bar["t"])):
                bar = own
        if not bar or not bar.get("c"):
            return {}                   # not traded since the close: nothing has happened yet
        at = parse_ts(bar["t"])
        out = {"last": float(bar["c"]), "last_age_min": round((now() - at).total_seconds() / 60, 1)}
        try:
            before = await self.api.last_bar(sym, iso(at - timedelta(hours=4)), iso(at - timedelta(minutes=60)))
        except Exception:
            before = None
        if before and before.get("c"):
            out["hour_before"] = float(before["c"])
        return out

    async def stock(self, sym, published, phase):
        """(the lines for the model or None, the facts behind them or None). Never raises. The three
        sources are asked at the same time, and each has to answer before the caller gives up
        (timeout_s): one that is slow or down is left out, the others still count."""
        if not self.enabled:
            return None, None
        self.stats["asked"] += 1
        until = time.monotonic() + self.timeout_s * 0.9

        async def part(coro):
            try:
                return await asyncio.wait_for(coro, max(0.05, until - time.monotonic()))
            except Exception:
                return {}
        tr, size, last = await asyncio.gather(part(self._trend(sym)), part(self._size(sym)),
                                              part(self._last(sym, published, phase)))
        facts = {**size, **tr}
        if last and tr.get("close"):    # what the price had done before the announcement
            facts.update(last=last["last"], last_age_min=last["last_age_min"],
                         since_close=round((last["last"] / tr["close"] - 1) * 100, 1))
            if last.get("hour_before"):
                facts["last_hour"] = round((last["last"] / last["hour_before"] - 1) * 100, 1)
        self.stats["with_size"] += bool(size)
        self.stats["with_trend"] += bool(tr)
        self.stats["with_move"] += "since_close" in facts
        text = describe(facts)
        if text and self.journal and self.samples < SAMPLES_PER_DAY:
            self.samples += 1
            self.journal.event("about_sample", symbol=sym, facts=facts, text=text)
        return text, (facts or None)

    async def market(self, phase):
        """How far the whole market has moved in the last minutes: {"symbol", "pct", "minutes",
        "age_min"} or None. During the session from the free feed, live; before the open and after
        the close from whole-market prices, which are then a quarter of an hour old."""
        cfg = self.market_cfg
        if not cfg.get("enabled"):
            return None
        live = phase == "regular"
        kept = self._market.get(live)
        if kept and time.monotonic() - kept[0] < 30:
            return kept[1]
        sym, win = cfg.get("symbol", "SPY"), int(cfg.get("window_min", 30))
        end = now() - (timedelta(0) if live else timedelta(minutes=FREE_DELAY_MIN))
        feed = getattr(self.api, "feed", "iex") if live else "sip"
        newest, earlier = await asyncio.gather(
            self.api.last_bar(sym, iso(end - timedelta(minutes=10)), iso(end), feed=feed),
            self.api.last_bar(sym, iso(end - timedelta(minutes=win + 10)), iso(end - timedelta(minutes=win)), feed=feed))
        move = None
        if newest and earlier and newest.get("c") and earlier.get("c"):
            move = {"symbol": sym, "pct": round((float(newest["c"]) / float(earlier["c"]) - 1) * 100, 2), "minutes": win,
                    "age_min": round((now() - parse_ts(newest["t"])).total_seconds() / 60, 1)}
        self._market[live] = (time.monotonic(), move)
        return move
