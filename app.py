"""시점 기준 지지·저항·매물대 분석 → 매수/매도/홀딩 제안."""

from __future__ import annotations

import copy
import html
import json
import os
import queue
import threading
import time
from datetime import date, timedelta
from functools import partial

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from src.analysis import analyze
from src.backtest import (
    BUY_ACTIONS,
    BacktestResult,
    DEFAULT_SIM,
    SELL_ACTIONS,
    SIM_QTY_KEYS,
    migrate_sim_defaults,
    normalize_sim,
    run_backtest,
    spy_hold_return,
)
from src.chart import (
    build_chart,
    build_plan_return_fig,
    build_return_vs_spy_fig,
    build_sim_chart,
    build_ticker_vs_spy_fig,
)
from src.data import (
    drop_incomplete_session,
    fetch_ohlcv,
    fetch_spot_price,
    fetch_usdkrw,
    market_today,
    reset_yahoo_gate,
    search_kr,
)
from src.options import fetch_option_walls
from src.timeouts import deadline_passed, set_deadline
from src.fundamentals import fetch_fundamentals, fmt_per, fmt_pct, fmt_pp, per_gap_text

from src.prefs import (
    COOKIE_NAME,
    MAX_FAVORITES,
    UID_COOKIE_NAME,
    FavBoardWriter,
    load_fav_board,
    schedule_remote_save,
    cookie_set_html,
    decode_cookie,
    format_uid,
    load_user_prefs_file,
    load_user_prefs_remote,
    merge_prefs,
    new_uid,
    normalize_uid,
    read_browser_store,
    remote_enabled,
    save_user_prefs_file,
    save_user_prefs_remote,
    snapshot_key,
    write_browser_store,
)

try:
    from src.prefs import (
        QUERY_ADOPT,
        QUERY_LS,
        QUERY_PREFS,
        QUERY_UID,
        encode_browser,
        localstorage_boot_html,
        localstorage_restore_html,
        remote_last_error,
    )
except ImportError:
    QUERY_PREFS = "_p"
    QUERY_UID = "_u"
    QUERY_LS = "_ls"
    QUERY_ADOPT = "_a"

    def encode_browser(data: dict) -> str:
        from src.prefs import encode_cookie

        return encode_cookie(data)

    def localstorage_restore_html(uid: str) -> str:
        return ""

    def localstorage_boot_html() -> str:
        return ""

    def remote_last_error() -> str:
        return ""
from src.signals import (
    CUT_FIELDS,
    DEFAULT_CUTS,
    DEFAULT_CUTS_CRYPTO,
    DEFAULT_CUTS_STOCK,
    DEFAULT_WEIGHTS,
    SIGNAL_RULE_VERSION,
    DROPPED_WEIGHT_KEYS,
    RETURN_TIER_DEFAULTS,
    visible_weight_fields,
    weight_widget_key,
    weight_widget_prefixes,
    rule_panel_title,
    rule_weight_ui_caption,
    score_scale_caption,
    migrate_cuts_v85,
    migrate_cuts_v102,
    migrate_cuts_v107,
    migrate_base_v103,
    migrate_sell_cuts,
    migrate_stock_buy_cuts,
    period_return,
    recommend,
    repeat_buy_candidate,
    add_repeat_buy_warning,
    _fmt,
)


@st.cache_data(ttl=300, show_spinner=False)
def _cached_option_walls(ticker: str, price_key: str, as_of_iso: str) -> dict:
    return fetch_option_walls(ticker, date.fromisoformat(as_of_iso), float(price_key))


def _want_option_walls(market: str, as_of) -> bool:
    """미국 주식은 당일·시차 하루 안이면 현재 옵션 체인을 쓴다."""
    if str(market or "").upper() != "US":
        return False
    try:
        day = as_of if isinstance(as_of, date) else date.fromisoformat(str(as_of)[:10])
    except (TypeError, ValueError):
        return False
    return day >= market_today("US") - timedelta(days=1)


def _load_df_1m(market, ticker, as_of, lookback_days, timeframe, live=False, cached=True):
    """3개월 이상 조회에서 1개월 창은 1개월 조회와 같은 1시간봉 30일을 쓴다."""
    try:
        if lookback_days is None or int(lookback_days) <= 60:
            return None
        if str(timeframe or "") == "1h":
            return None
        df, _meta = _load_ohlcv(market, ticker, as_of, 30, "1h", retries=1, cached=cached)
        if df is None or getattr(df, "empty", True):
            return None
        if live:
            trimmed = drop_incomplete_session(df, as_of)
            if trimmed is not None and not trimmed.empty:
                df = trimmed
        return df
    except Exception:
        return None


def _daily_long_loader(market, ticker, as_of):
    """v125: 고변동 매도 보류용 약 400일 일봉. 주식 매도 판정일 때만 판정 함수가 호출한다 (캐시 사용)."""
    if not ticker or str(market or "").upper() == "CRYPTO":
        return None

    def _load():
        try:
            day = as_of.date() if hasattr(as_of, "date") else date.fromisoformat(str(as_of)[:10])
        except Exception:
            day = date.today()
        df, _meta = _load_ohlcv(market, ticker, day, 400, "1d", retries=1, cached=True)
        return df if df is not None and not getattr(df, "empty", True) else None

    return _load


def _make_signal_base(
    an,
    six_month_chg=None,
    lookback_days=None,
    rule=None,
    market=None,
    ticker=None,
    live=False,
    use_options=None,
    df_1m=None,
):
    walls = None
    if use_options is None:
        use_options = live
    if use_options and str(market or "").upper() == "US" and ticker:
        try:
            px = float(getattr(an, "price", 0) or 0)
            as_iso = str(getattr(an, "as_of", "") or "")[:10]
            if not as_iso:
                as_iso = date.today().isoformat()
            if px > 0:
                try:
                    walls = _cached_option_walls(str(ticker).strip().upper(), f"{px:.4f}", as_iso)
                except Exception:
                    walls = fetch_option_walls(str(ticker).strip().upper(), date.fromisoformat(as_iso), px)
        except Exception as extra:
            walls = {"error": str(extra)[:120], "soon": False}
    try:
        return recommend(
            an,
            six_month_chg=six_month_chg,
            lookback_days=lookback_days,
            rule=rule,
            option_walls=walls,
            market=market,
            ticker=ticker,
            df_1m=df_1m,
            daily_long=_daily_long_loader(market, ticker, getattr(an, "as_of", None)),
        )
    except TypeError:
        try:
            return recommend(an, six_month_chg=six_month_chg, lookback_days=lookback_days, rule=rule)
        except TypeError:
            try:
                return recommend(an, six_month_chg=six_month_chg)
            except TypeError:
                return recommend(an)


def _make_signal(
    an,
    six_month_chg=None,
    lookback_days=None,
    rule=None,
    market=None,
    ticker=None,
    live=False,
    use_options=None,
    df_1m=None,
):
    signal = _make_signal_base(
        an, six_month_chg, lookback_days, rule,
        market=market, ticker=ticker, live=live, use_options=use_options, df_1m=df_1m,
    )
    # 표시 전용: 하락 중 반복 매수 경고 (판정·점수는 그대로)
    try:
        if repeat_buy_candidate(an, signal):
            as_of = pd.Timestamp(getattr(an, "as_of", None) or date.today()).date()
            lb = int(lookback_days or 180)
            df_full = None
            df_1m_full = None
            try:
                df_full, _m = _load_ohlcv(market, ticker, as_of, lb + 40, "1d", retries=1)
            except Exception:
                df_full = None
            if df_1m is not None and lb > 60:
                try:
                    df_1m_full, _m = _load_ohlcv(market, ticker, as_of, 60, "1h", retries=1)
                except Exception:
                    df_1m_full = None
            add_repeat_buy_warning(
                an, signal, lookback_days=lookback_days, rule=rule, market=market,
                ticker=ticker, df_full=df_full, df_1m_full=df_1m_full,
            )
    except Exception:
        pass
    return signal


def _weight_bounds(key: str) -> tuple[int, int]:
    default = int(DEFAULT_WEIGHTS.get(key, DEFAULT_WEIGHTS.get("base", 0)))
    if key == "base":
        return 0, 30
    if default >= 0:
        return 0, 10
    return -10, 10


def _wkey(key: str) -> str:
    """배점 위젯 키. SIGNAL_RULE_VERSION이 바뀌면 키도 바뀌어 예전 설명이 남지 않는다."""
    return weight_widget_key(key)


def _safe_set_widget(key: str, value: int) -> None:
    try:
        if key in st.session_state and st.session_state[key] == value:
            return
        st.session_state[key] = int(value)
    except Exception:
        try:
            del st.session_state[key]
        except Exception:
            pass
        try:
            st.session_state[key] = int(value)
        except Exception:
            pass


def _init_rule_widgets() -> None:
    if "w_chg6_200" not in st.session_state and "w_chg6_100" in st.session_state:
        try:
            old = int(st.session_state.get("w_chg6_100"))
            if old == -1:
                old = -2
            st.session_state["w_chg6_200"] = old
        except (TypeError, ValueError):
            pass
    if "w_chg6_800" not in st.session_state and "w_chg6_600" in st.session_state:
        try:
            st.session_state["w_chg6_800"] = int(st.session_state.get("w_chg6_600"))
        except (TypeError, ValueError):
            pass
    if "w_chg1_down30" not in st.session_state and "w_chg1_down20" in st.session_state:
        try:
            old = int(st.session_state.get("w_chg1_down20"))
            if old == 1:
                old = 2
            st.session_state["w_chg1_down30"] = old
        except (TypeError, ValueError):
            pass
    for key, default in DEFAULT_WEIGHTS.items():
        if key in DROPPED_WEIGHT_KEYS:
            continue
        sk = _wkey(key)
        if sk not in st.session_state:
            current_prefix = weight_widget_prefixes()[0]
            for prefix in weight_widget_prefixes():
                if prefix == current_prefix:
                    continue
                old = f"{prefix}{key}"
                if old in st.session_state:
                    try:
                        st.session_state[sk] = int(st.session_state[old])
                    except (TypeError, ValueError):
                        pass
                    else:
                        break
        lo, hi = _weight_bounds(key)
        if sk not in st.session_state:
            st.session_state[sk] = int(default)
            continue
        try:
            val = int(st.session_state[sk])
        except (TypeError, ValueError):
            val = int(default)
        if val < lo or val > hi:
            _safe_set_widget(sk, int(default))
    if not st.session_state.get("_base_v103"):
        try:
            w = {key: int(st.session_state.get(_wkey(key), default)) for key, default in DEFAULT_WEIGHTS.items()}
            migrate_base_v103(w)
            _safe_set_widget(_wkey("base"), int(w.get("base", 10)))
        except Exception:
            pass
        st.session_state._base_v103 = True
    if not st.session_state.get("_sheet_v85"):
        for key, val in RETURN_TIER_DEFAULTS.items():
            _safe_set_widget(_wkey(key), int(val))
        st.session_state._sheet_v85 = True
    for dropped in DROPPED_WEIGHT_KEYS:
        for prefix in weight_widget_prefixes():
            st.session_state.pop(f"{prefix}{dropped}", None)
    for key, default in DEFAULT_CUTS_STOCK.items():
        sk = f"c_stock_{key}"
        if sk not in st.session_state:
            st.session_state[sk] = int(default)
        else:
            try:
                val = int(st.session_state[sk])
            except (TypeError, ValueError):
                val = int(default)
            if val < 0 or val > 100:
                _safe_set_widget(sk, int(default))
    for key, default in DEFAULT_CUTS_CRYPTO.items():
        sk = f"c_crypto_{key}"
        if sk not in st.session_state:
            old = st.session_state.get(f"c_{key}")
            try:
                st.session_state[sk] = int(old) if old is not None else int(default)
            except (TypeError, ValueError):
                st.session_state[sk] = int(default)
        else:
            try:
                val = int(st.session_state[sk])
            except (TypeError, ValueError):
                val = int(default)
            if val < 0 or val > 100:
                _safe_set_widget(sk, int(default))
    if not st.session_state.get("_rules_v54"):
        for key, default in DEFAULT_WEIGHTS.items():
            _safe_set_widget(_wkey(key), int(default))
        for key, default in DEFAULT_CUTS_STOCK.items():
            _safe_set_widget(f"c_stock_{key}", int(default))
        for key, default in DEFAULT_CUTS_CRYPTO.items():
            _safe_set_widget(f"c_crypto_{key}", int(default))
        st.session_state._rules_v54 = True
    if not st.session_state.get("_cuts_migrated_v53"):
        try:
            if all(int(st.session_state.get(f"c_{k}", 0)) == v for k, v in (
                ("sell_weak", 35), ("sell_mid", 30), ("sell_strong", 25),
            )) or all(int(st.session_state.get(f"c_{k}", 0)) == v for k, v in (
                ("sell_weak", 27), ("sell_mid", 24), ("sell_strong", 21),
            )):
                _safe_set_widget("c_sell_weak", 45)
                _safe_set_widget("c_sell_mid", 40)
                _safe_set_widget("c_sell_strong", 30)
        except Exception:
            pass
        st.session_state._cuts_migrated_v53 = True
    if not st.session_state.get("_cuts_migrated_v58"):
        try:
            cuts = {
                "sell_weak": int(st.session_state.get("c_crypto_sell_weak", st.session_state.get("c_sell_weak", 0))),
                "sell_mid": int(st.session_state.get("c_crypto_sell_mid", st.session_state.get("c_sell_mid", 0))),
                "sell_strong": int(st.session_state.get("c_crypto_sell_strong", st.session_state.get("c_sell_strong", 0))),
            }
            migrate_sell_cuts(cuts)
            _safe_set_widget("c_crypto_sell_weak", int(cuts["sell_weak"]))
            _safe_set_widget("c_crypto_sell_mid", int(cuts["sell_mid"]))
            _safe_set_widget("c_crypto_sell_strong", int(cuts["sell_strong"]))
        except Exception:
            pass
        st.session_state._cuts_migrated_v58 = True
    if not st.session_state.get("_cuts_split_v60"):
        try:
            crypto = {
                key: int(st.session_state.get(f"c_crypto_{key}", DEFAULT_CUTS_CRYPTO[key]))
                for key in DEFAULT_CUTS_CRYPTO
            }
            migrate_sell_cuts(crypto)
            for key, val in crypto.items():
                _safe_set_widget(f"c_crypto_{key}", int(val))
            for key, default in DEFAULT_CUTS_STOCK.items():
                if f"c_stock_{key}" not in st.session_state:
                    _safe_set_widget(f"c_stock_{key}", int(default))
        except Exception:
            pass
        st.session_state._cuts_split_v60 = True
    if not st.session_state.get("_stock_buy_cuts_v78"):
        try:
            stock = {
                key: int(st.session_state.get(f"c_stock_{key}", DEFAULT_CUTS_STOCK[key]))
                for key in DEFAULT_CUTS_STOCK
            }
            migrate_stock_buy_cuts(stock)
            for key, val in stock.items():
                _safe_set_widget(f"c_stock_{key}", int(val))
        except Exception:
            pass
        st.session_state._stock_buy_cuts_v78 = True
    if not st.session_state.get("_cuts_v85"):
        try:
            stock = {
                key: int(st.session_state.get(f"c_stock_{key}", DEFAULT_CUTS_STOCK[key]))
                for key in DEFAULT_CUTS_STOCK
            }
            crypto = {
                key: int(st.session_state.get(f"c_crypto_{key}", DEFAULT_CUTS_CRYPTO[key]))
                for key in DEFAULT_CUTS_CRYPTO
            }
            stock, crypto = migrate_cuts_v85(stock, crypto)
            for key, val in stock.items():
                _safe_set_widget(f"c_stock_{key}", int(val))
            for key, val in crypto.items():
                _safe_set_widget(f"c_crypto_{key}", int(val))
        except Exception:
            pass
        st.session_state._cuts_v85 = True
    if not st.session_state.get("_cuts_v102"):
        try:
            stock = {
                key: int(st.session_state.get(f"c_stock_{key}", DEFAULT_CUTS_STOCK[key]))
                for key in DEFAULT_CUTS_STOCK
            }
            crypto = {
                key: int(st.session_state.get(f"c_crypto_{key}", DEFAULT_CUTS_CRYPTO[key]))
                for key in DEFAULT_CUTS_CRYPTO
            }
            stock, crypto = migrate_cuts_v102(stock, crypto)
            for key, val in stock.items():
                _safe_set_widget(f"c_stock_{key}", int(val))
            for key, val in crypto.items():
                _safe_set_widget(f"c_crypto_{key}", int(val))
        except Exception:
            pass
        st.session_state._cuts_v102 = True
    if not st.session_state.get("_cuts_v107"):
        try:
            stock = {
                key: int(st.session_state.get(f"c_stock_{key}", DEFAULT_CUTS_STOCK[key]))
                for key in DEFAULT_CUTS_STOCK
            }
            crypto = {
                key: int(st.session_state.get(f"c_crypto_{key}", DEFAULT_CUTS_CRYPTO[key]))
                for key in DEFAULT_CUTS_CRYPTO
            }
            stock, crypto = migrate_cuts_v107(stock, crypto)
            for key, val in stock.items():
                _safe_set_widget(f"c_stock_{key}", int(val))
            for key, val in crypto.items():
                _safe_set_widget(f"c_crypto_{key}", int(val))
        except Exception:
            pass
        st.session_state._cuts_v107 = True
    for key, default in DEFAULT_SIM.items():
        st.session_state.setdefault(f"s_{key}", int(default))
    st.session_state.setdefault("sim_eval_mode", "기존 규칙만")


def _read_rule_from_sidebar() -> dict:
    weights = {key: int(st.session_state.get(_wkey(key), default)) for key, default in DEFAULT_WEIGHTS.items()}
    cuts = {key: int(st.session_state.get(f"c_stock_{key}", default)) for key, default in DEFAULT_CUTS_STOCK.items()}
    cuts_crypto = {
        key: int(st.session_state.get(f"c_crypto_{key}", default)) for key, default in DEFAULT_CUTS_CRYPTO.items()
    }
    return {"weights": weights, "cuts": cuts, "cuts_crypto": cuts_crypto}


def _reset_rule_widgets() -> None:
    for key, default in DEFAULT_WEIGHTS.items():
        st.session_state[_wkey(key)] = int(default)
    for key, default in DEFAULT_CUTS_STOCK.items():
        st.session_state[f"c_stock_{key}"] = int(default)
    for key, default in DEFAULT_CUTS_CRYPTO.items():
        st.session_state[f"c_crypto_{key}"] = int(default)


def _read_sim_from_sidebar() -> dict:
    raw = {key: st.session_state.get(f"s_{key}", default) for key, default in DEFAULT_SIM.items()}
    return normalize_sim(raw)


def _reset_sim_widgets() -> None:
    for key, default in DEFAULT_SIM.items():
        st.session_state[f"s_{key}"] = int(default)


def _fav_sim_prefix(market: str, ticker: str) -> str:
    return f"sf_{market}_{ticker}_"


def _sim_qty_cast(value, key: str, *, crypto: bool):
    default = DEFAULT_SIM[key]
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = float(default)
    if num < 0:
        num = 0.0
    if crypto:
        return round(num, 5)
    if key in SIM_QTY_KEYS:
        return int(num)
    return int(min(100, num))


def _prime_sim_qty_widgets(prefix: str, *, crypto: bool) -> None:
    """칸이 비거나 타입 때문에 0으로 보이지 않게, 위젯 전에 기본값·형을 맞춘다."""
    for key, default in DEFAULT_SIM.items():
        sk = f"{prefix}{key}"
        raw = st.session_state.get(sk, default)
        st.session_state[sk] = _sim_qty_cast(raw, key, crypto=crypto)
    if all(float(st.session_state.get(f"{prefix}{k}") or 0) == 0 for k in DEFAULT_SIM):
        for key, default in DEFAULT_SIM.items():
            st.session_state[f"{prefix}{key}"] = _sim_qty_cast(default, key, crypto=crypto)


def _sim_qty_fields(prefix: str, *, crypto: bool = False) -> None:
    _prime_sim_qty_widgets(prefix, crypto=crypto)
    unit = "수량" if crypto else "주"
    if crypto:
        qty_kw = {"min_value": 0.0, "max_value": 1_000_000.0, "step": 0.00001, "format": "%.5f"}
        cut_kw = {"min_value": 0.0, "max_value": 1_000_000.0, "step": 0.00001, "format": "%.5f"}
        sell_kw = {"min_value": 0.0, "max_value": 1_000_000.0, "step": 0.00001, "format": "%.5f"}
    else:
        qty_kw = {"min_value": 0, "max_value": 1000, "step": 1}
        cut_kw = {"min_value": 0, "max_value": 10000, "step": 1}
        sell_kw = {"min_value": 0, "max_value": 1000, "step": 1}
    q1, q2, q3 = st.columns(3)
    with q1:
        st.number_input(f"약한 매수 {unit}", key=f"{prefix}buy_weak", **qty_kw)
    with q2:
        st.number_input(f"매수 {unit}", key=f"{prefix}buy_mid", **qty_kw)
    with q3:
        st.number_input(f"강한 매수 {unit}", key=f"{prefix}buy_strong", **qty_kw)
    st.number_input(f"이 수량 이상이면 % 매도", key=f"{prefix}share_cut", **cut_kw)
    p1, p2, p3 = st.columns(3)
    with p1:
        st.number_input("약한 매도 %", min_value=0, max_value=100, step=1, key=f"{prefix}sell_weak_pct")
    with p2:
        st.number_input("매도 %", min_value=0, max_value=100, step=1, key=f"{prefix}sell_mid_pct")
    with p3:
        st.number_input("강한 매도 %", min_value=0, max_value=100, step=1, key=f"{prefix}sell_strong_pct")
    f1, f2, f3 = st.columns(3)
    with f1:
        st.number_input(f"약한 매도 {unit}(미만)", key=f"{prefix}sell_weak_qty", **sell_kw)
    with f2:
        st.number_input(f"매도 {unit}(미만)", key=f"{prefix}sell_mid_qty", **sell_kw)
    with f3:
        st.number_input(f"강한 매도 {unit}(미만)", key=f"{prefix}sell_strong_qty", **sell_kw)


def _cut_group_inputs(prefix: str, heading: str) -> None:
    st.markdown(f"**{heading}**")
    st.caption("매수")
    bcols = st.columns(3)
    buy = [row for row in CUT_FIELDS if str(row[0]).startswith("buy_")]
    for i, (key, label, suffix) in enumerate(buy):
        with bcols[i]:
            st.number_input(
                f"{label} ({suffix})",
                min_value=0,
                max_value=100,
                step=1,
                key=f"{prefix}{key}",
            )
    st.caption("매도")
    scols = st.columns(3)
    sell = [row for row in CUT_FIELDS if str(row[0]).startswith("sell_")]
    for i, (key, label, suffix) in enumerate(sell):
        with scols[i]:
            st.number_input(
                f"{label} ({suffix})",
                min_value=0,
                max_value=100,
                step=1,
                key=f"{prefix}{key}",
            )


def _fav_weight_key(item: dict) -> str:
    return f"plan_w_{item['market']}_{item['ticker']}"


def _fav_input_weight(item: dict) -> float:
    k = _fav_row_key(item["market"], item["ticker"])
    sk = _fav_weight_key(item)
    raw = st.session_state.get(sk)
    if raw is None:
        raw = (st.session_state.get("fav_weights") or {}).get(k, 0)
    try:
        return max(0.0, float(raw or 0))
    except (TypeError, ValueError):
        return 0.0


def _favs_for_sim(favs: list) -> tuple[list, int]:
    """비중 0 종목은 계산하지 않는다. 전부 0이면 예전처럼 균등 비중으로 모두 돌린다."""
    if not favs:
        return [], 0
    weights = [_fav_input_weight(item) for item in favs]
    total = sum(weights)
    if total <= 0:
        return list(favs), 0
    picked = [item for item, w in zip(favs, weights) if w > 0]
    return picked, len(favs) - len(picked)


def _render_fav_weight_inputs(caption: str) -> None:
    favs_now = _fav_list()
    saved_w = dict(st.session_state.get("fav_weights") or {})
    with st.expander("종목 비중(%)", expanded=True):
        if not favs_now:
            st.caption("즐겨찾기가 없습니다. 종목 분석에서 별표로 넣으세요.")
            return
        saved_total = 0.0
        for v in saved_w.values():
            try:
                saved_total += float(v or 0)
            except (TypeError, ValueError):
                pass
        even = round(100.0 / max(len(favs_now), 1), 1) if saved_total <= 0 else 0.0
        for item in favs_now:
            k = _fav_row_key(item["market"], item["ticker"])
            sk = _fav_weight_key(item)
            if sk not in st.session_state:
                try:
                    st.session_state[sk] = float(saved_w.get(k) or 0)
                except (TypeError, ValueError):
                    st.session_state[sk] = 0.0
                if float(st.session_state[sk] or 0) <= 0 and even:
                    st.session_state[sk] = even
        sum_box = st.empty()
        st.caption(caption)
        st.caption("비중이 0인 종목은 시뮬레이션에서 빼 둡니다.")
        new_w = {}
        wsum = 0.0
        for item in favs_now:
            k = _fav_row_key(item["market"], item["ticker"])
            val = st.number_input(
                f"{item.get('name') or item['ticker']} ({item['ticker']})",
                min_value=0.0,
                max_value=100.0,
                step=1.0,
                key=_fav_weight_key(item),
            )
            new_w[k] = float(val or 0)
            wsum += float(val or 0)
        sum_box.markdown(f"### 비중 합계 {wsum:.1f}%")
        st.session_state.fav_weights = new_w


def _normalized_fav_weights() -> dict[str, float]:
    raw = dict(st.session_state.get("fav_weights") or {})
    out = {}
    total = 0.0
    for k, v in raw.items():
        try:
            w = max(0.0, float(v or 0))
        except (TypeError, ValueError):
            w = 0.0
        if w > 0:
            out[str(k)] = w
            total += w
    if total <= 0:
        favs = _fav_list()
        if not favs:
            return {}
        even = 1.0 / len(favs)
        return {_fav_row_key(item["market"], item["ticker"]): even for item in favs}
    return {k: v / total for k, v in out.items()}


def _weighted_return(results: list) -> tuple[float | None, dict[str, float]]:
    """종목 수익률을 비중으로 가중 평균. (전체%, 종목키→수익률)."""
    weights = _normalized_fav_weights()
    pcts: dict[str, float] = {}
    acc = 0.0
    wsum = 0.0
    for result in results:
        if getattr(result, "error", None):
            continue
        key = _fav_row_key(getattr(result, "market", "") or "", result.ticker)
        _inv, _pnl, pct = _strategy_pnl(result)
        pcts[key] = pct
        w = float(weights.get(key) or 0)
        if w <= 0:
            continue
        acc += w * pct
        wsum += w
    if wsum <= 0:
        return None, pcts
    return acc / wsum, pcts


def _read_sim_from_prefix(prefix: str) -> dict:
    raw = {key: st.session_state.get(f"{prefix}{key}", default) for key, default in DEFAULT_SIM.items()}
    return normalize_sim(raw)


def _init_fav_sim_widgets(global_sim: dict) -> None:
    for item in _fav_list():
        prefix = _fav_sim_prefix(item["market"], item["ticker"])
        src = item.get("sim") if isinstance(item.get("sim"), dict) else None
        src = migrate_sim_defaults(src) if src else None
        for key, default in DEFAULT_SIM.items():
            sk = f"{prefix}{key}"
            if sk in st.session_state:
                continue
            if src and key in src:
                try:
                    crypto = item.get("market") == "CRYPTO"
                    st.session_state[sk] = _sim_qty_cast(src[key], key, crypto=crypto)
                    continue
                except (TypeError, ValueError):
                    pass
            st.session_state[sk] = global_sim.get(key, default)


def _sync_fav_sims() -> None:
    out = []
    for item in _fav_list():
        prefix = _fav_sim_prefix(item["market"], item["ticker"])
        entry = {
            "market": item["market"],
            "ticker": item["ticker"],
            "name": item.get("name") or item["ticker"],
            "sim": _read_sim_from_prefix(prefix),
        }
        out.append(entry)
    st.session_state.favorites = out


def _copy_global_sim_to_favs() -> None:
    global_sim = _read_sim_from_sidebar()
    for item in _fav_list():
        prefix = _fav_sim_prefix(item["market"], item["ticker"])
        crypto = item.get("market") == "CRYPTO"
        for key, val in global_sim.items():
            st.session_state[f"{prefix}{key}"] = _sim_qty_cast(val, key, crypto=crypto)


def _reset_one_fav_sim(market: str, ticker: str) -> None:
    prefix = _fav_sim_prefix(market, ticker)
    crypto = str(market or "").upper() == "CRYPTO"
    for key, default in DEFAULT_SIM.items():
        st.session_state[f"{prefix}{key}"] = _sim_qty_cast(default, key, crypto=crypto)


ACTION_CLASS = {
    "강한 매수": "action-buy-strong",
    "매수": "action-buy",
    "약한 매수": "action-buy-weak",
    "강한 매도": "action-sell-strong",
    "매도": "action-sell",
    "약한 매도": "action-sell-weak",
    "홀딩": "action-hold",
}
FAVBAR_COLORS = {
    "강한 매수": ("#86efac", "#14532d"),
    "매수": ("#dcfce7", "#14532d"),
    "약한 매수": ("#ecfccb", "#3f6212"),
    "강한 매도": ("#fca5a5", "#7f1d1d"),
    "매도": ("#fee2e2", "#7f1d1d"),
    "약한 매도": ("#fecaca", "#9f1239"),
    "홀딩": ("#fef9c3", "#713f12"),
}
FAVBAR_KIND = {
    "강한 매수": "bstrong",
    "매수": "bmid",
    "약한 매수": "bweak",
    "강한 매도": "sstrong",
    "매도": "smid",
    "약한 매도": "sweak",
    "홀딩": "hold",
}


def _cookie_map():
    try:
        ctx = getattr(st, "context", None)
        cookies = getattr(ctx, "cookies", None) if ctx is not None else None
        return cookies
    except Exception:
        return None


def _cookie_token() -> str | None:
    try:
        cookies = _cookie_map()
        if cookies is None:
            return None
        raw = cookies.get(COOKIE_NAME)
        if raw is None:
            return None
        return str(raw)
    except Exception:
        return None


def _cookie_uid() -> str:
    try:
        cookies = _cookie_map()
        if cookies is None:
            return ""
        return normalize_uid(cookies.get(UID_COOKIE_NAME))
    except Exception:
        return ""


def _query_flag(name: str) -> str:
    try:
        raw = st.query_params.get(name)
        if raw is None:
            return ""
        if isinstance(raw, list):
            raw = raw[0] if raw else ""
        return str(raw or "").strip()
    except Exception:
        return ""


def _query_uid() -> str:
    return normalize_uid(_query_flag(QUERY_UID))


def _query_ls_checked() -> bool:
    return _query_flag(QUERY_LS) == "1"


def _query_adopt_flag() -> bool:
    return _query_flag(QUERY_ADOPT) == "1"


def _bind_uid_url(uid: str, *, ls_checked: bool = True, adopted: bool = False) -> None:
    """주소 쓰기는 화면을 다시 돌려 분석/시뮬 클릭이 무시된다."""
    return


def _query_prefs() -> dict | None:
    try:
        raw = st.query_params.get(QUERY_PREFS)
        if raw is None:
            return None
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        return decode_cookie(raw)
    except Exception:
        return None


def _bind_prefs_url(payload: dict) -> None:
    return


def _prefs_payload(rule: dict) -> dict:
    return {
        "uid": normalize_uid(st.session_state.get("prefs_uid")),
        "ts": int(st.session_state.get("_prefs_ts") or 0),
        "weights": rule["weights"],
        "cuts": rule["cuts"],
        "cuts_crypto": rule.get("cuts_crypto") or dict(DEFAULT_CUTS_CRYPTO),
        "sim": normalize_sim({key: st.session_state.get(f"s_{key}", default) for key, default in DEFAULT_SIM.items()}),
        "sim_options": 1 if st.session_state.get("sim_eval_mode") == "옵션 월 포함" else 0,
        "rule_ver": SIGNAL_RULE_VERSION,
        "favorites": list(st.session_state.get("favorites") or []),
        "fav_weights": dict(st.session_state.get("fav_weights") or {}),
    }


def _apply_loaded_prefs(loaded: dict) -> None:
    src_w = loaded.get("weights") or {}
    if "chg6_200" not in src_w and "chg6_100" in src_w:
        try:
            old = int(src_w.get("chg6_100"))
            if old == -1:
                old = -2
            src_w = dict(src_w)
            src_w["chg6_200"] = old
        except (TypeError, ValueError):
            pass
    if "chg6_800" not in src_w and "chg6_600" in src_w:
        try:
            src_w = dict(src_w)
            src_w["chg6_800"] = int(src_w.get("chg6_600"))
        except (TypeError, ValueError):
            pass
    if "chg1_down30" not in src_w and "chg1_down20" in src_w:
        try:
            old = int(src_w.get("chg1_down20"))
            if old == 1:
                old = 2
            src_w = dict(src_w)
            src_w["chg1_down30"] = old
        except (TypeError, ValueError):
            pass
    for key, default in DEFAULT_WEIGHTS.items():
        val = int(src_w.get(key, default))
        if key == "support_near" and val == 2:
            val = 1
        if key == "resist_near" and val == -2:
            val = -1
        if key == "chg1_50" and val == -3:
            val = -1
        if key == "trend" and val == 2:
            val = 1
        if key == "ma20" and val == -1:
            val = 1
        if key in DROPPED_WEIGHT_KEYS:
            val = 0
        st.session_state[_wkey(key)] = val
    try:
        loaded_ver = int(loaded.get("rule_ver") or 0)
    except (TypeError, ValueError):
        loaded_ver = 0
    if loaded_ver < 103:
        w = {key: int(st.session_state.get(_wkey(key), default)) for key, default in DEFAULT_WEIGHTS.items()}
        migrate_base_v103(w)
        st.session_state[_wkey("base")] = int(w.get("base", 10))
        st.session_state._base_v103 = True
    if loaded_ver < 85:
        for key, val in RETURN_TIER_DEFAULTS.items():
            st.session_state[_wkey(key)] = int(val)
    st.session_state._sheet_v85 = True
    stock_cuts = dict(loaded.get("cuts") or DEFAULT_CUTS_STOCK)
    migrate_stock_buy_cuts(stock_cuts)
    crypto_cuts = loaded.get("cuts_crypto") or DEFAULT_CUTS_CRYPTO
    crypto_now = {key: int(crypto_cuts.get(key, default)) for key, default in DEFAULT_CUTS_CRYPTO.items()}
    migrate_sell_cuts(crypto_now)
    if loaded_ver < 85:
        stock_cuts, crypto_now = migrate_cuts_v85(stock_cuts, crypto_now)
    if loaded_ver < 102:
        stock_cuts, crypto_now = migrate_cuts_v102(stock_cuts, crypto_now)
    if loaded_ver < 107:
        stock_cuts, crypto_now = migrate_cuts_v107(stock_cuts, crypto_now)
    for key, default in DEFAULT_CUTS_STOCK.items():
        st.session_state[f"c_stock_{key}"] = int(stock_cuts.get(key, default))
    for key, val in crypto_now.items():
        st.session_state[f"c_crypto_{key}"] = int(val)
    if not st.session_state.get("_rules_v54"):
        for key, default in DEFAULT_WEIGHTS.items():
            st.session_state[_wkey(key)] = int(default)
        for key, default in DEFAULT_CUTS_STOCK.items():
            st.session_state[f"c_stock_{key}"] = int(default)
        for key, default in DEFAULT_CUTS_CRYPTO.items():
            st.session_state[f"c_crypto_{key}"] = int(default)
        st.session_state._rules_v54 = True
    st.session_state._cuts_migrated_v53 = True
    st.session_state._cuts_migrated_v58 = True
    st.session_state._cuts_split_v60 = True
    st.session_state._stock_buy_cuts_v78 = True
    st.session_state._cuts_v85 = True
    sim = migrate_sim_defaults(loaded.get("sim") or {})
    for key, default in DEFAULT_SIM.items():
        st.session_state[f"s_{key}"] = _sim_qty_cast(sim.get(key, default), key, crypto=False)
    st.session_state.sim_eval_mode = "옵션 월 포함" if loaded.get("sim_options") else "기존 규칙만"
    st.session_state.favorites = list(loaded.get("favorites") or [])
    fav_w = loaded.get("fav_weights") if isinstance(loaded.get("fav_weights"), dict) else {}
    if not fav_w:
        plan = loaded.get("plan") if isinstance(loaded.get("plan"), dict) else {}
        fav_w = plan.get("weights") if isinstance(plan.get("weights"), dict) else {}
    st.session_state.fav_weights = dict(fav_w or {})


def _bootstrap_prefs() -> None:
    adopt = normalize_uid(st.session_state.pop("_prefs_adopt", None))
    q_uid = _query_uid()
    if st.session_state.get("_prefs_boot") and not adopt:
        cur = normalize_uid(st.session_state.get("prefs_uid"))
        if not q_uid or q_uid == cur:
            return
    cookie_data = decode_cookie(_cookie_token())
    query_data = _query_prefs()
    browser = read_browser_store()
    browser_uid = normalize_uid(browser.get("uid"))
    if browser.get("token") and not query_data:
        query_data = decode_cookie(browser.get("token"))
    uid = (
        adopt
        or normalize_uid((cookie_data or {}).get("uid"))
        or _cookie_uid()
        or normalize_uid((query_data or {}).get("uid"))
        or _query_uid()
        or browser_uid
        or normalize_uid(st.session_state.get("prefs_uid"))
    )
    st.session_state._prefs_await_ls = False
    if not uid:
        uid = new_uid()
        # 임시 코드: 저장된 코드를 못 찾았을 때만. 빈 임시 코드는 파일에 남기지 않는다.
        st.session_state._prefs_temp_uid = uid
    elif st.session_state.get("_prefs_temp_uid") != uid:
        st.session_state.pop("_prefs_temp_uid", None)
    sources = []
    ls_token = st.session_state.pop("_prefs_ls_token", None)
    if ls_token:
        ls_data = decode_cookie(ls_token)
        if ls_data and (not ls_data.get("uid") or normalize_uid(ls_data.get("uid")) == uid):
            sources.append(ls_data)
    if cookie_data and (not cookie_data.get("uid") or cookie_data.get("uid") == uid):
        sources.append(cookie_data)
    if query_data and (not query_data.get("uid") or query_data.get("uid") == uid):
        sources.append(query_data)
    sources.append(load_user_prefs_file(uid))
    loaded = merge_prefs(*sources)
    if remote_enabled() and (adopt or _score_empty(loaded)):
        try:
            sources.append(load_user_prefs_remote(uid))
            loaded = merge_prefs(*sources)
        except Exception:
            pass
    loaded["uid"] = uid
    _apply_loaded_prefs(loaded)
    st.session_state.prefs_uid = uid
    st.session_state._prefs_ts = int(loaded.get("ts") or 0)
    st.session_state._prefs_snapshot = snapshot_key(loaded)
    st.session_state._prefs_boot = True
    st.session_state._prefs_just_booted = not bool(adopt)
    st.session_state._prefs_need_cookie = True
    st.session_state._prefs_cookie_force = bool(adopt)
    st.session_state._prefs_remote_ok = remote_enabled()
    if adopt and _score_empty(loaded):
        if remote_enabled():
            st.session_state._prefs_adopt_msg = (
                f"{format_uid(uid)} 클라우드 기록이 없습니다. "
                "예전에 토큰 없이 쓰던 목록은 리부트 때 지워졌을 수 있습니다."
            )
        else:
            st.session_state._prefs_adopt_msg = (
                "클라우드 저장이 아직 연결되지 않았습니다. 이 브라우저에 남은 저장이 있으면 불러옵니다."
            )
    elif adopt:
        st.session_state._prefs_adopt_msg = f"{format_uid(uid)} 저장을 불러왔습니다."


def _score_empty(loaded: dict) -> bool:
    return not loaded.get("favorites") and not loaded.get("ts")


def _persist_prefs(rule: dict) -> None:
    if st.session_state.get("_prefs_await_ls"):
        return
    payload = _prefs_payload(rule)
    uid = normalize_uid(payload.get("uid"))
    if not uid:
        return
    try:
        write_browser_store(uid, encode_browser(payload))
    except Exception:
        write_browser_store(uid, "")
    snap = snapshot_key(payload)
    if (
        payload.get("favorites")
        and st.session_state.get("_prefs_temp_uid") != uid
        and st.session_state.get("_prefs_ls_forced") != uid
    ):
        # 즐겨찾기가 있는 코드는 이 브라우저 기본 코드로 한 번 덮어쓴다(빈 임시 코드는 못 덮게).
        st.session_state._prefs_ls_forced = uid
        st.session_state._prefs_cookie_force = True
    fav_key = json.dumps(payload.get("favorites") or [], sort_keys=True, ensure_ascii=False)
    prev_fav_key = st.session_state.get("_prefs_fav_key")
    st.session_state._prefs_fav_key = fav_key
    fav_changed = prev_fav_key is not None and prev_fav_key != fav_key
    empty_temp = st.session_state.get("_prefs_temp_uid") == uid and not payload.get("favorites")
    just_booted = bool(st.session_state.pop("_prefs_just_booted", False))
    force_cookie = bool(st.session_state.pop("_prefs_cookie_force", False))
    force_remote = bool(st.session_state.pop("_prefs_force_remote", False))
    if st.session_state.get("_prefs_snapshot") == snap:
        if just_booted and uid and not empty_temp:
            save_user_prefs_file(uid, payload)
        if force_remote and uid and remote_enabled():
            st.session_state._prefs_remote_ok = save_user_prefs_remote(uid, payload)
        if st.session_state.pop("_prefs_need_cookie", False) or force_cookie:
            try:
                st.session_state._prefs_cookie_html = cookie_set_html(payload, force=force_cookie)
            except TypeError:
                st.session_state._prefs_cookie_html = cookie_set_html(payload)
            st.session_state._prefs_cookie_dirty = True
        return
    st.session_state._prefs_snapshot = snap
    payload["ts"] = int(time.time())
    st.session_state._prefs_ts = payload["ts"]
    save_user_prefs_file(uid, payload)
    if force_remote and uid and remote_enabled():
        st.session_state._prefs_remote_ok = save_user_prefs_remote(uid, payload)
    elif fav_changed and uid:
        schedule_remote_save(uid, payload)  # 즐겨찾기가 바뀌면 버튼 없이도 클라우드에 저장
    try:
        st.session_state._prefs_cookie_html = cookie_set_html(payload, force=force_cookie)
    except TypeError:
        st.session_state._prefs_cookie_html = cookie_set_html(payload)
    st.session_state._prefs_cookie_dirty = True
    st.session_state.pop("_prefs_need_cookie", None)


def _emit_boot_restore() -> None:
    """(사용 안 함) 예전 주소 리다이렉트 스크립트. Streamlit Cloud 의 iframe 안에서는 실행되지 않아
    _recover_from_browser() (localStorage 를 읽는 컴포넌트) 와 _keep_uid_in_url() 로 바꿨다."""
    return
    html = localstorage_boot_html()
    if not html:
        return
    try:
        st.html(html, unsafe_allow_javascript=True)
    except Exception:
        pass


_LS_COMPONENT = None


def _ls_component():
    """이 앱과 같은 출처의 iframe 에서 localStorage 의 저장 코드·설정 토큰을 읽어 파이썬으로 돌려준다.

    Streamlit Community Cloud 는 프록시가 쿠키를 앱에 넘기지 않아(st.context.cookies 가 빈 값)
    쿠키만으로는 새로고침 때 코드를 못 찾는다.
    """
    global _LS_COMPONENT
    if _LS_COMPONENT is None:
        from pathlib import Path as _Path

        _LS_COMPONENT = components.declare_component(
            "ta_ls_store", path=str(_Path(__file__).resolve().parent / "src" / "ls_component")
        )
    return _LS_COMPONENT


def _recover_from_browser() -> None:
    """임시 코드로 시작했을 때만: 브라우저에 남은 저장 코드를 읽어 와서 그 코드로 이어받는다. 화면을 막지 않는다."""
    uid = normalize_uid(st.session_state.get("prefs_uid"))
    temp = st.session_state.get("_prefs_temp_uid")
    if not uid or temp != uid or st.session_state.get("_ls_checked") or _fav_list():
        return
    try:
        val = _ls_component()(mode="get", key="ta_ls_get", default=None)
    except Exception:
        st.session_state._ls_checked = True
        return
    if val is None:
        return  # 브라우저 응답 전. 응답이 오면 화면이 한 번 다시 돈다.
    st.session_state._ls_checked = True
    if not isinstance(val, dict):
        return
    saved = normalize_uid(val.get("uid"))
    if saved and saved != uid:
        st.session_state._prefs_ls_token = str(val.get("token") or "")
        st.session_state._prefs_adopt = saved
        st.session_state._prefs_boot = False
        st.session_state._prefs_recovered = saved
        st.rerun()


def _keep_uid_in_url() -> None:
    """저장 코드를 주소(?_u=)에 남긴다. 새로고침해도 주소로 같은 코드를 다시 찾는다(빈 임시 코드는 제외)."""
    uid = normalize_uid(st.session_state.get("prefs_uid"))
    if not uid:
        return
    if st.session_state.get("_prefs_temp_uid") == uid and not _fav_list():
        return
    try:
        if _query_uid() != uid:
            st.query_params[QUERY_UID] = uid
        if QUERY_PREFS in st.query_params:
            del st.query_params[QUERY_PREFS]
    except Exception:
        pass


def _emit_ls_restore() -> None:
    """localStorage → 주소 리다이렉트는 분석 클릭을 삼켜서 쓰지 않는다."""
    st.session_state.pop("_prefs_ls_html", None)
    return


def _emit_prefs_cookie() -> None:
    if not st.session_state.pop("_prefs_cookie_dirty", False):
        return
    html = st.session_state.get("_prefs_cookie_html")
    if not html:
        return
    try:
        st.html(html, unsafe_allow_javascript=True)
    except Exception:
        pass


def _fav_list() -> list[dict]:
    return list(st.session_state.get("favorites") or [])


def _is_fav(market: str, ticker: str) -> bool:
    return any(f.get("market") == market and f.get("ticker") == ticker for f in _fav_list())


def _add_fav(market: str, ticker: str, name: str) -> None:
    if _is_fav(market, ticker):
        return
    favs = _fav_list()
    if len(favs) >= MAX_FAVORITES:
        st.session_state._fav_full = True
        return
    favs.append(
        {
            "market": market,
            "ticker": ticker,
            "name": name or ticker,
            "sim": _read_sim_from_sidebar(),
        }
    )
    st.session_state.favorites = favs


def _remove_fav(market: str, ticker: str) -> None:
    st.session_state.favorites = [
        f for f in _fav_list() if not (f.get("market") == market and f.get("ticker") == ticker)
    ]


from src.universe import (
    BAR_NAMES,
    CRYPTO,
    INTRA_TIMEFRAMES,
    LOOKBACK_OPTIONS,
    MARKETS,
    lookback_bar_caption,
    resolve_lookback,
)

APP_NAME = "차트분석기"

st.set_page_config(
    page_title=APP_NAME,
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)


def _app_password() -> str:
    env = os.environ.get("APP_PASSWORD", "").strip()
    if env:
        return env
    try:
        return str(st.secrets.get("APP_PASSWORD", "")).strip()
    except Exception:
        return ""


def require_login() -> None:
    """외부 배포 시 비밀번호가 있으면 막는다. 로컬은 비워 두면 그대로 통과."""
    password = _app_password()
    if not password or st.session_state.get("auth_ok"):
        return
    st.title(APP_NAME)
    st.caption("외부 접속용 비밀번호가 설정되어 있습니다.")
    pw = st.text_input("비밀번호", type="password")
    if st.button("입장", type="primary"):
        if pw == password:
            st.session_state.auth_ok = True
            st.rerun()
        st.error("비밀번호가 올바르지 않습니다.")
    st.stop()


_emit_boot_restore()
require_login()
try:
    _bootstrap_prefs()
except Exception as _boot_exc:
    st.session_state._prefs_await_ls = False
    if not st.session_state.get("prefs_uid"):
        st.session_state.prefs_uid = new_uid()
        st.session_state._prefs_temp_uid = st.session_state.prefs_uid
    if not st.session_state.get("_prefs_defaults_on"):
        try:
            _apply_loaded_prefs(merge_prefs())
        except Exception:
            pass
        st.session_state._prefs_defaults_on = True
    st.session_state._prefs_boot = True
    st.warning(f"저장 불러오기를 건너뛰었습니다: {_boot_exc}")
_recover_from_browser()
_keep_uid_in_url()
if st.session_state.get("_prefs_recovered") and st.session_state.get("_prefs_adopt_msg", "").endswith("저장을 불러왔습니다."):
    st.session_state._prefs_adopt_msg = f"이 브라우저에 저장된 코드 {format_uid(st.session_state.pop('_prefs_recovered'))} 를 다시 불러왔습니다."
_emit_ls_restore()

st.markdown(
    """
    <style>
      .block-container { padding-top: 3.2rem; padding-bottom: 2.5rem; }
      h1 {
        overflow: visible !important;
        white-space: normal !important;
        line-height: 1.4 !important;
        word-break: keep-all;
        padding-top: 0.15rem;
      }
      .action-buy-strong { background:#86efac; color:#14532d; padding:0.75rem 0.9rem; border-radius:10px; }
      .action-buy { background:#dcfce7; color:#14532d; padding:0.75rem 0.9rem; border-radius:10px; }
      .action-buy-weak { background:#ecfccb; color:#3f6212; padding:0.75rem 0.9rem; border-radius:10px; }
      .action-sell-strong { background:#fca5a5; color:#7f1d1d; padding:0.75rem 0.9rem; border-radius:10px; }
      .action-sell { background:#fee2e2; color:#7f1d1d; padding:0.75rem 0.9rem; border-radius:10px; }
      .action-sell-weak { background:#fecaca; color:#9f1239; padding:0.75rem 0.9rem; border-radius:10px; }
      .action-hold { background:#fef9c3; color:#713f12; padding:0.75rem 0.9rem; border-radius:10px; }
      .proposal-kicker { font-size:0.85rem; opacity:0.8; }
      .proposal-row {
        display:flex; flex-wrap:wrap; align-items:baseline;
        justify-content:space-between; gap:0.35rem 1.2rem; margin:0.3rem 0 0.1rem;
      }
      .proposal-action { font-size:1.25rem; font-weight:700; }
      .proposal-price { font-size:1.7rem; font-weight:800; letter-spacing:-0.03em; line-height:1.15; }
      .fav-bar {
        min-height: 4.6rem;
        box-sizing: border-box;
        display: flex;
        flex-direction: column;
        justify-content: center;
        align-items: stretch;
        width: 100%;
        text-align: left;
        padding: 0.7rem 0.85rem !important;
      }
      .fav-bar .fav-meta,
      .fav-bar .fav-main {
        display: block;
        width: 100%;
        box-sizing: border-box;
        text-align: left !important;
        font-weight: 800;
        letter-spacing: -0.02em;
        line-height: 1.35;
        margin: 0;
        padding: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }
      .fav-bar .fav-meta { font-size: 0.92rem; opacity: 0.92; }
      .fav-bar .fav-main { font-size: 1.12rem; margin-top: 0.22rem; }
      .fav-bar .fav-main-grid {
        display: grid;
        grid-template-columns: minmax(0, 1.35fr) minmax(0, 1.05fr) minmax(0, 0.85fr);
        gap: 0.15rem 0.45rem;
        width: 100%;
        white-space: nowrap;
      }
      .fav-bar .fav-main-grid > span {
        display: block;
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        text-align: left !important;
        font-weight: 800;
        letter-spacing: -0.02em;
      }
      [data-testid="stMarkdownContainer"]:has(.fav-bar),
      [data-testid="stMarkdownContainer"]:has(.fav-bar) p {
        margin: 0 !important;
        padding: 0 !important;
      }
      div[data-testid="stHorizontalBlock"]:has([class*="st-key-unfav_"]) {
        flex-wrap: nowrap !important;
        align-items: stretch !important;
        gap: 0.4rem !important;
      }
      div[data-testid="stHorizontalBlock"]:has([class*="st-key-unfav_"]) > div:last-child {
        flex: 0 0 3.6rem !important;
        width: 3.6rem !important;
        min-width: 3.6rem !important;
      }
      div[data-testid="stHorizontalBlock"]:has([class*="st-key-unfav_"]) [data-testid="stVerticalBlock"] {
        gap: 0 !important;
      }
      div[class*="st-key-favbar_"] {
        position: relative;
        z-index: 5;
        margin-top: -4.6rem !important;
        height: 4.6rem !important;
        min-height: 4.6rem !important;
        overflow: hidden;
      }
      div[class*="st-key-favbar_"] button {
        width: 100% !important;
        min-height: 4.6rem !important;
        height: 4.6rem !important;
        margin: 0 !important;
        opacity: 0 !important;
        cursor: pointer !important;
        border: none !important;
        box-shadow: none !important;
        background: transparent !important;
      }
      div[class*="st-key-unfav_"] button {
        min-height: 4.6rem !important;
        height: 100% !important;
        margin-top: 0 !important;
        border-radius: 10px !important;
        padding: 0 0.25rem !important;
      }
      .ta-table { width:100%; border-collapse:collapse; font-size:0.92rem; table-layout:auto; }
      .ta-table th, .ta-table td {
        border-bottom:1px solid #e5e7eb; padding:0.5rem 0.4rem;
        text-align:left; vertical-align:top; word-break:break-word;
      }
      .ta-table th { background:#f8fafc; font-weight:600; }
      @media (max-width: 640px) {
        .block-container {
          padding-top: 3.6rem !important;
          padding-left: 0.55rem;
          padding-right: 0.55rem;
        }
        h1 { font-size: 1.28rem !important; line-height: 1.45 !important; }
        div[data-testid="stHorizontalBlock"]:has([class*="st-key-unfav_"]) {
          flex-wrap: nowrap !important;
        }
        .fav-bar .fav-meta { font-size: 0.86rem; }
        .fav-bar .fav-main { font-size: 1.02rem; }
        h2, h3 { font-size: 1.05rem !important; }
        .action-buy-strong, .action-buy, .action-buy-weak,
        .action-sell-strong, .action-sell, .action-sell-weak, .action-hold {
          padding: 0.6rem 0.7rem; font-size: 0.95rem;
        }
        .proposal-action { font-size: 1.12rem; }
        .proposal-price { font-size: 1.45rem; }
      }
      html, body, .stApp,
      [data-testid="stAppViewContainer"],
      [data-testid="stMain"],
      [data-testid="stAppScrollToBottomContainer"],
      section.main {
        overscroll-behavior: none !important;
        overscroll-behavior-y: none !important;
        overscroll-behavior-x: none !important;
      }
      .stPlotlyChart,
      .stPlotlyChart .js-plotly-plot,
      .stPlotlyChart .plotly,
      .stPlotlyChart .svg-container,
      .stPlotlyChart .draglayer,
      .stPlotlyChart .overlay,
      .stPlotlyChart .nsewdrag,
      .stPlotlyChart .nsdrag,
      .stPlotlyChart .ewdrag,
      .stPlotlyChart .nwdrag,
      .stPlotlyChart .nedrag,
      .stPlotlyChart .swdrag,
      .stPlotlyChart .sedrag {
        touch-action: none !important;
        pointer-events: auto !important;
      }
      @media (pointer: coarse), (max-width: 900px) {
        html, body {
          height: 100dvh !important;
          max-height: 100dvh !important;
          overflow: hidden !important;
          overscroll-behavior: none !important;
        }
        .stApp,
        [data-testid="stAppViewContainer"] {
          height: 100dvh !important;
          max-height: 100dvh !important;
          overflow: hidden !important;
          overscroll-behavior: none !important;
        }
        [data-testid="stMain"],
        section.main {
          height: 100% !important;
          max-height: 100% !important;
          overflow-y: auto !important;
          overflow-x: hidden !important;
          overscroll-behavior-y: none !important;
          -webkit-overflow-scrolling: touch;
        }
        [data-testid="stSidebar"] {
          overscroll-behavior: none !important;
        }
        [data-testid="stSidebarContent"],
        [data-testid="stSidebarUserContent"],
        [data-testid="stSidebar"] [data-testid="stVerticalBlock"] {
          overscroll-behavior-y: contain !important;
          -webkit-overflow-scrolling: touch;
        }
      }
    </style>
    """,
    unsafe_allow_html=True,
)

components.html(
    """
<script>
(function() {
  var win, doc;
  try {
    win = window.parent && window.parent.document ? window.parent : window;
    doc = win.document;
  } catch (e) {
    win = window;
    doc = document;
  }
  function closest(el, sel) {
    try { return el && el.closest ? el.closest(sel) : null; } catch (e) { return null; }
  }
  function inSidebar(el) {
    return !!closest(el, '[data-testid="stSidebar"]');
  }
  function plotOf(el) {
    return closest(el, ".js-plotly-plot, .stPlotlyChart");
  }
  function zooming(plot) {
    if (!plot) return false;
    var active = plot.querySelector(".modebar-btn.active");
    if (!active) return false;
    var title = (
      active.getAttribute("data-title") ||
      active.getAttribute("data-attr") ||
      active.getAttribute("aria-label") ||
      ""
    ).toLowerCase();
    return /zoom|pan|확대|이동/.test(title);
  }
  function applyPlot() {
    doc.querySelectorAll(".js-plotly-plot").forEach(function(plot) {
      plot.style.setProperty("touch-action", "none", "important");
      plot.querySelectorAll(".nsewdrag,.draglayer,.overlay,.svg-container,.plotly").forEach(function(el) {
        el.style.setProperty("touch-action", "none", "important");
        el.style.setProperty("pointer-events", "auto", "important");
      });
    });
  }
  function mainEl() {
    return doc.querySelector("[data-testid='stMain']")
      || doc.querySelector("section.main")
      || doc.querySelector("[data-testid='stAppViewContainer']")
      || doc.scrollingElement;
  }
  function snapChrome() {
    try { win.scrollTo(0, 0); } catch (e) {}
    try {
      if (doc.documentElement) doc.documentElement.scrollTop = 0;
      if (doc.body) doc.body.scrollTop = 0;
    } catch (e) {}
    var main = mainEl();
    if (main && main.scrollTop < 0) main.scrollTop = 0;
  }
  var startY = 0;
  function onStart(e) {
    if (e.touches && e.touches.length) startY = e.touches[0].clientY;
  }
  function onMove(e) {
    if (!e.touches || !e.touches.length) return;
    var t = e.target;
    if (inSidebar(t)) return;
    var plot = plotOf(t);
    if (plot && !zooming(plot)) {
      e.preventDefault();
      return;
    }
    var y = e.touches[0].clientY;
    var main = mainEl();
    var top = !main || (main.scrollTop || 0) <= 0;
    if (top && y > startY + 4) e.preventDefault();
  }
  function onEnd() { snapChrome(); }
  applyPlot();
  if (doc.documentElement.dataset.taTouchGuard !== "1") {
    doc.documentElement.dataset.taTouchGuard = "1";
    doc.addEventListener("touchstart", onStart, {passive: true, capture: true});
    doc.addEventListener("touchmove", onMove, {passive: false, capture: true});
    doc.addEventListener("touchend", onEnd, {passive: true, capture: true});
    doc.addEventListener("touchcancel", onEnd, {passive: true, capture: true});
    try {
      new MutationObserver(applyPlot).observe(doc.body, {
        subtree: true,
        childList: true,
        attributes: true,
        attributeFilter: ["class"],
      });
    } catch (e) {}
    setInterval(applyPlot, 1500);
  }
})();
</script>
    """,
    height=0,
)

if st.button("새로고침", key="app_refresh_top", use_container_width=True):
    reset_yahoo_gate()
    try:
        st.cache_data.clear()
    except Exception:
        pass
    st.session_state._auto_run = True
    st.rerun()
st.title(APP_NAME)
st.caption(
    "조회 시점의 현재가를 기준으로 추세선·지지/저항·매물대를 보고 "
    "매수 / 매도 / 홀딩을 제안합니다. "
    f"{lookback_bar_caption()} 투자 자문이 아닙니다."
)
if st.session_state.get("_prefs_await_ls"):
    st.info(
        "이 브라우저에 저장해 둔 코드를 확인하는 중입니다. "
        "잠깐 뒤 이전 코드가 다시 붙습니다. 안 되면 왼쪽 **이 코드로 불러오기**에 예전 코드를 넣으세요."
    )
    if st.button("저장된 코드가 없으면 새로 시작", key="prefs_skip_ls"):
        st.session_state._prefs_skip_browser = True
        st.session_state._prefs_await_ls = False
        st.session_state._prefs_boot = False
        st.rerun()


def _fav_choice_label(item: dict) -> str:
    ticker = str(item.get("ticker") or "")
    name = str(item.get("name") or ticker).strip()
    market = str(item.get("market") or "")
    mname = {"KR": "한국", "US": "미국", "CRYPTO": "코인"}.get(market, market)
    if not name or name.upper() == ticker.upper():
        core = ticker
    elif ticker and ticker in name:
        core = name
    else:
        core = f"{name} ({ticker})"
    return f"{mname} · {core}" if mname else core


def _fav_choice_key(item: dict) -> str:
    return f"{item.get('market')}|{item.get('ticker')}"


def _clear_custom_ticker() -> None:
    st.session_state.kr_search = ""
    st.session_state.us_custom = ""
    st.session_state.crypto_custom = ""
    raw = str(st.session_state.get("fav_pick_all") or "")
    market = raw.split("|", 1)[0] if "|" in raw else ""
    for label, code in MARKETS.items():
        if code == market:
            st.session_state.market_pick = label
            break


PLOTLY_CONFIG = {
    "displayModeBar": True,
    "displaylogo": False,
    "responsive": True,
    "scrollZoom": False,
    "doubleClick": "reset",
    "modeBarButtonsToRemove": ["lasso2d", "select2d"],
}


def _show_chart(fig) -> None:
    """기본은 드래그·터치로 확대되지 않고, 툴바 확대 버튼을 누른 뒤에만 확대된다."""
    try:
        fig.update_layout(dragmode=False)
    except Exception:
        pass
    kw = dict(use_container_width=True, config=PLOTLY_CONFIG)
    try:
        st.plotly_chart(fig, on_select="ignore", **kw)
    except TypeError:
        st.plotly_chart(fig, **kw)


def _show_table(df: pd.DataFrame) -> None:
    if df is None or getattr(df, "empty", True):
        return
    html = df.to_html(index=False, escape=True, classes="ta-table", border=0)
    st.markdown(html, unsafe_allow_html=True)


def _kv_table(pairs: list[tuple[str, str]]) -> None:
    _show_table(pd.DataFrame(pairs, columns=["항목", "값"]))


def _transpose_records(rows: list[dict], index_key: str = "기간") -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    periods = [str(r.get(index_key) or "") for r in rows]
    keys = [k for k in rows[0].keys() if k != index_key]
    data = {"항목": keys}
    for rec, period in zip(rows, periods):
        data[period] = [rec.get(k) for k in keys]
    return pd.DataFrame(data)


class _EmptyBars(RuntimeError):
    """빈 봉은 Streamlit 캐시에 넣지 않는다. 예외는 캐시되지 않는다."""


@st.cache_data(ttl=600, show_spinner=False)
def _cached_ohlcv(market: str, ticker: str, as_of_iso: str, lookback_days: int, timeframe: str, _ver: str = "1h1m"):
    df, meta = fetch_ohlcv(
        market,
        ticker,
        date.fromisoformat(as_of_iso),
        lookback_days,
        timeframe=timeframe,
    )
    if df is None or getattr(df, "empty", True):
        raise _EmptyBars("봉 없음")
    return df, meta


@st.cache_data(ttl=90, show_spinner=False)
def _cached_spot(market: str, ticker: str):
    px, src = fetch_spot_price(market, ticker)
    if not px:
        raise RuntimeError("no_spot")
    return px, src


def _load_ohlcv(
    market: str,
    ticker: str,
    as_of,
    lookback_days: int,
    timeframe: str,
    retries: int = 2,
    cached: bool = True,
):
    last_meta = {"ticker": ticker, "name": ticker, "timeframe": timeframe}
    as_of_iso = as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of)
    as_day = date.fromisoformat(str(as_of_iso)[:10])
    tries = 1 + max(0, int(retries))
    for i in range(tries):
        if i:
            if deadline_passed():
                break
            time.sleep(min(0.8 * i, 2.4))
        try:
            if cached:
                df, meta = _cached_ohlcv(market, ticker, as_of_iso, lookback_days, timeframe)
            else:
                df, meta = fetch_ohlcv(market, ticker, as_day, lookback_days, timeframe)
            if df is not None and not getattr(df, "empty", True):
                return df.copy(), dict(meta)
        except Exception:
            pass
    return pd.DataFrame(), last_meta


def _quick_signal(
    market: str,
    ticker: str,
    as_of,
    lookback_days: int,
    timeframe: str,
    rule: dict,
    cached: bool = True,
    load_retries: int = 2,
) -> dict:
    as_of = min(as_of, market_today(market))
    try:
        df, meta = _load_ohlcv(
            market, ticker, as_of, lookback_days, timeframe, retries=load_retries, cached=cached
        )
        df = df.copy()
        meta = dict(meta)
        tf = str(meta.get("timeframe") or timeframe)
    except Exception as exc:
        return {"market": market, "ticker": ticker, "name": ticker, "error": str(exc)}
    if df.empty:
        return {"market": market, "ticker": ticker, "name": ticker, "error": "봉 없음"}
    last_bar_price = float(df["close"].iloc[-1])
    is_live = as_of == market_today(market)
    spot_price = last_bar_price
    spot_source = "해당일 종가"
    if is_live:
        try:
            if cached:
                live_px, live_src = _cached_spot(market, ticker)
            else:
                live_px, live_src = fetch_spot_price(market, ticker)
        except Exception:
            live_px, live_src = None, ""
        if live_px:
            spot_price, spot_source = live_px, live_src
        trimmed = drop_incomplete_session(df, as_of)
        if trimmed is not None and not trimmed.empty:
            df = trimmed
    try:
        analysis = analyze(
            df,
            as_of=as_of,
            spot_price=spot_price,
            price_source=spot_source,
            live=is_live,
            lookback_days=lookback_days,
        )
        six_month_chg = None
        try:
            src_6m = df
            src_6m, _ = _load_ohlcv(market, ticker, as_of, 220, "1d", retries=1, cached=cached)
            if src_6m is None or getattr(src_6m, "empty", True):
                src_6m = df
            six_month_chg = period_return(src_6m, as_of, spot_price, 180)
        except Exception:
            six_month_chg = period_return(df, as_of, spot_price, 180)
        signal = _make_signal(
            analysis,
            six_month_chg,
            lookback_days,
            rule,
            market=market,
            ticker=ticker,
            live=is_live,
            use_options=_want_option_walls(market, as_of),
            df_1m=_load_df_1m(
                market, ticker, as_of, lookback_days, tf, live=is_live, cached=cached
            ),
        )
    except Exception as extra:
        return {
            "market": market,
            "ticker": ticker,
            "name": meta.get("name") or ticker,
            "error": str(extra),
        }
    return {
        "market": market,
        "ticker": str(meta.get("ticker") or ticker),
        "name": str(meta.get("name") or ticker),
        "action": signal.action,
        "action_base": getattr(signal, "action_base", None) or signal.action,
        "score_pct": signal.score_pct,
        "score_pct_base": int(getattr(signal, "score_pct_base", None) or signal.score_pct),
        "option_applied": bool(getattr(signal, "option_applied", False)),
        "price": analysis.price,
        "price_label": analysis.price_label,
        "warning": next((r for r in (signal.reasons or []) if str(r).startswith("⚠️ 하락 중 반복 매수")), ""),
        "error": None,
    }


class TickerTimeout(Exception):
    """종목 하나가 정해진 시간 안에 끝나지 않았을 때."""


FAV_TICKER_TIMEOUT_SEC = 45.0
FAV_LOAD_RETRIES = 1


def _parallel_jobs(
    jobs: list,
    worker,
    label: str,
    *,
    per_job_timeout: float | None = None,
    on_done=None,
    on_update=None,
) -> list:
    """여러 종목을 동시에 돌린다. jobs는 (표시이름, payload). 순서는 그대로 돌려준다.

    per_job_timeout: 종목마다 시작한 뒤 이 초가 지나면 TickerTimeout 으로 처리하고 다음으로 넘어간다
      (느린 종목 하나가 전체를 막지 않는다). 늦게 끝난 결과는 on_done 으로만 전달된다.
    on_done(i, result): 종목이 끝날 때마다 워커 스레드에서 부른다(타임아웃은 메인에서). 저장용.
    on_update(done_idx, running_idx): 메인 스레드에서 상태가 바뀔 때마다 부른다. 화면 갱신용.
    """
    n = len(jobs)
    if n == 0:
        return []
    out: list = [None] * n
    bar = st.progress(0, text=label)
    max_workers = min(8, max(1, n))
    inbox: "queue.Queue" = queue.Queue()
    finished: set[int] = set()
    started: dict[int, float] = {}

    def _call_done(i: int, res) -> None:
        if on_done is None:
            return
        try:
            on_done(i, res)
        except Exception:
            pass

    def _run(i: int, payload) -> None:
        if per_job_timeout:
            set_deadline(time.monotonic() + float(per_job_timeout))
        try:
            res = worker(payload)
        except Exception as extra:
            res = extra
        _call_done(i, res)
        inbox.put((i, res))

    nxt = 0
    first = True
    while len(finished) < n:
        while nxt < n and len(started) - len([j for j in started if j in finished]) < max_workers:
            started[nxt] = time.monotonic()
            threading.Thread(target=_run, args=(nxt, jobs[nxt][1]), daemon=True).start()
            nxt += 1
        changed = False
        try:
            i, res = inbox.get(timeout=0.4)
            if i not in finished:
                out[i] = res
                finished.add(i)
                changed = True
        except queue.Empty:
            pass
        if per_job_timeout:
            now = time.monotonic()
            for j, t0 in list(started.items()):
                if j not in finished and now - t0 > per_job_timeout:
                    err = TickerTimeout(f"시간 초과 ({int(per_job_timeout)}초) · 이 종목만 건너뜀")
                    out[j] = err
                    finished.add(j)
                    _call_done(j, err)
                    changed = True
        running = [j for j in started if j not in finished]
        names = [str(jobs[j][0]) for j in running][:3]
        extra_n = max(0, len(running) - len(names))
        tail = ""
        if names:
            tail = " · 계산 중: " + ", ".join(names) + (f" 외 {extra_n}" if extra_n else "")
        if on_update is not None and (changed or first):
            try:
                on_update(set(finished), set(running))
            except Exception:
                pass
        first = False
        bar.progress(min(len(finished) / n, 1.0), text=f"{label} {len(finished)}/{n}{tail}")
    bar.empty()
    return out


def _render_fav_add() -> None:
    st.markdown("**종목 추가**")
    mlab = st.radio("시장", list(MARKETS.keys()), horizontal=True, key="favadd_market")
    market = MARKETS[mlab]
    ticker = ""
    name = ""
    if market == "KR":
        query = st.text_input("종목명 또는 코드", key="favadd_kr_q", placeholder="예: 삼성전자, 005930")
        if query.strip():
            try:
                hits = search_kr(query.strip())
            except Exception as extra:
                st.warning(f"검색 실패: {extra}")
                hits = None
            if hits is not None and not hits.empty:
                options = [f"{r.Name} ({r.Code})" for r in hits.itertuples()]
                picked = st.selectbox("검색 결과", options, key="favadd_kr_pick")
                ticker = picked.split("(")[-1].rstrip(")")
                name = picked.rsplit(" (", 1)[0]
            else:
                st.caption("검색 결과가 없습니다.")
    elif market == "US":
        ticker = st.text_input("티커", key="favadd_us", placeholder="예: AAPL, NVDA").strip().upper()
        name = ticker
    else:
        ticker = st.text_input("심볼", key="favadd_crypto", placeholder="예: BTC, ETH").strip().upper()
        info = CRYPTO.get(ticker)
        name = f"{info['name']} ({ticker})" if info else ticker
    if ticker and st.button("★ 즐겨찾기 추가", type="primary", key="favadd_btn"):
        if _is_fav(market, ticker):
            st.info("이미 즐겨찾기에 있습니다.")
        else:
            _add_fav(market, ticker, name or ticker)
            if st.session_state.pop("_fav_full", False):
                st.warning(f"즐겨찾기는 {MAX_FAVORITES}개까지입니다.")
            else:
                st.rerun()
    st.markdown("---")


def _fav_row_key(market: str, ticker: str) -> str:
    return f"{market}|{ticker}"


def _fav_bar_markup(
    css_class: str,
    meta: str,
    main: str = "",
    *,
    price: str = "",
    action: str = "",
    score: str = "",
) -> str:
    meta_e = html.escape(str(meta))
    if price or action or score:
        body = (
            "<div class='fav-main fav-main-grid'>"
            f"<span>{html.escape(price)}</span>"
            f"<span>{html.escape(action)}</span>"
            f"<span>{html.escape(score)}</span>"
            "</div>"
        )
    else:
        body = f"<div class='fav-main'>{html.escape(str(main))}</div>"
    return f"<div class='{css_class} fav-bar'><div class='fav-meta'>{meta_e}</div>{body}</div>"


def _fav_bar_html(row: dict, *, analyzed: bool, note: str = "", main: str = "") -> tuple[str, bool, str]:
    """즐겨찾기 색 막대 한 줄의 HTML. (html, 눌러서 이동 가능한지, 종류) 를 돌려준다."""
    name = row.get("name") or row.get("ticker")
    meta = f"{name} ({row.get('ticker')})" + (f" · {note}" if note else "")
    css = "action-hold"
    text = main or "아직 분석하지 않음"
    clickable = False
    kind = "hold"
    if not analyzed:
        pass
    elif row.get("error"):
        text = f"계산 실패: {row['error']}"
    else:
        action = row.get("action") or "홀딩"
        action_base = row.get("action_base") or action
        kind = FAVBAR_KIND.get(action, "hold")
        css = ACTION_CLASS.get(action, "action-hold")
        price_txt = _fmt(row["price"]) if row.get("price") else "-"
        label = (row.get("price_label") or "").strip() or "가격"
        clickable = True
        if row.get("option_applied"):
            act_txt = f"기존 {action_base} {row.get('score_pct_base')}%"
            sc_txt = f"옵션 {action} {row.get('score_pct')}%"
        else:
            act_txt = f"제안 {action}"
            sc_txt = f"합산 {row.get('score_pct')}%"
        return (
            _fav_bar_markup(css, meta, price=f"{label} {price_txt}", action=act_txt, score=sc_txt),
            clickable,
            kind,
        )
    return _fav_bar_markup(css, meta, text), clickable, kind


def _render_fav_row(row: dict, as_of, *, analyzed: bool, jump_page: str = "종목 분석", key_prefix: str = "") -> None:
    cols = st.columns([6, 1], gap="small", vertical_alignment="center")
    safe = f"{key_prefix}{row['market']}_{str(row.get('ticker') or '').replace('.', '_')}"
    name = row.get("name") or row.get("ticker")
    bar_html, clickable, kind = _fav_bar_html(row, analyzed=analyzed)
    with cols[0]:
        st.markdown(bar_html, unsafe_allow_html=True)
        if clickable and row.get("warning"):
            st.caption(row["warning"])
        if clickable:
            if st.button(
                "이 종목 분석",
                key=f"favbar_{kind}_{safe}",
                use_container_width=True,
                help="이 종목 분석 화면으로 이동합니다.",
            ):
                st.session_state._jump_analysis = {
                    "market": row["market"],
                    "ticker": row["ticker"],
                    "name": name,
                    "as_of": as_of.isoformat(),
                    "page": jump_page,
                }
                st.rerun()
    with cols[1]:
        st.button(
            "삭제",
            key=f"unfav_{row['market']}_{row['ticker']}",
            on_click=partial(_remove_fav, row["market"], row["ticker"]),
            use_container_width=True,
        )


def _current_fav_board(board_key: str) -> dict:
    """화면 세션의 결과 보드. 세션이 새로 열렸거나(새로고침) 분석이 끊겼으면 저장 파일에서 이어받는다."""
    board = st.session_state.get(board_key) or {}
    try:
        uid = normalize_uid(st.session_state.get("prefs_uid"))
        if uid and (not board or board.get("partial")):
            disk = load_fav_board(uid, board_key)
            if disk and (
                not board
                or (disk.get("run_id") == board.get("run_id") and float(disk.get("ts") or 0) > float(board.get("ts") or 0))
            ):
                st.session_state[board_key] = disk
                board = disk
    except Exception:
        pass
    return board


def _render_favorites(
    as_of,
    lookback_days: int,
    timeframe: str,
    lookback_label: str,
    rule: dict,
    *,
    title: str = "즐겨찾기",
    board_key: str = "fav_board",
    run_key: str = "fav_run_btn",
    jump_page: str = "종목 분석",
) -> None:
    st.subheader(title)
    st.caption(
        f"조회 기간 {lookback_label} · 분석일 {as_of} · "
        "추가만 하면 목록에만 들어갑니다. **분석하기**를 누를 때마다 시세를 다시 받습니다. "
        "색 막대를 누르면 그 종목 분석으로 갑니다. "
        "미국 종목은 매수/매도일 때 기존 제안과 옵션 반영 제안을 같이 표시합니다."
    )
    _render_fav_add()
    favs = _fav_list()
    if not favs:
        st.info("아직 즐겨찾기한 종목이 없습니다. 위에서 검색해 추가하세요.")
        return
    run = st.button("분석하기", type="primary", width="stretch", key=run_key)
    live_ph = st.empty()
    if run:
        _cached_ohlcv.clear()
        _cached_spot.clear()
        _cached_option_walls.clear()
        reset_yahoo_gate()
        rule_c = copy.deepcopy(rule)
        jobs = []
        for item in favs:
            name = item.get("name") or item.get("ticker")
            spec = resolve_lookback(lookback_label, item.get("market"))
            jobs.append(
                (
                    name,
                    {
                        "market": item["market"],
                        "ticker": item["ticker"],
                        "name": name,
                        "as_of": as_of,
                        "lookback_days": int(spec["days"]),
                        "timeframe": str(spec["timeframe"]),
                        "rule": rule_c,
                    },
                )
            )

        def _fav_job(payload: dict) -> dict:
            row = _quick_signal(
                payload["market"],
                payload["ticker"],
                payload["as_of"],
                payload["lookback_days"],
                payload["timeframe"],
                payload["rule"],
                cached=False,
                load_retries=FAV_LOAD_RETRIES,
            )
            row["name"] = payload["name"] or row.get("name") or payload["ticker"]
            return row

        # 이전 결과는 분석 중에도 화면에 남긴다. 같은 조건이면 저장 보드의 바탕으로도 쓴다.
        prev_board = _current_fav_board(board_key)
        prev_rows = {
            (r.get("fav_key") or _fav_row_key(r.get("market"), r.get("ticker"))): r
            for r in (prev_board.get("results") or [])
        }
        keys = [_fav_row_key(item["market"], item["ticker"]) for item in favs]
        same_prev = (
            prev_board.get("as_of") == as_of.isoformat() and prev_board.get("lookback") == lookback_label
        )
        writer = FavBoardWriter(
            st.session_state.get("prefs_uid"),
            board_key,
            as_of.isoformat(),
            lookback_label,
            keys,
            {k: prev_rows[k] for k in keys if k in prev_rows} if same_prev else {},
        )

        def _row_of(item: dict, res) -> dict:
            fav_key = _fav_row_key(item["market"], item["ticker"])
            if isinstance(res, dict):
                return {**res, "fav_key": fav_key}
            return {
                "market": item["market"],
                "ticker": item["ticker"],
                "name": item.get("name") or item["ticker"],
                "error": str(res)[:160],
                "fav_key": fav_key,
            }

        def _on_done(i: int, res) -> None:  # 끝나는 즉시 파일에 저장 (새로고침·끊김 대비)
            writer.put(keys[i], _row_of(favs[i], res))

        def _on_update(done_idx: set, running_idx: set) -> None:  # 이전 카드를 지우지 않고 갱신
            parts = []
            for idx, item in enumerate(favs):
                key = keys[idx]
                if key in writer.fresh:
                    html_, _c, _k = _fav_bar_html(writer.rows[key], analyzed=True)
                elif key in prev_rows:
                    html_, _c, _k = _fav_bar_html(prev_rows[key], analyzed=True, note="이전 결과 · 갱신 중" if idx in running_idx else "이전 결과 · 대기 중")
                else:
                    html_, _c, _k = _fav_bar_html(item, analyzed=False, main="계산 중…" if idx in running_idx else "대기 중…")
                parts.append(html_)
            live_ph.markdown("".join(parts), unsafe_allow_html=True)
            st.session_state[board_key] = writer.board()

        _on_update(set(), set())
        _parallel_jobs(
            jobs,
            _fav_job,
            "즐겨찾기 계산 중",
            per_job_timeout=FAV_TICKER_TIMEOUT_SEC,
            on_done=_on_done,
            on_update=_on_update,
        )
        writer.finish()
        st.session_state[board_key] = writer.board()
        live_ph.empty()
        results = st.session_state[board_key]["results"]
        n_fail = sum(1 for r in results if r.get("error"))
        slow = [r.get("name") or r.get("ticker") for r in results if str(r.get("error") or "").startswith("시간 초과")]
        if slow:
            st.warning(
                f"{len(slow)}종목은 시간 안에 받지 못해 건너뛰었습니다: {', '.join(map(str, slow))}. "
                "나머지는 정상입니다. **분석하기**를 다시 누르면 다시 받습니다."
            )
        if n_fail - len(slow) > 0:
            st.warning(f"{n_fail - len(slow)}종목은 시세를 받지 못했습니다. **분석하기**를 다시 누르면 전부 다시 받습니다.")
    board = _current_fav_board(board_key)
    if board.get("partial") and not run:
        st.caption("분석이 중간에 끊겼습니다. 끝난 종목은 새 결과, 나머지는 이전 결과입니다. **분석하기**를 다시 누르면 전체를 갱신합니다.")
    same_ctx = (
        board.get("as_of") == as_of.isoformat()
        and board.get("lookback") == lookback_label
    )
    by_key = {}
    if same_ctx:
        for row in board.get("results") or []:
            by_key[row.get("fav_key") or _fav_row_key(row.get("market"), row.get("ticker"))] = row
    elif board:
        st.caption("시점이나 조회 기간이 바뀌었습니다. 다시 **분석하기**를 누르면 이 조건으로 계산합니다.")
    for item in favs:
        key = _fav_row_key(item["market"], item["ticker"])
        row = by_key.get(key)
        if row:
            _render_fav_row(row, as_of, analyzed=True, jump_page=jump_page, key_prefix=run_key)
        else:
            _render_fav_row(item, as_of, analyzed=False, jump_page=jump_page, key_prefix=run_key)


def _market_name(code: str) -> str:
    for label, key in MARKETS.items():
        if key == code:
            return label
    return code or "-"


def _sim_currency(market: str) -> str:
    """KR는 원, 미국 주식·코인은 달러."""
    return "KRW" if market == "KR" else "USD"


def _fmt_ccy(amount: float, ccy: str) -> str:
    if ccy == "KRW":
        return f"{amount:+,.0f}원"
    return f"${amount:+,.2f}"


def _strategy_pnl(result) -> tuple[float, float, float]:
    invested = float(getattr(result, "invested", 0) or 0)
    pnl = float(result.realized or 0) + float(result.m2m or 0)
    pct = (pnl / invested * 100.0) if invested else 0.0
    return invested, pnl, pct


@st.cache_data(ttl=600, show_spinner=False)
def _cached_spy_hold(start_iso: str, end_iso: str) -> tuple[float | None, str]:
    return spy_hold_return(date.fromisoformat(start_iso), date.fromisoformat(end_iso))


@st.cache_data(ttl=600, show_spinner=False)
def _cached_usdkrw(as_of_iso: str) -> tuple[float | None, str, str]:
    rate, src, when = fetch_usdkrw(date.fromisoformat(as_of_iso))
    return rate, src, when.isoformat() if when else ""


def _show_spy_compare(results: list, start: date, end: date, overall_pct: float | None = None) -> None:
    spy_pct, spy_err = _cached_spy_hold(start.isoformat(), end.isoformat())
    st.subheader("S&P 500 (SPY) 비교")
    if spy_pct is None:
        st.info(f"SPY 동일기간 수익을 받지 못했습니다: {spy_err or '알 수 없음'}")
        return
    ok = [r for r in results if not getattr(r, "error", None)]
    if overall_pct is None and len(ok) == 1:
        _inv, _pnl, overall_pct = _strategy_pnl(ok[0])
    elif overall_pct is None and ok:
        overall_pct, _pcts = _weighted_return(ok)
    has = overall_pct is not None
    rows = [
        {
            "구분": "전략" if len(ok) != 1 else f"{ok[0].name} 전략",
            "수익률": f"{overall_pct:+.2f}%" if has else "-",
        },
        {"구분": "SPY 매수 후 보유", "수익률": f"{spy_pct:+.2f}%"},
    ]
    if has:
        rows.append({"구분": "차이 (전략−SPY)", "수익률": f"{overall_pct - spy_pct:+.2f}%p"})
    _show_table(pd.DataFrame(rows))
    with st.container(horizontal=True):
        st.metric(
            "전략 수익률",
            f"{overall_pct:+.2f}%" if has else "-",
            f"{overall_pct - spy_pct:+.2f}%p vs SPY" if has else None,
            border=True,
        )
        st.metric("SPY 보유", f"{spy_pct:+.2f}%", border=True)
        beat = "지수보다 나음" if has and overall_pct >= spy_pct else "지수보다 못함"
        st.metric("상대평가", beat if has else "-", border=True)
    if has:
        _show_chart(build_return_vs_spy_fig(overall_pct, spy_pct, "전략" if len(ok) != 1 else (ok[0].name or "전략")))
    if len(ok) > 1:
        names, pcts = [], []
        for result in ok:
            _inv, _pnl, pct = _strategy_pnl(result)
            names.append(str(result.name or result.ticker))
            pcts.append(pct)
        if names:
            _show_chart(build_ticker_vs_spy_fig(names, pcts, spy_pct))
    st.caption(
        f"{start} ~ {end} SPY(SPDR S&P 500 ETF)를 기간 첫날 사서 끝날까지 보유한 수익률과 비교합니다. "
        "여러 종목일 때 전체 수익률은 설정한 비중으로 종목 수익률을 가중 평균합니다."
    )


def _fmt_qty(qty, market: str = "") -> str:
    try:
        q = float(qty)
    except (TypeError, ValueError):
        return "-"
    if str(market or "").upper() == "CRYPTO" or abs(q - round(q)) > 1e-9:
        txt = f"{q:.8f}".rstrip("0").rstrip(".")
        return txt or "0"
    return f"{int(round(q)):,}"


def _sim_qty_caption(start: date, end: date, lookback_label: str, sim: dict) -> str:
    return (
        f"{start} ~ {end} · 조회 {lookback_label} · "
        f"매수 {sim['buy_weak']}/{sim['buy_mid']}/{sim['buy_strong']}주 · "
        f"잔량 {sim['share_cut']}주 이상 "
        f"{sim['sell_weak_pct']}/{sim['sell_mid_pct']}/{sim['sell_strong_pct']}% · "
        f"미만 {sim['sell_weak_qty']}/{sim['sell_mid_qty']}/{sim['sell_strong_qty']}주"
    )


def _show_sim_result(result, *, with_spy: bool = True) -> None:
    if result.error:
        st.error(result.error)
        return
    _inv, _pnl, pct = _strategy_pnl(result)
    _kv_table(
        [
            ("종목", f"{result.name} ({result.ticker})"),
            ("잔량", f"{_fmt_qty(result.shares, getattr(result, 'market', ''))}주"),
            ("평단", _fmt(result.avg) if result.shares else "-"),
            ("종료가", _fmt(result.last_px)),
            ("수익률", f"{pct:+.2f}%" if _inv else "-"),
            ("거래일", f"{result.days}일"),
        ]
    )
    counts = result.counts or {}
    st.caption(
        f"{result.name} ({result.ticker}) · 거래일 {result.days}일 · "
        + " · ".join(f"{k} {v}" for k, v in counts.items())
    )
    trades = result.trades or []
    marks = list(getattr(result, "signals", None) or [])
    if not marks:
        marks = [
            t
            for t in trades
            if str(t.get("체결")) in ("매수", "매도", "잔량0")
        ]
    # 표시 전용: 반복 매수 신호는 차트·신호 목록에서 뺀다 (매매·수익률은 그대로)
    repeat_hidden = [m for m in marks if m.get("반복매수")]
    if repeat_hidden:
        marks = [m for m in marks if not m.get("반복매수")]
    chart_df = getattr(result, "chart_df", None)
    if chart_df is not None and not getattr(chart_df, "empty", True):
        _show_chart(
            build_sim_chart(
                chart_df,
                marks,
                f"{result.name} · {result.start} ~ {result.end}",
            )
        )
        st.caption(
            "초록 ▲ 매수 신호 · 빨강 ▼ 매도 신호. 약한/보통/강할수록 마커가 큽니다."
            + (
                f" 반복 매수 신호 {len(repeat_hidden)}개는 표시에서 뺐습니다"
                " (수량·수익률 계산에는 그대로 들어갑니다)."
                if repeat_hidden
                else ""
            )
        )
    else:
        st.info("기간 차트를 그릴 일봉이 없습니다. 시뮬레이션을 다시 실행하세요.")
    fills = {str(t.get("날짜")): t for t in trades}

    def _signal_rows(actions: tuple) -> list:
        out = []
        for s in marks:
            if str(s.get("신호") or "") not in actions:
                continue
            row = dict(s)
            fill = fills.get(str(s.get("날짜"))) or {}
            if fill.get("체결"):
                row["체결"] = fill.get("체결")
                row["수량"] = fill.get("수량")
                row["잔량"] = fill.get("잔량")
                row["평단"] = fill.get("평단")
            out.append(row)
        return out

    buys = _signal_rows(BUY_ACTIONS)
    sells = _signal_rows(SELL_ACTIONS)

    def _trade_table(rows: list) -> pd.DataFrame:
        df_t = pd.DataFrame(rows)
        if df_t.empty:
            return df_t
        if "가격" in df_t.columns:
            df_t["가격"] = df_t["가격"].map(lambda x: f"{x:,.0f}")
        if "평단" in df_t.columns:
            df_t["평단"] = df_t["평단"].map(lambda x: f"{x:,.0f}")
        return df_t

    st.markdown(f"**매수 신호 ({len(buys)})**")
    if buys:
        _show_table(_trade_table(buys))
        st.caption(" · ".join(t["날짜"] for t in buys))
    else:
        st.info("매수 신호가 없습니다.")
    st.markdown(f"**매도 신호 ({len(sells)})**")
    if sells:
        _show_table(_trade_table(sells))
        filled = [t for t in sells if t.get("체결") == "매도"]
        skipped = [t for t in sells if t.get("체결") == "잔량0"]
        if filled:
            st.caption("체결: " + " · ".join(t["날짜"] for t in filled))
        if skipped:
            st.caption("잔량 0: " + " · ".join(t["날짜"] for t in skipped))
    else:
        st.info("매도 신호가 없습니다.")
    if with_spy and not result.error:
        _show_spy_compare([result], result.start, result.end)


def _show_sim_favorites(results: list) -> None:
    overall, _pct_map = _weighted_return(results)
    weights = _normalized_fav_weights()
    rows = []
    names, pcts = [], []
    for result in results:
        market = getattr(result, "market", "") or ""
        key = _fav_row_key(market, result.ticker)
        w = float(weights.get(key) or 0) * 100.0
        if result.error:
            rows.append(
                {
                    "종목": result.name or result.ticker,
                    "시장": _market_name(market),
                    "비중%": f"{w:.1f}",
                    "평단": "-",
                    "수익률": "-",
                    "비고": result.error,
                }
            )
            continue
        _inv, _pnl, pct = _strategy_pnl(result)
        avg = getattr(result, "avg", 0) or 0
        shares = getattr(result, "shares", 0) or 0
        rows.append(
            {
                "종목": f"{result.name} ({result.ticker})",
                "시장": _market_name(market),
                "비중%": f"{w:.1f}",
                "평단": _fmt(avg) if shares else "-",
                "수익률": f"{pct:+.2f}%",
                "비고": "" if _inv else "매수 없음",
            }
        )
        names.append(str(result.name or result.ticker))
        pcts.append(pct)
    st.subheader("종목 요약")
    with st.container(horizontal=True):
        st.metric("전체 수익률", f"{overall:+.2f}%" if overall is not None else "-", border=True)
        st.metric("종목 수", f"{len(results)}종목", border=True)
    st.caption("전체 수익률은 종목별 수익률을 왼쪽에서 정한 비중으로 가중 평균한 값입니다. 손익 금액은 넣지 않습니다.")
    _show_table(pd.DataFrame(rows))
    if names:
        _show_chart(build_plan_return_fig(names, pcts))
    starts = [r.start for r in results if getattr(r, "start", None)]
    ends = [r.end for r in results if getattr(r, "end", None)]
    if starts and ends:
        _show_spy_compare(results, min(starts), max(ends), overall_pct=overall)
    for result in results:
        title = f"{result.name} ({result.ticker})"
        if result.error:
            title += " · 실패"
        else:
            _inv, _pnl, pct = _strategy_pnl(result)
            avg = getattr(result, "avg", 0) or 0
            shares = getattr(result, "shares", 0) or 0
            avg_txt = f" · 평단 {_fmt(avg)}" if shares else ""
            title += f" · 수익률 {pct:+.2f}%{avg_txt}"
        with st.expander(title, expanded=False):
            _show_sim_result(result, with_spy=False)


def _render_simulation(
    market: str,
    ticker: str,
    display_name: str,
    start: date,
    end: date,
    lookback_days: int,
    timeframe: str,
    lookback_label: str,
    rule: dict,
    sim: dict,
    run: bool,
    scope: str = "선택한 종목",
    use_options: bool = False,
) -> None:
    st.subheader("시뮬레이션")
    eval_txt = "옵션 월 포함" if use_options else "기존 규칙만"
    st.caption(
        "매일 조회 기간만큼만 보고 신호를 낸 뒤, 설정한 수량으로 사고팝니다. "
        f"평가는 **{eval_txt}**. 배점·매수/매도 컷은 왼쪽 값을 그대로 씁니다."
        + (
            " 옵션은 미국 주식만, 시뮬 종료일 기준 현재 체인을 전 기간에 같이 씁니다. "
            "홀딩인 날에는 옵션을 넣지 않습니다."
            if use_options
            else ""
        )
    )
    qty_txt = _sim_qty_caption(start, end, lookback_label, sim)
    favs = _fav_list()
    all_fav = scope == "즐겨찾기 전체"

    if all_fav:
        if not favs:
            st.info("아직 즐겨찾기한 종목이 없습니다. 종목 분석 화면에서 별표로 추가하세요.")
            return
        sim_favs, skipped = _favs_for_sim(favs)
        skip_txt = f" · 비중 0인 {skipped}종목 제외" if skipped else ""
        st.write(
            f"**즐겨찾기 {len(sim_favs)}종목** · {start} ~ {end} · 조회 {lookback_label} · "
            f"종목별 수량 · {eval_txt}{skip_txt}"
        )
        if not sim_favs:
            st.warning("비중이 있는 종목이 없습니다. 왼쪽에서 비중을 넣은 뒤 다시 실행하세요.")
            return
        if run:
            reset_yahoo_gate()
            rule_c = copy.deepcopy(rule)
            jobs = []
            for item in sim_favs:
                name = item.get("name") or item.get("ticker")
                spec = resolve_lookback(lookback_label, item.get("market"))
                jobs.append(
                    (
                        name,
                        {
                            "market": item["market"],
                            "ticker": item["ticker"],
                            "name": name,
                            "lookback_days": int(spec["days"]),
                            "timeframe": str(spec["timeframe"]),
                            "sim": normalize_sim(item.get("sim") or sim),
                        },
                    )
                )

            def _sim_job(payload: dict):
                return run_backtest(
                    payload["market"],
                    payload["ticker"],
                    start,
                    end,
                    payload["lookback_days"],
                    payload["timeframe"],
                    lookback_label,
                    rule_c,
                    payload["sim"],
                    progress=None,
                    use_options=use_options,
                    reset_gate=False,
                )

            raw = _parallel_jobs(jobs, _sim_job, "즐겨찾기 시뮬레이션 중")
            out = []
            for item, result in zip(sim_favs, raw):
                name = item.get("name") or item.get("ticker")
                if isinstance(result, BacktestResult):
                    if item.get("name"):
                        result.name = item["name"]
                    out.append(result)
                else:
                    out.append(
                        BacktestResult(
                            name=name,
                            ticker=item["ticker"],
                            start=start,
                            end=end,
                            lookback_label=lookback_label,
                            market=item["market"],
                            error=f"시세를 받지 못했습니다: {result}",
                        )
                    )
            st.session_state.sim_fav_results = out
            st.session_state.sim_result = None
        results = st.session_state.get("sim_fav_results")
        if not results:
            st.info("왼쪽에서 기간·수량을 정한 뒤 **시뮬레이션 실행**을 누르세요.")
            return
        _show_sim_favorites(results)
        return

    if not ticker:
        st.info("왼쪽에서 종목을 고르세요.")
        return
    st.write(f"**{display_name or ticker}** · {qty_txt}")
    if run:
        bar = st.progress(0, text="시세 수집 및 일별 계산 중...")

        def _prog(i, n, as_of):
            bar.progress(min(i / max(n, 1), 1.0), text=f"{as_of} ({i}/{n})")

        with st.spinner("시뮬레이션 실행 중..."):
            try:
                st.session_state.sim_result = run_backtest(
                    market,
                    ticker,
                    start,
                    end,
                    lookback_days,
                    timeframe,
                    lookback_label,
                    rule,
                    sim,
                    progress=_prog,
                    use_options=use_options,
                )
            except Exception as extra:
                st.session_state.sim_result = BacktestResult(
                    name=display_name or ticker,
                    ticker=ticker,
                    start=start,
                    end=end,
                    lookback_label=lookback_label,
                    market=market,
                    error=f"시세를 받지 못했습니다: {extra}",
                )
        bar.empty()
        st.session_state.sim_fav_results = None

    result = st.session_state.get("sim_result")
    if not result:
        st.info("왼쪽에서 기간·수량을 정한 뒤 **시뮬레이션 실행**을 누르세요.")
        return
    _show_sim_result(result)


def _apply_analysis_jump() -> None:
    jump = st.session_state.pop("_jump_analysis", None)
    if not jump:
        return
    market = str(jump.get("market") or "")
    ticker = str(jump.get("ticker") or "")
    name = str(jump.get("name") or ticker)
    st.session_state.app_page = str(jump.get("page") or "종목 분석")
    if st.session_state.app_page not in ("종목 분석", "즐겨찾기", "시뮬레이션"):
        st.session_state.app_page = "종목 분석"
    for label, code in MARKETS.items():
        if code == market:
            st.session_state.market_pick = label
            break
    fav_key = ""
    for item in _fav_list():
        if str(item.get("market") or "") == market and str(item.get("ticker") or "") == ticker:
            fav_key = _fav_choice_key(item)
            break
    if fav_key:
        st.session_state.fav_pick_all = fav_key
        st.session_state.kr_search = ""
        st.session_state.us_custom = ""
        st.session_state.crypto_custom = ""
    elif market == "KR":
        st.session_state.kr_search = ticker
    elif market == "US":
        st.session_state.us_custom = ticker
    else:
        st.session_state.crypto_custom = ticker
    st.session_state._jump_name = name
    as_of_raw = str(jump.get("as_of") or "")
    if as_of_raw:
        try:
            st.session_state[f"as_of_{market}"] = date.fromisoformat(as_of_raw[:10])
        except ValueError:
            pass
    st.session_state._auto_run = True


with st.sidebar:
    _apply_analysis_jump()
    if st.session_state.get("app_page") not in ("종목 분석", "즐겨찾기", "시뮬레이션"):
        st.session_state.app_page = "종목 분석"
    page = st.radio(
        "화면",
        ["종목 분석", "즐겨찾기", "시뮬레이션"],
        horizontal=True,
        key="app_page",
    )
    st.header("조회 조건")
    sim_scope = "선택한 종목"
    if page == "시뮬레이션":
        sim_scope = st.radio(
            "대상",
            ["선택한 종목", "즐겨찾기 전체"],
            horizontal=True,
            key="sim_scope",
        )
        if sim_scope == "즐겨찾기 전체":
            st.caption(f"즐겨찾기 {len(_fav_list())}종목을 같은 기간·수량으로 각각 돌립니다.")
        if st.session_state.get("sim_eval_mode") not in ("기존 규칙만", "옵션 월 포함"):
            st.session_state.sim_eval_mode = "기존 규칙만"
        st.radio(
            "평가",
            ["기존 규칙만", "옵션 월 포함"],
            horizontal=True,
            key="sim_eval_mode",
            help="옵션 월 포함은 미국 주식만 적용됩니다. 홀딩인 날에는 옵션을 넣지 않습니다. "
            "옵션 체인은 시뮬 종료일 기준 현재 포지션입니다.",
        )
    pick_one = page != "시뮬레이션" or sim_scope == "선택한 종목"
    if page == "즐겨찾기":
        pick_one = True
    market = "KR"
    ticker = ""
    display_name = ""
    hypo_px = 0.0
    if pick_one:
        fav_items = _fav_list()
        if fav_items:
            keys = [_fav_choice_key(it) for it in fav_items]
            lab_map = {k: _fav_choice_label(it) for k, it in zip(keys, fav_items)}
            if st.session_state.get("fav_pick_all") not in keys:
                st.session_state.pop("fav_pick_all", None)
            choice = st.selectbox(
                f"즐겨찾기 ({len(fav_items)}종목)",
                keys,
                format_func=lambda k: lab_map.get(k, k),
                key="fav_pick_all",
                on_change=_clear_custom_ticker,
            )
            for item, k in zip(fav_items, keys):
                if k == choice:
                    market = str(item.get("market") or "KR")
                    ticker = str(item.get("ticker") or "")
                    display_name = str(item.get("name") or ticker)
                    break
        else:
            st.caption("즐겨찾기가 없습니다. 아래에서 검색하거나 직접 입력하세요.")
        with st.expander("즐겨찾기 외 검색·직접 입력", expanded=not fav_items):
            market_label = st.radio("시장", list(MARKETS.keys()), horizontal=False, key="market_pick")
            other_market = MARKETS[market_label]
            other_ticker = ""
            other_name = ""
            if other_market == "KR":
                query = st.text_input("종목명 또는 코드 검색", placeholder="예: 삼성전자, 005930", key="kr_search")
                if query.strip():
                    try:
                        hits = search_kr(query.strip())
                    except Exception as extra:
                        st.warning(f"종목 검색 실패: {extra}")
                        hits = pd.DataFrame()
                    if hits is not None and not hits.empty:
                        options = ["{} ({})".format(r.Name, r.Code) for r in hits.itertuples()]
                        picked = st.selectbox("검색 결과", options)
                        other_ticker = picked.split("(")[-1].rstrip(")")
                        other_name = picked
                    else:
                        st.info("검색 결과가 없습니다.")
            elif other_market == "US":
                custom = st.text_input("티커 직접 입력", placeholder="예: AAPL, NVDA", key="us_custom")
                if custom.strip():
                    other_ticker = custom.strip().upper()
                    other_name = other_ticker
            else:
                custom = st.text_input("심볼 직접 입력", placeholder="예: BTC, ETH, ONDO", key="crypto_custom")
                if custom.strip():
                    other_ticker = custom.strip().upper()
                    info = CRYPTO.get(other_ticker)
                    other_name = f"{info['name']} ({other_ticker})" if info else other_ticker
            if other_ticker:
                market = other_market
                ticker = other_ticker
                display_name = other_name or other_ticker

    today_m = market_today(market) if pick_one else date.today()
    as_of = today_m
    sim_start = today_m - timedelta(days=150)
    sim_end = today_m

    def _clamp_date_key(key: str, fallback: date) -> None:
        raw = st.session_state.get(key)
        if raw is None:
            return
        try:
            cur = raw if isinstance(raw, date) else date.fromisoformat(str(raw)[:10])
        except (TypeError, ValueError):
            st.session_state[key] = fallback
            return
        if cur > today_m:
            st.session_state[key] = today_m

    if page == "시뮬레이션":
        d1, d2 = st.columns(2)
        date_key = market if pick_one else "fav"
        _clamp_date_key(f"sim_start_{date_key}", sim_start)
        _clamp_date_key(f"sim_end_{date_key}", today_m)
        with d1:
            sim_start = st.date_input(
                "시작일",
                value=sim_start,
                max_value=today_m,
                key=f"sim_start_{date_key}",
            )
        with d2:
            sim_end = st.date_input(
                "종료일",
                value=today_m,
                max_value=today_m,
                key=f"sim_end_{date_key}",
            )
    else:
        _clamp_date_key(f"as_of_{market}", today_m)
        as_of = st.date_input(
            "분석 시점",
            value=today_m,
            max_value=today_m,
            key=f"as_of_{market}",
        )
        if page == "종목 분석":
            if market == "CRYPTO":
                hypo_kw = {"min_value": 0.0, "max_value": 1.0e12, "step": 0.00001, "format": "%.5f"}
            elif market == "US":
                hypo_kw = {"min_value": 0.0, "max_value": 1.0e12, "step": 0.01, "format": "%.2f"}
            else:
                hypo_kw = {"min_value": 0.0, "max_value": 1.0e12, "step": 1.0, "format": "%.0f"}
            hypo_key = f"hypo_px_{market}"
            st.session_state.setdefault(hypo_key, 0.0)
            hypo_px = st.number_input(
                "가상 현재가",
                key=hypo_key,
                help="0이면 실제 현재가(또는 해당일 종가)로 봅니다. 값을 넣으면 고른 분석 시점 차트에서 그 가격을 가정합니다. 그날 이후 시세는 보지 않습니다.",
                **hypo_kw,
            )
            if float(hypo_px or 0) > 0:
                st.caption("가상 현재가를 고른 **분석 시점**에 적용합니다. 그날 이후 시세는 보지 않습니다.")
    lookback_keys = list(LOOKBACK_OPTIONS.keys())
    if page == "시뮬레이션":
        lb_key = "lookback_sim_v3"
        lb_default = "6개월"
    else:
        lb_key = "lookback_v3"
        lb_default = "6개월"
    if st.session_state.get(lb_key) not in lookback_keys:
        st.session_state.pop(lb_key, None)
    lookback_label = st.selectbox(
        "조회 기간",
        lookback_keys,
        index=lookback_keys.index(lb_default),
        key=lb_key,
    )
    lookback_spec = resolve_lookback(lookback_label, market)
    lookback_days = int(lookback_spec["days"])
    timeframe = str(lookback_spec["timeframe"])
    st.caption(lookback_bar_caption())

    _init_rule_widgets()
    rule = _read_rule_from_sidebar()
    sim = dict(DEFAULT_SIM)
    run = False
    run_sim = False
    if page == "종목 분석":
        run = st.button("분석하기", type="primary", width="stretch")
        if st.session_state.pop("_auto_run", False):
            run = True
    elif page == "시뮬레이션":
        run_sim = st.button("시뮬레이션 실행", type="primary", width="stretch")

    try:
        try:
            rule_box = st.expander(
                rule_panel_title(),
                expanded=False,
                key=f"rule_box_v{SIGNAL_RULE_VERSION}",
            )
        except TypeError:
            rule_box = st.expander(rule_panel_title(), expanded=False)
        with rule_box:
            st.caption(score_scale_caption())
            _cut_group_inputs("c_stock_", "매수 / 매도 기준 · 주식")
            _cut_group_inputs("c_crypto_", "매수 / 매도 기준 · 코인")
            st.markdown("**항목 배점**")
            st.caption(rule_weight_ui_caption())
            try:
                fields_box = st.container(key=f"weight_fields_v{SIGNAL_RULE_VERSION}")
            except TypeError:
                fields_box = st.container()
            with fields_box:
                w_cols = st.columns(2)
                ui_weights = visible_weight_fields()
                for i, (key, label, hint) in enumerate(ui_weights):
                    if key in DROPPED_WEIGHT_KEYS or "스윙" in key or "스윙" in label:
                        continue
                    with w_cols[i % 2]:
                        lo, hi = _weight_bounds(key)
                        st.number_input(
                            label,
                            min_value=lo,
                            max_value=hi,
                            step=1,
                            key=_wkey(key),
                            help=hint,
                        )
                        if hint:
                            st.caption(hint)
            st.button(
                "기본값으로 되돌리기",
                use_container_width=True,
                on_click=_reset_rule_widgets,
            )
        sim = dict(DEFAULT_SIM)
        if page == "시뮬레이션":
            crypto_qty = (pick_one and market == "CRYPTO") or (
                sim_scope == "즐겨찾기 전체" and any(f.get("market") == "CRYPTO" for f in _fav_list())
            )
            with st.expander("기본 매매 수량", expanded=sim_scope != "즐겨찾기 전체"):
                st.caption(
                    "약한 매수 10 / 매수 20 / 강한 매수 30주, 100주 이상이면 % 매도(2/5/10), "
                    "미만이면 2/4/6주. 코인은 소수점 5자리까지. "
                    "바꾼 값은 이 브라우저에 남고, **지금 클라우드에 저장**을 누르면 다른 기기에서도 유지됩니다."
                )
                _sim_qty_fields("s_", crypto=crypto_qty)
                st.button("수량 기본값", use_container_width=True, on_click=_reset_sim_widgets)
            sim = _read_sim_from_sidebar()
            if sim_scope == "즐겨찾기 전체":
                favs_now = _fav_list()
                _init_fav_sim_widgets(sim)
                with st.expander("종목별 매매 수량", expanded=True):
                    if not favs_now:
                        st.caption("즐겨찾기가 없습니다.")
                    else:
                        st.caption("종목마다 따로 정한 수량으로 시뮬레이션하고, 즐겨찾기와 같이 저장됩니다.")
                        st.button(
                            "위 기본 수량을 모든 종목에 넣기",
                            width="stretch",
                            on_click=_copy_global_sim_to_favs,
                        )
                        for item in favs_now:
                            label = f"{item.get('name') or item['ticker']} ({item['ticker']})"
                            with st.expander(label, expanded=False):
                                _sim_qty_fields(
                                    _fav_sim_prefix(item["market"], item["ticker"]),
                                    crypto=item.get("market") == "CRYPTO",
                                )
                                st.button(
                                    "이 종목 기본값",
                                    key=f"reset_sim_{item['market']}_{item['ticker']}",
                                    width="stretch",
                                    on_click=partial(_reset_one_fav_sim, item["market"], item["ticker"]),
                                )
                _sync_fav_sims()
                _render_fav_weight_inputs(
                    "종목 수익률을 이 비중으로 가중 평균해 전체 수익률을 냅니다. 합이 100이 아니면 비율로 맞춥니다. 전부 0이면 균등 비중입니다."
                )
        rule = _read_rule_from_sidebar()
        _persist_prefs(rule)
        _emit_prefs_cookie()
    except Exception as _set_exc:
        st.error(f"설정 칸을 건너뛰었습니다: {_set_exc}")
        try:
            _persist_prefs(rule)
        except Exception:
            pass
    uid_show = format_uid(st.session_state.get("prefs_uid") or "")
    st.caption(f"내 저장 코드: **{uid_show or '-'}**")
    with st.expander(
        "다른 기기에서 이어가기",
        expanded=not remote_enabled() or not st.session_state.get("_prefs_remote_ok"),
    ):
        if remote_enabled():
            st.caption(
                "클라우드에 연결되어 있습니다. 이 코드를 폰·다른 PC에 넣으면 "
                "리부트 후에도 같은 즐겨찾기가 불러와집니다."
            )
            if st.button("지금 클라우드에 저장", use_container_width=True):
                st.session_state._prefs_force_remote = True
                st.rerun()
            if st.session_state.get("_prefs_remote_ok"):
                st.caption("클라우드 저장 완료.")
            err = remote_last_error()
            if err:
                st.warning(err)
        else:
            st.caption("지금 Secrets에 GitHub 토큰이 없어, 리부트 후 다른 기기에서는 불러올 수 없습니다. 한 번만 연결하면 됩니다.")
            st.markdown(
                "1. [GitHub 토큰 만들기](https://github.com/settings/tokens) → **Generate new token (classic)**  \n"
                "2. 권한에서 **gist** 만 체크하고 생성, 나온 `ghp_...` 를 복사  \n"
                "3. 앱 오른쪽 아래 **Manage app → Settings → Secrets** 에 아래를 넣고 Save  \n"
                "4. **Reboot app** 한 뒤, 즐겨찾기가 있는 기기에서 **지금 클라우드에 저장**"
            )
            st.code('GITHUB_TOKEN = "ghp_여기에붙여넣기"', language="toml")
        st.text_input("저장 코드", key="prefs_code_in", placeholder="예: AB3K-9M2Q")
        if st.button("이 코드로 불러오기", use_container_width=True):
            other = normalize_uid(st.session_state.get("prefs_code_in"))
            if not other:
                st.session_state._prefs_adopt_msg = "코드 형식이 아닙니다. 8자리입니다."
            elif other == normalize_uid(st.session_state.get("prefs_uid")) and _fav_list():
                st.session_state._prefs_adopt_msg = "이미 이 코드로 연결되어 있습니다."
            else:
                st.session_state._prefs_adopt = other
                st.session_state._prefs_boot = False
                st.rerun()
        msg = st.session_state.get("_prefs_adopt_msg")
        if msg:
            st.info(msg)


if page == "즐겨찾기":
    _render_favorites(as_of, lookback_days, timeframe, lookback_label, rule)
    st.stop()

if page == "시뮬레이션":
    _render_simulation(
        market,
        ticker,
        display_name,
        sim_start,
        sim_end,
        lookback_days,
        timeframe,
        lookback_label,
        rule,
        sim,
        run_sim,
        sim_scope,
        use_options=st.session_state.get("sim_eval_mode") == "옵션 월 포함",
    )
    st.stop()

if not run:
    st.info("왼쪽에서 시장·종목·시점을 고른 뒤 **분석하기**를 누르세요.")
    st.markdown(
        f"""
        #### 이 프로그램이 하는 일
        1. 즐겨찾기에서 종목을 고르거나, 검색·티커로 직접 넣습니다.
        2. **과거 특정 날짜**를 시점으로 넣으면 그 날 이후 시세는 보지 않습니다. 가상 현재가를 넣으면 그 분석 시점 차트에서 그 가격을 가정해 분석합니다.
        3. 그 시점의 추세선, 지지/저항, 주요 매물대를 그린 뒤 매수·매도·홀딩을 제안합니다.
        4. 종목을 즐겨찾기에 넣으면 한 화면에서 제안만 모아 볼 수 있습니다.
        5. 시뮬레이션 화면에서 한 종목 또는 즐겨찾기 전체를 돌립니다. 즐겨찾기는 종목별 수량을 따로 저장합니다.

        {lookback_bar_caption()}
        평가 배점·즐겨찾기·시뮬레이션 수량은 접속자마다 따로 저장됩니다. 다른 기기는 저장 코드로 이어갑니다.
        """
    )
    st.stop()

if not ticker:
    st.error("종목을 선택하세요.")
    st.stop()

bar_name = BAR_NAMES.get(timeframe, "일봉")
with st.spinner(f"{display_name or ticker} / {as_of} {bar_name} 수집 중..."):
    try:
        df, meta = _load_ohlcv(market, ticker, as_of, lookback_days, timeframe, retries=2)
        df = df.copy()
        meta = dict(meta)
        timeframe = str(meta.get("timeframe") or timeframe)
        bar_name = str(meta.get("bar") or bar_name)
    except Exception as extra:
        st.error(f"시세 수집 실패: {extra}")
        st.stop()

if df.empty:
    st.error(
        "해당 기간에 봉이 없습니다. 종목 코드나 날짜를 확인하세요. "
        "한국 주식 단기 분·시간봉은 외부 시세에서 받는데, 서버에서 막히면 비어 보일 수 있습니다."
    )
    st.stop()

if meta.get("note"):
    st.warning(meta["note"])

last_bar_price = float(df["close"].iloc[-1])
spot_price = None
spot_source = ""
is_live = as_of == market_today(market)
hypo_on = page == "종목 분석" and float(hypo_px or 0) > 0
live_px_shown = None
live_src_shown = ""
if hypo_on:
    spot_price = float(hypo_px)
    spot_source = "가상 현재가"
    if is_live:
        try:
            live_px_shown, live_src_shown = fetch_spot_price(market, ticker)
        except Exception:
            live_px_shown, live_src_shown = None, ""
        df = drop_incomplete_session(df, as_of)
elif is_live:
    try:
        spot_price, spot_source = fetch_spot_price(market, ticker)
    except Exception:
        spot_price, spot_source = None, ""
    if spot_price is None:
        spot_price = last_bar_price
        spot_source = "실시간 시세를 못 받아 최근 봉 가격 사용"
        st.warning("실시간 현재가를 받지 못해 마지막 봉 가격으로 계산합니다.")
    df = drop_incomplete_session(df, as_of)
else:
    spot_price = last_bar_price
    spot_source = "해당일 종가"

if len(df) < 40:
    st.warning(
        f"{bar_name}이 {len(df)}개로 적습니다. 지지·저항 신뢰도가 낮을 수 있습니다."
    )

try:
    analysis = analyze(
        df,
        as_of=as_of,
        spot_price=spot_price,
        price_source=spot_source,
        live=is_live,
        lookback_days=lookback_days,
    )
    six_month_chg = None
    try:
        src_6m = df
        src_6m, _meta_6m = _load_ohlcv(market, ticker, as_of, 220, "1d", retries=1)
        if src_6m is None or getattr(src_6m, "empty", True):
            src_6m = df
        six_month_chg = period_return(src_6m, as_of, spot_price, 180)
    except Exception:
        six_month_chg = period_return(df, as_of, spot_price, 180)
    signal = _make_signal(
        analysis,
        six_month_chg,
        lookback_days,
        rule,
        market=market,
        ticker=ticker,
        live=is_live,
        use_options=_want_option_walls(market, as_of),
        df_1m=_load_df_1m(market, ticker, as_of, lookback_days, timeframe, live=is_live),
    )
except Exception as exc:
    st.error(f"분석 실패: {exc}")
    st.stop()

try:
    fund = fetch_fundamentals(market, ticker, signal.action)
except Exception as exc:
    fund = None
    fund_fetch_error = str(exc)
else:
    fund_fetch_error = None

value_side = ""
if fund is not None and not fund.error and fund.value_label:
    value_side = f" · 가격 {fund.value_label}"

six_txt = (
    f" · 6개월 가격 {six_month_chg * 100:+.1f}%"
    if six_month_chg is not None
    else ""
)
head = (
    f"{meta.get('name') or display_name} · 분석일 {as_of} · "
    f"{meta.get('bar', bar_name)} · {analysis.price_label} 기준"
    + (f" · {analysis.price_source}" if analysis.price_source else "")
)
opt_on = bool(getattr(signal, "option_applied", False))
base_action = getattr(signal, "action_base", None) or signal.action
base_pct = int(getattr(signal, "score_pct_base", None) or signal.score_pct)


def _proposal_banner(title: str, action: str, pct: int, note: str = "", price_text: str = "") -> None:
    css = ACTION_CLASS.get(action, "action-hold")
    extra = f'<div style="font-size:0.95rem">{html.escape(note)}</div>' if note else ""
    price_html = (
        f'<div class="proposal-price">{html.escape(price_text)}</div>' if price_text else ""
    )
    st.markdown(
        f"""
        <div class="{css}">
          <div class="proposal-kicker">{html.escape(title)}</div>
          <div class="proposal-row">
            <div class="proposal-action">제안 {html.escape(action)} · {int(pct)}%</div>
            {price_html}
          </div>
          {extra}
        </div>
        """,
        unsafe_allow_html=True,
    )


price_now = _fmt(analysis.price)
price_cell = price_now
if is_live and last_bar_price and abs(float(analysis.price) - last_bar_price) > 1e-9:
    price_cell = f"{price_now} (봉 {_fmt(last_bar_price)})"
price_text = f"{analysis.price_label} {price_now}"

prop_col, px_col = st.columns([2.1, 1], vertical_alignment="center")
with prop_col:
    if opt_on:
        _proposal_banner(f"기존 규칙 · {head}{value_side}", base_action, base_pct, price_text=price_text)
        _proposal_banner("옵션 반영", signal.action, signal.score_pct, signal.summary)
    else:
        _proposal_banner(head + value_side, signal.action, signal.score_pct, signal.summary, price_text=price_text)
with px_col:
    st.metric(
        label=analysis.price_label or "현재가",
        value=price_now,
        border=True,
        help=analysis.price_source or None,
        icon=":material/payments:",
    )
    if hypo_on and live_px_shown:
        st.caption(f"실제 {live_src_shown or '현재가'} {_fmt(live_px_shown)}")
    elif is_live and last_bar_price and abs(float(analysis.price) - last_bar_price) > 1e-9:
        st.caption(f"봉 {_fmt(last_bar_price)}")

_kv_rows = []
if opt_on:
    _kv_rows.append(("기존 규칙 제안", f"{base_action} · {base_pct}%"))
    _kv_rows.append(("옵션 반영 제안", f"{signal.action} · {signal.score_pct}%"))
else:
    _kv_rows.append(("제안", signal.action))
_kv_rows.append((analysis.price_label, price_cell))
_kv_rows.extend(
    [
        ("가격 판정", (fund.value_label if fund and not fund.error else None) or "-"),
        ("합산", f"{signal.score_pct}%{six_txt}"),
        ("신뢰", f"{signal.confidence}%"),
        ("지지", _fmt(signal.nearest_support.price) if signal.nearest_support else "-"),
        ("저항", _fmt(signal.nearest_resistance.price) if signal.nearest_resistance else "-"),
        ("최대 매물 (POC)", _fmt(analysis.poc)),
        ("밸류 하단 (VAL)", _fmt(analysis.val)),
        ("밸류 상단 (VAH)", _fmt(analysis.vah)),
        ("RSI", f"{analysis.rsi:.1f}"),
        ("손절 참고", _fmt(signal.stop) if signal.stop else "-"),
        ("1차 목표", _fmt(signal.target) if signal.target else "-"),
    ]
)
_kv_table(_kv_rows)

if _is_fav(market, ticker):
    st.button(
        "즐겨찾기 해제",
        use_container_width=True,
        on_click=partial(_remove_fav, market, ticker),
    )
else:
    st.button(
        "★ 즐겨찾기 추가",
        use_container_width=True,
        on_click=partial(_add_fav, market, ticker, display_name or ticker),
    )
if st.session_state.pop("_fav_full", False):
    st.warning(f"즐겨찾기는 {MAX_FAVORITES}개까지입니다.")

st.subheader("점수 내역")
if signal.score_rows:
    _show_table(pd.DataFrame(signal.score_rows))
    if any(str(r.get("항목") or "") == "옵션" for r in signal.score_rows):
        st.caption(
            "옵션은 기존 매수/매도 판정 뒤에 더해 제안을 다시 봅니다. "
            "미국 주식 당일 조회, 만기 14일 안 체인, 근처는 현재가 ±5%입니다. "
            "시뮬레이션·과거 시점에는 넣지 않습니다."
        )

st.subheader("주요 가격대")
rows = []
for lv in analysis.supports:
    rows.append({"구분": "지지", "가격": _fmt(lv.price), "근거": lv.note, "강도": round(lv.strength, 2)})
for lv in analysis.resistances:
    rows.append({"구분": "저항", "가격": _fmt(lv.price), "근거": lv.note, "강도": round(lv.strength, 2)})
for lv in analysis.volume_nodes:
    rows.append(
        {"구분": "매물대", "가격": _fmt(lv.price), "근거": lv.note, "강도": round(lv.strength, 2)}
    )
_show_table(pd.DataFrame(rows))

last_txt = (
    analysis.last_bar.strftime("%Y-%m-%d %H:%M")
    if timeframe in INTRA_TIMEFRAMES
    else str(analysis.last_bar.date())
)
title = f"{meta.get('name', ticker)} ({meta.get('ticker', ticker)})  ·  {bar_name}  ·  {analysis.price_label} {_fmt(analysis.price)}"
_show_chart(build_chart(analysis, signal, title))

st.caption(
    f"데이터: {meta.get('source')} · {bar_name} · "
    f"{df.index[0]} ~ {df.index[-1]} ({len(df)}봉) · "
    f"제안 기준: {analysis.price_label} {_fmt(analysis.price)}"
    + (f" ({analysis.price_source})" if analysis.price_source else "")
    + (f" · 봉 종가 {_fmt(analysis.bar_close)}" if analysis.bar_close else "")
    + " · 지정일 이후 시세는 포함하지 않습니다. "
    "매물대는 각 봉의 고가~저가에 거래량을 나눠 쌓은 근사치입니다."
)

st.subheader("펀더멘털")
if fund is None and fund_fetch_error:
    st.info(f"펀더 요약을 불러오지 못했습니다: {fund_fetch_error}")
if fund is not None:
    if fund.error:
        st.info(fund.error)
    else:
        verdict = fund.value_label or "판단 보류"
        st.markdown(f"**가격 판정: {verdict}**")
        if fund.per_vs_industry is not None:
            st.caption(f"업종 대비 실적 PER {fund.per_vs_industry:.2f}배 · 기술적 점수와는 별개입니다.")
        if fund.value_reasons:
            _show_table(pd.DataFrame({"판정 근거": fund.value_reasons}))
        for note in fund.warnings:
            st.warning(note)
        gap_label = f"{fund.per_gap:+.2f}배" if fund.per_gap is not None else "-"
        fund_rows = [
            ("실적 PER", fmt_per(fund.per)),
            ("추정 PER", fmt_per(fund.forward_per)),
            ("추정−실적", gap_label),
            ("업종 PER", fmt_per(fund.industry_per)),
            ("PBR", fmt_per(fund.pbr)),
            ("시총", fund.market_cap or "-"),
            ("배당수익률", fmt_pct(fund.dividend_yield)),
            ("외인소진율", fmt_pct(fund.foreign_rate)),
            (
                "매출이익률",
                fmt_pct(fund.sales_margin)
                + (f" ({fund.sales_margin_asof})" if fund.sales_margin_asof else ""),
            ),
            ("매출이익률 증감", fmt_pp(fund.sales_profit_yoy)),
            ("영업이익률", fmt_pct(fund.op_margin)),
            ("영업이익률 증감", fmt_pp(fund.op_yoy)),
        ]
        if fund.eps is not None:
            fund_rows.append(("EPS", _fmt(fund.eps)))
        if fund.forward_eps is not None:
            fund_rows.append(("추정 EPS", _fmt(fund.forward_eps)))
        if fund.high_52w or fund.low_52w:
            fund_rows.append(("52주", f"{fund.low_52w or '-'} ~ {fund.high_52w or '-'}"))
        if fund.per_asof:
            fund_rows.append(("실적 기준", fund.per_asof))
        _kv_table(fund_rows)
        st.caption(per_gap_text(fund))
        if fund.summary:
            st.write(fund.summary)
        if fund.quarters:
            _show_table(_transpose_records(fund.quarters))
        st.caption(
            f"출처: {fund.source}. 최근 공시·컨센서스 기준이며 지정일 과거 재무를 재구성하지 않습니다. "
            "기술적 점수에는 넣지 않고 경고만 표시합니다."
        )
