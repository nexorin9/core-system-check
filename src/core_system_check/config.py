"""配置集中读取：凭据与地址一律来自环境变量。

纪律（spec §7 凭据位）：

* **缺失返回 None，不抛异常** —— 取数失败路径要区分「凭据位未配」与其他错误，
  但配置读取本身绝不中断整批。
* **绝不硬编码、绝不打印值** —— 任何日志与错误信息引用配置值前必须经 :func:`redact`。
* 口令 / 令牌 / DSN 属敏感值：:func:`secret_values` 汇总它们，供错误文本脱敏。
"""

from __future__ import annotations

import os
from typing import Optional

#: 凭据位清单（环境变量名）。模型相关配置以 ``MODEL_`` 前缀整体收集。
#: ``MODEL_API_KEY`` 属令牌类敏感值：纳入本清单后 :func:`redact` 会在错误
#: 文本 / 日志里把它脱敏（语义通道错误 detail 一律过 redact）。
CREDENTIAL_ENV_KEYS: tuple[str, ...] = (
    "EMR_API_TOKEN",
    "QC_API_TOKEN",
    "HIS_DB_PASSWORD",
    "MODEL_API_KEY",
)

CONFIG_ENV_KEYS: tuple[str, ...] = (
    "EMR_BASE_URL",
    "QC_BASE_URL",
    "HIS_DB_DSN",
) + CREDENTIAL_ENV_KEYS

MODEL_ENV_PREFIX = "MODEL_"

_REDACTED = "***"


def get_env(name: str) -> Optional[str]:
    """读一个环境变量；未配或空白返回 None（不抛）。"""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


# --- 具体凭据位 / 地址位 -------------------------------------------------------

def emr_api_token() -> Optional[str]:
    return get_env("EMR_API_TOKEN")


def emr_base_url() -> Optional[str]:
    return get_env("EMR_BASE_URL")


def qc_api_token() -> Optional[str]:
    return get_env("QC_API_TOKEN")


def qc_base_url() -> Optional[str]:
    return get_env("QC_BASE_URL")


def his_db_dsn() -> Optional[str]:
    return get_env("HIS_DB_DSN")


def his_db_password() -> Optional[str]:
    return get_env("HIS_DB_PASSWORD")


def model_settings() -> dict[str, str]:
    """收集全部 ``MODEL_*`` 环境变量（语义通道用；缺失不抛）。"""
    return {
        key: value
        for key, value in sorted(os.environ.items())
        if key.startswith(MODEL_ENV_PREFIX) and value.strip()
    }


# --- 模型通道（M-E 语义通道）具体读取项 ---------------------------------------
# 纪律与本文件一致：缺失 / 非法一律返回 None，不抛异常；值绝不打印，
# 引用前必须过 :func:`redact`（MODEL_API_KEY 已纳入凭据位清单）。

def model_base_url() -> Optional[str]:
    """OpenAI-compatible 端点基地址（MODEL_BASE_URL）。"""
    return get_env("MODEL_BASE_URL")


def model_api_key() -> Optional[str]:
    """模型 API 密钥（MODEL_API_KEY，敏感值）。"""
    return get_env("MODEL_API_KEY")


def model_name() -> Optional[str]:
    """模型名（MODEL_NAME）。"""
    return get_env("MODEL_NAME")


def _get_env_float(name: str) -> Optional[float]:
    value = get_env(name)
    if value is None:
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def model_timeout_seconds() -> Optional[float]:
    """读超时（秒；MODEL_TIMEOUT_SECONDS）。缺失 / 非法 / 非正返回 None。"""
    return _get_env_float("MODEL_TIMEOUT_SECONDS")


def model_connect_timeout_seconds() -> Optional[float]:
    """连接超时（秒；MODEL_CONNECT_TIMEOUT_SECONDS）。缺失 / 非法 / 非正返回 None。"""
    return _get_env_float("MODEL_CONNECT_TIMEOUT_SECONDS")


def model_max_retries() -> Optional[int]:
    """重试上限（MODEL_MAX_RETRIES）。缺失 / 非法 / 负值返回 None；上限截断由调用方决定。"""
    value = get_env("MODEL_MAX_RETRIES")
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def secret_values() -> tuple[str, ...]:
    """全部敏感配置值（令牌 / 口令 / DSN），用于错误文本脱敏。不含空值。"""
    values = [get_env(key) for key in CONFIG_ENV_KEYS]
    return tuple(value for value in values if value)


def redact(text: str, *extra_secrets: Optional[str]) -> str:
    """把文本中出现的所有敏感配置值替换为 ``***``。

    错误信息**绝不**允许回显令牌 / 口令 / DSN 明文：构造异常文本前统一过这一层，
    即使上游把原始响应或连接串带进了 detail，也不会泄露到日志与工单。
    """
    if not text:
        return text
    secrets = [item for item in (*secret_values(), *extra_secrets) if item]
    # 长值先替换，避免短值是长值子串时留下残段
    for secret in sorted(set(secrets), key=len, reverse=True):
        text = text.replace(secret, _REDACTED)
    return text