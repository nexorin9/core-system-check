# -*- coding: utf-8 -*-
"""确认与写回闭环（M-G，任务 43–46）自有错误码与异常类型。

错误码经 :func:`core_system_check.errors.register_error_codes` 在本模块导入时
登记，**不占基础表**（与 ``semantics/errors.py``、``adapters/binding.py`` 同一
做法：多模块并行开发时各管各的码，避免改同一张表冲突）。基础表已有的
``E_NET_UNREACHABLE`` / ``E_HTTP_401`` / ``E_HTTP_403`` / ``E_FIELD_MISSING``
直接复用，不在这里重复登记。

语义分工（workflow 各模块统一遵守）：

* **前置条件不满足 → 抛 :class:`WorkflowError`**（未确认拒写、降级批拦截、
  非法跃迁、口径不可比拒发、批次不存在……）——这些是「这件事不该发生」，
  调用方必须处理；
* **协议层失败 → 返回结果对象**（``WritebackOutcome.ok=False`` 带错误码与
  不合规字段清单）——422 / 5xx / 超时这些是「发出去了但台账没接受」，
  进错误清单 / 待写回队列，不炸调用方。
"""

from __future__ import annotations

from core_system_check.errors import ErrorCode, action, meaning, register_error_codes


def _c(code: str, meaning_text: str, action_text: str) -> ErrorCode:
    return ErrorCode(code=code, meaning=meaning_text, action=action_text)


# --- 错误码字面量（业务代码只引用常量，不散写字符串） -------------------------

#: 非法状态跃迁（越级推进 / 已提交后改结论 / 已闭环再撤回等，任务 43）。
E_STATE_TRANSITION_REJECTED = "E_STATE_TRANSITION_REJECTED"
#: 批次不存在（状态机 / 写回 / 回流入口的第一个校验）。
E_BATCH_NOT_FOUND = "E_BATCH_NOT_FOUND"
#: 无确认拒写：写回请求缺对应确认记录（**403 语义**，任务 44）。
E_WRITEBACK_UNCONFIRMED = "E_WRITEBACK_UNCONFIRMED"
#: 确认快照失效：确认时点锁定判定内容哈希，行内容变了旧确认自动失效（任务 44）。
E_CONFIRM_SNAPSHOT_STALE = "E_CONFIRM_SNAPSHOT_STALE"
#: 撤回时找不到可撤回的确认记录。
E_CONFIRMATION_NOT_FOUND = "E_CONFIRMATION_NOT_FOUND"
#: 质控台账凭据位未配置（QC_BASE_URL / QC_API_TOKEN 缺失，不发任何请求）。
E_WRITEBACK_NOT_CONFIGURED = "E_WRITEBACK_NOT_CONFIGURED"
#: 台账返回其余 4xx（鉴权 / 权限等，不重试）。
E_WRITEBACK_HTTP_4XX = "E_WRITEBACK_HTTP_4XX"
#: 台账返回 422：字段不合规（**不重试**，进错误清单附不合规字段，任务 11）。
E_WRITEBACK_HTTP_422 = "E_WRITEBACK_HTTP_422"
#: 台账返回 5xx（可重试，指数退避 ≤2 次）。
E_WRITEBACK_HTTP_5XX = "E_WRITEBACK_HTTP_5XX"
#: 写回请求超时（可重试，指数退避 ≤2 次）。
E_WRITEBACK_TIMEOUT = "E_WRITEBACK_TIMEOUT"
#: 退避超次：置 ``pending_writeback`` 标记位，结论保留在本地 SQLite（任务 11）。
E_WRITEBACK_EXHAUSTED = "E_WRITEBACK_EXHAUSTED"
#: 降级批不得触发写回（spec §9：不产出自动结论、不推进状态、不触发写回）。
E_WRITEBACK_DEGRADED_BLOCKED = "E_WRITEBACK_DEGRADED_BLOCKED"
#: 口径不可比：参与批次 rule_set_version 不一致，季度汇总整批拒发（任务 46）。
E_ROLLUP_INCOMPARABLE = "E_ROLLUP_INCOMPARABLE"

WORKFLOW_ERROR_CODES: tuple[ErrorCode, ...] = (
    _c(
        E_STATE_TRANSITION_REJECTED,
        "非法批次状态跃迁：当前状态不允许该动作（越级推进 / 已提交后改结论 / 已闭环再撤回等）",
        "核对批次当前状态与动作的合法转移表；状态只能由明确动作推进，不得默默接受",
    ),
    _c(
        E_BATCH_NOT_FOUND,
        "批次不存在：状态库中没有该 batch_ref 对应的批次行",
        "核对 (病区, 期间, 规则集版本) 是否已登记；batch_ref = sha256(病区|期间|规则集版本)",
    ),
    _c(
        E_WRITEBACK_UNCONFIRMED,
        "该判定尚未确认（403 语义）：写回请求缺对应确认记录，确认闸拒绝放行",
        "由科主任对判定行逐条确认后再写回；模型结论一律停在「待科室确认」，不靠调用方自觉",
    ),
    _c(
        E_CONFIRM_SNAPSHOT_STALE,
        "确认快照失效：确认时点锁定的判定内容哈希与当前判定行不一致，旧确认自动失效",
        "判定内容已变化，须重新确认（确认会锁定新快照哈希）后才允许写回",
    ),
    _c(
        E_CONFIRMATION_NOT_FOUND,
        "没有可撤回的确认记录：该判定行从未被确认或已被撤回",
        "核对确认清单；撤回只作用于「当前有效」的确认，撤回动作本身留审计",
    ),
    _c(
        E_WRITEBACK_NOT_CONFIGURED,
        "质控台账凭据位未配置：QC_BASE_URL / QC_API_TOKEN 缺失，未发起任何请求",
        "在部署环境补齐 QC_BASE_URL 与 QC_API_TOKEN（.env.example 有键名说明）后重试",
    ),
    _c(
        E_WRITEBACK_HTTP_4XX,
        "质控台账返回其余 4xx：鉴权或权限问题（不重试）",
        "核对 QC_API_TOKEN 有效期与该账号对写回接口的授权，更正后重试",
    ),
    _c(
        E_WRITEBACK_HTTP_422,
        "质控台账返回 422：字段不合规（不重试，进错误清单附不合规字段）",
        "按台账字段规范修正 body 后重新提交；字段不合规重试没有意义",
    ),
    _c(
        E_WRITEBACK_HTTP_5XX,
        "质控台账返回 5xx：服务端内部错误（已按指数退避重试仍失败）",
        "稍后重放待写回队列（replay_pending）；持续出现请联系台账维护方并附批次时间与幂等键",
    ),
    _c(
        E_WRITEBACK_TIMEOUT,
        "写回请求超时（已按指数退避重试仍失败）",
        "检查网络与台账负载后重放待写回队列；结论保留在本地 SQLite，不会丢失",
    ),
    _c(
        E_WRITEBACK_EXHAUSTED,
        "写回退避超次：已置 pending_writeback 标记位，批次进入待写回队列",
        "台账恢复后用 replay_pending 重放；重放成功即清标记，判定行始终在本地库",
    ),
    _c(
        E_WRITEBACK_DEGRADED_BLOCKED,
        "降级批不得触发写回：模型不可达的批次只置「降级批」标记位，不推进状态不写回",
        "等模型恢复后重跑语义条款、清除降级标记，再走确认与写回",
    ),
    _c(
        E_ROLLUP_INCOMPARABLE,
        "口径不可比：参与汇总的批次 rule_set_version 不一致，季度汇总整批拒发",
        "先按当前口径重跑受影响批次（版本变化会抬 rule_set_version），汇总只比较同口径批次",
    ),
)

register_error_codes(WORKFLOW_ERROR_CODES)

#: 全部 workflow 自有错误码（测试与文档引用）。
ALL_WORKFLOW_CODES: tuple[str, ...] = tuple(item.code for item in WORKFLOW_ERROR_CODES)


class WorkflowError(Exception):
    """确认与写回闭环的前置条件错误（携带已登记错误码与处置提示）。

    ``detail`` 在构造处一律经 :func:`core_system_check.config.redact` 脱敏
    （写回路径的异常文本可能携带响应片段，令牌等敏感值不得回显）。
    """

    def __init__(self, code: str, detail: str = "") -> None:
        # 基础表与扩展表的码都允许引用（E_NET_UNREACHABLE / E_HTTP_401 等复用）；
        # meaning() 对未登记的码抛 KeyError，这里借它做存在性校验。
        meaning(code)
        self.code = code
        self.detail = detail
        super().__init__(f"{code} {meaning(code)}{('：' + detail) if detail else ''}")

    @property
    def action(self) -> str:
        """中文处置提示（直接贴工单）。"""
        return action(self.code)