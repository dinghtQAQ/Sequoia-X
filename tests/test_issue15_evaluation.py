"""公开 CLI 边界：重放证据、写入隔离和冻结统计输入。"""

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sequoia_x.research.portfolio import PortfolioPolicy, run_portfolio
from sequoia_x.research.replay import Signal
from tests.research.conftest import protocol_data
from tests.research.test_portfolio import _execution, _frozen, _sample

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools/evaluate_issue15.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("evaluate_issue15_test_module", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOOL_MODULE = _load_tool()


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _reference(path: Path) -> dict:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": digest}


def _research_accounts(tmp_path):
    sample, execution = _sample(), _execution()
    policy = PortfolioPolicy(daily_entry_slots=1, selection="symbol_order", seed=7)
    fixtures = tmp_path / "research"
    fixtures.mkdir()
    frozen = _frozen(fixtures, getattr(protocol_data, "__wrapped__")(), sample, execution, policy)
    baseline = run_portfolio(sample, frozen, execution, policy, signals=())
    generated = Signal(symbol="AAA", signal_date=sample.calendar[0])
    replayed = run_portfolio(sample, frozen, execution, policy, signals=(generated,))
    return sample, baseline, replayed, generated


def _replay_archive(tmp_path, baseline):
    root = tmp_path / "repo"
    b0_root = root / "data/research-runs/b0-metrics-20261115"
    sealed_root = root / "data/research-runs/b0-live-20261115"
    original = sealed_root / "historical-validation/full1700-v3"
    account = root / "accounts/ma.json"
    protocol = root / "protocols/ma.json"
    report = root / "reports/ma.json"
    account.parent.mkdir(parents=True)
    account.write_text(baseline.model_dump_json() + "\n")
    _write(protocol, {})
    policies = {"execution_policy": {}, "selection_policy": {}}
    _write(report, {"frozen_protocol": _reference(protocol), **policies})
    members = [
        {
            "strategy": "ma",
            "cash_models": [
                {"cash_model": model, "account": _reference(account), "report": _reference(report)}
                for model in ("min", "max")
            ],
        }
    ]
    snapshots = []
    for model in ("min", "max"):
        snapshot = original / model / "snapshot.json"
        _write(snapshot, {})
        relative = str(snapshot.relative_to(sealed_root))
        snapshots.append({"relative_path": relative, **_reference(snapshot)})
    b0_path = b0_root / "B0.json"
    _write(b0_path, {"baseline_id": "test-b0", "members": members})
    acceptance = {"accepted_B0_originals": [_reference(b0_path)]}
    _write(b0_root / "reviewer/final-acceptance.json", acceptance)
    _write(sealed_root / "SAVE-MANIFEST.json", {"files": snapshots})
    (root / "sequoia_x").symlink_to(ROOT / "sequoia_x", target_is_directory=True)
    return root


def _patch_replay_tool(monkeypatch, root, sample, baseline, replayed, generated):
    calls = []
    monkeypatch.setattr(TOOL_MODULE, "ROOT", root)
    monkeypatch.setattr(TOOL_MODULE, "load_snapshot", lambda path: sample)
    monkeypatch.setattr(TOOL_MODULE, "replay_ma_signals", lambda snapshot, *, through: (generated,))
    monkeypatch.setattr(
        TOOL_MODULE,
        "run_portfolio",
        lambda *args, **kwargs: calls.append(kwargs["signals"]) or replayed,
    )
    monkeypatch.setattr(TOOL_MODULE.subprocess, "check_output", lambda *args, **kwargs: "abc123")
    strategy_version = SimpleNamespace(strategy_version=baseline.strategy_version)
    fake_protocol = SimpleNamespace(protocol=strategy_version)
    monkeypatch.setattr(
        TOOL_MODULE.FrozenProtocol,
        "model_validate_json",
        classmethod(lambda cls, value: fake_protocol),
    )
    for model_cls in (TOOL_MODULE.ExecutionPolicy, TOOL_MODULE.PortfolioPolicy):
        monkeypatch.setattr(model_cls, "model_validate", classmethod(lambda cls, value: None))
    return calls


def test_replay_cli_uses_generated_signals_and_writes_evidence(tmp_path, monkeypatch):
    sample, baseline, replayed, generated = _research_accounts(tmp_path)
    root = _replay_archive(tmp_path, baseline)
    calls = _patch_replay_tool(monkeypatch, root, sample, baseline, replayed, generated)
    output = tmp_path / "output"
    monkeypatch.setattr(
        sys,
        "argv",
        ["evaluate_issue15.py", "--out", str(output), "--phase", "replay"],
    )

    with pytest.raises(SystemExit) as stopped:
        TOOL_MODULE.main()

    assert stopped.value.code == 1
    assert calls == [(generated,), (generated,)]
    comparison = json.loads((output / "min/ma/comparison.json").read_text())
    assert comparison["generated_signal_count"] == 1
    assert comparison["baseline_signal_count"] == 0
    assert comparison["full_account_match"] is False
    assert comparison["closed_trades"] == replayed.metrics.closed_trades
    net_return = replayed.metrics.portfolio_net_return
    assert comparison["portfolio_net_return"] == pytest.approx(net_return)
    aliases = {
        "signal_count",
        "account_match",
        "completed_trades",
        "portfolio_net_return_after_costs",
        "account_metrics_closed_trades",
        "account_metrics_portfolio_net_return",
    }
    assert aliases.isdisjoint(comparison)
    assert comparison["evidence_kind"] == "historical_simulation"
    assert comparison["signal_diagnostic"]["extra_generated"][0]["symbol"] == "AAA"
    parity = json.loads((output / "parity-results.json").read_text())
    assert parity["cases"][0] == comparison
    binding = json.loads((output / "source-binding.json").read_text())
    expected_names = {
        "dataset.py",
        "flag.py",
        "protocol.py",
        "replay.py",
        "portfolio.py",
        "statistics.py",
        "approval.py",
        "models.py",
    }
    assert expected_names.issubset({Path(item["path"]).name for item in binding["files"]})
    account = json.loads((output / "min/ma/account.json").read_text())
    assert [item["symbol"] for item in account["signals"]] == ["AAA"]


def test_replay_cli_rejects_output_through_symlink_into_archive(tmp_path, monkeypatch):
    actual_data = tmp_path / "actual-data"
    archive = actual_data / "research-runs/b0-metrics-20261115"
    archive.mkdir(parents=True)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "data").symlink_to(actual_data, target_is_directory=True)
    monkeypatch.setattr(TOOL_MODULE, "ROOT", root)
    target = str(root / "data/research-runs/b0-metrics-20261115")
    monkeypatch.setattr(sys, "argv", ["evaluate_issue15.py", "--out", target, "--phase", "replay"])

    with pytest.raises(ValueError, match="read-only inputs"):
        TOOL_MODULE.main()


def _pair_rows() -> list[dict[str, Any]]:
    return [
        {"strategy": strategy, "cash_model": cash_model}
        for strategy in ("ma", "flag")
        for cash_model in ("min", "max")
    ]


def _statistics_archive(tmp_path, rows: list[dict[str, Any]], with_accounts=False):
    out = tmp_path / "statistics"
    out.mkdir()
    plan = {"strategies": ["ma", "flag"], "cash_models": ["min", "max"]}
    _write(out / "evaluation-plan.json", plan)
    if with_accounts:
        for row in rows:
            for field in ("candidate", "baseline"):
                path = out / f"{row['strategy']}-{row['cash_model']}-{field}.json"
                _write(path, {})
                row[f"{field}_account"] = _reference(path)
    # 绑定只含冻结计划，后续按 CLI 边界逐项验证账户与结果。
    binding = {"files": [_reference(out / "evaluation-plan.json")]}
    _write(out / "source-binding.json", binding)
    _write(out / "replay-results.json", rows)
    return out


def _run_statistics(out):
    return subprocess.run(
        [sys.executable, str(TOOL), "--out", str(out), "--phase", "statistics"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )


@pytest.mark.parametrize("damage", ["empty", "missing", "duplicate", "copied-prior"])
def test_statistics_cli_requires_exact_plan_rows(tmp_path, damage):
    if damage == "copied-prior":
        out = _statistics_archive(tmp_path, [])
        expected = _reference(out / "replay-results.json")
        expected["path"] = str(tmp_path / "moved-archive/replay-results.json")
        _write(out / "statistics-input-binding.json", {"replay_results": expected})
    else:
        rows = _pair_rows()
        if damage == "empty":
            rows = []
        elif damage == "missing":
            rows.pop()
        else:
            rows[-1] = rows[-2]
        out = _statistics_archive(tmp_path, rows)

    result = _run_statistics(out)

    assert result.returncode != 0
    assert "Replay result rows" in result.stderr
    assert not (out / "statistics-results.json").exists()


@pytest.mark.parametrize("seal", ["manifest", "prior"])
def test_statistics_cli_rejects_changed_replay_result_fingerprint(tmp_path, seal):
    out = _statistics_archive(tmp_path, _pair_rows())
    expected = _reference(out / "replay-results.json")
    if seal == "manifest":
        entry = {"relative_path": "replay-results.json", **expected}
        source = {"relative_path": "source-binding.json", **_reference(out / "source-binding.json")}
        _write(out / "SAVE-MANIFEST.json", {"files": [source, entry]})
    else:
        _write(out / "statistics-input-binding.json", {"replay_results": expected})
    _write(out / "replay-results.json", [])

    result = _run_statistics(out)

    assert result.returncode != 0
    assert "Frozen input SHA256 mismatch" in result.stderr
    assert not (out / "statistics-results.json").exists()


@pytest.mark.parametrize("seal", ["manifest", "prior"])
def test_statistics_cli_rejects_replaced_source_binding_and_plan(tmp_path, seal):
    out = _statistics_archive(tmp_path, _pair_rows())
    source_binding = _reference(out / "source-binding.json")
    replay_results = _reference(out / "replay-results.json")
    if seal == "manifest":
        files = [
            {"relative_path": "source-binding.json", **source_binding},
            {"relative_path": "replay-results.json", **replay_results},
        ]
        _write(out / "SAVE-MANIFEST.json", {"files": files})
    else:
        _write(
            out / "statistics-input-binding.json",
            {
                "replay_source_binding": source_binding,
                "replay_results": replay_results,
            },
        )
    forged_plan = {
        "strategies": ["ma", "flag"],
        "cash_models": ["min", "max"],
        "source_commit": "forged",
    }
    _write(out / "evaluation-plan.json", forged_plan)
    _write(
        out / "source-binding.json",
        {"files": [_reference(out / "evaluation-plan.json")]},
    )
    assert _reference(out / "replay-results.json") == replay_results

    result = _run_statistics(out)

    assert result.returncode != 0
    assert "Frozen input SHA256 mismatch" in result.stderr
    assert "source-binding.json" in result.stderr
    assert not (out / "statistics-results.json").exists()


@pytest.mark.parametrize("changed", ["evaluation-plan", "candidate", "baseline"])
def test_statistics_cli_rejects_changed_frozen_inputs(tmp_path, changed):
    rows = _pair_rows()
    out = _statistics_archive(tmp_path, rows, with_accounts=True)
    targets = {
        "evaluation-plan": out / "evaluation-plan.json",
        "candidate": Path(rows[0]["candidate_account"]["path"]),
        "baseline": Path(rows[0]["baseline_account"]["path"]),
    }
    targets[changed].write_text('{"changed_after_freeze": true}\n')

    result = _run_statistics(out)

    assert result.returncode != 0
    assert "Frozen input SHA256 mismatch" in result.stderr
    assert not (out / "statistics-results.json").exists()
    assert not (out / "statistics-input-binding.json").exists()
