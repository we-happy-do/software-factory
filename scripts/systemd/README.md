# Software Factory Watchdog（systemd 用户级单元）

本目录提供用于个人 Linux 开发机的 `systemd --user` 死进程巡检单元模板，由定时器周期性触发单次巡检，替代手工配置 `cron`：

- `software-factory-watchdog.service`：`Type=oneshot` 服务单元，调用 `/usr/bin/python3 -m factory.cli watchdog --all`。
- `software-factory-watchdog.timer`：用户级定时器，每 5 分钟触发一次巡检。

## 1. 概述与行为边界

- **作用**：幂等扫描多仓配置中已登记仓库的所有活跃任务，将后台 worker 进程已失联的任务安全熔断为 `ESCALATED`（`WORKER_DEAD`）并按配置发送告警。
- **行为边界**：巡检仅负责熔断失联任务并告警，**不会代为执行 `resume` 恢复失联任务**，也不会引入常驻守护进程；但在**非 `--dry-run` 模式**下，熔断释放槽位后会触发跨仓队列调度（自动接力），**可能自动派发其他就绪的排队后台任务**（服务单元已设置 `KillMode=process`，避免巡检退出时终止接力派发的后台 supervisor）。

## 2. 默认前提与自定义路径

单元模板默认遵循以下本机布局：

- 仓库路径：`~/code/software-factory`（单元内以 `PYTHONPATH=%h/code/software-factory` 声明）
- Python 解释器：`/usr/bin/python3`（要求 Python 3.10+，零外部运行时依赖）
- 多仓配置：`~/.config/software-factory/repos.json`（可通过 `--config <path>` 指定其他配置文件）
- 工具搜索路径：`PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin`（用于解析 `paseo` 等 CLI）

若仓库目录、Python 路径、`paseo` 所在 `PATH` 或配置文件路径与默认值不同，可采用以下任一方式自定义：

1. 直接修改拷贝到 `~/.config/systemd/user/software-factory-watchdog.service` 的文件；
2. **推荐**使用 drop-in 覆盖（避免后续同步模板时丢失改动）：

```bash
systemctl --user edit software-factory-watchdog.service
```

在打开的编辑器中写入覆盖片段（例如修改仓库路径、`paseo` 所在 `PATH` 与 `--config`）：

```ini
[Service]
Environment=PYTHONPATH=%h/work/software-factory
Environment=PATH=%h/.local/bin:%h/.npm-global/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=
ExecStart=/usr/bin/python3 -m factory.cli watchdog --all --config %h/custom/repos.json
```

> 注意：
> - 覆盖 `ExecStart=` 时必须先写一行空的 `ExecStart=` 清空原指令，再写新命令。
> - systemd 的 `Environment=` **不展开** `~` 或 `$PATH` 等 shell 语法，请始终使用 `%h` 与完整绝对路径列表。

## 3. 安装前核查

安装前先以只读模式预演一次巡检，确认配置与仓库路径正常：

```bash
PYTHONPATH=~/code/software-factory python3 -m factory.cli watchdog --all --dry-run
```

同时检查当前用户 `crontab`，确认未重复配置同类 `cron` 巡检任务（避免双重并发触发）：

```bash
crontab -l 2>/dev/null | grep -i "factory.cli watchdog" || true
```

## 4. 安装与按需启用

在 `software-factory` 仓库根目录执行以下命令。先核查目标目录中是否已有同名文件，并使用 `cp -i` 防止静默覆盖已有自定义配置：

```bash
mkdir -p ~/.config/systemd/user
ls -la ~/.config/systemd/user/software-factory-watchdog.* 2>/dev/null || true
cp -i scripts/systemd/software-factory-watchdog.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
```

确认配置无误后，按需启用定时器（**只需启用 `.timer`，不要单独 enable `.service`**）：

```bash
systemctl --user enable --now software-factory-watchdog.timer
```

调度与计时说明：

- `OnStartupSec=2min`：systemd 用户管理器启动 2 分钟后首次触发；**若启用时当前用户管理器已运行超过 2 分钟，执行 `enable --now` 后可能立即触发一次巡检**。
- `OnUnitActiveSec=5min`：距上次触发后每 5 分钟再次触发。
- `AccuracySec=1min`：计时精度为 1 分钟，允许 systemd 合并唤醒窗口以降低能耗。

## 5. 状态、日志与排障

查看定时器调度状态、最近一次服务运行状态与完整日志：

```bash
systemctl --user status software-factory-watchdog.timer
systemctl --user list-timers --all software-factory-watchdog.timer
systemctl --user status software-factory-watchdog.service
journalctl --user -u software-factory-watchdog.service -n 50 --no-pager
```

排障提示：

- **退出码 `0` 仍需检查 `errors` 列表**：当单个仓库目录缺失或状态文件损坏时，`factory.cli watchdog --all` 仍会以退出码 `0`（`SUCCESS`）返回，仅在标准输出的 JSON 中记录 `errors` 列表；排查异常时务必核对 `journalctl` 输出的 JSON `errors` 字段。
- **通知异常排查**：如触发了熔断但未收到桌面或代理回调通知，请查看对应任务的 `<run_dir>/logs/notify.log`。

## 6. 停用与卸载

```bash
systemctl --user disable --now software-factory-watchdog.timer
rm -f ~/.config/systemd/user/software-factory-watchdog.{service,timer}
systemctl --user daemon-reload
systemctl --user reset-failed software-factory-watchdog.service 2>/dev/null || true
```

> 注意：以上命令会**保留**覆盖目录 `~/.config/systemd/user/software-factory-watchdog.service.d/`，以免误删用户原有的独立自定义配置。若此前通过 `systemctl --user edit` 新增过 drop-in 文件，请先检查目录内容，核对后仅移除本次新增的文件（如 `override.conf`），确认目录为空后再按需 `rmdir`：
>
> ```bash
> ls -la ~/.config/systemd/user/software-factory-watchdog.service.d/ 2>/dev/null || true
> ```

## 7. 登录限制与非 systemd 可选方案

- **运行前提与限制**：用户级定时器依赖 `systemd --user` 实例；**用户管理器未启动时不执行巡检**。本仓库默认不要求启用 `linger`，因此**不保证无人登录开机后自动运行**。
- **非 systemd 环境可选 `cron` 方案**：若宿主机未使用 systemd，可改用 `crontab -e` 添加以下条目（**切勿与 systemd timer 同时启用**）：

```cron
*/5 * * * * PYTHONPATH=/home/<user>/code/software-factory /usr/bin/python3 -m factory.cli watchdog --all >> /tmp/software-factory-watchdog.log 2>&1
```
