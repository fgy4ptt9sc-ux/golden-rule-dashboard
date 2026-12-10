"""黄金ルール・ダッシュボード 日次バッチ。

Yahoo Finance chart API から日足・調整後終値（直近10年）を取得し、
週足比率RSI（Wilder 14週）等を計算して data/dashboard.json を生成する。
中間データ（比率系列・RSI系列）は data/intermediate/ に保存する。

運用方針:
- 取得失敗した銘柄は前回JSONの値を保持し「取得失敗」として明示する
  （推測で補完しない）。全銘柄失敗時は dashboard.json を上書きせず異常終了。
- バッジ判定は確定週（直近の完了週）のRSIを正とし、進行中の週は
  「暫定」として併記する。
- 手動更新（GitHub Actions の workflow_dispatch）も同じ本スクリプトを使う。

使い方: python3 scripts/fetch_and_compute.py [--data-dir data]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
from common import FetchError

REPO_ROOT = Path(__file__).resolve().parent.parent

# 取引所の通常クローズ時刻（現地時間）。週の完了判定に使う。
MARKET_CLOSE = {
    "America/New_York": (16, 0),
    "Asia/Tokyo": (15, 0),
}

# 最新バーがこの日数より古ければ「古い」データとして明示する
STALE_DAYS = 6


def week_is_complete(tz_name: str, now_local: datetime) -> bool:
    """現在のISO週の取引が完了しているか（金曜クローズ後〜日曜）。"""
    wd = now_local.weekday()  # Mon=0 ... Sun=6
    if wd >= 5:
        return True
    if wd == 4:  # Friday
        ch, cm = MARKET_CLOSE.get(tz_name, (16, 0))
        return (now_local.hour, now_local.minute) >= (ch, cm)
    return False


def split_confirmed_provisional(weekly: list[dict], tz_name: str,
                                now_utc: datetime) -> tuple[int, int | None]:
    """週足系列から (確定週インデックス, 暫定週インデックス or None) を返す。"""
    tz = ZoneInfo(tz_name)
    now_local = now_utc.astimezone(tz)
    iso = now_local.date().isocalendar()
    current_key = f"{iso[0]}-W{iso[1]:02d}"
    latest_idx = len(weekly) - 1
    if weekly[latest_idx]["week_key"] == current_key and \
            not week_is_complete(tz_name, now_local):
        return latest_idx - 1, latest_idx
    return latest_idx, None


def compute_ticker(ticker: dict, etf_data: dict, bench_data: dict,
                   now_utc: datetime, fetched_at: str) -> tuple[dict, dict]:
    """1銘柄分の判定を計算し (カード用dict, 中間データdict) を返す。"""
    tz_name = ticker["tz"]
    bars = etf_data["bars"]
    latest_bar = bars[-1]

    weekly = common.align_ratio(common.to_weekly(bars),
                                common.to_weekly(bench_data["bars"]),
                                "week_key")
    ratios = [w["ratio"] for w in weekly]
    prices = [w["close"] for w in weekly]
    dates = [w["last_date"] for w in weekly]
    rsi = common.wilder_rsi(ratios, common.RULES["rsi_period"])

    conf_idx, prov_idx = split_confirmed_provisional(weekly, tz_name, now_utc)
    conf_rsi = rsi[conf_idx]
    prev_rsi = rsi[conf_idx - 1] if conf_idx >= 1 else None
    prov_rsi = rsi[prov_idx] if prov_idx is not None else None

    # ダイバージェンス・反転は確定週までの系列で判定する
    # （暫定週は値が変わり得るためピボット確定に使わない）
    c_prices = prices[:conf_idx + 1]
    c_rsi = rsi[:conf_idx + 1]
    c_dates = dates[:conf_idx + 1]
    bullish = common.divergence_status(
        c_prices, c_rsi, c_dates, "bullish",
        wing=common.RULES["pivot_wing"],
        valid_weeks=common.RULES["divergence_valid_weeks"])
    bearish = common.divergence_status(
        c_prices, c_rsi, c_dates, "bearish",
        wing=common.RULES["pivot_wing"],
        valid_weeks=common.RULES["divergence_valid_weeks"])
    reversal = common.rsi_reversal_status(
        c_rsi, c_dates,
        wing=common.RULES["pivot_wing"],
        valid_weeks=common.RULES["divergence_valid_weeks"])

    # 月足MACDは確定月のみ（進行中の月を除外）
    tz = ZoneInfo(tz_name)
    current_month = now_utc.astimezone(tz).strftime("%Y-%m")
    monthly = [m for m in common.align_ratio(
        common.to_monthly(bars), common.to_monthly(bench_data["bars"]),
        "month") if m["month"] < current_month]
    macd = common.monthly_macd_status(monthly)

    # データ鮮度
    today_local = now_utc.astimezone(tz).date()
    latest_date = datetime.strptime(latest_bar["date"], "%Y-%m-%d").date()
    age_days = (today_local - latest_date).days
    data_status = "ok" if age_days <= STALE_DAYS else "stale"

    flags = common.quality_flags(bars)
    if etf_data["missing_bars"]:
        flags.append(f"adjclose欠損 {etf_data['missing_bars']}日分を除外")
    if etf_data["price_type"] != "adjclose":
        flags.append("adjcloseが取得できずcloseを使用")

    card = {
        "symbol": ticker["symbol"],
        "name": ticker["name"],
        "category": ticker["category"],
        "benchmark": ticker["benchmark"],
        "benchmark_name": common.BENCHMARKS[ticker["benchmark"]]["name"],
        "currency": etf_data["currency"],
        "latest_adjclose": latest_bar["adjclose"],
        "latest_date": latest_bar["date"],
        "fetched_at": fetched_at,
        "data_status": data_status,  # ok / stale / failed
        "data_age_days": age_days,
        "quality_flags": flags,
        "error": None,
        "confirmed": {
            "week_key": weekly[conf_idx]["week_key"],
            "week_end_date": weekly[conf_idx]["last_date"],
            "rsi": common.round_or_none(conf_rsi),
            "rsi_prev": common.round_or_none(prev_rsi),
            "rsi_change": (round(conf_rsi - prev_rsi, 2)
                           if conf_rsi is not None and prev_rsi is not None
                           else None),
            "distance_to_buy_line": (
                round(conf_rsi - common.RULES["buy_line"], 2)
                if conf_rsi is not None else None),
            "badge": common.badge_for_rsi(conf_rsi),
        },
        "provisional": None,
        "divergence_bullish": bullish,
        "divergence_bearish": bearish,
        "rsi_reversal": reversal,
        "monthly_macd": {
            "state": macd["state"],
            "cross_occurred": macd["cross_occurred"],
            "cross_type": macd["cross_type"],
            "last_cross_month": macd["last_cross_month"],
            "last_cross_type": macd["last_cross_type"],
            "month": macd["month"],
            "macd": macd["macd"],
            "signal": macd["signal"],
            "hist": macd["hist"],
        },
    }
    if prov_idx is not None:
        card["provisional"] = {
            "week_key": weekly[prov_idx]["week_key"],
            "week_end_date": weekly[prov_idx]["last_date"],
            "rsi": common.round_or_none(prov_rsi),
            "buy_line_reached": bool(
                prov_rsi is not None
                and prov_rsi <= common.RULES["buy_line"]
                and (conf_rsi is None
                     or conf_rsi > common.RULES["buy_line"])),
        }

    intermediate = {
        "symbol": ticker["symbol"],
        "benchmark": ticker["benchmark"],
        "generated_at": fetched_at,
        "note": "週足比率系列とWilder RSI(14)。検算用中間データ。",
        "weekly": [
            {
                "week_key": w["week_key"],
                "week_start": w["week_start"],
                "last_date": w["last_date"],
                "etf_close": w["close"],
                "bench_close": w["bench_close"],
                "ratio": w["ratio"],
                "rsi": rsi[i],
                "confirmed": i <= conf_idx,
            }
            for i, w in enumerate(weekly)
        ],
    }
    return card, intermediate


def build_conclusion(cards: list[dict]) -> dict:
    """総合結論の材料（買い場・利確圏・ダイバージェンス点灯・最接近銘柄）。"""
    usable = [c for c in cards
              if c["data_status"] != "failed"
              and c["confirmed"]["rsi"] is not None]
    buy_zone = [{"symbol": c["symbol"], "rsi": c["confirmed"]["rsi"]}
                for c in usable
                if c["confirmed"]["rsi"] <= common.RULES["buy_line"]]
    take_profit = [{"symbol": c["symbol"], "rsi": c["confirmed"]["rsi"]}
                   for c in usable
                   if c["confirmed"]["rsi"] >= common.RULES["take_profit_line"]]
    divergence = [{"symbol": c["symbol"], "kind": "bullish",
                   "judged_date": c["divergence_bullish"]["judged_date"]}
                  for c in usable if c["divergence_bullish"]["active"]]
    divergence += [{"symbol": c["symbol"], "kind": "bearish",
                    "judged_date": c["divergence_bearish"]["judged_date"]}
                   for c in usable
                   if c["divergence_bearish"]["active"]
                   and c["confirmed"]["rsi"] >= common.RULES["take_profit_line"]]
    provisional_buy = [
        {"symbol": c["symbol"], "rsi": c["provisional"]["rsi"]}
        for c in usable
        if c["provisional"] and c["provisional"]["buy_line_reached"]]
    closest = None
    if usable:
        c = min(usable, key=lambda x: x["confirmed"]["rsi"])
        closest = {"symbol": c["symbol"], "rsi": c["confirmed"]["rsi"],
                   "distance": c["confirmed"]["distance_to_buy_line"]}
    failed = [c["symbol"] for c in cards if c["data_status"] == "failed"]
    stale = [c["symbol"] for c in cards if c["data_status"] == "stale"]
    return {
        "buy_zone": buy_zone,
        "take_profit_zone": take_profit,
        "divergence_active": divergence,
        "provisional_buy_line": provisional_buy,
        "closest_to_buy_line": closest,
        "failed_symbols": failed,
        "stale_symbols": stale,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=str(REPO_ROOT / "data"),
                        help="出力先データディレクトリ")
    args = parser.parse_args()
    data_dir = Path(args.data_dir)
    intermediate_dir = data_dir / "intermediate"
    intermediate_dir.mkdir(parents=True, exist_ok=True)
    dashboard_path = data_dir / "dashboard.json"

    now_utc = datetime.now(timezone.utc)
    fetched_at = common.now_jst_iso()
    # 運用計算用は直近10年（週足が10年分揃うよう少し余分に取る）
    period2 = int(now_utc.timestamp()) + 86400
    period1 = int((now_utc - timedelta(days=int(365.25 * 10) + 30)).timestamp())

    previous = {}
    if dashboard_path.exists():
        try:
            prev_json = json.loads(dashboard_path.read_text(encoding="utf-8"))
            previous = {c["symbol"]: c for c in prev_json.get("tickers", [])}
        except (json.JSONDecodeError, OSError):
            previous = {}

    # ベンチマーク取得
    bench_data: dict[str, dict | None] = {}
    bench_errors: dict[str, str] = {}
    for symbol, info in common.BENCHMARKS.items():
        try:
            bench_data[symbol] = common.fetch_daily(
                symbol, period1, period2, info["tz"])
            print(f"[ok] benchmark {symbol}: "
                  f"{len(bench_data[symbol]['bars'])} bars, "
                  f"latest {bench_data[symbol]['bars'][-1]['date']}")
        except FetchError as e:
            bench_data[symbol] = None
            bench_errors[symbol] = str(e)
            print(f"[fail] benchmark {symbol}: {e}", file=sys.stderr)
        time.sleep(0.3)

    cards = []
    success = 0
    for ticker in common.TICKERS:
        symbol = ticker["symbol"]
        try:
            bench = bench_data.get(ticker["benchmark"])
            if bench is None:
                raise FetchError(
                    f"ベンチマーク {ticker['benchmark']} 取得失敗: "
                    f"{bench_errors.get(ticker['benchmark'])}")
            etf_data = common.fetch_daily(symbol, period1, period2,
                                          ticker["tz"])
            card, intermediate = compute_ticker(
                ticker, etf_data, bench, now_utc, fetched_at)
            cards.append(card)
            success += 1
            fname = symbol.replace(".", "_") + ".json"
            (intermediate_dir / fname).write_text(
                json.dumps(intermediate, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8")
            print(f"[ok] {symbol}: latest {card['latest_date']} "
                  f"confirmed RSI {card['confirmed']['rsi']} "
                  f"provisional {card['provisional']['rsi'] if card['provisional'] else '-'} "
                  f"status {card['data_status']}")
        except FetchError as e:
            print(f"[fail] {symbol}: {e}", file=sys.stderr)
            prev = previous.get(symbol)
            if prev is not None:
                # 前回値を保持し、取得失敗として明示する（正常判定にしない）
                carried = dict(prev)
                carried["data_status"] = "failed"
                carried["error"] = str(e)
                carried["failed_at"] = fetched_at
                cards.append(carried)
            else:
                cards.append({
                    "symbol": symbol,
                    "name": ticker["name"],
                    "category": ticker["category"],
                    "benchmark": ticker["benchmark"],
                    "benchmark_name":
                        common.BENCHMARKS[ticker["benchmark"]]["name"],
                    "currency": None,
                    "latest_adjclose": None,
                    "latest_date": None,
                    "fetched_at": None,
                    "data_status": "failed",
                    "data_age_days": None,
                    "quality_flags": [],
                    "error": str(e),
                    "failed_at": fetched_at,
                    "confirmed": {"week_key": None, "week_end_date": None,
                                  "rsi": None, "rsi_prev": None,
                                  "rsi_change": None,
                                  "distance_to_buy_line": None,
                                  "badge": None},
                    "provisional": None,
                    "divergence_bullish": {"active": False,
                                           "judged_date": None,
                                           "pivot_dates": [],
                                           "detail": None},
                    "divergence_bearish": {"active": False,
                                           "judged_date": None,
                                           "pivot_dates": [],
                                           "detail": None},
                    "rsi_reversal": {"active": False, "judged_date": None,
                                     "pivot_date": None, "pivot_rsi": None},
                    "monthly_macd": {"state": None, "cross_occurred": False,
                                     "cross_type": None,
                                     "last_cross_month": None,
                                     "last_cross_type": None, "month": None,
                                     "macd": None, "signal": None,
                                     "hist": None},
                })
        time.sleep(0.3)

    if success == 0:
        print("全銘柄の取得に失敗。前回JSONを保持して異常終了します。",
              file=sys.stderr)
        return 1

    output = {
        "generated_at": fetched_at,
        "generated_at_utc": now_utc.isoformat(timespec="seconds"),
        "source": "Yahoo Finance chart API（日足・調整後終値 adjclose）",
        "rules": common.RULES,
        "conclusion": build_conclusion(cards),
        "tickers": cards,
    }
    dashboard_path.write_text(
        json.dumps(output, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {dashboard_path} ({success}/{len(common.TICKERS)} ok)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
