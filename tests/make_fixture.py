"""受け入れテスト用フィクスチャ生成（2026-12-09 時点の日足入力）。

日次バッチと同じ取得方法（Yahoo chart API、日足 adjclose、直近10年）で
取得し、各銘柄・ベンチマークのバーを 2026-12-09（取引所日付）以前に
切り詰めて tests/fixtures/ に分割保存する（meta.json + us*.json / jp*.json。
米国銘柄は共通の日付軸を使い、値は小数点6桁に丸める）。

フィクスチャは一度生成したら固定する。ライブ取得データに対する
一致テストは、adjclose の後日修正で誤って失敗するため行わない。

使い方: python3 tests/make_fixture.py
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import common

CUTOFF_DATE = "2026-12-09"
OUT_DIR = Path(__file__).resolve().parent / "fixtures"
US_GROUPS = [["SOXL", "TECL", "TQQQ"], ["SPXL", "SSO", "QLD"],
             ["UDOW", "FAS", "TNA"], ["KORU", "^GSPC"]]
JP_SYMBOLS = ["1570.T", "^N225"]


def main() -> int:
    now_utc = datetime.now(timezone.utc)
    period2 = int(now_utc.timestamp()) + 86400
    period1 = int((now_utc - timedelta(days=int(365.25 * 10) + 30)).timestamp())

    symbols = {}
    targets = [(t["symbol"], t["tz"]) for t in common.TICKERS]
    targets += [(s, info["tz"]) for s, info in common.BENCHMARKS.items()]
    for symbol, tz in targets:
        data = common.fetch_daily(symbol, period1, period2, tz)
        bars = [{"date": b["date"], "adjclose": b["adjclose"]}
                for b in data["bars"] if b["date"] <= CUTOFF_DATE]
        symbols[symbol] = {
            "tz": tz,
            "price_type": data["price_type"],
            "bars": bars,
        }
        print(f"{symbol}: {len(bars)} bars, latest {bars[-1]['date']}")
        time.sleep(0.3)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    meta_symbols = {}
    for i, group in enumerate(US_GROUPS, 1):
        dates = [b["date"] for b in symbols[group[0]]["bars"]]
        series = {}
        for symbol in group:
            bars = symbols[symbol]["bars"]
            assert [b["date"] for b in bars] == dates, symbol
            series[symbol] = [round(b["adjclose"], 6) for b in bars]
            meta_symbols[symbol] = {
                "tz": symbols[symbol]["tz"],
                "price_type": symbols[symbol]["price_type"],
                "part": f"us{i}.json",
            }
        part = {"dates": dates, "series": series}
        (OUT_DIR / f"us{i}.json").write_text(
            json.dumps(part, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
    for i, symbol in enumerate(JP_SYMBOLS, 1):
        bars = symbols[symbol]["bars"]
        part = {"series": {symbol: {
            "dates": [b["date"] for b in bars],
            "adjclose": [round(b["adjclose"], 6) for b in bars],
        }}}
        meta_symbols[symbol] = {
            "tz": symbols[symbol]["tz"],
            "price_type": symbols[symbol]["price_type"],
            "part": f"jp{i}.json",
        }
        (OUT_DIR / f"jp{i}.json").write_text(
            json.dumps(part, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
    meta = {
        "description": (
            "2026-12-09時点の日足入力フィクスチャ（Yahoo Finance chart API、"
            "日足・調整後終値 adjclose、直近10年、各バーの日付は取引所TZ）。"
            "受け入れテストはこの入力に対して進行中の週を含める方式の"
            "週足比率RSI（Wilder 14週）を計算し、期待値と小数点第1位まで"
            "一致することを検証する。保存形式: 米国銘柄は共通の日付軸"
            "（us*.json の dates）と銘柄別 adjclose 配列、日本銘柄は jp*.json に"
            "銘柄別 dates/adjclose。値は小数点6桁に丸め。"),
        "cutoff_date": CUTOFF_DATE,
        "generated_at": common.now_jst_iso(),
        "symbols": meta_symbols,
    }
    (OUT_DIR / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    print(f"wrote fixture parts to {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
