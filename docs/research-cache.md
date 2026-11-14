# 复用已回填的原始行情

`sequoia_x.research.cache` 只读已有 SQLite 缓存，不拉行情、不改表，也不连接通知或交易服务。
它把已经存在的 `stock_daily_raw` 接到研究数据契约，不把后复权价格当实际成交价格。
已有 `dataset.sample_sqlite_cache` 的旧行为保留。

## 查看缓存

```python
from sequoia_x.research.cache import inspect_cache

coverage = inspect_cache("data/sequoia_v2.db")
raw = coverage["tables"]["stock_daily_raw"]
print(raw["rows"], raw["symbols"], raw["first_date"], raw["last_date"])
```

返回值可直接序列化成 JSON：顶层是绝对路径 `database` 和 `tables`，后者始终包含
`stock_daily`、`stock_daily_raw` 两项。每项包含：

| 字段 | 含义 |
|---|---|
| `exists` | 该表是否存在 |
| `columns` | SQLite 列名与声明类型，记录格式为 `{name, type}` |
| `rows`、`symbols` | 行数与非空证券标识数 |
| `first_date`、`last_date` | 表中最早与最晚日期；空表为 `null` |
| `symbol_list` | 按字典序排列的非空证券标识 |
| `missing_columns` | 缺少的 symbol/date/OHLC/volume 列 |

结构和覆盖查询处于同一只读事务，不批量加载价格。缺表返回 `exists=False`、空列/证券清单、
`null` 计数及日期；缺少 `symbol` 或 `date` 列时，对应覆盖统计也是 `null`。
表数量、行数和证券数不证明来源、历史股票池或交易状态完整。

## 抽取指定范围

```python
from datetime import date
from sequoia_x.research.cache import sample_raw_cache
from sequoia_x.research.dataset import audit_dataset

sample = sample_raw_cache(
    "data/sequoia_v2.db", ("600000",), date(2024, 1, 2), date(2024, 12, 31),
    as_of=date(2024, 12, 31),
)
print(sample.snapshot_id, audit_dataset(sample).reasons)
```

`sample_raw_cache(path, symbols, start, end, *, as_of, metadata=None)` 返回 `DatasetSnapshot`。
证券清单必须非空且不重复，日期满足 `start <= end <= as_of`。查询只消费原始表中的
`symbol,date,open,high,low,close,volume`，成交量按现有契约解释为股。
`price_basis="raw"`，指标默认复用原始四价，即 `raw_as_of`；不会另接后复权指标价。

没有补充元数据时，日历仅是所选行情日期的并集，四项来源完整性声明均保持 `False`，
状态与事件清单保持空。零量不自动等同停牌；缺失或异常价格有错误或审计原因，
不会补成可交易价格。因此原始行情能被复用，样本仍须通过已有 `audit_dataset`。

## 接入同源元数据

`metadata` 复用 `DatasetSnapshot` 类型，`bars` 必须为空；manifest 中的证券、起止日期与
`as_of` 必须精确匹配本次请求，指标口径须为 `raw_as_of`。它承载另外取得的来源版本、
日历、逐日证券状态和事件，以及相应的覆盖声明：

```python
from pathlib import Path
from sequoia_x.research.dataset import DatasetSnapshot

metadata = DatasetSnapshot.model_validate_json(Path("baostock-metadata.json").read_text())
sample = sample_raw_cache(
    "data/sequoia_v2.db", metadata.manifest.symbols,
    metadata.manifest.start, metadata.manifest.end,
    as_of=metadata.manifest.as_of, metadata=metadata,
)
```

补充内容按输入原样保留，不把 `synthetic` 改成 `observed`，也不绕过未来信息或数据审计。
已知停牌状态且缓存为零量时标记 `suspended`；停牌状态与正成交量冲突仍交由审计阻断。
调用者需保存真实来源响应、覆盖依据与这份元数据；本接口校验结构和范围，不能证明
调用者填写的完整性声明真实。不得为了通过而直接把声明改成 `True`。

`source_version` 包含所消费的原始行情及完整元数据的 SHA-256 指纹；`snapshot_id` 继续使用
现有规范快照规则。相同输入不受文件路径、读取时间或请求证券顺序影响；输入价格、
元数据来源版本或内容改变会产生新指纹。表内自增 ID、未读取的 turnover 等列不参与。

缺少数据库抛出 `FileNotFoundError` 且不创建文件；缺少原始表/必要列、空查询或无效范围
抛出 `ValueError`，异常 SQLite 文件或读取失败沿用 `sqlite3.Error`。重复行情和非法数值
由既有数据模型拒绝；缺失 OHLC 保持异常行供审计，不静默丢弃。

抽样会加载所选范围，请显式限制证券和区间。全库覆盖查看应使用 `inspect_cache`。
这些接口完成数据接入，不代表 MA、flag 已得到真实通过的 B0。
