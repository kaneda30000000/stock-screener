#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
財務省貿易統計から「フラッシュメモリー」(統計品目 8542.32-921) の
輸出・全国分・世界計の月次データを取得し、data/memory_export.json に保存する。

出力:
  {
    "rows": [["2018-01", 数量(個), 金額(千円)], ...],   # 年月の昇順
    "latest_month": "2026-11",
    "fetched_at": "2027-01-03T09:17:00+09:00",
    "sources": [...],
    "ok": true
  }

取得に失敗しても、すでにファイルがある場合は中身を保持したまま
ok=false, error=理由 だけを書き換えて正常終了する（ページが古いデータを
表示し続けられるようにするため）。ファイルが無い場合だけ異常終了する。

注意: 検索サーバーは、まだ1か月分も公表されていない年を終了年に指定すると
HTTP 500 を返す（例: 2027年1月初旬に終了年 2027 を指定）。そのため終了年は
今年で試し、だめなら去年にする。

外部ライブラリは使わない（標準ライブラリのみ）。
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

ENDPOINT = "https://www.customs.go.jp/JCWSV19/servlet/JCWSV19"
HS_CODE = "854232921"          # 8542.32-921 フラッシュメモリー
START_YEAR = 2018
OUT_PATH = os.path.join("data", "memory_export.json")
JST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SOURCES = [
    {
        "title": "財務省貿易統計 統計品別推移表（輸出・全国分・世界計、8542.32-921 フラッシュメモリー）",
        "url": "https://www.customs.go.jp/toukei/srch/index.htm?M=77&P=0",
    }
]


class ServerRejected(Exception):
    """検索サーバーがエラー応答を返した（条件が不正など）。"""
    def __init__(self, status, msg=""):
        super().__init__("HTTP %s %s" % (status, msg))
        self.status = status


def now_jst():
    return datetime.now(JST).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------
# 問い合わせの組み立て
# --------------------------------------------------------------------------
def base_fields(start_year, end_year, hs_code):
    """検索サーバーが要求する項目を、画面と同じ順序・同じ個数で並べる。
    空の項目も省略できない（省略すると ERROR が返る）。"""
    f = [
        ("CW_SEARCHID", "JCCHT77S"),   # 統計品別推移表
        ("CW_JAPANKBN", "1"),          # 全国分
        ("CW_IMPKBN", "1"),            # 1=輸出
        ("CW_CARGOKBN", ""),
        ("CW_SUMKBN", ""),
        ("CW_SPCODE", ""),
        ("CW_SPNAME", ""),
        ("CW_YMSORTKBN", "3"),
        ("CW_SISUKBN", ""),
        ("CW_SENKIKBN", ""),
        ("CW_HKKBN", ""),
        ("CW_YMKBN", "2"),             # 月別推移表
        ("CW_KI", ""),
        ("CW_SYY", str(start_year)),
        ("CW_EYY", str(end_year)),
        ("CW_SMM", ""),
        ("CW_EMM", ""),
        ("CW_HSKBN", "2"),             # 品目コード指定
        ("CW_HSCODE", hs_code),
        ("CW_HSNAME", ""),
    ]
    for _ in range(9):
        f += [("CW_HSCODE", ""), ("CW_HSNAME", "")]
    f.append(("CW_KUNIKBN", "1"))      # 世界
    for _ in range(10):
        f += [("CW_KUNICODE", ""), ("CW_KUNINAME", "")]
    f.append(("CW_ZMKBN", "5"))
    for _ in range(10):
        f += [("CW_ZMCODE", ""), ("CW_ZMNAME", "")]
    f += [
        ("CW_MEISAICNT", "36"),        # 1ページの件数
        ("CW_RTNCODE", ""),
        ("CW_PAGEKBN", ""),            # 空=最初の検索, 1=次ページ
        ("CW_PAGENUM", ""),
        ("CW_ANSSCNT", ""),
        ("CW_ANSECNT", ""),
        ("CW_DETAILCNT", ""),
        ("CW_FIRSTKEY", ""),
        ("CW_LASTKEY", ""),
        ("CW_SCNT", ""),
        ("CW_SPAGECNT", ""),
    ]
    return f


def post(fields, attempts=3):
    """通信エラーだけ再試行する。サーバーがエラー応答を返した場合は即 ServerRejected。"""
    body = urlencode(fields).encode("ascii")
    last = None
    for i in range(attempts):
        try:
            req = Request(
                ENDPOINT,
                data=body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": UA,
                    "Accept": "text/html,application/xhtml+xml,*/*",
                    "Accept-Language": "ja,en;q=0.8",
                    "Referer": "https://www.customs.go.jp/toukei/srch/index.htm",
                },
            )
            with urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except HTTPError as e:
            raise ServerRejected(e.code)
        except (URLError, OSError) as e:
            last = e
            if i < attempts - 1:
                time.sleep(5 * (i + 1))
    raise RuntimeError("検索サーバーに接続できませんでした: %r" % (last,))


# --------------------------------------------------------------------------
# 返ってきた HTML の読み取り
# --------------------------------------------------------------------------
class PageParser(HTMLParser):
    """frmReget の項目と、明細行（暦年月 + 数値）を取り出す。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_form = False
        self.fields = []        # [(name, value), ...] 画面と同じ順序
        self.rows = []          # [[月, [セル文字列...]], ...]
        self._cells = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs}
        if t == "form":
            self.in_form = a.get("name", "") == "frmReget"
        elif t == "input" and self.in_form:
            typ = a.get("type", "text").lower()
            if typ in ("submit", "button", "image", "reset"):
                return
            if "name" in a:
                self.fields.append((a["name"], a.get("value", "")))
        elif t == "tr":
            self._cells = []
        elif t in ("td", "th"):
            self._cell = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "form":
            self.in_form = False
        elif t in ("td", "th"):
            if self._cell is not None and self._cells is not None:
                self._cells.append("".join(self._cell).strip())
            self._cell = None
        elif t == "tr":
            if self._cells:
                self._take_row(self._cells)
            self._cells = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def _take_row(self, cells):
        if not cells:
            return
        m = re.match(r"^(\d{4})/(\d{2})$", cells[0].replace("\u00a0", "").strip())
        if not m:
            return
        self.rows.append(["%s-%s" % (m.group(1), m.group(2)), cells])


def clean_int(s):
    s = (s or "").replace("\u00a0", "").replace("&nbsp", "").replace(",", "").strip()
    return int(s) if re.fullmatch(r"\d+", s) else None


def row_values(cells):
    """当月の [第2数量(個), 金額(千円)] を取り出す。
    列は 暦年月 / 第1単位 / 第2単位 / 当月(第1数量,第2数量,金額) / 累計(...)。"""
    qty = clean_int(cells[4]) if len(cells) > 4 else None
    val = clean_int(cells[5]) if len(cells) > 5 else None
    if qty is not None and val is not None:
        return qty, val
    nums = [n for n in (clean_int(c) for c in cells[1:]) if n is not None]
    if len(nums) >= 2:
        return nums[0], nums[1]
    return None, None


def fetch_for_end_year(end_year):
    page = post(base_fields(START_YEAR, end_year, HS_CODE))
    rows = {}
    total = None
    for _ in range(20):                      # 念のための上限
        p = PageParser()
        p.feed(page)
        if not p.fields:
            snippet = re.sub(r"<[^>]+>", " ", page)
            snippet = re.sub(r"\s+", " ", snippet).strip()[:200]
            raise ServerRejected(200, snippet)

        if total is None:
            total = clean_int(dict(p.fields).get("CW_SCNT", ""))

        before = len(rows)
        for month, cells in p.rows:
            qty, val = row_values(cells)
            if qty is not None and val is not None:
                rows[month] = (qty, val)
        if len(rows) == before:              # 増えなければ終わり
            break
        if total and len(rows) >= total:
            break

        # 次ページ: 返ってきた frmReget をそのまま送り返し、CW_PAGEKBN だけ 1 にする
        nxt = [(k, "1" if k == "CW_PAGEKBN" else ("" if k == "CW_RTNCODE" else v))
               for k, v in p.fields]
        page = post(nxt)

    return [[m, rows[m][0], rows[m][1]] for m in sorted(rows)], total


def fetch_rows():
    """今年を終了年にして取得し、だめなら去年を終了年にする。
    今年の分がまだ1か月も公表されていないと、サーバーは 500 を返すため。
    一時的な不調と区別できるよう、それぞれ間をおいて3回まで試す。"""
    this_year = datetime.now(JST).year
    problems = []
    for end_year in (this_year, this_year - 1):
        err = None
        for i in range(3):
            if i:
                time.sleep(10 * i)
            try:
                rows, total = fetch_for_end_year(end_year)
                if rows:
                    return rows, total, end_year
                err = "明細が0件"
            except ServerRejected as e:
                err = str(e).strip()
        problems.append("終了年 %d: %s" % (end_year, err))
    raise RuntimeError(" / ".join(problems))


def load_old():
    try:
        with open(OUT_PATH, encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, ValueError):
        return None
    return old if isinstance(old, dict) and old.get("rows") else None


def validate(rows, total):
    if len(rows) < 80:
        raise RuntimeError("行数が少なすぎます（%d行）" % len(rows))
    if total and len(rows) != total:
        raise RuntimeError("件数が合いません（取得 %d / 検索結果 %s）" % (len(rows), total))
    prev = ""
    for m, q, v in rows:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", m):
            raise RuntimeError("年月の形式が不正です: %r" % m)
        if m <= prev:
            raise RuntimeError("年月が昇順ではありません: %s のあとに %s" % (prev, m))
        prev = m
        if not isinstance(q, int) or not isinstance(v, int) or q <= 0 or v <= 0:
            raise RuntimeError("%s の数量・金額が不正です（%r, %r）" % (m, q, v))


def write_json(doc):
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
        f.write("\n")


def main():
    old = load_old()
    try:
        rows, total, used_year = fetch_rows()
        validate(rows, total)
        if old and rows[-1][0] < old["rows"][-1][0]:
            raise RuntimeError("前回（%s まで）より古いデータ（%s まで）しか取れませんでした"
                               % (old["rows"][-1][0], rows[-1][0]))
    except Exception as e:
        msg = str(e)
        print("取得に失敗しました: %s" % msg, file=sys.stderr)
        if old:
            old["ok"] = False
            old["error"] = msg
            write_json(old)
            print("前回のデータを残したまま ok=false にしました。")
            return 0
        return 1

    doc = {
        "rows": rows,
        "latest_month": rows[-1][0],
        "fetched_at": now_jst(),
        "sources": SOURCES,
        "ok": True,
        "note": "数量の単位は個（ビットではない）。金額の単位は千円。"
                "この品目にはNOR型も含まれ、SSD等の完成品（第85.23項）は含まれない。",
    }
    write_json(doc)
    q, v = rows[-1][1], rows[-1][2]
    print("%d件 %s〜%s（終了年 %d で取得） / 最新月 %s: 数量 %s個, 金額 %s千円, 単価 %.0f円/個"
          % (len(rows), rows[0][0], rows[-1][0], used_year, rows[-1][0],
             format(q, ","), format(v, ","), v * 1000.0 / q))
    return 0


if __name__ == "__main__":
    sys.exit(main())
