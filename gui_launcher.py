import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, simpledialog
import minecraft_launcher_lib
import subprocess
import uuid
import threading
import os
import json
import queue
import time
from collections import deque
import requests

# ====== 通用配置 ======
def _resolve_mc_dir():
    """解析游戏目录：环境变量 MCL_MC_DIR/MC_DIR > 同目录 launcher_settings.json > 默认 .minecraft。"""
    env_dir = os.environ.get("MCL_MC_DIR") or os.environ.get("MC_DIR")
    if env_dir:
        return os.path.expandvars(os.path.expanduser(env_dir.strip()))
    settings_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "launcher_settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and str(data.get("mc_dir", "")).strip():
            return os.path.expandvars(os.path.expanduser(str(data["mc_dir"]).strip()))
    except Exception:
        pass
    appdata = os.environ.get("APPDATA")
    if appdata:
        return os.path.join(appdata, ".minecraft")
    return os.path.join(os.path.expanduser("~"), ".minecraft")


MC_DIR = _resolve_mc_dir()
CONFIG_PATH = os.path.join(MC_DIR, "launcher_config.json")
MODRINTH_API = "https://api.modrinth.com/v2"
CURSEFORGE_API = "https://api.curseforge.com/v1"
CURSEFORGE_GAME_ID = 432  # Minecraft
CURSEFORGE_CLASS_IDS = {"mod": 6, "resourcepack": 12, "shader": 6552, "datapack": 6945}
CURSEFORGE_LOADER_TYPES = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
HEADERS = {"User-Agent": "MyOfflineLauncher/1.0"}
WIKI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "WikiEntries.txt")
# 性能模式使用的 G1GC 调优参数（Java 8+ 通用的 Aikar 风格客户端参数）
PERF_JVM_ARGS = [
    "-XX:+UseG1GC",
    "-XX:+ParallelRefProcEnabled",
    "-XX:MaxGCPauseMillis=200",
    "-XX:+UnlockExperimentalVMOptions",
    "-XX:+DisableExplicitGC",
    "-XX:+AlwaysPreTouch",
    "-XX:G1NewSizePercent=30",
    "-XX:G1MaxNewSizePercent=40",
    "-XX:G1HeapRegionSize=8M",
    "-XX:G1ReservePercent=20",
    "-XX:G1HeapWastePercent=5",
    "-XX:G1MixedGCCountTarget=4",
    "-XX:InitiatingHeapOccupancyPercent=15",
    "-XX:G1MixedGCLiveThresholdPercent=90",
    "-XX:G1RSetUpdatingPauseTimePercent=5",
    "-XX:SurvivorRatio=32",
    "-XX:+PerfDisableSharedMem",
    "-XX:MaxTenuringThreshold=1",
]
MEMORY_CHOICES = ["2", "3", "4", "6", "8", "12", "16"]
MAX_CRASH_TEXT = 200000
# =====================

current_proc = None
cancel_flag = False
pcl_process = None
crash_window = None
search_results = []
search_ctx = None
wiki_entries = []
zh_by_slug = {}

ui_queue = queue.Queue()


def ui_call(func, *args, **kwargs):
    """在工作线程中调用时，把界面操作排到主线程执行；Tk 只能在主线程里操作。"""
    if threading.current_thread() is threading.main_thread():
        func(*args, **kwargs)
    else:
        ui_queue.put((func, args, kwargs))


def drain_ui_queue():
    """主线程定时执行队列里的界面更新。"""
    while True:
        try:
            func, args, kwargs = ui_queue.get_nowait()
        except queue.Empty:
            break
        try:
            func(*args, **kwargs)
        except tk.TclError:
            pass
        except Exception as e:
            print(f"界面更新失败: {e}")
    try:
        root.after(30, drain_ui_queue)
    except (tk.TclError, NameError):
        pass


def _apply_progress(widget, option, value):
    """在主线程里设置进度条的值/最大值，忽略异常数据。"""
    try:
        if option == "maximum":
            value = max(1, int(value))
        widget[option] = value
    except (tk.TclError, TypeError, ValueError):
        pass


def log(msg):
    if threading.current_thread() is not threading.main_thread():
        ui_queue.put((_append_log, (str(msg),), {}))
        return
    _append_log(msg)


def _append_log(msg):
    log_box.insert(tk.END, msg + "\n")
    log_box.see(tk.END)

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_config():
    data = load_config()
    data.update({
        "username": name_entry.get().strip(),
        "version": version_var.get(),
        "java_path": java_entry.get().strip(),
        "memory_gb": memory_var.get(),
        "perf_opt": bool(perf_opt_var.get()),
    })
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def on_close():
    save_config()
    root.destroy()

def refresh_versions():
    versions_dir = os.path.join(MC_DIR, "versions")
    if not os.path.isdir(versions_dir):
        return []
    return sorted([
        d for d in os.listdir(versions_dir)
        if os.path.isdir(os.path.join(versions_dir, d))
    ])


def refresh_version_combo(announce=False):
    """主线程调用：重新扫描 versions 并更新启动页下拉框，尽量保留当前选择。"""
    new_versions = refresh_versions()
    old_versions = list(version_combo["values"])
    changed = new_versions != old_versions
    if changed:
        version_combo["values"] = new_versions
        if version_var.get() not in new_versions:
            version_var.set(new_versions[0] if new_versions else "")
        if not announce:
            added = [v for v in new_versions if v not in old_versions]
            if added:
                log(f"检测到新版本: {', '.join(added)}（共 {len(new_versions)} 个版本）")
            else:
                log(f"版本列表已更新，共 {len(new_versions)} 个版本")
    if announce:
        log(f"版本列表已刷新，共 {len(new_versions)} 个版本")
    return new_versions


def periodic_version_refresh():
    """定时兜底刷新，这样即使版本是在别处（如 PCL）装的也能自动出现在下拉框里。"""
    try:
        refresh_version_combo()
    except Exception as e:
        log(f"自动刷新版本列表失败: {e}")
    try:
        root.after(2000, periodic_version_refresh)
    except tk.TclError:
        pass


def on_tab_changed(event=None):
    try:
        current = notebook.select()
    except tk.TclError:
        return
    if current == str(tab_launch):
        refresh_version_combo()
    elif current == str(tab_resource):
        try:
            refresh_saves()
        except Exception as e:
            log(f"刷新存档列表失败: {e}")


def refresh_saves(announce=False):
    """重新扫描 MC_DIR/saves 并更新数据包目标存档下拉框，尽量保留当前选择。"""
    saves_dir = os.path.join(MC_DIR, "saves")
    try:
        saves = sorted(
            d for d in os.listdir(saves_dir)
            if os.path.isdir(os.path.join(saves_dir, d))
        ) if os.path.isdir(saves_dir) else []
    except OSError as e:
        log(f"读取存档列表失败: {e}")
        saves = []
    current = save_var.get()
    save_combo["values"] = saves
    if current not in saves:
        save_var.set(saves[0] if saves else "")
    if announce:
        if saves:
            log(f"已找到 {len(saves)} 个存档")
        else:
            log("未找到存档。请先进入游戏创建一个世界，然后点“刷新存档”。")
    return saves


# ========== 中文译名匹配 ==========
def load_wiki_entries():
    global wiki_entries, zh_by_slug
    if not os.path.exists(WIKI_PATH):
        log("未找到 WikiEntries.txt，中文搜索不可用")
        return
    try:
        with open(WIKI_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        wiki_entries = data.get("entries", [])
        zh_by_slug = {}
        for e in wiki_entries:
            slug = (e.get("slug") or "").lower()
            zh = e.get("zh")
            if slug and zh:
                zh_by_slug[slug] = zh
        log(f"已加载 {len(wiki_entries)} 条中文译名")
    except Exception as e:
        log(f"加载译名文件失败: {e}")

def match_chinese(query):
    q = query.strip().lower()
    if not q:
        return []
    hits = []
    for e in wiki_entries:
        zh = (e.get("zh") or "").lower()
        en = (e.get("en") or "").lower()
        slug = (e.get("slug") or "").lower()
        if q in zh or q in en or q in slug:
            hits.append(e)
    hits.sort(key=lambda e: 0 if q == (e.get("zh") or "").lower() else 1)
    return hits

def score_entry(query, title, slug, en, is_chinese_hit):
    q = query.strip().lower()
    t = (title or "").lower()
    s = (slug or "").lower()
    e = (en or "").lower()
    score = 0
    if t == q:
        score += 100
    elif t.startswith(q):
        score += 60
    elif q in t:
        score += 40
    if s == q or e == q:
        score += 50
    elif q in s or q in e:
        score += 20
    if is_chinese_hit:
        score += 10
    return score

# ========== 启动页逻辑 ==========
def cancel_launch():
    global cancel_flag
    cancel_flag = True
    log("收到取消请求...")
    if current_proc is not None:
        try:
            current_proc.terminate()
        except Exception:
            pass


# ---------- 性能选项 / 崩溃监测辅助 ----------
def _format_duration(seconds):
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, sec = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{sec:02d}"
    return f"{minutes:02d}:{sec:02d}"


def build_jvm_arguments(memory_gb, optimize=True):
    """按启动页选项生成 JVM 参数；优化关闭时保持原来的 -Xmx/-Xms 行为。"""
    try:
        memory_gb = int(str(memory_gb).strip().split()[0])
    except (TypeError, ValueError, IndexError):
        memory_gb = 4
    memory_gb = max(1, memory_gb)
    args = [f"-Xmx{memory_gb}G", "-Xms1G"]
    if optimize:
        args += PERF_JVM_ARGS
    return args


def _set_game_process_priority(pid):
    """把游戏进程提到“高于正常”优先级，降低被后台任务抢占 CPU 的概率。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetPriorityClass.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        PROCESS_SET_INFORMATION = 0x0200
        ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
        handle = kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            return bool(kernel32.SetPriorityClass(handle, ABOVE_NORMAL_PRIORITY_CLASS))
        finally:
            kernel32.CloseHandle(handle)
    except Exception as e:
        log(f"设置游戏进程优先级失败: {e}")
        return False


def _get_process_memory_mb(pid):
    """读取游戏进程当前工作集内存（MB），仅用于运行状态展示。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_VM_READ = 0x0010
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
        if not handle:
            return None
        try:
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return None
            return counters.WorkingSetSize / (1024 * 1024)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _set_game_status(text, color="#555555"):
    try:
        game_status_label.config(text=f"游戏状态：{text}", fg=color)
    except (tk.TclError, NameError):
        pass


def _find_latest_crash_artifact(since):
    """查找自 since 之后新产生的崩溃文件，返回 (路径, 中文类型) 或 (None, None)。"""
    candidates = []
    crash_dir = os.path.join(MC_DIR, "crash-reports")
    try:
        if os.path.isdir(crash_dir):
            for name in os.listdir(crash_dir):
                path = os.path.join(crash_dir, name)
                if os.path.isfile(path):
                    try:
                        mtime = os.path.getmtime(path)
                    except OSError:
                        continue
                    if mtime >= since:
                        candidates.append((mtime, path, "Minecraft/Fabric 崩溃报告"))
    except OSError:
        pass
    for directory in (MC_DIR, os.path.join(MC_DIR, "logs")):
        try:
            if not os.path.isdir(directory):
                continue
            for name in os.listdir(directory):
                low = name.lower()
                if not ((low.startswith("hs_err_pid") or low.startswith("replay_pid"))
                        and low.endswith(".log")):
                    continue
                path = os.path.join(directory, name)
                if not os.path.isfile(path):
                    continue
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                if mtime >= since:
                    candidates.append((mtime, path, "JVM 致命错误日志"))
        except OSError:
            pass
    if not candidates:
        return None, None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1], candidates[0][2]


def _read_crash_text(path, limit=MAX_CRASH_TEXT):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(limit + 1)
        if len(text) > limit:
            text = text[:limit] + "\n...（日志过长，已截断）"
        return text
    except OSError as e:
        return f"（无法读取文件: {e}）"


def _read_log_tail(path, max_lines=200, limit=MAX_CRASH_TEXT):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        text = "".join(lines[-max_lines:])
        return text[-limit:]
    except OSError:
        return ""


def _collect_crash_report(start_time, returncode, output_tail):
    """汇总崩溃报告（优先 crash-reports/hs_err）并保存一份带时间戳的副本。"""
    artifact, kind = _find_latest_crash_artifact(start_time)
    if artifact:
        details = _read_crash_text(artifact)
        source_desc = f"{artifact}（{kind}）"
    else:
        details = "\n".join(output_tail).strip() if output_tail else ""
        if not details:
            details = _read_log_tail(os.path.join(MC_DIR, "logs", "latest.log")).strip()
        source_desc = "未找到新的 crash-reports / hs_err 文件，以下为最近游戏输出"
    if not details:
        details = "（没有可用的崩溃报告或游戏输出）"
    header = "\n".join([
        "Minecraft 崩溃监测报告",
        f"时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"退出代码: {returncode}",
        f"日志来源: {source_desc}",
        "",
        "=" * 60,
        "",
    ])
    full_text = header + details
    saved_path = None
    try:
        out_dir = os.path.join(MC_DIR, "launcher-crash-reports")
        os.makedirs(out_dir, exist_ok=True)
        base = "crash-" + time.strftime("%Y%m%d-%H%M%S") + f"-exit{returncode}"
        saved_path = os.path.join(out_dir, base + ".txt")
        n = 1
        while os.path.exists(saved_path):
            saved_path = os.path.join(out_dir, f"{base}-{n}.txt")
            n += 1
        with open(saved_path, "w", encoding="utf-8") as f:
            f.write(full_text)
    except OSError as e:
        log(f"保存崩溃日志副本失败: {e}")
        saved_path = None
    return {
        "text": full_text[:MAX_CRASH_TEXT],
        "saved_path": saved_path,
        "source_path": artifact,
        "kind": kind or "游戏输出",
        "returncode": returncode,
    }


def show_crash_dialog(crash):
    """在主线程弹出可复制的崩溃日志窗口。"""
    global crash_window
    try:
        if crash_window is not None and crash_window.winfo_exists():
            crash_window.destroy()
    except tk.TclError:
        pass
    top = tk.Toplevel(root)
    crash_window = top
    top.title("游戏崩溃了 — 崩溃日志")
    top.geometry("920x640")
    info = f"游戏退出代码：{crash.get('returncode')}    日志来源：{crash.get('kind')}\n"
    if crash.get("source_path"):
        info += f"原始日志：{crash['source_path']}\n"
    if crash.get("saved_path"):
        info += f"已保存副本：{crash['saved_path']}"
    tk.Label(top, text=info, justify="left", anchor="w", wraplength=880,
             fg="#b00020").pack(fill=tk.X, padx=10, pady=(10, 5))
    text_frame = tk.Frame(top)
    text_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
    crash_text_widget = scrolledtext.ScrolledText(text_frame, wrap="word")
    crash_text_widget.pack(fill=tk.BOTH, expand=True)
    crash_text_widget.insert("1.0", crash.get("text", ""))
    crash_text_widget.see("1.0")
    btn_frame = tk.Frame(top)
    btn_frame.pack(pady=8)

    def copy_log():
        try:
            root.clipboard_clear()
            root.clipboard_append(crash_text_widget.get("1.0", tk.END).rstrip())
            root.update_idletasks()
            copy_btn.config(text="已复制到剪贴板")
        except tk.TclError:
            pass

    def open_log_dir():
        target = crash.get("saved_path") or crash.get("source_path") or MC_DIR
        target_dir = target if os.path.isdir(target) else os.path.dirname(target)
        try:
            os.startfile(target_dir)
        except Exception as e:
            messagebox.showerror("打开失败", str(e), parent=top)

    copy_btn = tk.Button(btn_frame, text="复制日志", command=copy_log)
    copy_btn.pack(side=tk.LEFT, padx=5)
    tk.Button(btn_frame, text="打开日志文件夹", command=open_log_dir).pack(side=tk.LEFT, padx=5)
    tk.Button(btn_frame, text="关闭", command=top.destroy).pack(side=tk.LEFT, padx=5)
    top.lift()


def launch():
    global current_proc, cancel_flag
    version = version_var.get()
    username = name_entry.get().strip()
    java_path = java_entry.get().strip()
    memory_choice = memory_var.get()
    optimize = bool(perf_opt_var.get())
    if not version:
        messagebox.showwarning("提示", "请选择版本")
        return
    if not username:
        messagebox.showwarning("提示", "请输入玩家名")
        return

    cancel_flag = False
    launch_btn.config(state=tk.DISABLED)
    cancel_btn.config(state=tk.NORMAL)
    progress["value"] = 0
    _set_game_status("正在检查游戏文件...")
    log("正在检查游戏文件...")
    log(f"性能选项：最大内存 {memory_choice} GB，性能优化"
        + ("已开启（G1GC 调优 + 进程优先级）" if optimize else "已关闭"))

    def set_status(s): log(f"状态: {s}")
    def set_progress(v): ui_call(_apply_progress, progress, "value", v)
    def set_max(v): ui_call(_apply_progress, progress, "maximum", v)
    def set_abort(): return cancel_flag

    callback = {"setStatus": set_status, "setProgress": set_progress,
                "setMax": set_max, "setAbort": set_abort}

    def worker():
        global current_proc
        output_tail = deque(maxlen=200)
        try:
            minecraft_launcher_lib.install.install_minecraft_version(
                version, MC_DIR, callback=callback
            )
            if cancel_flag:
                log("已取消启动")
                ui_call(_set_game_status, "已取消", "#a05a00")
                return
            offline_uuid = str(uuid.uuid3(uuid.NAMESPACE_DNS, "OfflinePlayer:" + username))
            options = {
                "username": username,
                "uuid": offline_uuid,
                "token": "0",
                "jvmArguments": build_jvm_arguments(memory_choice, optimize),
            }
            if java_path:
                options["executablePath"] = java_path
            cmd = minecraft_launcher_lib.command.get_minecraft_command(version, MC_DIR, options)
            log(f"使用 Java: {cmd[0]}")
            if cancel_flag:
                log("已取消启动")
                ui_call(_set_game_status, "已取消", "#a05a00")
                return
            ui_call(_set_game_status, "正在启动...")
            proc = subprocess.Popen(
                cmd, cwd=MC_DIR, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True
            )
            current_proc = proc
            start_time = time.time()
            if cancel_flag:
                try:
                    proc.terminate()
                except Exception:
                    pass
            log("游戏进程已启动，开始持续监测（每秒检查进程状态与崩溃报告）...")
            if optimize:
                if _set_game_process_priority(proc.pid):
                    log("性能优化：已将游戏进程优先级设为“高于正常”")
                else:
                    log("性能优化：未能提高游戏进程优先级，将保持系统默认")

            def pump_output():
                try:
                    for raw_line in proc.stdout:
                        line_text = raw_line.rstrip("\r\n")
                        output_tail.append(line_text)
                        log(line_text)
                except Exception as read_error:
                    log(f"读取游戏输出失败: {read_error}")

            reader = threading.Thread(target=pump_output, daemon=True)
            reader.start()

            last_update = 0.0
            mentioned_crash_file = None
            while True:
                return_code = proc.poll()
                if return_code is not None:
                    break
                now = time.time()
                if now - last_update >= 1.0:
                    last_update = now
                    elapsed = _format_duration(now - start_time)
                    memory_mb = _get_process_memory_mb(proc.pid)
                    if memory_mb is not None:
                        ui_call(_set_game_status, f"运行中 {elapsed} · 内存 {memory_mb:.0f} MB")
                    else:
                        ui_call(_set_game_status, f"运行中 {elapsed}")
                    artifact, kind = _find_latest_crash_artifact(start_time)
                    if artifact and artifact != mentioned_crash_file:
                        mentioned_crash_file = artifact
                        log(f"检测到新的崩溃日志（{kind}）：{artifact}")
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass

            return_code = proc.returncode
            reader.join(timeout=2)
            elapsed = time.time() - start_time
            log(f"游戏退出，返回码 {return_code}（本次运行 {_format_duration(elapsed)}）")
            if cancel_flag:
                log("已取消（游戏进程被终止）")
                ui_call(_set_game_status, "已取消/已终止", "#a05a00")
                return
            artifact, kind = _find_latest_crash_artifact(start_time)
            if return_code != 0 or artifact:
                crash = _collect_crash_report(start_time, return_code, output_tail)
                if artifact:
                    log(f"检测到游戏崩溃（返回码 {return_code}），崩溃报告：{artifact}（{kind}）")
                else:
                    log(f"检测到游戏异常退出（返回码 {return_code}），"
                        "未找到新的崩溃报告，已收集最近输出")
                if crash.get("saved_path"):
                    log(f"崩溃日志副本已保存到: {crash['saved_path']}")
                ui_call(_set_game_status, "崩溃（详见崩溃日志窗口）", "#b00020")
                ui_call(show_crash_dialog, crash)
            else:
                log("游戏正常退出")
                ui_call(_set_game_status, "已正常退出（返回码 0）", "#2e7d32")
        except Exception as e:
            if cancel_flag:
                log("已取消")
                ui_call(_set_game_status, "已取消", "#a05a00")
            else:
                log(f"错误: {e}")
                ui_call(_set_game_status, "启动出错（详见日志）", "#b00020")
        finally:
            current_proc = None
            ui_call(launch_btn.config, state=tk.NORMAL)
            ui_call(cancel_btn.config, state=tk.DISABLED)

    threading.Thread(target=worker, daemon=True).start()

# ========== 下载页逻辑 ==========
def make_stage_callbacks(bar, status_label, stage_name):
    """为某个下载阶段生成独立的进度回调（会被工作线程里的库调用）。"""
    def set_status(s):
        text = str(s)
        ui_call(status_label.config, text=text[:24] + ("…" if len(text) > 24 else ""))
        log(f"[{stage_name}] 状态: {text}")
    def set_progress(v): ui_call(_apply_progress, bar, "value", v)
    def set_max(v): ui_call(_apply_progress, bar, "maximum", v)
    return {"setStatus": set_status, "setProgress": set_progress, "setMax": set_max}


def download_version():
    vanilla = download_version_entry.get().strip()
    if not vanilla:
        messagebox.showwarning("提示", "请输入要下载的版本号，例如 1.21.1")
        return

    use_fabric = fabric_var.get()
    download_btn.config(state=tk.DISABLED)
    vanilla_stage_bar["maximum"] = 100
    vanilla_stage_bar["value"] = 0
    fabric_stage_bar["maximum"] = 100
    fabric_stage_bar["value"] = 0
    vanilla_stage_label.config(text="准备中...")
    fabric_stage_label.config(text="准备中..." if use_fabric else "未选择 Fabric")
    log(f"开始下载原版 {vanilla}...")

    vanilla_callback = make_stage_callbacks(
        vanilla_stage_bar, vanilla_stage_label, "原版")
    fabric_callback = make_stage_callbacks(
        fabric_stage_bar, fabric_stage_label, "Fabric")

    def worker():
        stage = "vanilla"
        try:
            minecraft_launcher_lib.install.install_minecraft_version(
                vanilla, MC_DIR, callback=vanilla_callback
            )
            ui_call(vanilla_stage_label.config, text="完成")
            log(f"原版 {vanilla} 下载完成")
            if use_fabric:
                stage = "fabric"
                log(f"正在为 {vanilla} 安装 Fabric...")
                if not minecraft_launcher_lib.fabric.is_minecraft_version_supported(vanilla):
                    ui_call(fabric_stage_label.config, text="不支持此版本")
                    log(f"错误: {vanilla} 不被 Fabric 支持")
                else:
                    minecraft_launcher_lib.fabric.install_fabric(
                        vanilla, MC_DIR, callback=fabric_callback
                    )
                    ui_call(fabric_stage_label.config, text="完成")
                    log("Fabric 安装完成")
            ui_call(refresh_version_combo, True)
        except Exception as e:
            failed_label = (vanilla_stage_label if stage == "vanilla"
                            else fabric_stage_label)
            ui_call(failed_label.config, text="失败（详见日志）")
            log(f"下载失败: {e}")
        finally:
            ui_call(download_btn.config, state=tk.NORMAL)

    threading.Thread(target=worker, daemon=True).start()

# ========== 资源页逻辑（Modrinth） ==========
def search_modrinth():
    global search_ctx
    query = search_entry.get().strip()
    version = resource_version_entry.get().strip()
    project_type = resource_type_var.get()
    loader = resource_loader_var.get()
    source = resource_source_var.get()

    if not version:
        messagebox.showwarning("提示", "请填写游戏版本号，例如 1.21.1")
        return

    if source == "CurseForge":
        _search_curseforge(query, version, project_type, loader)
        return

    facets = [[f"versions:{version}"]]
    if project_type == "mod":
        if not loader:
            messagebox.showwarning("提示", "搜索模组时必须选择加载器")
            return
        facets.append([f"categories:{loader.lower()}"])
        facets.append(["project_type:mod"])
    else:
        facets.append([f"project_type:{project_type}"])

    chinese_hits = []
    search_query = query
    if query:
        chinese_hits = match_chinese(query)
        if chinese_hits:
            log(f"中文匹配到 {len(chinese_hits)} 个条目，例如: {chinese_hits[0].get('zh')}")
            search_query = chinese_hits[0].get("en") or query

    ctx = {
        "query": query,
        "facets": facets,
        "chinese_hits": chinese_hits,
        "search_query": search_query,
        "offset": 0,
        "total_hits": 0,
        "loading": True,
    }
    search_ctx = ctx
    search_results.clear()
    result_listbox.delete(0, tk.END)
    update_search_controls()
    _start_modrinth_search_page(ctx, 0)


def _start_modrinth_search_page(ctx, offset):
    """启动后台线程取一页结果；界面更新一律回到主线程做。"""
    def worker():
        try:
            scored, total_hits, received = _fetch_modrinth_search_page(ctx, offset)
        except Exception as e:
            ui_call(_search_page_failed, ctx, offset, e)
            return
        ui_call(_apply_search_page, ctx, offset, scored, total_hits, received)
    threading.Thread(target=worker, daemon=True).start()


def _fetch_modrinth_search_page(ctx, offset):
    """后台线程：请求一页搜索结果并打分，不直接碰任何界面控件。"""
    query = ctx["query"]
    params = {"query": ctx["search_query"], "facets": json.dumps(ctx["facets"]),
              "limit": 20, "offset": offset}
    r = requests.get(f"{MODRINTH_API}/search", params=params,
                     headers=HEADERS, timeout=10)
    r.raise_for_status()
    data = r.json()
    hits = data.get("hits") or []
    total_hits = data.get("total_hits")
    if not isinstance(total_hits, int):
        total_hits = offset + len(hits)

    scored = []
    seen_ids = set()

    # 中文译名命中：只在第一页查详情并置顶（与原逻辑一致）
    if offset == 0:
        for e in ctx["chinese_hits"][:10]:
            slug = e.get("slug")
            if not slug or slug in seen_ids:
                continue
            seen_ids.add(slug)
            try:
                pr = requests.get(f"{MODRINTH_API}/project/{slug}",
                                  headers=HEADERS, timeout=10)
                if pr.status_code == 200:
                    pdata = pr.json()
                    title = e.get("zh") or pdata.get("title", slug)
                    desc = pdata.get("description", "")[:60]
                    sc = score_entry(query, title, slug, e.get("en"), True)
                    scored.append((sc, {
                        "project_id": pdata.get("id"),
                        "title": title,
                        "description": desc,
                        "display": f"{title}  —  {desc}  [中文匹配]",
                        "source": "modrinth",
                    }))
            except Exception:
                pass

    for h in hits:
        if h.get("project_id") in seen_ids:
            continue
        slug = (h.get("slug") or "").lower()
        title = zh_by_slug.get(slug) or h.get("title", "未知")
        desc = h.get("description", "")[:60]
        sc = score_entry(query, title, slug, h.get("title"), False)
        scored.append((sc, {
            "project_id": h.get("project_id"),
            "title": title,
            "description": desc,
            "display": f"{title}  —  {desc}",
            "source": "modrinth",
        }))
    return scored, total_hits, len(hits)


def _apply_search_page(ctx, offset, scored, total_hits, received):
    """主线程：把一页结果合并进列表并按匹配度降序（同分保持原顺序）。"""
    if ctx is not search_ctx:
        return  # 已经有新的搜索，旧请求的结果作废
    ctx["loading"] = False
    before = len(search_results)
    if offset == 0:
        merged = sorted(scored, key=lambda x: -x[0])
    else:
        existing_ids = {item.get("project_id") for item in search_results}
        new_pairs = []
        for sc, item in sorted(scored, key=lambda x: -x[0]):
            pid = item.get("project_id")
            if pid and pid in existing_ids:
                continue
            if pid:
                existing_ids.add(pid)
            new_pairs.append((sc, item))
        merged = [((item.get("score", 0)), item) for item in search_results] + new_pairs
        merged.sort(key=lambda x: -x[0])

    search_results.clear()
    result_listbox.delete(0, tk.END)
    for sc, item in merged:
        item["score"] = sc
        result_listbox.insert(tk.END, item["display"])
        search_results.append(item)
    ctx["total_hits"] = total_hits
    ctx["offset"] = offset + received

    if offset == 0:
        log(f"找到 {len(search_results)} 个结果，已按匹配度排序")
        if ctx["offset"] < total_hits:
            log(f"共 {total_hits} 条结果，可点“加载更多”继续查看")
    else:
        log(f"已加载更多：新增 {len(search_results) - before} 条，"
            f"当前显示 {len(search_results)} / {total_hits} 条")
    update_search_controls()


def _search_page_failed(ctx, offset, error):
    """主线程：搜索请求失败时恢复按钮状态并写日志。"""
    if ctx is not search_ctx:
        return
    ctx["loading"] = False
    log(f"搜索失败: {error}")
    update_search_controls()


def load_more_results():
    """加载当前搜索的下一页（Modrinth 用 offset，CurseForge 用 index）。"""
    ctx = search_ctx
    if ctx is None or ctx.get("loading"):
        return
    if ctx["offset"] >= ctx["total_hits"]:
        update_search_controls()
        return
    ctx["loading"] = True
    update_search_controls()
    log(f"正在加载更多（第 {ctx['offset'] // 20 + 1} 页）...")
    if ctx.get("source") == "curseforge":
        _start_curseforge_search_page(ctx, ctx["offset"])
    else:
        _start_modrinth_search_page(ctx, ctx["offset"])


def update_search_controls():
    """主线程：根据当前搜索状态刷新“加载更多”按钮和结果计数。"""
    ctx = search_ctx
    if ctx is None:
        load_more_btn.config(state=tk.DISABLED)
        search_count_label.config(text="")
        return
    if ctx.get("loading"):
        load_more_btn.config(state=tk.DISABLED)
        if ctx.get("offset", 0) == 0:
            search_count_label.config(text="搜索中...")
        else:
            search_count_label.config(
                text=f"已显示 {len(search_results)} 条，加载中...")
        return
    total = ctx.get("total_hits", 0)
    shown = len(search_results)
    if shown > total:
        # 中文译名置顶的条目可能不在 API 的 total_hits 里
        suffix = "（含中文匹配）" if any(
            item.get("display", "").endswith("[中文匹配]") for item in search_results) else ""
        search_count_label.config(text=f"已显示 {shown} 条{suffix}")
    else:
        search_count_label.config(text=f"已显示 {shown} / {total} 条")
    if search_results and ctx.get("offset", 0) < total:
        load_more_btn.config(state=tk.NORMAL)
    else:
        load_more_btn.config(state=tk.DISABLED)

# ---------- CurseForge 支持（可选，需要免费 API Key） ----------
def get_curseforge_api_key():
    """读取已保存的 API Key；第一次使用时弹窗询问并保存到 launcher_config.json。"""
    cfg = load_config()
    key = str(cfg.get("curseforge_api_key") or os.environ.get("CURSEFORGE_API_KEY", "")).strip()
    if key:
        return key
    key = simpledialog.askstring(
        "CurseForge API Key",
        "CurseForge 搜索需要免费的 API Key（可在 console.curseforge.com 申请）。\n请输入 API Key：",
        parent=root, show="*")
    if not key or not key.strip():
        return ""
    key = key.strip()
    cfg = load_config()
    cfg["curseforge_api_key"] = key
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        log("已保存 CurseForge API Key 到 launcher_config.json")
    except OSError as e:
        log(f"保存 CurseForge API Key 失败: {e}")
    return key


def _curseforge_get_json(path, api_key, params=None, timeout=15):
    """请求 CurseForge API，返回解析后的整个 JSON 对象（含 data / pagination）。"""
    headers = {"x-api-key": api_key, "Accept": "application/json",
               "User-Agent": HEADERS["User-Agent"]}
    r = requests.get(CURSEFORGE_API + path, params=params, headers=headers, timeout=timeout)
    r.raise_for_status()
    payload = r.json()
    if not isinstance(payload, dict):
        raise ValueError("CurseForge 返回格式不正确")
    return payload


def _search_curseforge(query, version, project_type, loader):
    """CurseForge 搜索入口（在主线程调用，可能在弹窗里询问 API Key）。"""
    global search_ctx
    api_key = get_curseforge_api_key()
    if not api_key:
        log("未填写 CurseForge API Key，已取消搜索")
        return
    if project_type not in CURSEFORGE_CLASS_IDS:
        log(f"CurseForge 不支持该资源类型: {project_type}")
        return
    search_filter = query
    if query:
        chinese_hits = match_chinese(query)
        if chinese_hits:
            log(f"中文匹配到 {len(chinese_hits)} 个条目，例如: {chinese_hits[0].get('zh')}")
            search_filter = chinese_hits[0].get("en") or query
    ctx = {
        "source": "curseforge", "api_key": api_key, "query": query,
        "version": version, "project_type": project_type, "loader": loader,
        "search_filter": search_filter, "offset": 0, "total_hits": 0,
        "loading": True,
    }
    search_ctx = ctx
    search_results.clear()
    result_listbox.delete(0, tk.END)
    update_search_controls()
    _start_curseforge_search_page(ctx, 0)


def _start_curseforge_search_page(ctx, index):
    def worker():
        try:
            scored, total_hits, received = _fetch_curseforge_search_page(ctx, index)
        except Exception as e:
            ui_call(_search_page_failed, ctx, index, e)
            return
        ui_call(_apply_search_page, ctx, index, scored, total_hits, received)
    threading.Thread(target=worker, daemon=True).start()


def _fetch_curseforge_search_page(ctx, index):
    """后台线程：调用 /v1/mods/search 并整理成一页打分后的结果。"""
    params = {
        "gameId": CURSEFORGE_GAME_ID,
        "classId": CURSEFORGE_CLASS_IDS[ctx["project_type"]],
        "gameVersion": ctx["version"],
        "index": index,
        "pageSize": 20,
        "sortField": 2,
        "sortOrder": "desc",
    }
    if ctx["query"]:
        params["searchFilter"] = ctx["search_filter"]
    if ctx["project_type"] == "mod":
        params["modLoaderType"] = CURSEFORGE_LOADER_TYPES.get(ctx["loader"].lower(), 0)
    payload = _curseforge_get_json("/mods/search", ctx["api_key"], params)
    mods = payload.get("data") or []
    pagination = payload.get("pagination") or {}
    total_hits = pagination.get("totalCount")
    if not isinstance(total_hits, int):
        total_hits = index + len(mods)
    scored = []
    for m in mods:
        slug = (m.get("slug") or "").lower()
        title = zh_by_slug.get(slug) or m.get("name", "未知")
        desc = (m.get("summary") or "")[:60]
        sc = score_entry(ctx["query"], title, slug, m.get("name"), False)
        scored.append((sc, {
            "project_id": m.get("id"),
            "title": title,
            "description": desc,
            "display": f"{title}  —  {desc}",
            "source": "curseforge",
        }))
    return scored, total_hits, len(mods)


def _curseforge_file_supports_loader(file_info, loader):
    """CurseForge 文件的 gameVersions 里会带加载器名（如 Fabric / Forge）。"""
    key = (loader or "").lower()
    if not key:
        return False
    for g in file_info.get("gameVersions") or []:
        name = str(g).lower()
        if name == key or name.startswith(key + " "):
            return True
    return False


def _get_curseforge_mod_file(api_key, mod_id, game_version, project_type, loader):
    """取该 CurseForge 项目适配当前游戏版本（模组还要求加载器）的最新文件。"""
    index = 0
    page_size = 50
    while index < 500:
        params = {"gameVersion": game_version, "index": index, "pageSize": page_size}
        if project_type == "mod":
            loader_type = CURSEFORGE_LOADER_TYPES.get((loader or "").lower())
            if not loader_type:
                log(f"CurseForge 不支持该加载器: {loader}")
                return None
            params["modLoaderType"] = loader_type
        payload = _curseforge_get_json(f"/mods/{mod_id}/files", api_key, params)
        files = payload.get("data") or []
        if not files:
            return None
        compatible = [
            f for f in files
            if game_version in (f.get("gameVersions") or [])
            and (project_type != "mod" or _curseforge_file_supports_loader(f, loader))
        ]
        if compatible:
            compatible.sort(key=lambda f: (f.get("fileDate") or "", f.get("id") or 0),
                            reverse=True)
            return compatible[0]
        pagination = payload.get("pagination") or {}
        total = pagination.get("totalCount")
        index += len(files)
        if not isinstance(total, int) or index >= total:
            return None
    return None


def _curseforge_download_url(api_key, mod_id, file_info):
    """优先用文件自带的 downloadUrl；为空时再向官方接口申请临时下载地址。"""
    url = file_info.get("downloadUrl")
    if url:
        return url
    payload = _curseforge_get_json(
        f"/mods/{mod_id}/files/{file_info.get('id')}/download-url", api_key)
    data = payload.get("data")
    return data if isinstance(data, str) else ""


def _download_curseforge_file(api_key, mod_id, file_info, target_dir, skip_if_exists=False):
    try:
        url = _curseforge_download_url(api_key, mod_id, file_info)
    except Exception as e:
        log(f"获取 CurseForge 下载地址失败: {e}")
        return False
    if not url:
        log(f"CurseForge 文件 {file_info.get('fileName')} 没有下载地址"
            "（作者可能禁止第三方分发）")
        return False
    try:
        _download_file_to(url, target_dir,
                          file_info.get("fileName") or f"{mod_id}.jar",
                          skip_if_exists=skip_if_exists)
        return True
    except Exception as e:
        log(f"下载失败: {e}")
        return False


def _install_curseforge_dependencies(api_key, chosen_file, game_version, loader,
                                     visited, target_dir):
    """安装 chosen_file 的必需前置（relationType == 3），递归并防循环。"""
    for dep in chosen_file.get("dependencies") or []:
        if dep.get("relationType") != 3:
            continue
        dep_id = dep.get("modId")
        if not dep_id or dep_id in visited:
            continue
        visited.add(dep_id)
        log(f"发现必需前置（CurseForge 项目 {dep_id}），自动安装中...")
        try:
            _install_curseforge_mod_tree(api_key, dep_id, game_version, loader,
                                         visited, target_dir)
        except Exception as e:
            log(f"前置 {dep_id} 安装失败: {e}")


def _install_curseforge_mod_tree(api_key, mod_id, game_version, loader,
                                 visited, target_dir):
    """下载一个 CurseForge 模组及其所有必需前置。"""
    file_info = _get_curseforge_mod_file(api_key, mod_id, game_version, "mod", loader)
    if not file_info:
        log(f"CurseForge 项目 {mod_id} 没有适配 {game_version} / {loader} 的文件，已跳过")
        return
    _install_curseforge_dependencies(api_key, file_info, game_version, loader,
                                     visited, target_dir)
    _download_curseforge_file(api_key, mod_id, file_info, target_dir,
                              skip_if_exists=True)


# ---------- 资源下载辅助 ----------
def _modrinth_get(url, timeout=10):
    r = requests.get(url, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _select_modrinth_version(versions, game_version, project_type, loader):
    """从 Modrinth 版本列表中选出第一个适配游戏版本（模组还需适配加载器）的版本。"""
    for v in versions:
        if game_version in v.get("game_versions", []):
            if project_type == "mod":
                loaders = [l.lower() for l in v.get("loaders", [])]
                if loader.lower() in loaders:
                    return v
            else:
                return v
    return None


def _pick_primary_file(version_info):
    """优先取 Modrinth 标记为 primary 的文件，没有标记时取第一个。"""
    files = version_info.get("files") or []
    for f in files:
        if f.get("primary"):
            return f
    return files[0] if files else None


def _download_file_to(url, target_dir, filename, skip_if_exists=False):
    """流式下载到 target_dir/filename。先写 .part 临时文件，完成后再替换；
    失败时清理临时文件并把异常抛给调用方处理。"""
    if not filename:
        raise ValueError("下载文件名无效")
    filename = os.path.basename(str(filename).strip())
    if not filename or filename in (".", ".."):
        raise ValueError("下载文件名无效")
    os.makedirs(target_dir, exist_ok=True)
    filepath = os.path.join(target_dir, filename)
    if skip_if_exists and os.path.exists(filepath):
        log(f"已存在，跳过: {filename}")
        return filepath
    part_path = filepath + ".part"
    log(f"正在下载 {filename}...")
    try:
        with requests.get(url, headers=HEADERS, stream=True, timeout=30) as resp:
            resp.raise_for_status()
            try:
                total = int(resp.headers.get("content-length", 0) or 0)
            except (TypeError, ValueError):
                total = 0
            if total:
                ui_call(_apply_progress, progress, "maximum", total)
            downloaded = 0
            last_ui = 0.0
            with open(part_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if total and (now - last_ui >= 0.05 or downloaded >= total):
                        last_ui = now
                        ui_call(_apply_progress, progress, "value", downloaded)
        os.replace(part_path, filepath)
    except Exception:
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass
        raise
    ui_call(_apply_progress, progress, "value", 0)
    log(f"已下载到 {filepath}")
    return filepath


def _install_modrinth_dependencies(chosen, game_version, loader, visited):
    """递归下载 chosen 的必需前置（dependency_type == "required"）。
    visited 记录已处理过的项目 ID，用来防止循环依赖导致无限递归。"""
    for dep in chosen.get("dependencies") or []:
        if dep.get("dependency_type") != "required":
            continue
        dep_project = dep.get("project_id")
        dep_version = None
        dep_version_id = dep.get("version_id")
        if dep_version_id:
            try:
                dep_version = _modrinth_get(f"{MODRINTH_API}/version/{dep_version_id}")
                dep_project = dep_project or dep_version.get("project_id")
            except Exception as e:
                log(f"获取必需前置的指定版本 {dep_version_id} 失败: {e}")
                if not dep_project:
                    continue
        if not dep_project:
            log("有一个必需前置缺少项目 ID，无法自动安装（已跳过）")
            continue
        if dep_project in visited:
            continue
        visited.add(dep_project)
        if dep_version is None:
            try:
                versions = _modrinth_get(f"{MODRINTH_API}/project/{dep_project}/version")
            except Exception as e:
                log(f"获取前置 {dep_project} 的版本列表失败: {e}")
                continue
            if not isinstance(versions, list):
                log(f"前置 {dep_project} 的版本列表格式异常，已跳过")
                continue
            dep_version = _select_modrinth_version(versions, game_version, "mod", loader)
            if dep_version is None:
                log(f"前置 {dep_project} 没有适配 {game_version} / {loader} 的版本，已跳过")
                continue
        log(f"发现必需前置: {dep.get('file_name') or dep_project}，自动安装中...")
        _install_modrinth_dependencies(dep_version, game_version, loader, visited)
        file_info = _pick_primary_file(dep_version)
        if not file_info:
            log(f"前置 {dep_project} 的版本没有可用文件，已跳过")
            continue
        try:
            _download_file_to(file_info.get("url"), os.path.join(MC_DIR, "mods"),
                              file_info.get("filename"), skip_if_exists=True)
        except Exception as e:
            log(f"前置 {dep_project} 下载失败: {e}")


def download_modrinth_item():
    sel = result_listbox.curselection()
    if not sel:
        messagebox.showwarning("提示", "请先在列表里选中一个项目")
        return
    hit = search_results[sel[0]]
    project_id = hit["project_id"]
    source = hit.get("source", "modrinth")
    project_type = resource_type_var.get()
    version = resource_version_entry.get().strip()
    loader = resource_loader_var.get()
    if not version:
        messagebox.showwarning("提示", "请填写游戏版本号，例如 1.21.1")
        return
    if project_type == "mod" and not loader:
        messagebox.showwarning("提示", "下载模组时必须选择加载器")
        return
    api_key = ""
    if source == "curseforge":
        api_key = get_curseforge_api_key()
        if not api_key:
            log("未填写 CurseForge API Key，已取消下载")
            return

    folders = {"mod": "mods", "resourcepack": "resourcepacks",
               "shader": "shaderpacks", "datapack": "datapacks"}
    if project_type == "datapack":
        save_name = save_var.get().strip()
        save_dir = os.path.join(MC_DIR, "saves", save_name) if save_name else ""
        if not save_name or not os.path.isdir(save_dir):
            refresh_saves()
            save_name = save_var.get().strip()
            save_dir = os.path.join(MC_DIR, "saves", save_name) if save_name else ""
        if not save_name:
            messagebox.showwarning(
                "提示", "没有找到存档。请先进入游戏创建一个世界，然后点“刷新存档”。")
            return
        if not os.path.isdir(save_dir):
            messagebox.showwarning("提示", "所选存档不存在，请重新选择存档")
            return
        target_dir = os.path.join(save_dir, "datapacks")
        log(f"数据包将安装到存档「{save_name}」的 datapacks 目录")
    else:
        sub_folder = folders.get(project_type, "mods")
        target_dir = os.path.join(MC_DIR, sub_folder)
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as e:
        log(f"创建下载目录失败: {e}")
        messagebox.showerror("错误", f"无法创建下载目录:\n{target_dir}\n{e}")
        return
    download_item_btn.config(state=tk.DISABLED)

    def worker():
        try:
            if source == "curseforge":
                chosen = _get_curseforge_mod_file(
                    api_key, project_id, version, project_type, loader)
                if not chosen:
                    log(f"没有找到适配 {version} 的版本文件")
                    return
                if project_type == "mod":
                    _install_curseforge_dependencies(
                        api_key, chosen, version, loader, {project_id}, target_dir)
                _download_curseforge_file(api_key, project_id, chosen, target_dir)
                return
            versions = _modrinth_get(f"{MODRINTH_API}/project/{project_id}/version")
            if not isinstance(versions, list):
                raise ValueError("版本列表格式不正确")
            chosen = _select_modrinth_version(versions, version, project_type, loader)
            if not chosen:
                log(f"没有找到适配 {version} 的版本文件")
                return
            if project_type == "mod":
                _install_modrinth_dependencies(chosen, version, loader, {project_id})
            file_info = _pick_primary_file(chosen)
            if not file_info:
                log("该版本没有可下载的文件")
                return
            _download_file_to(file_info.get("url"), target_dir, file_info.get("filename"))
        except Exception as e:
            log(f"下载失败: {e}")
        finally:
            ui_call(_apply_progress, progress, "value", 0)
            ui_call(download_item_btn.config, state=tk.NORMAL)

    threading.Thread(target=worker, daemon=True).start()

# ========== 百宝箱 ==========
def dont_click():
    messagebox.showwarning("警告", "你点了！后果自负！")
    top = tk.Toplevel(root)
    top.title("恶搞")
    top.geometry("300x150")
    tk.Label(top, text="恭喜你，触发了隐藏彩蛋！\n（其实什么都没发生）",
             font=("微软雅黑", 12)).pack(pady=30)
    top.after(3000, top.destroy)

def launch_pcl():
    global pcl_process
    cfg = load_config()
    pcl_path = cfg.get("pcl_path", "")
    if not pcl_path or not os.path.exists(pcl_path):
        pcl_path = simpledialog.askstring("设置 PCL 路径",
                                          "请输入 PCL 主程序完整路径：", parent=root)
        if not pcl_path:
            return
        pcl_path = pcl_path.strip().strip('"')
        if not os.path.exists(pcl_path):
            messagebox.showerror("错误", "路径不存在")
            return
        cfg["pcl_path"] = pcl_path
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        log(f"已保存 PCL 路径: {pcl_path}")
    try:
        pcl_process = subprocess.Popen([pcl_path])
        log("已启动 PCL")
    except Exception as e:
        messagebox.showerror("启动失败", str(e))

# ========== 主窗口 ==========
root = tk.Tk()
root.title("我的离线启动器（通用版 + Modrinth/CurseForge + 中文搜索）")
root.geometry("700x780")
root.protocol("WM_DELETE_WINDOW", on_close)

notebook = ttk.Notebook(root)
notebook.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

# ---------- 标签页 1：启动 ----------
tab_launch = ttk.Frame(notebook)
notebook.add(tab_launch, text="启动")

tk.Label(tab_launch, text="玩家名").pack(pady=3)
name_entry = tk.Entry(tab_launch, width=35)
name_entry.pack()

tk.Label(tab_launch, text="Java 路径（留空则自动探测）").pack(pady=3)
java_entry = tk.Entry(tab_launch, width=60)
java_entry.pack()

tk.Label(tab_launch, text="版本").pack(pady=3)
version_var = tk.StringVar()
versions = refresh_versions()
version_combo = ttk.Combobox(tab_launch, textvariable=version_var,
                             values=versions, state="readonly", width=50)
version_combo.pack()
version_combo.bind("<Button-1>", lambda e: refresh_version_combo(), add="+")

saved = load_config()
if saved.get("username"):
    name_entry.insert(0, saved["username"])
else:
    name_entry.insert(0, "Player")
if saved.get("java_path"):
    java_entry.insert(0, saved["java_path"])
else:
    java_entry.insert(0, minecraft_launcher_lib.utils.get_java_executable())
if saved.get("version") and saved["version"] in versions:
    version_var.set(saved["version"])
elif versions:
    version_combo.current(0)

memory_var = tk.StringVar(value=str(saved.get("memory_gb", "4")))
if memory_var.get() not in MEMORY_CHOICES:
    memory_var.set("4")
perf_opt_var = tk.BooleanVar(value=bool(saved.get("perf_opt", True)))
perf_frame = tk.Frame(tab_launch)
perf_frame.pack(pady=5)
tk.Label(perf_frame, text="最大内存 (GB)").pack(side=tk.LEFT)
memory_combo = ttk.Combobox(perf_frame, textvariable=memory_var, values=MEMORY_CHOICES,
                            state="readonly", width=4)
memory_combo.pack(side=tk.LEFT, padx=5)
tk.Checkbutton(perf_frame, text="性能优化（G1GC 调优 + 提高进程优先级）",
               variable=perf_opt_var).pack(side=tk.LEFT, padx=(8, 0))

btn_frame = tk.Frame(tab_launch)
btn_frame.pack(pady=8)
launch_btn = tk.Button(btn_frame, text="启动游戏", command=launch)
launch_btn.pack(side=tk.LEFT, padx=5)
cancel_btn = tk.Button(btn_frame, text="取消", command=cancel_launch, state=tk.DISABLED)
cancel_btn.pack(side=tk.LEFT, padx=5)
game_status_label = tk.Label(tab_launch, text="游戏状态：未运行", fg="#555555")
game_status_label.pack(pady=4)

# ---------- 标签页 2：下载游戏 ----------
tab_download = ttk.Frame(notebook)
notebook.add(tab_download, text="下载游戏")

tk.Label(tab_download, text="版本号（如 1.21.1）").pack(pady=5)
download_version_entry = tk.Entry(tab_download, width=20)
download_version_entry.pack()

fabric_var = tk.BooleanVar(value=False)
tk.Checkbutton(tab_download, text="使用 Fabric 加载器",
               variable=fabric_var).pack(pady=5)

download_btn = tk.Button(tab_download, text="下载", command=download_version)
download_btn.pack(pady=10)

stage_box = tk.LabelFrame(tab_download, text="下载进度")
stage_box.pack(fill=tk.X, padx=20, pady=6)
tk.Label(stage_box, text="① 原版下载").grid(row=0, column=0, sticky="w", padx=5, pady=4)
vanilla_stage_bar = ttk.Progressbar(stage_box, mode="determinate", maximum=100)
vanilla_stage_bar.grid(row=0, column=1, sticky="ew", padx=5, pady=4)
vanilla_stage_label = tk.Label(stage_box, text="等待开始", width=24, anchor="w")
vanilla_stage_label.grid(row=0, column=2, sticky="w", padx=5, pady=4)
tk.Label(stage_box, text="② Fabric 安装").grid(row=1, column=0, sticky="w", padx=5, pady=4)
fabric_stage_bar = ttk.Progressbar(stage_box, mode="determinate", maximum=100)
fabric_stage_bar.grid(row=1, column=1, sticky="ew", padx=5, pady=4)
fabric_stage_label = tk.Label(stage_box, text="未选择", width=24, anchor="w")
fabric_stage_label.grid(row=1, column=2, sticky="w", padx=5, pady=4)
stage_box.columnconfigure(1, weight=1)

tk.Label(tab_download, text="提示：原版下载与 Fabric 安装分别显示进度；完成后版本会自动出现在「启动」页的下拉框里").pack(pady=5)

# ---------- 标签页 3：资源下载 ----------
tab_resource = ttk.Frame(notebook)
notebook.add(tab_resource, text="资源下载")

top_frame = tk.Frame(tab_resource)
top_frame.pack(fill=tk.X, padx=10, pady=5)

search_row = tk.Frame(top_frame)
search_row.pack(fill=tk.X, pady=2)
tk.Label(search_row, text="搜索关键词").pack(side=tk.LEFT)
search_entry = tk.Entry(search_row, width=22)
search_entry.pack(side=tk.LEFT, padx=5)

tk.Label(search_row, text="来源").pack(side=tk.LEFT, padx=(10, 0))
resource_source_var = tk.StringVar(value="Modrinth")
source_combo = ttk.Combobox(search_row, textvariable=resource_source_var,
                            values=["Modrinth", "CurseForge"],
                            state="readonly", width=12)
source_combo.pack(side=tk.LEFT, padx=5)

search_btn = tk.Button(search_row, text="搜索", command=search_modrinth)
search_btn.pack(side=tk.LEFT, padx=10)

filter_row = tk.Frame(top_frame)
filter_row.pack(fill=tk.X, pady=2)
tk.Label(filter_row, text="游戏版本").pack(side=tk.LEFT)
resource_version_entry = tk.Entry(filter_row, width=10)
resource_version_entry.pack(side=tk.LEFT, padx=5)
resource_version_entry.insert(0, "1.21.1")

tk.Label(filter_row, text="类型").pack(side=tk.LEFT, padx=(10, 0))
resource_type_var = tk.StringVar(value="mod")
type_combo = ttk.Combobox(filter_row, textvariable=resource_type_var,
                          values=["mod", "resourcepack", "shader", "datapack"],
                          state="readonly", width=12)
type_combo.pack(side=tk.LEFT, padx=5)

tk.Label(filter_row, text="加载器").pack(side=tk.LEFT, padx=(10, 0))
resource_loader_var = tk.StringVar(value="fabric")
loader_combo = ttk.Combobox(filter_row, textvariable=resource_loader_var,
                            values=["fabric", "forge", "neoforge", "quilt"],
                            state="readonly", width=10)
loader_combo.pack(side=tk.LEFT, padx=5)

save_frame = tk.Frame(tab_resource)
save_frame.pack(fill=tk.X, padx=10, pady=2)
tk.Label(save_frame, text="数据包目标存档").pack(side=tk.LEFT)
save_var = tk.StringVar()
save_combo = ttk.Combobox(save_frame, textvariable=save_var,
                          state="readonly", width=28, values=[])
save_combo.pack(side=tk.LEFT, padx=5)
tk.Button(save_frame, text="刷新存档",
          command=lambda: refresh_saves(True)).pack(side=tk.LEFT, padx=5)
tk.Label(save_frame, text="（仅下载数据包时使用）").pack(side=tk.LEFT)

result_listbox = tk.Listbox(tab_resource, height=12)
result_listbox.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

pager_frame = tk.Frame(tab_resource)
pager_frame.pack(pady=2)
load_more_btn = tk.Button(pager_frame, text="加载更多",
                          command=load_more_results, state=tk.DISABLED)
load_more_btn.pack(side=tk.LEFT, padx=5)
search_count_label = tk.Label(pager_frame, text="")
search_count_label.pack(side=tk.LEFT, padx=5)

download_item_btn = tk.Button(tab_resource, text="下载选中项",
                              command=download_modrinth_item)
download_item_btn.pack(pady=5)

tk.Label(tab_resource, text="提示：搜索模组必须选加载器；CurseForge 首次使用需输入免费 API Key；数据包会放入上方所选存档").pack(pady=3)

# ---------- 标签页 4：百宝箱 ----------
tab_treasure = ttk.Frame(notebook)
notebook.add(tab_treasure, text="百宝箱")

tk.Button(tab_treasure, text="千万别点", command=dont_click,
          fg="red").pack(pady=20)
tk.Button(tab_treasure, text="跳转到 PCL",
          command=launch_pcl).pack(pady=10)

# ---------- 底部进度条和日志 ----------
progress = ttk.Progressbar(root, mode="determinate", length=650)
progress.pack(pady=5)

log_box = scrolledtext.ScrolledText(root, height=12)
log_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)

# 加载中文译名
load_wiki_entries()
refresh_saves()
notebook.bind("<<NotebookTabChanged>>", on_tab_changed)
root.after(2000, periodic_version_refresh)
root.after(30, drain_ui_queue)

root.mainloop()
