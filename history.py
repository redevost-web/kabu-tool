"""毎日の合計・受け取る配当・予想配当の変化を、history.enc.json に書き足す。

fetch.py が作った data.enc.js と、保有銘柄（holdings.enc.json）の売買の記録から計算する。
- rows（資産の推移）：日付は株価の日付（休みの日に動いても、行は増えない）。
  同じ日に何度も動いたら、その日の行を書き直す。ただし、終値で記録した行は、翌日以降には書き直さない
  （翌朝に銘柄を編集したとき、前の日の記録が変わらないようにするため）。
  並び：[日付, 評価額, 取得金額, 年間配当(税引前), 年間配当(税引後), 銘柄数, 終値なら1]
- divs（受け取る配当）：権利落ち日が来たら、その前の日に持っていた株数で1件書き足す。
- news（予想配当の変化）：J-Quants の予想が前回と変わったら1件書き足す。
- 前回のファイルを今の合言葉で開けないときは、何も書かずに止まる（過去の記録は作り直せないため）。
- 画面に出す文は公開のログに残るので、金額や銘柄は書かない。
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "history.enc.json"
START = "2026-12-23"          # 記録を始める日。これより前の日付は残さない
TAX = 0.20315                 # index.html の TAX と同じ値
CLOSE = dt.time(16, 0)        # 東証の終了は15:30。取得元の遅れを見て、16:00以降なら終値とみなす
NEWS_DAYS = 120               # 予想配当の変化を残す日数
SOLD_DAYS = 120               # 売り切った銘柄の配当を調べる日数（権利落ち日の後に売ると、配当は後から分かるため）
JST = dt.timezone(dt.timedelta(hours=9))


# ---- 資産の推移 ----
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
    rows = [r for r in rows if r[0] >= START]
    if not stocks:
        return rows, "保有銘柄が無いので、記録しません"
    missing = sum(1 for s in stocks if s.get("price") is None or not s.get("priceDate"))
    if missing:
        return rows, f"株価の無い銘柄が {missing} 件あるので、記録しません（合計が小さく出てしまうため）"
    day = max(s["priceDate"] for s in stocks)
    if day < START:
        return rows, "記録を始める日より前の株価なので、記録しません"
    final = int(now >= dt.datetime.combine(dt.date.fromisoformat(day), CLOSE, JST))
    old = next((r for r in rows if r[0] == day), None)
    if old and old[6] and now.date().isoformat() > day:
        return rows, "この日の終値は記録済みなので、そのままにします"
    new = [day, *totals(stocks), final]
    if old == new:
        return rows, "前回と同じなので、そのままにします"
    return sorted([r for r in rows if r[0] != day] + [new]), "書き直しました" if old else "1日分を書き足しました"


# ---- 受け取る配当 ----
def held(stock: dict, trades: list[dict], ex: str) -> tuple[float, float]:
    """権利落ち日の前の日に持っていた株数と、そのうちの NISA の株数。今の株数から、その日以後の売買を戻して求める。"""
    shares, nisa = stock["shares"], min(stock.get("nisaShares") or 0, stock["shares"])
    later = [t for t in trades if t.get("code") == stock["code"] and t.get("date", "") >= ex and t.get("t") in ("buy", "sell", "split")]
    for t in reversed(later):  # 記録した順の逆に戻す
        if t["t"] == "split":
            shares, nisa = shares / t["ratio"], nisa / t["ratio"]
            continue
        n = t["shares"] if t["t"] == "sell" else -t["shares"]
        shares += n
        if t.get("acc") == "nisa":
            nisa += n
    shares = max(0, round(shares))
    return shares, min(shares, max(0, round(nisa)))


def days_between(a: str, b: str) -> int:
    return abs((dt.date.fromisoformat(a) - dt.date.fromisoformat(b)).days)


def sold_out(stocks: list[dict], trades: list[dict], today: str) -> dict[str, str]:
    """最近売り切って、今は持っていない銘柄。{コード: 名前}"""
    have = {s["code"] for s in stocks}
    return {t["code"]: t.get("name") or t["code"] for t in trades
            if t.get("t") == "sell" and t["code"] not in have and days_between(t["date"], today) <= SOLD_DAYS}


def fetch_dividends(code: str) -> list[dict]:
    """売り切った銘柄の配当だけを取る。取れなければ空（次の実行でまた取りに行く）。"""
    import logging

    import yfinance as yf
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # 公開のログに銘柄コードを出さない
    try:
        return [{"date": d.date().isoformat(), "amount": round(float(a), 4)} for d, a in yf.Ticker(f"{code}.T").dividends.items()]
    except Exception as e:  # noqa: BLE001
        print(f"売り切った銘柄の配当を取れませんでした（{type(e).__name__}）")
        return []


def add_dividends(book: dict, stocks: list[dict], trades: list[dict], today: str, get=fetch_dividends) -> int:
    seen, divs = book.setdefault("seen", {}), book.setdefault("divs", [])
    sold = sold_out(stocks, trades, today)
    codes = {s["code"] for s in stocks} | set(sold)
    for c in [c for c in seen if c not in codes]:
        del seen[c]
    stocks = stocks + [{"code": c, "name": name, "shares": 0, "nisaShares": 0, "dividends": {"events": get(c)}} for c, name in sold.items()]
    n = 0
    for s in stocks:
        code, dv = s["code"], s.get("dividends") or {}
        first = seen.setdefault(code, today)  # この銘柄を最初に見た日。それより前の配当は、持っていたか分からないので数えない
        bought = [t["date"] for t in trades if t.get("code") == code and t.get("t") == "buy"]
        for e in dv.get("events") or []:
            ex = e["date"]
            # 取得元が権利落ち日を数日直すことがあるので、7日以内の同じ銘柄の配当は同じものとみなす
            if not START <= ex <= today or any(d["code"] == code and days_between(d["ex"], ex) <= 7 for d in divs) or not (ex > first or any(b < ex for b in bought)):
                continue
            shares, nisa = held(s, trades, ex)
            if not shares:
                continue
            m = int(ex[5:7])
            pay = next((x for x in dv.get("schedule") or [] if x["recordMonth"] == m), {"payMonth": (m + 2) % 12 + 1})
            divs.append({"ex": ex, "code": code, "name": s["name"], "per": e["amount"], "sh": shares, "ni": nisa,
                         "pm": pay["payMonth"], "pd": pay.get("payDay")})
            n += 1
    return n


# ---- 予想配当の変化 ----
def add_news(book: dict, stocks: list[dict], today: str) -> int:
    snap, news = book.setdefault("snap", {}), book.setdefault("news", [])
    limit = (dt.date.fromisoformat(today) - dt.timedelta(days=NEWS_DAYS)).isoformat()
    news[:] = [x for x in news if x["d"] >= limit]
    n = 0
    for s in stocks:
        fc = ((s.get("dividends") or {}).get("jquants") or {}).get("thisFY")
        if not fc or fc.get("amount") is None:
            continue
        old, cur = snap.get(s["code"]), {"fy": fc["fyEnd"], "amt": fc["amount"]}
        if old and old["amt"] != cur["amt"]:
            news.append({"d": today, "code": s["code"], "name": s["name"], "from": old["amt"], "to": cur["amt"],
                         "fy": cur["fy"], "newFy": old["fy"] != cur["fy"], "disc": fc.get("discDate")})
            n += 1
        snap[s["code"]] = cur
    return n


def main() -> int:
    from fetch import HOLDINGS_ENC, OUT_ENC, PREFIX_ENC, decrypt, encrypt, read_js  # 暗号化の手順は fetch.py と同じものを使う

    passphrase = os.environ.get("DATA_PASSPHRASE")
    if not passphrase:
        print("毎日の記録：DATA_PASSPHRASE が無いので、飛ばします")
        return 0
    book = {}
    if OUT.exists():
        try:
            book = decrypt(json.loads(OUT.read_text(encoding="utf-8")), passphrase)
        except Exception as e:  # 上書きすると過去の記録が消えるので、書かずに止める
            print(f"毎日の記録：これまでの記録を開けないので、何も書きません（{type(e).__name__}）", file=sys.stderr)
            return 1
    before = copy.deepcopy(book)
    stocks = decrypt(read_js(OUT_ENC, PREFIX_ENC), passphrase)["stocks"]
    trades = []
    if HOLDINGS_ENC.exists():
        saved = decrypt(json.loads(HOLDINGS_ENC.read_text(encoding="utf-8")), passphrase)
        trades = saved.get("trades") or []
        # 控え。古い画面から保存されて売買の記録が消えたときに、画面の「控えから戻す」で使う
        for k in ("trades", "goal", "divfix"):
            if k in saved:
                book.setdefault("bk", {})[k] = saved[k]
    now = dt.datetime.now(JST)
    today = now.date().isoformat()
    book["rows"], note = add(book.get("rows") or [], stocks, now)
    n_div = add_dividends(book, stocks, trades, today)
    n_news = add_news(book, stocks, today)
    if book != before:
        OUT.write_text(json.dumps(encrypt(book, passphrase)), encoding="utf-8")
    print(f"資産の推移：{note}（全部で {len(book['rows'])} 日分）")
    print(f"受け取る配当：{n_div} 件、予想配当の変化：{n_news} 件を書き足しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
