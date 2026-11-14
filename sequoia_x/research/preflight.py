"""只读 B0 数据预检与事前标准草案，不运行策略或登记实验。"""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .cache import inspect_cache

PREFLIGHT_VERSION = "b0-preflight-v1"


def standard_v1() -> dict[str, Any]:
    """用户委托提出的首轮研究标准；尚未绑定实证快照或获得采用资格。"""
    return {
        "version": "draft-v1",
        "scope": ["ma", "flag"],
        "status": "proposed_before_strategy_results",
        "source": "baostock",
        "universe": "预先声明的 SSE_MAIN 缓存子集，核对同源历史覆盖；不按收益筛证券",
        "cutoff": "2026-11-06",
        "development": {"start": "2024-01-02", "end": "2024-12-31"},
        "validation": {"start": "2025-01-01", "end": "2025-06-30"},
        "final_test": {
            "start": "2025-07-01",
            "end": "2026-11-06",
            "uses": 1,
            "historical_usage_status": "unknown",
        },
        "comparison": "同资金、同日历的现金参考；零交易胜率和期望保持 NA",
        "gates": {
            "primary_return": "annualized_net_return",
            "minimum_return_delta_lower": 0.02,
            "minimum_net_win_rate_lower": 0.5,
            "max_drawdown": 0.2,
            "max_open_exposure": 1,
            "confidence_level": 0.95,
            "power_target": 0.8,
            "joint_rule": "all_requirements_must_pass",
        },
        "net_expectancy": "报告点估计与调整后的区间，不新增区间下界大于零的强制条件",
        "portfolio": {
            "initial_capital": 100000,
            "max_position_fraction": 0.2,
            "max_positions": 5,
            "holding_sessions": 60,
            "selection": "现有中性确定顺序，无收益排序",
            "leverage": False,
        },
        "execution_assumptions": {
            "commission_rate": 0.0003,
            "minimum_commission": 5,
            "slippage_basis_points_per_side": 10,
            "stamp_tax_sell": 0.0005,
            "transfer_fee_each_side": 0.00001,
            "max_daily_volume_fraction": 0.01,
        },
        "anti_overfit": {
            "parameter_search": False,
            "strategy_rule_changes": False,
            "same_family_multiplicity": True,
            "final_reservation": "MA、flag 和预定家族在任何结果出现前共同保留",
            "cost_stress_multiplier": 2,
            "position_neighbor": {"max_positions": 4, "max_position_fraction": 0.2},
            "neighbor_use": "稳健性检验，不选择为新的赢家",
            "resampling_block_sessions": 62,
            "block_rule": "若实际依赖跨度超过 62 日，停止确认；不根据最终结果调块长",
            "resamples": 10000,
            "seed": 20261114,
            "power_alternative_annualized_return_delta": 0.08,
            "power_alternative_win_rate": 0.6,
        },
        "interpretation": "现金对照通过不证明选股超额；市场与匹配风险暴露参照另行报告",
    }


def _bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _source_files(database: Path) -> dict[str, Path]:
    sources = {"database": database}
    wal = database.with_name(database.name + "-wal")
    if wal.exists():
        sources["wal"] = wal
    return sources


def _file_states(sources: dict[str, Path]) -> dict[str, tuple[int, int, int]]:
    return {
        name: (stat.st_size, stat.st_mtime_ns, stat.st_ino)
        for name, path in sources.items()
        for stat in (path.stat(),)
    }


def create_preflight_report(database: str | Path) -> dict[str, Any]:
    """核对原始缓存可用性；源文件字节指纹不等于已审计的 DatasetSnapshot。"""
    database = Path(database).resolve()
    sources = _source_files(database)
    before = _file_states(sources)
    cache = inspect_cache(database)
    fingerprints = {}
    for name, path in sources.items():
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        fingerprints[name] = {
            "path": str(path),
            "bytes": before[name][0],
            "sha256": digest.hexdigest(),
        }
    if _source_files(database) != sources or _file_states(sources) != before:
        raise ValueError("预检期间源数据库发生变化，请等待回填完成后重试")

    raw = cache["tables"]["stock_daily_raw"]
    raw_available = bool(raw["exists"] and not raw["missing_columns"] and raw["rows"])
    blockers = []
    if not raw_available:
        blockers.append("stock_daily_raw 缺失、为空或缺少必需列，不能提供原始成交价格")
    blockers.extend(
        [
            "尚未用同源记录核对 stock_daily_raw 的原始价格口径，表名和行数本身不证明来源",
            "尚未接入并审计同源交易日历、历史股票池与每日证券状态及适用交易限制",
            "尚未核对研究窗口内分红送转等事件的股数与现金影响；不要求独立税务数据源",
            "尚未将实际快照、资金执行政策、参照和统计计划绑定到冻结协议",
            "候选最终区间的既往实验与库外使用尚未核查，不能声明为未触碰数据",
            "MA 与 flag 须在任何结果出现前共同预留一次性最终测试，完成真实账本与统计检验",
        ]
    )
    return {
        "schema_version": 1,
        "implementation_version": PREFLIGHT_VERSION,
        "preflight_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "cache_source_sha256": hashlib.sha256(
            Path(__file__).with_name("cache.py").read_bytes()
        ).hexdigest(),
        "cache": cache,
        "source_files": fingerprints,
        "source_fingerprint_kind": "unchanged_database_and_existing_wal_file_bytes",
        "raw_cache_status": "available" if raw_available else "blocked",
        "validation_scope": "cache_presence_and_source_file_identity_only",
        "confirmation_status": "blocked",
        "blockers": blockers,
        "b0_version": None,
        "strategy_results_computed": False,
        "final_test_consumed": False,
        "final_test_usage_status": "unknown",
        "side_effects": "只读源缓存；不联网、不改行情、不创建登记簿、不通知、不下单",
        "next_steps": [
            "复用已有原始 OHLCV；仅向同一 baostock 来源补取并核对必要元数据",
            "先在开发和验证段核对两策略信号、交易与资金账；不调原规则或持有期",
            "绑定并冻结 v1 研究标准及完整家族后，对最终段只检验一次并保留全部结果",
        ],
    }


def _save_artifact(directory: Path, prefix: str, value: Any) -> dict[str, Any]:
    payload = _bytes(value)
    digest = hashlib.sha256(payload).hexdigest()
    path = directory / f"{prefix}-{digest}.json"
    try:
        with path.open("xb") as stream:
            stream.write(payload)
    except FileExistsError:
        if path.read_bytes() != payload:
            raise ValueError(f"既有报告内容与指纹不符，拒绝覆盖：{path}") from None
    return {"path": str(path), "bytes": len(payload), "sha256": digest}


def main() -> None:
    parser = argparse.ArgumentParser(description="只读 B0 预检；不运行策略或占用最终测试")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        standard = standard_v1()
        report = create_preflight_report(args.database)
        report["standard_sha256"] = hashlib.sha256(_bytes(standard)).hexdigest()
        directory = args.output.resolve()
        directory.mkdir(parents=True, exist_ok=True)
        artifacts = {
            "standard": _save_artifact(directory, "standard", standard),
            "report": _save_artifact(directory, "preflight", report),
        }
        print(json.dumps({"report": report, "artifacts": artifacts}, ensure_ascii=False, indent=2))
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"B0 预检失败：{error}\n")


if __name__ == "__main__":
    main()
