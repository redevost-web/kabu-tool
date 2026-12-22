"""その日の合計（評価額・取得金額・年間配当）を1行だけ、history.enc.json に書き足す。

fetch.py が作った data.enc.js から計算する。トップページの「資産の推移」のグラフに使う。
- 日付は、株価の日付（休みの日に動いても、行は増えない）。
- 同じ日に何度も動いたら、その日の行を書き直す。ただし、終値で記録した行は、翌日以降には書き直さない
  （翌朝に銘柄を編集したとき、前の日の記録が変わらないようにするため）。
- 前回のファイルを今の合言葉で開けないときは、何も書かずに止まる（過去の記録は作り直せないため）。
- 画面に出す文は公開のログに残るので、金額や銘柄は書かない。

行の並び：[日付, 評価額, 取得金額, 年間配当(税引前), 年間配当(税引後), 銘柄数, 終値なら1]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "history.enc.json"
TAX = 0.20315                 # index.html の TAX と同じ値
CLOSE = dt.time(16, 0)        # 東証の終了は15:30。取得元の遅れを見て、16:00以降なら終値とみなす
JST = dt.timezone(dt.timedelta(hours=9))


def totals(stocks: list[dict]) -> list:
    """index.html の合計と同じ計算をする。"""
    value = cost = gross = net = 0.0
    for s in stocks:
        shares, nisa = s["shares"], min(s.get("nisaShares") or 0, s["shares"])
        per = sum(e.get("perShare") or 0 for e in (s.get("dividends") or {}).get("schedule") or [])
        value += s["price"] * shares
        cost += s["cost"] * shares
        gross += per * shares
        net += per * (nisa + (shares - nisa) * (1 - TAX))
    return [round(value), round(cost), round(gross), round(net), len(stocks)]


def add(rows: list[list], stocks: list[dict], now: dt.datetime) -> tuple[list[list], str]:
    """書き足した後の行と、結果の説明を返す。"""
    if not stocks:
        return rows, "保有銘柄が無いので、記録しません"
    missing = sum(1 for s in stocks if s.get("price") is None or not s.get("priceDate"))
    if missing:
        return rows, f"株価の無い銘柄が {missing} 件あるので、記録しません（合計が小さく出てしまうため）"
    day = max(s["priceDate"] for s in stocks)
    final = int(now >= dt.datetime.combine(dt.date.fromisoformat(day), CLOSE, JST))
    old = next((r for r in rows if r[0] == day), None)
    if old and old[6] and now.date().isoformat() > day:
        return rows, "この日の終値は記録済みなので、そのままにします"
    new = [day, *totals(stocks), final]
    if old == new:
        return rows, "前回と同じなので、そのままにします"
    return sorted([r for r in rows if r[0] != day] + [new]), "書き直しました" if old else "1日分を書き足しました"


def main() -> int:
    from fetch import OUT_ENC, PREFIX_ENC, decrypt, encrypt, read_js  # 暗号化の手順は fetch.py と同じものを使う

    passphrase = os.environ.get("DATA_PASSPHRASE")
    if not passphrase:
        print("資産の推移：DATA_PASSPHRASE が無いので、飛ばします")
        return 0
    rows = []
    if OUT.exists():
        try:
            rows = decrypt(json.loads(OUT.read_text(encoding="utf-8")), passphrase)["rows"]
        except Exception as e:  # 上書きすると過去の記録が消えるので、書かずに止める
            print(f"資産の推移：これまでの記録を開けないので、何も書きません（{type(e).__name__}）", file=sys.stderr)
            return 1
    stocks = decrypt(read_js(OUT_ENC, PREFIX_ENC), passphrase)["stocks"]
    new, note = add(rows, stocks, dt.datetime.now(JST))
    if new is not rows:
        OUT.write_text(json.dumps(encrypt({"rows": new}, passphrase)), encoding="utf-8")
    print(f"資産の推移：{note}（全部で {len(new)} 日分）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
