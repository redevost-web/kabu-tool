"""J-Quants の上場銘柄一覧（コード・会社名・業種）を取得し、暗号化して master.enc.json に書き出す。

「銘柄の編集」でコードを入れたときに、銘柄名とセクターを自動で入れるために使う。
毎日動かしてよい。前回作ってから30日たつまでは、何もしない。
取得に失敗しても、毎日の株価の更新は止めない（理由を表示して、正常終了する）。

無料プランの一覧は約12週間前のもの。それより後に上場した銘柄は入らない。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

URL = "https://api.jquants.com/v2/equities/master"
OUT = Path(__file__).resolve().parent / "master.enc.json"
KEEP_DAYS = 30
WAIT = 15          # 無料プランは1分に5回まで
MIN_ROWS = 3000    # これより少なければ、取得が途中で切れたとみなして保存しない

# 33業種の名前を、一覧で見やすい短い名前にする（ここに無いものは、末尾の「業」だけを取る）
SHORT = {
    "食料品": "食品", "繊維製品": "繊維", "石油・石炭製品": "石油", "ゴム製品": "ゴム", "鉱業": "鉱業",
    "倉庫・運輸関連業": "倉庫", "情報・通信業": "通信", "その他金融業": "その他金融",
}
PRODUCT = {"013": "REIT", "014": "ETF", "022": "REIT", "023": "ETF"}


def sector(row: dict) -> str:
    if row.get("ProdCat") in PRODUCT:
        return PRODUCT[row["ProdCat"]]
    name = (row.get("S33Nm") or "").strip()
    if name.startswith("証券"):
        return "証券"
    return SHORT.get(name) or re.sub(r"業$", "", name)


def to_rows(data: list[dict]) -> list[list[str]]:
    """[コード4桁, 会社名, セクター] の並びにする。優先株など（5桁目が0でないもの）は除く。"""
    out = {}
    for r in data:
        code = str(r.get("Code") or "")
        if len(code) == 5:
            if code[4] != "0":
                continue
            code = code[:4]
        name = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", r.get("CoName") or "")).strip()
        if len(code) == 4 and name:
            out[code] = [code, name, sector(r)]
    return [out[c] for c in sorted(out)]


def get(params: dict, key: str) -> dict:
    url = URL + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"x-api-key": key, "User-Agent": "kabu-tool"}), timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(65)
                continue
            raise RuntimeError(f"HTTP {e.code} {e.read().decode('utf-8', 'replace')[:200]}") from None
    raise RuntimeError("取得できませんでした")


def fetch_all(key: str, date: str | None) -> list[dict]:
    base = {"date": date} if date else {}
    data, page = [], None
    while True:
        res = get({**base, **({"pagination_key": page} if page else {})}, key)
        data += res.get("data") or []
        page = res.get("pagination_key")
        if not page:
            return data
        time.sleep(WAIT)


def is_fresh(passphrase: str, today: dt.date, decrypt) -> bool:
    """前回のファイルが新しく、今の合言葉で開けるなら True。"""
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
        if (today - dt.date.fromisoformat(old["made"])).days >= KEEP_DAYS:
            return False
        decrypt(old, passphrase)
        return True
    except Exception:  # 無い・壊れている・合言葉が変わった → 作り直す
        return False


def has_rows(passphrase: str, decrypt) -> bool:
    """前回の一覧が、今の合言葉で開けて、中身もあるなら True。"""
    try:
        return bool(decrypt(json.loads(OUT.read_text(encoding="utf-8")), passphrase)["rows"])
    except Exception:
        return False


def main() -> None:
    from fetch import decrypt, encrypt  # 暗号化の手順は fetch.py と同じものを使う

    key, passphrase = os.environ.get("JQUANTS_API_KEY"), os.environ.get("DATA_PASSPHRASE")
    if not key or not passphrase:
        print("銘柄一覧：JQUANTS_API_KEY か DATA_PASSPHRASE が無いので、飛ばします")
        if passphrase and not has_rows(passphrase, decrypt):
            OUT.write_text(json.dumps({**encrypt({"rows": [], "error": "Secrets に JQUANTS_API_KEY がありません。"}, passphrase), "made": "2000-01-01"}), encoding="utf-8")
        return
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    if is_fresh(passphrase, today, decrypt):
        print("銘柄一覧：前回のものがまだ新しいので、そのまま使います")
        return

    def save(data: dict, made: dt.date) -> None:
        OUT.write_text(json.dumps({**encrypt(data, passphrase), "made": made.isoformat()}), encoding="utf-8")

    # 日付なしで取れなければ、無料プランで取れる約12週間前の日付を指定する
    rows, errors = [], []
    for date in (None, (today - dt.timedelta(days=86)).isoformat(), (today - dt.timedelta(days=93)).isoformat()):
        time.sleep(WAIT)
        try:
            rows = to_rows(fetch_all(key, date))
        except Exception as e:
            errors.append(f"日付 {date or '指定なし'}：{e}")
            print(f"銘柄一覧：日付 {date or '指定なし'} では取得できませんでした（{e}）")
            continue
        print(f"銘柄一覧：日付 {date or '指定なし'} で {len(rows)} 件")
        if len(rows) >= MIN_ROWS:
            break
        errors.append(f"日付 {date or '指定なし'}：{len(rows)} 件しか取れませんでした")
    if len(rows) < MIN_ROWS:
        print("銘柄一覧：件数が足りないので保存しません（前回のものがあれば、それを使い続けます）")
        if not has_rows(passphrase, decrypt):  # 画面に理由を出すため、理由だけを入れたファイルを作る（次回また取りに行く）
            save({"rows": [], "error": "\n".join(errors)}, dt.date(2000, 1, 1))
        return
    save({"rows": rows}, today)
    print(f"銘柄一覧：{len(rows)} 件を保存しました")


if __name__ == "__main__":
    main()
