#!/usr/bin/env python3
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

# 神奈川県感染症発生動向調査 CSV
BASE = "https://www.pref.kanagawa.jp/sys/eiken/003_center/0001_weekly/csv"
# CSVへのリンクが載っている神奈川県衛生研究所 感染症情報センターのページ
INDEX_PAGE = "https://www.pref.kanagawa.jp/sys/eiken/003_center/03_center_main.htm"
OUT = Path("data/status.json")
SEARCH_DAYS = 45
JST = timezone(timedelta(hours=9))

DISEASES = {
    "influenza": {
        "labels": ["influenza", "Influenza"],
        # ページ上のリンクからファイル名で判定するためのパターン
        "link_pattern": r"influenza",
        "display": "インフルエンザ",
    },
    "covid19": {
        "labels": ["Cov", "cov", "covid19", "Covid19", "COVID19",
                   "COVID-19", "covid-19", "covid_19"],
        "link_pattern": r"cov",
        "display": "新型コロナ",
    },
}


def fetch(url: str, accept: str = "text/csv,*/*") -> bytes:
    """URLを取得する。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "tsurugamine-signage/2.2",
            "Accept": accept,
        },
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        body = response.read(2_000_001)
    if not body or len(body) > 2_000_000:
        raise RuntimeError("invalid response size")
    return body


def decode_text(body: bytes) -> str:
    """CSV/HTMLをデコードする。"""
    for encoding in ("utf-8-sig", "cp932", "shift_jis"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise RuntimeError("unsupported encoding")


def parse_yokohama(text: str) -> list[tuple[int, float]]:
    """週と横浜市の列から週別の値を取得する。"""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise RuntimeError("empty CSV")
    header = [re.sub(r"\s+", "", value) for value in rows[0]]
    try:
        week_i = header.index("週")
        yokohama_i = header.index("横浜市")
    except ValueError as exc:
        raise RuntimeError("required columns not found") from exc

    values: list[tuple[int, float]] = []
    for row in rows[1:]:
        if len(row) <= max(week_i, yokohama_i):
            continue
        week = row[week_i].strip()
        value = row[yokohama_i].strip()
        if re.fullmatch(r"\d{1,2}", week) and re.fullmatch(r"\d+(?:\.\d+)?", value):
            values.append((int(week), float(value)))
    if not values:
        raise RuntimeError("no Yokohama values")
    values.sort(key=lambda item: item[0])
    return values


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            for name, value in attrs:
                if name.lower() == "href" and value:
                    self.hrefs.append(value)


def date_from_url(url: str) -> datetime | None:
    """ファイル名先頭の YYYYMMDD を日付として読む。"""
    match = re.search(r"/(\d{8})[-_][^/]*\.csv$", url)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").replace(tzinfo=JST)
    except ValueError:
        return None


def links_from_index() -> list[str]:
    """県のページに実際に載っているCSVリンクを集める（命名規則の変更に強くする）。"""
    html = decode_text(fetch(INDEX_PAGE, accept="text/html,*/*"))
    parser = _LinkParser()
    parser.feed(html)
    urls = []
    for href in parser.hrefs:
        url = urljoin(INDEX_PAGE, href.strip())
        if url.lower().split("?")[0].endswith(".csv"):
            urls.append(url)
    return list(dict.fromkeys(urls))


def candidate_urls(day: datetime, disease: str) -> list[str]:
    """新旧のファイル名候補を返す（ページから取れなかった時の予備）。"""
    stamp = day.strftime("%Y%m%d")
    year = day.strftime("%Y")
    urls: list[str] = []
    for label in DISEASES[disease]["labels"]:
        urls.extend(
            [
                f"{BASE}/{stamp}_{label}_{year}.csv",
                f"{BASE}/{stamp}-{label}_{year}.csv",
                f"{BASE}/{stamp}_{label}.csv",
                f"{BASE}/{stamp}-{label}.csv",
                f"{BASE}/{stamp}_{label}-{year}.csv",
                f"{BASE}/{stamp}-{label}-{year}.csv",
            ]
        )
    return list(dict.fromkeys(urls))


def build_result(disease: str, url: str, values: list[tuple[int, float]],
                 published: datetime | None) -> dict:
    week, current = values[-1]
    if len(values) > 1:
        previous_week, previous = values[-2]
    else:
        previous_week, previous = None, None
    print(f"FOUND {disease}: {url} (week={week}, value={current})", flush=True)
    return {
        "label": DISEASES[disease]["display"],
        "week": week,
        "value": current,
        "previousWeek": previous_week,
        "previousValue": previous,
        "change": round(current - previous, 2) if previous is not None else None,
        "sourceUrl": url,
        "publishedDate": published.strftime("%Y-%m-%d") if published else None,
    }


def find_latest(disease: str, now: datetime, index_links: list[str]) -> dict:
    """①ページ上のリンク ②日付総当たり の順で、最も新しい週のCSVを採用する。"""
    errors: list[str] = []
    best: dict | None = None

    # ① ページに載っているCSVリンク（ファイル名の形式を問わない）
    pattern = re.compile(DISEASES[disease]["link_pattern"], re.IGNORECASE)
    for url in index_links:
        name = url.rsplit("/", 1)[-1]
        if not pattern.search(name):
            continue
        try:
            values = parse_yokohama(decode_text(fetch(url)))
            result = build_result(disease, url, values, date_from_url(url))
            if best is None or result["week"] > best["week"]:
                best = result
        except Exception as exc:
            errors.append(f"{url}: {type(exc).__name__}: {exc}")

    # ② 日付総当たり（ページより新しいものが見つかれば差し替え）
    for ago in range(SEARCH_DAYS + 1):
        day = now - timedelta(days=ago)
        if best and best["publishedDate"] and day.strftime("%Y-%m-%d") <= best["publishedDate"]:
            break
        hit = False
        for url in candidate_urls(day, disease):
            try:
                values = parse_yokohama(decode_text(fetch(url)))
                result = build_result(disease, url, values, day)
                if best is None or result["week"] >= best["week"]:
                    best = result
                hit = True
                break
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    errors.append(f"{url}: HTTP {exc.code}")
            except Exception as exc:
                errors.append(f"{url}: {type(exc).__name__}: {exc}")
        if hit:
            break

    if best is not None:
        return best
    for error in errors[:20]:
        print(error, file=sys.stderr)
    raise RuntimeError(f"no valid {disease} CSV found")


def atomic_write(path: Path, data: dict) -> None:
    """既存のJSONを失敗時に残しながら保存する。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main() -> int:
    now = datetime.now(JST)
    try:
        try:
            index_links = links_from_index()
            print(f"INDEX: {len(index_links)} CSV links found", flush=True)
            for url in index_links:
                print(f"  {url}", flush=True)
        except Exception as exc:
            print(f"WARN: index page failed: {exc}", file=sys.stderr)
            index_links = []

        flu = find_latest("influenza", now, index_links)
        covid = find_latest("covid19", now, index_links)
        result = {
            "schemaVersion": 2,
            "area": "横浜市",
            "unit": "定点当たり報告数",
            "updatedAt": now.isoformat(timespec="seconds"),
            "influenza": flu,
            "covid19": covid,
            "week": flu["week"],
            "value": flu["value"],
            "previousValue": flu["previousValue"],
            "change": flu["change"],
            "sourceUrl": flu["sourceUrl"],
        }
        atomic_write(OUT, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("SUCCESS: infection status updated", flush=True)
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if OUT.exists():
            print("Existing data/ preserved.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
