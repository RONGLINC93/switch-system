"""户型装修设计 · Git 拉取脚本

用法：
    python pull.py    从远端拉取 main 分支并 rebase 到本地

说明：
    - 从项目根目录 .env 读取 GITHUB_TOKEN 与 GITHUB_REPO_URL（该文件已被 .gitignore 排除，切勿提交）
    - 本地未初始化 git 时自动 init 并关联 origin，首次拉取后建立本地 main 分支
    - 远端还没有 main 分支时提示无需拉取
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BRANCH = "main"


def load_env() -> dict:
    env = {}
    p = ROOT / ".env"
    if not p.exists():
        sys.exit("[x] 未找到 .env，请先创建 GITHUB_TOKEN 与 GITHUB_REPO_URL 两项")
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    if not env.get("GITHUB_TOKEN") or not env.get("GITHUB_REPO_URL"):
        sys.exit("[x] .env 中缺少 GITHUB_TOKEN 或 GITHUB_REPO_URL")
    return env


def git(*args: str, check: bool = True, show: bool = True):
    """执行 git 命令，输出直通终端（show=False 时捕获输出）。"""
    if show:
        print("$", "git " + " ".join(args))
    r = subprocess.run(["git", *args], cwd=ROOT, shell=True,
                       capture_output=not show, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        if not show and (r.stdout or r.stderr):
            print(r.stdout or "", r.stderr or "")
        sys.exit(f"[x] git 命令失败（退出码 {r.returncode}）：git {' '.join(args)}")
    return r


def remote_url(env: dict) -> str:
    url = env["GITHUB_REPO_URL"].rstrip("/")
    token = env["GITHUB_TOKEN"]
    # 将 https://github.com/... 换成带令牌的地址，免去每次输密码
    if token and url.startswith("https://github.com/"):
        url = f"https://{token}@github.com/" + url.split("github.com/", 1)[1]
    return url


def ensure_repo(env: dict):
    """确保仓库已初始化并关联 origin（幂等）。"""
    if not (ROOT / ".git").exists():
        print("[i] 未初始化 git，执行 git init ...")
        git("init", "-b", BRANCH)
    url = remote_url(env)
    r = git("remote", "get-url", "origin", check=False, show=False)
    if r.returncode != 0:
        git("remote", "add", "origin", url, show=False)      # 带令牌的地址不回显
    else:
        git("remote", "set-url", "origin", url, show=False)  # 令牌更换后同步更新


def remote_has_branch(env: dict) -> bool:
    r = git("ls-remote", "--heads", "origin", BRANCH, check=False, show=False)
    if r.returncode != 0:
        sys.exit("[x] 无法访问远端仓库，请检查 GITHUB_REPO_URL 是否正确、令牌是否有该仓库权限")
    return BRANCH in r.stdout


def countdown(seconds: int = 5):
    """结束后倒计时，让双击运行的用户看清结果，按 Ctrl+C 可立即退出。"""
    try:
        for i in range(seconds, 0, -1):
            print(f"\r{i} 秒后退出...", end="", flush=True)
            time.sleep(1)
        print("\r" + " " * 20, end="\r", flush=True)
    except KeyboardInterrupt:
        pass


def is_rebasing() -> bool:
    """是否处于 rebase 冲突中（pull --rebase 冲突后会留下 rebase-merge/apply 目录）。"""
    gitdir = ROOT / ".git"
    return (gitdir / "rebase-merge").exists() or (gitdir / "rebase-apply").exists()


def conflicted_files() -> list:
    """返回当前处于冲突（unmerged）状态的文件列表。"""
    r = git("diff", "--name-only", "--diff-filter=U", check=False, show=False)
    if r.returncode != 0:
        return []
    return [f for f in r.stdout.splitlines() if f.strip()]


def ask_local_or_remote(files: list) -> str:
    """就 plans 目录的冲突询问用户保留本地还是远程，返回 'local' 或 'remote'。"""
    print("\n[i] 以下 plans 目录文件存在冲突，请选择保留哪边：")
    for f in files:
        print(f"    - {f}")
    print("    l / 本地  保留你本机上的改动")
    print("    r / 远程  采用远端仓库的内容")
    while True:
        ans = input("请选择 (l/r)：").strip().lower()
        if ans in ("l", "local", "本地"):
            return "local"
        if ans in ("r", "remote", "远程"):
            return "remote"
        print("    输入无效，请输入 l 或 r")


def resolve_conflicts_interactive() -> bool:
    """交互式解决拉取冲突。

    plans 目录下的冲突可自动选择本地 / 远程解决；其余目录的冲突需手动处理。
    返回 True 表示冲突已解决并完成 rebase，False 表示需要用户手动介入。
    """
    while True:
        files = conflicted_files()
        if not files:
            # 已无冲突标记，尝试继续 rebase
            r = git("rebase", "--continue", check=False)
            if r.returncode == 0:
                return True
            print(r.stdout or "", r.stderr or "")
            # continue 后若再次进入冲突则回到循环，否则视为失败
            if conflicted_files():
                continue
            print("[x] git rebase --continue 失败，请手动处理")
            return False

        plans = [f for f in files if f.startswith("plans/")]

        print("\n[i] 检测到冲突文件：")
        for f in files:
            print(f"    [plans] {f}" if f in plans else f"    [其他] {f}")

        if not plans:
            print("[x] 存在 plans 目录以外的冲突文件，请手动解决后运行 git rebase --continue")
            return False

        choice = ask_local_or_remote(plans)
        for f in plans:
            # rebase 中 ours/theirs 与直觉相反：HEAD 指向远端 onto，
            # 被重放的才是本地 commit，故「本地」取 theirs、「远程」取 ours。
            flag = "--theirs" if choice == "local" else "--ours"
            git("checkout", flag, "--", f, show=False)
            git("add", f, show=False)
        print(f"[ok] 已按「{'本地' if choice == 'local' else '远程'}」解决 {len(plans)} 个 plans 冲突文件")


def main():
    env = load_env()
    ensure_repo(env)
    if not remote_has_branch(env):
        print(f"[i] 远端还没有 {BRANCH} 分支，无需拉取")
        return
    r = git("pull", "--rebase", "origin", BRANCH, check=False)
    if r.returncode != 0:
        if is_rebasing():
            # 冲突时进入交互式解决；仍无法解决则中止
            if not resolve_conflicts_interactive():
                sys.exit("[x] 拉取中止，存在无法自动解决的冲突")
        else:
            sys.exit(f"[x] git pull --rebase 失败（退出码 {r.returncode}），请检查网络或远端状态")
    print(f"[ok] 已从 origin/{BRANCH} 拉取并 rebase")
    countdown()


if __name__ == "__main__":
    main()
