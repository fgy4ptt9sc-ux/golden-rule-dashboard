"""黄金ルール・ダッシュボード共通モジュール。

日次バッチ (fetch_and_compute.py) と検証スクリプト (backtest.py) で
同一の計算ロジックを使うための共通処理。

計算仕様（ユーザー仕様に準拠）:
- データ: Yahoo Finance chart API の日足・調整後終値 (adjclose)
- 週足集計: 取引所タイムゾーンの ISO 週、その週の最終取引日の終値
- 比率 = ETF週足終値 / ベンチマーク週足終値
- RSI: Wilder 方式 14週（単純平均方式は使わない）
- ダイバージェンス: 価格と比率RSIの双方が ±2週ピボットになった同一週同士を対応
- 月足MACD: 月足比率系列の EMA12/26/9、確定月のみ
"""

from __future__ import annotations

import http.cookiejar
import json
import math
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")

_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/120.0 Safari/537.36")

_opener = None


def _get_opener():
    """Cookie を保持する opener を返す（初回に Yahoo へ接続して Cookie を取得）。

    GitHub Actions 等の共有IPでは Yahoo chart API が 429 を返しやすい。
    事前に fc.yahoo.com へ接続して Cookie を得てから API を叩くと
    通る場合があるため、その対策として使う。失敗しても通常の opener で続行する。
    """
    global _opener
    if _opener is not None:
        return _opener
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", _USER_AGENT),
                         ("Accept", "application/json")]
    try:
        opener.open("https://fc.yahoo.com", timeout=15).read()
    except Exception:
        pass  # Cookie 取得失敗時はそのまま続行（推測で補完しない）
    _opener = opener
    return _opener

# ---------------------------------------------------------------------------
# 銘柄定義
# ---------------------------------------------------------------------------
# category: "target"（対象）/ "semi"（準対象）/ "excluded"（対象外・検証参考のみ）
TICKERS = [
    {"symbol": "SOXL", "name": "SOXL（半導体3倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "TECL", "name": "TECL（テック3倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "TQQQ", "name": "TQQQ（NASDAQ100 3倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "SPXL", "name": "SPXL（S&P500 3倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "SSO", "name": "SSO（S&P500 2倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "QLD", "name": "QLD（NASDAQ100 2倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "UDOW", "name": "UDOW（ダウ30 3倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "FAS", "name": "FAS（金融3倍）", "category": "target",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "TNA", "name": "TNA（小型株3倍）", "category": "semi",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "KORU", "name": "KORU（韓国株3倍）", "category": "semi",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "1570.T", "name": "1570（日経平均レバレッジ）", "category": "semi",
     "benchmark": "^N225", "tz": "Asia/Tokyo"},
]

# 対象外（カード表示せず、エビデンス欄に理由と実測値のみ）。
# 検証スクリプトでは参考計算のみ行う。
EXCLUDED_TICKERS = [
    {"symbol": "NUGT", "name": "NUGT（金鉱株）", "category": "excluded",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "YINN", "name": "YINN（中国株）", "category": "excluded",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "EDC", "name": "EDC（新興国）", "category": "excluded",
     "benchmark": "^GSPC", "tz": "America/New_York"},
    {"symbol": "ERX", "name": "ERX（エネルギー）", "category": "excluded",
     "benchmark": "^GSPC", "tz": "America/New_York"},
]

BENCHMARKS = {
    "^GSPC": {"name": "S&P 500", "tz": "America/New_York"},
    "^N225": {"name": "日経平均", "tz": "Asia/Tokyo"},
}

# ルール閾値（変更した場合は index.html の設定変更履歴にも残すこと）
RULES = {
    "buy_line": 32.0,          # 第1打: 確定週比率RSI 32以下
    "second_line": 31.0,       # 第2打候補: RSI 31以下
    "watch_line": 35.0,        # 警戒ゾーン上限 / 35以上は買わない
    "take_profit_line": 70.0,  # 利確圏
    "rsi_period": 14,
    "divergence_valid_weeks": 4,
    "pivot_wing": 2,
}


# ---------------------------------------------------------------------------
# Yahoo Finance 取得
# ---------------------------------------------------------------------------
class FetchError(Exception):
    pass


def fetch_daily(symbol: str, period1: int, period2: int, tz_name: str,
                retries: int = 5) -> dict:
    """Yahoo chart API から日足を取得し、取引所TZの日付で整形して返す。

    戻り値: {
      symbol, currency, exchange_tz, price_type ("adjclose"/"close"),
      bars: [{date: "YYYY-MM-DD", adjclose: float, close: float|None}, ...],
      missing_bars: int,  # adjclose が null で除外した日数
    }
    取得に失敗した場合は FetchError を送出する（推測で補完しない）。
    """
    hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
    path = "/v8/finance/chart/" + urllib.parse.quote(symbol, safe="")
    query = urllib.parse.urlencode({
        "period1": period1,
        "period2": period2,
        "interval": "1d",
        "events": "div,splits",
    })
    last_err = None
    payload = None
    opener = _get_opener()
    for attempt in range(retries):
        host = hosts[attempt % len(hosts)]
        url = f"https://{host}{path}?{query}"
        req = urllib.request.Request(url, headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
        })
        try:
            with opener.open(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                # レート制限: 長めの待機 + ジッタで再試行する
                time.sleep(15 * (attempt + 1) + random.uniform(0, 5))
            else:
                time.sleep(2 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    if payload is None:
        raise FetchError(f"{symbol}: 取得失敗 ({last_err})")

    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise FetchError(f"{symbol}: APIエラー {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise FetchError(f"{symbol}: 結果が空です")
    result = results[0]
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    quote = (indicators.get("quote") or [{}])[0]
    closes = quote.get("close") or []
    adj_list = indicators.get("adjclose") or []
    adjcloses = adj_list[0].get("adjclose") if adj_list else None

    price_type = "adjclose"
    if not adjcloses:
        # 指数など adjclose が無い場合は close を使う（ベンチマークは価格指数前提）
        adjcloses = closes
        price_type = "close"
    if not timestamps or not adjcloses:
        raise FetchError(f"{symbol}: 日足データがありません")

    tz = ZoneInfo(tz_name)
    bars = []
    missing = 0
    seen_dates = set()
    for i, ts in enumerate(timestamps):
        adj = adjcloses[i] if i < len(adjcloses) else None
        close = closes[i] if i < len(closes) else None
        d = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz).date()
        if adj is None or (isinstance(adj, float) and math.isnan(adj)):
            missing += 1
            continue
        if d in seen_dates:
            continue
        seen_dates.add(d)
        bars.append({
            "date": d.isoformat(),
            "adjclose": float(adj),
            "close": float(close) if close is not None else None,
        })
    bars.sort(key=lambda b: b["date"])
    if not bars:
        raise FetchError(f"{symbol}: 有効な日足がありません")
    return {
        "symbol": symbol,
        "currency": meta.get("currency"),
        "exchange_tz": meta.get("exchangeTimezoneName") or tz_name,
        "long_name": meta.get("longName"),
        "price_type": price_type,
        "bars": bars,
        "missing_bars": missing,
    }


# ---------------------------------------------------------------------------
# データ品質チェック
# ---------------------------------------------------------------------------
def quality_flags(bars: list[dict]) -> list[str]:
    """欠損・異常値のフラグを返す（推測で補完はしない）。"""
    flags = []
    prev = None
    for b in bars:
        v = b["adjclose"]
        if v <= 0:
            flags.append(f"非正の価格: {b['date']} {v}")
        if prev is not None:
            d0 = date.fromisoformat(prev["date"])
            d1 = date.fromisoformat(b["date"])
            gap = (d1 - d0).days
            if gap > 10:
                flags.append(f"取引日ギャップ{gap}日: {prev['date']}→{b['date']}")
            if prev["adjclose"] > 0:
                chg = v / prev["adjclose"] - 1.0
                # adjclose は分割・配当調整済みのため、極端な跳びは
                # 調整不連続やデータ異常の候補としてフラグを立てる
                if abs(chg) > 0.60:
                    flags.append(
                        f"前日比の極端な跳び {chg:+.1%}: {b['date']}")
        prev = b
    return flags


# ---------------------------------------------------------------------------
# 週足・月足集計
# ---------------------------------------------------------------------------
def to_weekly(bars: list[dict]) -> list[dict]:
    """日足を ISO 週で集計し、その週の最終取引日の終値を採用する。

    bars の date は取引所TZの日付である前提。
    戻り値: [{week_key: "2026-W50", week_start: 月曜の日付,
              last_date: 最終取引日, close: float, trading_days: int}, ...]
    """
    weeks: dict[tuple[int, int], dict] = {}
    for b in bars:
        d = date.fromisoformat(b["date"])
        iso = d.isocalendar()
        key = (iso[0], iso[1])
        monday = d - timedelta(days=d.weekday())
        w = weeks.get(key)
        if w is None:
            weeks[key] = {
                "week_key": f"{iso[0]}-W{iso[1]:02d}",
                "week_start": monday.isoformat(),
                "last_date": b["date"],
                "close": b["adjclose"],
                "trading_days": 1,
            }
        else:
            w["trading_days"] += 1
            if b["date"] >= w["last_date"]:
                w["last_date"] = b["date"]
                w["close"] = b["adjclose"]
    return [weeks[k] for k in sorted(weeks.keys())]


def to_monthly(bars: list[dict]) -> list[dict]:
    """日足を月で集計し、その月の最終取引日の終値を採用する。"""
    months: dict[str, dict] = {}
    for b in bars:
        key = b["date"][:7]  # YYYY-MM
        m = months.get(key)
        if m is None:
            months[key] = {"month": key, "last_date": b["date"],
                           "close": b["adjclose"]}
        elif b["date"] >= m["last_date"]:
            m["last_date"] = b["date"]
            m["close"] = b["adjclose"]
    return [months[k] for k in sorted(months.keys())]


def align_ratio(etf_periods: list[dict], bench_periods: list[dict],
                key_field: str) -> list[dict]:
    """ETF とベンチマークを同じ期間キーで対応付け、比率系列を作る。"""
    bench_map = {p[key_field]: p for p in bench_periods}
    out = []
    for p in etf_periods:
        b = bench_map.get(p[key_field])
        if b is None or b["close"] == 0:
            continue
        row = dict(p)
        row["bench_close"] = b["close"]
        row["bench_last_date"] = b["last_date"]
        row["ratio"] = p["close"] / b["close"]
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# テクニカル計算
# ---------------------------------------------------------------------------
def wilder_rsi(values: list[float], period: int = 14) -> list[float | None]:
    """Wilder 方式 RSI。先頭 period 本は None（index period から値が入る）。"""
    n = len(values)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    gains = []
    losses = []
    for i in range(1, n):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    def rsi_from(ag: float, al: float) -> float:
        if al == 0:
            return 100.0 if ag > 0 else 50.0
        rs = ag / al
        return 100.0 - 100.0 / (1.0 + rs)

    out[period] = rsi_from(avg_gain, avg_loss)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        out[i] = rsi_from(avg_gain, avg_loss)
    return out


def ema_series(values: list[float], period: int) -> list[float | None]:
    """EMA（初期値は単純平均でシード）。"""
    n = len(values)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1)
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    prev = seed
    for i in range(period, n):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def macd_series(values: list[float], fast: int = 12, slow: int = 26,
                signal: int = 9) -> dict:
    """MACD 一式。戻り値: {macd, signal, hist} 各 list[float|None]。"""
    ema_fast = ema_series(values, fast)
    ema_slow = ema_series(values, slow)
    macd: list[float | None] = [None] * len(values)
    for i in range(len(values)):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            macd[i] = ema_fast[i] - ema_slow[i]
    # シグナルは MACD が定義された区間に対して EMA を取る
    defined = [(i, v) for i, v in enumerate(macd) if v is not None]
    sig: list[float | None] = [None] * len(values)
    hist: list[float | None] = [None] * len(values)
    if len(defined) >= signal:
        sub = ema_series([v for _, v in defined], signal)
        for (idx, _), s in zip(defined, sub):
            sig[idx] = s
            if s is not None:
                hist[idx] = macd[idx] - s
    return {"macd": macd, "signal": sig, "hist": hist}


def find_pivots(values: list[float | None], kind: str,
                wing: int = 2) -> list[int]:
    """±wing 週ピボットのインデックス一覧（kind: "low" / "high"）。

    ピボット週 i は i+wing 週目の終値が確定した時点で確定する。
    None を含む窓はピボットにしない。
    """
    pivots = []
    n = len(values)
    for i in range(wing, n - wing):
        v = values[i]
        if v is None:
            continue
        window = values[i - wing:i + wing + 1]
        if any(x is None for x in window):
            continue
        others = window[:wing] + window[wing + 1:]
        if kind == "low" and all(v < x for x in others):
            pivots.append(i)
        elif kind == "high" and all(v > x for x in others):
            pivots.append(i)
    return pivots


def divergence_status(prices: list[float], rsi: list[float | None],
                      dates: list[str], kind: str,
                      wing: int = 2, valid_weeks: int = 4) -> dict:
    """強気（kind="bullish"）／弱気（kind="bearish"）ダイバージェンス判定。

    価格と比率RSIの双方でピボットになった同一週（共同ピボット）の
    直近2つを比較する。週がずれたピボット同士は比較しない。
    判定日は2つ目のピボットの確定日（ピボット週 + wing 週）。
    確定日から valid_weeks 週間以内を「点灯中」とする。
    系列は確定週のみで構成されている前提。
    """
    pivot_kind = "low" if kind == "bullish" else "high"
    price_pivots = set(find_pivots(prices, pivot_kind, wing))
    rsi_pivots = set(find_pivots(rsi, pivot_kind, wing))
    joint = sorted(price_pivots & rsi_pivots)
    result = {
        "active": False,
        "judged_date": None,
        "pivot_dates": [],
        "detail": None,
    }
    if len(joint) < 2:
        return result
    i1, i2 = joint[-2], joint[-1]
    confirm_idx = i2 + wing
    if kind == "bullish":
        diverged = prices[i2] < prices[i1] and rsi[i2] > rsi[i1]
    else:
        diverged = prices[i2] > prices[i1] and rsi[i2] < rsi[i1]
    if not diverged:
        return result
    latest_idx = len(prices) - 1
    result["pivot_dates"] = [dates[i1], dates[i2]]
    result["judged_date"] = dates[confirm_idx]
    result["detail"] = {
        "price_1": prices[i1], "price_2": prices[i2],
        "rsi_1": round(rsi[i1], 2), "rsi_2": round(rsi[i2], 2),
    }
    result["active"] = (latest_idx - confirm_idx) <= valid_weeks
    return result


def rsi_reversal_status(rsi: list[float | None], dates: list[str],
                        wing: int = 2, valid_weeks: int = 4) -> dict:
    """RSI反転判定。

    直近のRSI安値ピボット確定後 valid_weeks 週間以内で、RSIがピボット値より
    高く、前週比でも上昇し、ピボット以降にRSI安値を更新していない状態。
    判定日は条件が最初に成立した週の最終取引日。
    系列は確定週のみで構成されている前提。
    """
    result = {"active": False, "judged_date": None, "pivot_date": None,
              "pivot_rsi": None}
    pivots = find_pivots(rsi, "low", wing)
    if not pivots:
        return result
    p = pivots[-1]
    confirm_idx = p + wing
    latest_idx = len(rsi) - 1
    result["pivot_date"] = dates[p]
    result["pivot_rsi"] = round(rsi[p], 2)
    if latest_idx - confirm_idx > valid_weeks:
        return result
    # 現在（最新確定週）で条件を満たすか
    def condition_at(i: int) -> bool:
        if rsi[i] is None or rsi[i - 1] is None:
            return False
        if not (rsi[i] > rsi[p] and rsi[i] > rsi[i - 1]):
            return False
        # ピボット以降にRSI安値を更新していない
        segment = [x for x in rsi[p:i + 1] if x is not None]
        return min(segment) >= rsi[p]

    if not condition_at(latest_idx):
        return result
    judged = latest_idx
    for i in range(confirm_idx, latest_idx + 1):
        if condition_at(i):
            judged = i
            break
    result["active"] = True
    result["judged_date"] = dates[judged]
    return result


def monthly_macd_status(months: list[dict]) -> dict:
    """月足比率MACDの状態。months は確定月のみの比率系列（align_ratio 済み）。

    「クロス発生」（直近確定月にヒストグラム符号が反転）と
    「クロス圏」（デッド／ゴールデン圏に滞留）を区別し、直近クロス月を併記。
    """
    result = {
        "state": None,            # "dead_zone" / "golden_zone" / None
        "cross_occurred": False,  # 直近確定月にクロスが発生したか
        "cross_type": None,       # "dead" / "golden"
        "last_cross_month": None,
        "last_cross_type": None,
        "month": None,
        "macd": None, "signal": None, "hist": None,
    }
    if len(months) < 35:  # EMA26 + シグナル9 が揃わない
        return result
    ratios = [m["ratio"] for m in months]
    m = macd_series(ratios)
    hist = m["hist"]
    # 直近のクロス月を探す
    last_cross_idx = None
    last_cross_type = None
    for i in range(1, len(hist)):
        if hist[i] is None or hist[i - 1] is None:
            continue
        if hist[i - 1] >= 0 and hist[i] < 0:
            last_cross_idx, last_cross_type = i, "dead"
        elif hist[i - 1] <= 0 and hist[i] > 0:
            last_cross_idx, last_cross_type = i, "golden"
    latest = len(months) - 1
    if hist[latest] is None:
        return result
    result["month"] = months[latest]["month"]
    result["macd"] = m["macd"][latest]
    result["signal"] = m["signal"][latest]
    result["hist"] = hist[latest]
    result["state"] = "dead_zone" if hist[latest] < 0 else "golden_zone"
    if last_cross_idx is not None:
        result["last_cross_month"] = months[last_cross_idx]["month"]
        result["last_cross_type"] = last_cross_type
        if last_cross_idx == latest:
            result["cross_occurred"] = True
            result["cross_type"] = last_cross_type
    return result


def badge_for_rsi(rsi: float | None) -> dict | None:
    """確定週RSIから状態バッジを決める（色＋文言＋アイコン形状）。"""
    if rsi is None:
        return None
    if rsi <= RULES["buy_line"]:
        return {"key": "buy_zone", "label": "買い場", "icon": "circle"}
    if rsi < RULES["watch_line"]:
        return {"key": "watch", "label": "警戒", "icon": "triangle"}
    if rsi < RULES["take_profit_line"]:
        return {"key": "wait", "label": "待機", "icon": "square"}
    return {"key": "take_profit_zone", "label": "利確圏", "icon": "diamond"}


def now_jst_iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def round_or_none(v, digits=2):
    return round(v, digits) if v is not None else None
