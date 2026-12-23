"""保有株管理（試作）: 株価・配当・業績を取得して data.js に書き出す。

使い方（WSL）:
    ~/venvs/kabu/bin/python fetch.py

入力 : 次の順に、最初に見つかったものを使う
       1. holdings.enc.json（保有銘柄を合言葉で暗号化したファイル。ページの「銘柄の編集」が保存する）
       2. 環境変数 HOLDINGS_CSV（GitHub の Secrets から渡す。以前の方式）
       3. holdings.csv（同じフォルダ）
出力 : data.js（暗号化なし。手元で使う）
       環境変数 DATA_PASSPHRASE があれば、代わりに data.enc.js（暗号化あり。公開ページ用）

取得元は Yahoo Finance（yfinance）。取得に失敗した銘柄は、前回の値を残す。
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import secrets
import sys
import time
from pathlib import Path

import yfinance as yf

HERE = Path(__file__).resolve().parent
HOLDINGS = HERE / "holdings.csv"
HOLDINGS_ENC = HERE / "holdings.enc.json"  # 中身は encrypt({"csv": holdings.csv と同じ形の文字列})
OUT = HERE / "data.js"
OUT_ENC = HERE / "data.enc.js"
PREFIX = "window.STOCK_DATA = "
PREFIX_ENC = "window.STOCK_DATA_ENC = "
PBKDF2_ITER = 310_000  # 合言葉から鍵を作る計算の回数（多いほど総当たりに強い）
JST = dt.timezone(dt.timedelta(hours=9))


def num(v):
    """NaN や None を None にそろえ、数値は float にする。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def holdings_text(passphrase: str | None) -> tuple[str, str]:
    """保有銘柄の CSV の文字列と、その出どころを返す。"""
    if HOLDINGS_ENC.exists():
        if not passphrase:
            raise SystemExit("エラー: holdings.enc.json を読むには、環境変数 DATA_PASSPHRASE（合言葉）が必要です。")
        return decrypt(json.loads(HOLDINGS_ENC.read_text(encoding="utf-8")), passphrase)["csv"], HOLDINGS_ENC.name
    env = os.environ.get("HOLDINGS_CSV")
    if env:
        return env, "Secrets の HOLDINGS_CSV"
    return HOLDINGS.read_text(encoding="utf-8-sig"), HOLDINGS.name


def read_holdings(text: str):
    rows = []
    with io.StringIO(text.lstrip("\ufeff")) as f:
        for r in csv.DictReader(f):
            code = (r.get("コード") or "").strip()
            if not code:
                continue
            rows.append({
                "code": code,
                "name": (r.get("銘柄名") or "").strip() or code,
                "sector": (r.get("セクター") or "").strip() or "未分類",
                "shares": num(r.get("株数")) or 0,
                "nisaShares": num(r.get("NISA株数")) or 0,
                "cost": num(r.get("取得単価")) or 0,
                "yutai": {"has": (r.get("優待") or "").strip(), "name": (r.get("優待内容") or "").strip()},
                "payOverride": parse_pay_override(r.get("支払日上書き") or ""),
                "ir": (r.get("IRリンク") or "").strip(),
            })
    return rows


def parse_pay_override(text: str) -> dict[int, tuple[int, int | None]]:
    """'3:6/24;9:12/1' → {3: (6, 24), 9: (12, 1)}。日を省いた '3:6' も可。"""
    out = {}
    for part in text.replace("；", ";").split(";"):
        part = part.strip()
        if ":" not in part:
            continue
        rec, pay = part.split(":", 1)
        m, _, d = pay.partition("/")
        try:
            out[int(rec)] = (int(m), int(d) if d else None)
        except ValueError:
            pass
    return out


def encrypt(data: dict, passphrase: str) -> dict:
    """AES-GCM で暗号化する。ブラウザの Web Crypto で同じ手順で復号できる形にする。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, PBKDF2_ITER, dklen=32)
    ct = AESGCM(key).encrypt(iv, json.dumps(data, ensure_ascii=False).encode("utf-8"), None)
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return {"v": 1, "iter": PBKDF2_ITER, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}


def decrypt(enc: dict, passphrase: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    d = lambda s: base64.b64decode(s)  # noqa: E731
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), d(enc["salt"]), enc["iter"], dklen=32)
    return json.loads(AESGCM(key).decrypt(d(enc["iv"]), d(enc["ct"]), None))


def read_js(path: Path, prefix: str):
    text = path.read_text(encoding="utf-8").strip()
    if text.startswith(prefix):
        text = text[len(prefix):].rstrip(";")
    return json.loads(text)


def load_previous(passphrase: str | None):
    """前回の出力を読む（暗号化版は合言葉で戻す）。読めなければ空。"""
    try:
        if passphrase and OUT_ENC.exists():
            data = decrypt(read_js(OUT_ENC, PREFIX_ENC), passphrase)
        elif OUT.exists():
            data = read_js(OUT, PREFIX)
        else:
            return {}
        return {s["code"]: s for s in data.get("stocks", [])}
    except Exception:
        return {}


def fy_label(date: dt.date, fye_month: int) -> int:
    """日付が属する決算年度（決算期末の年）を返す。例: 3月決算で 2025-09 → 2026。"""
    return date.year if date.month <= fye_month else date.year + 1


def fetch_one(h: dict, today: dt.date) -> dict:
    code = h["code"]
    tk = yf.Ticker(f"{code}.T")
    s = {
        "code": code, "ticker": f"{code}.T", "name": h["name"], "sector": h["sector"],
        "shares": h["shares"], "nisaShares": min(h["nisaShares"], h["shares"]),
        "cost": h["cost"], "yutai": h["yutai"],
        "links": {
            "yahoo": f"https://finance.yahoo.co.jp/quote/{code}.T",
            "yutai": f"https://finance.yahoo.co.jp/quote/{code}.T/incentive",
            **({"ir": h["ir"]} if h["ir"] else {}),
        },
        "errors": [],
    }

    # --- 株価（現在値・前日比・前月比） ---
    try:
        table = tk.history(period="3mo", interval="1d", auto_adjust=False)
        if "Stock Splits" in table:  # 株式分割（1株が何株になったか）。画面の「お知らせ」に使う
            s["splits"] = [{"date": d.date().isoformat(), "ratio": float(v)} for d, v in table["Stock Splits"].items() if v and v > 0]
        hist = table["Close"].dropna()
        s["price"] = num(hist.iloc[-1])
        s["priceDate"] = hist.index[-1].date().isoformat()
        s["prevClose"] = num(hist.iloc[-2]) if len(hist) > 1 else None
        last = hist.index[-1].date()
        month_ago = last - dt.timedelta(days=30)
        before = hist[[d.date() <= month_ago for d in hist.index]]
        s["monthAgoClose"] = num(before.iloc[-1]) if len(before) else None
    except Exception as e:  # noqa: BLE001
        s["errors"].append(f"株価: {e}")

    # --- 基本情報（決算月・予想配当） ---
    info = {}
    try:
        info = tk.info or {}
    except Exception as e:  # noqa: BLE001
        s["errors"].append(f"基本情報: {e}")
    fye_month = None
    if info.get("lastFiscalYearEnd"):
        fye_month = dt.datetime.fromtimestamp(info["lastFiscalYearEnd"], dt.timezone.utc).month
    s["fiscalYearEndMonth"] = fye_month
    # 株価指標（PER は実績の利益で計算した値。予想PERは値が不安定な銘柄があるため使わない）
    s["per"] = num(info.get("trailingPE"))
    s["pbr"] = num(info.get("priceToBook"))
    if info.get("exDividendDate"):
        s["nextExDate"] = dt.datetime.fromtimestamp(info["exDividendDate"], dt.timezone.utc).date().isoformat()
    s["high52"] = num(info.get("fiftyTwoWeekHigh"))
    s["low52"] = num(info.get("fiftyTwoWeekLow"))
    # 決算発表の予定日（Yahoo の予想のことが多い）
    days = [dt.datetime.fromtimestamp(info[k], JST).date() for k in ("earningsTimestampStart", "earningsTimestamp") if info.get(k)]
    ahead = [d for d in days if d >= today]
    if ahead:
        s["nextEarnings"] = min(ahead).isoformat()
        s["earningsEstimated"] = bool(info.get("isEarningsDateEstimate", True))
    fye = fye_month or 3  # 分からないときは3月決算とみなす

    # --- 配当 ---
    dv = {"forecastAnnual": num(info.get("dividendRate")), "forecastSource": "Yahoo Finance dividendRate"}
    try:
        ser = tk.dividends
        events = [{"date": d.date().isoformat(), "amount": round(float(a), 4)} for d, a in ser.items()]
        dv["events"] = events

        # 決算年度ごとの合計（過去10年＋今期）
        by_fy: dict[int, float] = {}
        for e in events:
            d = dt.date.fromisoformat(e["date"])
            by_fy[fy_label(d, fye)] = by_fy.get(fy_label(d, fye), 0) + e["amount"]
        cur_fy = fy_label(today, fye)
        dv["history"] = [
            {"fy": fy, "amount": round(v, 2), "partial": fy >= cur_fy}
            for fy, v in sorted(by_fy.items())
        ][-11:]

        # 権利確定月と支払月（過去2年の権利落ち日の月から）
        recent = [e for e in events if dt.date.fromisoformat(e["date"]) >= today - dt.timedelta(days=730)]
        latest_by_month: dict[int, dict] = {}
        for e in recent:
            m = dt.date.fromisoformat(e["date"]).month
            latest_by_month[m] = e  # 日付順なので最後が最新
        schedule = []
        for m in sorted(latest_by_month):
            ov = h["payOverride"].get(m)
            pay_m, pay_d = ov if ov else (((m + 3 - 1) % 12) + 1, None)
            schedule.append({
                "recordMonth": m, "payMonth": pay_m, "payDay": pay_d,
                "payEstimated": ov is None, "perShare": latest_by_month[m]["amount"],
            })
        dv["schedule"] = schedule
        if dv["forecastAnnual"] is None and schedule:
            dv["forecastAnnual"] = round(sum(x["perShare"] for x in schedule), 2)
            dv["forecastSource"] = "直近実績の合計（予想が取れないため）"
    except Exception as e:  # noqa: BLE001
        s["errors"].append(f"配当: {e}")
    s["dividends"] = dv

    # --- 業績（売上高・営業利益・純利益） ---
    try:
        inc = tk.income_stmt
        pick = lambda names: next((n for n in names if n in inc.index), None)  # noqa: E731
        r_rev = pick(["Total Revenue", "Operating Revenue"])
        r_op = pick(["Operating Income", "Total Operating Income As Reported"])
        r_ni = pick(["Net Income", "Net Income Common Stockholders"])
        fin = []
        for col in sorted(inc.columns):
            d = col.date()
            fin.append({
                "fy": f"{d.year}年{d.month}月期",
                "revenue": num(inc.at[r_rev, col]) if r_rev else None,
                "operatingIncome": num(inc.at[r_op, col]) if r_op else None,
                "netIncome": num(inc.at[r_ni, col]) if r_ni else None,
            })
        s["financials"] = [f for f in fin if any(f[k] is not None for k in ("revenue", "operatingIncome", "netIncome"))]
        s["financialsSource"] = "Yahoo Finance（年次・最大4〜5年）"
    except Exception as e:  # noqa: BLE001
        s["errors"].append(f"業績: {e}")
    return s


def merge_previous(s: dict, prev: dict | None) -> dict:
    """今回取れなかった項目を、前回の値で埋める。"""
    if not prev:
        return s
    for k in ("price", "priceDate", "prevClose", "monthAgoClose", "fiscalYearEndMonth", "per", "pbr", "nextExDate",
              "high52", "low52", "nextEarnings", "earningsEstimated", "financials", "financialsSource"):
        if s.get(k) in (None, []) and prev.get(k) not in (None, []):
            s[k] = prev[k]
    if not s.get("dividends", {}).get("events") and prev.get("dividends"):
        s["dividends"] = prev["dividends"]
    return s


def add_edinet_and_jquants(stocks: list[dict], today: dt.date):
    """段階2（EDINET の業績10年）と段階3（J-Quants の予想配当）。キーが無ければ何もしない。"""
    import edinet
    import jquants

    cache = HERE / "cache"
    codes = [s["code"] for s in stocks]
    fye = {s["fiscalYearEndMonth"] for s in stocks if s.get("fiscalYearEndMonth")}
    try:
        fin = edinet.run(codes, fye, cache, today)
    except Exception as e:  # noqa: BLE001
        print(f"EDINET: 失敗しました（{e}）。業績は Yahoo の値を使います。")
        fin = {}
    try:
        jq = jquants.run(codes, cache, today)
    except Exception as e:  # noqa: BLE001
        print(f"J-Quants: 失敗しました（{e}）。予想配当は Yahoo の値を使います。")
        jq = {}

    for s in stocks:
        rows = fin.get(s["code"])
        if rows:
            # EDINET を優先し、EDINET に無い年・項目だけ Yahoo の値で埋める
            merged = {r["fy"]: dict(r) for r in rows}
            for y in s.get("financials") or []:
                cur = merged.setdefault(y["fy"], {"fy": y["fy"]})
                for k in ("revenue", "operatingIncome", "netIncome"):
                    if cur.get(k) is None:
                        cur[k] = y.get(k)

            def order(label):  # "2026年3月期" → (2026, 3)
                y, _, m = label.replace("月期", "").partition("年")
                return int(y), int(m or 0)
            s["financials"] = [merged[k] for k in sorted(merged, key=order)][-10:]
            s["financialsSource"] = "EDINET（有価証券報告書）。足りない年は Yahoo Finance"
        sm = jq.get(s["code"])
        if sm:
            dv = s.setdefault("dividends", {})
            dv["jquants"] = sm
            if sm.get("thisFY"):
                dv["forecastAnnual"] = sm["thisFY"]["amount"]
                dv["forecastSource"] = f"J-Quants（決算短信 {sm['thisFY']['discDate']} 開示）"
            if sm.get("nextFY"):
                dv["forecastNext"] = sm["nextFY"]["amount"]
                dv["forecastNextSource"] = f"J-Quants（決算短信 {sm['nextFY']['discDate']} 開示）"


def main():
    today = dt.datetime.now(JST).date()
    passphrase = os.environ.get("DATA_PASSPHRASE") or None
    if os.environ.get("GITHUB_ACTIONS") == "true" and (
            not passphrase or not (HOLDINGS_ENC.exists() or os.environ.get("HOLDINGS_CSV"))):
        # 公開ページに暗号化なしのデータを出さないため、GitHub 上では合言葉と保有銘柄がないと止める
        print("エラー: Secrets の DATA_PASSPHRASE と、保有銘柄（holdings.enc.json か Secrets の HOLDINGS_CSV）が必要です。",
              file=sys.stderr)
        return 2
    text, origin = holdings_text(passphrase)
    print(f"保有銘柄の読み込み元: {origin}")
    prev = load_previous(passphrase)
    stocks = []
    for h in read_holdings(text):
        print(f"取得中: {h['code']} {h['name']}", flush=True)
        s = merge_previous(fetch_one(h, today), prev.get(h["code"]))
        for e in s["errors"]:
            print(f"  ! {e}", flush=True)
        stocks.append(s)
        time.sleep(1)  # 取得元への負荷を下げる

    add_edinet_and_jquants(stocks, today)

    data = {
        "updatedAt": dt.datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "source": "Yahoo Finance（yfinance）",
        "stocks": stocks,
    }
    if passphrase:
        out = OUT_ENC
        out.write_text(PREFIX_ENC + json.dumps(encrypt(data, passphrase)) + ";\n", encoding="utf-8")
    else:
        out = OUT
        out.write_text(PREFIX + json.dumps(data, ensure_ascii=False, indent=1) + ";\n", encoding="utf-8")
    n_err = sum(1 for s in stocks if s["errors"])
    print(f"書き出し: {out.name}（{len(stocks)}銘柄、エラーあり {n_err}銘柄）")
    return 1 if n_err == len(stocks) and stocks else 0


if __name__ == "__main__":
    sys.exit(main())
