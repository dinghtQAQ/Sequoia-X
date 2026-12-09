import io
import json
import sqlite3
import urllib.error
from contextlib import closing
from datetime import date, datetime, timezone

import pytest

from tools import tushare_history as tool

START = date(2020, 1, 1)
END = date(2020, 1, 3)


class FakeClient:
    def __init__(self):
        self.calls = 0
        self.requests = []
        self.responses = {}
        for exchange in ("SSE", "SZSE"):
            self.set(
                "trade_cal",
                {"exchange": exchange, **tool.date_range(START, END)},
                [
                    {"exchange": exchange, "cal_date": day, "is_open": flag}
                    for day, flag in (("20200101", 0), ("20200102", 1), ("20200103", "1"))
                ],
            )
        for exchange in tool.EXCHANGES:
            for status in ("L", "D", "P"):
                self.set("stock_basic", {"exchange": exchange, "list_status": status}, [])
        self.set("bse_mapping", {}, [])

    def set(self, api, params, result):
        self.responses[api, tool.pack(params)] = result

    def query(self, api, params):
        self.calls += 1
        self.requests.append((api, params))
        answer = self.responses[api, tool.pack(params)]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_cli_smoke_resumes_completed_requests_and_records_empty(tmp_path, monkeypatch, capsys):
    client = FakeClient()
    client.set("daily", {"trade_date": "20200102"}, [
        {"ts_code": "000001.SZ", "trade_date": "20200102", "close": 10.25, "vol": None},
    ])
    params = {"trade_date": "20200103"}
    client.set("daily", params, tool.TushareError("HTTP 502"))
    monkeypatch.setenv("TUSHARE_TOKEN", "offline-test-value")
    monkeypatch.setattr(tool, "TushareClient", lambda *_args, **_kwargs: client)
    arguments = ["--out", str(tmp_path), "--end", "20200103", "--apis", "daily"]

    assert tool.main(arguments) == 2
    path = tmp_path / "tushare_history.sqlite"
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT status FROM requests WHERE api_name = 'daily' ORDER BY params_json"
        ).fetchall() == [("complete",), ("failed",)]
        assert json.loads(connection.execute(
            "SELECT row_json FROM rows WHERE api_name = 'daily'"
        ).fetchone()[0]) == {
            "ts_code": "000001.SZ", "trade_date": "20200102", "close": 10.25, "vol": None
        }
    client.set("daily", params, [])
    assert tool.main(arguments) == tool.main(arguments) == 0
    assert client.calls == 5
    assert client.requests[-2:] == [("daily", params), ("daily", params)]

    monkeypatch.delenv("TUSHARE_TOKEN")
    assert tool.main(["--out", str(tmp_path), "--coverage"]) == 0
    coverage = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {"api": "daily", "status": "empty", "requests": 1, "rows": 0} in coverage


def test_missing_or_wrong_exchange_calendar_stops_before_market_data(tmp_path):
    client = FakeClient()
    params = {"exchange": "SZSE", **tool.date_range(START, END)}
    client.set("trade_cal", params, [{"exchange": "SZSE", "cal_date": "20200102", "is_open": 1}])
    with closing(tool.Store(tmp_path / "history.sqlite")) as store:
        downloader = tool.Downloader(client, store, start=START, end=END)
        with pytest.raises(tool.TushareError, match="日历不完整"):
            downloader.per_day("daily")
        assert store.db.execute("SELECT kind FROM gaps").fetchall() == [("calendar_invalid",)]
    assert [api for api, _ in client.requests] == ["trade_cal", "trade_cal"]


@pytest.mark.parametrize("count", [2, 3])
def test_daily_at_or_above_limit_stops_and_preserves_raw_prefix(tmp_path, monkeypatch, count):
    monkeypatch.setitem(tool.LIMITS, "daily", 2)
    params = {"trade_date": "20200102"}
    rows = [{"ts_code": f"{number:06d}.SZ", **params} for number in range(count)]
    client = FakeClient()
    client.set("daily", params, rows)
    with closing(tool.Store(tmp_path / "history.sqlite")) as store:
        for _ in range(2):
            downloader = tool.Downloader(client, store, start=START, end=END)
            with pytest.raises(tool.TushareError, match="触顶"):
                downloader.per_day("daily")
        assert store.cached("daily", params) == ("at_limit", count)
        assert store.read("daily", params) == rows
    assert client.requests[-1] == ("daily", params)
    assert client.calls == 3


def test_market_limit_requests_only_missing_codes_including_history(tmp_path, monkeypatch):
    monkeypatch.setitem(tool.LIMITS, "stk_limit", 2)
    params = {"trade_date": "20200102"}
    client = FakeClient()
    client.set("stk_limit", params, [
        {"ts_code": "000001.SZ", **params, "up_limit": 12, "down_limit": 9},
        {"ts_code": "510001.SH", **params, "up_limit": 1, "down_limit": 0.9},
    ])
    client.set("bak_basic", params, [{"ts_code": "430001.BJ", **params}])
    client.set("stock_basic", {"exchange": "SZSE", "list_status": "D"}, [
        {"ts_code": "000004.SZ", "list_status": "D", "delist_date": "20200102"},
        {"ts_code": "000006.SZ", "list_status": "D", "delist_date": "20191231"},
    ])
    historical = {"ts_code": "430001.BJ", "start_date": "20200102", "end_date": "20200102"}
    delisted = {**historical, "ts_code": "000004.SZ"}
    client.set("stk_limit", delisted, [])
    client.set("stk_limit", historical, [
        {"ts_code": "430001.BJ", **params, "up_limit": None, "down_limit": None},
    ])
    client.set("stk_limit", {"trade_date": "20200103"}, [])
    with closing(tool.Store(tmp_path / "history.sqlite")) as store:
        downloader = tool.Downloader(client, store, start=START, end=END)
        downloader.per_day("stk_limit")
        requests_before_resume = client.calls
        downloader.per_day("stk_limit")
        assert client.calls == requests_before_resume
        assert store.cached("stk_limit", params) == ("at_limit", 2)
        assert store.cached("stk_limit", delisted) == ("empty", 0)
        assert store.cached("stk_limit", historical) == ("complete", 1)
        assert store.db.execute(
            "SELECT COUNT(*) FROM rows WHERE api_name = 'stk_limit'"
        ).fetchone()[0] == 3
        assert store.db.execute(
            "SELECT kind, count FROM gaps WHERE api_name = 'stk_limit' ORDER BY kind"
        ).fetchall() == [
            ("cap_scope_unverified", 2),
            ("known_candidates_without_rows", 1),
            ("null_source_fields", 1),
        ]
    assert [query for api, query in client.requests if api == "stk_limit"] == [
        params, delisted, historical, {"trade_date": "20200103"},
    ]


def test_dividend_keeps_delisted_history_and_both_beijing_codes(tmp_path):
    client = FakeClient()
    client.set("stock_basic", {"exchange": "SSE", "list_status": "D"}, [
        {"ts_code": "600001.SH", "list_date": "20000101", "delist_date": "20200102"},
        {"ts_code": "600002.SH", "list_date": "20000101", "delist_date": "20191231"},
    ])
    client.set("bse_mapping", {}, [
        {"o_code": "430001.BJ", "n_code": "920001.BJ", "list_date": "20190101"},
    ])
    wanted = ["000001.SZ", "430001.BJ", "600001.SH", "920001.BJ"]
    for code in wanted:
        client.set("dividend", {"ts_code": code}, [])
    with closing(tool.Store(tmp_path / "history.sqlite")) as store:
        params = {"trade_date": "20200102"}
        store.save("bak_basic", params, "complete", [{"ts_code": "000001.SZ", **params}])
        tool.Downloader(client, store, start=START, end=END).dividend()
    assert [params["ts_code"] for api, params in client.requests if api == "dividend"] == wanted


def test_probe_samples_market_and_a_nearby_delisted_stock(tmp_path):
    client = FakeClient()
    code = "000001.SZ"
    client.set("stock_basic", {"exchange": "SZSE", "list_status": "D"}, [
        {"ts_code": code, "list_status": "D", "list_date": "19910101", "delist_date": "20200103"},
    ])
    client.set("daily", {"ts_code": code, **tool.date_range(START, END)}, [
        {"ts_code": code, "trade_date": "20200102"},
    ])
    client.set("dividend", {"ts_code": code}, [])
    for day in ("20200102", "20200103"):
        for api in ("bak_basic", "daily", "adj_factor", "suspend_d", "stock_st", "stk_limit"):
            client.set(api, {"trade_date": day}, [])
    with closing(tool.Store(tmp_path / "probe.sqlite")) as store:
        result = tool.Downloader(client, store, start=START, end=END).probe()
    assert len(result["samples"]) == 12
    assert all(sample["status"] == "empty" for sample in result["samples"])
    assert result["delisted"][0]["daily_rows"] == 1
    assert result["delisted"][0]["dividend_status"] == "empty"
    assert result["delisted"][1]["status"] == "no_sample"


def test_https_client_retries_transport_and_stops_on_redacted_permission_error(monkeypatch, capsys):
    monkeypatch.setattr(tool.time, "sleep", lambda _seconds: None)
    client = tool.TushareClient("offline-test-value", retries=3, interval=1.25, timeout=10)
    replies = iter([
        urllib.error.HTTPError(tool.API_URL, 503, "", {}, None),
        io.BytesIO(b'{"code":0,"data":{"fields":["ts_code","down_limit"],"items":[["000001.SZ",null]]}}'),
        io.BytesIO(b'{"code":40101,"msg":"invalid token offline-test-value"}'),
    ])

    def open_request(request, *, timeout):
        assert request.full_url == "https://api.tushare.pro"
        assert timeout == 10
        assert json.loads(request.data)["fields"] == tool.FIELDS["stk_limit"]
        response = next(replies)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(client.opener, "open", open_request)
    assert client.query("stk_limit", {}) == [{"ts_code": "000001.SZ", "down_limit": None}]
    with pytest.raises(tool.TushareError, match="拒绝访问") as failure:
        client.query("stk_limit", {})
    assert client.calls == 3
    assert "offline-test-value" not in str(failure.value) + capsys.readouterr().err


def test_cli_requires_environment_token_and_an_explicit_cutoff(tmp_path, monkeypatch):
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        tool.main(["--out", str(tmp_path), "--end", "2020-01-03"])
    monkeypatch.setenv("TUSHARE_TOKEN", "offline-test-value")
    with pytest.raises(SystemExit):
        tool.main(["--out", str(tmp_path)])
    assert list(tmp_path.iterdir()) == []
    assert tool.safe_end(datetime(2020, 1, 3, 13, 29, tzinfo=timezone.utc)) == date(2020, 1, 2)
    assert tool.safe_end(datetime(2020, 1, 3, 13, 30, tzinfo=timezone.utc)) == END


def test_store_refuses_an_existing_non_tushare_database(tmp_path):
    path = tmp_path / "tushare_history.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE existing_market_data (id INTEGER)")
    before = path.read_bytes()
    with pytest.raises(tool.TushareError, match="其他 SQLite"):
        tool.Store(path)
    assert path.read_bytes() == before
