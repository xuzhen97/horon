# Horon 自建远程服务端部署手册

本目录提供将 Horon 部署为自建共享记忆中心所需的 `systemd`、`Nginx` 与 `SQLite` 热备模板。

## 1. 服务器端部署（Ubuntu / Debian 示例）

### 1.1 准备目录与代码
```bash
sudo useradd -r -m -s /usr/sbin/nologin horon || true
sudo mkdir -p /opt/horon /var/lib/horon /var/backups/horon
sudo chown -R horon:horon /opt/horon /var/lib/horon /var/backups/horon

sudo -u horon git clone git@github.com:xuzhen97/horon.git /opt/horon
cd /opt/horon
```

### 1.2 安装 Python 3.12 虚拟环境与依赖
```bash
# 如尚未安装 uv，可先运行：curl -LsSf https://astral.sh/uv/install.sh | sh
sudo -u horon uv venv /opt/horon/.venv --python 3.12
sudo -u horon uv pip install --python /opt/horon/.venv/bin/python -r /opt/horon/requirements.lock.txt
```

### 1.3 （可选）构建公网可视化控制台
如果希望在浏览器里直接访问图谱和电路拆解，构建前端静态包：
```bash
cd /opt/horon/web
npm ci && npm run build
```

### 1.4 配置服务端 `.env`
```bash
sudo -u horon cp /opt/horon/.env.example /opt/horon/.env
sudo chmod 600 /opt/horon/.env
```

编辑 `/opt/horon/.env`：
```dotenv
# 主记忆库路径（首次启动 remote_server 会自动建库）
HORON_DB=/var/lib/horon/horon.db

# 生成强随机秘钥：python3 -c "import secrets; print(secrets.token_urlsafe(32))"
HORON_SERVER_KEY=替换为你的强随机秘钥

# （可选）多库模式：用不同 Key 映射到不同 SQLite 文件
# HORON_SERVER_KEYS={"key_work":"/var/lib/horon/work.db","key_life":"/var/lib/horon/life.db"}

# （可选）同时设置用户名和密码后，才开启公网 Web 控制台（HTTP Basic Auth）
HORON_WEB_USER=admin
HORON_WEB_PASS=替换为强密码

# 模型中转站配置（嵌入、起名、audit Jev 均在服务端统一调用）
HORON_EMBEDDING_BASE_URL=https://axonhub.xuzhen97.top/v1
HORON_EMBEDDING_API_KEY=你的中转站Key
HORON_EMBEDDING_MODEL=qwen/qwen3-embedding-8b

HORON_NAMER_BASE_URL=https://axonhub.xuzhen97.top/v1
HORON_NAMER_API_KEY=你的中转站Key
HORON_NAMER_MODEL=gpt-4o-mini

HORON_JEV_BASE_URL=https://axonhub.xuzhen97.top/v1
HORON_JEV_API_KEY=你的中转站Key
HORON_JEV_MODEL=perplexity/pplx-decider-v1.2
```

### 1.5 启动 systemd 服务与 Nginx 反代
```bash
sudo cp /opt/horon/deploy/horon.service /etc/systemd/system/horon.service
sudo systemctl daemon-reload
sudo systemctl enable --now horon
sudo systemctl status horon

# 本机探活
curl -s http://127.0.0.1:8710/healthz
```

按需修改 `/opt/horon/deploy/nginx-horon.conf` 中的域名和证书路径并启用：
```bash
sudo cp /opt/horon/deploy/nginx-horon.conf /etc/nginx/sites-available/horon.conf
sudo ln -sf /etc/nginx/sites-available/horon.conf /etc/nginx/sites-enabled/horon.conf
sudo nginx -t && sudo systemctl reload nginx
```

### 1.6 配置每日安全热备（cron）
```bash
sudo chmod +x /opt/horon/deploy/backup-horon.sh
# 每天 04:10 执行热备，默认保留 14 天
echo '10 4 * * * horon /opt/horon/deploy/backup-horon.sh /var/lib/horon/horon.db /var/backups/horon >> /var/log/horon-backup.log 2>&1' | sudo tee /etc/cron.d/horon-backup
```

---

## 2. 多台客户端机器接入

每台要共享记忆的电脑（Windows / Linux / macOS）：

1. 拉取仓库并安装 Python 3.12 `.venv` 依赖（同上）。
2. 在客户端 `.env` 中仅需配置远程地址与秘钥（切入远程模式后，客户端不再读写本地 `HORON_DB`）：
   ```dotenv
   HORON_REMOTE_URL=https://horon.example.com
   HORON_REMOTE_KEY=与服务端 HORON_SERVER_KEY 相同的秘钥

   # 如果本机 Hook 的传感器用到了 Jev 复核，在本机保留以下三项；嵌入和起名全在服务端跑，客户端无需填
   HORON_JEV_BASE_URL=https://axonhub.xuzhen97.top/v1
   HORON_JEV_API_KEY=你的中转站Key
   HORON_JEV_MODEL=perplexity/pplx-decider-v1.2
   ```
3. 首次连接并同步规则库到本地 `.horon-local/remote/`：
   ```powershell
   .\.venv\Scripts\python.exe frontend\cli.py login
   ```
4. 参照 `docs/INSTALL.md` 将本机 Hook 接入 Antigravity / Claude Code / Codex / OpenCode 等客户端即可。
