"""受け入れテスト + 計算ロジック単体テスト。

受け入れテスト: 2026-12-09 時点の日足フィクスチャに対して、
進行中の週を含める方式の週足比率RSI（Wilder 14週）が
ユーザー提示の値と小数点第1位まで一致することを検証する。
ライブ取得データに対する一致テストは行わない
（adjclose の後日修正で誤って失敗するため）。

実行: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import unittest
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import common

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def load_fixture() -> dict:
    """分割保存されたフィクスチャ（meta.json + us*.json / jp.json）を読み、
    symbols[symbol]["bars"] = [{"date": ..., "adjclose": ...}, ...] の形に戻す。"""
    meta = json.loads((FIXTURE_DIR / "meta.json").read_text(encoding="utf-8"))
    parts = {}
    symbols = {}
    for symbol, info in meta["symbols"].items():
        part_name = info["part"]
        if part_name not in parts:
            parts[part_name] = json.loads(
                (FIXTURE_DIR / part_name).read_text(encoding="utf-8"))
        part = parts[part_name]
        if "dates" in part:  # 米国銘柄: 共通の日付軸
            dates = part["dates"]
            values = part["series"][symbol]
        else:  # 日本銘柄: 銘柄別の日付軸
            dates = part["series"][symbol]["dates"]
            values = part["series"][symbol]["adjclose"]
        symbols[symbol] = {
            "tz": info["tz"],
            "price_type": info["price_type"],
            "bars": [{"date": d, "adjclose": v}
                     for d, v in zip(dates, values)],
        }
    return {"description": meta["description"],
            "cutoff_date": meta["cutoff_date"],
            "generated_at": meta["generated_at"],
            "symbols": symbols}

# ユーザー提示の受け入れ値（2026-12-09時点、進行中の週を含む比率RSI）
EXPECTED_RSI = {
    "SOXL": 35.8,
    "TECL": 36.6,
    "TQQQ": 38.5,
    "SPXL": 41.1,
    "SSO": 42.0,
    "QLD": 40.2,
    "UDOW": 45.9,
    "FAS": 51.2,
    "TNA": 42.9,
    "KORU": 40.3,
    "1570.T": 42.7,
}


def round1_half_up(v: float) -> float:
    return float(Decimal(str(v)).quantize(Decimal("0.1"),
                                           rounding=ROUND_HALF_UP))


class TestAcceptance20261209(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = load_fixture()

    def provisional_rsi(self, ticker: dict) -> float:
        symbols = self.fixture["symbols"]
        etf_bars = symbols[ticker["symbol"]]["bars"]
        bench_bars = symbols[ticker["benchmark"]]["bars"]
        weekly = common.align_ratio(common.to_weekly(etf_bars),
                                    common.to_weekly(bench_bars), "week_key")
        ratios = [w["ratio"] for w in weekly]
        rsi = common.wilder_rsi(ratios, common.RULES["rsi_period"])
        return rsi[-1]  # 進行中の週を含む最新週のRSI

    def test_us_tickers_match_expected(self):
        for ticker in common.TICKERS:
            symbol = ticker["symbol"]
            if symbol == "1570.T":
                continue  # 下の test_1570_* を参照
            with self.subTest(symbol=symbol):
                actual = self.provisional_rsi(ticker)
                self.assertIsNotNone(actual)
                self.assertEqual(
                    round1_half_up(actual), EXPECTED_RSI[symbol],
                    f"{symbol}: 計算値 {actual:.4f} → "
                    f"{round1_half_up(actual)} != 期待値 {EXPECTED_RSI[symbol]}")

    @unittest.expectedFailure
    def test_1570_provisional_matches_expected(self):
        # 既知の不一致（2026-12-10 調査済み）:
        # 2026-12-09 までの完全なデータ（1570.T・^N225 とも 12/9 バーあり）で
        # 進行中の週（2026-W50、12/7〜12/9）を含めると RSI は 41.83 → 41.8 で、
        # 期待値 42.7 と一致しない。一方、確定週（2026-W49、12/4 終値）までの
        # RSI は 42.72 → 42.7 で期待値と一致する（下のテストで検証）。
        # 米国10銘柄は進行中の週込みで全て期待値と一致するため、計算方式
        # （adjclose・ISO週・Wilder初期化・ベンチマーク対応付け）は正しく、
        # 1570 の期待値は計算時点で日本側の W50 バーが入力に含まれていなかった
        # （Yahoo の東証銘柄・日経平均の配信ラグ等）ために確定週の値になったと
        # 判断する。値を合わせるためのハードコードや方式変更はしない。
        ticker = next(t for t in common.TICKERS if t["symbol"] == "1570.T")
        actual = self.provisional_rsi(ticker)
        self.assertEqual(round1_half_up(actual), EXPECTED_RSI["1570.T"])

    def test_1570_confirmed_week_matches_expected(self):
        # 上記の原因切り分け: 確定週（2026-W49）までのRSIは期待値 42.7 と一致する
        symbols = self.fixture["symbols"]
        etf_bars = [b for b in symbols["1570.T"]["bars"]
                    if b["date"] <= "2026-12-04"]
        bench_bars = [b for b in symbols["^N225"]["bars"]
                      if b["date"] <= "2026-12-04"]
        weekly = common.align_ratio(common.to_weekly(etf_bars),
                                    common.to_weekly(bench_bars), "week_key")
        rsi = common.wilder_rsi([w["ratio"] for w in weekly], 14)
        self.assertEqual(weekly[-1]["week_key"], "2026-W49")
        self.assertEqual(round1_half_up(rsi[-1]), EXPECTED_RSI["1570.T"])


class TestWilderRsi(unittest.TestCase):
    def test_monotonic_up_is_100(self):
        values = [float(i) for i in range(1, 40)]
        rsi = common.wilder_rsi(values, 14)
        self.assertEqual(rsi[14], 100.0)
        self.assertEqual(rsi[-1], 100.0)

    def test_monotonic_down_is_0(self):
        values = [float(100 - i) for i in range(40)]
        rsi = common.wilder_rsi(values, 14)
        self.assertEqual(rsi[14], 0.0)
        self.assertEqual(rsi[-1], 0.0)

    def test_flat_is_50(self):
        rsi = common.wilder_rsi([10.0] * 30, 14)
        self.assertEqual(rsi[14], 50.0)

    def test_seed_is_sma_of_first_period(self):
        # 変化: +2,-1 を交互に。最初の14変化で avg_gain=1.0, avg_loss=0.5
        values = [100.0]
        for i in range(30):
            values.append(values[-1] + (2.0 if i % 2 == 0 else -1.0))
        rsi = common.wilder_rsi(values, 14)
        expected = 100.0 - 100.0 / (1.0 + 1.0 / 0.5)
        self.assertAlmostEqual(rsi[14], expected, places=10)

    def test_insufficient_data(self):
        rsi = common.wilder_rsi([1.0, 2.0, 3.0], 14)
        self.assertTrue(all(v is None for v in rsi))


class TestBadge(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(common.badge_for_rsi(32.0)["key"], "buy_zone")
        self.assertEqual(common.badge_for_rsi(32.01)["key"], "watch")
        self.assertEqual(common.badge_for_rsi(34.99)["key"], "watch")
        self.assertEqual(common.badge_for_rsi(35.0)["key"], "wait")
        self.assertEqual(common.badge_for_rsi(69.99)["key"], "wait")
        self.assertEqual(common.badge_for_rsi(70.0)["key"],
                         "take_profit_zone")
        self.assertIsNone(common.badge_for_rsi(None))


class TestDivergence(unittest.TestCase):
    def test_bullish_divergence_detected(self):
        # 価格は安値更新、RSI安値は切り上げ → 強気ダイバージェンス
        prices = [100, 98, 95, 92, 90, 93, 96, 94, 91, 88, 91, 94, 95]
        rsi = [50, 45, 40, 35, 30, 36, 42, 40, 37, 34, 38, 41, 42]
        dates = [f"2026-01-{i + 1:02d}" for i in range(len(prices))]
        st = common.divergence_status(prices, rsi, dates, "bullish")
        self.assertTrue(st["active"])
        self.assertEqual(st["pivot_dates"], [dates[4], dates[9]])
        self.assertEqual(st["judged_date"], dates[11])

    def test_no_divergence_when_rsi_also_new_low(self):
        prices = [100, 98, 95, 92, 90, 93, 96, 94, 91, 88, 91, 94, 95]
        rsi = [50, 45, 40, 35, 30, 36, 42, 40, 34, 28, 33, 38, 40]
        dates = [f"2026-01-{i + 1:02d}" for i in range(len(prices))]
        st = common.divergence_status(prices, rsi, dates, "bullish")
        self.assertFalse(st["active"])
        self.assertIsNone(st["judged_date"])

    def test_expired_divergence_not_active(self):
        prices = [100, 98, 95, 92, 90, 93, 96, 94, 91, 88, 91, 94, 95,
                  96, 97, 98, 99, 100]
        rsi = [50, 45, 40, 35, 30, 36, 42, 40, 37, 34, 38, 41, 42,
               43, 44, 45, 46, 47]
        dates = [f"2026-01-{i + 1:02d}" for i in range(len(prices))]
        st = common.divergence_status(prices, rsi, dates, "bullish")
        # 確定日 index11、最新 index17 → 6週経過で点灯期間（4週）切れ
        self.assertFalse(st["active"])
        self.assertEqual(st["judged_date"], dates[11])


class TestMonthlyMacd(unittest.TestCase):
    def test_dead_cross_zone_and_cross_month(self):
        # 加速上昇後に下落へ転じる比率系列 → デッドクロス圏
        ratios = [1.03 ** i for i in range(40)] + \
                 [1.03 ** 39 * 0.97 ** i for i in range(1, 20)]
        months = [{"month": f"20{20 + i // 12}-{i % 12 + 1:02d}",
                   "last_date": "2020-01-31", "close": r, "ratio": r}
                  for i, r in enumerate(ratios)]
        st = common.monthly_macd_status(months)
        self.assertEqual(st["state"], "dead_zone")
        self.assertIsNotNone(st["last_cross_month"])
        self.assertEqual(st["last_cross_type"], "dead")


if __name__ == "__main__":
    unittest.main()
