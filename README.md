# mteam-auto-seed

M-Team 自动做种项目。Mac 负责选种、巡检和定时调度；qBittorrent 仍运行在 Windows，
数据仍保存在 Windows 的 `W:/mteam-free`。

## 组件

- `auto_seed.py`：每 3 小时搜索 FREE 种子，按做种竞争度评分，下载 `.torrent` 并通过 qBittorrent WebUI 加入 Windows 上的下载器。
- `monitor.py`：每 5 分钟巡检上传速度、折扣和过气任务；只清理 `save_path` 包含 `mteam-free` 的纯上传任务。
- `state.json` / `monitor_state.json`：冷启动与巡检状态，已从 WSL 迁入。
- `m-team-free-picks.csv`：当前 `mteam-free` 任务清单，已从 WSL 迁入。
- `torrents/`：自动下载的 `.torrent` 文件，已从 WSL 迁入。
- `launchd/`：Mac 的 SSH 隧道、巡检与补种 LaunchAgent 模板。

## 连接方式

Mac 上的脚本默认访问 `http://127.0.0.1:9876`。该端口由 LaunchAgent
`com.smas.mteam-auto-seed.tunnel` 通过 SSH 转发到 WSL 的 `127.0.0.1:9876`，
再由 WSL 的镜像网络访问 Windows 上运行中的 qBittorrent WebUI。

同一隧道还把 Mac `127.0.0.1:9877` 转发到 WSL 的 SSH 端口；W 盘余量通过这条
本地回环连接执行 `df -Pk /mnt/w` 查询，避免后台 Python 被 macOS 本地网络权限拦截。
自动做种和清理涉及的文件内容操作
都由 Windows qBittorrent 完成，Mac 不保存做种数据副本。

## 配置

复制 `.env.example` 为 `.env`，填写本地凭据；`.env` 已被 `.gitignore` 排除。
脚本启动时会自动读取 `.env`，环境变量也可覆盖它：

- `MTEAM_API_KEY`、`QBT_URL`、`QBT_USER`、`QBT_PASS`
- `MTEAM_SAVEPATH`（默认 `W:/mteam-free`）
- `MTEAM_TORRENT_DIR`、`MTEAM_CSV`
- `MTEAM_WSL_SSH_HOST`（默认 `127.0.0.1`）、`MTEAM_WSL_SSH_PORT`（默认 `9877`）、`MTEAM_SSH_KEY`、`MTEAM_W_PATH`

## 运行与验证

```bash
python3 -m py_compile auto_seed.py monitor.py
python3 auto_seed.py --dry-run --force
python3 monitor.py --dry
```

LaunchAgent 安装在 `~/Library/LaunchAgents/`：

```bash
for file in launchd/*.plist.example; do
  cp "$file" "$HOME/Library/LaunchAgents/$(basename "$file" .example)"
done
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.smas.mteam-auto-seed.tunnel.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.smas.mteam-auto-seed.monitor.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.smas.mteam-auto-seed.seed.plist
```

复制后编辑这些 plist，替换 `REPLACE_PROJECT_DIR`、`REPLACE_PYTHON`、
`REPLACE_WSL_USER`、`REPLACE_WSL_HOST` 和 `REPLACE_SSH_KEY`。

查看状态与日志：

```bash
launchctl print gui/$(id -u)/com.smas.mteam-auto-seed.tunnel
launchctl print gui/$(id -u)/com.smas.mteam-auto-seed.monitor
launchctl print gui/$(id -u)/com.smas.mteam-auto-seed.seed
tail -f run.log monitor.log tunnel.log
```
