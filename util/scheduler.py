from __future__ import annotations

import random
import re
import signal
import threading
import time
import traceback
from datetime import datetime, timedelta
from typing import Callable

from util.config_store import (
    AppConfig,
    DataPaths,
    ensure_config_file,
    is_placeholder_config,
    load_config,
    load_state,
    run_file_lock,
    save_state,
)
from util.time_util import SHANGHAI_TZ, format_now, get_beijing_time

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
CATCH_UP_GRACE = timedelta(minutes=5)


def parse_hhmm(value: str) -> tuple[int, int]:
    """Parse HH:MM 24-hour string into (hour, minute)."""
    match = _HHMM_RE.match(value.strip())
    if not match:
        raise ValueError(f"无效时间格式 '{value}'，应为 HH:MM（例如 09:00）")
    return int(match.group(1)), int(match.group(2))


def _window_bounds(
    day: datetime,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
) -> tuple[datetime, datetime, datetime]:
    """Return (start_dt, pick_end_dt, catch_up_end_dt) for a day in Asia/Shanghai."""
    base = day.astimezone(SHANGHAI_TZ).replace(second=0, microsecond=0)
    start_dt = base.replace(hour=start_hm[0], minute=start_hm[1])
    if start_hm == end_hm:
        pick_end_dt = start_dt
    else:
        pick_end_dt = base.replace(hour=end_hm[0], minute=end_hm[1], second=59)
    if start_dt > pick_end_dt:
        raise ValueError(
            f"计划时间窗口非法: window_start ({start_hm[0]:02d}:{start_hm[1]:02d}) "
            f"晚于 window_end ({end_hm[0]:02d}:{end_hm[1]:02d})"
        )
    catch_up_end_dt = pick_end_dt + CATCH_UP_GRACE
    return start_dt, pick_end_dt, catch_up_end_dt


def _pick_random_in_range(start_dt: datetime, end_dt: datetime) -> datetime:
    if start_dt >= end_dt:
        return start_dt.replace(microsecond=0)
    span_seconds = int((end_dt - start_dt).total_seconds())
    offset = random.randint(0, span_seconds)
    return (start_dt + timedelta(seconds=offset)).replace(microsecond=0)


def _parse_persisted_scheduled_at(
    state: dict,
    expected_date: str,
    start_dt: datetime,
    end_dt: datetime,
) -> datetime | None:
    if state.get("scheduled_date") != expected_date:
        return None
    raw_at = state.get("scheduled_at")
    if not raw_at:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw_at))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
        else:
            parsed = parsed.astimezone(SHANGHAI_TZ)
    except ValueError:
        return None
    if start_dt <= parsed <= end_dt:
        return parsed
    return None


def compute_next_schedule(
    now: datetime,
    window_start: str,
    window_end: str,
    state: dict,
) -> tuple[datetime, bool]:
    """
    Compute the next scheduled execution datetime in Asia/Shanghai.
    Returns (target_dt, should_run_immediately).
    """
    now_bj = now.astimezone(SHANGHAI_TZ)
    start_hm = parse_hhmm(window_start)
    end_hm = parse_hhmm(window_end)

    today_str = now_bj.strftime("%Y-%m-%d")
    today_start, today_pick_end, today_catch_up_end = _window_bounds(now_bj, start_hm, end_hm)
    tomorrow_dt = now_bj + timedelta(days=1)
    tomorrow_str = tomorrow_dt.strftime("%Y-%m-%d")
    tomorrow_start, tomorrow_pick_end, _ = _window_bounds(tomorrow_dt, start_hm, end_hm)

    # Already ran today's schedule -> keep or pick tomorrow's slot
    if state.get("last_scheduled_date") == today_str:
        persisted_tomorrow = _parse_persisted_scheduled_at(
            state, tomorrow_str, tomorrow_start, tomorrow_pick_end
        )
        if persisted_tomorrow is not None:
            return persisted_tomorrow, False
        return _pick_random_in_range(tomorrow_start, tomorrow_pick_end), False

    # Not yet executed today -> check if a valid target for today already exists
    persisted_today = _parse_persisted_scheduled_at(
        state, today_str, today_start, today_pick_end
    )
    if persisted_today is not None:
        if now_bj < persisted_today:
            return persisted_today, False
        if persisted_today <= now_bj <= today_catch_up_end:
            return persisted_today, True
        return _pick_random_in_range(tomorrow_start, tomorrow_pick_end), False

    # No valid persisted target for today yet
    if now_bj < today_start:
        return _pick_random_in_range(today_start, today_pick_end), False
    if today_start <= now_bj <= today_pick_end:
        return _pick_random_in_range(now_bj.replace(microsecond=0), today_pick_end), False
    return _pick_random_in_range(tomorrow_start, tomorrow_pick_end), False


class DaemonScheduler:
    """Long-running daemon executing daily random-window runs and SIGUSR1 manual runs."""

    def __init__(
        self,
        paths: DataPaths,
        run_callback: Callable[[str, datetime | None], tuple[bool, str]],
        tick_seconds: float = 30.0,
    ):
        self.paths = paths
        self.run_callback = run_callback
        self.tick_seconds = tick_seconds
        self.stop_event = threading.Event()
        self.manual_trigger_event = threading.Event()
        self._stop_signal: int | None = None
        self._manual_signal: int | None = None
        self._last_config_warn_key: tuple[int | None, str] | None = None

    def install_signal_handlers(self) -> None:
        def _handle_stop(signum, _frame):
            self._stop_signal = signum
            self.stop_event.set()

        def _handle_manual(signum, _frame):
            self._manual_signal = signum
            self.manual_trigger_event.set()

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, _handle_manual)

    def write_heartbeat(self) -> None:
        self.paths.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        self.paths.heartbeat_path.write_text(f"{int(time.time())}\n", encoding="utf-8")

    def _load_ready_config(self) -> AppConfig | None:
        seeded = ensure_config_file(self.paths.config_path)
        if seeded:
            print(f"[{format_now()}] 已初始化默认配置文件: {self.paths.config_path}，请编辑填入账号密码")

        try:
            mtime_ns = self.paths.config_path.stat().st_mtime_ns
        except OSError:
            mtime_ns = None

        try:
            cfg = load_config(self.paths.config_path)
        except Exception as exc:
            warn_key = (mtime_ns, f"err:{exc}")
            if self._last_config_warn_key != warn_key:
                print(f"[{format_now()}] 配置读取失败 ({self.paths.config_path}): {exc}，等待修正...")
                self._last_config_warn_key = warn_key
            return None

        if is_placeholder_config(cfg):
            warn_key = (mtime_ns, "placeholder")
            if self._last_config_warn_key != warn_key:
                print(
                    f"[{format_now()}] 检测到 {self.paths.config_path} 仍为占位示例或未配置账号，"
                    "守护进程等待中（修改保存后会自动生效，无需重启容器）..."
                )
                self._last_config_warn_key = warn_key
            return None

        self._last_config_warn_key = None
        return cfg

    def _sync_schedule_state(self, cfg: AppConfig, now_bj: datetime) -> tuple[datetime, bool, dict]:
        with run_file_lock(self.paths.lock_path):
            state = load_state(self.paths.state_path)
            target_dt, catch_up = compute_next_schedule(
                now_bj,
                cfg.schedule.window_start,
                cfg.schedule.window_end,
                state,
            )
            target_date = target_dt.strftime("%Y-%m-%d")
            target_iso = target_dt.isoformat()
            if state.get("scheduled_date") != target_date or state.get("scheduled_at") != target_iso:
                state["scheduled_date"] = target_date
                state["scheduled_at"] = target_iso
                state["window_start"] = cfg.schedule.window_start
                state["window_end"] = cfg.schedule.window_end
                save_state(self.paths.state_path, state)
                print(
                    f"[{format_now()}] 已排期下次自动执行：{target_dt.strftime('%Y-%m-%d %H:%M:%S')} "
                    f"(北京时间窗口 {cfg.schedule.window_start}~{cfg.schedule.window_end})"
                )
            return target_dt, catch_up, state

    def _safe_run_callback(self, trigger: str, scheduled_at: datetime | None) -> bool:
        try:
            self.run_callback(trigger, scheduled_at)
            return True
        except Exception:
            print(f"[{format_now()}] 执行回调异常 ({trigger}):\n{traceback.format_exc()}")
            return False

    def run_forever(self) -> int:
        self.install_signal_handlers()
        print(f"[{format_now()}] mimotion 守护进程启动，数据目录: {self.paths.data_dir}")
        self.write_heartbeat()

        startup_checked = False
        while not self.stop_event.is_set():
            self.write_heartbeat()
            cfg = self._load_ready_config()
            if cfg is None:
                self._wait_tick()
                continue

            now_bj = get_beijing_time()

            if not startup_checked:
                startup_checked = True
                if cfg.schedule.run_on_start:
                    state = load_state(self.paths.state_path)
                    today_str = now_bj.strftime("%Y-%m-%d")
                    if state.get("last_scheduled_date") != today_str:
                        print(f"[{format_now()}] RUN_ON_START=true，执行启动触发任务...")
                        self._safe_run_callback("startup", None)
                        now_bj = get_beijing_time()

            if self.manual_trigger_event.is_set():
                sig = self._manual_signal
                self.manual_trigger_event.clear()
                print(f"[{format_now()}] 收到手动触发信号 ({sig})，立即执行...")
                self._safe_run_callback("manual", None)
                now_bj = get_beijing_time()

            try:
                target_dt, catch_up, _ = self._sync_schedule_state(cfg, now_bj)
            except ValueError as exc:
                print(f"[{format_now()}] 定时窗口配置错误: {exc}，等待修正...")
                self._wait_tick()
                continue

            if catch_up or now_bj >= target_dt:
                label = "窗口内重启补跑" if catch_up else "到达计划时间"
                print(f"[{format_now()}] {label}（计划 {target_dt.strftime('%Y-%m-%d %H:%M:%S')}），开始执行...")
                today_str = now_bj.strftime("%Y-%m-%d")
                ran_ok = self._safe_run_callback("schedule", target_dt)
                after_bj = get_beijing_time()
                updated_state = load_state(self.paths.state_path)
                if not ran_ok or updated_state.get("last_scheduled_date") != today_str:
                    # Prevent tight loop when callback failed or skipped without recording today's date
                    self._wait_tick()
                    continue
                try:
                    self._sync_schedule_state(cfg, after_bj)
                except ValueError:
                    pass
                continue

            remaining = max(0.5, (target_dt - now_bj).total_seconds())
            sleep_for = min(self.tick_seconds, remaining)
            self._wait_for(sleep_for)

        if self._stop_signal is not None:
            print(f"[{format_now()}] 收到退出信号 ({self._stop_signal})，正在优雅停止...")
        print(f"[{format_now()}] mimotion 守护进程已退出")
        return 0

    def _wait_tick(self) -> None:
        self._wait_for(self.tick_seconds)

    def _wait_for(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self.stop_event.is_set() and not self.manual_trigger_event.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            self.stop_event.wait(timeout=min(1.0, left))
