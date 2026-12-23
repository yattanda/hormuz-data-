"""
score_scenarios.py
シナリオ確率の当たり具合を、多クラスの Brier スコアで採点する（docs/data-sources-redesign.md §5-4）。

  予測の記録  : data/scenario-log.jsonl（fetch_manual.py が推計のたびに1行足す）
  当たりの記録: data/scenario-outcomes.json（判定日が来たら運営者が手で足す）

Brier スコアは 4つのシナリオについて (確率 − 当たりなら1・外れなら0)² を足したもの。
0 が満点、2 が最悪。次の3つと比べる。
  - 一様        : 各25%（いつも 0.75）
  - 前の日のまま: 1つ前の記録の確率を、その日の予想としたもの
                  （毎日の見直しが当たり具合を良くしているか）
  - 現状のまま  : 予測した日 F の当たり（F に判定したら当たるシナリオ）に 100% を置いたもの
                  （「90日後も今と同じ」より当たっているか）。F の当たりが記録されている日だけ

当たりの記録は「その日に判定したら当たるシナリオ」を日ごとに持つ1つの表で、判定日の当たりと
予測した日の現状の両方に使う。D の「判定日までに」は「その日までの90日（horizon_days）に」と読む。

同じ判定日の記録が複数あるとき（手動で再実行した日など）は、最後の1行を使う。

推計の入力の情報元の版（feeds_version：v1 → v2 は 2026-12-06・v3 は 12-15 から）ごとにも分けて出す。
版を変えた効果と予測の当たり外れを混ぜないため。版の記録が無い行（2026-11-29 以前）は v1 に数える
（その頃の入力は v1 の情報元。10-26 に検索を足した前の 10-25 の1行を含む）。
推計したモデル（model）ごとにも分けて出す。同じ入力でも 5.5 と 5.6 で B が約28ポイント違ったため（2026-12-23）。
モデルの記録が無い行（2026-11-15 以前）は「記録なし」に数える。
「前の日のまま」は版・モデルをまたいでも、実際に1つ前の日に出した確率と比べる。
ファイルは書かない。採点が貯まるまでは、確率の精度を表示で主張しない。

  python scripts/score_scenarios.py [--log PATH] [--outcomes PATH]
"""

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

SCENARIO_KEYS = ("A_diplomacy_pct", "B_partial_blockade_pct", "C_full_blockade_pct", "D_escalation_pct")
UNIFORM = {k: 100 / len(SCENARIO_KEYS) for k in SCENARIO_KEYS}
UNLABELED_VERSION = "v1"  # feeds_version を記録する前（2026-11-29 以前）の行
UNLABELED_MODEL = "記録なし"  # 実際のモデル ID を記録する前（2026-11-15 以前）の行


def load_log(path):
    """予測の記録を読み、判定日ごとに最後の1行を残して日付順に返す。壊れた行は飛ばす。"""
    by_date = {}
    try:
        f = open(path, encoding="utf-8")
    except FileNotFoundError:
        return []
    with f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                judgment = date.fromisoformat(row["judgment_date"])
                probs = {k: float(row["scenario"][k]) for k in SCENARIO_KEYS}
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
                print(f"[Score] WARN: {path} の {n} 行目を読めないため飛ばしました（{e}）", file=sys.stderr)
                continue
            horizon = int(row.get("horizon_days") or 90)
            by_date[judgment] = {"judgment_date": judgment, "forecast_date": judgment - timedelta(days=horizon),
                                 "at": row.get("at"), "scenario": probs,
                                 "feeds_version": row.get("feeds_version") or UNLABELED_VERSION,
                                 "model_id": row.get("model") or UNLABELED_MODEL}
    return [by_date[d] for d in sorted(by_date)]


def today_jst():
    return datetime.now(timezone(timedelta(hours=9))).date()


def load_outcomes(path, today=None):
    """当たりの記録を {日付: シナリオのキー} にする。

    いちばん新しい期間（from が最も遅いもの）は to を省ける。省いたら「今日まで続く」とみなす。
    それ以外の期間で to を省いたとき・期間が重なっていたときは止める。
    """
    today = today or today_jst()
    with open(path, encoding="utf-8") as f:
        records = json.load(f).get("outcomes") or []
    latest_from = max((r["from"] for r in records), default=None)
    result = {}
    for r in records:
        start = date.fromisoformat(r["from"])
        if r.get("to"):
            end = date.fromisoformat(r["to"])
        elif r["from"] == latest_from:
            end = max(today, start)
        else:
            raise SystemExit(f"[Score] ERROR: いちばん新しい期間のほかは to を省けません: {r}")
        if r["scenario"] not in SCENARIO_KEYS or end < start:
            raise SystemExit(f"[Score] ERROR: 当たりの記録が不正です: {r}")
        d = start
        while d <= end:
            if d in result:
                raise SystemExit(f"[Score] ERROR: {d} の当たりが2件あります（期間が重なっています）")
            result[d] = r["scenario"]
            d += timedelta(days=1)
    return result


def brier(probs, outcome):
    """多クラスの Brier スコア。probs は百分率（合計100）。"""
    total = sum(probs.values())
    return sum((probs[k] / total - (1.0 if k == outcome else 0.0)) ** 2 for k in SCENARIO_KEYS)


def score(log, outcomes):
    """判定日に当たりが記録されている予測を採点する。

    一様・前の日のままと同じ日の集まりで比べるため、1つ前の記録が無い最初の1行は採点に入れない。
    現状のまま（status_quo）は、予測した日の当たりが記録されている行だけ値を持つ（無ければ None）。
    """
    rows = []
    for prev, cur in zip(log, log[1:]):
        outcome = outcomes.get(cur["judgment_date"])
        if outcome is None:
            continue
        status = outcomes.get(cur["forecast_date"])
        rows.append({
            "judgment_date": cur["judgment_date"].isoformat(),
            "feeds_version": cur["feeds_version"],
            "model_id": cur["model_id"],
            "outcome": outcome,
            "model": brier(cur["scenario"], outcome),
            "uniform": brier(UNIFORM, outcome),
            "persistence": brier(prev["scenario"], outcome),
            "status_quo": brier({k: 100 if k == status else 0 for k in SCENARIO_KEYS}, outcome) if status else None,
        })
    return rows


def skill(model, other):
    """1 − 予測の Brier ÷ 比べる相手の Brier。正なら相手より良い。相手が満点なら出せない。"""
    return 1 - model / other if other else None


def summarize(rows):
    n = len(rows)
    if not n:
        return None
    mean = {k: sum(r[k] for r in rows) / n for k in ("model", "uniform", "persistence")}
    sq = [r for r in rows if r["status_quo"] is not None]
    sq_mean = ({"model": sum(r["model"] for r in sq) / len(sq), "status_quo": sum(r["status_quo"] for r in sq) / len(sq)}
               if sq else None)
    return {
        "n": n,
        "mean": mean,
        "skill_vs_uniform": skill(mean["model"], mean["uniform"]),
        "skill_vs_persistence": skill(mean["model"], mean["persistence"]),
        # 現状のままは、予測した日の当たりがある日だけで比べる（Claude の推計も同じ日だけで平均し直す）
        "status_quo_n": len(sq),
        "status_quo_mean": sq_mean,
        "skill_vs_status_quo": skill(sq_mean["model"], sq_mean["status_quo"]) if sq_mean else None,
    }


def summarize_by(rows, key):
    """key（feeds_version・model_id）の値ごとの summarize。初めて出た判定日の順に並べる。"""
    values = list(dict.fromkeys(r[key] for r in rows))
    return [(v, summarize([r for r in rows if r[key] == v])) for v in values]


def counts_by(log, key):
    """予測の記録の、key の値ごとの日数と判定日の範囲。初めて出た判定日の順。"""
    out = {}
    for row in log:
        v = out.setdefault(row[key], {"n": 0, "first": row["judgment_date"], "last": row["judgment_date"]})
        v["n"] += 1
        v["last"] = row["judgment_date"]
    return list(out.items())


def fmt_skill(v):
    return f"{v:+.3f}" if v is not None else "—"


def report(log, outcomes, rows, summary):
    lines = ["## シナリオ確率の採点（多クラスの Brier スコア・0 が満点・2 が最悪）", ""]
    lines.append(f"- 予測の記録: {len(log)} 日分（判定日 "
                 + (f"{log[0]['judgment_date']}〜{log[-1]['judgment_date']}" if log else "なし") + "）")
    for name, key in (("情報元の版ごと", "feeds_version"), ("モデルごと", "model_id")):
        lines.append(f"- {name}: " + ("・".join(f"{v} {c['n']} 日（判定日 {c['first']}〜{c['last']}）"
                                                for v, c in counts_by(log, key)) or "なし"))
    lines.append(f"- 当たりの記録: {len(outcomes)} 日分")
    if summary is None:
        lines.append("- 採点できる日がまだありません（最初の判定日は 2027-01-23）")
        return "\n".join(lines)
    m = summary["mean"]
    lines += [
        f"- 採点した日: {summary['n']} 日",
        "",
        "| 予想 | 平均 Brier | 予測の技能（1 − 予測 ÷ 相手） |",
        "|---|---|---|",
        f"| Claude の推計 | {m['model']:.3f} | — |",
        f"| 一様（各25%） | {m['uniform']:.3f} | {fmt_skill(summary['skill_vs_uniform'])} |",
        f"| 前の日のまま | {m['persistence']:.3f} | {fmt_skill(summary['skill_vs_persistence'])} |",
    ]
    sq = summary["status_quo_mean"]
    if sq:
        lines.append(f"| 現状のまま（予測した日の当たりに100%・{summary['status_quo_n']} 日） | {sq['status_quo']:.3f}"
                     f"（同じ日の Claude {sq['model']:.3f}） | {fmt_skill(summary['skill_vs_status_quo'])} |")
    else:
        lines.append("| 現状のまま（予測した日の当たりに100%） | 予測した日の当たりが未記録 | — |")
    for title, column, key in (
        ("情報元の版ごと（版の記録の無い 2026-11-29 以前は v1）", "版", "feeds_version"),
        ("モデルごと（モデルの記録の無い 2026-11-15 以前は「記録なし」）", "モデル", "model_id"),
    ):
        lines += [
            "",
            f"### {title}",
            "",
            f"| {column} | 採点した日 | Claude の推計 | 一様の技能 | 前の日のままの技能 | 現状のままの技能（日数） |",
            "|---|---|---|---|---|---|",
        ]
        for v, s in summarize_by(rows, key):
            lines.append(f"| {v} | {s['n']} | {s['mean']['model']:.3f} | {fmt_skill(s['skill_vs_uniform'])} | "
                         f"{fmt_skill(s['skill_vs_persistence'])} | {fmt_skill(s['skill_vs_status_quo'])}"
                         f"（{s['status_quo_n']}） |")
    lines += [
        "",
        "版ごと・モデルごとの比べは、判定日の時期（＝その間の情勢）も違う。差がそのまま情報元やモデルの良し悪しとは限らない。",
        "技能が正なら、その相手より当たっている。日々の予測は判定日が1日ずつずれるだけで中身が近く、"
        "互いに独立ではない。日数が少ないうちは差を読み過ぎない。",
    ]
    return "\n".join(lines)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--log", default="data/scenario-log.jsonl")
    p.add_argument("--outcomes", default="data/scenario-outcomes.json")
    p.add_argument("--today", type=date.fromisoformat, default=None,
                   help="to を省いた期間の終わり（既定は今日 JST）。試験用")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    log = load_log(args.log)
    outcomes = load_outcomes(args.outcomes, args.today)
    rows = score(log, outcomes)
    text = report(log, outcomes, rows, summarize(rows))
    print(text)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text + "\n\n")


if __name__ == "__main__":
    main()
