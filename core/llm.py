"""模型调用：超时、重试、退避与进程内熔断。

识别、配对智能体重读、条目建议、修正建议与 AI 助手共用这条 chat/completions
通道，也共用同一个熔断状态。策略与默认值见 ADR-0050。
"""

import json
import logging
import random
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from django.conf import settings

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_failures = 0
_opened_at = None
_probing = False


def reset_breaker():
    """清空熔断状态。测试在 setUp 里调用，避免用例之间互相影响。"""
    global _failures, _opened_at, _probing
    with _lock:
        _failures = 0
        _opened_at = None
        _probing = False


def _admit():
    """本次调用是否放行。冷却结束后的第一次调用标为探测，其余继续拦截。"""
    global _probing
    with _lock:
        if _opened_at is None:
            return True
        if _probing:
            return False
        if time.monotonic() - _opened_at < settings.MODEL_BREAKER_COOLDOWN:
            return False
        _probing = True
        logger.info("模型调用熔断半开，放行一个探测请求")
        return True


def _breaker_open():
    with _lock:
        return _opened_at is not None


def _record_success():
    global _failures, _opened_at, _probing
    with _lock:
        if _opened_at is not None:
            logger.info("模型调用探测成功，熔断关闭")
        _failures = 0
        _opened_at = None
        _probing = False


def _record_failure(counts=True):
    """记录一次失败。探测失败时重新打开冷却，不计入计数。"""
    global _failures, _opened_at, _probing
    with _lock:
        if _opened_at is not None:
            if _probing:
                logger.warning(
                    "模型调用探测失败，熔断继续打开 %s 秒", settings.MODEL_BREAKER_COOLDOWN
                )
            _probing = False
            _opened_at = time.monotonic()
            return
        if not counts:
            return
        _failures += 1
        if _failures >= settings.MODEL_BREAKER_FAILURES:
            _opened_at = time.monotonic()
            logger.warning(
                "模型调用连续失败 %s 次，熔断打开 %s 秒",
                _failures,
                settings.MODEL_BREAKER_COOLDOWN,
            )


def post(payload, timeout):
    """POST chat/completions 并返回解析后的 JSON。失败返回 None。

    payload 在 400 且模型不支持 thinking 参数时去掉该键重试，调用方传入的
    字典不被修改。
    """
    if not _admit():
        logger.info("模型调用熔断中，跳过本次请求")
        return None
    attempts = max(1, int(settings.MODEL_MAX_ATTEMPTS))
    for attempt in range(1, attempts + 1):
        result, payload, delay = _attempt(payload, timeout, attempt)
        if result is not None:
            return result
        if delay is None or attempt == attempts or _breaker_open():
            return None
        if delay:
            time.sleep(delay)
    return None


def _attempt(payload, timeout, attempt):
    """发一次请求。成功返回 (结果, payload, None)。

    失败时记录并返回 (None, payload, 等待秒数)，None 表示不再重试。
    这次失败本身可能已经打开熔断，是否继续重试由调用方再判一次。
    """
    try:
        result = _request(payload, timeout)
    except urllib.error.HTTPError as exc:
        body = _read_body(exc)
        if exc.code == 400 and "thinking" in payload:
            logger.warning("模型不支持 thinking 参数，去掉后重试：%s", body)
            trimmed = {key: value for key, value in payload.items() if key != "thinking"}
            return None, trimmed, 0
        if not _retryable_status(exc.code):
            logger.warning("模型调用返回 %s，不重试：%s", exc.code, body)
            _record_failure(counts=False)
            return None, payload, None
        logger.warning("模型调用返回 %s（第 %s 次）：%s", exc.code, attempt, body)
        _record_failure()
        return None, payload, _delay(_retry_after_seconds(exc))
    except OSError as exc:
        logger.warning("模型调用网络失败（第 %s 次）：%s", attempt, exc)
        _record_failure()
        return None, payload, _delay(None)
    except json.JSONDecodeError:
        logger.warning("模型调用响应不是合法 JSON（第 %s 次）", attempt)
        _record_failure(counts=False)
        return None, payload, None
    except Exception:  # noqa: BLE001
        logger.exception("模型调用失败（第 %s 次）", attempt)
        _record_failure(counts=False)
        return None, payload, None
    _record_success()
    return result, payload, None


def _request(payload, timeout):
    request = urllib.request.Request(  # noqa: S310
        settings.DEEPSEEK_BASE_URL.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + settings.DEEPSEEK_API_KEY,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.load(response)


def _retryable_status(code):
    return code == 429 or 500 <= code < 600


def _read_body(exc):
    try:
        return exc.read()[:300]
    except Exception:  # noqa: BLE001
        return b""


def _retry_after_seconds(exc):
    """解析 Retry-After 的秒数或 HTTP 日期写法，取不到返回 None。"""
    raw = (exc.headers or {}).get("Retry-After")
    if not raw:
        return None
    raw = raw.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def _delay(retry_after):
    """本次重试前等待多久。返回 None 表示等待超过上限，直接放弃。"""
    if retry_after is None:
        return settings.MODEL_RETRY_BACKOFF + random.uniform(  # noqa: S311
            0, settings.MODEL_RETRY_JITTER
        )
    if retry_after > settings.MODEL_RETRY_AFTER_MAX:
        return None
    return retry_after
