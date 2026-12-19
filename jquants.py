"""段階3：J-Quants（日本取引所グループ）の決算短信データから、今期・来期の予想配当を取る。

環境変数 JQUANTS_API_KEY が無いときは何もしない（呼び出し側は Yahoo の予想を使い続ける）。

仕様（J-Quants API V2。出典：https://jpx-jquants.com/ja/spec/fin-summary 、/ja/spec/migration-v1-v2 、/ja/spec/rate-limits）
- GET https://api.jquants.com/v2/fins/summary?code=7203   ヘッダー x-api-key: キー
- 値はすべて文字列（無いときは空文字）。pagination_key があれば続きを取る。
- 当期の予想配当 FDivAnn（決算期末 CurFYEn）、翌期の予想配当 NxFDivAnn（決算期末 NxtFYEn）、実績 DivAnn。
  通期の決算短信には翌期の予想（Nx〜）だけが入り、当期の予想（F〜）は空。
- 開示の順番は DiscDate と DiscTime で判断する。
- Free プランは 12週間遅れ・過去2年・1分に5回まで。429 が返ったら約2分待つ（公式の案内）。

キャッシュ（cache/jquants.json）：7日以内に取った銘柄は取り直さない（Free は 12週間遅れなので毎日取っても変わらないため）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://api.jquants.com/v2"
WAIT = float(os.environ.get("JQUANTS_WAIT", "13"))  # Free は 1分に5回まで → 13秒あける
REFRESH_DAYS = 7


def _num(v):
    try:
        return float(v) if v not in (None, "", "-") else None
    except ValueError:
        return None


def _rows(payload: dict) -> list:
    """返り値の中の、決算データの配列を探す（キー名に依存しないようにする）。"""
    for k, v in payload.items():
        if isinstance(v, list) and (not v or isinstance(v[0], dict)):
            return v
    return []


def summarize(rows: list[dict], today: dt.date) -> dict:
    """決算短信の行から、決算期ごとの予想配当と実績配当をまとめ、今期・来期を決める。"""
    rows = sorted(rows, key=lambda r: (r.get("DiscDate", ""), r.get("DiscTime", "")))
    fc: dict[str, dict] = {}   # 決算期末 → 最新の予想
    act: dict[str, float] = {}  # 決算期末 → 実績（年間）
    for r in rows:  # 古い順に上書きするので、最後に残るのが最新
        disc = r.get("DiscDate", "")
        if _num(r.get("FDivAnn")) is not None and r.get("CurFYEn"):
            fc[r["CurFYEn"]] = {"amount": _num(r["FDivAnn"]), "discDate": disc}
        if _num(r.get("NxFDivAnn")) is not None and r.get("NxtFYEn"):
            fc[r["NxtFYEn"]] = {"amount": _num(r["NxFDivAnn"]), "discDate": disc}
        if _num(r.get("DivAnn")) is not None and r.get("CurFYEn") and str(r.get("CurPerType", "")).upper() == "FY":
            act[r["CurFYEn"]] = _num(r["DivAnn"])
    ends = sorted(e for e in fc if e >= today.isoformat())
    this_fy = ends[0] if ends else None
    next_fy = ends[1] if len(ends) > 1 else None
    latest = rows[-1].get("DiscDate") if rows else None
    return {
        "thisFY": {"fyEnd": this_fy, **fc[this_fy]} if this_fy else None,
        "nextFY": {"fyEnd": next_fy, **fc[next_fy]} if next_fy else None,
        "actualByFY": act, "latestDisc": latest,
    }


class JQuants:
    def __init__(self, key: str, cache_dir: Path, log=print):
        self.key, self.log = key, log
        self.path = cache_dir / "jquants.json"
        cache_dir.mkdir(exist_ok=True)
        try:
            self.cache = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        except Exception:
            self.cache = {}

    def _get(self, params: dict) -> dict:
        url = f"{BASE}/fins/summary?{urllib.parse.urlencode(params)}"
        for attempt in range(2):
            time.sleep(WAIT)
            try:
                req = urllib.request.Request(url, headers={"x-api-key": self.key, "User-Agent": "kabu-tool"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt == 0:
                    self.log("  J-Quants: 呼び出し回数の上限に達したため、2分待ちます")
                    time.sleep(125)
                    continue
                raise
        return {}

    def fetch(self, code: str, today: dt.date) -> dict | None:
        c = self.cache.get(code)
        if c and c.get("fetched", "") >= (today - dt.timedelta(days=REFRESH_DAYS)).isoformat():
            return c["summary"]
        rows, params = [], {"code": code}
        while True:
            payload = self._get(params)
            rows += _rows(payload)
            pk = payload.get("pagination_key")
            if not pk:
                break
            params = {"code": code, "pagination_key": pk}
        summary = summarize(rows, today)
        self.cache[code] = {"fetched": today.isoformat(), "summary": summary}
        self.path.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")
        return summary


def run(codes: list[str], cache_dir: Path, today: dt.date, log=print) -> dict[str, dict]:
    key = os.environ.get("JQUANTS_API_KEY")
    if not key:
        return {}
    jq = JQuants(key, cache_dir, log)
    log("J-Quants: 予想配当を取得中…（Free プランは1銘柄あたり約13秒）")
    out = {}
    for code in codes:
        try:
            out[code] = jq.fetch(code, today)
        except Exception as e:  # noqa: BLE001
            log(f"  J-Quants: {code} を取れませんでした（{e}）")
    return out
