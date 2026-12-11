# -*- coding: utf-8 -*-
"""一键切换双系统（Windows 侧）。

原理：bcdedit 的 bootsequence 只对“下一次启动”生效，重启后自动恢复默认系统，
因此不会改动默认启动项，也不需要备份 BCD。
脚本会自动忽略 Windows 恢复环境 / 系统回滚 / 内存诊断 / 固件设备项，只把真正
能启动的系统列为切换候选（--list 中仍会列出被忽略项）。

支持两类目标：
  1) UEFI 固件启动项（ubuntu / GRUB / 第二个 Windows 的 EFI 项）
     -> bcdedit /set {fwbootmgr} bootsequence {GUID}
  2) BCD 里的另一个 Windows 启动加载器
     -> bcdedit /bootsequence {GUID}

用法（Python 3.8+，仅标准库，Windows 专用）：
  python switch_system.py                 自动识别另一个系统，倒计时后切换并重启
  python switch_system.py --list          列出所有启动项（只读）
  python switch_system.py --to ubuntu     按名称关键字 / --list 中的编号 / GUID 指定目标
  python switch_system.py --to 1 --yes   跳过倒计时立即切换
  python switch_system.py --dry-run       只打印将要执行的命令，不修改、不重启
  python switch_system.py --no-restart    只设置下次启动项，稍后自己重启
  python switch_system.py --clear         清除已设置的一次性启动项
  python switch_system.py --diag          把 bcdedit 原始输出保存到 bcd_diag.txt 以便排查

说明：bcdedit 读/写 BCD 都需要管理员权限，脚本会自动弹 UAC 提权（包括
--list / --dry-run 这类只读操作）。重启前默认有 5 秒倒计时，Ctrl+C 可取消，
取消时不会写入任何 BCD 修改。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

GUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
IDENT_RE = re.compile(r"^\s*(?:identifier|标识符)\s*\{\s*([^{}]+?)\s*\}\s*$", re.I)
DESC_RE = re.compile(r"^\s*(?:description|描述)\s+(.+?)\s*$", re.I)
PATH_RE = re.compile(r"^\s*(?:path|路径|应用路径)\s+(.+?)\s*$", re.I)
DEVICE_RE = re.compile(r"^\s*(?:device|设备)\s+(.+?)\s*$", re.I)
BOOTSEQ_RE = re.compile(r"^\s*bootsequence\s+\{?([^}\s]+)\}?", re.I | re.M)
DEFAULT_RE = re.compile(r"^\s*default\s+\{?([^}\s]+)\}?", re.I | re.M)
CURRENT_GUID_RE = re.compile(
    r"^\s*(?:identifier|标识符)\s+\{?([0-9a-fA-F-]{36})\}?", re.I | re.M
)
ELEMENT_LINE_RE = re.compile(r"^([a-z][a-z0-9]*)\s+\{?([^}\s]+)\}?\s*$", re.I)
GUID_ONLY_RE = re.compile(r"^\{?([^}\s]+)\}?$")
SEPARATOR_RE = re.compile(r"^[-=\s]+$")
ATTR_LINE_RE = re.compile(
    r"^\s*(?:identifier|标识符|description|描述|device|设备|path|路径|应用路径|"
    r"osdevice|systemroot|inherit|default|displayorder|bootsequence|timeout|超时|"
    r"resumeobject|recoverysequence|isolatedcontext|bootstatuspolicy|"
    r"hypervisorlaunchtype|testsigning|nointegritychecks|quietboot)\s",
    re.I,
)
# BCD 元素名一般是全小写单词 + 值，如 "allowedinmemorysettings 0x15000075"
ATTR_ELEMENT_RE = re.compile(r"^[a-z][a-z0-9]*\s+\S")
MULTISPACE_RE = re.compile(r"\s{2,}")


def looks_like_entry_title(line: str) -> bool:
    """区分条目名（如 Windows Boot Loader）与属性行，兼容中英文及无缩进输出。"""
    text = line.strip()
    if not text or SEPARATOR_RE.match(text) or text.startswith("{"):
        return False
    if ATTR_LINE_RE.match(line) or ATTR_ELEMENT_RE.match(text):
        return False
    if MULTISPACE_RE.search(line):
        return False
    return True


# 这些条目代表当前正在运行的 Windows，不作为自动切换的候选
CURRENT_MARKERS = (
    "windows boot manager",
    "windows 启动管理器",
    "windows启动管理器",
    "windows bootmgr",
)
# 固件里的启动设备/工具项，以及 Windows 自带的恢复/回滚条目，都不是另一个系统
NON_SYSTEM_MARKERS = (
    "efi shell", "setup", "diagnostic", "usb", "cd/dvd", "dvd", "network",
    "pxe", "hard drive", "floppy", "removable", "firmware settings",
    "启动设置", "诊断", "光驱", "硬盘", "网络设备", "u盘", "u 盘", "移动存储",
    "recovery", "恢复", "rollback", "回滚", "memory diagnostic", "内存诊断",
    "windows pe", "winpe", "safe mode", "安全模式", "boot sector", "引导扇区",
    "resume", "休眠恢复",
)
SKIP_GUIDS = {"fwbootmgr", "bootmgr", "current", "default", "memdiag", "ramdiskoptions"}
PARSE_SKIP_GUIDS = {"fwbootmgr", "bootmgr", "memdiag", "ramdiskoptions"}


@dataclass
class BootEntry:
    guid: str
    description: str
    kind: str  # "firmware" 或 "osloader"
    section: str = ""
    path: str = ""
    device: str = ""
    in_menu: bool = True  # 是否出现在 {bootmgr} 的 displayorder 中
    is_running: bool = False  # 是否当前正在运行的系统（/enum {current} /v）


def console_cp() -> int:
    try:
        return int(ctypes.windll.kernel32.GetConsoleOutputCP()) or 936
    except Exception:
        return 936


def decode(data: bytes) -> str:
    for enc in (f"cp{console_cp()}", "gbk", "utf-8"):
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def run(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
    except OSError as exc:
        return -1, f"无法执行 {cmd[0]}: {exc}"
    return proc.returncode, decode(proc.stdout or b"")


def bcdedit(*args: str) -> tuple[int, str]:
    return run(["bcdedit.exe", *args])


def parse_element_list(text: str, name: str) -> list[str]:
    """解析 displayorder 这类可跨多行的 BCD 列表元素。"""
    values: list[str] = []
    collecting = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            collecting = False
            continue
        m = ELEMENT_LINE_RE.match(line)
        if m:
            key, value = m.group(1).lower(), m.group(2)
            if key == name:
                collecting = True
                values.append(norm_guid(value))
            elif collecting:
                collecting = False
            continue
        if collecting:
            g = GUID_ONLY_RE.fullmatch(line)
            if g and valid_identifier(g.group(1)):
                values.append(norm_guid(g.group(1)))
            else:
                collecting = False
    return values


def read_current_guid() -> str:
    """取当前运行系统的真实 GUID（/v 下 identifier 不再是 {current} 别名）。"""
    rc, out = bcdedit("/enum", "{current}", "/v")
    if rc == 0:
        m = CURRENT_GUID_RE.search(out)
        if m:
            return m.group(1).lower()
    return ""


def read_boot_menu() -> tuple[set[str], str]:
    """读取启动菜单中真正可见的系统（displayorder）及默认项。"""
    rc, out = bcdedit("/enum", "{bootmgr}", "/v")
    if rc != 0:
        return set(), ""
    order = set(parse_element_list(out, "displayorder"))
    m = DEFAULT_RE.search(out)
    return order, norm_guid(m.group(1)) if m else ""


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevate(extra_args: list[str]) -> int:
    script = os.path.abspath(sys.argv[0])
    params = subprocess.list2cmdline([script, *extra_args, "--elevated"])
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, None, 1
        )
    except Exception as exc:
        print(f"提权失败：{exc}")
        return 1
    if int(rc) <= 32:
        print("提权失败：未获得管理员权限（UAC 被取消）。")
        return 1
    print("已请求管理员权限，请在新窗口确认操作。")
    return 0


def norm_guid(guid: str) -> str:
    return guid.strip().strip("{}").lower()


def guid_arg(guid: str) -> str:
    g = guid.strip()
    return g if g.startswith("{") and g.endswith("}") else "{" + g + "}"


def valid_identifier(guid: str) -> bool:
    g = norm_guid(guid)
    return bool(GUID_RE.fullmatch(g)) or g in {"current", "default"}


def _has_separators(lines: list[str]) -> bool:
    return any(SEPARATOR_RE.fullmatch(line.strip()) for line in lines if line.strip())


def _is_title_start(lines: list[str], i: int, has_separators: bool) -> bool:
    line = lines[i]
    if line[:1].isspace() or not looks_like_entry_title(line):
        return False
    if not has_separators:
        return True
    nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
    return bool(nxt) and bool(SEPARATOR_RE.fullmatch(nxt))


def split_blocks(text: str) -> list[list[str]]:
    """按空行分块，块内再按“条目名 + 分隔线”切分。

    bcdedit 的每个条目都是「顶格条目名 / 分隔线 / 缩进属性行」，据此切分可以
    避免把 allowedinmemorysettings 等未列入白名单的属性行误当成新条目。
    """
    paragraphs: list[list[str]] = []
    cur: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            if cur:
                paragraphs.append(cur)
                cur = []
            continue
        cur.append(line)
    if cur:
        paragraphs.append(cur)

    blocks: list[list[str]] = []
    for para in paragraphs:
        has_sep = _has_separators(para)
        sub: list[str] = []
        for i, line in enumerate(para):
            if i > 0 and _is_title_start(para, i, has_sep) and sub:
                blocks.append(sub)
                sub = []
            sub.append(line)
        if sub:
            blocks.append(sub)
    return blocks


def parse_entries(text: str, kind: str) -> list[BootEntry]:
    entries: list[BootEntry] = []
    for block in split_blocks(text):
        guid = ""
        description = ""
        section = ""
        path = ""
        device = ""
        for line in block:
            if not section and not line[:1].isspace() and looks_like_entry_title(line):
                section = line.strip()
            m = IDENT_RE.match(line)
            if m and not guid:
                guid = m.group(1).strip()
            m = DESC_RE.match(line)
            if m and not description:
                description = m.group(1).strip()
            m = PATH_RE.match(line)
            if m and not path:
                path = m.group(1).strip()
            m = DEVICE_RE.match(line)
            if m and not device:
                device = m.group(1).strip()
        # 必须有自己的 identifier 行；绝不从 recoverysequence 等属性行“借” GUID
        if not guid or not valid_identifier(guid):
            continue
        if norm_guid(guid) in PARSE_SKIP_GUIDS:
            continue
        entries.append(
            BootEntry(
                guid=guid,
                description=description or section or guid_arg(guid),
                kind=kind,
                section=section,
                path=path,
                device=device,
            )
        )
    return entries


def collect_entries() -> list[BootEntry]:
    entries: list[BootEntry] = []

    rc, out = bcdedit("/enum", "firmware")
    if rc == 0:
        fw = parse_entries(out, "firmware")
        entries.extend(fw)
        if not fw:
            print("[提示] bcdedit /enum firmware 未解析到 UEFI 固件启动项，原始输出：")
            for line in [l.strip() for l in out.splitlines() if l.strip()][:8]:
                print("       " + line)
            if "{fwbootmgr}" in out:
                print("       本机为 UEFI；固件启动顺序中只有 Windows Boot Manager，未发现其它系统。")
            else:
                print("       可能为 Legacy BIOS/MBR 或输出格式不同；可运行 --diag 保存完整输出排查。")
    else:
        first = out.strip().splitlines()[0] if out.strip() else "(无输出)"
        print(f"[提示] 无法枚举 UEFI 固件启动项: {first}")
        print("       若另一系统通过 UEFI 启动，请确认本机为 UEFI/GPT 且以管理员运行。")

    rc, out = bcdedit("/enum", "osloader")
    if rc == 0:
        entries.extend(parse_entries(out, "osloader"))
    else:
        print(f"[提示] 无法枚举 Windows 启动加载器：{out.strip()}")

    seen: set[tuple[str, str]] = set()
    unique: list[BootEntry] = []
    for entry in entries:
        key = (entry.kind, norm_guid(entry.guid))
        if key not in seen:
            seen.add(key)
            unique.append(entry)
    running_guid = read_current_guid()
    menu, _default = read_boot_menu()
    for entry in unique:
        if entry.kind != "osloader":
            continue
        if running_guid and norm_guid(entry.guid) == running_guid:
            entry.is_running = True
        if menu:  # 只有成功读到 displayorder 才应用过滤，避免解析失败时误杀
            entry.in_menu = (
                norm_guid(entry.guid) in menu
                or norm_guid(entry.guid) == "current"
                or entry.is_running
            )
    return unique


def is_current_windows(entry: BootEntry) -> bool:
    if entry.is_running or norm_guid(entry.guid) in SKIP_GUIDS:
        return True
    desc = entry.description.lower()
    if entry.kind == "firmware" and any(m in desc for m in CURRENT_MARKERS):
        return True
    return False


def is_system_entry(entry: BootEntry) -> bool:
    if entry.kind == "osloader" and not entry.in_menu:
        return False  # 不在启动菜单里，是隐藏的恢复/重复项
    desc = entry.description.lower()
    return not any(marker in desc for marker in NON_SYSTEM_MARKERS)


def kind_label(entry: BootEntry) -> str:
    return "UEFI 固件项" if entry.kind == "firmware" else "Windows 启动项"


def print_entries(entries: list[BootEntry]) -> None:
    print("BCD 启动项：")
    print("-" * 72)
    usable = 0
    for i, entry in enumerate(entries, 1):
        if is_current_windows(entry):
            flag = "[当前系统]"
        elif is_system_entry(entry):
            flag = "[可切换]"
            usable += 1
        else:
            flag = "[忽略]"  # 恢复环境/回滚/设备项，不是另一套系统
        print(f"{i:>2}. {flag} {entry.description}")
        if flag != "[忽略]":
            print(f"     类型: {kind_label(entry)}   GUID: {guid_arg(entry.guid)}")
            if entry.device:
                print(f"     设备: {entry.device}")
            if entry.path:
                print(f"     路径: {entry.path}")
    print("-" * 72)
    print(f"共 {len(entries)} 个条目，{usable} 个可作为切换目标；其余为恢复/设备项，已忽略。")
    print("忽略项仍可用 --to <编号> 强制指定。")


def show_boot_menu(entries: list[BootEntry]) -> None:
    """打印启动菜单里真正可见的系统，与系统属性对话框的下拉列表一致。"""
    menu, default = read_boot_menu()
    if not menu:
        print("启动菜单: 未能读取 displayorder（可运行 --diag 查看原始输出）。")
        return
    names: list[str] = []
    for entry in entries:
        if entry.kind == "osloader" and (
            norm_guid(entry.guid) in menu or norm_guid(entry.guid) == "current"
        ):
            names.append(entry.description)
    print("启动菜单项:", "、".join(names) if names else "未匹配到条目")
    if default:
        matched = [e.description for e in entries if norm_guid(e.guid) == default]
        if not matched:
            # /v 下 default 是真实 GUID，而 /enum osloader 把当前项显示成 {current}
            matched = [e.description for e in entries if norm_guid(e.guid) == "current"]
        print("默认操作系统:", matched[0] if matched else guid_arg(default))


def show_bootsequence() -> None:
    found = False
    for ident in ("{fwbootmgr}", "{bootmgr}"):
        rc, out = bcdedit("/enum", ident)
        if rc != 0:
            continue
        m = BOOTSEQ_RE.search(out)
        if m:
            found = True
            print(f"已设置的一次性启动项 ({ident}): {guid_arg(m.group(1))}")
    if not found:
        print("当前未设置一次性启动项，下次启动仍使用默认系统。")


def auto_pick(entries: list[BootEntry]) -> BootEntry | None:
    candidates = [
        e for e in entries if not is_current_windows(e) and is_system_entry(e)
    ]
    if not candidates:
        print("自动判定未能确定切换目标（隐藏/恢复类条目已按启动菜单排除）。")
        print("请运行 --list 查看“启动菜单项”，或 --diag 保存完整输出；也可用 --to <GUID> 指定。")
        return None
    if len(candidates) == 1:
        return candidates[0]
    print("检测到多个可切换的系统，请选择目标：")
    for i, entry in enumerate(candidates, 1):
        extra = f"  设备: {entry.device}" if entry.device else ""
        print(f"{i:>2}. {entry.description}  [{kind_label(entry)}] {guid_arg(entry.guid)}{extra}")
    if len({e.description for e in candidates}) == 1:
        print("这些条目名称相同，请按上面的设备/分区区分；不确定时先运行 --list 或 --diag。")
    try:
        raw = input("输入序号（直接回车取消）: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        return None
    if not raw.isdigit() or not 1 <= int(raw) <= len(candidates):
        print("已取消。也可使用 --to 直接指定。")
        return None
    return candidates[int(raw) - 1]


def find_target(entries: list[BootEntry], spec: str) -> BootEntry | None:
    if spec.isdigit() and 1 <= int(spec) <= len(entries):
        return entries[int(spec) - 1]
    key = spec.strip().strip("{}").lower()
    for entry in entries:
        if norm_guid(entry.guid) == key:
            return entry
    matches = [e for e in entries if key in e.description.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        print("名称匹配到多个条目，请改用编号或完整 GUID：")
        for entry in matches:
            print(f"  {entry.description}  {guid_arg(entry.guid)}")
    else:
        print(f"未找到与 '{spec}' 匹配的启动项。请先运行 --list。")
    return None


def set_boot_once(entry: BootEntry, dry_run: bool = False) -> bool:
    if entry.kind == "firmware":
        cmd = ["bcdedit.exe", "/set", "{fwbootmgr}", "bootsequence", guid_arg(entry.guid)]
    else:
        cmd = ["bcdedit.exe", "/bootsequence", guid_arg(entry.guid)]
    if dry_run:
        print("将执行:", subprocess.list2cmdline(cmd))
        return True
    rc, out = run(cmd)
    if rc != 0:
        print("设置一次性启动项失败：")
        print(out.strip())
        print("请确认以管理员身份运行，且系统为 UEFI 启动（--list 能列出固件项）。")
        return False
    print("已设置下次启动项:", entry.description)
    return True


def clear_boot_once(dry_run: bool = False) -> None:
    for ident in ("{fwbootmgr}", "{bootmgr}"):
        cmd = ["bcdedit.exe", "/deletevalue", ident, "bootsequence"]
        if dry_run:
            print("将执行:", subprocess.list2cmdline(cmd))
            continue
        rc, out = run(cmd)
        state = "完成" if rc == 0 else "跳过（原本未设置或不支持）"
        print(f"清除 {ident} bootsequence: {state}")
        if rc != 0 and out.strip():
            print("  ", out.strip().splitlines()[0])


def countdown(seconds: int) -> bool:
    if seconds <= 0:
        return True
    print(f"{seconds} 秒后将重启进入目标系统，按 Ctrl+C 取消（不会修改 BCD）。")
    try:
        for left in range(seconds, 0, -1):
            print(f"\r{left:>2} 秒 ... ", end="", flush=True)
            time.sleep(1)
        print()
        return True
    except KeyboardInterrupt:
        print("\n已取消，未做任何修改。")
        return False


def restart(dry_run: bool = False) -> bool:
    cmd = ["shutdown.exe", "/r", "/t", "0"]
    if dry_run:
        print("将执行:", subprocess.list2cmdline(cmd))
        return True
    rc, out = run(cmd)
    if rc != 0:
        print("重启命令执行失败：", out.strip())
        return False
    print("正在重启...")
    return True


DIAG_COMMANDS = (
    ("/enum", "firmware"),
    ("/enum", "osloader", "/v"),
    ("/enum", "{bootmgr}", "/v"),
    ("/enum", "{current}", "/v"),
    ("/enum", "{fwbootmgr}", "/v"),
)


def dump_diagnostics() -> None:
    """保存 bcdedit 原始输出，便于排查同名条目 / 固件项缺失。"""
    out_path = Path(sys.argv[0]).resolve().with_name("bcd_diag.txt")
    parts = []
    for argv in DIAG_COMMANDS:
        rc, out = bcdedit(*argv)
        parts.append(f"===== bcdedit {' '.join(argv)} (rc={rc}) =====\n{out.strip()}\n")
    try:
        out_path.write_text("\n".join(parts), encoding="utf-8")
        print(f"诊断输出已写入: {out_path}")
    except OSError as exc:
        print(f"写入诊断文件失败: {exc}")
        print("\n".join(parts))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="一键切换双系统：设置一次性启动项并重启（需要管理员权限）"
    )
    parser.add_argument("--list", action="store_true", help="列出启动菜单项、全部 BCD 条目与一次性启动项（只读）")
    parser.add_argument("--to", metavar="目标", help="按编号/名称关键字/GUID 指定目标系统")
    parser.add_argument("--yes", "-y", action="store_true", help="跳过倒计时，立即切换并重启")
    parser.add_argument("--seconds", type=int, default=5, metavar="N", help="重启前倒计时秒数，默认 5")
    parser.add_argument("--no-restart", action="store_true", help="只设置下次启动项，不重启")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要执行的命令，不修改也不重启")
    parser.add_argument("--clear", action="store_true", help="清除已设置的一次性启动项")
    parser.add_argument("--diag", action="store_true", help="把 bcdedit 原始输出保存到 bcd_diag.txt 以便排查")
    parser.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)
    return parser


def main() -> int:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(errors="replace")
        except Exception:
            pass

    args = build_parser().parse_args()

    if sys.platform != "win32":
        print("此脚本仅支持 Windows（依赖 bcdedit）。")
        return 1

    if not is_admin():
        if args.elevated:
            print("仍未获得管理员权限，无法读取/写入 BCD。请右键以管理员身份运行。")
            return 1
        return elevate(sys.argv[1:])

    code = 0
    restarted = False
    entries = collect_entries()

    if args.diag:
        dump_diagnostics()
    elif not entries:
        print("未读取到任何启动项，请确认以管理员身份运行，或检查是否为 UEFI 启动。")
        code = 1
    elif args.list:
        print_entries(entries)
        show_boot_menu(entries)
        show_bootsequence()
    elif args.clear:
        clear_boot_once(args.dry_run)
    else:
        target = find_target(entries, args.to) if args.to else auto_pick(entries)
        if target is None:
            code = 1
        else:
            print(f"目标系统: {target.description}  [{kind_label(target)}]  {guid_arg(target.guid)}")
            if not is_system_entry(target) and not is_current_windows(target):
                print("[警告] 所选条目看起来是恢复/设备项，通常不是可启动的系统。")
            if args.dry_run:
                set_boot_once(target, dry_run=True)
                if not args.no_restart:
                    restart(dry_run=True)
                print("dry-run 结束：未修改 BCD，未重启。")
            elif args.yes or countdown(args.seconds):
                if not set_boot_once(target):
                    code = 1
                elif args.no_restart:
                    print("设置完成，下次手动重启即可进入该系统（仅生效一次）。")
                else:
                    restarted = restart()
                    code = 0 if restarted else 1

    if args.elevated and not restarted:
        try:
            input("\n按回车键关闭窗口...")
        except (EOFError, KeyboardInterrupt):
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
