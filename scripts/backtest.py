"""黄金ルール 検証スクリプト（日次バッチとは分離）。

各ETFの設定日以降の全期間 adjclose で検証し、data/verification.json を生成する。

検証方法（ユーザー仕様）:
- エントリー: 週足比率RSI（Wilder 14週）が32を上から下へ割った週の終値
  （RSIが50を超えるまで再武装しない）
- 出口: RSIが70以上に到達した後、最初に70を割った週の終値（保有上限156週）
  ※出口のダイバージェンス条件は簡略化のため外している
- MAE/MFE は週足終値ベース（日中の含み損益は含まない）
- 集計は2通り: ①重複シグナルを含む独立集計 ②非重複集計
  （実際の資金投入を想定した逐次シミュレーション。保有中は新規エントリー
  せず、決済後にRSIが50を超えた週があって初めて再武装する）
- 未決済シグナルは最新週終値で時価評価して集計に含める（その旨を明示）
- 手数料・スリッページは往復合計0.2%前提で控除前／控除後を併記

ユーザー提示のエビデンス表と自前計算結果を突き合わせ、一致／不一致を
銘柄ごとに verification.json と標準出力に報告する。再現できない場合は
reproduced フラグを false とし、ダッシュボードで「検証済み」と表示しない。

使い方: python3 scripts/backtest.py [--data-dir data]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
from common import FetchError

REPO_ROOT = Path(__file__).resolve().parent.parent

ENTRY_LINE = 32.0
REARM_LINE = 50.0
EXIT_LINE = 70.0
MAX_HOLD_WEEKS = 156
ROUND_TRIP_COST = 0.002  # 往復合計0.2%

# ユーザー提示エビデンス（全期間検証、2026-12-10再計算、手数料控除前）
# independent: [回数, 勝率%, 平均%, 中央値%, 最悪MAE%]
# non_overlapping: [回数, 勝率%, 平均%, 中央値%]
USER_EVIDENCE = {
    "SOXL": {"independent": [6, 100, 236, 189, -49],
             "non_overlapping": [6, 100, 236, 189]},
    "TECL": {"independent": [4, 100, 158, 160, -45],
             "non_overlapping": [3, 100, 117, 115]},
    "TQQQ": {"independent": [4, 75, 124, 147, -59],
             "non_overlapping": [3, 67, 94, 135]},
    "SPXL": {"independent": [7, 100, 139, 141, -44],
             "non_overlapping": [7, 100, 139, 141]},
    "SSO": {"independent": [7, 71, 57, 75, -78],
            "non_overlapping": [6, 83, 67, 83]},
    "QLD": {"independent": [6, 83, 40, 36, -70],
            "non_overlapping": [4, 75, 35, 36]},
    "UDOW": {"independent": [4, 100, 124, 119, -49],
             "non_overlapping": [3, 100, 104, 95]},
    "FAS": {"independent": [6, 100, 80, 84, -72],
            "non_overlapping": [5, 100, 77, 73]},
    "TNA": {"independent": [8, 88, 66, 58, -82],
            "non_overlapping": [4, 75, 31, 34]},
    "KORU": {"independent": [6, 83, 130, 49, -86],
             "non_overlapping": [3, 67, -13, 8]},
    "1570.T": {"independent": [5, 100, 75, 72, -38],
               "non_overlapping": [5, 100, 75, 72]},
}
# 対象外の実測（2009年〜の検証として提示された値）
USER_EVIDENCE_EXCLUDED = {
    "NUGT": {"win_rate": 29, "mean": -30, "worst_dd": -99},
    "YINN": {"win_rate": 40},
    "EDC": {"win_rate": 56},
    "ERX": {"win_rate": 50},
}

# 突合の許容差（提示値は整数%に丸められているため）
TOLERANCE = {"count": 0, "win_rate": 0.6, "mean": 1.5, "median": 1.5,
             "worst_mae": 1.5}


def generate_signals(weekly: list[dict], rsi: list[float | None],
                     entry_line: float = ENTRY_LINE) -> list[dict]:
    """シグナル一覧を生成する（未決済シグナルを含む）。"""
    prices = [w["close"] for w in weekly]
    signals = []
    armed = True
    for i in range(1, len(weekly)):
        if rsi[i] is None or rsi[i - 1] is None:
            continue
        if not armed and rsi[i] > REARM_LINE:
            armed = True
        if armed and rsi[i - 1] > entry_line and rsi[i] <= entry_line:
            armed = False
            signals.append(make_signal(weekly, prices, rsi, i))
    return signals


def make_signal(weekly, prices, rsi, entry_idx: int) -> dict:
    entry_price = prices[entry_idx]
    exit_idx = None
    exit_reason = None
    reached_70 = False
    last_idx = min(entry_idx + MAX_HOLD_WEEKS, len(weekly) - 1)
    for j in range(entry_idx + 1, last_idx + 1):
        if rsi[j] is not None and rsi[j] >= EXIT_LINE:
            reached_70 = True
        if reached_70 and rsi[j] is not None and rsi[j] < EXIT_LINE:
            exit_idx, exit_reason = j, "rsi_below_70_after_70"
            break
        if j - entry_idx >= MAX_HOLD_WEEKS:
            exit_idx, exit_reason = j, "max_hold_156w"
            break
    closed = exit_idx is not None
    end_idx = exit_idx if closed else len(weekly) - 1
    path = [prices[k] / entry_price - 1.0
            for k in range(entry_idx + 1, end_idx + 1)]
    ret = prices[end_idx] / entry_price - 1.0
    return {
        "entry_date": weekly[entry_idx]["last_date"],
        "entry_week": weekly[entry_idx]["week_key"],
        "entry_rsi": round(rsi[entry_idx], 2),
        "entry_price": entry_price,
        "exit_date": weekly[exit_idx]["last_date"] if closed else None,
        "exit_week": weekly[exit_idx]["week_key"] if closed else None,
        "exit_rsi": round(rsi[exit_idx], 2) if closed else None,
        "exit_price": prices[exit_idx] if closed else None,
        "holding_weeks": (exit_idx - entry_idx) if closed else None,
        "return_pct": round(ret * 100, 2) if closed else None,
        "return_pct_after_cost": (
            round(((1 + ret) * (1 - ROUND_TRIP_COST) - 1) * 100, 2)
            if closed else None),
        "mae_pct": round(min(path) * 100, 2) if path else None,
        "mfe_pct": round(max(path) * 100, 2) if path else None,
        "exit_reason": exit_reason if closed else "open",
        "closed": closed,
        # 未決済シグナルの時価評価（最新週終値ベース）
        "mtm_date": None if closed else weekly[end_idx]["last_date"],
        "mtm_return_pct": None if closed else round(ret * 100, 2),
        "mtm_return_pct_after_cost": (
            None if closed
            else round(((1 + ret) * (1 - ROUND_TRIP_COST) - 1) * 100, 2)),
        "weeks_held_so_far": None if closed else end_idx - entry_idx,
        "_entry_idx": entry_idx,
        "_exit_idx": exit_idx,
    }


def aggregate(signals: list[dict], include_open_mtm: bool = True) -> dict:
    """シグナルの集計（控除前／控除後）。

    未決済シグナルは最新週終値で時価評価して含める
    （include_open_mtm=False の場合は決済済みのみ）。
    """
    usable = [s for s in signals if s["closed"] or include_open_mtm]
    if not usable:
        return {"count": 0, "open_count": 0, "win_rate": None, "mean": None,
                "median": None, "worst_mae": None,
                "win_rate_after_cost": None, "mean_after_cost": None,
                "median_after_cost": None}
    rets = [s["return_pct"] if s["closed"] else s["mtm_return_pct"]
            for s in usable]
    rets_cost = [s["return_pct_after_cost"] if s["closed"]
                 else s["mtm_return_pct_after_cost"] for s in usable]
    return {
        "count": len(usable),
        "open_count": sum(1 for s in usable if not s["closed"]),
        "win_rate": round(100.0 * sum(1 for r in rets if r > 0) / len(rets), 1),
        "mean": round(statistics.mean(rets), 1),
        "median": round(statistics.median(rets), 1),
        "worst_mae": round(min(s["mae_pct"] for s in usable), 1),
        "win_rate_after_cost": round(
            100.0 * sum(1 for r in rets_cost if r > 0) / len(rets_cost), 1),
        "mean_after_cost": round(statistics.mean(rets_cost), 1),
        "median_after_cost": round(statistics.median(rets_cost), 1),
    }


def simulate_non_overlapping(weekly: list[dict], rsi: list[float | None],
                             entry_line: float = ENTRY_LINE) -> list[dict]:
    """非重複集計用の逐次シミュレーション（実際の資金投入を想定）。

    保有中は新規エントリーしない。決済後は、フラットな週にRSIが50を
    超えたことがあって初めて再武装する（決済週自体は数えない）。
    """
    prices = [w["close"] for w in weekly]
    signals = []
    armed = True
    i = 1
    while i < len(weekly):
        if rsi[i] is None or rsi[i - 1] is None:
            i += 1
            continue
        if rsi[i] > REARM_LINE:
            armed = True
        if armed and rsi[i - 1] > entry_line and rsi[i] <= entry_line:
            s = make_signal(weekly, prices, rsi, i)
            signals.append(s)
            armed = False
            if s["_exit_idx"] is None:
                break
            i = s["_exit_idx"] + 1
            continue
        i += 1
    return signals


def yearly_breakdown(signals: list[dict]) -> dict:
    out = {}
    for s in signals:
        year = s["entry_date"][:4]
        out.setdefault(year, []).append(s)
    return {y: aggregate(ss) for y, ss in sorted(out.items())}


def regime_breakdown(signals: list[dict], weekly: list[dict],
                     bench_sma200: dict) -> dict:
    """相場環境別: エントリー週のベンチマーク終値が200週移動平均より上／下。

    定義: ベンチマーク週足終値の200週単純移動平均（ベンチマーク全期間で計算）。
    200週分の履歴が無い週は「分類不可」。参考表示用。
    """
    groups = {"above_200w_sma": [], "below_200w_sma": [], "unknown": []}
    for s in signals:
        w = weekly[s["_entry_idx"]]
        sma = bench_sma200.get(w["week_key"])
        if sma is None:
            groups["unknown"].append(s)
        elif w["bench_close"] >= sma:
            groups["above_200w_sma"].append(s)
        else:
            groups["below_200w_sma"].append(s)
    return {k: aggregate(v) for k, v in groups.items()}


def bench_sma200_map(bench_bars: list[dict]) -> dict:
    weekly = common.to_weekly(bench_bars)
    closes = [w["close"] for w in weekly]
    out = {}
    for i, w in enumerate(weekly):
        if i >= 199:
            out[w["week_key"]] = sum(closes[i - 199:i + 1]) / 200
    return out


def compare_evidence(calc_ind: dict, calc_non: dict, user: dict) -> dict:
    """提示エビデンスとの突合。差分と一致可否を返す。"""
    def diffs(calc, user_vals, keys):
        d = {}
        ok = True
        for key, uv in zip(keys, user_vals):
            cv = calc.get(key)
            if cv is None:
                d[key] = {"user": uv, "calc": None, "diff": None}
                ok = False
                continue
            diff = round(cv - uv, 1)
            d[key] = {"user": uv, "calc": cv, "diff": diff}
            if abs(diff) > TOLERANCE[key]:
                ok = False
        return d, ok

    ind_d, ind_ok = diffs(calc_ind, user["independent"],
                          ["count", "win_rate", "mean", "median", "worst_mae"])
    non_d, non_ok = diffs(calc_non, user["non_overlapping"],
                          ["count", "win_rate", "mean", "median"])
    return {"independent": ind_d, "non_overlapping": non_d,
            "reproduced": ind_ok and non_ok}


def walk_forward(weekly, rsi) -> dict:
    """ウォークフォワード検証（参考）。

    テスト期間ごとに、それ以前のデータで閾値候補 {30..35} のうち
    独立集計の平均リターンが最良のものを選び（決済2回以上が条件）、
    テスト期間のエントリーに適用する。固定閾値32の成績も併記する。
    標本が薄いため参考値であり、閾値の最適化を保証するものではない。
    """
    folds = [("2015-01-01", "2020-01-01"),
             ("2020-01-01", "2025-01-01"),
             ("2025-01-01", "9999-12-31")]
    thresholds = [30.0, 31.0, 32.0, 33.0, 34.0, 35.0]
    signals_by_th = {th: generate_signals(weekly, rsi, th)
                     for th in thresholds}
    out = []
    for start, end in folds:
        best_th, best_mean = None, None
        for th in thresholds:
            train = [s for s in signals_by_th[th]
                     if s["entry_date"] < start]
            agg = aggregate(train)
            if agg["count"] >= 2 and (best_mean is None
                                      or agg["mean"] > best_mean):
                best_th, best_mean = th, agg["mean"]
        fold = {"test_start": start, "test_end": end,
                "chosen_threshold": best_th,
                "train_mean_at_chosen": best_mean}
        if best_th is not None:
            test = [s for s in signals_by_th[best_th]
                    if start <= s["entry_date"] < end]
            fold["test_at_chosen"] = aggregate(test)
        test32 = [s for s in signals_by_th[32.0]
                  if start <= s["entry_date"] < end]
        fold["test_at_32"] = aggregate(test32)
        out.append(fold)
    return {"folds": out,
            "note": "閾値は学習期間の平均リターンで選択。標本が薄いため参考値。"}


def threshold_sensitivity(weekly, rsi) -> dict:
    """閾値感度（独立集計）: 30〜38 の各閾値での成績。"""
    out = {}
    for th in [30.0, 31.0, 32.0, 33.0, 34.0, 35.0, 38.0]:
        out[str(int(th))] = aggregate(generate_signals(weekly, rsi, th))
    return out


def strip_internal(signals: list[dict]) -> list[dict]:
    return [{k: v for k, v in s.items() if not k.startswith("_")}
            for s in signals]


def process_ticker(ticker: dict, etf_data: dict, bench_data: dict,
                   bench_sma: dict) -> dict:
    bars = etf_data["bars"]
    weekly = common.align_ratio(common.to_weekly(bars),
                                common.to_weekly(bench_data["bars"]),
                                "week_key")
    rsi = common.wilder_rsi([w["ratio"] for w in weekly],
                            common.RULES["rsi_period"])
    signals = generate_signals(weekly, rsi)
    ind = aggregate(signals)
    non_signals = simulate_non_overlapping(weekly, rsi)
    non = aggregate(non_signals)
    oos = aggregate([s for s in signals if s["entry_date"] >= "2020-01-01"])
    result = {
        "symbol": ticker["symbol"],
        "name": ticker["name"],
        "category": ticker["category"],
        "benchmark": ticker["benchmark"],
        "data_start": bars[0]["date"],
        "data_end": bars[-1]["date"],
        "daily_bars": len(bars),
        "weekly_start": weekly[0]["last_date"],
        "weekly_end": weekly[-1]["last_date"],
        "weekly_bars": len(weekly),
        "signals": strip_internal(signals),
        "open_signals": strip_internal([s for s in signals
                                        if not s["closed"]]),
        "non_overlapping_signals": strip_internal(non_signals),
        "independent": ind,
        "non_overlapping": non,
        "yearly": yearly_breakdown(signals),
        "regime": regime_breakdown(signals, weekly, bench_sma),
        "out_of_sample_2020": oos,
        "walk_forward": walk_forward(weekly, rsi),
        "threshold_sensitivity": threshold_sensitivity(weekly, rsi),
        "small_sample_note": (
            "決済回数が少なく標本が薄い。勝率は参考値。"
            if ind["count"] < 5 else None),
    }
    user = USER_EVIDENCE.get(ticker["symbol"])
    if user:
        result["user_evidence"] = user
        result["evidence_comparison"] = compare_evidence(ind, non, user)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=str(REPO_ROOT / "data"))
    args = parser.parse_args()
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc)
    period2 = int(now_utc.timestamp()) + 86400
    period1 = 631152000  # 1990-01-01（設定日以降の全期間を取得）

    bench_data, bench_sma = {}, {}
    for symbol, info in common.BENCHMARKS.items():
        bench_data[symbol] = common.fetch_daily(symbol, period1, period2,
                                                info["tz"])
        bench_sma[symbol] = bench_sma200_map(bench_data[symbol]["bars"])
        print(f"[ok] benchmark {symbol}: "
              f"{bench_data[symbol]['bars'][0]['date']}.."
              f"{bench_data[symbol]['bars'][-1]['date']}")
        time.sleep(0.3)

    tickers_out = {}
    for ticker in common.TICKERS:
        symbol = ticker["symbol"]
        try:
            etf_data = common.fetch_daily(symbol, period1, period2,
                                          ticker["tz"])
        except FetchError as e:
            print(f"[fail] {symbol}: {e}", file=sys.stderr)
            tickers_out[symbol] = {"symbol": symbol, "name": ticker["name"],
                                   "category": ticker["category"],
                                   "error": str(e)}
            continue
        result = process_ticker(ticker, etf_data,
                                bench_data[ticker["benchmark"]],
                                bench_sma[ticker["benchmark"]])
        tickers_out[symbol] = result
        ind, non = result["independent"], result["non_overlapping"]
        comp = result.get("evidence_comparison", {})
        print(f"{symbol:7s} {result['data_start']}..{result['data_end']} "
              f"独立 {ind['count']}回 勝率{ind['win_rate']}% "
              f"平均{ind['mean']}% 中央値{ind['median']}% "
              f"最悪MAE{ind['worst_mae']}% | "
              f"非重複 {non['count']}回 勝率{non['win_rate']}% "
              f"平均{non['mean']}% 中央値{non['median']}% | "
              f"提示値と{'一致' if comp.get('reproduced') else '不一致'}")
        time.sleep(0.3)

    excluded_out = {}
    for ticker in common.EXCLUDED_TICKERS:
        symbol = ticker["symbol"]
        try:
            etf_data = common.fetch_daily(symbol, period1, period2,
                                          ticker["tz"])
        except FetchError as e:
            print(f"[fail] {symbol}: {e}", file=sys.stderr)
            excluded_out[symbol] = {"symbol": symbol, "error": str(e)}
            continue
        result = process_ticker(ticker, etf_data,
                                bench_data[ticker["benchmark"]],
                                bench_sma[ticker["benchmark"]])
        user_ex = USER_EVIDENCE_EXCLUDED.get(symbol) or {}
        result["user_evidence"] = user_ex
        ind = result["independent"]
        # 対象外の提示値は「2009年〜の検証」として示された参考値。
        # 自前計算（設定日以降の全期間）との差分をそのまま記録する。
        result["evidence_diff"] = {
            k: (round(ind[{"win_rate": "win_rate", "mean": "mean",
                            "worst_dd": "worst_mae"}[k]] - v, 1)
                if ind[{"win_rate": "win_rate", "mean": "mean",
                        "worst_dd": "worst_mae"}[k]] is not None else None)
            for k, v in user_ex.items()
        }
        excluded_out[symbol] = result
        print(f"{symbol:7s}（対象外・参考） {result['data_start']}.."
              f"{result['data_end']} 独立 {ind['count']}回"
              f"（未決済{ind['open_count']}） "
              f"勝率{ind['win_rate']}% 平均{ind['mean']}% "
              f"最悪MAE{ind['worst_mae']}% | 提示値 {user_ex} "
              f"差分 {result['evidence_diff']}")
        time.sleep(0.3)

    reproduced_all = all(
        t.get("evidence_comparison", {}).get("reproduced", False)
        for t in tickers_out.values())
    oos_summary = {
        sym: t["out_of_sample_2020"]
        for sym, t in tickers_out.items() if "out_of_sample_2020" in t
    }

    output = {
        "generated_at": common.now_jst_iso(),
        "generated_at_utc": now_utc.isoformat(timespec="seconds"),
        "source": "Yahoo Finance chart API（日足・調整後終値 adjclose、全期間）",
        "method": {
            "entry": "週足比率RSI（Wilder 14週）が32を上から下へ割った週の終値"
                     "（RSIが50を超えるまで再武装しない）",
            "exit": "RSIが70以上に到達した後、最初に70を割った週の終値"
                    "（保有上限156週）。出口のダイバージェンス条件は"
                    "簡略化のため外している",
            "mae_mfe": "週足終値ベース（日中の含み損益は含まない）",
            "cost": "手数料・スリッページ往復合計0.2%前提で控除前／控除後を併記",
            "aggregations": "①重複シグナルを含む独立集計 ②非重複集計"
                            "（実際の資金投入を想定した逐次シミュレーション。"
                            "保有中は新規エントリーせず、決済後にRSIが50を"
                            "超えた週があって初めて再武装する）",
            "regime_definition": "エントリー週のベンチマーク週足終値が"
                                 "200週単純移動平均より上／下（参考）",
            "open_signals": "未決済シグナルは最新週終値で時価評価して"
                            "集計に含め、open_count で件数を明示する",
        },
        "reproduced": reproduced_all,
        "reproduction_note": (
            "ユーザー提示エビデンス表（対象・準対象11銘柄）と自前計算の突合結果。"
            "許容差: 回数一致、勝率±0.6pt、平均・中央値・最悪MAE±1.5pt。"
            + ("全銘柄で許容差内に一致した。"
               if reproduced_all else
               "一致しない銘柄があるため「検証済み」とは表示しない。"
               "差異の大きさは各銘柄の evidence_comparison を参照。")
            + "対象外4銘柄の提示値は「2009年〜の検証」の参考値であり、"
              "自前計算（設定日以降の全期間）との差分は excluded の"
              " evidence_diff に記録する。"),
        "tickers": tickers_out,
        "excluded": excluded_out,
        "out_of_sample_2020_summary": oos_summary,
    }
    # tickers はサイズが大きいため別ファイルに分ける（画面側で統合して読む）
    tickers = output.pop("tickers")
    out_path = data_dir / "verification.json"
    out_path.write_text(
        json.dumps(round_floats(output), ensure_ascii=False,
                   separators=(",", ":")),
        encoding="utf-8")
    tickers_path = data_dir / "verification_tickers.json"
    tickers_path.write_text(
        json.dumps({"tickers": round_floats(tickers)}, ensure_ascii=False,
                   separators=(",", ":")),
        encoding="utf-8")
    print(f"wrote {out_path} + {tickers_path} reproduced={reproduced_all}")
    return 0



def round_floats(obj):
    """JSON サイズ削減のため float を小数点6桁に丸める（表示精度には影響しない）。"""
    if isinstance(obj, float):
        return round(obj, 6)
    if isinstance(obj, dict):
        return {k: round_floats(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [round_floats(v) for v in obj]
    return obj

if __name__ == "__main__":
    raise SystemExit(main())
