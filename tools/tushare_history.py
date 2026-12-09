"""Download TuShare Pro history to a standalone, resumable SQLite database."""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from zoneinfo import ZoneInfo

API_URL = "https://api.tushare.pro"
FIRST_DAY = date(2020, 1, 1)
EXCHANGES = ("SSE", "SZSE", "BSE")
LIMITS = {
    "trade_cal": None,
    "stock_basic": 6000,
    "bse_mapping": 1000,
    "bak_basic": 7000,
    "daily": 6000,
    "adj_factor": None,
    "suspend_d": 5000,
    "stock_st": 1000,
    "stk_limit": 5800,
    "dividend": 2000,
}
FIELDS = {
    "stock_basic": (
        "ts_code,symbol,name,area,industry,fullname,enname,cnspell,market,exchange,"
        "curr_type,list_status,list_date,delist_date,is_hs,act_name,act_ent_type"
    ),
    "stk_limit": "trade_date,ts_code,pre_close,up_limit,down_limit,asset_type,exchange",
    "dividend": (
        "ts_code,end_date,ann_date,div_proc,stk_div,stk_bo_rate,stk_co_rate,cash_div,"
        "cash_div_tax,record_date,ex_date,pay_date,div_listdate,imp_ann_date,base_date,base_share"
    ),
}
APPLICATION_ID = 0x54534858


class TushareError(RuntimeError):
    pass


class RetryableError(TushareError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def pack(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def day_key(day: date) -> str:
    return day.strftime("%Y%m%d")


def parse_day(value: str) -> date:
    try:
        if len(value) == 8 and value.isascii() and value.isdigit():
            return datetime.strptime(value, "%Y%m%d").date()
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("日期格式为 YYYY-MM-DD 或 YYYYMMDD") from exc


def date_range(start: date, end: date) -> dict:
    return {"start_date": day_key(start), "end_date": day_key(end)}


def safe_end(now: datetime | None = None) -> date:
    china = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Shanghai"))
    if china.hour < 21 or (china.hour == 21 and china.minute < 30):
        return china.date() - timedelta(days=1)
    return china.date()


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


class TushareClient:
    def __init__(self, token: str, *, interval: float, retries: int, timeout: float) -> None:
        self._token = token
        self.interval = interval
        self.retries = retries
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect())
        self.next_call = 0.0
        self.calls = 0

    def query(self, api: str, params: dict) -> list[dict]:
        request = urllib.request.Request(
            API_URL,
            data=pack(
                {
                    "api_name": api,
                    "token": self._token,
                    "params": params,
                    "fields": FIELDS.get(api, ""),
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        for attempt in range(self.retries + 1):
            time.sleep(max(0, self.next_call - time.monotonic()))
            self.next_call = time.monotonic() + self.interval
            self.calls += 1
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    return self.parse(response.read())
            except urllib.error.HTTPError as exc:
                reason = f"HTTP {exc.code}"
                if exc.code != 429 and not 500 <= exc.code <= 599:
                    raise TushareError(reason) from None
            except (OSError, HTTPException) as exc:
                reason = type(exc).__name__
            except RetryableError as exc:
                reason = str(exc)
            if attempt < self.retries:
                delay = min(2 ** (attempt + 1), 30)
                log(f"{api} {pack(params)} {reason}，{delay} 秒后重试")
                self.next_call = max(self.next_call, time.monotonic() + delay)
        raise TushareError(f"{reason}，共尝试 {self.retries + 1} 次")

    @staticmethod
    def parse(raw: bytes) -> list[dict]:
        try:
            result = json.loads(raw)
            code = int(result["code"])
        except (TypeError, KeyError, ValueError):
            raise RetryableError("TuShare 响应格式异常") from None
        if code != 0:
            message = str(result.get("msg", "")).lower()
            if code in (40101, 40102) or any(word in message for word in ("token", "权限", "积分")):
                raise TushareError(f"TuShare 拒绝访问，错误码 {code}")
            if any(word in message for word in ("频率", "频次", "访问次数", "最多访问", "限流")):
                raise RetryableError(f"TuShare 调用受限，错误码 {code}")
            raise TushareError(f"TuShare 返回错误码 {code}")
        data = result.get("data")
        if not isinstance(data, dict):
            raise RetryableError("TuShare 响应缺少 data")
        fields, items = data.get("fields"), data.get("items")
        if (
            not isinstance(fields, list)
            or not all(isinstance(field, str) for field in fields)
            or len(set(fields)) != len(fields)
            or not isinstance(items, list)
            or (items and not fields)
            or any(not isinstance(item, list) or len(item) != len(fields) for item in items)
        ):
            raise RetryableError("TuShare 响应字段与数据行不匹配")
        return [dict(zip(fields, item)) for item in items]


class Store:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        if path.is_symlink():
            raise TushareError(f"输出文件是符号链接：{path}")
        if read_only and not path.is_file():
            raise TushareError(f"找不到下载数据库：{path}")
        if not read_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro" if read_only else path, uri=read_only, timeout=30
        )
        try:
            application_id = self.db.execute("PRAGMA application_id").fetchone()[0]
            if application_id == APPLICATION_ID:
                return
            if read_only or application_id or self.db.execute(
                "SELECT 1 FROM sqlite_schema LIMIT 1"
            ).fetchone():
                raise TushareError(f"输出位置已有其他 SQLite 数据库：{path}")
            self.db.executescript(
                f"""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS requests (
                    api_name TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    rows INTEGER NOT NULL,
                    detail TEXT,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (api_name, params_json)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS rows (
                    api_name TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    row_number INTEGER NOT NULL,
                    row_json TEXT NOT NULL,
                    PRIMARY KEY (api_name, params_json, row_number)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS gaps (
                    api_name TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    detail TEXT NOT NULL,
                    PRIMARY KEY (api_name, params_json, kind)
                ) WITHOUT ROWID;
                PRAGMA application_id = {APPLICATION_ID};
                COMMIT;
                """
            )
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.db.close()

    def cached(self, api: str, params: dict) -> tuple[str, int] | None:
        return self.db.execute(
            "SELECT status, rows FROM requests WHERE api_name = ? AND params_json = ? "
            "AND status != 'failed'",
            (api, pack(params)),
        ).fetchone()

    def read(self, api: str, params: dict) -> list[dict]:
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT row_json FROM rows WHERE api_name = ? AND params_json = ? ORDER BY row_number",
                (api, pack(params)),
            )
        ]

    def save(
        self, api: str, params: dict, status: str, rows: list[dict], detail: str | None = None
    ) -> bool:
        params_json = pack(params)
        with self.db:
            result = self.db.execute(
                """
                INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(api_name, params_json) DO UPDATE SET
                    status = excluded.status, rows = excluded.rows, detail = excluded.detail,
                    recorded_at = excluded.recorded_at
                WHERE requests.status = 'failed'
                """,
                (api, params_json, status, len(rows), detail, datetime.now(timezone.utc).isoformat()),
            )
            if result.rowcount:
                self.db.executemany(
                    "INSERT INTO rows VALUES (?, ?, ?, ?)",
                    ((api, params_json, number, pack(row)) for number, row in enumerate(rows)),
                )
            return bool(result.rowcount)

    def gap(self, api: str, params: dict, kind: str, count: int, detail: str) -> None:
        with self.db:
            self.db.execute(
                """
                INSERT INTO gaps VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(api_name, params_json, kind) DO UPDATE SET
                    count = excluded.count, detail = excluded.detail
                """,
                (api, pack(params), kind, count, detail),
            )

    def coverage(self) -> None:
        for api, status, requests, rows in self.db.execute(
            "SELECT api_name, status, COUNT(*), SUM(rows) FROM requests "
            "GROUP BY api_name, status ORDER BY api_name, status"
        ):
            print(pack({"api": api, "status": status, "requests": requests, "rows": rows}))
        for api, kind, checks, count in self.db.execute(
            "SELECT api_name, kind, COUNT(*), SUM(count) FROM gaps "
            "GROUP BY api_name, kind ORDER BY api_name, kind"
        ):
            print(pack({"api": api, "gap": kind, "checks": checks, "count": count}))


def codes(rows: list[dict]) -> set[str]:
    return {row["ts_code"] for row in rows if row.get("ts_code")}


def intersects(row: dict, start: str, end: str) -> bool:
    listed, delisted = row.get("list_date"), row.get("delist_date")
    has_listing_date = isinstance(listed, str) and len(listed) == 8 and listed.isdigit()
    has_delisting_date = isinstance(delisted, str) and len(delisted) == 8 and delisted.isdigit()
    return (not has_listing_date or listed <= end) and (not has_delisting_date or delisted >= start)


class Downloader:
    def __init__(self, client: TushareClient, store: Store, *, start: date, end: date) -> None:
        self.client = client
        self.store = store
        self.start = start
        self.end = end
        self.days: list[date] | None = None
        self.basic: list[dict] | None = None
        self.bse: list[dict] | None = None

    def fetch(self, api: str, params: dict, *, allow_limit: bool = False) -> list[dict]:
        cached = self.store.cached(api, params)
        if cached is None:
            try:
                rows = self.client.query(api, params)
                self.check_response(api, params, rows)
            except TushareError as exc:
                self.store.save(api, params, "failed", [], str(exc))
                raise TushareError(f"{api} {pack(params)}：{exc}") from None
            limit = LIMITS[api]
            status = "complete" if rows else "empty"
            if limit is not None and len(rows) >= limit:
                status = "at_limit"
            detail = f"达到或超过文档上限 {limit}" if status == "at_limit" else None
            if not self.store.save(api, params, status, rows, detail):
                rows = self.store.read(api, params)
            cached = self.store.cached(api, params)
        else:
            rows = self.store.read(api, params)
        if cached[0] == "at_limit" and not allow_limit:
            raise TushareError(f"{api} {pack(params)} 触顶，返回 {cached[1]} 行，无法确认全量")
        return rows

    @staticmethod
    def check_response(api: str, params: dict, rows: list[dict]) -> None:
        for row in rows:
            if api not in ("trade_cal", "bse_mapping") and not row.get("ts_code"):
                raise TushareError("响应行缺少 ts_code")
            if api == "stock_basic" and any(
                row.get(field) not in (None, "", params[field]) for field in ("exchange", "list_status")
            ):
                raise TushareError("响应行超出请求的交易所或上市状态")
            if "ts_code" in params and row.get("ts_code") != params["ts_code"]:
                raise TushareError("响应行超出请求的股票代码")
            if "trade_date" in params and row.get("trade_date") != params["trade_date"]:
                raise TushareError("响应行超出请求的交易日")
            if "start_date" in params and "ts_code" in params:
                if not params["start_date"] <= (row.get("trade_date") or "") <= params["end_date"]:
                    raise TushareError("响应行超出请求日期区间")

    def calendar(self) -> list[date]:
        if self.days is not None:
            return self.days
        days = []
        start = self.start
        while start <= self.end:
            end = min(start + timedelta(days=365), self.end)
            expected = {
                day_key(start + timedelta(days=offset)) for offset in range((end - start).days + 1)
            }
            calendars = []
            for exchange in EXCHANGES[:2]:
                params = {"exchange": exchange, **date_range(start, end)}
                rows = self.fetch("trade_cal", params)
                calendar = {row.get("cal_date"): str(row.get("is_open")) for row in rows}
                if (
                    calendar.keys() != expected
                    or len(rows) != len(expected)
                    or set(calendar.values()) - {"0", "1"}
                    or any(row.get("exchange") != exchange for row in rows)
                ):
                    self.store.gap("trade_cal", params, "calendar_invalid", 1, "日期或交易所不完整")
                    raise TushareError(f"trade_cal {pack(params)} 返回的日历不完整")
                calendars.append(calendar)
            if calendars[0] != calendars[1]:
                self.store.gap(
                    "trade_cal", date_range(start, end), "calendar_disagreement", 1, "沪深日历不一致"
                )
                raise TushareError(f"trade_cal {pack(date_range(start, end))} 沪深交易日历不一致")
            days.extend(parse_day(day) for day, flag in calendars[0].items() if flag == "1")
            start = end + timedelta(days=1)
        self.days = sorted(days)
        return self.days

    def stock_basic(self) -> list[dict]:
        if self.basic is None:
            self.basic = [
                row
                for exchange in EXCHANGES
                for status in ("L", "P", "D")
                for row in self.fetch("stock_basic", {"exchange": exchange, "list_status": status})
            ]
            if not self.basic:
                raise TushareError("stock_basic 的沪深京上市、暂停上市及退市查询均为空")
        return self.basic

    def mapping(self) -> list[dict]:
        if self.bse is None:
            self.bse = self.fetch("bse_mapping", {})
            self.store.gap(
                "bse_mapping", {}, "bse_history_unverified", 1,
                "官方映射未给换码生效日，各历史接口的新旧代码和退市覆盖需另行验收",
            )
        return self.bse

    def inventory(self, start: str, end: str) -> set[str]:
        known = codes([row for row in self.stock_basic() if intersects(row, start, end)])
        for row in self.mapping():
            if intersects(row, start, end):
                known.update(row[field] for field in ("o_code", "n_code") if row.get(field))
        return known

    def report_missing(self, api: str, params: dict, kind: str, missing: set[str]) -> None:
        if missing:
            self.store.gap(api, params, kind, len(missing), ", ".join(sorted(missing)[:20]))

    def per_day(self, api: str) -> None:
        for day in self.calendar():
            key = day_key(day)
            params = {"trade_date": key}
            rows = self.fetch(api, params, allow_limit=api == "stk_limit")
            resolved = rows
            if api == "stk_limit" and len(rows) >= LIMITS["stk_limit"]:
                history = self.fetch("bak_basic", params)
                seen = codes(rows)
                if len(seen) != len(rows):
                    raise TushareError(f"stk_limit {key} 触顶且单日代码有重复，无法安全补查")
                inventory = (
                    self.inventory(key, key) | codes(history) | codes(self.store.read("daily", params))
                )
                missing = inventory - seen
                self.store.gap(
                    api, params, "cap_scope_unverified", len(missing),
                    "仅补查已知 A 股候选；无法确认源端全市场覆盖",
                )
                log(f"stk_limit {key} 触顶，补查 {len(missing)} 个已知候选代码")
                resolved = rows + [
                    row
                    for code in sorted(missing)
                    for row in self.fetch(api, {"ts_code": code, **date_range(day, day)})
                ]
                self.report_missing(
                    api, params, "known_candidates_without_rows", missing - codes(resolved)
                )
            if api == "daily":
                history = codes(self.store.read("bak_basic", params))
                traded = codes(rows)
                self.report_missing(api, params, "bak_basic_without_daily", history - traded)
                if history:
                    self.report_missing(api, params, "daily_without_bak_basic", traded - history)
            if api == "bak_basic" and self.basic is not None:
                self.report_missing(
                    api, params, "bak_basic_without_reference_code", codes(rows) - self.inventory(key, key)
                )
            if api in ("adj_factor", "stk_limit"):
                traded = codes(self.store.read("daily", params))
                self.report_missing(api, params, "traded_without_rows", traded - codes(resolved))
            nullable = {
                "adj_factor": ("adj_factor",),
                "stock_st": ("type", "type_name"),
                "stk_limit": ("up_limit", "down_limit"),
            }
            if api in nullable:
                self.report_missing(
                    api,
                    params,
                    "null_source_fields",
                    {
                        row["ts_code"] for row in resolved
                        if any(row.get(field) in (None, "") for field in nullable[api])
                    },
                )

    def dividend(self) -> None:
        known = self.inventory(day_key(self.start), day_key(self.end))
        for day in self.calendar():
            params = {"trade_date": day_key(day)}
            for api in ("bak_basic", "daily"):
                known.update(codes(self.store.read(api, params)))
        for code in sorted(known):
            self.fetch("dividend", {"ts_code": code})

    def run(self, apis: set[str]) -> None:
        for api in LIMITS:
            if api not in apis:
                continue
            log(f"开始 {api}")
            if api == "trade_cal":
                self.calendar()
            elif api == "stock_basic":
                self.stock_basic()
            elif api == "bse_mapping":
                self.mapping()
            elif api == "dividend":
                self.dividend()
            else:
                self.per_day(api)
            log(f"完成请求 {api}")

    def probe(self) -> dict:
        days = self.calendar()
        if not days:
            raise TushareError("请求区间没有交易日")
        basic = self.stock_basic()
        mapping = self.mapping()
        samples = sorted({*days[:1], *days[-1:]})
        results = {
            "first_trading_day": days[0].isoformat(),
            "last_trading_day": days[-1].isoformat(),
            "stock_basic_rows": len(basic),
            "bse_mapping_rows": len(mapping),
            "samples": [],
            "delisted": [],
        }
        for day in samples:
            for api in ("bak_basic", "daily", "adj_factor", "suspend_d", "stock_st", "stk_limit"):
                params = {"trade_date": day_key(day)}
                rows = self.fetch(api, params, allow_limit=True)
                status, count = self.store.cached(api, params)
                counts = {}
                for row in rows:
                    suffix = row["ts_code"].rpartition(".")[2]
                    counts[suffix] = counts.get(suffix, 0) + 1
                results["samples"].append(
                    {"api": api, **params, "rows": count, "status": status, "suffix_counts": counts}
                )
        selected = set()
        for target in samples:
            start = max(self.start, target - timedelta(days=90))
            end = min(self.end, target + timedelta(days=90))
            candidates = [
                row for row in basic
                if row.get("list_status") == "D" and row.get("delist_date")
                and day_key(start) <= row["delist_date"] <= day_key(end)
                and intersects(row, day_key(start), day_key(end))
                and row["ts_code"] not in selected
            ]
            if not candidates:
                results["delisted"].append({"near": target.isoformat(), "status": "no_sample"})
                continue
            row = min(
                candidates,
                key=lambda item: (abs((parse_day(item["delist_date"]) - target).days), item["ts_code"]),
            )
            code = row["ts_code"]
            selected.add(code)
            params = {"ts_code": code, **date_range(start, end)}
            bars = self.fetch("daily", params, allow_limit=True)
            dividend = self.fetch("dividend", {"ts_code": code}, allow_limit=True)
            results["delisted"].append(
                {
                    "near": target.isoformat(),
                    "params": params,
                    "list_date": row.get("list_date"),
                    "delist_date": row["delist_date"],
                    "daily_rows": len(bars),
                    "dividend_rows": len(dividend),
                    "daily_status": self.store.cached("daily", params)[0],
                    "dividend_status": self.store.cached("dividend", {"ts_code": code})[0],
                }
            )
        return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立的 TuShare Pro 历史数据下载")
    parser.add_argument("--out", type=Path, default=Path("data/tushare-history"))
    parser.add_argument("--start", type=parse_day, default=FIRST_DAY)
    parser.add_argument("--end", type=parse_day, help="已发布数据的截止日，含当日")
    parser.add_argument("--apis", default=",".join(LIMITS), help="按逗号选接口，默认全部")
    parser.add_argument("--probe", action="store_true", help="分别抽查起点与近端，使用单独数据库")
    parser.add_argument("--coverage", action="store_true", help="离线列出请求和缺口汇总")
    parser.add_argument("--interval", type=float, default=1.25, help="最小请求间隔（秒）")
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    path = args.out / ("tushare_probe.sqlite" if args.probe else "tushare_history.sqlite")
    try:
        if args.coverage:
            with closing(Store(path, read_only=True)) as store:
                store.coverage()
            return 0
        apis = {value.strip() for value in args.apis.split(",") if value.strip()}
        if not apis or apis - LIMITS.keys():
            parser.error("--apis 须选择已知接口")
        if args.end is None and not args.probe:
            parser.error("下载须用 --end 指明已发布的截止日")
        end = args.end or safe_end()
        if not FIRST_DAY <= args.start <= end <= safe_end():
            parser.error("日期须从 2020-01-01 起，截止日须在北京时间发布窗口之后")
        if (
            not math.isfinite(args.interval) or args.interval < 0.5
            or not math.isfinite(args.timeout) or args.timeout <= 0
            or not 0 <= args.retries <= 8
        ):
            parser.error("--interval 至少 0.5 秒，--timeout 大于 0，--retries 为 0 到 8")
        token = os.environ.get("TUSHARE_TOKEN", "").strip()
        if not token:
            parser.error("缺少 TUSHARE_TOKEN 环境变量")
        client = TushareClient(
            token, interval=args.interval, retries=args.retries, timeout=args.timeout
        )
        with closing(Store(path)) as store:
            downloader = Downloader(client, store, start=args.start, end=end)
            if args.probe:
                print(json.dumps(downloader.probe(), ensure_ascii=False, indent=2))
            else:
                downloader.run(apis)
        log(f"HTTP 尝试 {client.calls} 次，数据库 {path}")
        return 0
    except (TushareError, OSError, sqlite3.Error) as exc:
        log(f"下载停止：{exc}")
        return 2
    except KeyboardInterrupt:
        log(f"下载中断，可按原命令续跑：{path}")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
