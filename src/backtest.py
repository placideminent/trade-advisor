"""일별 신호 백테스트. 지정일 이후 시세는 쓰지 않는다."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd

from .analysis import analyze
from .data import (
    fetch_intraday_range,
    fetch_ohlcv,
    resample_4h,
    resample_12h,
    reset_yahoo_gate,
    to_market_wall,
)
from .universe import BAR_NAMES, INTRA_TIMEFRAMES
from .signals import REPEAT_BUY_DAYS, REPEAT_BUY_TOL, _daily_closes, period_return, recommend

DEFAULT_SIM = {
    "buy_weak": 10,
    "buy_mid": 20,
    "buy_strong": 30,
    "share_cut": 100,
    "sell_weak_pct": 2,
    "sell_mid_pct": 5,
    "sell_strong_pct": 10,
    "sell_weak_qty": 2,
    "sell_mid_qty": 4,
    "sell_strong_qty": 6,
}
LEGACY_DEFAULT_SIM = {
    "buy_weak": 5,
    "buy_mid": 10,
    "buy_strong": 15,
    "share_cut": 30,
    "sell_weak_pct": 10,
    "sell_mid_pct": 20,
    "sell_strong_pct": 30,
    "sell_weak_qty": 3,
    "sell_mid_qty": 5,
    "sell_strong_qty": 10,
}
SIM_QTY_KEYS = (
    "buy_weak",
    "buy_mid",
    "buy_strong",
    "share_cut",
    "sell_weak_qty",
    "sell_mid_qty",
    "sell_strong_qty",
)


def normalize_sim(raw: dict | None) -> dict:
    data = dict(DEFAULT_SIM)
    if not isinstance(raw, dict):
        return data
    for key, default in DEFAULT_SIM.items():
        if key not in raw:
            continue
        try:
            if key in SIM_QTY_KEYS:
                data[key] = round(max(0.0, float(raw[key])), 5)
            else:
                data[key] = max(0, min(100, int(raw[key])))
        except (TypeError, ValueError):
            data[key] = default
    return data


def _sim_same(a: dict, b: dict) -> bool:
    left = normalize_sim(a)
    right = normalize_sim(b)
    for key in DEFAULT_SIM:
        if key in SIM_QTY_KEYS:
            if abs(float(left[key]) - float(right[key])) > 1e-9:
                return False
        elif int(left[key]) != int(right[key]):
            return False
    return True


def migrate_sim_defaults(raw: dict | None) -> dict:
    """예전에 저장만 된 기본값(5/10/15…)은 새 기본값으로 올린다. 직접 바꾼 값은 유지."""
    data = normalize_sim(raw)
    if _sim_same(data, LEGACY_DEFAULT_SIM):
        return dict(DEFAULT_SIM)
    if isinstance(raw, dict) and raw and all(float(data.get(k) or 0) == 0 for k in DEFAULT_SIM):
        return dict(DEFAULT_SIM)
    return data

BUY_ACTIONS = ("약한 매수", "매수", "강한 매수")
SELL_ACTIONS = ("약한 매도", "매도", "강한 매도")


@dataclass
class BacktestResult:
    name: str
    ticker: str
    start: date
    end: date
    lookback_label: str
    market: str = ""
    last_px: float = 0.0
    shares: float = 0.0
    avg: float = 0.0
    realized: float = 0.0
    m2m: float = 0.0
    m2m_pct: float = 0.0
    days: int = 0
    counts: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    signals: list = field(default_factory=list)
    chart_df: pd.DataFrame | None = None
    error: str | None = None
    invested: float = 0.0
    daily: list = field(default_factory=list)
    repeat_buys_hidden: int = 0


def _window(df: pd.DataFrame, as_of: date, days: int) -> pd.DataFrame:
    cutoff = pd.Timestamp(as_of) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    start = pd.Timestamp(as_of) - pd.Timedelta(days=days)
    idx = df.index
    if getattr(idx, "tz", None) is not None:
        cutoff = cutoff.tz_localize(idx.tz) if cutoff.tzinfo is None else cutoff.tz_convert(idx.tz)
        start = start.tz_localize(idx.tz) if start.tzinfo is None else start.tz_convert(idx.tz)
    return df.loc[(df.index >= start) & (df.index <= cutoff)].copy()


def _qty_maps(sim: dict) -> tuple[dict, dict, dict, float]:
    buy = {
        "약한 매수": float(sim["buy_weak"]),
        "매수": float(sim["buy_mid"]),
        "강한 매수": float(sim["buy_strong"]),
    }
    sell_pct = {
        "약한 매도": int(sim["sell_weak_pct"]) / 100.0,
        "매도": int(sim["sell_mid_pct"]) / 100.0,
        "강한 매도": int(sim["sell_strong_pct"]) / 100.0,
    }
    sell_fixed = {
        "약한 매도": float(sim["sell_weak_qty"]),
        "매도": float(sim["sell_mid_qty"]),
        "강한 매도": float(sim["sell_strong_qty"]),
    }
    return buy, sell_pct, sell_fixed, float(sim["share_cut"])


def _lot(market: str) -> float:
    return 0.00001 if str(market or "").upper() == "CRYPTO" else 1.0


def _floor_lot(qty: float, lot: float) -> float:
    if qty <= 0:
        return 0.0
    if lot >= 1:
        return float(int(qty))
    n = int(qty / lot + 1e-12)
    return round(n * lot, 5)


def _sell_qty(action: str, shares: float, share_cut: float, sell_pct: dict, sell_fixed: dict, lot: float = 1.0) -> float:
    if shares <= 0 or action not in sell_pct:
        return 0.0
    if shares < share_cut:
        qty = min(float(sell_fixed[action]), shares)
    else:
        qty = shares * float(sell_pct[action])
    qty = _floor_lot(qty, lot)
    if qty <= 0:
        return 0.0
    return min(qty, shares)


def _eval_day(
    market: str,
    ticker: str,
    as_of: date,
    df_main: pd.DataFrame,
    df_1d: pd.DataFrame,
    df_1m_src: pd.DataFrame,
    lookback_days: int,
    rule: dict | None,
    option_walls,
    end: date,
    daily_long_until,
):
    """하루치 분석·신호. (분석, 신호, 가격) 또는 데이터가 없으면 None."""
    w = _window(df_main, as_of, lookback_days)
    if w.empty:
        return None
    px = float(w["close"].iloc[-1])
    an = analyze(
        w,
        as_of=as_of,
        spot_price=px,
        price_source="해당일 종가",
        lookback_days=lookback_days,
    )
    src_6m = _window(df_1d, as_of, 200) if df_1d is not None and not df_1d.empty else w
    chg6 = period_return(src_6m, as_of, px, 180)

    w1m = None
    if df_1m_src is not None and not df_1m_src.empty:
        w1m = _window(df_1m_src, as_of, 30)
    if w1m is None or getattr(w1m, "empty", True) or len(w1m) < 24:
        try:
            got_1m, meta_1m_day = fetch_ohlcv(market, ticker, as_of, 30, "1h")
            if (
                str((meta_1m_day or {}).get("timeframe") or "") == "1h"
                and got_1m is not None
                and not got_1m.empty
            ):
                w1m = got_1m
        except Exception:
            pass
    if w1m is not None and getattr(w1m, "empty", True):
        w1m = None
    walls = None
    if option_walls and str(market or "").upper() == "US" and as_of >= end - timedelta(days=1):
        walls = option_walls
    try:
        sig = recommend(
            an,
            six_month_chg=chg6,
            lookback_days=lookback_days,
            rule=rule,
            option_walls=walls,
            market=market,
            ticker=ticker,
            df_1m=w1m,
            daily_long=daily_long_until(as_of),
        )
    except TypeError:
        sig = recommend(
            an,
            six_month_chg=chg6,
            lookback_days=lookback_days,
            rule=rule,
            market=market,
            ticker=ticker,
            df_1m=w1m,
        )
    return an, sig, px


def _repeat_buy_by_history(an, sig, prior_days: list[dict], days: int = REPEAT_BUY_DAYS) -> bool:
    """표시 전용. 앱의 '하락 중 반복 매수' 경고와 같은 조건이지만, 직전 매수 여부는 시뮬레이션이
    그 날 직접 낸 신호(prior_days, 시뮬레이션 시작 전 준비 기간 포함)로 본다.
    조건: 오늘 매수 + 20일 신저가 종가 + 직전 20거래일 안에 더 높은 가격의 매수 신호.
    오류가 나면 False(신호를 그대로 표시)."""
    try:
        if sig is None or sig.action not in BUY_ACTIONS:
            return False
        price = float(getattr(an, "price", 0) or 0)
        closes_d = _daily_closes(getattr(an, "df", None), price)
        if price <= 0 or len(closes_d) < 2:
            return False
        if price > min(closes_d[-days:]) * (1.0 + REPEAT_BUY_TOL):
            return False
        for p in reversed(list(prior_days)[-days:]):
            if str(p.get("신호") or "") not in BUY_ACTIONS:
                continue
            if float(p.get("가격") or 0) > price * (1.0 + REPEAT_BUY_TOL):
                return True
        return False
    except Exception:
        return False


def _warmup_days(df: pd.DataFrame, start: date, n: int = REPEAT_BUY_DAYS) -> list:
    """시뮬레이션 시작 전 n거래일. 반복 매수 판단(직전 20거래일)에만 쓴다."""
    try:
        ds = sorted(
            {
                (ts.date() if hasattr(ts, "date") else ts)
                for ts in df.index
                if (ts.date() if hasattr(ts, "date") else ts) < start
            }
        )
        return ds[-n:]
    except Exception:
        return []


def run_backtest(
    market: str,
    ticker: str,
    start: date,
    end: date,
    lookback_days: int,
    timeframe: str,
    lookback_label: str,
    rule: dict | None,
    sim: dict | None = None,
    progress=None,
    use_options: bool = False,
    reset_gate: bool = True,
) -> BacktestResult:
    sim = {**DEFAULT_SIM, **(sim or {})}
    buy_map, sell_pct, sell_fixed, share_cut = _qty_maps(sim)
    result = BacktestResult(
        name=ticker,
        ticker=ticker,
        start=start,
        end=end,
        lookback_label=lookback_label,
        market=market,
    )
    if start > end:
        result.error = "시작일이 종료일보다 뒤입니다."
        return result

    span = max((end - start).days, 1) + int(lookback_days) + 30
    if reset_gate:
        reset_yahoo_gate()
    df_main = pd.DataFrame()
    meta: dict = {"ticker": ticker, "name": ticker}
    notes: list[str] = []

    # v125 고변동 매도 보류용 긴 일봉(250거래일 ATR 중앙값). 주식 매도 판정일 때만 한 번 받는다.
    _long_daily: dict = {}

    def _daily_long_until(as_of_day):
        if str(market or "").upper() == "CRYPTO":
            return None

        def _load():
            if "df" not in _long_daily:
                got_df = None
                try:
                    got_df, _m = fetch_ohlcv(market, ticker, end, max((end - start).days, 1) + 420, "1d")
                except Exception:
                    got_df = None
                _long_daily["df"] = got_df if got_df is not None and not getattr(got_df, "empty", True) else None
            full = _long_daily["df"]
            if full is None:
                return None
            idx = pd.DatetimeIndex(full.index)
            if idx.tz is not None:
                idx = idx.tz_localize(None)
            return full[idx.normalize() <= pd.Timestamp(as_of_day)]

        return _load

    def _try_ohlcv(tf: str):
        last_meta = dict(meta)
        for attempt in range(3):
            try:
                reset_yahoo_gate()
                df, got = fetch_ohlcv(market, ticker, end, span, tf)
                if df is not None and not df.empty:
                    return df, got
                last_meta = got or last_meta
            except Exception as extra:
                notes.append(str(extra)[:160])
            if attempt < 2:
                from time import sleep

                sleep(0.8 * (attempt + 1))
        return pd.DataFrame(), last_meta

    if timeframe in INTRA_TIMEFRAMES:
        h1_start = start - timedelta(days=int(lookback_days * 1.2) + 10)
        df_1h = pd.DataFrame()
        try:
            df_1h = fetch_intraday_range(market, ticker, h1_start, end)
        except Exception as extra:
            notes.append(str(extra)[:160])
            df_1h = pd.DataFrame()
        if df_1h is not None and not df_1h.empty:
            try:
                if timeframe == "4h":
                    df_main = resample_4h(df_1h, market)
                    meta = {"name": ticker, "ticker": ticker, "bar": BAR_NAMES["4h"]}
                    if df_main is None or df_main.empty:
                        df_main = to_market_wall(df_1h, market)
                        meta["bar"] = BAR_NAMES["1h"]
                elif timeframe == "12h":
                    df_main = resample_12h(df_1h, market)
                    meta = {"name": ticker, "ticker": ticker, "bar": BAR_NAMES["12h"]}
                    if df_main is None or df_main.empty:
                        df_main = to_market_wall(df_1h, market)
                        meta["bar"] = BAR_NAMES["1h"]
                else:
                    df_main = to_market_wall(df_1h, market)
                    meta = {"name": ticker, "ticker": ticker, "bar": BAR_NAMES["1h"]}
            except Exception as extra:
                notes.append(str(extra)[:160])
                df_main = pd.DataFrame()
        if df_main is None or df_main.empty:
            df_main, meta = _try_ohlcv(timeframe)
    else:
        df_main, meta = _try_ohlcv(timeframe)

    if df_main is None or df_main.empty:
        df_main, meta = _try_ohlcv("1d")
        if meta is not None and (df_main is not None and not df_main.empty):
            meta["note"] = ((meta.get("note") or "") + " 시간봉 없이 일봉으로 계산합니다.").strip()

    try:
        df_1d, _ = fetch_ohlcv(market, ticker, end, (end - start).days + 220, "1d")
    except Exception:
        df_1d = pd.DataFrame()
    df_1m_src = pd.DataFrame()
    if str(timeframe or "") != "1h" and int(lookback_days) > 60:
        h1_start = start - timedelta(days=40)
        try:
            df_1m_src = fetch_intraday_range(market, ticker, h1_start, end)
        except Exception:
            df_1m_src = pd.DataFrame()
        if df_1m_src is None or df_1m_src.empty:
            try:
                got, meta_1m = fetch_ohlcv(
                    market, ticker, end, (end - start).days + 45, "1h"
                )
                if str((meta_1m or {}).get("timeframe") or "") == "1h" and got is not None and not got.empty:
                    df_1m_src = got
                else:
                    df_1m_src = pd.DataFrame()
            except Exception:
                df_1m_src = pd.DataFrame()
    result.name = str(meta.get("name") or ticker)
    result.ticker = str(meta.get("ticker") or ticker)

    option_walls = None
    if use_options and str(market or "").upper() == "US" and df_main is not None and not df_main.empty:
        try:
            from .options import fetch_option_walls

            last = float(df_main["close"].iloc[-1])
            option_walls = fetch_option_walls(ticker, end, last)
        except Exception as extra:
            option_walls = {"error": str(extra)[:120], "soon": False}
        reset_yahoo_gate()

    if df_main is None or df_main.empty:
        extra = f" ({'; '.join(notes)})" if notes else ""
        result.error = f"{ticker} 시세를 받지 못했습니다.{extra}"
        return result

    if df_1d is not None and not df_1d.empty:
        days = sorted(
            ts.date() if hasattr(ts, "date") else ts
            for ts in df_1d.index
            if start <= (ts.date() if hasattr(ts, "date") else ts) <= end
        )
    else:
        days = sorted(
            {
                (ts.date() if hasattr(ts, "date") else ts)
                for ts in df_main.index
                if start <= (ts.date() if hasattr(ts, "date") else ts) <= end
            }
        )
    if not days:
        result.error = "거래일이 없습니다."
        return result

    chart_df = None
    if df_1d is not None and not df_1d.empty:
        mask = [
            start <= (ts.date() if hasattr(ts, "date") else ts) <= end
            for ts in df_1d.index
        ]
        sliced = df_1d.loc[mask].copy()
        if not sliced.empty:
            chart_df = sliced
    result.chart_df = chart_df

    shares = 0.0
    avg = 0.0
    realized = 0.0
    invested = 0.0
    last_px = 0.0
    counts: dict[str, int] = {}
    trades: list[dict] = []
    signals: list[dict] = []
    daily: list[dict] = []
    lot = _lot(market)
    warmup_hist: list[dict] = []
    warmup_days = _warmup_days(df_1d if df_1d is not None and not df_1d.empty else df_main, start)

    for i, as_of in enumerate(warmup_days + days, 1):
        if progress and as_of >= start:
            progress(i - len(warmup_days), len(days), as_of)
        got = _eval_day(
            market, ticker, as_of, df_main, df_1d, df_1m_src, lookback_days, rule,
            option_walls, end, _daily_long_until,
        )
        if got is None:
            continue
        an, sig, px = got
        if as_of < start:
            # 준비 기간: 반복 매수 판단용으로만 기록 (매매·통계에는 넣지 않음)
            warmup_hist.append({"날짜": as_of.isoformat(), "신호": sig.action, "가격": px})
            continue
        last_px = px
        repeat_flag = _repeat_buy_by_history(an, sig, warmup_hist + daily)

        action = sig.action
        counts[action] = counts.get(action, 0) + 1
        row = {
            "날짜": as_of.isoformat(),
            "신호": action,
            "합산%": sig.score_pct,
            "가격": px,
            "수량": 0,
            "잔량": shares,
            "평단": avg,
            "체결": "",
        }
        daily.append({"날짜": as_of.isoformat(), "신호": action, "합산%": sig.score_pct, "가격": px})
        if action in BUY_ACTIONS or action in SELL_ACTIONS:
            mark = {
                "날짜": as_of.isoformat(),
                "신호": action,
                "합산%": sig.score_pct,
                "가격": px,
            }
            if repeat_flag:
                # 표시 전용: 시뮬레이션 차트·신호 목록에서 숨김 (매매·수익률은 그대로)
                mark["반복매수"] = True
            signals.append(mark)

        if action in buy_map:
            qty = _floor_lot(float(buy_map[action]), lot)
            if qty > 0:
                cost = avg * shares + px * qty
                shares += qty
                avg = cost / shares
                invested += px * qty
                row.update(수량=qty, 잔량=shares, 평단=avg, 체결="매수")
                trades.append(row)
        elif action in sell_pct:
            if shares <= 0:
                row.update(체결="잔량0")
                trades.append(row)
            else:
                qty = _sell_qty(action, shares, share_cut, sell_pct, sell_fixed, lot)
                realized += (px - avg) * qty
                shares -= qty
                if shares <= 0:
                    shares = 0.0
                    avg = 0.0
                row.update(수량=qty, 잔량=shares, 평단=avg, 체결="매도")
                trades.append(row)

    m2m = (last_px - avg) * shares if shares else 0.0
    m2m_pct = (last_px / avg - 1.0) * 100 if shares and avg else 0.0
    result.last_px = last_px
    result.shares = shares
    result.avg = avg
    result.realized = realized
    result.m2m = m2m
    result.m2m_pct = m2m_pct
    result.invested = invested
    result.days = len(days)
    result.counts = counts
    result.trades = trades
    result.signals = signals
    result.daily = daily
    result.repeat_buys_hidden = sum(1 for m in signals if m.get("반복매수"))
    return result


def spy_hold_return(start: date, end: date) -> tuple[float | None, str]:
    """같은 기간 SPY(S&P 500 SPDR) 매수 후 보유 수익률(%)."""
    if start > end:
        return None, "시작일이 종료일보다 뒤입니다."
    lookback = max((end - start).days + 20, 40)
    try:
        df, _meta = fetch_ohlcv("US", "SPY", end, lookback, "1d")
    except Exception as extra:
        return None, str(extra)
    if df is None or df.empty or "close" not in df.columns:
        return None, "SPY 시세를 받지 못했습니다."

    def _as_date(ts):
        return ts.date() if hasattr(ts, "date") else ts

    picked = df.loc[[start <= _as_date(ts) <= end for ts in df.index]]
    if picked.empty:
        return None, "해당 기간 SPY 봉이 없습니다."
    first = float(picked["close"].iloc[0])
    last = float(picked["close"].iloc[-1])
    if first <= 0:
        return None, "SPY 가격이 비정상입니다."
    return (last / first - 1.0) * 100.0, ""
