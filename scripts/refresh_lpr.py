#!/usr/bin/env python3
"""校验并修正旧版内置 LPR 序列（数据治理修复脚本）。

背景：数据质检（DQ-002）发现旧版 v1.7 内置 lpr_5y 存在 3 个月与公开 LPR 报价不一致：
- 2024-01：0.035 → 应为 0.042（5Y LPR 4.20%）
- 2024-02：0.035 → 应为 0.0395（5Y LPR 3.95%）
- 2024-09：0.035 → 应为 0.0385（5Y LPR 3.85%）
本脚本从东方财富数据中心公开报表 RPTA_WEB_RATE 抓取 LPR 历史（1Y/5Y），
生成可审计的原始快照（data/raw/eastmoney_lpr_snapshot.json），
并把 2019-08（LPR 改革）之后、落在旧版覆盖范围内的月份替换为公开报价；
2019-08 之前保留旧版贷款基准利率口径（DQ-003 标注）。覆盖范围保持不变。

用法：
    python scripts/refresh_lpr.py --fetch            # 联网抓取并生成快照 + 修正后的 raw
    python scripts/refresh_lpr.py                    # 仅使用已落盘快照（离线可复现）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

API_BASE = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?reportName=RPTA_WEB_RATE&columns=ALL&sortColumns=TRADE_DATE&sortTypes=-1"
    "&token=894050c76af8597a853f5b408b759f5d&pageSize=500&pageNumber="
)
SOURCE_NAME = "东方财富数据中心 RPTA_WEB_RATE（LPR 1Y/5Y 报价）"
LPR_START_MONTH = "2019-08"
# LPR 改革后首次报价日为 2019-08-20（1Y 4.25% / 5Y 4.85%）。东财 RPTA_WEB_RATE 同时包含
# 改革前按日披露的旧 LPR（仅 LPR1Y、LPR5Y 为空），这些行既不是 5Y LPR 也不是改革后口径，
# 必须在建快照时剔除，否则同月记录会被更早的行覆盖而丢失 lpr_5y（validate_snapshot 会拒收）。
LPR_REFORM_DATE = "2019-08-20"

# ---- AC-02 数据源韧性参数 ----
MAX_ATTEMPTS = 3  # 首次 + 2 次重试（规划口径：重试 3 次 = 最多尝试 3 轮）
BASE_DELAY_S = 0.5
MAX_DELAY_S = 8.0
SNAPSHOT_MIN_MONTHS = 60  # 一份可信 LPR 快照至少有 60 个月（5 年）


class FetchError(RuntimeError):
    """上游数据源不可用（重试耗尽 / 不可重试的 4xx / 返回体非 JSON）。"""

    def __init__(self, message: str, *, attempts: int, last_error: BaseException | None = None) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_error = last_error


class SnapshotRejected(RuntimeError):
    """上游返回了 JSON，但 schema / 完整性不过关（空数据、缺月、数值越界）→ 拒绝发布。"""


def _retry_delay(attempt: int, *, rng=random.random, retry_after: float | None = None) -> float:
    """退避 + 抖动：指数退避 base*2^(n-1)，乘 0.5~1.0 随机抖动；429 遵守 Retry-After（上限 MAX_DELAY_S）。"""
    if retry_after is not None:
        return min(max(0.0, float(retry_after)), MAX_DELAY_S)
    raw = BASE_DELAY_S * (2 ** (attempt - 1))
    return min(MAX_DELAY_S, raw * (0.5 + 0.5 * rng()))


def fetch_json(
    url: str,
    *,
    attempts: int = MAX_ATTEMPTS,
    opener=urllib.request.urlopen,
    sleep=time.sleep,
    rng=random.random,
    timeout: float = 20.0,
):
    """带重试的 JSON 抓取（AC-02 数据源场景）。

    重试：超时 / 连接错误 / 5xx / 429 / 返回体非 JSON；
    不重试：其余 4xx（配置/权限错误，重试无意义）。
    429 优先遵守 Retry-After；最终仍失败抛 FetchError（调用方降级沿用既有快照）。
    """
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        retry_after: float | None = None
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}
            )
            with opener(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            if status == 429:
                raw_ra = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    retry_after = float(raw_ra) if raw_ra is not None else None
                except (TypeError, ValueError):
                    retry_after = None
            elif not 500 <= status < 600:
                raise FetchError(f"HTTP {status}（不可重试）", attempts=attempt, last_error=exc) from exc
            last_exc = exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
            last_exc = exc
        except json.JSONDecodeError as exc:  # 返回体被截断/非 JSON → 视为瞬时故障
            last_exc = exc
        if attempt < attempts:
            sleep(_retry_delay(attempt, rng=rng, retry_after=retry_after))
    raise FetchError(f"重试 {attempts} 次仍失败：{last_exc!r}", attempts=attempts, last_error=last_exc)


def fetch_lpr_pages(*, attempts: int = MAX_ATTEMPTS, opener=urllib.request.urlopen, sleep=time.sleep, rng=random.random) -> tuple[list[dict], int]:
    rows: list[dict] = []
    page = 1
    pages = 1
    while page <= pages:
        doc = fetch_json(API_BASE + str(page), attempts=attempts, opener=opener, sleep=sleep, rng=rng)
        if not isinstance(doc, dict):
            raise FetchError("返回体不是 JSON 对象", attempts=attempts)
        result = doc.get("result") or {}
        if page == 1:
            pages = int(result.get("pages") or 1)
        rows.extend(result.get("data") or [])
        page += 1
    return rows, pages


def build_snapshot(rows: list[dict]) -> dict:
    series: dict[str, dict] = {}
    for r in rows:
        if r.get("LPR5Y") is None and r.get("LPR1Y") is None:
            continue
        trade_date = str(r.get("TRADE_DATE", ""))[:10]
        if len(trade_date) < 10:
            continue
        # 只取 LPR 改革（2019-08-20）起生效的报价；改革前的按日旧 LPR 仅含 1Y，不参与 5Y 口径。
        if trade_date < LPR_REFORM_DATE:
            continue
        month = trade_date[:7]
        item: dict = {"trade_date": trade_date}
        if r.get("LPR5Y") is not None:
            item["lpr_5y"] = str(Decimal(str(r["LPR5Y"])) / Decimal(100))
        if r.get("LPR1Y") is not None:
            item["lpr_1y"] = str(Decimal(str(r["LPR1Y"])) / Decimal(100))
        prev = series.get(month)
        if prev is None:
            series[month] = item
            continue
        # 同月多条（上游改版后曾出现）：优先保留含 lpr_5y 的记录；同类则保留交易日更晚的一条。
        if ("lpr_5y" in item, trade_date) > ("lpr_5y" in prev, prev["trade_date"]):
            series[month] = item
    return {
        "source": {
            "name": SOURCE_NAME,
            "url": API_BASE,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "row_count": len(rows),
            "months": len(series),
            "range": [min(series), max(series)] if series else [],
        },
        "series": dict(sorted(series.items())),
    }


def validate_snapshot(snap: dict, *, min_months: int = SNAPSHOT_MIN_MONTHS) -> None:
    """发布前校验快照完整性：不通过则抛 SnapshotRejected（绝不拿残缺数据覆盖既有快照）。"""
    series = snap.get("series") or {}
    if len(series) < min_months:
        raise SnapshotRejected(f"快照仅 {len(series)} 个月（要求 ≥ {min_months}），疑似上游返回残缺数据")
    months = sorted(series)
    y0, m0 = map(int, months[0].split("-"))
    y1, m1 = map(int, months[-1].split("-"))
    expected = {f"{y:04d}-{m:02d}" for y in range(y0, y1 + 1) for m in range(1, 13)}
    expected = {m for m in expected if months[0] <= m <= months[-1]}
    missing = sorted(expected - set(months))
    if missing:
        raise SnapshotRejected(f"快照缺月 {len(missing)} 个（如 {missing[:3]}），疑似上游漏数据")
    for month in months:
        v = (series[month] or {}).get("lpr_5y")
        if v is None:
            raise SnapshotRejected(f"{month} 缺少 lpr_5y 字段（schema 破坏）")
        d = Decimal(str(v))
        if not (Decimal("0.015") < d < Decimal("0.10")):
            raise SnapshotRejected(f"{month} 的 lpr_5y={v} 超出合理区间 (1.5%, 10%)")


def norm(k: str) -> str:
    return k.replace(".", "-")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="data/raw/legacy_params_v1.7.json")
    ap.add_argument("--snapshot", default="data/raw/eastmoney_lpr_snapshot.json")
    ap.add_argument("--out", default="data/raw/params_v1.8.json")
    ap.add_argument("--fetch", action="store_true", help="联网抓取最新 LPR 并覆盖快照（默认使用已有快照离线复现）")
    args = ap.parse_args()

    snap_path = Path(args.snapshot)
    degraded_reason: str | None = None
    if args.fetch or not snap_path.exists():
        try:
            rows, pages = fetch_lpr_pages()
            snap = build_snapshot(rows)
            validate_snapshot(snap)  # 缺月 / schema 破坏 / 数值越界 → SnapshotRejected，不覆盖
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            snap_path.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"fetched {len(rows)} rows / {pages} pages -> snapshot {snap_path}")
        except (FetchError, SnapshotRejected) as exc:
            # 降级契约（AC-02）：上游不可用或数据不可信 → 沿用既有快照，不覆盖、不中断已有产出
            if not snap_path.exists():
                print(f"ERROR: 上游不可用且本地无可用快照，无法继续：{exc}", file=sys.stderr)
                return 2
            degraded_reason = str(exc)
            print(
                f"WARN: 上游数据源不可用（{exc}），降级沿用既有快照 {snap_path}（不覆盖）；"
                "本次产出的数据版本等同于上一次成功抓取，需关注 DATA_STALE 风险",
                file=sys.stderr,
            )
            events_path = snap_path.parent / "data_source_events.jsonl"
            with events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": datetime.now(timezone.utc).isoformat(), "event": "DEGRADED_TO_EXISTING_SNAPSHOT",
                    "reason": str(exc)[:300], "snapshot": snap_path.name,
                }, ensure_ascii=False) + "\n")
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
    else:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))

    official: dict[str, Decimal] = {}
    for month, item in snap.get("series", {}).items():
        if "lpr_5y" in item:
            official[month] = Decimal(str(item["lpr_5y"]))

    base_path = Path(args.base)
    base_doc = json.loads(base_path.read_text(encoding="utf-8"))
    params = base_doc["params"]
    lpr_raw: dict = params["lpr_5y"]

    corrections: list[dict] = []
    replaced = 0
    for k in list(lpr_raw.keys()):
        month = norm(k)
        if month not in official or month < LPR_START_MONTH:
            continue
        old = Decimal(str(lpr_raw[k]))
        new = official[month]
        if old != new:
            corrections.append({"month": month, "old": str(old), "new": str(new), "source": "eastmoney_lpr"})
            lpr_raw[k] = float(new)
        replaced += 1

    out_doc = {
        "source": {
            "schema": "legacy-params-v1.1",
            "original_file": base_path.name,
            "original_sha256": base_doc.get("source", {}).get("sha256"),
            "lpr_snapshot": snap_path.name,
            "lpr_snapshot_sha256": hashlib.sha256(snap_path.read_bytes()).hexdigest(),
            "lpr_source": snap.get("source", {}),
            "lpr_rule": "2019-08 起替换为公开 5Y LPR 报价；2019-08 前保留旧版贷款基准利率口径",
            "corrections": corrections,
            "replaced_months": replaced,
            # 数据源降级标记：非空表示本次抓取失败，沿用旧快照产出（AC-02）
            "data_source_degraded": degraded_reason is not None,
            "data_source_degraded_reason": degraded_reason,
            "prepared_at": datetime.now(timezone.utc).isoformat(),
        },
        "params": params,
    }
    out = Path(args.out)
    out.write_text(json.dumps(out_doc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"replaced {replaced} months (>= {LPR_START_MONTH}), corrections={len(corrections)}")
    for c in corrections:
        print(f"  {c['month']}: {c['old']} -> {c['new']}")
    print(f"written -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())