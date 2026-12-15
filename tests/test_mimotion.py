from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import requests

import main as app_main
from util import aes_help, config_store, push_util, scheduler, time_util, zepp_helper
from util.time_util import SHANGHAI_TZ


class TestAesHelp(unittest.TestCase):
    def test_fixed_iv_round_trip(self) -> None:
        plaintext = b"emailOrPhone=test&password=secret"
        encrypted = aes_help.encrypt_data(plaintext, aes_help.HM_AES_KEY, aes_help.HM_AES_IV)
        decrypted = aes_help.decrypt_data(encrypted, aes_help.HM_AES_KEY, aes_help.HM_AES_IV)
        self.assertEqual(decrypted, plaintext)

    def test_random_iv_round_trip(self) -> None:
        plaintext = b'{"hello": "world"}'
        encrypted = aes_help.encrypt_data(plaintext, aes_help.HM_AES_KEY, None)
        self.assertGreater(len(encrypted), 16)
        decrypted = aes_help.decrypt_data(encrypted, aes_help.HM_AES_KEY, None)
        self.assertEqual(decrypted, plaintext)


class TestZeppHelper(unittest.TestCase):
    def test_post_fake_brand_data_uses_real_beijing_date_across_utc_midnight(self) -> None:
        # 2026-12-15 20:00 UTC is 2026-12-16 04:00 Asia/Shanghai
        utc_evening = datetime(2026, 12, 15, 20, 0, 0, tzinfo=timezone.utc)
        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = {"message": "success"}

        captured: dict = {}

        def fake_request(self, method, url, **kwargs):
            captured["trust_env"] = self.trust_env
            captured["kwargs"] = kwargs
            return fake_resp

        with mock.patch("util.time_util.datetime") as dt_mock, \
             mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9999", "HTTPS_PROXY": "http://127.0.0.1:9999"}), \
             mock.patch.object(requests.Session, "request", autospec=True, side_effect=fake_request):
            dt_mock.now.side_effect = lambda tz=None: utc_evening.astimezone(tz) if tz else utc_evening
            ok, msg = zepp_helper.post_fake_brand_data("21345", "app_tok_secret", "uid_1")

        self.assertTrue(ok)
        self.assertEqual(msg, "success")
        self.assertFalse(captured["trust_env"])
        self.assertEqual(captured["kwargs"]["timeout"], zepp_helper.DEFAULT_TIMEOUT)
        self.assertIn("2026-12-16", captured["kwargs"]["data"])
        self.assertNotIn("2026-12-15", captured["kwargs"]["data"])
        self.assertIn("21345", captured["kwargs"]["data"])

    def test_grant_app_token_redacts_login_token_on_request_exception(self) -> None:
        secret = "LOGIN_TOKEN_SUPER_SECRET"
        exc = requests.RequestException(f"Failed for url https://account-cn.huami.com/v1/client/app_tokens?login_token={secret}")
        with mock.patch.object(requests.Session, "request", side_effect=exc):
            tok, err = zepp_helper.grant_app_token(secret)
        self.assertIsNone(tok)
        self.assertIsNotNone(err)
        self.assertNotIn(secret, err or "")
        self.assertIn("****", err or "")


class TestConfigStore(unittest.TestCase):
    def test_load_structured_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {"user": "13800138009", "password": "pw1 ", "min_step": 10000, "max_step": 12000}
                        ],
                        "schedule": {"window_start": "08:00", "window_end": "09:00", "run_on_start": False},
                        "notify": {"telegram_bot_token": "tok", "telegram_chat_id": "123"},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "SCHEDULE_WINDOW_START": "09:15",
                    "SCHEDULE_WINDOW_END": "11:45",
                    "RUN_ON_START": "true",
                    "TELEGRAM_PROXY": "http://127.0.0.1:7890",
                },
                clear=False,
            ):
                cfg = config_store.load_config(cfg_path)

            self.assertFalse(config_store.is_placeholder_config(cfg))
            self.assertEqual(len(cfg.accounts), 1)
            self.assertEqual(cfg.accounts[0].password, "pw1 ")  # Preserve trailing whitespace
            self.assertEqual(cfg.accounts[0].min_step, 10000)
            self.assertEqual(cfg.schedule.window_start, "09:15")
            self.assertEqual(cfg.schedule.window_end, "11:45")
            self.assertTrue(cfg.schedule.run_on_start)
            self.assertEqual(cfg.notify.telegram_proxy, "http://127.0.0.1:7890")

    def test_empty_env_vars_do_not_override_config_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "accounts": [{"user": "13800138009", "password": "pw1"}],
                        "schedule": {"window_start": "14:00", "window_end": "15:00", "run_on_start": True},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"SCHEDULE_WINDOW_START": "", "SCHEDULE_WINDOW_END": "", "RUN_ON_START": ""},
                clear=False,
            ):
                cfg = config_store.load_config(cfg_path)
            self.assertEqual(cfg.schedule.window_start, "14:00")
            self.assertEqual(cfg.schedule.window_end, "15:00")
            self.assertTrue(cfg.schedule.run_on_start)

    def test_placeholder_check_does_not_block_real_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {"user": "13900001111", "password": "password"},
                            {"user": "", "password": ""},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cfg = config_store.load_config(cfg_path)
            self.assertFalse(config_store.is_placeholder_config(cfg))

    def test_load_legacy_flat_config_preserves_password_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "USER": "13800138001#user@example.com",
                        "PWD": " p1 #p2",
                        "MIN_STEP": "15000",
                        "MAX_STEP": "20000",
                        "SLEEP_GAP": "3",
                        "USE_CONCURRENT": "True",
                        "TELEGRAM_BOT_TOKEN": "t1",
                        "TELEGRAM_CHAT_ID": "c1",
                    }
                ),
                encoding="utf-8",
            )
            cfg = config_store.load_config(cfg_path)
            self.assertEqual(len(cfg.accounts), 2)
            self.assertEqual(cfg.accounts[0].password, " p1 ")
            self.assertEqual(cfg.accounts[1].password, "p2")
            self.assertTrue(cfg.use_concurrent)
            self.assertEqual(cfg.sleep_gap, 3.0)

    def test_seed_example_heartbeat_outside_data_dir_and_corrupt_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"DATA_DIR": tmp}, clear=False):
                os.environ.pop("HEARTBEAT_PATH", None)
                paths = config_store.resolve_paths()
            self.assertEqual(paths.heartbeat_path, Path("/tmp/.mimotion_heartbeat"))

            seeded = config_store.ensure_config_file(
                paths.config_path,
                Path(__file__).resolve().parent.parent / "config.example.json",
            )
            self.assertTrue(seeded)
            cfg = config_store.load_config(paths.config_path)
            self.assertTrue(config_store.is_placeholder_config(cfg))

            payload = {"+8613800138001": {"app_token": "abc", "device_id": "dev-1"}}
            config_store.save_tokens(paths.tokens_path, payload)
            self.assertEqual(config_store.load_tokens(paths.tokens_path), payload)
            self.assertEqual(stat.S_IMODE(paths.tokens_path.stat().st_mode), 0o600)

            # Corrupt tokens file should be backed up and recovered cleanly
            paths.tokens_path.write_text("{corrupt", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                recovered = config_store.load_tokens(paths.tokens_path)
            self.assertEqual(recovered, {})
            backups = list(Path(tmp).glob("tokens.json.corrupt.*"))
            self.assertEqual(len(backups), 1)


class TestRunnerTokenWaterfall(unittest.TestCase):
    def test_tier1_app_token_hit(self) -> None:
        tokens = {
            "+8613800138001": {
                "access_token": "acc",
                "login_token": "log",
                "app_token": "app_ok",
                "user_id": "uid_1",
                "device_id": None,
            }
        }
        runner = app_main.MiMotionRunner("13800138001", "pw", tokens, threading.Lock())
        with mock.patch("util.zepp_helper.check_app_token", return_value=(True, None)), \
             mock.patch("util.zepp_helper.login_access_token") as login_mock:
            tok = runner.login()

        self.assertEqual(tok, "app_ok")
        login_mock.assert_not_called()
        self.assertIsInstance(tokens["+8613800138001"]["device_id"], str)

    def test_tier1_missing_user_id_falls_through_to_tier3(self) -> None:
        tokens = {
            "+8613800138001": {
                "access_token": "acc_ok",
                "login_token": "log_ok",
                "app_token": "app_ok",
                "user_id": None,
                "device_id": "dev-1",
            }
        }
        runner = app_main.MiMotionRunner("13800138001", "pw", tokens, threading.Lock())
        with mock.patch("util.zepp_helper.check_app_token", return_value=(True, None)), \
             mock.patch("util.zepp_helper.grant_login_tokens", return_value=("log_new", "app_new", "uid_recovered", None)) as glt_mock, \
             mock.patch("util.zepp_helper.post_fake_brand_data", return_value=(True, "success")):
            msg, ok = runner.login_and_post_step(18000, 18000)

        self.assertTrue(ok)
        self.assertIn("success", msg)
        glt_mock.assert_called_once()
        self.assertEqual(tokens["+8613800138001"]["user_id"], "uid_recovered")

    def test_tier2_login_token_refresh(self) -> None:
        tokens = {
            "+8613800138001": {
                "access_token": "acc",
                "login_token": "log_ok",
                "app_token": "app_expired",
                "user_id": "uid_1",
                "device_id": "dev-1",
            }
        }
        runner = app_main.MiMotionRunner("13800138001", "pw", tokens, threading.Lock())
        with mock.patch("util.zepp_helper.check_app_token", return_value=(False, "expired")), \
             mock.patch("util.zepp_helper.grant_app_token", return_value=("app_new", None)):
            tok = runner.login()

        self.assertEqual(tok, "app_new")
        self.assertEqual(tokens["+8613800138001"]["app_token"], "app_new")

    def test_tier3_access_token_refresh(self) -> None:
        tokens = {
            "+8613800138001": {
                "access_token": "acc_ok",
                "login_token": "log_expired",
                "app_token": "app_expired",
                "user_id": "uid_1",
                "device_id": "dev-1",
            }
        }
        runner = app_main.MiMotionRunner("13800138001", "pw", tokens, threading.Lock())
        with mock.patch("util.zepp_helper.check_app_token", return_value=(False, "expired")), \
             mock.patch("util.zepp_helper.grant_app_token", return_value=(None, "expired")), \
             mock.patch("util.zepp_helper.grant_login_tokens", return_value=("log_2", "app_2", "uid_2", None)):
            tok = runner.login()

        self.assertEqual(tok, "app_2")
        self.assertEqual(tokens["+8613800138001"]["login_token"], "log_2")

    def test_tier4_full_password_login_and_serializable_device_id(self) -> None:
        tokens: dict = {}
        runner = app_main.MiMotionRunner("13800138001", "pw", tokens, threading.Lock())
        with mock.patch("util.zepp_helper.login_access_token", return_value=("acc_new", None)), \
             mock.patch("util.zepp_helper.grant_login_tokens", return_value=("log_new", "app_new", "uid_9", None)):
            tok = runner.login()

        self.assertEqual(tok, "app_new")
        json.dumps(tokens)

    def test_auth_failure_does_not_retry_and_surfaces_reason(self) -> None:
        tokens: dict = {}
        acc = config_store.AccountConfig("13800138001", "wrong_pw", 18000, 18000)
        with mock.patch("util.zepp_helper.login_access_token", return_value=(None, "获取accessToken失败 401")) as login_mock, \
             contextlib.redirect_stdout(io.StringIO()):
            res = app_main.run_single_account(
                1, 0, acc, tokens, threading.Lock(), retry_attempts=3, retry_backoff_seconds=0.0
            )
        self.assertFalse(res["success"])
        self.assertEqual(login_mock.call_count, 1)
        self.assertIn("获取accessToken失败 401", res["msg"])

    def test_retry_on_transient_failure(self) -> None:
        tokens: dict = {}
        acc = config_store.AccountConfig("13800138001", "pw", 18000, 18000)
        with mock.patch.object(
            app_main.MiMotionRunner,
            "login_and_post_step",
            side_effect=[("修改步数（18000）[timeout]", False), ("修改步数（18000）[success]", True)],
        ), contextlib.redirect_stdout(io.StringIO()):
            res = app_main.run_single_account(
                1, 0, acc, tokens, threading.Lock(), retry_attempts=2, retry_backoff_seconds=0.0
            )
        self.assertTrue(res["success"])


class TestExecuteOnceEndToEnd(unittest.TestCase):
    def test_execute_once_persists_tokens_state_and_concurrent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            paths = config_store.DataPaths(
                data_dir=tmp_path,
                config_path=tmp_path / "config.json",
                tokens_path=tmp_path / "tokens.json",
                state_path=tmp_path / "state.json",
                lock_path=tmp_path / ".run.lock",
                heartbeat_path=tmp_path / ".heartbeat",
            )
            paths.config_path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {"user": "13800138001", "password": "pw1", "min_step": 18000, "max_step": 18000},
                            {"user": "a@example.com", "password": "pw2", "min_step": 19000, "max_step": 19000},
                        ],
                        "use_concurrent": True,
                        "notify": {"telegram_bot_token": "tok", "telegram_chat_id": "100"},
                    }
                ),
                encoding="utf-8",
            )
            planned = datetime(2026, 12, 15, 10, 0, 0, tzinfo=SHANGHAI_TZ)
            with mock.patch("util.zepp_helper.login_access_token", side_effect=[("acc1", None), ("acc2", None)]), \
                 mock.patch("util.zepp_helper.grant_login_tokens", side_effect=[("l1", "a1", "u1", None), ("l2", "a2", "u2", None)]), \
                 mock.patch("util.zepp_helper.post_fake_brand_data", return_value=(True, "success")), \
                 mock.patch("util.push_util.push_results") as push_mock, \
                 contextlib.redirect_stdout(io.StringIO()):
                ok, summary = app_main.execute_once(paths, trigger="schedule", scheduled_at=planned)

            self.assertTrue(ok)
            self.assertIn("成功：2", summary)
            saved_tokens = config_store.load_tokens(paths.tokens_path)
            self.assertIn("+8613800138001", saved_tokens)
            self.assertIn("a@example.com", saved_tokens)
            saved_state = config_store.load_state(paths.state_path)
            self.assertEqual(saved_state["last_scheduled_status"], "success")
            push_mock.assert_called_once()


class TestScheduler(unittest.TestCase):
    def test_fixed_time_woken_1ms_late_still_runs_today(self) -> None:
        planned = datetime(2026, 12, 15, 9, 30, 0, tzinfo=SHANGHAI_TZ)
        now_1ms_late = datetime(2026, 12, 15, 9, 30, 0, 1000, tzinfo=SHANGHAI_TZ)
        state = {"scheduled_date": "2026-12-15", "scheduled_at": planned.isoformat()}
        target, catch_up = scheduler.compute_next_schedule(now_1ms_late, "09:30", "09:30", state)
        self.assertTrue(catch_up)
        self.assertEqual(target, planned)

    def test_window_right_edge_115959_woken_late_catches_up(self) -> None:
        planned = datetime(2026, 12, 15, 11, 59, 59, tzinfo=SHANGHAI_TZ)
        now_late = datetime(2026, 12, 15, 12, 0, 1, tzinfo=SHANGHAI_TZ)
        state = {"scheduled_date": "2026-12-15", "scheduled_at": planned.isoformat()}
        target, catch_up = scheduler.compute_next_schedule(now_late, "09:00", "11:59", state)
        self.assertTrue(catch_up)
        self.assertEqual(target, planned)

    def test_past_grace_period_schedules_tomorrow(self) -> None:
        planned = datetime(2026, 12, 15, 11, 59, 59, tzinfo=SHANGHAI_TZ)
        now_after_grace = datetime(2026, 12, 15, 12, 6, 0, tzinfo=SHANGHAI_TZ)
        state = {"scheduled_date": "2026-12-15", "scheduled_at": planned.isoformat()}
        target, catch_up = scheduler.compute_next_schedule(now_after_grace, "09:00", "11:59", state)
        self.assertFalse(catch_up)
        self.assertEqual(target.strftime("%Y-%m-%d"), "2026-12-16")

    def test_restart_at_0430_before_window_does_not_run_immediately(self) -> None:
        now = datetime(2026, 12, 15, 4, 30, 0, tzinfo=SHANGHAI_TZ)
        planned = datetime(2026, 12, 15, 10, 12, 34, tzinfo=SHANGHAI_TZ)
        state = {"scheduled_date": "2026-12-15", "scheduled_at": planned.isoformat()}
        target, catch_up = scheduler.compute_next_schedule(now, "09:00", "11:59", state)
        self.assertFalse(catch_up)
        self.assertEqual(target, planned)

    def test_already_ran_today_schedules_tomorrow(self) -> None:
        now = datetime(2026, 12, 15, 10, 30, 0, tzinfo=SHANGHAI_TZ)
        state = {"last_scheduled_date": "2026-12-15"}
        target, catch_up = scheduler.compute_next_schedule(now, "09:00", "11:59", state)
        self.assertFalse(catch_up)
        self.assertEqual(target.strftime("%Y-%m-%d"), "2026-12-16")
        self.assertGreaterEqual(target.hour, 9)
        self.assertLessEqual(target.hour, 11)

    def test_daemon_survives_callback_exception_without_tight_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            paths = config_store.DataPaths(
                data_dir=tmp_path,
                config_path=tmp_path / "config.json",
                tokens_path=tmp_path / "tokens.json",
                state_path=tmp_path / "state.json",
                lock_path=tmp_path / ".run.lock",
                heartbeat_path=tmp_path / ".heartbeat",
            )
            paths.config_path.write_text(
                json.dumps({"accounts": [{"user": "13800138001", "password": "pw"}]}),
                encoding="utf-8",
            )
            now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=SHANGHAI_TZ)
            config_store.save_state(
                paths.state_path,
                {"scheduled_date": "2026-12-15", "scheduled_at": now.isoformat()},
            )

            calls = 0

            def flaky_callback(_trigger, _scheduled_at):
                nonlocal calls
                calls += 1
                raise RuntimeError("boom")

            sched = scheduler.DaemonScheduler(paths, flaky_callback, tick_seconds=0.2)
            with mock.patch("util.scheduler.get_beijing_time", return_value=now), \
                 mock.patch.object(sched, "_wait_tick", side_effect=lambda: sched.stop_event.set()) as wait_mock, \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = sched.run_forever()

            self.assertEqual(rc, 0)
            self.assertEqual(calls, 1)
            wait_mock.assert_called_once()


class TestPushUtil(unittest.TestCase):
    def test_telegram_proxy_socks_dep_and_secret_redaction(self) -> None:
        import socks  # PySocks must be installed for SOCKS5 support

        self.assertIsNotNone(socks)
        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = {"ok": True, "result": {"message_id": 42}}

        cfg = config_store.NotifyConfig(
            telegram_bot_token="123456:ABC_SECRET",
            telegram_chat_id="-100999",
            telegram_proxy="socks5h://127.0.0.1:7890",
            telegram_api_base="https://tg-relay.example.com/",
        )
        planned = datetime(2026, 12, 15, 10, 0, 0, tzinfo=SHANGHAI_TZ)
        executed = datetime(2026, 12, 15, 10, 0, 3, tzinfo=SHANGHAI_TZ)
        results = [{"user": "138****8001", "success": True, "msg": "修改步数（21000）[success]"}]

        with mock.patch("util.push_util.requests.post", return_value=fake_resp) as post_mock, \
             contextlib.redirect_stdout(io.StringIO()):
            push_util.push_results(
                results,
                "执行账号总数1，成功：1，失败：0",
                cfg,
                trigger="schedule",
                scheduled_at=planned,
                executed_at=executed,
            )

        url = post_mock.call_args[0][0]
        kwargs = post_mock.call_args[1]
        self.assertEqual(url, "https://tg-relay.example.com/bot123456:ABC_SECRET/sendMessage")
        self.assertEqual(kwargs["proxies"], {"http": "socks5h://127.0.0.1:7890", "https": "socks5h://127.0.0.1:7890"})
        self.assertIn("延迟 3 秒", kwargs["json"]["text"])

        # Exception logs must redact secret token/key
        secret_tok = "999999:LEAK_CHECK_TOKEN"
        buf = io.StringIO()
        with mock.patch(
            "util.push_util.requests.post",
            side_effect=requests.RequestException(f"error at https://api.telegram.org/bot{secret_tok}/sendMessage"),
        ), contextlib.redirect_stdout(buf):
            push_util.push_telegram_bot(secret_tok, "123", "hi")
        self.assertNotIn(secret_tok, buf.getvalue())


class TestCliXmlAndWorkflow(unittest.TestCase):
    def test_unraid_xml_valid_and_optional_overrides_blank(self) -> None:
        xml_path = Path(__file__).resolve().parent.parent / "unraid" / "mimotion.xml"
        tree = ET.parse(xml_path)
        root = tree.getroot()
        self.assertEqual(root.tag, "Container")
        self.assertEqual(root.findtext("Name"), "mimotion")

        configs = {el.attrib.get("Target"): el for el in root.findall("Config")}
        for target in ("SCHEDULE_WINDOW_START", "SCHEDULE_WINDOW_END", "RUN_ON_START"):
            self.assertIn(target, configs)
            self.assertEqual(configs[target].attrib.get("Default", ""), "")
            self.assertEqual(configs[target].text or "", "")

    def test_docker_ci_mounts_unraid_and_checks_tmp_heartbeat(self) -> None:
        ci_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "docker-image.yml"
        content = ci_path.read_text(encoding="utf-8")
        self.assertIn("${PWD}/unraid:/app/unraid:ro", content)
        self.assertIn("/tmp/.mimotion_heartbeat", content)

    def test_cli_run_dry_run_status_and_daemon_sigterm(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["DATA_DIR"] = tmp
            env["HEARTBEAT_PATH"] = str(Path(tmp) / "hb_isolated")
            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {"user": "13800138001", "password": "secret", "min_step": 18000, "max_step": 18500}
                        ]
                    }
                ),
                encoding="utf-8",
            )

            dry = subprocess.run(
                [sys.executable, "main.py", "run", "--dry-run"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry.returncode, 0, msg=dry.stdout + dry.stderr)
            self.assertIn("DRY-RUN", dry.stdout)

            status = subprocess.run(
                [sys.executable, "main.py", "status"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(status.returncode, 0, msg=status.stdout + status.stderr)
            self.assertIn("已就绪", status.stdout)

            daemon_dir = Path(tmp) / "daemon"
            hb_path = Path(tmp) / "daemon_heartbeat"
            env_daemon = dict(os.environ)
            env_daemon["DATA_DIR"] = str(daemon_dir)
            env_daemon["HEARTBEAT_PATH"] = str(hb_path)
            proc = subprocess.Popen(
                [sys.executable, "main.py", "daemon"],
                cwd=repo_root,
                env=env_daemon,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                seeded_cfg = daemon_dir / "config.json"
                for _ in range(30):
                    if hb_path.exists() and seeded_cfg.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(hb_path.exists())
                self.assertTrue(seeded_cfg.exists())
                self.assertFalse((daemon_dir / ".heartbeat").exists())
                proc.send_signal(signal.SIGTERM)
                rc = proc.wait(timeout=5)
                self.assertEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
