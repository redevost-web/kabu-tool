"""段階2：EDINET（金融庁）の有価証券報告書から、業績（売上高・営業利益・純利益）を最大10年分取る。

環境変数 EDINET_API_KEY が無いときは何もしない（呼び出し側は Yahoo の値を使い続ける）。

仕様（EDINET API Version 2。出典：EDINET API仕様書 ESE140206.pdf、書類閲覧操作ガイド ESE140133.pdf）
- 書類一覧 : GET https://api.edinet-fsa.go.jp/api/v2/documents.json?date=YYYY-MM-DD&type=2&Subscription-Key=キー
             日付単位でしか取れない。指定できるのは直近10年以内の日付。
             results[] の docTypeCode 120＝有価証券報告書、secCode は証券コード＋"0" の5桁、csvFlag "1" なら CSV あり。
- 書類取得 : GET https://api.edinet-fsa.go.jp/api/v2/documents/{docID}?type=5&Subscription-Key=キー
             ZIP の XBRL_TO_CSV フォルダに CSV。文字コード UTF-16LE・タブ区切り。
             列：要素ID / 項目名 / コンテキストID / 相対年度 / 連結・個別 / 期間・時点 / ユニットID / 単位 / 値
- アクセス頻度の上限は公開されていない。「節度のある利用」を求めているため、1回ごとに間を空ける。

取り方
- 「主要な経営指標等の推移」に5期分（CurrentYearDuration〜Prior4YearDuration）の売上高・純利益がある。
- 営業利益はそこに無い（日本基準・IFRSとも）。損益計算書の本体（当期・前期の2期分）から取る。
- このため、有価証券報告書を1年おきに取れば10年分がそろう。実際には見つかった分を全部使い、重なりは新しい書類を優先する。

キャッシュ（cache/ フォルダ。GitHub ではリポジトリに入れず、Actions のキャッシュに置く）
- edinet_index.json : 調べ終えた日付と、その日に出た有価証券報告書の一覧（全社分。公開情報）
- edinet_docs.json  : 書類ごとに取り出した業績の値（一度取った書類は取り直さない）
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

BASE = "https://api.edinet-fsa.go.jp/api/v2"
WAIT = 1.0                 # 呼び出しの間隔（秒）
SCAN_BUDGET = int(os.environ.get("EDINET_SCAN_BUDGET", "600"))  # 1回の実行で調べる日付の上限（初回は数回に分けて進む）
YEARS = 10

# 「主要な経営指標等の推移」の要素（候補を上から順に探す）
REV_KEYS = ["NetSalesSummaryOfBusinessResults", "RevenueIFRSSummaryOfBusinessResults",
            "OperatingRevenue1SummaryOfBusinessResults", "OperatingRevenue2SummaryOfBusinessResults",
            "GrossOperatingRevenueSummaryOfBusinessResults", "NetSalesUSGAAPSummaryOfBusinessResults",
            "RevenuesUSGAAPSummaryOfBusinessResults", "OrdinaryIncomeSummaryOfBusinessResults"]
NP_KEYS = ["ProfitLossAttributableToOwnersOfParentSummaryOfBusinessResults",
           "ProfitLossAttributableToOwnersOfParentIFRSSummaryOfBusinessResults",
           "NetIncomeLossAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults",
           "NetIncomeLossSummaryOfBusinessResults"]
# 損益計算書の本体の営業利益（jppfs_cor:OperatingIncome、jpigp_cor:OperatingProfitLossIFRS）
OP_KEYS = ["OperatingIncome", "OperatingProfitLossIFRS", "OperatingIncomeLossUSGAAPSummaryOfBusinessResults"]
REL = {"CurrentYearDuration": 0, "Prior1YearDuration": 1, "Prior2YearDuration": 2,
       "Prior3YearDuration": 3, "Prior4YearDuration": 4}


class Edinet:
    def __init__(self, key: str, cache_dir: Path, log=print):
        self.key, self.dir, self.log = key, cache_dir, log
        self.dir.mkdir(exist_ok=True)
        self.index = self._load("edinet_index.json", {"scanned": [], "docs": []})
        self.docs = self._load("edinet_docs.json", {})
        self.calls = 0

    # ---- キャッシュ ----
    def _load(self, name, default):
        p = self.dir / name
        try:
            return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default
        except Exception:
            return default

    def save(self):
        (self.dir / "edinet_index.json").write_text(json.dumps(self.index, ensure_ascii=False), encoding="utf-8")
        (self.dir / "edinet_docs.json").write_text(json.dumps(self.docs, ensure_ascii=False), encoding="utf-8")

    # ---- 通信 ----
    def _get(self, path: str, params: dict) -> tuple[bytes, str]:
        params = {**params, "Subscription-Key": self.key}
        url = f"{BASE}/{path}?{urllib.parse.urlencode(params)}"
        time.sleep(WAIT)
        self.calls += 1
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "kabu-tool"}), timeout=60) as r:
            return r.read(), r.headers.get("Content-Type", "")

    # ---- 書類一覧（日付を順に調べる） ----
    def dates_to_scan(self, fye_months: set[int], today: dt.date) -> list[str]:
        """決算月ごとに、有価証券報告書が出る時期（決算日の60日後〜98日後）の日付を、新しい順に並べる。
        例：3月決算（3/31）なら 5/30〜7/7。提出期限は決算日から3か月以内で、多くは6月下旬に出る。"""
        out = set()
        oldest = today - dt.timedelta(days=365 * YEARS - 7)
        for m in fye_months:
            for back in range(YEARS + 1):
                y = today.year - back
                fy_end = (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1))  # 決算月の月末
                start = fy_end + dt.timedelta(days=60)
                end = fy_end + dt.timedelta(days=98)
                d = start
                while d <= end:
                    if oldest <= d < today:
                        out.add(d.isoformat())
                    d += dt.timedelta(days=1)
        # 直近の数日は毎回調べ直す（新しい有価証券報告書を取り込むため）
        for i in range(1, 4):
            out.add((today - dt.timedelta(days=i)).isoformat())
        done = set(self.index["scanned"])
        recent = {(today - dt.timedelta(days=i)).isoformat() for i in range(1, 4)}
        return sorted((d for d in out if d not in done or d in recent), reverse=True)

    def scan(self, fye_months: set[int], today: dt.date):
        todo = self.dates_to_scan(fye_months, today)
        if not todo:
            return
        n = 0
        known = {d["docID"] for d in self.index["docs"]}
        for date in todo:
            if n >= SCAN_BUDGET:
                self.log(f"  EDINET: 書類一覧の確認を {n} 日分で区切りました（残り {len(todo) - n} 日分は次回）")
                break
            try:
                body, _ = self._get("documents.json", {"date": date, "type": 2})
                res = json.loads(body).get("results") or []
            except Exception as e:  # noqa: BLE001
                self.log(f"  EDINET: {date} の一覧を取れませんでした（{e}）")
                break
            for r in res:
                if r.get("docTypeCode") == "120" and r.get("secCode") and r.get("csvFlag") == "1" \
                        and r.get("withdrawalStatus") in (None, "0") and r["docID"] not in known:
                    self.index["docs"].append({k: r.get(k) for k in ("docID", "secCode", "periodEnd", "submitDateTime", "filerName")})
                    known.add(r["docID"])
            if date not in self.index["scanned"]:
                self.index["scanned"].append(date)
            n += 1
        self.save()

    # ---- 書類の中身（CSV） ----
    @staticmethod
    def parse_csv_zip(data: bytes) -> dict:
        """CSV の ZIP から、相対年度ごとの売上高・営業利益・純利益を取り出す。"""
        rows = []
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if name.lower().endswith(".csv") and "XBRL_TO_CSV" in name:
                    text = z.read(name).decode("utf-16")
                    rows += list(csv.reader(io.StringIO(text), delimiter="\t"))
        vals: dict[str, dict[int, dict[str, float]]] = {"cons": {}, "noncons": {}}
        for r in rows:
            if len(r) < 9:
                continue
            elem, ctx, value = r[0].split(":")[-1], r[2], r[8]
            base = ctx.split("_")[0]
            if base not in REL:
                continue
            kind = "noncons" if "NonConsolidatedMember" in ctx else "cons"
            if ctx != base and kind == "cons":  # 連結のうち、セグメント別などの値は使わない
                continue
            try:
                v = float(value.replace(",", ""))
            except ValueError:
                continue
            vals[kind].setdefault(REL[base], {})[elem] = v

        def pick(year_vals: dict, keys: list[str]):
            return next((year_vals[k] for k in keys if k in year_vals), None)

        def pick_revenue(year_vals: dict):
            v = pick(year_vals, REV_KEYS)
            if v is not None:
                return v
            # 会社が独自に作った要素の例：トヨタ（IFRS）の OperatingRevenuesIFRSKeyFinancialData
            for k, x in year_vals.items():
                if (k.endswith(("SummaryOfBusinessResults", "KeyFinancialData"))
                        and ("Revenue" in k or "NetSales" in k) and "Cost" not in k):
                    return x
            return None

        # 連結の値が1つでもある会社は、連結だけを使う。個別（親会社だけ）の値は桁が違い、混ぜると推移が崩れるため。
        # 例：トヨタは US 基準の年に連結の営業利益が載っておらず、個別の値で埋めると半分以下の値になった。
        kind = "cons" if vals["cons"] else "noncons"
        out = {}
        for rel, yv in vals[kind].items():
            out[rel] = {"revenue": pick_revenue(yv), "operatingIncome": pick(yv, OP_KEYS), "netIncome": pick(yv, NP_KEYS)}
        return {str(k): v for k, v in out.items() if any(x is not None for x in v.values())}

    def doc_values(self, doc: dict) -> dict | None:
        did = doc["docID"]
        if did in self.docs:
            return self.docs[did]
        try:
            body, ctype = self._get(f"documents/{did}", {"type": 5})
            if "json" in ctype:  # 失敗時は JSON のエラーが返る
                raise RuntimeError(body[:200].decode("utf-8", "replace"))
            self.docs[did] = {"periodEnd": doc["periodEnd"], "values": self.parse_csv_zip(body)}
        except Exception as e:  # noqa: BLE001
            self.log(f"  EDINET: 書類 {did} を取れませんでした（{e}）")
            return None
        return self.docs[did]

    # ---- 銘柄ごとの業績 ----
    def financials(self, code: str) -> list[dict]:
        sec = code + "0"
        docs = sorted((d for d in self.index["docs"] if d["secCode"] == sec and d.get("periodEnd")),
                      key=lambda d: (d["periodEnd"], d.get("submitDateTime") or ""), reverse=True)
        # 書類から分かる決算期末（年, 月）。決算月を変えた会社（例：INPEX は2019年に3月→12月）を見分けるのに使う
        ends = {(int(d["periodEnd"][:4]), int(d["periodEnd"][5:7])) for d in docs}
        by_year: dict[str, dict] = {}
        for d in docs:  # 新しい書類から順に使い、まだ無い年・項目だけ埋める
            v = self.doc_values(d)
            if not v:
                continue
            pe = dt.date.fromisoformat(v["periodEnd"])
            for rel, fields in v["values"].items():
                y = pe.year - int(rel)
                # 「k期前＝k年前」と数えられるのは、その間に決算月が変わっていないときだけ
                if int(rel) and any((y, pe.month) < e < (pe.year, pe.month) and e[1] != pe.month for e in ends):
                    continue
                label = f"{y}年{pe.month}月期"
                cur = by_year.setdefault(label, {"fy": label, "_end": f"{y:04d}-{pe.month:02d}"})
                for f, val in fields.items():
                    if cur.get(f) is None and val is not None:
                        cur[f] = val
            if len(by_year) >= YEARS and all(by_year[k].get("operatingIncome") is not None for k in by_year):
                break
        rows = sorted(by_year.values(), key=lambda r: r["_end"])[-YEARS:]
        for r in rows:
            r.pop("_end", None)
        return rows


def run(holdings_codes: list[str], fye_months: set[int], cache_dir: Path, today: dt.date, log=print) -> dict[str, list]:
    """キーがあれば、銘柄ごとの業績（古い順）を返す。キーが無ければ空。"""
    key = os.environ.get("EDINET_API_KEY")
    if not key:
        return {}
    ed = Edinet(key, cache_dir, log)
    log("EDINET: 有価証券報告書の一覧を確認中…")
    ed.scan(fye_months or {3}, today)
    out = {}
    for code in holdings_codes:
        try:
            out[code] = ed.financials(code)
        except Exception as e:  # noqa: BLE001
            log(f"  EDINET: {code} の業績を取れませんでした（{e}）")
    ed.save()
    log(f"EDINET: 完了（呼び出し {ed.calls} 回）")
    return out
