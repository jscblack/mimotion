# mimotion（Unraid / Docker 私有化版）

基于小米运动（Zepp Life）接口的自动刷步数容器化服务。针对个人 NAS / Unraid 私有化部署重构：

- **告别 GitHub Actions 延迟**：内置秒级精度守护进程，默认每天在北京时间 `09:00 ~ 11:59` 窗口内随机挑一秒执行，支持随时手动触发。
- **全明文配置与 Token 持久化**：移除仓库密文 `CONFIG`、`AES_KEY`、`encrypted_tokens.data` 与 Git 回写逻辑；所有配置、缓存 Token 与调度状态直接明文保存在持久化目录 `/app/data`（`config.json`、`tokens.json`、`state.json`）。
- **保留三级 Token 降级缓存**：优先校验复用 `app_token` → 失效用 `login_token` 刷新 → 失效用 `access_token` 换取 → 最后才用账号密码登录，避免频繁密码登录触发风控。
- **抗容器重启设计**：每日计划时间持久化在 `state.json`。Unraid 凌晨例行备份重启容器（如 `appdata.backup`）不会打乱当天排期；若容器在计划时刻刚好停机且在窗口内恢复，会自动补跑一次；当天已跑过则绝不重复。
- **直连华米 + 可选 Telegram 代理**：Zepp/华米接口始终直连国内网络；仅 Telegram 通知支持配置 `TELEGRAM_PROXY` 或 `telegram_api_base`。

---

## 一、Unraid 快速部署（传统 Docker 模板）

### 1. 导入 Unraid 模板
在 Unraid 终端（SSH 或 Web Terminal）执行：

```bash
curl -fsSL https://raw.githubusercontent.com/jscblack/mimotion/self-host/unraid/mimotion.xml \
  -o /boot/config/plugins/dockerMan/templates-user/my-mimotion.xml
```

随后打开 Unraid Web UI → **Docker** → **Add Container** → **Select a template** 选择 **mimotion**。

### 2. 推荐映射与参数

| 配置项 | 推荐值 | 说明 |
| --- | --- | --- |
| Extra Parameters | `--init` | 保证容器内信号响应与僵尸进程回收 |
| `/app/data` | `/mnt/user/appdata/mimotion` | 存放 `config.json`、`tokens.json`、`state.json`（心跳放在 `/tmp`，避免频繁写缓存盘） |
| `TZ` | `Asia/Shanghai` | 容器系统/日志时区（排期与步数日期固定按北京时间计算） |
| `SCHEDULE_WINDOW_START` | *(留空)* | 可选覆盖项；留空时读取 `config.json`（默认 `09:00`） |
| `SCHEDULE_WINDOW_END` | *(留空)* | 可选覆盖项；留空时读取 `config.json`（默认 `11:59`） |
| `RUN_ON_START` | *(留空)* | 可选覆盖项；留空时读取 `config.json`（默认 `false`） |
| `TELEGRAM_PROXY` | *(可选)* `http://<NAS_IP>:7890` | 仅用于 Telegram 通知（支持 HTTP / SOCKS5），不影响华米接口直连 |

### 3. 编辑配置文件
首次启动容器时，若 `/mnt/user/appdata/mimotion/config.json` 不存在，会自动复制一份 [config.example.json](config.example.json) 生成。直接编辑该文件并填入你的账号密码即可，**保存后约 30 秒内自动生效，无需重启容器**：

```json
{
  "accounts": [
    {
      "user": "13800138001",
      "password": "your_password",
      "min_step": 18000,
      "max_step": 25000
    }
  ],
  "sleep_gap": 5,
  "use_concurrent": false,
  "retry_attempts": 3,
  "retry_backoff_seconds": 2,
  "schedule": {
    "window_start": "09:00",
    "window_end": "11:59",
    "run_on_start": false
  },
  "notify": {
    "push_plus_token": "",
    "push_plus_max": 30,
    "wechat_webhook_key": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "telegram_proxy": "",
    "telegram_api_base": "https://api.telegram.org"
  }
}
```

> 也兼容旧版 `CONFIG` 的平铺字段（`USER` / `PWD` 用 `#` 分隔多账号、`MIN_STEP`、`MAX_STEP`、`PUSH_PLUS_TOKEN` 等），可直接把原 JSON 粘贴进 `config.json` 使用。

---

## 二、传统 `docker run` 部署（通用 Linux / NAS）

```bash
mkdir -p /mnt/user/appdata/mimotion

docker run -d --init --name mimotion \
  --restart unless-stopped \
  -e TZ=Asia/Shanghai \
  -e SCHEDULE_WINDOW_START=09:00 \
  -e SCHEDULE_WINDOW_END=11:59 \
  -v /mnt/user/appdata/mimotion:/app/data \
  ghcr.io/jscblack/mimotion:latest
```

如果本地源码直接构建镜像（不走 GHCR）：

```bash
docker build -t mimotion:latest .
```

---

## 三、常用运维命令（手动触发 / 查看状态）

- **查看当前排期、Token 缓存与最近执行状态**：
  ```bash
  docker exec mimotion python main.py status
  ```
- **立即手动刷一次步数（与守护进程互斥加锁，安全并发）**：
  ```bash
  docker exec mimotion python main.py run
  ```
- **仅演练验证配置（不调用线上接口、不推送）**：
  ```bash
  docker exec mimotion python main.py run --dry-run
  ```
- **向守护进程发信号触发一次立即执行**：
  ```bash
  docker kill -s USR1 mimotion
  ```
- **查看日志**：
  ```bash
  docker logs -f --tail 100 mimotion
  ```

---

## 四、本地直接运行（无需 Docker）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 复制并编辑 data/config.json 后运行：
.venv/bin/python main.py run --dry-run
.venv/bin/python main.py status
.venv/bin/python main.py daemon
```
