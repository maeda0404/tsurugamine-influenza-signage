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


# ============================================================
# 基本設定
# ============================================================

# 神奈川県 感染症発生動向調査 CSV
BASE = "https://www.pref.kanagawa.jp/sys/eiken/003_center/0001_weekly/csv"

# 出力先
OUT = Path("data/status.json")

# 過去45日分を検索
SEARCH_DAYS = 45

# 日本時間
JST = timezone(timedelta(hours=9))


# ============================================================
# 疾患設定
# ============================================================

DISEASES = {
    "influenza": {
        "labels": [
            "influenza",
        ],
        "display": "インフルエンザ",
    },

    "covid19": {
        "labels": [
            "Cov",
            "covid19",
            "COVID-19",
            "covid-19",
            "covid_19",
        ],
        "display": "新型コロナ",
    },
}


# ============================================================
# CSV取得
# ============================================================

def fetch(url: str) -> bytes:
    """指定URLからCSVを取得する"""

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "tsurugamine-signage/2.1",
            "Accept": "text/csv,*/*",
        },
    )

    with urllib.request.urlopen(req, timeout=15) as response:

        if response.status != 200:
            raise RuntimeError(
                f"HTTP {response.status}"
            )

        body = response.read(2_000_001)

    if not body or len(body) > 2_000_000:
        raise RuntimeError(
            "invalid response size"
        )

    return body


# ============================================================
# CSV文字コード判定
# ============================================================

def decode_csv(body: bytes) -> str:
    """CSVの文字コードを判定する"""

    for encoding in (
        "utf-8-sig",
        "cp932",
        "shift_jis",
    ):

        try:
            return body.decode(encoding)

        except UnicodeDecodeError:
            continue

    raise RuntimeError(
        "unsupported CSV encoding"
    )


# ============================================================
# 横浜市データ抽出
# ============================================================

def parse_yokohama(
    text: str,
) -> list[tuple[int, float]]:
    """CSVから横浜市の週別定点当たり報告数を取得する"""

    rows = list(
        csv.reader(
            io.StringIO(text)
        )
    )

    if not rows:
        raise RuntimeError(
            "empty CSV"
        )

    header = [
        re.sub(r"\s+", "", value)
        for value in rows[0]
    ]

    try:

        week_i = header.index("週")
        yokohama_i = header.index("横浜市")

    except ValueError as exc:

        raise RuntimeError(
            "required columns not found"
        ) from exc

    values: list[tuple[int, float]] = []

    for row in rows[1:]:

        if len(row) <= max(
            week_i,
            yokohama_i,
        ):
            continue

        week = row[week_i].strip()
        value = row[yokohama_i].strip()

        if (
            re.fullmatch(r"\d{1,2}", week)
            and re.fullmatch(r"\d+(?:\.\d+)?", value)
        ):

            values.append(
                (
                    int(week),
                    float(value),
                )
            )

    if not values:
        raise RuntimeError(
            "no Yokohama values"
        )

    values.sort(
        key=lambda item: item[0]
    )

    return values


# ============================================================
# CSV URL候補生成
# ============================================================

def candidate_urls(
    day: datetime,
    disease: str,
) -> list[str]:
    """
    神奈川県CSVの新旧命名規則に対応する。

    対応例:

    20261203-Cov_2026.csv
    20261126_covid19_2026.csv
    20261119-covid19_2026.csv
    20261105_COVID-19.csv

    インフルエンザ:

    20261203-influenza_2026.csv

    既存の命名規則も維持する。
    """

    stamp = day.strftime("%Y%m%d")
    year = day.strftime("%Y")

    urls: list[str] = []

    for label in DISEASES[disease]["labels"]:

        urls.extend(
            [
                # 日付-病名_年.csv
                f"{BASE}/{stamp}-{label}_{year}.csv",

                # 日付_病名.csv
                f"{BASE}/{stamp}_{label}.csv",

                # 日付_病名_年.csv
                f"{BASE}/{stamp}_{label}_{year}.csv",

                # 日付_病名-年.csv
                f"{BASE}/{stamp}_{label}-{year}.csv",
            ]
        )

    # 重複URLを削除
    return list(
        dict.fromkeys(urls)
    )


# ============================================================
# 最新CSV検索
# ============================================================

def find_latest(
    disease: str,
    now: datetime,
) -> dict:
    """最新の有効なCSVを探して横浜市の値を返す"""

    errors: list[str] = []

    for ago in range(SEARCH_DAYS + 1):

        day = now - timedelta(
            days=ago
        )

        for url in candidate_urls(
            day,
            disease,
        ):

            try:

                body = fetch(url)

                text = decode_csv(body)

                values = parse_yokohama(text)

                week, current = values[-1]

                if len(values) > 1:

                    previous_week, previous = values[-2]

                else:

                    previous_week = None
                    previous = None

                # 取得成功したURLをログに表示
                print(
                    f"FOUND {disease}: "
                    f"{url} "
                    f"(week={week}, value={current})",
                    flush=True,
                )

                return {
                    "label": DISEASES[disease]["display"],
                    "week": week,
                    "value": current,
                    "previousWeek": previous_week,
                    "previousValue": previous,
                    "change": (
                        round(
                            current - previous,
                            2,
                        )
                        if previous is not None
                        else None
                    ),
                    "sourceUrl": url,
                    "publishedDate": day.strftime(
                        "%Y-%m-%d"
                    ),
                }

            except urllib.error.HTTPError as exc:

                errors.append(
                    f"{url}: HTTP {exc.code}"
                )

            except Exception as exc:

                errors.append(
                    f"{url}: "
                    f"{type(exc).__name__}: {exc}"
                )

    # 404以外のエラーを優先して表示
    important_errors = [
        item
        for item in errors
        if not item.endswith("HTTP 404")
    ]

    for error in important_errors[:20]:

        print(
            error,
            file=sys.stderr,
        )

    raise RuntimeError(
        f"no valid {disease} CSV found; "
        f"checked {len(errors)} candidates"
    )


# ============================================================
# JSON安全書き込み
# ============================================================

def atomic_write(
    path: Path,
    data: dict,
) -> None:
    """status.jsonを安全に上書きする"""

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    fd, tmp = tempfile.mkstemp(
        prefix=path.name + ".",
        dir=path.parent,
    )

    try:

        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        ) as stream:

            json.dump(
                data,
                stream,
                ensure_ascii=False,
                indent=2,
            )

            stream.write("\n")

            stream.flush()

            os.fsync(
                stream.fileno()
            )

        os.replace(
            tmp,
            path,
        )

    finally:

        if os.path.exists(tmp):
            os.unlink(tmp)


# ============================================================
# メイン処理
# ============================================================

def main() -> int:

    now = datetime.now(JST)

    try:

        # インフルエンザ取得
        flu = find_latest(
            "influenza",
            now,
        )

        # 新型コロナ取得
        covid = find_latest(
            "covid19",
            now,
        )

        # JSON生成
        result = {
            "schemaVersion": 2,
            "area": "横浜市",
            "unit": "定点当たり報告数",
            "updatedAt": now.isoformat(
                timespec="seconds"
            ),

            # 新形式
            "influenza": flu,
            "covid19": covid,

            # 既存HTML / JSとの互換性維持
            "week": flu["week"],
            "value": flu["value"],
            "previousValue": flu["previousValue"],
            "change": flu["change"],
            "sourceUrl": flu["sourceUrl"],
        }

        # JSON保存
        atomic_write(
            OUT,
            result,
        )

        # 更新結果print(
            json.dumps(
                result,
                ensure_ascii=False,
                indent=2,
            )
        )

        print(
            "SUCCESS: infection status updated",
            flush=True,
        )

        return 0

    except Exception as exc:

        print(
            f"ERROR: {exc}",
            file=sys.stderr,
        )

        if OUT.exists():

            print(
                "Existing data/ preserved.",
                file=sys.stderr,
            )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
