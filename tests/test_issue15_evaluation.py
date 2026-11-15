"""离线报告的公开命令行边界：输入变化时不得生成冒用冻结身份的统计。"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("changed", ["evaluation-plan", "candidate", "baseline"])
def test_statistics_cli_rejects_changed_frozen_inputs(tmp_path, changed):
    files = {}
    for name in ("evaluation-plan", "candidate", "baseline"):
        path = tmp_path / f"{name}.json"
        path.write_text("{}\n")
        files[name] = {
            "path": str(path),
            "bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    (tmp_path / "source-binding.json").write_text(json.dumps({"files": [files["evaluation-plan"]]}))
    (tmp_path / "replay-results.json").write_text(
        json.dumps(
            [{"candidate_account": files["candidate"], "baseline_account": files["baseline"]}]
        )
    )
    Path(files[changed]["path"]).write_text('{"changed_after_freeze": true}\n')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            str(root / "tools/evaluate_issue15.py"),
            "--out",
            str(tmp_path),
            "--phase",
            "statistics",
        ],
        capture_output=True,
        text=True,
        cwd=root,
    )
    assert result.returncode != 0
    assert "Frozen input SHA256 mismatch" in result.stderr
    assert not (tmp_path / "statistics-results.json").exists()
    assert not (tmp_path / "statistics-input-binding.json").exists()
