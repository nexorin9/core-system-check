"""数据集隔离与压力集 / 性能基线的测试（任务 35 · M-D）。

三个数据集物理分开，是防「拿规则生成器造数据再拿同一套规则判」的自证循环底线：

* ``tests/gold/``   —— 人工标注金标准（门槛计算唯一来源）；
* ``tests/stress/`` —— 合成压力集（只断言鲁棒性，**不进混淆矩阵与门槛**）；
* ``tests/scale/``  —— 规模底座（任务 18，性能 / 规模验收）。

覆盖（任务 35 步骤 4）：

1. 门槛计算脚本读到的用例数与 ``tests/gold/`` 一致（89 例）；
2. 压力集结果不出现在 ``reports/gold-matrix.*``（报告文件不含 stress 用例号前缀）；
3. 三目录物理分离（路径断言 + 加载器互不越界）；
4. 性能基线落 ``reports/`` 可回归对比（重跑生成一致的结构）。
"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gen_stress  # noqa: E402  （压力集生成器，scripts/ 下）

from core_system_check.gold.matrix import (  # noqa: E402
    GoldMatrixError,
    load_matrix_cases,
    run_matrix,
    write_reports,
)

GOLD_DIR = ROOT / "tests" / "gold"
STRESS_DIR = ROOT / "tests" / "stress"
SCALE_DIR = ROOT / "tests" / "scale"
REPORTS_DIR = ROOT / "reports"


# ---------------------------------------------------------------------------
# 1. 门槛用例数与 tests/gold/ 一致
# ---------------------------------------------------------------------------


def test_threshold_case_count_matches_gold_directory():
    """对拍加载器读到的用例数 == tests/gold/cases/*.json 独立计数（89 例）。"""
    independent = 0
    for path in sorted((GOLD_DIR / "cases").glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        independent += len(payload["cases"])
    cases = load_matrix_cases(GOLD_DIR)
    assert len(cases) == independent == 89


def test_gold_directory_integrity_after_stress_generation():
    """压力集生成不得污染金标准目录：用例号全部 GOLD- 前缀、无 stress 文件混入。"""
    cases = load_matrix_cases(GOLD_DIR)
    assert all(case.case_id.startswith("GOLD-") for case in cases)
    assert not list((GOLD_DIR / "cases").glob("*stress*"))
    assert not list((GOLD_DIR / "cases").glob("*STR-*"))
    # 压力集生成器源码绝不向 tests/gold 写数据（只写 --out 指定目录，缺省 tests/stress）
    source = (ROOT / "scripts" / "gen_stress.py").read_text(encoding="utf-8")
    assert 'default=str(REPO_ROOT / "tests" / "stress")' in source


# ---------------------------------------------------------------------------
# 2. 压力集结果不进 reports/gold-matrix.*
# ---------------------------------------------------------------------------


def test_stress_case_prefix_absent_from_gold_matrix_reports(tmp_path):
    """新对拍报告不含任何压力集用例号（STRESS- 前缀）——隔离在报告层 enforced。"""
    report = run_matrix()
    md_path, csv_path = write_reports(report, reports_dir=tmp_path)
    md_text = md_path.read_text(encoding="utf-8")
    csv_text = csv_path.read_text(encoding="utf-8")
    assert "STRESS-" not in md_text
    assert "STRESS-" not in csv_text
    # 压力集用例号形态（STRESS-DIRTY-0001 等）也不得出现
    for prefix in ("STRESS-DIRTY", "STRESS-LONG", "STRESS-TIME", "STRESS-VAL",
                   "STRESS-BATCH", "STRESS-CONF", "STRESS-CAL", "STRESS-MAL", "STRESS-EDGE"):
        assert prefix not in md_text and prefix not in csv_text


def test_canonical_gold_matrix_reports_have_no_stress_content():
    """已落盘的 reports/gold-matrix.*（任务 9 真跑产物）同样不含压力集内容。"""
    md_path = REPORTS_DIR / "gold-matrix.md"
    csv_path = REPORTS_DIR / "gold-matrix.csv"
    if not md_path.exists():
        pytest.skip("gold-matrix 报告尚未生成（先跑 python -m core_system_check.gold.matrix）")
    md_text = md_path.read_text(encoding="utf-8")
    csv_text = csv_path.read_text(encoding="utf-8") if csv_path.exists() else ""
    assert "STRESS-" not in md_text and "STRESS-" not in csv_text


def test_stress_results_land_in_separate_report():
    """压力集批跑产物落 reports/stress-report.md（与 gold-matrix 物理分开）。"""
    report_path = REPORTS_DIR / "stress-report.md"
    if not report_path.exists():
        pytest.skip("压力集报告尚未生成（先跑 python scripts/gen_stress.py --run）")
    text = report_path.read_text(encoding="utf-8")
    assert "压力集" in text and "不参与门槛" in text
    # 压力集报告里才有 STRESS- 用例号（证明它确实承载压力集结果）
    assert "STRESS-" in text


# ---------------------------------------------------------------------------
# 3. 三目录物理分离 + 加载器互不越界
# ---------------------------------------------------------------------------


def test_three_datasets_physically_separate():
    """tests/gold、tests/stress、tests/scale 三目录物理分离（不同路径、不同用例号前缀）。"""
    assert GOLD_DIR.resolve() != STRESS_DIR.resolve()
    assert GOLD_DIR.resolve() != SCALE_DIR.resolve()
    assert STRESS_DIR.resolve() != SCALE_DIR.resolve()
    assert (GOLD_DIR / "cases").is_dir()
    assert (STRESS_DIR / "cases").is_dir()
    assert (SCALE_DIR).is_dir()


def test_matrix_loader_never_crosses_into_stress_or_scale():
    """对拍加载器（门槛口径）拒绝压力集 / 规模集路径 —— 白名单互不越界。"""
    with pytest.raises(GoldMatrixError):
        load_matrix_cases(STRESS_DIR)
    with pytest.raises(GoldMatrixError):
        load_matrix_cases(SCALE_DIR)
    with pytest.raises(GoldMatrixError):
        load_matrix_cases(ROOT / "tests")  # 父目录也不接受


def test_stress_loader_only_reads_stress_directory():
    """压力集读取器只认 tests/stress/cases/stress_*.json，用例号全部 STRESS- 前缀。"""
    cases = gen_stress.load_stress_cases(STRESS_DIR)
    assert cases, "压力集应已生成（python scripts/gen_stress.py）"
    assert all(str(case.get("case_id", "")).startswith("STRESS-") for case in cases)
    assert all(str(case.get("stress_kind", "")) in gen_stress.STRESS_KINDS for case in cases)
    # 合计数百条
    assert len(cases) >= 200
    # 压力集用例与金标准用例号无交集
    gold_ids = {case.case_id for case in load_matrix_cases(GOLD_DIR)}
    stress_ids = {str(case.get("case_id")) for case in cases}
    assert not (gold_ids & stress_ids)


def test_stress_manifest_records_reproducibility():
    """压力集 manifest 记录种子与各产物 sha256（同种子可复现的核对依据）。"""
    manifest_path = STRESS_DIR / "manifest.json"
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["synthetic"] is True
    assert isinstance(manifest["seed"], int)
    assert manifest["case_count"] >= 200
    for name, info in manifest["artifacts"].items():
        path = STRESS_DIR / "cases" / name
        assert path.exists()
        text = path.read_text(encoding="utf-8")
        assert gen_stress.sha256_text(text) == info["sha256"]


# ---------------------------------------------------------------------------
# 4. 性能基线落 reports/ 可回归对比
# ---------------------------------------------------------------------------


def _small_stress_subset() -> list[dict]:
    """取压力集的小形态子集（排除 large-batch），加速结构回归测试。"""
    cases = gen_stress.load_stress_cases(STRESS_DIR)
    return [case for case in cases if case.get("stress_kind") != "large-batch"]


def test_perf_baseline_file_exists_and_structured():
    """性能基线落 reports/perf-baseline.json，结构字段齐备。"""
    path = REPORTS_DIR / "perf-baseline.json"
    if not path.exists():
        pytest.skip("性能基线尚未生成（先跑 python scripts/gen_stress.py --run --perf）")
    baseline = json.loads(path.read_text(encoding="utf-8"))
    for key in ("schema_version", "seed", "case_count", "record_count", "duration_s",
                "peak_memory_bytes", "verdict_rows", "reject_rows", "crashed_cases",
                "robustness_passed", "large_batch_sizes", "note"):
        assert key in baseline, f"性能基线缺字段：{key}"
    assert baseline["schema_version"] == 1
    assert baseline["crashed_cases"] == 0


def test_perf_baseline_regeneration_same_structure(tmp_path):
    """重跑生成一致的结构（数值随环境浮动，键结构与 schema_version 稳定）。"""
    subset = _small_stress_subset()
    assert subset
    run_a = gen_stress.run_stress_robustness(subset)
    baseline_a = gen_stress.build_perf_baseline(run_a, subset, 1.23, 456, seed=35)
    run_b = gen_stress.run_stress_robustness(subset)
    baseline_b = gen_stress.build_perf_baseline(run_b, subset, 9.87, 654, seed=35)
    assert sorted(baseline_a.keys()) == sorted(baseline_b.keys())
    assert baseline_a["schema_version"] == baseline_b["schema_version"] == 1
    assert baseline_a["case_count"] == baseline_b["case_count"] == len(subset)
    assert baseline_a["verdict_rows"] == baseline_b["verdict_rows"]  # 结论不静默漂移
    assert baseline_a["crashed_cases"] == 0
    # 大形态（large-batch）在基线里单列规模
    assert baseline_a["large_batch_sizes"] == list(gen_stress.LARGE_BATCH_SIZES)


def test_stress_robustness_assertions_hold():
    """压力集鲁棒性断言成立：不崩 / 逐行可定位 / 结论不静默漂移（小形态子集）。"""
    subset = _small_stress_subset()
    results = gen_stress.run_stress_robustness(subset)
    crashed = [item for item in results if item.crashed is not None]
    assert not crashed, f"压力集出现崩溃：{[(c.case_id, c.crashed) for c in crashed][:5]}"
    unlocatable = [item for item in results if item.unlocatable_rejects > 0]
    assert not unlocatable, f"存在无法定位的拒判行：{[u.case_id for u in unlocatable][:5]}"
    invalid = [item for item in results if item.invalid_verdicts]
    assert not invalid, f"存在静默漂移的结论：{[(i.case_id, i.invalid_verdicts) for i in invalid][:5]}"
    assert all(item.ok for item in results)