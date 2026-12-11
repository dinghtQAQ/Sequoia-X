"""Bridge persisted TuShare observations to the project's FLAG signal/replay contract."""

import json
import os
import sqlite3
from collections import Counter, defaultdict
from datetime import date
from functools import cache
from math import isfinite
from pathlib import Path
from types import SimpleNamespace

from sequoia_x.research.dataset import (
    CorporateAction,
    DailyBar,
    DatasetManifest,
    DatasetSnapshot,
    SecurityState,
)
from sequoia_x.research.flag import _segment_conditions
from sequoia_x.research.replay import Signal, signal_segments

DATA_DIR = Path(os.environ.get("SEQUOIA_MARKET_DIR", Path(__file__).resolve().parent))
OUT = Path(os.environ.get("SEQUOIA_OUT_DIR", DATA_DIR))
RANK = "flag_consolidation_10d_asc"
DAY_START, DAY_END = "20200101", "20261210"


@cache
def as_date(value):
    return date.fromisoformat(value) if value else None


def log(*args):
    print(*args, flush=True)


def write_json(name, data, out_dir=None):
    path = Path(out_dir or OUT) / name
    tmp = path.with_suffix(".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2, default=str) + "\n"
    )
    tmp.replace(path)


def valid_price(value):
    return isinstance(value, (int, float)) and isfinite(value) and value > 0


def unique(rows, label):
    values = {}
    for key, *items in rows:
        value = tuple(items)
        if key in values and values[key] != value:
            raise ValueError(f"Conflicting {label} rows for {key}: {values[key]}, {value}")
        values[key] = value
    return values


class SignalMarket:
    """Per-symbol view with the same inputs that signal_segments reads in DatasetSnapshot."""

    def __init__(self, calendar, bars, suspensions, listing):
        self.calendar = calendar
        self.manifest = SimpleNamespace(indicator_price_basis="raw_as_of")
        self.bars = bars
        self.suspensions = suspensions
        self.start, self.end = listing

    def bars_as_of(self, through, *, symbol):
        return self.bars

    def state_at(self, symbol, session):
        return SimpleNamespace(
            listed=self.start <= session <= self.end, suspended=session in self.suspensions
        )


class MarketInput:
    def __init__(self, data_dir=None, market_db=None, out_dir=None, start=None, end=None):
        if data_dir is None and market_db is None:
            raise ValueError("须提供 data_dir 或 market_db")
        self.market_db = (
            Path(market_db if market_db is not None else Path(data_dir) / "market.sqlite")
            .expanduser()
            .resolve()
        )
        if not self.market_db.is_file():
            raise FileNotFoundError(f"找不到行情数据库：{self.market_db}")
        self.data_dir = (
            Path(data_dir).expanduser().resolve() if data_dir is not None else self.market_db.parent
        )
        self.out_dir = Path(out_dir or OUT)

        def key(value):
            return (
                value.strftime("%Y%m%d") if isinstance(value, date) else str(value).replace("-", "")
            )

        self.start_key = key(start or DAY_START)
        self.end_key = key(end or DAY_END)
        self.db = sqlite3.connect(self.market_db.as_uri() + "?mode=ro", uri=True)
        calendars = {
            exchange: unique(
                self.db.execute(
                    "SELECT cal_date,is_open FROM calendar WHERE exchange=?", (exchange,)
                ),
                exchange,
            )
            for exchange in ("SSE", "SZSE")
        }
        assert calendars["SSE"] == calendars["SZSE"]
        self.calendar_keys = tuple(
            day
            for day, flag in sorted(calendars["SSE"].items())
            if flag[0] == 1 and self.start_key <= day <= self.end_key
        )
        self.calendar = tuple(map(as_date, self.calendar_keys))
        assert self.calendar_keys and self.calendar_keys[-1] == self.end_key
        self.universe = {}
        for code, listed, delisted in self.db.execute(
            "SELECT ts_code,list_date,delist_date "
            "FROM basics WHERE market='主板' AND list_date IS NOT NULL "
            "AND list_date<=? AND (delist_date IS NULL OR delist_date>=?)",
            (self.end_key, self.start_key),
        ):
            dates = (as_date(listed), as_date(delisted) if delisted else self.calendar[-1])
            if code in self.universe and self.universe[code] != dates:
                raise ValueError(f"Conflicting stock basic listing records for {code}")
            self.universe[code] = dates
        self.universe = dict(sorted(self.universe.items()))
        self.gaps = Counter()

    def bars_and_suspension(self, code, *, keep_models):
        listing = self.universe[code]
        daily = unique(
            self.db.execute(
                "SELECT trade_date,open,high,low,close,pre_close,vol FROM daily WHERE ts_code=?",
                (code,),
            ),
            code + ":daily",
        )
        suspension = {
            as_date(day)
            for (day,) in self.db.execute(
                "SELECT DISTINCT trade_date FROM suspend WHERE ts_code=? AND suspend_type='S'",
                (code,),
            )
            if day not in daily or not daily[day][-1]
        }
        bars = []
        for day, (opening, high, low, close, pre_close, volume) in sorted(daily.items()):
            current = as_date(day)
            if not self.start_key <= day <= self.end_key:
                continue
            if not listing[0] <= current <= listing[1]:
                continue
            opening = opening if valid_price(opening) else None
            normalized = volume * 100 if isinstance(volume, (int, float)) else None
            if normalized is not None and (not isfinite(normalized) or normalized < 0):
                normalized = None
            if (
                opening is None
                or normalized is None
                or not all(valid_price(value) for value in (high, low, close))
                or not low <= min(opening, close) <= max(opening, close) <= high
            ):
                # 开盘价独立保留，盘中撮合与收盘策略仍看到日线缺口。
                high = low = close = None
            if current in suspension:
                status = "suspended"
            elif opening is None or normalized is None:
                status = "anomalous"
            else:
                status = "trading"
            values = dict(
                date=current,
                available_on=current,
                open=opening,
                high=high,
                low=low,
                close=close,
                volume=normalized,
                status=status,
                indicator_available_on=None,
                price_basis="raw",
            )
            bars.append(
                DailyBar(symbol=code[:6], **values) if keep_models else SimpleNamespace(**values)
            )
        return bars, suspension, daily

    def scan(self):
        signals = []
        coverage = Counter()
        for number, (code, listing) in enumerate(self.universe.items(), 1):
            bars, suspension, _ = self.bars_and_suspension(code, keep_models=False)
            scope = SignalMarket(self.calendar, bars, suspension, listing)
            conditions = {}
            for frame in signal_segments(scope, code[:6], self.calendar[-1]):
                conditions.update(_segment_conditions(frame))
            episode = None
            for condition in conditions.values():
                coverage[(str(condition.date.year), condition.status)] += 1
                if condition.formed:
                    episode = episode or f"flag:{code[:6]}:{condition.date}"
                    signals.append(
                        Signal(
                            symbol=code[:6],
                            signal_date=condition.date,
                            strategy="flag",
                            features=condition.features,
                            episode_id=episode,
                        )
                    )
                elif condition.formed is False:
                    episode = None
            if number % 200 == 0:
                log("scan", number, len(self.universe), "signals", len(signals))
        signals.sort(key=lambda s: (s.signal_date, s.symbol))
        write_json(
            "scan.json",
            {
                "signals": [s.model_dump(mode="json") for s in signals],
                "coverage": [
                    {"year": y, "status": s, "count": n} for (y, s), n in sorted(coverage.items())
                ],
            },
            out_dir=self.out_dir,
        )
        return tuple(signals)

    def snapshot(self, signals):
        symbols = tuple(sorted({s.symbol for s in signals}))
        bars, states, actions, action_gaps = [], [], [], []
        for symbol in symbols:
            code = symbol + ".SH"
            listing = self.universe[code]
            symbol_bars, suspension, daily = self.bars_and_suspension(code, keep_models=True)
            bars.extend(symbol_bars)
            limits = unique(
                self.db.execute(
                    "SELECT trade_date,pre_close,up_limit,down_limit FROM limits WHERE ts_code=?",
                    (code,),
                ),
                code + ":limits",
            )
            st = {
                session
                for (session,) in self.db.execute(
                    "SELECT DISTINCT trade_date FROM st WHERE ts_code=?", (code,)
                )
            }
            factors = unique(
                self.db.execute(
                    "SELECT trade_date,adj_factor FROM factors WHERE ts_code=?", (code,)
                ),
                code + ":factors",
            )
            dividends = self.db.execute(
                "SELECT DISTINCT ex_date,imp_ann_date,pay_date,record_date,div_listdate,"
                "cash_div,cash_div_tax,stk_div,stk_bo_rate,stk_co_rate,div_proc FROM dividends "
                "WHERE ts_code=? AND div_proc='实施' AND ex_date<=? ORDER BY ex_date",
                (code, self.end_key),
            ).fetchall()
            by_ex = defaultdict(list)
            for row in dividends:
                by_ex[row[0]].append(row)
            good_actions = set()
            for ex, records in by_ex.items():
                data = {tuple(record[1:]) for record in records}
                if len(data) != 1:
                    action_gaps.append((symbol, ex, "ambiguous_implemented_dividend"))
                    continue
                (
                    announcement,
                    pay,
                    record_date,
                    shares_list,
                    cash,
                    gross,
                    shares,
                    bonus,
                    capital,
                    _,
                ) = next(iter(data))
                tax = max(0, (gross or 0) - (cash or 0))
                net = cash or 0
                share_rate = shares if shares is not None else (bonus or 0) + (capital or 0)
                if not announcement or (net or tax) and (not pay or pay < ex):
                    action_gaps.append((symbol, ex, "missing_implementation_or_payment_date"))
                    continue
                if net or tax or share_rate:
                    actions.append(
                        CorporateAction(
                            symbol=symbol,
                            ex_date=as_date(ex),
                            available_on=as_date(announcement),
                            cash_per_share=net,
                            withholding_tax_per_share=tax,
                            share_multiplier=1 + share_rate,
                            share_available_on=(
                                as_date(shares_list)
                                if share_rate and shares_list
                                else None
                            ),
                            pay_date=as_date(pay),
                        )
                    )
                    good_actions.add(ex)
            previous_factor = None
            for session_key, current in zip(self.calendar_keys, self.calendar):
                listed = listing[0] <= current <= listing[1]
                pre, up, down = limits.get(session_key, (None, None, None))
                active = session_key in daily and current not in suspension
                bounded = (
                    pre is not None
                    and up is not None
                    and down is not None
                    and 0 < down < pre < up
                    and 0.35 * pre < down
                    and up < 1.65 * pre
                )
                if listed and active and not bounded:
                    self.gaps[(current.year, "active_unknown_price_limits")] += 1
                (factor,) = factors.get(session_key, (None,))
                if listed and active and not factor:
                    self.gaps[(current.year, "active_missing_adjustment_factor")] += 1
                if factor:
                    if (
                        previous_factor
                        and abs(factor / previous_factor - 1) > 0.0001
                        and session_key not in good_actions
                    ):
                        action_gaps.append(
                            (symbol, session_key, "factor_changed_without_reconciled_dividend")
                        )
                    previous_factor = factor
                if listed and not active and current not in suspension:
                    self.gaps[(current.year, "listed_missing_bar_without_suspension")] += 1
                states.append(
                    SecurityState(
                        symbol=symbol,
                        effective_date=current,
                        available_on=current,
                        listed=listed,
                        suspended=current in suspension,
                        is_st=session_key in st,
                        board="SSE_MAIN",
                        limit_rule="bounded" if bounded else "unknown",
                        limit_up=up if bounded else None,
                        limit_down=down if bounded else None,
                    )
                )
        write_json("corporate_action_gaps.json", sorted(set(action_gaps)), out_dir=self.out_dir)
        snapshot = DatasetSnapshot(
            manifest=DatasetManifest(
                source=(
                    "TuShare Pro local receipt DB; SSE main-board historical "
                    "listing dates; staged subset for replay"
                ),
                source_version="tushare-20200101-to-20261210-normalized-v1",
                universe_id="SSE_MAIN-tushare-listed-and-delisted-2020-2026",
                symbols=symbols,
                start=self.calendar[0],
                end=self.calendar[-1],
                as_of=self.calendar[-1],
                evidence_kind="observed",
                calendar_complete=True,
                indicator_price_basis="raw_as_of",
            ),
            calendar=self.calendar,
            bars=tuple(bars),
            states=tuple(states),
            actions=tuple(actions),
        )
        log("snapshot", len(symbols), len(bars), len(states), len(actions))
        return snapshot

    def coverage(self):
        audits = []
        for api, year, status, days, n in self.db.execute(
            "SELECT api_name,substr(json_extract(params_json,"
            "'$.trade_date'),1,4),status,count(*),sum(rows) FROM receipts "
            "WHERE json_extract(params_json,"
            "'$.trade_date') IS NOT NULL GROUP BY 1,2,3 ORDER BY 1,2,3"
        ):
            audits.append(dict(api=api, year=year, status=status, session_requests=days, rows=n))
        receipts = {
            api: dict(status=status, rows=rows, recorded_at=at)
            for api, status, rows, at in self.db.execute(
                "SELECT api_name,status,rows,recorded_at FROM receipts WHERE params_json=?",
                (json.dumps({"trade_date": self.end_key}, separators=(",", ":")),),
            )
        }
        last = self.calendar[-1]
        expected = {code for code, (first, end) in self.universe.items() if first <= last <= end}
        daily = {
            code: prices
            for code, *prices in self.db.execute(
                "SELECT ts_code,open,high,low,close,vol FROM daily WHERE trade_date=?",
                (self.end_key,),
            )
        }
        valid = {
            code
            for code, (open_, high, low, close, vol) in daily.items()
            if all(
                isinstance(v, (int, float)) and isfinite(v) and v > 0
                for v in (open_, high, low, close, vol)
            )
            and low <= min(open_, close) <= max(open_, close) <= high
        }
        suspended = {
            code
            for (code,) in self.db.execute(
                "SELECT DISTINCT ts_code FROM suspend WHERE trade_date=? AND suspend_type='S'",
                (self.end_key,),
            )
        }
        references = {
            code
            for (code,) in self.db.execute(
                "SELECT DISTINCT ts_code FROM reference WHERE trade_date=?", (self.end_key,)
            )
        }
        output = {
            "calendar_first": self.calendar[0],
            "calendar_last": last,
            "calendar_count": len(self.calendar),
            "calendar_by_year": Counter(str(day.year) for day in self.calendar),
            "sse_main_universe_period_symbols": len(self.universe),
            "delisted_by_cutoff_count": sum(end < last for _, end in self.universe.values()),
            "market_requests_by_api_year": [row for row in audits if row],
            "cutoff_source_receipts": receipts,
            "cutoff_expected_listed": len(expected),
            "cutoff_source_raw_rows_main_prefix": len(daily),
            "cutoff_valid_listed_raw_days": len(valid & expected),
            "cutoff_listed_raw_missing_or_invalid_and_suspended": sorted(
                (expected - valid) & suspended
            ),
            "cutoff_listed_raw_missing_or_invalid_unexplained": sorted(
                expected - valid - suspended
            ),
            "cutoff_reference_main_without_daily": sorted(references - valid),
            "cutoff_daily_main_without_reference": sorted(valid - references),
            "signal_symbol_gaps": [
                {"year": y, "kind": k, "count": n} for (y, k), n in sorted(self.gaps.items())
            ],
        }
        write_json("coverage.json", output, out_dir=self.out_dir)
        log(
            "cutoff receipts",
            receipts.get("daily"),
            "unexplained",
            output["cutoff_listed_raw_missing_or_invalid_unexplained"],
        )
        return output
