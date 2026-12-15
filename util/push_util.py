from __future__ import annotations

import html
from datetime import datetime
from typing import TYPE_CHECKING

import requests

from util.time_util import SHANGHAI_TZ, format_now, get_beijing_time

if TYPE_CHECKING:
    from util.config_store import NotifyConfig

DEFAULT_TIMEOUT = 15

TRIGGER_LABELS = {
    "schedule": "定时任务",
    "manual": "手动触发",
    "startup": "启动触发",
}


def _sanitize_error(exc: Exception, *secrets: str) -> str:
    """Redact credentials from exception strings before logging."""
    text = str(exc)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "****")
    return text


def _format_timing_lines(
    trigger: str,
    scheduled_at: datetime | None,
    executed_at: datetime | None,
) -> list[str]:
    actual = executed_at.astimezone(SHANGHAI_TZ) if executed_at is not None else get_beijing_time()
    lines = [
        f"触发方式：{TRIGGER_LABELS.get(trigger, trigger)}",
        f"执行时间：{actual.strftime('%Y-%m-%d %H:%M:%S')}（北京时间）",
    ]
    if scheduled_at is not None:
        planned = scheduled_at.astimezone(SHANGHAI_TZ)
        lines.append(f"计划时间：{planned.strftime('%Y-%m-%d %H:%M:%S')}（北京时间）")
        delay_seconds = int((actual - planned).total_seconds())
        if delay_seconds >= 60:
            lines.append(f"实际偏差：延迟 {delay_seconds // 60} 分 {delay_seconds % 60} 秒")
        elif delay_seconds > 0:
            lines.append(f"实际偏差：延迟 {delay_seconds} 秒")
        elif delay_seconds == 0:
            lines.append("实际偏差：准时（0 秒）")
        else:
            lines.append(f"实际偏差：提前 {-delay_seconds} 秒")
    return lines


def push_plus(token: str, title: str, content: str) -> None:
    """Send HTML notification via PushPlus."""
    request_url = "https://www.pushplus.plus/send"
    data = {
        "token": token,
        "title": title,
        "content": content,
        "template": "html",
        "channel": "wechat",
    }
    try:
        response = requests.post(request_url, data=data, timeout=DEFAULT_TIMEOUT)
        if response.status_code == 200:
            json_res = response.json()
            print(f"pushplus推送完毕：{json_res.get('code')}-{json_res.get('msg')}")
        else:
            print(f"pushplus推送失败: status={response.status_code}")
    except requests.exceptions.RequestException as exc:
        print(f"pushplus推送网络异常: {_sanitize_error(exc, token)}")
    except Exception as exc:
        print(f"pushplus推送未知异常: {_sanitize_error(exc, token)}")


def push_wechat_webhook(key: str, title: str, content: str) -> None:
    """Send markdown notification via WeCom webhook."""
    request_url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key}"
    payload = {
        "msgtype": "markdown_v2",
        "markdown_v2": {
            "content": f"# {title}\n{content}",
        },
    }
    try:
        response = requests.post(request_url, json=payload, timeout=DEFAULT_TIMEOUT)
        if response.status_code == 200:
            json_res = response.json()
            if json_res.get("errcode") == 0:
                print(f"企业微信推送完毕：{json_res.get('errmsg')}")
            else:
                print(f"企业微信推送失败：{json_res.get('errmsg', '未知错误')}")
        else:
            print(f"企业微信推送失败: status={response.status_code}")
    except requests.exceptions.RequestException as exc:
        print(f"企业微信推送异常: {_sanitize_error(exc, key)}")
    except Exception as exc:
        print(f"企业微信推送发生未知异常: {_sanitize_error(exc, key)}")


def push_telegram_bot(
    bot_token: str,
    chat_id: str,
    content: str,
    proxy: str = "",
    api_base: str = "https://api.telegram.org",
) -> None:
    """Send HTML notification via Telegram Bot API with optional proxy/custom base."""
    base = (api_base or "https://api.telegram.org").rstrip("/")
    request_url = f"{base}/bot{bot_token}/sendMessage"

    chat_id_str = str(chat_id).strip()
    if chat_id_str.lstrip("-").isdigit():
        chat_id_value: int | str = int(chat_id_str)
    else:
        chat_id_value = chat_id_str

    payload = {
        "chat_id": chat_id_value,
        "text": content,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    masked_token = f"{bot_token[:5]}****" if bot_token else "****"
    print(f"post to url: {base}/bot{masked_token}/sendMessage")

    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        response = requests.post(
            request_url,
            json=payload,
            timeout=DEFAULT_TIMEOUT,
            proxies=proxies,
        )
        if response.status_code == 200:
            json_res = response.json()
            if json_res.get("ok") is True:
                print(f"telegram bot推送完毕：{json_res['result']['message_id']}")
            else:
                print(f"telegram bot推送失败: {json_res}")
        else:
            print(f"telegram bot推送失败: {response.status_code}")
    except requests.exceptions.RequestException as exc:
        print(f"telegram bot推送异常: {_sanitize_error(exc, bot_token)}")
    except Exception as exc:
        print(f"telegram bot推送发生未知异常: {_sanitize_error(exc, bot_token)}")


def push_results(
    exec_results: list[dict],
    summary: str,
    config: NotifyConfig,
    trigger: str = "manual",
    scheduled_at: datetime | None = None,
    executed_at: datetime | None = None,
) -> None:
    """Dispatch run results to all configured notification channels."""
    timing_lines = _format_timing_lines(trigger, scheduled_at, executed_at)
    push_to_push_plus(exec_results, summary, config, timing_lines)
    push_to_wechat_webhook(exec_results, summary, config, timing_lines)
    push_to_telegram_bot(exec_results, summary, config, timing_lines)


def push_to_push_plus(
    exec_results: list[dict],
    summary: str,
    config: NotifyConfig,
    timing_lines: list[str] | None = None,
) -> None:
    token = getattr(config, "push_plus_token", "")
    max_items = int(getattr(config, "push_plus_max", 30) or 30)
    if not token or token == "NO":
        print("未配置 PUSH_PLUS_TOKEN 跳过PUSHPLUS推送")
        return

    parts = [f"<div>{html.escape(summary.strip())}</div>"]
    if timing_lines:
        parts.append("<div>" + "<br/>".join(html.escape(line) for line in timing_lines) + "</div>")
    if len(exec_results) >= max_items:
        parts.append("<div>账号数量过多，详细情况请查看容器日志</div>")
    else:
        parts.append("<ul>")
        for exec_result in exec_results:
            user = html.escape(str(exec_result["user"]))
            msg = html.escape(str(exec_result["msg"]))
            if exec_result.get("success") is True:
                parts.append(f"<li><span>账号：{user}</span>刷步数成功，接口返回：{msg}</li>")
            else:
                parts.append(f"<li><span>账号：{user}</span>刷步数失败，失败原因：{msg}</li>")
        parts.append("</ul>")
    push_plus(token, f"{format_now()} 刷步数通知", "".join(parts))


def push_to_wechat_webhook(
    exec_results: list[dict],
    summary: str,
    config: NotifyConfig,
    timing_lines: list[str] | None = None,
) -> None:
    key = getattr(config, "wechat_webhook_key", "") or getattr(config, "push_wechat_webhook_key", "")
    max_items = int(getattr(config, "push_plus_max", 30) or 30)
    if not key or key == "NO":
        print("未配置 wechat_webhook_key 跳过微信推送")
        return

    lines = [f"## {summary.strip()}"]
    if timing_lines:
        lines.extend(f"- {line}" for line in timing_lines)
    if len(exec_results) >= max_items:
        lines.append("- 账号数量过多，详细情况请查看容器日志")
    else:
        for exec_result in exec_results:
            if exec_result.get("success") is True:
                lines.append(f"- 账号：{exec_result['user']} 刷步数成功，接口返回：{exec_result['msg']}")
            else:
                lines.append(f"- 账号：{exec_result['user']} 刷步数失败，失败原因：{exec_result['msg']}")
    push_wechat_webhook(key, f"{format_now()} 刷步数通知", "\n".join(lines))


def push_to_telegram_bot(
    exec_results: list[dict],
    summary: str,
    config: NotifyConfig,
    timing_lines: list[str] | None = None,
) -> None:
    bot_token = getattr(config, "telegram_bot_token", "")
    chat_id = getattr(config, "telegram_chat_id", "")
    max_items = int(getattr(config, "push_plus_max", 30) or 30)
    if not bot_token or bot_token == "NO" or not chat_id or chat_id == "NO":
        print("未配置 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 跳过telegram推送")
        return

    lines = [f"<b>{html.escape(summary.strip())}</b>"]
    if timing_lines:
        lines.extend(html.escape(line) for line in timing_lines)
    if len(exec_results) >= max_items:
        lines.append("<blockquote>账号数量过多，详细情况请查看容器日志</blockquote>")
    else:
        for exec_result in exec_results:
            user = html.escape(str(exec_result["user"]))
            msg = html.escape(str(exec_result["msg"]))
            if exec_result.get("success") is True:
                lines.append(f"<pre>账号：{user}\n刷步数成功，接口返回：{msg}</pre>")
            else:
                lines.append(f"<pre>账号：{user}\n刷步数失败，失败原因：{msg}</pre>")

    proxy = getattr(config, "telegram_proxy", "")
    api_base = getattr(config, "telegram_api_base", "https://api.telegram.org")
    push_telegram_bot(bot_token, chat_id, "\n".join(lines), proxy=proxy, api_base=api_base)
