"""口径版本化：rule_set_version 计算、版本登记与变更影响检测（任务 19 · M-A）。

判定结论必须可复现 —— 同样的输入 + 同样的口径，跑出同样的结论。口径由三件事决定：

* **条款目录**（catalog.yaml 的数据内容）；
* **工作日历版本**（calendar_version，节假日 / 调休口径）；
* **级别映射版本**（level_mapping_version，staff_level → 查房级别口径）。

三者任一变化都要抬版本号。版本串形态（可读且可复现）：

    v1-<catalog_hash8>-cal-<calendar_version>-lvl-<level_mapping_version>

**目录内容哈希必须忽略注释与空白**：先把 yaml 解析成数据结构，再做规范化序列化
（``json.dumps(sort_keys=True, separators=...)``）后取 sha256。仅改注释或空白，
解析出的结构不变 → 规范化序列化不变 → 哈希不变 → **版本不升**。

幂等键随版本变化（spec.md §2 ``Idempotency-Key: sha256(ward_code|period|rule_set_version)``），
台账侧会把新版本下的批次视作**新批次**。:func:`detect_affected_batches` 据此列出
口径已变、需重跑的历史批次，生成告警清单。

本模块只做版本计算、登记与影响检测，**不改判定逻辑**。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import pathlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

import yaml

#: 版本登记表缺省路径（产品目录 data/rule_set_versions.json；data/ 在 .gitignore 内）。
DEFAULT_REGISTRY_PATH = (
    pathlib.Path(__file__).resolve().parents[3] / "data" / "rule_set_versions.json"
)

#: 版本串主前缀（人类可读的大版本标记；目录内容变化由 catalog_hash 承载）。
VERSION_PREFIX = "v1"


# ---------------------------------------------------------------------------
# 目录内容哈希（忽略注释与空白）
# ---------------------------------------------------------------------------


def _parse_catalog(catalog_content: Any) -> Any:
    """把条款目录内容解析成数据结构。

    接受三种形态：yaml 文本（str）、已解析的结构（dict / list）、或带
    ``rule_set`` / ``clauses`` 的目录对象（取其 ``__dict__`` 之外的可序列化字段）。
    """
    if isinstance(catalog_content, (str, bytes)):
        text = catalog_content.decode("utf-8") if isinstance(catalog_content, bytes) else catalog_content
        return yaml.safe_load(text)
    if isinstance(catalog_content, (dict, list)):
        return catalog_content
    # 目录对象（如 catalog.Catalog）：退化为可序列化字段。
    if dataclasses.is_dataclass(catalog_content):
        return dataclasses.asdict(catalog_content)
    raise TypeError(f"无法识别的条款目录内容类型：{type(catalog_content).__name__}")


def canonical_catalog_payload(catalog_content: Any) -> str:
    """目录内容的规范化序列化（忽略注释与空白）。

    yaml 解析已剥离注释与空白差异；``json.dumps`` 固定键序与分隔符，保证
    「结构相同 → 字节相同 → 哈希相同」。
    """
    data = _parse_catalog(catalog_content)
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def catalog_hash(catalog_content: Any) -> str:
    """目录内容 sha256（完整十六进制）。仅改注释 / 空白不会改变它。"""
    payload = canonical_catalog_payload(catalog_content)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 版本计算
# ---------------------------------------------------------------------------


def compute_rule_set_version(
    catalog_content: Any,
    calendar_version: str,
    level_mapping_version: str,
) -> str:
    """计算 rule_set_version。

    ``v1-<catalog_hash8>-cal-<calendar_version>-lvl-<level_mapping_version>``。
    目录内容 / 日历版本 / 级别映射版本三者任一变化，版本串都会变化。
    """
    digest = catalog_hash(catalog_content)
    return (
        f"{VERSION_PREFIX}-{digest[:8]}-"
        f"cal-{str(calendar_version)}-lvl-{str(level_mapping_version)}"
    )


# ---------------------------------------------------------------------------
# 版本登记表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VersionChange:
    """一次版本变更登记（留痕，供事后解释结论口径）。"""

    recorded_at: str
    rule_set_version: str
    catalog_hash: str
    calendar_version: str
    level_mapping_version: str
    changed_items: tuple[str, ...]
    previous_version: str = ""

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


class VersionRegistry:
    """版本登记表：把每次版本变更追加写进一个 JSON 文件（只增不改）。

    路径可注入（测试用 ``tmp_path``）；缺省写产品目录 ``data/rule_set_versions.json``。
    """

    def __init__(self, path: str | pathlib.Path | None = None) -> None:
        self.path = pathlib.Path(path) if path else DEFAULT_REGISTRY_PATH

    # --- 读写 ---

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"版本登记表损坏，无法解析：{self.path} —— {exc}") from exc
        if not isinstance(payload, list):
            raise ValueError(f"版本登记表结构非法（应为数组）：{self.path}")
        return payload

    def _save(self, entries: Sequence[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # --- 操作 ---

    def history(self) -> list[VersionChange]:
        """全部登记条目（按登记先后）。"""
        return [VersionChange(**item) for item in self._load()]

    def latest(self) -> VersionChange | None:
        """最近一次登记；空表返回 None。"""
        entries = self.history()
        return entries[-1] if entries else None

    def record(
        self,
        catalog_content: Any,
        calendar_version: str,
        level_mapping_version: str,
        recorded_at: str | None = None,
    ) -> VersionChange:
        """登记一次版本。

        自动比对上一次登记，找出变更项（catalog / calendar_version / level_mapping_version），
        并留痕变更前后的版本与目录哈希。返回本次的 :class:`VersionChange`。
        """
        previous = self.latest()
        digest = catalog_hash(catalog_content)
        version = compute_rule_set_version(catalog_content, calendar_version, level_mapping_version)

        changed: list[str]
        if previous is None:
            changed = ["initial"]
        else:
            changed = []
            if previous.catalog_hash != digest:
                changed.append("catalog")
            if previous.calendar_version != str(calendar_version):
                changed.append("calendar_version")
            if previous.level_mapping_version != str(level_mapping_version):
                changed.append("level_mapping_version")
            if not changed:
                # 口径未变 —— 不产生新版本条目（仅改注释 / 空白走到这里）。
                return previous

        entry = VersionChange(
            recorded_at=recorded_at or dt.datetime.now(dt.timezone.utc).isoformat(),
            rule_set_version=version,
            catalog_hash=digest,
            calendar_version=str(calendar_version),
            level_mapping_version=str(level_mapping_version),
            changed_items=tuple(changed),
            previous_version=previous.rule_set_version if previous else "",
        )
        entries = self._load()
        entries.append(entry.as_dict())
        self._save(entries)
        return entry


# ---------------------------------------------------------------------------
# 变更影响检测（纯函数，不依赖 DB）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HistoricalBatch:
    """历史批次的最小投影：批次引用 + 它当时用的口径版本。"""

    batch_ref: str
    rule_set_version: str


@dataclass(frozen=True)
class RerunAlert:
    """一条「口径已变更，需重跑」告警。"""

    batch_ref: str
    previous_version: str
    new_version: str
    message: str

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def _batch_fields(batch: Any) -> tuple[str, str]:
    """从批次对象 / 映射里取出 (batch_ref, rule_set_version)。"""
    if isinstance(batch, HistoricalBatch):
        return batch.batch_ref, batch.rule_set_version
    if isinstance(batch, dict):
        return str(batch.get("batch_ref", "")), str(batch.get("rule_set_version", ""))
    return str(getattr(batch, "batch_ref", "")), str(getattr(batch, "rule_set_version", ""))


def detect_affected_batches(
    new_version: str,
    historical_batches: Iterable[Any],
) -> list[HistoricalBatch]:
    """列出受影响的历史批次：``rule_set_version`` 与新版本不一致的批次。

    幂等键随版本变化，台账侧会把这些批次视作**新批次** —— 旧口径下的结论不能与新口径混比，
    需重跑。纯函数，输入批次只需 ``batch_ref`` / ``rule_set_version``。
    """
    affected: list[HistoricalBatch] = []
    for batch in historical_batches:
        ref, version = _batch_fields(batch)
        if version != new_version:
            affected.append(HistoricalBatch(batch_ref=ref, rule_set_version=version))
    return affected


def rerun_alerts(
    new_version: str,
    historical_batches: Iterable[Any],
) -> list[RerunAlert]:
    """生成「口径已变更，需重跑」告警清单（导出 / 界面可直接展示）。"""
    return [
        RerunAlert(
            batch_ref=item.batch_ref,
            previous_version=item.rule_set_version,
            new_version=new_version,
            message=(
                f"批次 {item.batch_ref} 的口径版本为 {item.rule_set_version}，"
                f"与当前 {new_version} 不一致 —— 口径已变更，需重跑"
            ),
        )
        for item in detect_affected_batches(new_version, historical_batches)
    ]