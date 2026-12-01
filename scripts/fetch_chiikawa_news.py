#!/usr/bin/env python3
"""ちいかわのグッズ・新情報を Google ニュースの RSS から集めて news.js に書き出す。

GitHub Actions から定期実行する想定(標準ライブラリのみ使用)。
ローカルで試すときは `python3 scripts/fetch_chiikawa_news.py` を実行。
テスト用に `--from-file sample.xml` で RSS ファイルを読み込める。
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import hashlib
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "news.js"

# 検索ワード(Google ニュース)。増やしたいときはここに足す
QUERIES = [
    "ちいかわ グッズ",
    "ちいかわ 新商品",
    "ちいかわ 発売",
    "ちいかわ コラボ",
    "ちいかわ くじ",
    "ちいかわ キャンペーン",
    "ちいかわ ポップアップ",
    "ちいかわらんど",
    "ちいかわマーケット",
    "ちいかわ",
]

KEEP_DAYS = 90      # これより古い記事は消す
MAX_ITEMS = 400

# 分類ルール(上から順に判定。最初に当たったものに分類)
CATEGORIES = [
    ("kuji", "くじ・キャンペーン", ["一番くじ", "くじ", "キャンペーン", "プレゼント", "抽選", "ハッピーセット", "おまけ", "特典", "ノベルティ"]),
    ("collab", "コラボ", ["コラボ", "×", "✕", "タイアップ", "とコラボ"]),
    ("event", "イベント・ショップ", ["ポップアップ", "POP UP", "POPUP", "カフェ", "展覧会", "イベント", "オープン", "開催", "期間限定ショップ", "新店舗"]),
    ("goods", "新商品", ["発売", "新商品", "グッズ", "ぬいぐるみ", "マスコット", "予約", "登場", "販売", "ガチャ", "カプセル", "フィギュア", "ステッカー", "アクリル", "ポーチ", "バッグ"]),
    ("anime", "アニメ・本", ["アニメ", "放送", "映画", "漫画", "単行本", "書籍", "めざまし", "声優"]),
]

RELEVANT = re.compile(r"ちいかわ|ハチワレ|うさぎ|モモンガ|くりまんじゅう|ラッコ|シーサー|古本屋|ナガノ|Chiikawa", re.I)
DATE_IN_TITLE = re.compile(r"(?:(\d{4})年)?\s*(\d{1,2})月(\d{1,2})日")


def feed_url(q: str) -> str:
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": f"{q} when:30d", "hl": "ja", "gl": "JP", "ceid": "JP:ja"}
    )


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (chiikawa-news-bot)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def clean_title(title: str, source: str) -> str:
    t = title.strip()
    if source and t.endswith(" - " + source):
        t = t[: -len(" - " + source)]
    return re.sub(r"\s+", " ", t).strip()


def norm_key(title: str) -> str:
    t = re.sub(r"[\s「」『』【】()()!!??・、。,.~〜ー\-]", "", title)
    return t[:40]


def categorize(title: str) -> str:
    for key, _label, words in CATEGORIES:
        if any(w.lower() in title.lower() for w in words):
            return key
    return "other"


def release_date(title: str, published: dt.datetime) -> str | None:
    """タイトルに「◯月◯日」があれば発売日・開催日として拾う(年は記事日付から推定)。"""
    m = DATE_IN_TITLE.search(title)
    if not m:
        return None
    y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
    year = int(y) if y else published.year
    try:
        cand = dt.date(year, mo, d)
    except ValueError:
        return None
    # 年が書いていなくて記事日付より大きく過去なら翌年とみなす(12月記事の「1月5日発売」など)
    if not y and (published.date() - cand).days > 60:
        try:
            cand = dt.date(year + 1, mo, d)
        except ValueError:
            return None
    return cand.isoformat()


def parse_feed(xml_bytes: bytes) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src_el = it.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        pub_raw = it.findtext("pubDate") or ""
        try:
            pub = email.utils.parsedate_to_datetime(pub_raw)
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=dt.timezone.utc)
        except (TypeError, ValueError):
            pub = dt.datetime.now(dt.timezone.utc)
        if not title or not link:
            continue
        t = clean_title(title, source)
        if not RELEVANT.search(t):
            continue
        items.append(
            {
                "id": hashlib.sha1(norm_key(t).encode()).hexdigest()[:12],
                "title": t,
                "url": link,
                "source": source,
                "published": pub.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
                "category": categorize(t),
                "date": release_date(t, pub.astimezone(dt.timezone(dt.timedelta(hours=9)))),
            }
        )
    return items


def load_existing() -> list[dict]:
    if not OUT.exists():
        return []
    text = OUT.read_text(encoding="utf-8")
    m = re.search(r"window\.CHIIKAWA_NEWS\s*=\s*(\{.*\});?\s*$", text, re.S)
    if not m:
        return []
    try:
        return json.loads(m.group(1)).get("items", [])
    except json.JSONDecodeError:
        return []


def merge(existing: list[dict], new: list[dict]) -> list[dict]:
    by_id: dict[str, dict] = {i["id"]: i for i in existing}
    for i in new:
        if i["id"] in by_id:
            old = by_id[i["id"]]
            # 最初に見つけた時刻(firstSeen)は残す
            i["firstSeen"] = old.get("firstSeen", old["published"])
        else:
            i["firstSeen"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        by_id[i["id"]] = i
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=KEEP_DAYS)
    items = [i for i in by_id.values() if dt.datetime.fromisoformat(i["published"]) >= cutoff]
    items.sort(key=lambda i: i["published"], reverse=True)
    return items[:MAX_ITEMS]


def write(items: list[dict], errors: list[str]) -> None:
    payload = {
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "categories": [{"key": k, "label": l} for k, l, _ in CATEGORIES] + [{"key": "other", "label": "その他"}],
        "items": items,
        "errors": errors,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        "// 自動生成ファイル(scripts/fetch_chiikawa_news.py)。手で編集しないでください。\n"
        "window.CHIIKAWA_NEWS = " + json.dumps(payload, ensure_ascii=False, indent=1) + ";\n",
        encoding="utf-8",
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-file", action="append", help="RSS ファイルを読み込む(テスト用)")
    args = ap.parse_args()

    collected: list[dict] = []
    errors: list[str] = []
    if args.from_file:
        for f in args.from_file:
            collected += parse_feed(Path(f).read_bytes())
    else:
        for q in QUERIES:
            try:
                collected += parse_feed(fetch(feed_url(q)))
            except Exception as e:  # 1つ失敗しても他は続ける
                errors.append(f"{q}: {e}")
                print(f"[warn] {q}: {e}", file=sys.stderr)

    if not collected and errors:
        print("[error] すべての取得に失敗しました。前回のデータを残します。", file=sys.stderr)
        return 1

    items = merge(load_existing(), collected)
    write(items, errors)
    print(f"{len(collected)} 件取得 → 合計 {len(items)} 件を書き出し")
    return 0


if __name__ == "__main__":
    sys.exit(main())
