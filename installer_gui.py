#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minecraft 离线启动器安装程序（Windows）。

正常双击：显示图形安装向导。
命令行：
    MinecraftLauncherSetup.exe --silent [--install-dir DIR] [--no-shortcuts] [--force-managed]

流程：检测 Python(>=3.10, tkinter) 与 minecraft_launcher_lib>=8.0、requests；
缺失时安装 Python 3.13.7（安装器按需下载并校验 SHA-256），并在独立 venv 中离线安装内置 wheels；
环境就绪后才复制启动器本体并创建快捷方式。
"""
import argparse
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from pathlib import Path

APP_NAME = "Minecraft 离线启动器"
SETUP_VERSION = "1.0.0"
MLL_REQUIRED = "8.0"
PYTHON_INSTALLER_NAME = "python-3.13.7-amd64.exe"
PYTHON_INSTALLER_SHA256 = "B12E2E82461AC8E51FC43289050BC8EB937A32D84CE4D242E2C88258C37CF2BB"
PYTHON_INSTALLER_URLS = [
    ("华为云镜像", "https://mirrors.huaweicloud.com/python/3.13.7/python-3.13.7-amd64.exe"),
    ("npmmirror 镜像", "https://npmmirror.com/mirrors/python/3.13.7/python-3.13.7-amd64.exe"),
    ("Python 官网", "https://www.python.org/ftp/python/3.13.7/python-3.13.7-amd64.exe"),
    ("阿里云镜像", "https://mirrors.aliyun.com/python-release/windows/python-3.13.7-amd64.exe"),
]
SHORTCUT_NAME = "Minecraft 离线启动器"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class InstallError(Exception):
    pass


def bundle_root():
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def bundle_assets():
    return bundle_root() / "assets"


def default_install_dir():
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "MinecraftOfflineLauncher"
    return Path.home() / "MinecraftOfflineLauncher"


def _python_env():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def run_hidden(cmd, timeout=60, cwd=None, extra_env=None):
    """带超时运行子进程（隐藏控制台窗口），输出合并为 UTF-8 文本。"""
    env = _python_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(c) for c in cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )


def _tail(text, limit=2000):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "..." + text[-limit:]


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def version_tuple(text):
    parts = []
    for chunk in str(text or "").replace("-", ".").split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits == "":
            break
        parts.append(int(digits))
    return tuple(parts)


PROBE_CODE = r"""
import json, sys
r = {"ok": False, "version": list(sys.version_info[:3]), "executable": sys.executable}
try:
    import tkinter
    r["tkinter"] = True
except Exception as e:
    r["tkinter"] = False
    r["tkinter_error"] = repr(e)
try:
    import minecraft_launcher_lib
    try:
        from importlib.metadata import version as _version
        r["mll"] = _version("minecraft-launcher-lib")
    except Exception:
        r["mll"] = getattr(minecraft_launcher_lib, "__version__", "")
    r["mll_import"] = True
except Exception as e:
    r["mll_import"] = False
    r["mll_error"] = repr(e)
try:
    import requests
    r["requests"] = getattr(requests, "__version__", "")
    r["requests_import"] = True
except Exception as e:
    r["requests_import"] = False
    r["requests_error"] = repr(e)
r["ok"] = True
print("MCLPROBE:" + json.dumps(r, ensure_ascii=True))
"""
PROBE_PREFIX = "MCLPROBE:"


def probe_python(exe_path):
    exe_path = str(exe_path)
    if not os.path.isfile(exe_path):
        return None
    try:
        cp = run_hidden([exe_path, "-c", PROBE_CODE], timeout=25)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"exe": exe_path, "ok": False, "error": str(e)}
    info = {"exe": exe_path, "ok": False, "probe_returncode": cp.returncode}
    for line in (cp.stdout or "").splitlines():
        if line.startswith(PROBE_PREFIX):
            try:
                info.update(json.loads(line[len(PROBE_PREFIX):]))
            except Exception:
                pass
    reported = info.get("executable")
    if isinstance(reported, str) and os.path.isfile(reported):
        info["exe"] = os.path.abspath(reported)
    if not info.get("ok"):
        info["error"] = _tail(cp.stdout, 400) or f"exit code {cp.returncode}"
    return info


def is_env_ready(info):
    """Python>=3.10、tkinter、minecraft_launcher_lib>=8.0、requests 全部满足。"""
    if not info or not info.get("ok") or not info.get("tkinter"):
        return False
    version = info.get("version") or []
    if tuple(version[:2]) < (3, 10):
        return False
    if not info.get("mll_import") or not info.get("requests_import"):
        return False
    return version_tuple(info.get("mll")) >= (8, 0)


def is_base_usable(info):
    """Python>=3.10 且 tkinter 可用即可建 venv；缺少库时由 venv 离线补装。"""
    if not info or not info.get("ok") or not info.get("tkinter"):
        return False
    version = info.get("version") or []
    return tuple(version[:2]) >= (3, 10)


def _resolve_py_launcher():
    exe = shutil.which("py") or shutil.which("py.exe")
    if not exe:
        return None
    try:
        cp = run_hidden([exe, "-3", "-c", "import sys; print(sys.executable)"], timeout=20)
    except Exception:
        return None
    if cp.returncode != 0:
        return None
    lines = [line.strip() for line in (cp.stdout or "").splitlines() if line.strip()]
    return lines[-1] if lines else None


def _registry_pythons():
    found = []
    try:
        import winreg
    except Exception:
        return found
    locations = [
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Python\PythonCore"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Python\PythonCore"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Python\PythonCore"),
    ]
    for hive, subkey in locations:
        try:
            key = winreg.OpenKey(hive, subkey)
        except OSError:
            continue
        try:
            count = winreg.QueryInfoKey(key)[0]
            for i in range(count):
                try:
                    child = winreg.EnumKey(key, i)
                    install_key = winreg.OpenKey(key, child + r"\InstallPath")
                except OSError:
                    continue
                try:
                    for value_name in ("ExecutablePath", None):
                        try:
                            value, _ = winreg.QueryValueEx(install_key, value_name)
                        except OSError:
                            continue
                        if not isinstance(value, str) or not value.strip():
                            continue
                        if value.lower().endswith("python.exe"):
                            found.append(value)
                        else:
                            candidate = os.path.join(value, "python.exe")
                            if os.path.isfile(candidate):
                                found.append(candidate)
                finally:
                    try:
                        winreg.CloseKey(install_key)
                    except OSError:
                        pass
        finally:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass
    return found


def list_python_candidates(install_dir, include_system=True):
    install_dir = Path(install_dir)
    candidates = []
    seen = set()

    def add(path):
        if not path:
            return
        try:
            path = os.path.abspath(os.path.expandvars(os.path.expanduser(str(path))))
        except Exception:
            return
        if not os.path.isfile(path):
            return
        key = os.path.normcase(path)
        if key in seen:
            return
        seen.add(key)
        candidates.append(path)

    # 安装器自己管理的环境优先
    add(install_dir / "venv" / "Scripts" / "python.exe")
    add(install_dir / "runtime" / "Python313" / "python.exe")
    if include_system:
        add(shutil.which("python"))
        add(shutil.which("python3"))
        add(_resolve_py_launcher())
        for path in _registry_pythons():
            add(path)
        import glob
        patterns = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Python3*", "python.exe"),
            os.path.join(os.environ.get("ProgramFiles", ""), "Python3*", "python.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Python3*", "python.exe"),
            r"C:\Python3*\python.exe",
        ]
        for pattern in patterns:
            for path in sorted(glob.glob(pattern), reverse=True):
                add(path)
    return candidates


def find_suitable_python(install_dir, log, include_system=True):
    candidates = list_python_candidates(install_dir, include_system=include_system)
    log(f"正在检测 Python 环境（共 {len(candidates)} 个候选路径）...")
    if not candidates:
        log("PATH、py 启动器、注册表和常见目录里都没有找到 Python。")
        return None
    ready = []
    for exe in candidates:
        info = probe_python(exe)
        if not info or not info.get("ok"):
            log(f"[检测] {exe} -> 无法运行: {str(info.get('error') if info else '')[:120]}")
            continue
        ver = ".".join(str(x) for x in info.get("version") or [])
        log(
            f"[检测] {exe} -> Python {ver} | tkinter "
            f"{'可用' if info.get('tkinter') else '不可用'} | minecraft_launcher_lib "
            f"{info.get('mll') or '未安装'} | requests {info.get('requests') or '未安装'}"
        )
        if is_env_ready(info):
            ready.append(info)
    if ready:
        ready.sort(key=lambda i: tuple(i.get("version") or [0, 0, 0]), reverse=True)
        return ready[0]
    return None


def find_python_for_setup(install_dir, log, include_system=True):
    """返回 (complete_info, base_info)。

    complete_info：已满足全部依赖，可直接复用；
    base_info：只有带 tkinter 的 Python，需要建 venv 装依赖。
    """
    candidates = list_python_candidates(install_dir, include_system=include_system)
    log(f"正在检测 Python 环境（共 {len(candidates)} 个候选路径）...")
    if not candidates:
        log("PATH、py 启动器、注册表和常见目录里都没有找到 Python。")
        return None, None
    ready = []
    bases = []
    for exe in candidates:
        info = probe_python(exe)
        if not info or not info.get("ok"):
            log(f"[检测] {exe} -> 无法运行: {str(info.get('error') if info else '')[:120]}")
            continue
        ver = ".".join(str(x) for x in info.get("version") or [])
        log(
            f"[检测] {exe} -> Python {ver} | tkinter "
            f"{'可用' if info.get('tkinter') else '不可用'} | minecraft_launcher_lib "
            f"{info.get('mll') or '未安装'} | requests {info.get('requests') or '未安装'}"
        )
        if is_env_ready(info):
            ready.append(info)
        if is_base_usable(info):
            bases.append(info)
    key = lambda i: tuple(i.get("version") or [0, 0, 0])
    if ready:
        ready.sort(key=key, reverse=True)
        return ready[0], None
    if bases:
        bases.sort(key=key, reverse=True)
        return None, bases[0]
    return None, None


def download_python_installer(dest_path, log):
    """没有内置安装器时按需下载官方 Python 3.13.7 安装器，并校验 SHA-256。"""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    errors = []
    for label, url in PYTHON_INSTALLER_URLS:
        try:
            try:
                part.unlink()
            except OSError:
                pass
            log(f"正在从{label}下载 Python 3.13.7 安装器（约 27.5 MB，仅首次需要）...")
            req = urllib.request.Request(url, headers={"User-Agent": "MyOfflineLauncherSetup/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp, open(part, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                last_log = time.time()
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last_log >= 2.0:
                        last_log = now
                        if total:
                            log(f"Python 安装器下载进度: {done * 100 // total}%")
                        else:
                            log(f"Python 安装器已下载 {done / 1048576:.1f} MB")
            if total and done != total:
                raise InstallError(f"下载不完整（{done}/{total} 字节）")
            actual = sha256_file(part)
            if actual.lower() != PYTHON_INSTALLER_SHA256.lower():
                raise InstallError("下载的 Python 安装器 SHA-256 校验失败")
            os.replace(part, dest)
            log("Python 安装器下载完成并通过 SHA-256 校验。")
            return dest
        except Exception as e:
            errors.append(f"{label}: {e}")
            log(f"从{label}下载失败: {e}")
            try:
                part.unlink()
            except OSError:
                pass
    raise InstallError("无法下载 Python 3.13.7 安装器（请检查网络后重试）:\n" + "\n".join(errors))


def install_python_runtime(install_dir, log):
    """安装 Python 3.13.7（优先使用内置安装器；没有时按需下载并校验官方安装器）。"""
    runtime_dir = Path(install_dir) / "runtime" / "Python313"
    runtime_exe = runtime_dir / "python.exe"
    info = probe_python(runtime_exe) if runtime_exe.is_file() else None
    if (info and info.get("ok") and info.get("tkinter")
            and tuple((info.get("version") or [])[:2]) >= (3, 13)):
        log(f"检测到已安装的 Python 3.13 运行时: {runtime_exe}")
        return info

    installer = bundle_assets() / PYTHON_INSTALLER_NAME
    if installer.is_file():
        log("使用安装包内置的 Python 3.13.7 安装器。")
    else:
        installer = Path(install_dir) / "runtime" / PYTHON_INSTALLER_NAME
        if installer.is_file() and sha256_file(installer).lower() == PYTHON_INSTALLER_SHA256.lower():
            log("检测到之前下载过的 Python 安装器，SHA-256 校验通过，直接复用。")
        else:
            log("安装包未内置 Python 安装器，将在确实缺少可用 Python 时按需下载官方安装器。")
            installer = download_python_installer(installer, log)
    log("校验 Python 3.13.7 安装器（SHA-256）...")
    actual = sha256_file(installer)
    if actual.lower() != PYTHON_INSTALLER_SHA256.lower():
        raise InstallError("Python 安装器校验失败，安装包可能已损坏。")
    log("Python 3.13.7 安装器校验通过。")
    log("正在安装 Python 3.13.7（安静模式，仅当前用户，不修改 PATH）...")
    cmd = [
        installer, "/quiet", "InstallAllUsers=0", f"TargetDir={runtime_dir}",
        "PrependPath=0", "Include_pip=1", "Include_tcltk=1", "Include_test=0",
        "Include_launcher=0", "Shortcuts=0", "AssociateFiles=0", "CompileAll=0",
    ]
    try:
        cp = subprocess.run(cmd, timeout=900, creationflags=CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise InstallError("安装 Python 3.13.7 超时（超过 15 分钟）。")
    except OSError as e:
        raise InstallError(f"无法启动 Python 安装器: {e}")
    if cp.returncode not in (0, 3010):
        raise InstallError(f"Python 安装器返回错误码 {cp.returncode}，请查看安装日志或重试。")
    for _ in range(30):
        if runtime_exe.is_file():
            break
        time.sleep(1)
    info = probe_python(runtime_exe)
    if not info or not info.get("ok") or not info.get("tkinter"):
        # 如果系统已装同版本，官方安装器可能改为维护已有安装（忽略 TargetDir）
        for candidate in list_python_candidates(install_dir, include_system=True):
            ci = probe_python(candidate)
            if (ci and ci.get("ok") and ci.get("tkinter")
                    and tuple((ci.get("version") or [])[:2]) >= (3, 13)):
                log("Python 安装器已完成，但未在目标目录发现 Python；"
                    f"改用现有 {ci['exe']} 作为基础环境。")
                return ci
        raise InstallError(f"Python 安装后检测失败: {runtime_exe}（{info.get('error') if info else '文件不存在'}）")
    ver = ".".join(str(x) for x in info.get("version") or [])
    log(f"Python {ver} 安装完成: {runtime_exe}")
    return info


def ensure_venv_and_wheels(install_dir, base_info, log):
    """用 base_info 创建独立 venv，并从安装包自带的 wheel 离线安装依赖。"""
    install_dir = Path(install_dir)
    venv_dir = install_dir / "venv"
    venv_exe = venv_dir / "Scripts" / "python.exe"
    if venv_exe.is_file():
        info = probe_python(venv_exe)
        if is_env_ready(info):
            log("检测到已就绪的虚拟环境，跳过创建与依赖安装。")
            return info

    wheels_dir = bundle_assets() / "wheels"
    if not wheels_dir.is_dir():
        raise InstallError(f"安装包内缺少 wheels 目录: {wheels_dir}")
    log("正在创建独立虚拟环境...")
    try:
        cp = run_hidden([base_info["exe"], "-m", "venv", "--clear", str(venv_dir)], timeout=300)
    except subprocess.TimeoutExpired:
        raise InstallError("创建虚拟环境超时。")
    if cp.returncode != 0 or not venv_exe.is_file():
        raise InstallError(f"创建虚拟环境失败（退出码 {cp.returncode}）:\n{_tail(cp.stdout)}")

    check = run_hidden([venv_exe, "-m", "pip", "--version"], timeout=60)
    if check.returncode != 0:
        log("虚拟环境缺少 pip，正在执行 ensurepip...")
        cp = run_hidden([venv_exe, "-m", "ensurepip", "--upgrade"], timeout=180)
        if cp.returncode != 0:
            raise InstallError(f"ensurepip 失败（退出码 {cp.returncode}）:\n{_tail(cp.stdout)}")

    log("正在离线安装依赖：minecraft-launcher-lib 8.0、requests ...")
    cmd = [
        venv_exe, "-m", "pip", "install", "--disable-pip-version-check",
        "--no-index", "--find-links", str(wheels_dir), "--no-warn-script-location",
        f"minecraft-launcher-lib=={MLL_REQUIRED}", "requests",
    ]
    try:
        cp = run_hidden(cmd, timeout=300)
    except subprocess.TimeoutExpired:
        raise InstallError("安装依赖超时。")
    if cp.returncode != 0:
        raise InstallError(f"安装依赖失败（pip 退出码 {cp.returncode}）:\n{_tail(cp.stdout)}")
    info = probe_python(venv_exe)
    if not is_env_ready(info):
        raise InstallError("依赖安装后环境检测仍未通过（tkinter / minecraft_launcher_lib / requests）。")
    log(
        f"依赖安装完成：minecraft_launcher_lib {info.get('mll')}，requests "
        f"{info.get('requests')}，tkinter 可用。"
    )
    return info


SHORTCUT_PS1 = r"""
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$target = $env:MCL_TARGET
$launchArguments = $env:MCL_ARGS
$workdir = $env:MCL_WORKDIR
$shortcutName = $env:MCL_NAME
$desktop = $env:MCL_DESKTOP_DIR
if ([string]::IsNullOrWhiteSpace($desktop)) { $desktop = [Environment]::GetFolderPath('Desktop') }
$programs = $env:MCL_PROGRAMS_DIR
if ([string]::IsNullOrWhiteSpace($programs)) { $programs = [Environment]::GetFolderPath('Programs') }
foreach ($dir in @($desktop, $programs)) {
    if ([string]::IsNullOrWhiteSpace($dir)) { continue }
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    $path = Join-Path $dir ($shortcutName + '.lnk')
    $shortcut = $shell.CreateShortcut($path)
    $shortcut.TargetPath = $target
    $shortcut.Arguments = $launchArguments
    $shortcut.WorkingDirectory = $workdir
    $shortcut.IconLocation = $target + ',0'
    $shortcut.Description = $env:MCL_DESC
    $shortcut.Save()
    Write-Output $path
}
"""


def create_shortcuts(install_dir, launcher_python, app_path, log,
                     desktop_dir=None, programs_dir=None):
    """用 PowerShell 的 WScript.Shell 创建桌面和开始菜单快捷方式。"""
    if os.name != "nt":
        log("非 Windows 系统，跳过创建快捷方式。")
        return []
    ps = shutil.which("powershell") or shutil.which("powershell.exe")
    if not ps:
        log("未找到 PowerShell，跳过快捷方式创建（仍可用安装目录中的 cmd 启动）。")
        return []
    script_path = Path(tempfile.gettempdir()) / f"mcl_shortcut_{os.getpid()}.ps1"
    try:
        script_path.write_text(SHORTCUT_PS1, encoding="ascii")
        env = {
            "MCL_TARGET": str(launcher_python),
            "MCL_ARGS": f'"{app_path}"',
            "MCL_WORKDIR": str(install_dir),
            "MCL_NAME": SHORTCUT_NAME,
            "MCL_DESC": APP_NAME,
        }
        if desktop_dir:
            env["MCL_DESKTOP_DIR"] = str(desktop_dir)
        if programs_dir:
            env["MCL_PROGRAMS_DIR"] = str(programs_dir)
        cp = run_hidden(
            [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(script_path)],
            timeout=45, extra_env=env,
        )
        if cp.returncode != 0:
            log(f"创建快捷方式失败（退出码 {cp.returncode}）: {_tail(cp.stdout, 400)}")
            return []
        created = [line.strip() for line in (cp.stdout or "").splitlines() if line.strip().endswith(".lnk")]
        for path in created:
            log(f"已创建快捷方式: {path}")
        return created
    except Exception as e:
        log(f"创建快捷方式时出错: {e}")
        return []
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except OSError:
            pass


def install_application(install_dir, runtime_info, log):
    assets = bundle_assets()
    src_app = assets / "gui_launcher.py"
    src_wiki = assets / "WikiEntries.txt"
    for p in (src_app, src_wiki):
        if not p.is_file():
            raise InstallError(f"安装包缺少文件: {p}")
    app_dir = Path(install_dir) / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    dst_app = app_dir / "gui_launcher.py"
    dst_wiki = app_dir / "WikiEntries.txt"
    shutil.copy2(src_app, dst_app)
    shutil.copy2(src_wiki, dst_wiki)
    python_exe = Path(runtime_info["exe"])
    pythonw = python_exe.with_name("pythonw.exe")
    launcher_python = str(pythonw if pythonw.is_file() else python_exe)
    log(f"启动器文件已安装到: {dst_app}")
    log(f"启动器将使用 Python: {launcher_python}")

    cmd_path = Path(install_dir) / "启动Minecraft启动器.cmd"
    try:
        cmd_text = (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            f'start "" "{launcher_python}" "{dst_app}"\r\n'
        )
        cmd_path.write_text(cmd_text, encoding="utf-8-sig")
        log(f"已创建命令行启动脚本: {cmd_path}")
    except OSError as e:
        log(f"创建 cmd 启动脚本失败: {e}")
        cmd_path = None

    info = {
        "setup_version": SETUP_VERSION,
        "installed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "app_path": str(dst_app),
        "python_exe": str(python_exe),
        "launcher_python": launcher_python,
        "minecraft_launcher_lib": runtime_info.get("mll"),
        "requests": runtime_info.get("requests"),
    }
    try:
        (app_dir / "install_info.json").write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return {
        "app_path": str(dst_app),
        "launcher_python": launcher_python,
        "cmd_path": str(cmd_path) if cmd_path else None,
        "info": info,
    }


def install_all(install_dir, log=print, shortcuts=True, force_managed=False):
    """完整安装流程，返回结果字典；失败抛 InstallError。"""
    install_dir = Path(install_dir).expanduser()
    try:
        install_dir = install_dir.resolve()
    except OSError:
        pass
    try:
        install_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise InstallError(f"无法创建安装目录 {install_dir}: {e}")
    log("=" * 58)
    log(f"{APP_NAME} 安装程序 v{SETUP_VERSION}")
    log(f"安装目录: {install_dir}")
    log("第一步：检测 Python 环境与依赖 ...")

    runtime_info = None
    mode = ""
    base_info = None
    if not force_managed:
        runtime_info, base_info = find_python_for_setup(install_dir, log, include_system=True)
    else:
        log("（测试模式：忽略系统 Python，强制使用按需下载的 Python + venv）")
    if runtime_info:
        mode = "复用已有 Python 环境（无需安装依赖）"
        log("检测通过：已找到满足条件的 Python 与依赖，直接复用。")
    else:
        if base_info:
            base_ver = ".".join(str(x) for x in base_info.get("version") or [])
            log(f"检测到 Python {base_ver}（tkinter 可用），但缺少完整的启动依赖"
                "（minecraft_launcher_lib>=8.0 / requests）。")
            log("将在独立 venv 中离线安装依赖，不修改该 Python 的环境。")
        else:
            log("没有找到带 tkinter 的 Python 3.10+。")
            log("开始安装运行环境：安装 Python 3.13.7 并离线安装依赖 wheels ...")
            base_info = install_python_runtime(install_dir, log)
        runtime_info = ensure_venv_and_wheels(install_dir, base_info, log)
        if runtime_info:
            if base_info and str(Path(base_info.get("exe", "")).resolve()).lower().startswith(
                    str((install_dir / "runtime").resolve()).lower()):
                mode = "自动安装的 Python 3.13.7 + 独立 venv（离线安装依赖）"
            else:
                base_ver = ".".join(str(x) for x in base_info.get("version") or [])
                mode = f"已有 Python {base_ver} + 独立 venv（离线安装依赖）"

    if not is_env_ready(runtime_info):
        raise InstallError("运行环境最终检测未通过，无法继续安装启动器。")

    log("第二步：环境已就绪，开始安装启动器本体 ...")
    app_result = install_application(install_dir, runtime_info, log)
    log("第三步：创建启动入口与快捷方式 ...")
    created_shortcuts = []
    if shortcuts:
        created_shortcuts = create_shortcuts(
            install_dir, app_result["launcher_python"], app_result["app_path"], log)
    else:
        log("已按参数跳过快捷方式。")

    result = {
        "install_dir": str(install_dir),
        "app_path": app_result["app_path"],
        "launcher_python": app_result["launcher_python"],
        "cmd_path": app_result.get("cmd_path"),
        "shortcuts": created_shortcuts,
        "mode": mode,
        "python_version": ".".join(str(x) for x in runtime_info.get("version") or []),
        "minecraft_launcher_lib": runtime_info.get("mll"),
        "requests": runtime_info.get("requests"),
    }
    try:
        summary_path = Path(install_dir) / "install_result.json"
        summary_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    log(f"环境来源: {mode}")
    log(f"安装完成！启动器位置: {app_result['app_path']}")
    return result


def _open_log(install_dir):
    """静默模式：创建安装目录并把日志写到 install.log。"""
    install_dir = Path(install_dir).expanduser()
    try:
        install_dir.mkdir(parents=True, exist_ok=True)
        log_path = install_dir / "install.log"
        f = open(log_path, "w", encoding="utf-8")
    except OSError:
        f = open(Path(tempfile.gettempdir()) / "MinecraftLauncherSetup.log", "w", encoding="utf-8")

    def log(msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        try:
            f.write(line + "\n")
            f.flush()
        except Exception:
            pass
        try:
            print(msg, flush=True)
        except Exception:
            pass

    return f, log


def run_silent(args):
    install_dir = Path(args.install_dir).expanduser() if args.install_dir else default_install_dir()
    f, log = _open_log(install_dir)
    try:
        result = install_all(
            install_dir, log=log, shortcuts=not args.no_shortcuts,
            force_managed=args.force_managed,
        )
        log("静默安装成功。")
        return 0
    except Exception as e:
        log(f"安装失败: {e}")
        try:
            f.write(traceback.format_exc() + "\n")
            f.flush()
        except Exception:
            pass
        return 1
    finally:
        try:
            f.close()
        except Exception:
            pass


class InstallerApp:
    def __init__(self, root, args):
        import tkinter as tk
        from tkinter import ttk, scrolledtext
        self.tk = tk
        self.ttk = ttk
        self.args = args
        self.root = root
        self.installing = False
        self.result = None
        self.ui_queue = queue.Queue()
        self.log_file = None

        root.title(f"{APP_NAME} 安装程序 v{SETUP_VERSION}")
        root.geometry("760x560")
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        intro = (
            "安装流程：先检测 Python 3.10+、tkinter 和 minecraft_launcher_lib / requests；\n"
            "缺失时自动安装 Python 3.13.7（缺少 Python 时按需下载官方安装器并校验 SHA-256），\n"
            "并在独立 venv 中离线安装依赖 wheel；\n"
            "环境就绪后再安装启动器本体与快捷方式。"
        )
        tk.Label(root, text=intro, justify="left", anchor="w").pack(fill=tk.X, padx=14, pady=(12, 6))

        dir_frame = tk.Frame(root)
        dir_frame.pack(fill=tk.X, padx=14, pady=4)
        tk.Label(dir_frame, text="安装目录").pack(side=tk.LEFT)
        self.dir_var = tk.StringVar(value=str(default_install_dir()))
        self.dir_entry = tk.Entry(dir_frame, textvariable=self.dir_var)
        self.dir_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        self.browse_btn = tk.Button(dir_frame, text="浏览...", command=self.browse)
        self.browse_btn.pack(side=tk.LEFT)

        opt_frame = tk.Frame(root)
        opt_frame.pack(fill=tk.X, padx=14, pady=2)
        self.shortcut_var = tk.BooleanVar(value=not args.no_shortcuts)
        self.shortcut_check = tk.Checkbutton(
            opt_frame, text="创建桌面和开始菜单快捷方式", variable=self.shortcut_var)
        self.shortcut_check.pack(side=tk.LEFT)

        self.install_btn = tk.Button(root, text="开始安装", width=16, command=self.start_install)
        self.install_btn.pack(pady=8)

        self.progress = ttk.Progressbar(root, mode="indeterminate")
        self.progress.pack(fill=tk.X, padx=14, pady=4)
        self.status_var = tk.StringVar(value="等待开始")
        tk.Label(root, textvariable=self.status_var, anchor="w").pack(fill=tk.X, padx=14)

        self.log_box = scrolledtext.ScrolledText(root, height=16)
        self.log_box.pack(fill=tk.BOTH, expand=True, padx=14, pady=8)

        btn_frame = tk.Frame(root)
        btn_frame.pack(pady=(0, 10))
        self.launch_btn = tk.Button(btn_frame, text="启动启动器", width=14,
                                    command=self.launch_installed, state=tk.DISABLED)
        self.launch_btn.pack(side=tk.LEFT, padx=5)
        self.close_btn = tk.Button(btn_frame, text="关闭", width=10, command=self.on_close)
        self.close_btn.pack(side=tk.LEFT, padx=5)

        self.root.after(50, self.drain_queue)

    def append_log(self, msg):
        self.log_box.insert(self.tk.END, msg + "\n")
        self.log_box.see(self.tk.END)

    def browse(self):
        directory = self.tk.filedialog.askdirectory(initialdir=self.dir_var.get() or str(Path.home()))
        if directory:
            self.dir_var.set(directory)

    def start_install(self):
        if self.installing:
            return
        install_dir = self.dir_var.get().strip().strip('"')
        if not install_dir:
            self.tk.messagebox.showwarning("提示", "请填写安装目录")
            return
        try:
            install_dir_path = Path(install_dir).expanduser()
            install_dir_path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.tk.messagebox.showerror("错误", f"无法创建安装目录:\n{e}")
            return
        self.dir_var.set(str(install_dir_path))
        self.installing = True
        self.result = None
        self.install_btn.config(state=self.tk.DISABLED)
        self.browse_btn.config(state=self.tk.DISABLED)
        self.dir_entry.config(state=self.tk.DISABLED)
        self.shortcut_check.config(state=self.tk.DISABLED)
        self.launch_btn.config(state=self.tk.DISABLED)
        self.progress.start(12)
        self.status_var.set("正在安装，请稍候...")
        self.log_box.delete("1.0", self.tk.END)

        try:
            self.log_file = open(install_dir_path / "install.log", "w", encoding="utf-8")
        except OSError:
            self.log_file = None
        shortcuts = bool(self.shortcut_var.get())
        force_managed = bool(getattr(self.args, "force_managed", False))

        def worker():
            def log(msg):
                line = f"[{time.strftime('%H:%M:%S')}] {msg}"
                if self.log_file is not None:
                    try:
                        self.log_file.write(line + "\n")
                        self.log_file.flush()
                    except Exception:
                        pass
                self.ui_queue.put(("log", msg))

            try:
                result = install_all(install_dir_path, log=log, shortcuts=shortcuts,
                                     force_managed=force_managed)
                self.ui_queue.put(("done", result))
            except Exception as e:
                try:
                    if self.log_file is not None:
                        self.log_file.write(traceback.format_exc() + "\n")
                        self.log_file.flush()
                except Exception:
                    pass
                self.ui_queue.put(("error", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def finish_controls(self):
        self.installing = False
        self.progress.stop()
        self.install_btn.config(state=self.tk.NORMAL)
        self.browse_btn.config(state=self.tk.NORMAL)
        self.dir_entry.config(state=self.tk.NORMAL)
        self.shortcut_check.config(state=self.tk.NORMAL)
        try:
            if self.log_file is not None:
                self.log_file.close()
        except Exception:
            pass
        self.log_file = None

    def drain_queue(self):
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self.append_log(payload)
                elif kind == "done":
                    self.result = payload
                    self.finish_controls()
                    self.status_var.set("安装完成，可以启动启动器了。")
                    self.launch_btn.config(state=self.tk.NORMAL)
                    self.tk.messagebox.showinfo(
                        "安装完成",
                        f"启动器安装完成！\n\n安装目录：{payload['install_dir']}\n环境：{payload['mode']}",
                    )
                elif kind == "error":
                    self.finish_controls()
                    self.status_var.set("安装失败，请查看日志。")
                    self.append_log("安装失败: " + payload)
                    self.tk.messagebox.showerror("安装失败", payload)
        except queue.Empty:
            pass
        try:
            self.root.after(50, self.drain_queue)
        except Exception:
            pass

    def launch_installed(self):
        if not self.result:
            return
        try:
            subprocess.Popen(
                [self.result["launcher_python"], self.result["app_path"]],
                cwd=self.result["install_dir"], creationflags=CREATE_NO_WINDOW,
            )
        except Exception as e:
            self.tk.messagebox.showerror("启动失败", str(e))

    def on_close(self):
        if self.installing:
            if not self.tk.messagebox.askyesno("确认退出", "安装正在进行，确定要退出吗？"):
                return
        try:
            if self.log_file is not None:
                self.log_file.close()
        except Exception:
            pass
        self.root.destroy()


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--silent", action="store_true", help="不显示界面，直接安装")
    parser.add_argument("--install-dir", default=None, help="安装目录")
    parser.add_argument("--no-shortcuts", action="store_true", help="不创建快捷方式")
    parser.add_argument("--force-managed", action="store_true",
                        help="测试用：忽略系统 Python，强制安装 Python + venv")
    args = parser.parse_args(argv)
    if args.silent:
        return run_silent(args)
    import tkinter as tk
    from tkinter import filedialog, messagebox
    tk.filedialog = filedialog
    tk.messagebox = messagebox
    root = tk.Tk()
    app = InstallerApp(root, args)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
