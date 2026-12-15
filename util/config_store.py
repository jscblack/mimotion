from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from util.time_util import get_beijing_time

PLACEHOLDER_USERS = {
    "",
    "your_phone_or_email",
}
PLACEHOLDER_PASSWORDS = {
    "",
    "your_password",
}


@dataclass(frozen=True)
class DataPaths:
    data_dir: Path
    config_path: Path
    tokens_path: Path
    state_path: Path
    lock_path: Path
    heartbeat_path: Path


@dataclass
class AccountConfig:
    user: str
    password: str
    min_step: int = 18000
    max_step: int = 25000


@dataclass
class ScheduleConfig:
    window_start: str = "09:00"
    window_end: str = "11:59"
    run_on_start: bool = False


@dataclass
class NotifyConfig:
    push_plus_token: str = ""
    push_plus_max: int = 30
    wechat_webhook_key: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_proxy: str = ""
    telegram_api_base: str = "https://api.telegram.org"


@dataclass
class AppConfig:
    accounts: list[AccountConfig] = field(default_factory=list)
    sleep_gap: float = 5.0
    use_concurrent: bool = False
    retry_attempts: int = 3
    retry_backoff_seconds: float = 2.0
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)


def resolve_data_dir() -> Path:
    """Resolve persistent data directory from DATA_DIR env or standard defaults."""
    env_dir = os.environ.get("DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    container_default = Path("/app/data")
    if container_default.exists():
        return container_default
    return Path.cwd() / "data"


def resolve_paths() -> DataPaths:
    """Resolve config, token, state, lock, and heartbeat paths."""
    data_dir = resolve_data_dir()
    config_override = os.environ.get("CONFIG_PATH", "").strip()
    tokens_override = os.environ.get("TOKENS_PATH", "").strip()
    state_override = os.environ.get("STATE_PATH", "").strip()
    heartbeat_override = os.environ.get("HEARTBEAT_PATH", "").strip()

    config_path = Path(config_override) if config_override else data_dir / "config.json"
    tokens_path = Path(tokens_override) if tokens_override else data_dir / "tokens.json"
    state_path = Path(state_override) if state_override else data_dir / "state.json"
    heartbeat_path = Path(heartbeat_override) if heartbeat_override else Path("/tmp/.mimotion_heartbeat")

    return DataPaths(
        data_dir=data_dir,
        config_path=config_path,
        tokens_path=tokens_path,
        state_path=state_path,
        lock_path=data_dir / ".run.lock",
        heartbeat_path=heartbeat_path,
    )


def ensure_config_file(config_path: Path, example_path: Path | None = None) -> bool:
    """Ensure parent dirs exist; seed config.json from example if missing. Return True if seeded."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.exists():
        return False

    if example_path is None:
        example_path = Path(__file__).resolve().parent.parent / "config.example.json"
    if not example_path.exists():
        return False

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".config.seed.", dir=str(config_path.parent))
    try:
        os.close(tmp_fd)
        shutil.copyfile(example_path, tmp_name)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, config_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return True


def _as_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _as_int(value: object, default: int) -> int:
    if value is None or str(value).strip() == "":
        return default
    return int(str(value).strip())


def _as_float(value: object, default: float) -> float:
    if value is None or str(value).strip() == "":
        return default
    return float(str(value).strip())


def _clean_str(value: object, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    if text.upper() == "NO":
        return ""
    return text


def _parse_accounts(raw: dict) -> list[AccountConfig]:
    default_min = _as_int(raw.get("min_step", raw.get("MIN_STEP")), 18000)
    default_max = _as_int(raw.get("max_step", raw.get("MAX_STEP")), 25000)
    if default_min > default_max:
        raise ValueError(f"MIN_STEP ({default_min}) cannot exceed MAX_STEP ({default_max})")

    accounts: list[AccountConfig] = []
    if isinstance(raw.get("accounts"), list):
        for idx, item in enumerate(raw["accounts"]):
            if not isinstance(item, dict):
                raise ValueError(f"accounts[{idx}] must be an object")
            user = str(item.get("user", "")).strip()
            password = str(item.get("password", ""))
            min_step = _as_int(item.get("min_step"), default_min)
            max_step = _as_int(item.get("max_step"), default_max)
            if min_step > max_step:
                raise ValueError(f"accounts[{idx}] min_step ({min_step}) > max_step ({max_step})")
            accounts.append(
                AccountConfig(
                    user=user,
                    password=password,
                    min_step=min_step,
                    max_step=max_step,
                )
            )
        return accounts

    # Backward compatibility with flat GitHub Actions CONFIG keys (USER / PWD split by '#')
    users_raw = raw.get("USER")
    pwds_raw = raw.get("PWD")
    if users_raw is not None or pwds_raw is not None:
        user_list = [u.strip() for u in str(users_raw or "").split("#")]
        pwd_list = [p for p in str(pwds_raw or "").split("#")]
        if len(user_list) != len(pwd_list):
            raise ValueError(f"USER count ({len(user_list)}) does not match PWD count ({len(pwd_list)})")
        for user, password in zip(user_list, pwd_list):
            if not user and not password:
                continue
            accounts.append(
                AccountConfig(
                    user=user,
                    password=password,
                    min_step=default_min,
                    max_step=default_max,
                )
            )
    return accounts


def load_config(config_path: Path) -> AppConfig:
    """Load and validate plaintext config.json, applying optional environment overrides."""
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with config_path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("config.json root must be a JSON object")

    accounts = _parse_accounts(raw)

    raw_schedule = raw.get("schedule") if isinstance(raw.get("schedule"), dict) else {}
    window_start = _clean_str(
        os.environ.get("SCHEDULE_WINDOW_START") or raw_schedule.get("window_start") or raw.get("SCHEDULE_WINDOW_START"),
        "09:00",
    )
    window_end = _clean_str(
        os.environ.get("SCHEDULE_WINDOW_END") or raw_schedule.get("window_end") or raw.get("SCHEDULE_WINDOW_END"),
        "11:59",
    )
    env_run_on_start = os.environ.get("RUN_ON_START", "").strip()
    run_on_start = _as_bool(
        env_run_on_start if env_run_on_start != "" else raw_schedule.get("run_on_start", raw.get("RUN_ON_START")),
        False,
    )

    raw_notify = raw.get("notify") if isinstance(raw.get("notify"), dict) else {}
    tg_proxy = _clean_str(
        os.environ.get("TELEGRAM_PROXY")
        or raw_notify.get("telegram_proxy")
        or raw.get("TELEGRAM_PROXY"),
        "",
    )
    tg_api_base = _clean_str(
        os.environ.get("TELEGRAM_API_BASE")
        or raw_notify.get("telegram_api_base")
        or raw.get("TELEGRAM_API_BASE"),
        "https://api.telegram.org",
    ).rstrip("/")

    notify = NotifyConfig(
        push_plus_token=_clean_str(raw_notify.get("push_plus_token") or raw.get("PUSH_PLUS_TOKEN"), ""),
        push_plus_max=_as_int(raw_notify.get("push_plus_max", raw.get("PUSH_PLUS_MAX")), 30),
        wechat_webhook_key=_clean_str(
            raw_notify.get("wechat_webhook_key") or raw.get("PUSH_WECHAT_WEBHOOK_KEY"), ""
        ),
        telegram_bot_token=_clean_str(
            raw_notify.get("telegram_bot_token") or raw.get("TELEGRAM_BOT_TOKEN"), ""
        ),
        telegram_chat_id=_clean_str(
            raw_notify.get("telegram_chat_id") or raw.get("TELEGRAM_CHAT_ID"), ""
        ),
        telegram_proxy=tg_proxy,
        telegram_api_base=tg_api_base or "https://api.telegram.org",
    )

    sleep_gap = _as_float(raw.get("sleep_gap", raw.get("SLEEP_GAP")), 5.0)
    use_concurrent = _as_bool(raw.get("use_concurrent", raw.get("USE_CONCURRENT")), False)
    retry_attempts = max(1, _as_int(raw.get("retry_attempts"), 3))
    retry_backoff_seconds = max(0.0, _as_float(raw.get("retry_backoff_seconds"), 2.0))

    return AppConfig(
        accounts=accounts,
        sleep_gap=max(0.0, sleep_gap),
        use_concurrent=use_concurrent,
        retry_attempts=retry_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
        schedule=ScheduleConfig(
            window_start=window_start,
            window_end=window_end,
            run_on_start=run_on_start,
        ),
        notify=notify,
    )


def is_placeholder_config(cfg: AppConfig) -> bool:
    """Return True when config has no accounts or every account is still the example placeholder."""
    if not cfg.accounts:
        return True
    return all(
        acc.user.strip() in PLACEHOLDER_USERS and acc.password in PLACEHOLDER_PASSWORDS
        for acc in cfg.accounts
    )


def atomic_write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    """Atomically write UTF-8 JSON to disk with fsync and explicit permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _load_json_dict(path: Path, backup_corrupt: bool = False) -> dict:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        raise ValueError(f"Expected JSON object in {path.name}, got {type(data).__name__}")
    except Exception as exc:
        if backup_corrupt:
            stamp = get_beijing_time().strftime("%Y%m%d%H%M%S")
            backup_path = path.with_name(f"{path.name}.corrupt.{stamp}")
            try:
                shutil.copy2(path, backup_path)
                print(f"警告: {path} 损坏 ({exc})，已备份至 {backup_path} 并重置")
            except OSError:
                print(f"警告: {path} 损坏 ({exc})，重置为空")
        return {}


def load_tokens(tokens_path: Path) -> dict:
    """Load plaintext tokens.json."""
    return _load_json_dict(tokens_path, backup_corrupt=True)


def save_tokens(tokens_path: Path, tokens: dict) -> None:
    """Persist plaintext tokens.json atomically with 0600 permissions."""
    atomic_write_json(tokens_path, tokens, mode=0o600)


def load_state(state_path: Path) -> dict:
    """Load scheduler/run state.json."""
    return _load_json_dict(state_path, backup_corrupt=True)


def save_state(state_path: Path, state: dict) -> None:
    """Persist scheduler/run state.json atomically."""
    atomic_write_json(state_path, state, mode=0o600)


@contextlib.contextmanager
def run_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory file lock so daemon and manual CLI never collide."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
