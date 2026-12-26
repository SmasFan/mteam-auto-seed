# mteam-auto-seed

在 Mac 上筛选 M-Team 的 FREE 种子，通过 WebUI 加入 Windows 上的 qBittorrent。Mac 负责定时运行，Windows 保存下载数据，WSL 提供 SSH 隧道和磁盘余量查询。

> **启用巡检前，请为自动任务留出单独的目录。** 巡检会删除符合清理条件的任务及其数据文件，包括手动加入该目录的任务。请勿将收藏或需要长期保种的文件放进去。请遵守站点规则，仅下载和分享有权使用的内容。

## 开始前

- Mac 需要 Python 3.10 或更新版本、Git、SSH 和 curl。脚本只用 Python 标准库。
- 准备自己的 M-Team API Key 和 qBittorrent WebUI 用户名、密码。建议使用支持 `/api/v2/torrents/stop` 和 `start` 的 qBittorrent 5.x。
- Mac 能用 SSH 密钥登录 WSL 的 22 端口。首次登录时核对并接受主机指纹。后台任务需要能无交互登录。
- 在 WSL 中确认能从回环地址访问 Windows WebUI，且数据盘已正确挂载。示例使用 WebUI 端口 9876 和 W 盘，请换成实际值。

```bash
# 在 WSL 运行
curl -I http://127.0.0.1:9876/
df -Pk /mnt/w
```

确认 df 输出对应 Windows 数据盘。Mac 上的 9876 和 9877 端口需空闲，分别用于转发 WebUI 和 WSL SSH。无需把 WebUI 暴露到公网。

## 首次配置

在 Mac 上执行以下命令。请选择长期保留的位置，定时任务会记录项目和 Python 的绝对路径。

```bash
git clone https://github.com/SmasFan/mteam-auto-seed.git
cd mteam-auto-seed
python3 configure.py
python3 configure.py --check
```

按提示填写凭据、WSL 地址与用户、SSH 私钥路径、WebUI 端口和数据盘。比如选择 D 盘，对应的下载目录是 `D:/mteam-free`，WSL 挂载点是 `/mnt/d`。

向导隐藏凭据输入，生成仅当前用户可读写的 `.env` 和 `launchd/local/` 下的三份 plist。离线检查验证向导生成的文件、权限和模板一致性，不连接外部服务。配置完成后需要自行启动隧道并试运行。

已有手写 `.env` 的用户可以继续沿用原部署。向导不会覆盖现有文件。需要重新配置时，先停用任务，将 `.env` 和 `launchd/local/` 移到仓库外的私密备份目录，再重新运行向导和安装步骤。

## 先试运行

以下命令适用于首次安装。若已有同名任务，请先按下文停用旧任务，保留原配置和状态文件。

```bash
mkdir -p ~/Library/LaunchAgents
cp -n launchd/local/*.plist ~/Library/LaunchAgents/
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.smas.mteam-auto-seed.tunnel.plist
```

等待 SSH 连通后，在项目目录执行：

```bash
python3 auto_seed.py --dry-run --force
python3 monitor.py --dry
```

第一条查询候选种子和磁盘余量，第二条验证 qBittorrent 登录并预览巡检。两条都会写本地日志，不会添加、暂停或删除任务。请检查输出中有无搜索错误、磁盘余量是否正确、预览删除的任务是否都属于专用目录。没有匹配的 FREE 种子时，候选池可以为空。

## 启用与停用

确认预览无误后再执行。**monitor 加载时会立即运行一次真实巡检。**

```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.smas.mteam-auto-seed.monitor.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.smas.mteam-auto-seed.seed.plist
launchctl list | grep mteam-auto-seed
```

| 任务 | 运行方式 |
| --- | --- |
| tunnel | 登录后维持 SSH 隧道，断线自动重连 |
| seed | 每 3 小时筛选一次，每次最多添加 3 个，单个不超过 8 GiB，保留 50 GiB 空间 |
| monitor | 每 5 分钟巡检，上传低迷时触发补种，清理折扣不足的未完成下载和符合条件的低活跃任务 |

按 Mac 本地时间，23:00 至次日 08:00 暂停未完成下载，不自动新增下载。请保持 Mac 登录、Windows 和 WSL 在线。站点折扣可能随时变化，定时检查无法保证所有下载流量都被豁免。

停用并移出自动启动目录，保留配置、日志和做种数据：

```bash
for job in monitor seed tunnel; do
  label="com.smas.mteam-auto-seed.$job"
  launchctl bootout "gui/$(id -u)/$label"
  mv "$HOME/Library/LaunchAgents/$label.plist" "$HOME/Library/LaunchAgents/$label.plist.disabled.$(date +%s)"
done
```

## 排查问题

- 隧道未连通时查看 `tunnel.log`，检查端口冲突、WSL 地址、主机指纹和密钥权限。
- WebUI 登录失败时先在 Mac 打开 `http://127.0.0.1:9876/` 验证账号。磁盘余量异常时复查 WSL 挂载点。
- 选种与巡检记录在 `run.log`、`monitor.log`，后台异常见 `cron.log`、`monitor_cron.log`。日志可能包含资源名和个人路径，反馈问题前请脱敏。
- 高级配置见 [.env.example](.env.example)。系统环境变量优先于 `.env`。请勿提交真实凭据、生成的 plist、运行状态、CSV、日志或种子文件。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。允许使用、修改、分发和商用。分发软件副本或其实质性部分时，请保留版权声明和许可声明。
