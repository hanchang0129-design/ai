import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
from openai import OpenAI


# =========================
# Config
# =========================
OKX_BASE_URL = os.getenv("OKX_BASE_URL", "https://www.okx.com")
INST_ID = os.getenv("INST_ID", "BTC-USDT")
BAR = os.getenv("BAR", "5m")
CANDLE_LIMIT = int(os.getenv("CANDLE_LIMIT", "120"))
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "300"))
NEWS_REFRESH_SECONDS = int(os.getenv("NEWS_REFRESH_SECONDS", "900"))
MIN_CONVICTION = float(os.getenv("MIN_CONVICTION", "0.68"))
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "900"))
BUY_BUDGET_USDT = float(os.getenv("BUY_BUDGET_USDT", "50"))
MAX_SELL_FRACTION = float(os.getenv("MAX_SELL_FRACTION", "1.0"))
MIN_USDT_TO_BUY = float(os.getenv("MIN_USDT_TO_BUY", "10"))
MIN_BTC_TO_SELL = float(os.getenv("MIN_BTC_TO_SELL", "0.00005"))
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5")
ENABLE_AI = os.getenv("ENABLE_AI", "true").lower() == "true"
ENABLE_EXECUTION = os.getenv("ENABLE_EXECUTION", "false").lower() == "true"
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
OKX_SIMULATED = os.getenv("OKX_SIMULATED", "1").lower() in {"1", "true", "yes"}
STATE_FILE = os.getenv("STATE_FILE", "state.json")
TRADE_QUOTE_CCY = os.getenv("TRADE_QUOTE_CCY", "").strip()

OKX_API_KEY = os.getenv("OKX_API_KEY", "")
OKX_SECRET_KEY = os.getenv("OKX_SECRET_KEY", "")
OKX_PASSPHRASE = os.getenv("OKX_PASSPHRASE", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

REQUEST_TIMEOUT = 25

session = requests.Session()
client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None


# =========================
# Helpers
# =========================
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def bool_to_text(v: bool) -> str:
    return "yes" if v else "no"


def f2s(value: float, max_decimals: int = 8) -> str:
    s = f"{value:.{max_decimals}f}"
    s = s.rstrip("0").rstrip(".")
    return s if s else "0"


def log(message: str, payload: Optional[Dict[str, Any]] = None) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    if payload is None:
        print(f"[{stamp}] {message}", flush=True)
    else:
        print(f"[{stamp}] {message} | {json.dumps(payload, ensure_ascii=False)}", flush=True)


def load_state() -> Dict[str, Any]:
    if not os.path.exists(STATE_FILE):
        return {
            "last_trade_ts": 0,
            "last_news_update_ts": 0,
            "cached_news": None,
        }
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {
            "last_trade_ts": 0,
            "last_news_update_ts": 0,
            "cached_news": None,
        }


def save_state(state: Dict[str, Any]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


state = load_state()


# =========================
# OKX signing + requests
# =========================
def okx_private_headers(method: str, request_path: str, body: str = "") -> Dict[str, str]:
    if not (OKX_API_KEY and OKX_SECRET_KEY and OKX_PASSPHRASE):
        raise RuntimeError("Missing OKX private API credentials.")

    timestamp = now_iso()
    prehash = f"{timestamp}{method.upper()}{request_path}{body}"
    signature = base64.b64encode(
        hmac.new(OKX_SECRET_KEY.encode(), prehash.encode(), hashlib.sha256).digest()
    ).decode()

    headers = {
        "Content-Type": "application/json",
        "OK-ACCESS-KEY": OKX_API_KEY,
        "OK-ACCESS-SIGN": signature,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": OKX_PASSPHRASE,
    }
    if OKX_SIMULATED:
        headers["x-simulated-trading"] = "1"
    return headers



def public_get(path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = f"{OKX_BASE_URL}{path}"
    resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if str(data.get("code", "0")) != "0":
        raise RuntimeError(f"OKX public API error: {data}")
    return data



def private_get(path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    query = ""
    if params:
        pairs = []
        for k, v in params.items():
            pairs.append(f"{k}={v}")
        query = "?" + "&".join(pairs)
    request_path = f"{path}{query}"
    headers = okx_private_headers("GET", request_path, "")
    url = f"{OKX_BASE_URL}{request_path}"
    resp = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if str(data.get("code", "0")) != "0":
        raise RuntimeError(f"OKX private GET error: {data}")
    return data



def private_post(path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    body_str = json.dumps(body, separators=(",", ":"))
    headers = okx_private_headers("POST", path, body_str)
    url = f"{OKX_BASE_URL}{path}"
    resp = session.post(url, headers=headers, data=body_str, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if str(data.get("code", "0")) != "0":
        raise RuntimeError(f"OKX private POST error: {data}")
    return data


# =========================
# Data collection
# =========================
def get_ticker(inst_id: str) -> Dict[str, Any]:
    data = public_get("/api/v5/market/ticker", {"instId": inst_id})
    return data["data"][0]



def get_candles(inst_id: str, bar: str, limit: int) -> pd.DataFrame:
    data = public_get(
        "/api/v5/market/candles",
        {"instId": inst_id, "bar": bar, "limit": limit},
    )
    rows = data["data"]
    df = pd.DataFrame(
        rows,
        columns=["ts", "open", "high", "low", "close", "vol", "vol_ccy", "vol_quote", "confirm"],
    )
    for col in ["open", "high", "low", "close", "vol", "vol_ccy", "vol_quote"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["ts"] = pd.to_numeric(df["ts"], errors="coerce")
    df = df.sort_values("ts").reset_index(drop=True)
    return df



def get_instrument(inst_id: str) -> Dict[str, Any]:
    data = public_get("/api/v5/public/instruments", {"instType": "SPOT", "instId": inst_id})
    return data["data"][0]



def get_balances() -> Dict[str, float]:
    data = private_get("/api/v5/account/balance")
    balances: Dict[str, float] = {}
    if not data.get("data"):
        return balances
    details = data["data"][0].get("details", [])
    for item in details:
        ccy = item.get("ccy")
        avail_bal = float(item.get("availBal", 0) or 0)
        balances[ccy] = avail_bal
    return balances



def get_fear_greed() -> Dict[str, Any]:
    url = "https://api.alternative.me/fng/?limit=1"
    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    item = data["data"][0]
    return {
        "value": int(item["value"]),
        "classification": item["value_classification"],
        "timestamp": int(item["timestamp"]),
    }


# =========================
# Indicators
# =========================
def compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    up = delta.clip(lower=0)
    down = -delta.clip(upper=0)
    ma_up = up.ewm(alpha=1 / period, adjust=False).mean()
    ma_down = down.ewm(alpha=1 / period, adjust=False).mean()
    rs = ma_up / ma_down.replace(0, pd.NA)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)



def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean()
    return atr



def build_market_snapshot(df: pd.DataFrame, ticker: Dict[str, Any], instrument: Dict[str, Any]) -> Dict[str, Any]:
    df = df.copy()
    df["sma_20"] = df["close"].rolling(20).mean()
    df["sma_50"] = df["close"].rolling(50).mean()
    df["rsi_14"] = compute_rsi(df["close"], 14)
    df["atr_14"] = compute_atr(df, 14)
    df["ret_1"] = df["close"].pct_change(1)
    df["ret_6"] = df["close"].pct_change(6)
    df["ret_24"] = df["close"].pct_change(24)
    df["vol_mean_20"] = df["vol"].rolling(20).mean()

    last = df.iloc[-1]
    prev = df.iloc[-2]

    trend = "up" if last["sma_20"] > last["sma_50"] else "down"
    crossover = "bullish" if (prev["sma_20"] <= prev["sma_50"] and last["sma_20"] > last["sma_50"]) else (
        "bearish" if (prev["sma_20"] >= prev["sma_50"] and last["sma_20"] < last["sma_50"]) else "none"
    )

    return {
        "inst_id": INST_ID,
        "bar": BAR,
        "last_price": float(ticker["last"]),
        "ask_price": float(ticker["askPx"] or 0),
        "bid_price": float(ticker["bidPx"] or 0),
        "volume_24h": float(ticker.get("vol24h", 0) or 0),
        "return_1_bar_pct": round(float(last["ret_1"] * 100), 4),
        "return_6_bar_pct": round(float(last["ret_6"] * 100), 4),
        "return_24_bar_pct": round(float(last["ret_24"] * 100), 4),
        "rsi_14": round(float(last["rsi_14"]), 2),
        "atr_14": round(float(last["atr_14"]), 2),
        "sma_20": round(float(last["sma_20"]), 4),
        "sma_50": round(float(last["sma_50"]), 4),
        "trend": trend,
        "ma_crossover": crossover,
        "latest_bar_volume": round(float(last["vol"]), 8),
        "avg_bar_volume_20": round(float(last["vol_mean_20"]), 8),
        "tick_size": instrument.get("tickSz"),
        "min_size_base": instrument.get("minSz"),
    }


# =========================
# AI layers
# =========================
NEWS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary_short": {"type": "string"},
        "sentiment_score": {"type": "integer", "minimum": -100, "maximum": 100},
        "btc_bias": {"type": "string", "enum": ["bullish", "bearish", "neutral"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "headline_bullets": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 5,
        },
        "risks": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 4,
        },
    },
    "required": [
        "summary_short",
        "sentiment_score",
        "btc_bias",
        "confidence",
        "headline_bullets",
        "risks",
    ],
    "additionalProperties": False,
}

DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["buy", "sell", "hold"]},
        "conviction": {"type": "number", "minimum": 0, "maximum": 1},
        "buy_quote_usdt": {"type": "number", "minimum": 0},
        "sell_fraction": {"type": "number", "minimum": 0, "maximum": 1},
        "reason": {"type": "string"},
        "risk_note": {"type": "string"},
    },
    "required": [
        "action",
        "conviction",
        "buy_quote_usdt",
        "sell_fraction",
        "reason",
        "risk_note",
    ],
    "additionalProperties": False,
}



def refresh_news_context(force: bool = False) -> Dict[str, Any]:
    if not (ENABLE_AI and client):
        return {
            "summary_short": "AI web search disabled.",
            "sentiment_score": 0,
            "btc_bias": "neutral",
            "confidence": 0,
            "headline_bullets": [],
            "risks": [],
        }

    now_ts = int(time.time())
    last_ts = int(state.get("last_news_update_ts", 0) or 0)
    cached = state.get("cached_news")
    if (not force) and cached and now_ts - last_ts < NEWS_REFRESH_SECONDS:
        return cached

    prompt = (
        "Search the public web for the most important BTC/crypto market-moving information from the last 24 hours. "
        "Prioritize official announcements, major publishers, exchange status pages, central-bank/macro developments, "
        "ETF or regulatory developments, security incidents, and large liquidation/liquidity events. "
        "Return a compact JSON summary for BTC spot trading only."
    )

    resp = client.responses.create(
        model=OPENAI_MODEL,
        tools=[{"type": "web_search"}],
        input=prompt,
        text={
            "format": {
                "type": "json_schema",
                "name": "news_summary",
                "schema": NEWS_SCHEMA,
                "strict": True,
            },
            "verbosity": "low",
        },
        tool_choice="auto",
    )
    news = json.loads(resp.output_text)
    state["cached_news"] = news
    state["last_news_update_ts"] = now_ts
    save_state(state)
    return news



def fallback_decision(market: Dict[str, Any], fear_greed: Dict[str, Any], balances: Dict[str, float]) -> Dict[str, Any]:
    usdt = balances.get("USDT", 0.0)
    btc = balances.get("BTC", 0.0)
    rsi = market["rsi_14"]
    trend = market["trend"]
    ret6 = market["return_6_bar_pct"]
    fg = fear_greed["value"]

    if btc < MIN_BTC_TO_SELL and usdt >= MIN_USDT_TO_BUY and rsi < 35 and trend == "up" and fg <= 45:
        return {
            "action": "buy",
            "conviction": 0.70,
            "buy_quote_usdt": min(BUY_BUDGET_USDT, usdt),
            "sell_fraction": 0.0,
            "reason": "Fallback rule: oversold RSI with upward trend and non-euphoric sentiment.",
            "risk_note": "Fallback mode without AI/news context.",
        }
    if btc >= MIN_BTC_TO_SELL and (rsi > 68 or (trend == "down" and ret6 < -0.8) or fg >= 75):
        return {
            "action": "sell",
            "conviction": 0.72,
            "buy_quote_usdt": 0.0,
            "sell_fraction": min(MAX_SELL_FRACTION, 1.0),
            "reason": "Fallback rule: overbought or trend deterioration.",
            "risk_note": "Fallback mode without AI/news context.",
        }
    return {
        "action": "hold",
        "conviction": 0.55,
        "buy_quote_usdt": 0.0,
        "sell_fraction": 0.0,
        "reason": "Fallback rule found no high-quality setup.",
        "risk_note": "Fallback mode without AI/news context.",
    }



def ai_decision(
    market: Dict[str, Any],
    fear_greed: Dict[str, Any],
    news: Dict[str, Any],
    balances: Dict[str, float],
) -> Dict[str, Any]:
    if not (ENABLE_AI and client):
        return fallback_decision(market, fear_greed, balances)

    system_instructions = (
        "You are a cautious BTC spot trading decision engine. "
        "You must decide only among buy, sell, or hold for BTC-USDT SPOT on OKX. "
        "No leverage, no futures, no margin, no revenge trading. "
        "Prefer hold when evidence is mixed. "
        "Use the supplied market snapshot, fear/greed sentiment, account balances, and cached news context. "
        "Keep buy size small and do not exceed the configured budget."
    )

    payload = {
        "market": market,
        "fear_greed": fear_greed,
        "news": news,
        "balances": balances,
        "limits": {
            "buy_budget_usdt": BUY_BUDGET_USDT,
            "max_sell_fraction": MAX_SELL_FRACTION,
            "min_conviction": MIN_CONVICTION,
        },
    }

    user_prompt = (
        f"Decide the next action for BTC spot.\n"
        f"Use this JSON input:\n{json.dumps(payload, ensure_ascii=False)}\n\n"
        "Guidance:\n"
        "- Buy only when market structure and sentiment are supportive or when panic looks overdone but reversal evidence exists.\n"
        "- Sell when downside risk is elevated, trend deteriorates, or news/sentiment materially weakens.\n"
        "- Hold when uncertain.\n"
        "- Keep explanation short.\n"
        "- buy_quote_usdt must be 0 for sell/hold.\n"
        "- sell_fraction must be 0 for buy/hold."
    )

    resp = client.responses.create(
        model=OPENAI_MODEL,
        input=[
            {"role": "system", "content": system_instructions},
            {"role": "user", "content": user_prompt},
        ],
        text={
            "format": {
                "type": "json_schema",
                "name": "trade_decision",
                "schema": DECISION_SCHEMA,
                "strict": True,
            },
            "verbosity": "low",
        },
    )
    decision = json.loads(resp.output_text)
    return decision


# =========================
# Execution filters
# =========================
@dataclass
class TradeIntent:
    action: str
    quote_buy_usdt: float
    base_sell_btc: float
    reason: str
    conviction: float
    blocked_by: List[str]



def apply_filters(
    decision: Dict[str, Any],
    market: Dict[str, Any],
    balances: Dict[str, float],
) -> TradeIntent:
    blocked_by: List[str] = []
    usdt = float(balances.get("USDT", 0.0) or 0)
    btc = float(balances.get("BTC", 0.0) or 0)

    last_trade_ts = int(state.get("last_trade_ts", 0) or 0)
    if int(time.time()) - last_trade_ts < COOLDOWN_SECONDS:
        blocked_by.append("cooldown_active")

    conviction = float(decision.get("conviction", 0) or 0)
    action = decision.get("action", "hold")
    buy_quote_usdt = min(float(decision.get("buy_quote_usdt", 0) or 0), BUY_BUDGET_USDT, usdt)
    sell_fraction = min(float(decision.get("sell_fraction", 0) or 0), MAX_SELL_FRACTION)
    sell_btc = btc * sell_fraction

    if conviction < MIN_CONVICTION and action != "hold":
        blocked_by.append("conviction_below_threshold")

    if action == "buy":
        if usdt < MIN_USDT_TO_BUY:
            blocked_by.append("insufficient_usdt")
        if buy_quote_usdt < MIN_USDT_TO_BUY:
            blocked_by.append("buy_size_too_small")
        # avoid buying when extremely overbought
        if market["rsi_14"] >= 75:
            blocked_by.append("rsi_extremely_high")

    if action == "sell":
        if btc < MIN_BTC_TO_SELL:
            blocked_by.append("insufficient_btc")
        if sell_btc < MIN_BTC_TO_SELL:
            blocked_by.append("sell_size_too_small")

    if action not in {"buy", "sell", "hold"}:
        blocked_by.append("invalid_action")
        action = "hold"

    if blocked_by and action != "hold":
        action = "hold"
        buy_quote_usdt = 0.0
        sell_btc = 0.0

    return TradeIntent(
        action=action,
        quote_buy_usdt=round(buy_quote_usdt, 6),
        base_sell_btc=round(sell_btc, 8),
        reason=str(decision.get("reason", "")),
        conviction=conviction,
        blocked_by=blocked_by,
    )


# =========================
# Order placement
# =========================
def place_market_buy(quote_usdt: float) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "instId": INST_ID,
        "tdMode": "cash",
        "side": "buy",
        "ordType": "market",
        "tgtCcy": "quote_ccy",
        "sz": f2s(quote_usdt, 6),
    }
    if TRADE_QUOTE_CCY:
        body["tradeQuoteCcy"] = TRADE_QUOTE_CCY
    return private_post("/api/v5/trade/order", body)



def place_market_sell(base_btc: float) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "instId": INST_ID,
        "tdMode": "cash",
        "side": "sell",
        "ordType": "market",
        "tgtCcy": "base_ccy",
        "sz": f2s(base_btc, 8),
    }
    if TRADE_QUOTE_CCY:
        body["tradeQuoteCcy"] = TRADE_QUOTE_CCY
    return private_post("/api/v5/trade/order", body)


# =========================
# Main loop
# =========================
def run_once() -> None:
    ticker = get_ticker(INST_ID)
    candles = get_candles(INST_ID, BAR, CANDLE_LIMIT)
    instrument = get_instrument(INST_ID)
    market = build_market_snapshot(candles, ticker, instrument)
    fear_greed = get_fear_greed()
    balances = get_balances() if (OKX_API_KEY and OKX_SECRET_KEY and OKX_PASSPHRASE) else {}

    news = refresh_news_context(force=False)
    decision = ai_decision(market, fear_greed, news, balances)
    intent = apply_filters(decision, market, balances)

    log(
        "Decision ready",
        {
            "market": market,
            "fear_greed": fear_greed,
            "balances": balances,
            "news": news,
            "decision": decision,
            "intent": {
                "action": intent.action,
                "quote_buy_usdt": intent.quote_buy_usdt,
                "base_sell_btc": intent.base_sell_btc,
                "conviction": intent.conviction,
                "blocked_by": intent.blocked_by,
                "reason": intent.reason,
            },
            "dry_run": DRY_RUN,
            "enable_execution": ENABLE_EXECUTION,
            "simulated": OKX_SIMULATED,
        },
    )

    if intent.action == "hold":
        return

    if not ENABLE_EXECUTION or DRY_RUN:
        log(
            "Execution skipped",
            {
                "action": intent.action,
                "buy_quote_usdt": intent.quote_buy_usdt,
                "sell_btc": intent.base_sell_btc,
                "reason": "DRY_RUN or ENABLE_EXECUTION is off",
            },
        )
        return

    if intent.action == "buy":
        result = place_market_buy(intent.quote_buy_usdt)
        log("BUY submitted", result)
    elif intent.action == "sell":
        result = place_market_sell(intent.base_sell_btc)
        log("SELL submitted", result)
    else:
        return

    state["last_trade_ts"] = int(time.time())
    save_state(state)



def validate_startup() -> None:
    log(
        "Startup configuration",
        {
            "inst_id": INST_ID,
            "bar": BAR,
            "loop_seconds": LOOP_SECONDS,
            "news_refresh_seconds": NEWS_REFRESH_SECONDS,
            "enable_ai": ENABLE_AI,
            "enable_execution": ENABLE_EXECUTION,
            "dry_run": DRY_RUN,
            "simulated": OKX_SIMULATED,
            "has_okx_keys": bool_to_text(bool(OKX_API_KEY and OKX_SECRET_KEY and OKX_PASSPHRASE)),
            "has_openai_key": bool_to_text(bool(OPENAI_API_KEY)),
        },
    )

    if ENABLE_EXECUTION and not (OKX_API_KEY and OKX_SECRET_KEY and OKX_PASSPHRASE):
        raise RuntimeError("ENABLE_EXECUTION=true but OKX credentials are missing.")
    if ENABLE_AI and not OPENAI_API_KEY:
        log("ENABLE_AI=true but OPENAI_API_KEY missing, falling back to deterministic rules.")


if __name__ == "__main__":
    validate_startup()
    while True:
        try:
            run_once()
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            log("Loop error", {"error": str(exc)})
        time.sleep(LOOP_SECONDS)
