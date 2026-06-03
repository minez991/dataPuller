from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd
import requests


CN_TZ = ZoneInfo("Asia/Shanghai")
NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = os.getenv("NOTION_VERSION", "2022-06-28")
AKSHARE_ATTEMPTS = int(os.getenv("AKSHARE_ATTEMPTS", "4"))
AKSHARE_RETRY_SECONDS = float(os.getenv("AKSHARE_RETRY_SECONDS", "8"))


@dataclass(frozen=True)
class MarketSummary:
    trade_date: str
    title: str
    total_turnover_yi: float
    up_count: int
    down_count: int
    flat_count: int
    limit_up_count: int
    limit_down_count: int
    indexes: dict[str, dict[str, float | None]]
    updated_at: str
    data_source: str

    def note(self) -> str:
        index_text = "；".join(
            f"{name}: {item.get('latest')} ({item.get('pct_chg')}%)"
            for name, item in self.indexes.items()
        )
        return (
            f"数据源 {self.data_source}；"
            f"成交额 {self.total_turnover_yi:.2f} 亿元；"
            f"上涨 {self.up_count}，下跌 {self.down_count}，平盘 {self.flat_count}；"
            f"涨停 {self.limit_up_count}，跌停 {self.limit_down_count}；"
            f"{index_text}"
        )


@dataclass(frozen=True)
class RunContext:
    tushare_pro: object | None
    trade_dates: set[str] | None
    tushare_batch: dict | None


class NotionClient:
    def __init__(self, token: str) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Notion-Version": NOTION_VERSION,
            }
        )

    def request(self, method: str, path: str, **kwargs) -> dict:
        response = self.session.request(
            method, f"{NOTION_API_BASE}{path}", timeout=30, **kwargs
        )
        if response.status_code >= 400:
            raise RuntimeError(
                f"Notion API failed: {response.status_code} {response.text}"
            )
        return response.json()

    def retrieve_database(self, database_id: str) -> dict:
        return self.request("GET", f"/databases/{database_id}")

    def query_database(self, database_id: str, payload: dict) -> dict:
        return self.request("POST", f"/databases/{database_id}/query", json=payload)

    def create_page(self, database_id: str, properties: dict) -> dict:
        return self.request(
            "POST",
            "/pages",
            json={"parent": {"database_id": database_id}, "properties": properties},
        )

    def update_page(self, page_id: str, properties: dict) -> dict:
        return self.request("PATCH", f"/pages/{page_id}", json={"properties": properties})


def parse_date(raw: str) -> datetime:
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            pass
    raise ValueError(f"Invalid date {raw!r}; use YYYYMMDD or YYYY-MM-DD")


def target_dates() -> list[datetime]:
    raw = os.getenv("TARGET_DATE", "").strip()
    if not raw:
        return [datetime.now(CN_TZ)]

    tokens = re.findall(r"\d{4}-\d{2}-\d{2}|\d{8}", raw)
    if len(tokens) == 1:
        return [parse_date(tokens[0])]
    if len(tokens) != 2:
        raise ValueError(
            "TARGET_DATE must be a single date or range, e.g. "
            "20260603 or 20260601-20260604"
        )

    start = parse_date(tokens[0])
    end = parse_date(tokens[1])
    if start > end:
        raise ValueError("TARGET_DATE range start must be before or equal to end")

    days: list[datetime] = []
    current = start
    while current <= end:
        days.append(current)
        current += timedelta(days=1)
    return days


def retry_akshare(label: str, func, *args, attempts: int = AKSHARE_ATTEMPTS, **kwargs):
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if attempt == attempts:
                break
            delay = AKSHARE_RETRY_SECONDS * attempt
            print(
                f"{label} failed on attempt {attempt}/{attempts}: {exc}; "
                f"retrying in {delay:.0f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise RuntimeError(f"{label} failed after {attempts} attempts") from last_exc


def retry_tushare(label: str, func, *args, attempts: int = 3, **kwargs):
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if attempt == attempts:
                break
            delay = 5 * attempt
            print(
                f"{label} failed on attempt {attempt}/{attempts}: {exc}; "
                f"retrying in {delay}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise RuntimeError(f"{label} failed after {attempts} attempts") from last_exc


def load_akshare_trade_dates() -> set[str] | None:
    try:
        calendar = retry_akshare("trade calendar", ak.tool_trade_date_hist_sina)
    except Exception as exc:
        print(f"Failed to fetch trade calendar: {exc}; continuing anyway", file=sys.stderr)
        return None

    if calendar is None or calendar.empty:
        return None
    first_column = calendar.columns[0]
    trade_dates = pd.to_datetime(calendar[first_column], errors="coerce").dt.strftime(
        "%Y-%m-%d"
    )
    return set(trade_dates.dropna())


def load_tushare_trade_dates(pro, start: datetime, end: datetime) -> set[str] | None:
    try:
        calendar = retry_tushare(
            "Tushare trade_cal",
            pro.trade_cal,
            exchange="SSE",
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
            is_open="1",
            fields="cal_date,is_open",
        )
    except Exception as exc:
        print(f"Failed to fetch Tushare trade calendar: {exc}", file=sys.stderr)
        return None

    if calendar is None or calendar.empty:
        return None
    return set(
        pd.to_datetime(calendar["cal_date"], errors="coerce")
        .dt.strftime("%Y-%m-%d")
        .dropna()
    )


def is_trade_day(day: datetime, trade_dates: set[str] | None) -> bool:
    if trade_dates is None:
        return True
    return day.strftime("%Y-%m-%d") in trade_dates


def numeric_series(df: pd.DataFrame, column: str) -> pd.Series:
    return pd.to_numeric(df[column], errors="coerce")


def fetch_pool_count(func_name: str, date_yyyymmdd: str) -> int:
    func = getattr(ak, func_name, None)
    if func is None:
        print(f"AKShare missing {func_name}; returning 0", file=sys.stderr)
        return 0
    try:
        df = retry_akshare(func_name, func, date=date_yyyymmdd, attempts=2)
        return 0 if df is None else len(df)
    except Exception as exc:
        print(f"Failed to fetch {func_name}: {exc}; returning 0", file=sys.stderr)
        return 0


def fetch_akshare_limit_counts(date_yyyymmdd: str) -> tuple[int, int] | None:
    try:
        up_df = retry_akshare(
            f"AKShare limit-up pool {date_yyyymmdd}",
            ak.stock_zt_pool_em,
            date=date_yyyymmdd,
            attempts=2,
        )
        down_df = retry_akshare(
            f"AKShare limit-down pool {date_yyyymmdd}",
            ak.stock_zt_pool_dtgc_em,
            date=date_yyyymmdd,
            attempts=2,
        )
    except Exception as exc:
        print(
            f"Failed to fetch AKShare limit pools for {date_yyyymmdd}: {exc}",
            file=sys.stderr,
        )
        return None
    return (0 if up_df is None else len(up_df), 0 if down_df is None else len(down_df))


def fetch_indexes() -> dict[str, dict[str, float | None]]:
    targets = ["上证指数", "深证成指", "创业板指"]
    try:
        df = retry_akshare(
            "index spot data", ak.stock_zh_index_spot_em, symbol="沪深重要指数"
        )
    except Exception as exc:
        print(f"Failed to fetch index data: {exc}; returning empty indexes", file=sys.stderr)
        return {name: {"latest": None, "pct_chg": None} for name in targets}

    result: dict[str, dict[str, float | None]] = {}
    for name in targets:
        row = df[df["名称"].astype(str) == name]
        if row.empty:
            result[name] = {"latest": None, "pct_chg": None}
            continue
        first = row.iloc[0]
        result[name] = {
            "latest": to_float(first.get("最新价")),
            "pct_chg": to_float(first.get("涨跌幅")),
        }
    return result


def tushare_pro():
    token = os.getenv("TUSHARE_TOKEN", "").strip()
    if not token:
        return None
    try:
        import tushare as ts
    except ImportError as exc:
        raise RuntimeError("TUSHARE_TOKEN is set but tushare is not installed") from exc
    ts.set_token(token)
    return ts.pro_api()


def prepare_tushare_batch(
    pro, days: list[datetime], trade_dates: set[str] | None = None
) -> dict:
    start = min(days).strftime("%Y%m%d")
    end = max(days).strftime("%Y%m%d")
    batch: dict = {"daily": {}, "limits": {}, "indexes": {}}

    target_days = [
        day
        for day in days
        if trade_dates is None or day.strftime("%Y-%m-%d") in trade_dates
    ]
    for day in target_days:
        date_yyyymmdd = day.strftime("%Y%m%d")
        daily = retry_tushare(
            f"Tushare daily {date_yyyymmdd}",
            pro.daily,
            trade_date=date_yyyymmdd,
            fields="ts_code,trade_date,close,pre_close,pct_chg,amount",
        )
        if daily is not None and not daily.empty:
            batch["daily"][date_yyyymmdd] = daily.copy()

    targets = {
        "上证指数": "000001.SH",
        "深证成指": "399001.SZ",
        "创业板指": "399006.SZ",
    }
    for name, ts_code in targets.items():
        try:
            df = retry_tushare(
                f"Tushare index_daily range {ts_code}",
                pro.index_daily,
                ts_code=ts_code,
                start_date=start,
                end_date=end,
                fields="ts_code,trade_date,close,pct_chg",
            )
        except Exception as exc:
            print(f"Failed to fetch Tushare index range {ts_code}: {exc}", file=sys.stderr)
            continue
        if df is None or df.empty:
            continue
        for trade_date, frame in df.groupby("trade_date"):
            batch["indexes"].setdefault(str(trade_date), {})[name] = frame.iloc[0]

    return batch


def fetch_tushare_indexes(
    pro, date_yyyymmdd: str, batch: dict | None = None
) -> dict[str, dict[str, float | None]]:
    targets = {
        "上证指数": "000001.SH",
        "深证成指": "399001.SZ",
        "创业板指": "399006.SZ",
    }
    result: dict[str, dict[str, float | None]] = {}
    for name, ts_code in targets.items():
        cached = (batch or {}).get("indexes", {}).get(date_yyyymmdd, {}).get(name)
        if cached is not None:
            result[name] = {
                "latest": to_float(cached.get("close")),
                "pct_chg": to_float(cached.get("pct_chg")),
            }
            continue
        try:
            df = retry_tushare(
                f"Tushare index_daily {ts_code}",
                pro.index_daily,
                ts_code=ts_code,
                trade_date=date_yyyymmdd,
                fields="ts_code,trade_date,close,pct_chg",
            )
        except Exception as exc:
            print(f"Failed to fetch Tushare index {ts_code}: {exc}", file=sys.stderr)
            result[name] = {"latest": None, "pct_chg": None}
            continue
        if df is None or df.empty:
            result[name] = {"latest": None, "pct_chg": None}
            continue
        first = df.iloc[0]
        result[name] = {
            "latest": to_float(first.get("close")),
            "pct_chg": to_float(first.get("pct_chg")),
        }
    return result


def fetch_tushare_summary(
    day: datetime, pro=None, batch: dict | None = None
) -> MarketSummary | None:
    pro = pro or tushare_pro()
    if pro is None:
        return None

    trade_date = day.strftime("%Y-%m-%d")
    date_yyyymmdd = day.strftime("%Y%m%d")

    daily = (batch or {}).get("daily", {}).get(date_yyyymmdd)
    if daily is None:
        daily = retry_tushare(
            "Tushare daily",
            pro.daily,
            trade_date=date_yyyymmdd,
            fields="ts_code,trade_date,close,pre_close,pct_chg,amount",
        )
    if daily is None or daily.empty:
        raise RuntimeError(f"Tushare daily returned no rows for {date_yyyymmdd}")

    pct_chg = numeric_series(daily, "pct_chg")
    turnover = numeric_series(daily, "amount").fillna(0)
    close = numeric_series(daily, "close")

    limit_counts = fetch_akshare_limit_counts(date_yyyymmdd)
    if limit_counts is None:
        limit_up_count = 0
        limit_down_count = 0
        try:
            limits = (batch or {}).get("limits", {}).get(date_yyyymmdd)
            if limits is None:
                limits = retry_tushare(
                    "Tushare stk_limit",
                    pro.stk_limit,
                    trade_date=date_yyyymmdd,
                    fields="ts_code,trade_date,up_limit,down_limit",
                )
            if limits is not None and not limits.empty:
                merged = daily[["ts_code", "close"]].merge(limits, on="ts_code", how="left")
                merged_close = numeric_series(merged, "close")
                up_limit = numeric_series(merged, "up_limit")
                down_limit = numeric_series(merged, "down_limit")
                limit_up_count = int((merged_close.round(3) >= up_limit.round(3)).sum())
                limit_down_count = int((merged_close.round(3) <= down_limit.round(3)).sum())
        except Exception as exc:
            print(f"Failed to calculate Tushare limit counts: {exc}", file=sys.stderr)
    else:
        limit_up_count, limit_down_count = limit_counts

    return MarketSummary(
        trade_date=trade_date,
        title=f"A股市场 {trade_date}",
        total_turnover_yi=round(float(turnover.sum()) / 100_000, 2),
        up_count=int((pct_chg > 0).sum()),
        down_count=int((pct_chg < 0).sum()),
        flat_count=int(((pct_chg == 0) | (close == 0)).sum()),
        limit_up_count=limit_up_count,
        limit_down_count=limit_down_count,
        indexes=fetch_tushare_indexes(pro, date_yyyymmdd, batch),
        updated_at=datetime.now(CN_TZ).isoformat(),
        data_source="Tushare",
    )


def to_float(value) -> float | None:
    if pd.isna(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_market_summary(day: datetime, context: RunContext) -> MarketSummary:
    if context.tushare_pro is not None:
        try:
            return fetch_tushare_summary(
                day, context.tushare_pro, context.tushare_batch
            )  # type: ignore[return-value]
        except Exception as exc:
            if day.strftime("%Y-%m-%d") != datetime.now(CN_TZ).strftime("%Y-%m-%d"):
                raise RuntimeError(
                    "Historical backfill requires Tushare data; refusing to use "
                    f"AKShare realtime data for {day.strftime('%Y-%m-%d')}"
                ) from exc
            print(f"Tushare fetch failed; falling back to AKShare: {exc}", file=sys.stderr)
    elif day.strftime("%Y-%m-%d") != datetime.now(CN_TZ).strftime("%Y-%m-%d"):
        raise RuntimeError(
            "Historical backfill requires TUSHARE_TOKEN because AKShare spot data "
            "is realtime-only in this workflow."
        )

    spot_df = retry_akshare("A-share spot data", ak.stock_zh_a_spot_em)
    pct_chg = numeric_series(spot_df, "涨跌幅")
    turnover = numeric_series(spot_df, "成交额").fillna(0)

    trade_date = day.strftime("%Y-%m-%d")
    date_yyyymmdd = day.strftime("%Y%m%d")

    return MarketSummary(
        trade_date=trade_date,
        title=f"A股市场 {trade_date}",
        total_turnover_yi=round(float(turnover.sum()) / 100_000_000, 2),
        up_count=int((pct_chg > 0).sum()),
        down_count=int((pct_chg < 0).sum()),
        flat_count=int((pct_chg == 0).sum()),
        limit_up_count=fetch_pool_count("stock_zt_pool_em", date_yyyymmdd),
        limit_down_count=fetch_pool_count("stock_zt_pool_dtgc_em", date_yyyymmdd),
        indexes=fetch_indexes(),
        updated_at=datetime.now(CN_TZ).isoformat(),
        data_source="AKShare",
    )


def find_property(properties: dict, names: list[str], prop_type: str | None = None) -> str | None:
    for name in names:
        prop = properties.get(name)
        if prop and (prop_type is None or prop.get("type") == prop_type):
            return name
    for name, prop in properties.items():
        if prop_type and prop.get("type") == prop_type:
            return name
    return None


def notion_value(prop_type: str, value):
    if prop_type == "title":
        return {"title": [{"text": {"content": str(value)}}]}
    if prop_type == "rich_text":
        return {"rich_text": [{"text": {"content": str(value)}}]}
    if prop_type == "number":
        if value is None:
            return {"number": None}
        try:
            return {"number": float(value)}
        except (TypeError, ValueError):
            return None
    if prop_type == "date":
        return {"date": {"start": str(value)}}
    return None


def build_properties(db_properties: dict, summary: MarketSummary) -> dict:
    values = {
        "日期": summary.trade_date,
        "Date": summary.trade_date,
        "交易日": summary.trade_date,
        "成交额(亿元)": summary.total_turnover_yi,
        "总成交额(亿元)": summary.total_turnover_yi,
        "上涨家数": summary.up_count,
        "下跌家数": summary.down_count,
        "平盘家数": summary.flat_count,
        "涨停家数": summary.limit_up_count,
        "跌停家数": summary.limit_down_count,
        "上证指数": summary.indexes["上证指数"]["latest"],
        "上证涨跌幅": summary.indexes["上证指数"]["pct_chg"],
        "深证成指": summary.indexes["深证成指"]["latest"],
        "深证涨跌幅": summary.indexes["深证成指"]["pct_chg"],
        "创业板指": summary.indexes["创业板指"]["latest"],
        "创业板涨跌幅": summary.indexes["创业板指"]["pct_chg"],
        "备注": summary.note(),
        "摘要": summary.note(),
        "更新时间": summary.updated_at,
        "数据源": summary.data_source,
        "Data Source": summary.data_source,
    }

    payload: dict = {}
    title_prop = find_property(db_properties, ["名称", "Name", "标题"], "title")
    if title_prop:
        payload[title_prop] = notion_value("title", summary.title)

    for name, value in values.items():
        prop = db_properties.get(name)
        if not prop:
            continue
        converted = notion_value(prop["type"], value)
        if converted is not None:
            payload[name] = converted
        else:
            print(
                f"Skipped Notion property {name!r}: cannot write value to "
                f"{prop['type']} property",
                file=sys.stderr,
            )
    return payload


def find_existing_page(
    notion: NotionClient, database_id: str, db_properties: dict, summary: MarketSummary
) -> str | None:
    date_prop = find_property(db_properties, ["日期", "Date", "交易日"], "date")
    if date_prop:
        result = notion.query_database(
            database_id,
            {
                "filter": {
                    "property": date_prop,
                    "date": {"equals": summary.trade_date},
                },
                "page_size": 1,
            },
        )
        if result.get("results"):
            return result["results"][0]["id"]

    title_prop = find_property(db_properties, ["名称", "Name", "标题"], "title")
    if title_prop:
        result = notion.query_database(
            database_id,
            {
                "filter": {
                    "property": title_prop,
                    "title": {"equals": summary.title},
                },
                "page_size": 1,
            },
        )
        if result.get("results"):
            return result["results"][0]["id"]
    return None


def sync_summary(
    notion: NotionClient,
    database_id: str,
    db_properties: dict,
    summary: MarketSummary,
) -> None:
    print(json.dumps(summary.__dict__, ensure_ascii=False, indent=2))

    properties = build_properties(db_properties, summary)
    if not properties:
        raise RuntimeError("No matching Notion properties found to update.")

    page_id = find_existing_page(notion, database_id, db_properties, summary)
    if page_id:
        notion.update_page(page_id, properties)
        print(f"Updated Notion page for {summary.trade_date}: {page_id}")
    else:
        page = notion.create_page(database_id, properties)
        print(f"Created Notion page for {summary.trade_date}: {page['id']}")


def build_run_context(days: list[datetime]) -> RunContext:
    pro = tushare_pro()
    trade_dates: set[str] | None = None
    batch: dict | None = None

    if pro is not None:
        trade_dates = load_tushare_trade_dates(pro, min(days), max(days))
        try:
            batch = prepare_tushare_batch(pro, days, trade_dates)
            if trade_dates is None and batch.get("daily"):
                trade_dates = {
                    datetime.strptime(date, "%Y%m%d").strftime("%Y-%m-%d")
                    for date in batch["daily"]
                }
        except Exception as exc:
            print(
                f"Failed to prepare Tushare batch data; will fetch per day: {exc}",
                file=sys.stderr,
            )
    else:
        trade_dates = load_akshare_trade_dates()

    return RunContext(tushare_pro=pro, trade_dates=trade_dates, tushare_batch=batch)


def main() -> None:
    token = os.environ["NOTION_TOKEN"]
    database_id = os.environ["NOTION_DATABASE_ID"]
    days = target_dates()
    context = build_run_context(days)

    notion = NotionClient(token)
    database = notion.retrieve_database(database_id)
    db_properties = database.get("properties", {})
    if not db_properties:
        raise RuntimeError(
            "No database properties found. Use a single-source Notion database with "
            "NOTION_VERSION=2022-06-28, or adapt this script to the new data source API."
        )

    processed = 0
    skipped = 0
    for day in days:
        if not is_trade_day(day, context.trade_dates):
            skipped += 1
            print(f"{day.strftime('%Y-%m-%d')} is not an A-share trade day; skipped.")
            continue

        summary = fetch_market_summary(day, context)
        sync_summary(notion, database_id, db_properties, summary)
        processed += 1

    print(f"Done. Processed {processed} trade day(s), skipped {skipped} day(s).")


if __name__ == "__main__":
    main()
