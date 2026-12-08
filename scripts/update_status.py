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
from pathlib import Path

# 神奈川県感染症発生動向調査 CSV
BASE = "https://www.pref.kanagawa.jp/sys/eiken/003_center/0001_weekly/csv"
OUT = Path("data/status.json")
SEARCH_DAYS = 45
JST = timezone(timedelta(hours=9))

DISEASES = {
    "influenza": {
        "labels": ["influenza"],
        "display": "インフルエンザ",
    },
    "covid19": {
        "labels": ["Cov", "covid19", "COVID-19", "covid-19", "covid_19"],
        "display": "新型コロナ",
    },
}


def fetch(url: str) -> bytes:
    """CSVを取得する。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "tsurugamine-signage/2.1",
            "Accept": "text/csv,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        body = response.read(2_000_001)
    if not body or len(body) > 2_000_000:
        raise RuntimeError("invalid response size")
    return body


def decode_csv(body: bytes) -> str:
    """CSVをデコードする。"""
    for encoding in ("utf-8-sig", "cp932", "shift_jis"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise RuntimeError("unsupported CSV encoding")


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


def candidate_urls(day: datetime, disease: str) -> list[str]:
    """Cov形式を含む新旧のファイル名候補を返す。"""
    stamp = day.strftime("%Y%m%d")
    year = day.strftime("%Y")
    urls: list[str] = []
    for label in DISEASES[disease]["labels"]:
        urls.extend(
            [
                f"{BASE}/{stamp}-{label}_{year}.csv",
                f"{BASE}/{stamp}_{label}.csv",
                f"{BASE}/{stamp}_{label}_{year}.csv",
                f"{BASE}/{stamp}_{label}-{year}.csv",
            ]
        )
    return list(dict.fromkeys(urls))


def find_latest(disease: str, now: datetime) -> dict:
    """直近の有効なCSVを取得する。"""
    errors: list[str] = []
    for ago in range(SEARCH_DAYS + 1):
        day = now - timedelta(days=ago)
        for url in candidate_urls(day, disease):
            try:
                values = parse_yokohama(decode_csv(fetch(url)))
                week, current = values[-1]
                if len(values) > 1:
                    previous_week, previous = values[-2]
                else:
                    previous_week, previous = None, None
                print(
                    f"FOUND {disease}: {url} (week={week}, value={current})",
                    flush=True,
                )
                return {
                    "label": DISEASES[disease]["display"],
                    "week": week,
                    "value": current,
                    "previousWeek": previous_week,
                    "previousValue": previous,
                    "change": round(current - previous, 2) if previous is not None else None,
                    "sourceUrl": url,
                    "publishedDate": day.strftime("%Y-%m-%d"),
                }
            except urllib.error.HTTPError as exc:
                errors.append(f"{url}: HTTP {exc.code}")
            except Exception as exc:
                errors.append(f"{url}: {type(exc).__name__}: {exc}")

    for error in [item for item in errors if not item.endswith("HTTP 404")][:20]:
        print(error, file=sys.stderr)
    raise RuntimeError(
        f"no valid {disease} CSV found; checked {len(errors)} candidates"
    )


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
        flu = find_latest("influenza", now)
        covid = find_latest("covid19", now)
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
