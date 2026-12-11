# switch-system

Windows 侧的一键双系统切换脚本。它只设置**下一次启动**的启动项，不会修改默认操作系统，也不需要备份 BCD。

原理：

- UEFI 固件启动项（Ubuntu / GRUB / 另一个 Windows 的 EFI 项）：使用 `bcdedit /set {fwbootmgr} bootsequence {GUID}`。
- BCD 中的另一个 Windows 启动加载器：使用 `bcdedit /bootsequence {GUID}`。

`bootsequence` 只对下一次启动生效，重启后会自动恢复默认启动项。

## 环境要求

- Windows，且依赖系统自带的 `bcdedit.exe`。
- Python 3.8 及以上，仅使用标准库，无需安装第三方依赖。
- 需要管理员权限。脚本会自动请求 UAC 提权；取消提权则不会继续读取或修改 BCD。

## 使用方法

在项目目录执行：

```powershell
python switch_system.py
```

命令会自动识别另一个系统，倒计时 5 秒后设置一次性启动项并重启。倒计时期间按 `Ctrl+C` 可取消，取消时不会修改 BCD。

### 常用参数

```powershell
python switch_system.py --list
```

列出启动菜单项、全部 BCD 条目和已设置的一次性启动项（只读）。条目会标注为 `[当前系统]`、`[可切换]` 或 `[忽略]`；恢复环境、回滚、内存诊断、设备项等会被忽略，但仍可通过编号强制指定。

```powershell
python switch_system.py --to ubuntu
python switch_system.py --to 1
python switch_system.py --to '{xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx}'
```

指定切换目标。`--to` 支持 `--list` 中的编号、描述里的名称关键字，或完整 GUID。名称匹配到多个条目时，需要改用编号或 GUID。

```powershell
python switch_system.py --to 1 --yes
```

跳过倒计时，立即设置并重启。

```powershell
python switch_system.py --to 1 --no-restart
```

只设置下一次启动项，不自动重启，稍后手动重启即可。

```powershell
python switch_system.py --dry-run
```

只打印将要执行的命令，不修改 BCD，也不重启。

```powershell
python switch_system.py --clear
```

清除已设置的一次性启动项，下次启动恢复默认系统。

```powershell
python switch_system.py --seconds 10
```

把重启前的倒计时改为 10 秒，默认 5 秒。

```powershell
python switch_system.py --diag
```

把 `bcdedit` 的原始输出保存到脚本同目录下的 `bcd_diag.txt`，用于排查条目缺失、名称相同或解析异常等问题。

查看完整参数：

```powershell
python switch_system.py --help
```

## 说明

- 自动模式下，脚本会排除当前 Windows、不在启动菜单中的隐藏项，以及恢复/诊断/固件设备等非系统条目。
- 检测到多个可切换系统时，脚本会列出候选并要求输入序号；直接回车取消。
- 提权后的新窗口在结束前会等待按回车，方便查看输出。
- `pyrightconfig.json` 用于配置本项目的编辑器类型检查规则。
