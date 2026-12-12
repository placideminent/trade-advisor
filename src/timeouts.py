"""느린 외부 요청이 전체 분석을 멈추지 않게 하는 시간 상한 도구. 판정 로직과 무관하다."""

from __future__ import annotations

import threading
import time


class CallTimeout(TimeoutError):
    """정해진 시간 안에 끝나지 않은 호출."""


def call_with_timeout(fn, seconds: float, *args, **kwargs):
    """fn 을 별도 스레드에서 돌리고 seconds 안에 안 끝나면 CallTimeout 을 낸다.

    타임아웃이 없는 라이브러리(FinanceDataReader 등)용. 늦게 끝난 스레드는 버려진다(daemon).
    """
    box: dict = {}

    def _run() -> None:
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - 호출한 쪽으로 그대로 넘긴다
            box["error"] = exc

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(max(0.1, float(seconds)))
    if th.is_alive():
        raise CallTimeout(f"{seconds:.0f}초 안에 응답이 없습니다")
    if "error" in box:
        raise box["error"]
    return box.get("value")


_local = threading.local()


def set_deadline(at_monotonic: float | None) -> None:
    """현재 스레드의 종목별 마감 시각(time.monotonic 기준). None 이면 제한 없음."""
    _local.deadline = at_monotonic


def deadline_passed() -> bool:
    """마감이 지났으면 재시도를 멈추는 데 쓴다."""
    at = getattr(_local, "deadline", None)
    return at is not None and time.monotonic() > at
