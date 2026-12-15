from __future__ import annotations

import argparse
import concurrent.futures
import math
import random
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime

import util.push_util as push_util
import util.zepp_helper as zeppHelper
from util.config_store import (
    AccountConfig,
    DataPaths,
    ensure_config_file,
    is_placeholder_config,
    load_config,
    load_state,
    load_tokens,
    resolve_paths,
    run_file_lock,
    save_state,
    save_tokens,
)
from util.scheduler import DaemonScheduler
from util.time_util import format_now, get_beijing_time, get_timestamp_ms


def desensitize_user_name(user: str) -> str:
    """Mask phone number or email for safe log output."""
    if len(user) <= 8:
        ln = max(math.floor(len(user) / 3), 1)
        return f"{user[:ln]}***{user[-ln:]}"
    return f"{user[:3]}****{user[-4:]}"


class MiMotionRunner:
    """Execute login (with 3-tier token fallback) and step submission for one account."""

    def __init__(
        self,
        user: str,
        password: str,
        user_tokens: dict,
        tokens_lock: threading.Lock | None = None,
    ):
        self.user_id: str | None = None
        self.device_id: str = str(uuid.uuid4())
        self.user_tokens = user_tokens
        self.tokens_lock = tokens_lock or threading.Lock()
        self.invalid = False
        self.auth_failed = False
        self.error = ""
        self.last_error = ""
        self.log_str = ""

        raw_user = str(user).strip()
        raw_password = str(password)
        if not raw_user or not raw_password:
            self.error = "用户名或密码填写有误！"
            self.invalid = True
        self.password = raw_password

        if raw_user.startswith("+86") or "@" in raw_user or not raw_user:
            normalized_user = raw_user
        else:
            normalized_user = "+86" + raw_user
        self.is_phone = normalized_user.startswith("+86")
        self.user = normalized_user

    def _get_cached_token(self) -> dict | None:
        with self.tokens_lock:
            entry = self.user_tokens.get(self.user)
            return dict(entry) if isinstance(entry, dict) else None

    def _update_cached_token(self, entry: dict) -> None:
        with self.tokens_lock:
            self.user_tokens[self.user] = entry

    def login(self) -> str | None:
        user_token_info = self._get_cached_token()
        if user_token_info is not None:
            access_token = user_token_info.get("access_token")
            login_token = user_token_info.get("login_token")
            app_token = user_token_info.get("app_token")
            cached_device_id = user_token_info.get("device_id")
            self.device_id = str(cached_device_id) if cached_device_id else str(uuid.uuid4())
            user_token_info["device_id"] = self.device_id
            self.user_id = user_token_info.get("user_id")

            ok, _msg = zeppHelper.check_app_token(app_token)
            if ok and app_token and self.user_id:
                self.log_str += "使用本地保存的 app_token\n"
                self._update_cached_token(user_token_info)
                return app_token
            if ok and app_token and not self.user_id:
                self.log_str += "本地 app_token 缺少 user_id，重新登录补全\n"

            self.log_str += f"app_token失效 重新获取 last grant time: {user_token_info.get('app_token_time')}\n"
            if login_token and self.user_id:
                app_token, msg = zeppHelper.grant_app_token(login_token)
            else:
                app_token, msg = None, "缺少login_token或user_id"

            if app_token is not None:
                self.log_str += "重新获取 app_token 成功\n"
                user_token_info["app_token"] = app_token
                user_token_info["app_token_time"] = get_timestamp_ms()
                self._update_cached_token(user_token_info)
                return app_token

            self.log_str += f"login_token 失效 重新获取 last grant time: {user_token_info.get('login_token_time')}\n"
            if access_token:
                new_login_token, new_app_token, new_user_id, msg = zeppHelper.grant_login_tokens(
                    access_token, self.device_id, self.is_phone
                )
            else:
                new_login_token, new_app_token, new_user_id, msg = None, None, None, "缺少access_token"

            if new_login_token is not None and new_app_token is not None:
                now_ms = get_timestamp_ms()
                user_token_info["login_token"] = new_login_token
                user_token_info["app_token"] = new_app_token
                user_token_info["user_id"] = new_user_id
                user_token_info["login_token_time"] = now_ms
                user_token_info["app_token_time"] = now_ms
                self.user_id = new_user_id
                self._update_cached_token(user_token_info)
                return new_app_token

            self.log_str += f"access_token 已失效：{msg} last grant time:{user_token_info.get('access_token_time')}\n"

        # Tier 4: fresh password login
        access_token, msg = zeppHelper.login_access_token(self.user, self.password)
        if access_token is None:
            self.last_error = f"登录获取accessToken失败：{msg}"
            self.log_str += f"{self.last_error}\n"
            if msg and msg.startswith("获取accessToken失败"):
                self.auth_failed = True
            return None

        login_token, app_token, user_id, msg = zeppHelper.grant_login_tokens(
            access_token, self.device_id, self.is_phone
        )
        if login_token is None or app_token is None or user_id is None:
            self.last_error = f"登录提取的 access_token 无效：{msg}"
            self.log_str += f"{self.last_error}\n"
            return None

        now_ms = get_timestamp_ms()
        self.user_id = user_id
        new_entry = {
            "access_token": access_token,
            "login_token": login_token,
            "app_token": app_token,
            "user_id": user_id,
            "access_token_time": now_ms,
            "login_token_time": now_ms,
            "app_token_time": now_ms,
            "device_id": str(self.device_id),
        }
        self._update_cached_token(new_entry)
        return app_token

    def login_and_post_step(self, min_step: int, max_step: int, dry_run: bool = False) -> tuple[str, bool]:
        if self.invalid:
            return "账号或密码配置有误", False

        step = str(random.randint(min_step, max_step))
        if dry_run:
            self.log_str += f"[DRY-RUN] 计划随机步数范围({min_step}~{max_step}) 随机值:{step}，跳过线上接口调用\n"
            return f"[DRY-RUN] 模拟修改步数（{step}）", True

        app_token = self.login()
        if app_token is None or not self.user_id:
            if self.last_error:
                return f"登录失败：{self.last_error}", False
            return "登录失败！", False

        self.log_str += f"已设置为随机步数范围({min_step}~{max_step}) 随机值:{step}\n"
        ok, msg = zeppHelper.post_fake_brand_data(step, app_token, self.user_id)
        return f"修改步数（{step}）[{msg}]", ok


def run_single_account(
    total: int,
    idx: int,
    account: AccountConfig,
    user_tokens: dict,
    tokens_lock: threading.Lock,
    retry_attempts: int = 3,
    retry_backoff_seconds: float = 2.0,
    dry_run: bool = False,
) -> dict:
    idx_info = f"[{idx + 1}/{total}]"
    masked_user = desensitize_user_name(account.user)
    attempts = 1 if dry_run else max(1, retry_attempts)

    last_msg = "未知错误"
    log_chunks: list[str] = [f"[{format_now()}]\n{idx_info}账号：{masked_user}\n"]

    for attempt in range(1, attempts + 1):
        try:
            runner = MiMotionRunner(account.user, account.password, user_tokens, tokens_lock)
            exec_msg, success = runner.login_and_post_step(
                account.min_step,
                account.max_step,
                dry_run=dry_run,
            )
            if runner.log_str:
                log_chunks.append(runner.log_str)
            log_chunks.append(f"{exec_msg}\n")
            last_msg = exec_msg

            if success:
                print("".join(log_chunks))
                return {"user": masked_user, "success": True, "msg": exec_msg}
            if runner.invalid or runner.auth_failed:
                break
        except Exception:
            err_trace = traceback.format_exc()
            log_chunks.append(f"执行异常:{err_trace}\n")
            last_msg = f"执行异常:{err_trace.splitlines()[-1]}"

        if attempt < attempts:
            wait_sec = retry_backoff_seconds * (2 ** (attempt - 1))
            log_chunks.append(f"第 {attempt}/{attempts} 次尝试失败，{wait_sec:.1f} 秒后重试...\n")
            if wait_sec > 0:
                time.sleep(wait_sec)

    print("".join(log_chunks))
    return {"user": masked_user, "success": False, "msg": last_msg}


def execute_once(
    paths: DataPaths,
    trigger: str = "manual",
    scheduled_at: datetime | None = None,
    dry_run: bool = False,
    notify: bool = True,
) -> tuple[bool, str]:
    """Load config/tokens under file lock, execute all accounts, persist tokens/state, and notify."""
    with run_file_lock(paths.lock_path):
        ensure_config_file(paths.config_path)
        cfg = load_config(paths.config_path)
        if is_placeholder_config(cfg):
            msg = f"配置文件 {paths.config_path} 仍为占位示例或未配置有效账号，跳过执行"
            print(msg)
            return False, msg

        user_tokens = load_tokens(paths.tokens_path)
        tokens_lock = threading.Lock()
        total = len(cfg.accounts)
        exec_results: list[dict] = []

        if cfg.use_concurrent and total > 1:
            with concurrent.futures.ThreadPoolExecutor() as executor:
                exec_results = list(
                    executor.map(
                        lambda pair: run_single_account(
                            total,
                            pair[0],
                            pair[1],
                            user_tokens,
                            tokens_lock,
                            retry_attempts=cfg.retry_attempts,
                            retry_backoff_seconds=cfg.retry_backoff_seconds,
                            dry_run=dry_run,
                        ),
                        enumerate(cfg.accounts),
                    )
                )
        else:
            for idx, account in enumerate(cfg.accounts):
                exec_results.append(
                    run_single_account(
                        total,
                        idx,
                        account,
                        user_tokens,
                        tokens_lock,
                        retry_attempts=cfg.retry_attempts,
                        retry_backoff_seconds=cfg.retry_backoff_seconds,
                        dry_run=dry_run,
                    )
                )
                if idx + 1 < total and cfg.sleep_gap > 0 and not dry_run:
                    time.sleep(cfg.sleep_gap)

        if not dry_run:
            save_tokens(paths.tokens_path, user_tokens)

        executed_at = get_beijing_time()
        success_count = sum(1 for r in exec_results if r.get("success") is True)
        all_ok = success_count == total
        summary = f"执行账号总数{total}，成功：{success_count}，失败：{total - success_count}"
        print(summary)

        if not dry_run:
            state = load_state(paths.state_path)
            today_str = executed_at.strftime("%Y-%m-%d")
            if trigger in {"schedule", "startup"}:
                state["last_scheduled_date"] = today_str
                state["last_scheduled_at"] = executed_at.isoformat()
                state["last_scheduled_status"] = "success" if all_ok else "partial_or_failed"
                state["last_scheduled_summary"] = summary
            else:
                state["last_manual_at"] = executed_at.isoformat()
                state["last_manual_status"] = "success" if all_ok else "partial_or_failed"
                state["last_manual_summary"] = summary
            save_state(paths.state_path, state)

            if notify:
                push_util.push_results(
                    exec_results,
                    summary,
                    cfg.notify,
                    trigger=trigger,
                    scheduled_at=scheduled_at,
                    executed_at=executed_at,
                )

        return all_ok, summary


def print_status(paths: DataPaths) -> int:
    """Print current configuration, cached token info, and schedule state."""
    print(f"当前北京时间: {format_now()}")
    print(f"数据目录: {paths.data_dir}")
    print(f"配置文件: {paths.config_path} ({'存在' if paths.config_path.exists() else '不存在'})")

    if paths.config_path.exists():
        try:
            cfg = load_config(paths.config_path)
            placeholder = is_placeholder_config(cfg)
            print(f"配置状态: {'占位示例（待编辑）' if placeholder else '已就绪'}")
            print(f"定时窗口: 每天北京时间 {cfg.schedule.window_start} ~ {cfg.schedule.window_end} (run_on_start={cfg.schedule.run_on_start})")
            print(f"账号数量: {len(cfg.accounts)}")
            tokens = load_tokens(paths.tokens_path)
            for idx, acc in enumerate(cfg.accounts, start=1):
                norm = acc.user if (acc.user.startswith("+86") or "@" in acc.user or not acc.user) else "+86" + acc.user
                tinfo = tokens.get(norm)
                if isinstance(tinfo, dict) and tinfo.get("app_token"):
                    token_state = f"已缓存 app_token (time={tinfo.get('app_token_time')})"
                else:
                    token_state = "未缓存"
                print(
                    f"  [{idx}] {desensitize_user_name(acc.user)} "
                    f"步数={acc.min_step}~{acc.max_step} Token={token_state}"
                )
        except Exception as exc:
            print(f"配置解析错误: {exc}")

    state = load_state(paths.state_path)
    if state:
        print(f"下次计划执行: {state.get('scheduled_at', '未排期')}")
        print(
            f"最近定时执行: {state.get('last_scheduled_at', '无')} "
            f"[{state.get('last_scheduled_status', '-')}] {state.get('last_scheduled_summary', '')}"
        )
        if state.get("last_manual_at"):
            print(
                f"最近手动执行: {state.get('last_manual_at')} "
                f"[{state.get('last_manual_status', '-')}] {state.get('last_manual_summary', '')}"
            )
    else:
        print("运行状态: 尚无 state.json 记录")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="mimotion 私有化自动刷步数服务")
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("daemon", help="启动每日随机时间窗口守护进程（默认）")

    run_parser = subparsers.add_parser("run", help="立即执行一次刷步数任务")
    run_parser.add_argument("--dry-run", action="store_true", help="仅验证配置并生成随机步数，不调用线上接口与推送")
    run_parser.add_argument("--no-notify", action="store_true", help="本次执行不发送消息推送")

    subparsers.add_parser("status", help="查看当前配置、Token缓存与排期状态")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "daemon"
    paths = resolve_paths()

    if command == "daemon":
        scheduler = DaemonScheduler(
            paths=paths,
            run_callback=lambda trigger, scheduled_at: execute_once(
                paths,
                trigger=trigger,
                scheduled_at=scheduled_at,
                dry_run=False,
                notify=True,
            ),
        )
        return scheduler.run_forever()

    if command == "run":
        ok, _ = execute_once(
            paths,
            trigger="manual",
            scheduled_at=None,
            dry_run=args.dry_run,
            notify=not args.no_notify,
        )
        return 0 if ok else 1

    if command == "status":
        return print_status(paths)

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
