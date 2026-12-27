# -*- coding: utf-8 -*-
"""gui_launcher.py 的离线自动化测试：不联网、不碰真实 MC_DIR。"""
import io
import json
import os
import runpy
import shutil
import sys
import tempfile
import time
import tkinter as tk
from pathlib import Path
from unittest import mock

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

LAUNCHER = str(Path(__file__).resolve().with_name("gui_launcher.py"))

tk.Tk.mainloop = lambda self: None  # 只构建界面，不进入阻塞的主循环
ns = runpy.run_path(LAUNCHER)
ns = ns["refresh_saves"].__globals__  # runpy 返回的是副本，函数真实 globals 才是活的命名空间
root = ns["root"]
root.protocol("WM_DELETE_WINDOW", lambda: None)  # 测试期间忽略外部偶发的窗口关闭事件


def pump(seconds=0.05):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.005)


def wait_for(pred, timeout=6.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if pred():
                return True
        except Exception:
            pass
        root.update()
        time.sleep(0.01)
    raise AssertionError(f"timeout waiting for {what}")


def log_text():
    return ns["log_box"].get("1.0", "end")


def clear_log():
    ns["log_box"].delete("1.0", tk.END)


def state_of(widget):
    return str(widget["state"])


def write_file(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


class FakeResponse:
    def __init__(self, payload=None, content=b"", status=200, headers=None):
        self.payload = payload
        self.content = content
        self.status = status
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size=8192):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]


# ---------- 用临时游戏目录替换真实 MC_DIR ----------
TMP = tempfile.mkdtemp(prefix="mc_launcher_test_")
ns["MC_DIR"] = TMP
ns["CONFIG_PATH"] = os.path.join(TMP, "launcher_config.json")
for _d in ("versions", "mods", "saves", "resourcepacks", "shaderpacks"):
    os.makedirs(os.path.join(TMP, _d), exist_ok=True)


def test_model_helpers():
    versions = [
        {"id": "wrong-loader", "game_versions": ["1.21.1"], "loaders": ["forge"]},
        {"id": "ok", "game_versions": ["1.21.1"], "loaders": ["Fabric"]},
        {"id": "other", "game_versions": ["1.20.1"], "loaders": ["fabric"]},
    ]
    assert ns["_select_modrinth_version"](versions, "1.21.1", "mod", "fabric")["id"] == "ok"
    assert ns["_select_modrinth_version"](versions, "1.21.1", "resourcepack", "fabric")["id"] == "wrong-loader"
    assert ns["_select_modrinth_version"](versions, "9.9.9", "mod", "fabric") is None
    files = [{"filename": "a.jar"}, {"filename": "b.jar", "primary": True}]
    assert ns["_pick_primary_file"]({"files": files})["filename"] == "b.jar"
    assert ns["_pick_primary_file"]({"files": [{"filename": "only.jar"}]})["filename"] == "only.jar"
    assert ns["_pick_primary_file"]({"files": []}) is None
    print("[PASS] model helpers")


def test_download_file_helper():
    dd = os.path.join(TMP, "dl_test")
    data = b"0123456789" * 2000
    calls = []

    def fake_get(url, headers=None, stream=False, timeout=None, **kw):
        calls.append((url, timeout))
        return FakeResponse(content=data, headers={"content-length": str(len(data))})

    with mock.patch.object(ns["requests"], "get", new=fake_get):
        path = ns["_download_file_to"]("https://example.test/a.jar", dd, "../../a.jar")
    assert os.path.abspath(path) == os.path.abspath(os.path.join(dd, "a.jar"))
    assert open(path, "rb").read() == data
    assert not os.path.exists(path + ".part")
    assert calls and calls[0][1] is not None
    pump()
    assert float(ns["progress"]["value"]) == 0

    # skip_if_exists=True 时不应再发请求
    before = os.path.getmtime(path)
    with mock.patch.object(ns["requests"], "get", side_effect=AssertionError("不应请求")):
        path2 = ns["_download_file_to"]("https://example.test/a.jar", dd, "a.jar", skip_if_exists=True)
    assert path2 == path and os.path.getmtime(path) == before

    # 网络异常：抛给调用方，且不留下 .part 或半成品
    def raising_get(*a, **kw):
        raise RuntimeError("network down")

    with mock.patch.object(ns["requests"], "get", new=raising_get):
        try:
            ns["_download_file_to"]("https://example.test/b.jar", dd, "b.jar")
            raise AssertionError("应该抛异常")
        except RuntimeError as e:
            assert "network down" in str(e)
    assert not os.path.exists(os.path.join(dd, "b.jar"))
    assert not os.path.exists(os.path.join(dd, "b.jar.part"))

    # HTTP 错误也要抛异常并清理
    with mock.patch.object(ns["requests"], "get",
                           new=lambda *a, **kw: FakeResponse(status=404, content=b"")):
        try:
            ns["_download_file_to"]("https://example.test/c.jar", dd, "c.jar")
            raise AssertionError("应该抛异常")
        except RuntimeError as e:
            assert "404" in str(e)
    assert not os.path.exists(os.path.join(dd, "c.jar.part"))
    print("[PASS] download file helper")


def test_saves_and_version_refresh():
    saves_dir = os.path.join(TMP, "saves")
    for name in os.listdir(saves_dir):
        shutil.rmtree(os.path.join(saves_dir, name), ignore_errors=True)
    os.makedirs(os.path.join(saves_dir, "World A"))
    os.makedirs(os.path.join(saves_dir, "世界 B"))
    write_file(os.path.join(saves_dir, "not_a_save.txt"), b"x")
    saves = ns["refresh_saves"]()
    assert saves == ["World A", "世界 B"], saves
    ns["save_var"].set("世界 B")
    ns["refresh_saves"]()
    assert ns["save_var"].get() == "世界 B"
    shutil.rmtree(os.path.join(saves_dir, "世界 B"))
    ns["refresh_saves"]()
    assert ns["save_var"].get() == "World A"

    vdir = os.path.join(TMP, "versions")
    for name in os.listdir(vdir):
        shutil.rmtree(os.path.join(vdir, name), ignore_errors=True)
    os.makedirs(os.path.join(vdir, "VerA"))
    os.makedirs(os.path.join(vdir, "VerB"))
    ns["refresh_version_combo"](True)
    assert list(ns["version_combo"]["values"]) == ["VerA", "VerB"]
    ns["version_var"].set("VerA")
    os.makedirs(os.path.join(vdir, "VerNew"))
    clear_log()
    ns["periodic_version_refresh"]()
    pump(0.05)
    assert list(ns["version_combo"]["values"]) == ["VerA", "VerB", "VerNew"]
    assert ns["version_var"].get() == "VerA"  # 当前选择被保留
    assert "检测到新版本: VerNew" in log_text()
    shutil.rmtree(os.path.join(vdir, "VerA"))
    ns["refresh_version_combo"]()
    assert ns["version_var"].get() in ("VerB", "VerNew")
    print("[PASS] saves list + version auto refresh")


def test_modrinth_dependencies():
    mods_dir = os.path.join(TMP, "mods")
    for f in os.listdir(mods_dir):
        p = os.path.join(mods_dir, f)
        if os.path.isfile(p):
            os.remove(p)
    API = ns["MODRINTH_API"]
    dep_calls = []
    downloads = []
    root_version = {
        "id": "ROOTV", "project_id": "ROOT", "game_versions": ["1.21.1"],
        "loaders": ["fabric"], "files": [{"url": "u-root", "filename": "root.jar", "primary": True}],
        "dependencies": [
            {"project_id": "DEP1", "dependency_type": "required"},
            {"project_id": "OPT", "dependency_type": "optional"},
            {"project_id": "DEP2", "version_id": "V2", "dependency_type": "required"},
        ],
    }
    dep1_incompat = {"id": "D1BAD", "game_versions": ["1.20.1"], "loaders": ["fabric"],
                     "files": [{"url": "u-bad", "filename": "bad.jar"}], "dependencies": []}
    dep1_version = {
        "id": "D1V", "project_id": "DEP1", "game_versions": ["1.21.1"], "loaders": ["fabric"],
        "files": [{"url": "u-dep1", "filename": "dep1.jar"}],
        "dependencies": [{"project_id": "DEP3", "dependency_type": "required"}],
    }
    dep2_version = {
        "id": "V2", "project_id": "DEP2", "game_versions": ["1.21.1"], "loaders": ["fabric"],
        "files": [{"url": "u-dep2", "filename": "dep2.jar", "primary": True}],
        "dependencies": [],
    }
    dep3_version = {
        "id": "D3V", "project_id": "DEP3", "game_versions": ["1.21.1"], "loaders": ["fabric"],
        "files": [{"url": "u-dep3", "filename": "dep3.jar"}],
        "dependencies": [{"project_id": "ROOT", "dependency_type": "required"}],  # 循环回根
    }
    routes = {
        f"{API}/project/DEP1/version": [dep1_incompat, dep1_version],
        f"{API}/version/V2": dep2_version,
        f"{API}/project/DEP3/version": [dep3_version],
        f"{API}/project/ROOT/version": [root_version],
    }

    def fake_get(url, timeout=10):
        dep_calls.append(url)
        if url not in routes:
            raise AssertionError(f"unexpected URL {url}")
        return routes[url]

    def fake_dl(url, target_dir, filename, skip_if_exists=False):
        downloads.append((filename, target_dir, skip_if_exists))
        write_file(os.path.join(target_dir, filename), filename.encode())
        return os.path.join(target_dir, filename)

    ns["resource_type_var"].set("mod")
    ns["resource_version_entry"].delete(0, tk.END)
    ns["resource_version_entry"].insert(0, "1.21.1")
    ns["resource_loader_var"].set("fabric")
    ns["result_listbox"].delete(0, tk.END)
    ns["search_results"].clear()
    ns["result_listbox"].insert(tk.END, "ROOT")
    ns["search_results"].append({"project_id": "ROOT", "title": "Root", "source": "modrinth"})
    ns["result_listbox"].selection_set(0)
    ns["download_item_btn"].config(state=tk.NORMAL)
    clear_log()

    with mock.patch.dict(ns, {"_modrinth_get": fake_get, "_download_file_to": fake_dl}):
        ns["download_modrinth_item"]()
        wait_for(lambda: len(downloads) >= 4 and state_of(ns["download_item_btn"]) == "normal",
                 what="modrinth dependency download")
    pump(0.1)
    assert [d[0] for d in downloads] == ["dep3.jar", "dep1.jar", "dep2.jar", "root.jar"], downloads
    assert all(d[1] == mods_dir for d in downloads)
    assert [d[2] for d in downloads] == [True, True, True, False]
    for name in ("dep1.jar", "dep2.jar", "dep3.jar", "root.jar"):
        assert os.path.exists(os.path.join(mods_dir, name))
    assert not any("OPT" in u or "bad" in u for u in dep_calls), dep_calls
    # 循环依赖没有导致重复抓取
    assert dep_calls.count(f"{API}/project/DEP1/version") == 1
    assert "发现必需前置" in log_text()
    print("[PASS] Modrinth required dependencies (recursive, cycle, optional ignored)")


def test_modrinth_search_pagination():
    API = ns["MODRINTH_API"]
    old_entries, old_zh = ns["wiki_entries"], ns["zh_by_slug"]
    ns["wiki_entries"] = []
    ns["zh_by_slug"] = {}
    search_calls = []
    TOTAL = 45

    def title_for(i):
        if i == 0:
            return "alpha"
        if i < 10 or i == 25:
            return f"alpha result {i}"
        return f"other {i}"

    def fake_get(url, params=None, headers=None, timeout=None, **kw):
        assert url == f"{API}/search", url
        assert timeout is not None
        search_calls.append(dict(params))
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 20))
        hits = [{
            "project_id": f"P{i:03d}", "slug": f"slug-{i}",
            "title": title_for(i), "description": f"desc {i}",
        } for i in range(offset, min(offset + limit, TOTAL))]
        return FakeResponse({"hits": hits, "total_hits": TOTAL,
                             "offset": offset, "limit": limit})

    try:
        ns["search_entry"].delete(0, tk.END)
        ns["search_entry"].insert(0, "alpha")
        ns["resource_version_entry"].delete(0, tk.END)
        ns["resource_version_entry"].insert(0, "1.21.1")
        ns["resource_type_var"].set("mod")
        ns["resource_loader_var"].set("fabric")
        ns["resource_source_var"].set("Modrinth")
        ns["search_results"].clear()
        ns["result_listbox"].delete(0, tk.END)
        clear_log()
        with mock.patch.object(ns["requests"], "get", new=fake_get):
            ns["search_modrinth"]()
            wait_for(lambda: not ns["search_ctx"]["loading"] and len(ns["search_results"]) == 20,
                     what="first page")
            assert "找到 20 个结果，已按匹配度排序" in log_text()
            assert ns["search_count_label"].cget("text") == "已显示 20 / 45 条"
            assert state_of(ns["load_more_btn"]) == "normal"
            assert search_calls[-1]["offset"] == 0 and search_calls[-1]["limit"] == 20
            facets = json.loads(search_calls[-1]["facets"])
            assert ["versions:1.21.1"] in facets and ["categories:fabric"] in facets

            ns["load_more_results"]()
            wait_for(lambda: not ns["search_ctx"]["loading"] and len(ns["search_results"]) == 40,
                     what="second page")
            assert ns["search_count_label"].cget("text") == "已显示 40 / 45 条"
            assert search_calls[-1]["offset"] == 20

            ns["load_more_results"]()
            wait_for(lambda: not ns["search_ctx"]["loading"] and len(ns["search_results"]) == 45,
                     what="third page")
            assert search_calls[-1]["offset"] == 40
            assert ns["search_count_label"].cget("text") == "已显示 45 / 45 条"
            assert state_of(ns["load_more_btn"]) == "disabled"
            scores = [item["score"] for item in ns["search_results"]]
            assert scores == sorted(scores, reverse=True), scores
            assert ns["search_results"][0]["title"] == "alpha"
            ids = [item["project_id"] for item in ns["search_results"]]
            assert len(ids) == len(set(ids)) == 45
            assert all(item.get("source") == "modrinth" for item in ns["search_results"])
            assert [c["offset"] for c in search_calls] == [0, 20, 40]
            # listbox 和 search_results 一一对应
            assert ns["result_listbox"].size() == 45
    finally:
        ns["wiki_entries"], ns["zh_by_slug"] = old_entries, old_zh
    print("[PASS] Modrinth search pagination / scoring / load more")


def test_modrinth_chinese_hit_still_pinned():
    API = ns["MODRINTH_API"]
    def fake_get(url, params=None, headers=None, timeout=None, **kw):
        if url == f"{API}/search":
            return FakeResponse({"hits": [
                {"project_id": "NORMAL1", "slug": "normal-mod", "title": "fabric something", "description": "d"},
            ], "total_hits": 1})
        if url == f"{API}/project/fabric-api":
            return FakeResponse({"id": "P7dR8mSH", "title": "Fabric API", "description": "Lightweight hooks"})
        raise AssertionError(url)

    ctx = {
        "query": "fabric", "facets": [["versions:1.21.1"]], "search_query": "Fabric API",
        "chinese_hits": [{"slug": "fabric-api", "zh": "fabric api 中文名", "en": "Fabric API"}],
        "offset": 0, "total_hits": 0, "loading": True,
    }
    with mock.patch.object(ns["requests"], "get", new=fake_get):
        scored, total, received = ns["_fetch_modrinth_search_page"](ctx, 0)
    assert total == 1 and received == 1
    top = max(scored, key=lambda x: x[0])[1]
    assert top["project_id"] == "P7dR8mSH"
    assert top["display"].endswith("[中文匹配]")
    assert any(item[1]["project_id"] == "NORMAL1" for item in scored)
    print("[PASS] Chinese hit pinning/scoring untouched (direct fetch)")


def test_count_label_with_extra_chinese_hits():
    ctx = {"loading": False, "offset": 1, "total_hits": 1}
    ns["search_ctx"] = ctx
    ns["search_results"][:] = [
        {"project_id": f"C{i}", "display": f"中文 {i}  —  desc  [中文匹配]", "score": 10}
        for i in range(11)
    ]
    ns["update_search_controls"]()
    assert ns["search_count_label"].cget("text") == "已显示 11 条（含中文匹配）"
    assert state_of(ns["load_more_btn"]) == "disabled"
    print("[PASS] count label when Chinese hits exceed API total_hits")


def test_staged_download_progress():
    ml = ns["minecraft_launcher_lib"]
    order = []
    vanilla_fail = {"flag": False}

    def fake_vanilla(version, directory, callback=None):
        order.append("vanilla")
        if vanilla_fail["flag"]:
            raise RuntimeError("vanilla boom")
        callback["setMax"](10)
        callback["setStatus"]("Downloading libraries")
        callback["setProgress"](3)

    def fake_fabric(version, directory, callback=None, **kw):
        order.append("fabric")
        callback["setMax"](4)
        callback["setStatus"]("Running fabric installer")
        callback["setProgress"](2)

    ns["download_version_entry"].delete(0, tk.END)
    ns["download_version_entry"].insert(0, "1.21.1")
    ns["fabric_var"].set(True)
    clear_log()
    with mock.patch.object(ml.install, "install_minecraft_version", new=fake_vanilla), \
         mock.patch.object(ml.fabric, "install_fabric", new=fake_fabric), \
         mock.patch.object(ml.fabric, "is_minecraft_version_supported", return_value=True):
        ns["download_version"]()
        assert state_of(ns["download_btn"]) == "disabled"
        wait_for(lambda: state_of(ns["download_btn"]) == "normal", what="staged download done")
        pump(0.05)
        assert order == ["vanilla", "fabric"]
        assert float(ns["vanilla_stage_bar"]["value"]) == 3
        assert float(ns["vanilla_stage_bar"]["maximum"]) == 10
        assert float(ns["fabric_stage_bar"]["value"]) == 2
        assert float(ns["fabric_stage_bar"]["maximum"]) == 4
        assert ns["vanilla_stage_label"].cget("text") == "完成"
        assert ns["fabric_stage_label"].cget("text") == "完成"
        text = log_text()
        assert "[原版] 状态: Downloading libraries" in text
        assert "[Fabric] 状态: Running fabric installer" in text
        assert "Fabric 安装完成" in text
        # 不再去动底部共用进度条
        assert ns["progress"]["value"] == 0

        # Fabric 阶段失败：只标记 Fabric 阶段失败，按钮恢复
        clear_log()
        def failing_fabric(*a, **kw):
            raise RuntimeError("boom-fabric")
        with mock.patch.object(ml.fabric, "install_fabric", new=failing_fabric):
            ns["download_version"]()
            wait_for(lambda: state_of(ns["download_btn"]) == "normal", what="fabric failure")
            pump(0.05)
            assert ns["vanilla_stage_label"].cget("text") == "完成"
            assert ns["fabric_stage_label"].cget("text") == "失败（详见日志）"
            assert "下载失败: boom-fabric" in log_text()

        # 仅下载原版、不选 Fabric
        ns["fabric_var"].set(False)
        order.clear()
        clear_log()
        ns["download_version"]()
        wait_for(lambda: state_of(ns["download_btn"]) == "normal", what="vanilla only")
        pump(0.05)
        assert order == ["vanilla"]
        assert ns["fabric_stage_label"].cget("text") == "未选择 Fabric"
        assert "Fabric" not in ns["fabric_stage_label"].cget("text").replace("未选择 Fabric", "")
    print("[PASS] staged vanilla/Fabric progress + failure isolation")


def test_datapack_save_target():
    saves_dir = os.path.join(TMP, "saves")
    for name in os.listdir(saves_dir):
        shutil.rmtree(os.path.join(saves_dir, name), ignore_errors=True)
    os.makedirs(os.path.join(saves_dir, "MyWorld"))
    ns["refresh_saves"]()
    ns["save_var"].set("MyWorld")
    ns["resource_type_var"].set("datapack")
    ns["resource_version_entry"].delete(0, tk.END)
    ns["resource_version_entry"].insert(0, "1.21.1")
    ns["resource_loader_var"].set("fabric")
    ns["result_listbox"].delete(0, tk.END)
    ns["search_results"].clear()
    ns["result_listbox"].insert(tk.END, "DP")
    ns["search_results"].append({"project_id": "dp-1", "title": "DP", "source": "modrinth"})
    ns["result_listbox"].selection_set(0)
    ns["download_item_btn"].config(state=tk.NORMAL)
    fake_versions = [{
        "game_versions": ["1.21.1"], "loaders": ["datapack"],
        "files": [{"url": "https://example.test/pack.zip", "filename": "pack.zip", "primary": True}],
        "dependencies": [],
    }]
    payload = b"datapack-bytes"
    def fake_get(url, headers=None, stream=False, timeout=None, **kw):
        return FakeResponse(content=payload, headers={"content-length": str(len(payload))})

    clear_log()
    with mock.patch.dict(ns, {"_modrinth_get": lambda url, timeout=10: fake_versions}), \
         mock.patch.object(ns["requests"], "get", new=fake_get):
        ns["download_modrinth_item"]()
        dest = os.path.join(saves_dir, "MyWorld", "datapacks", "pack.zip")
        wait_for(lambda: os.path.exists(dest) and state_of(ns["download_item_btn"]) == "normal",
                 what="datapack into save")
    assert open(dest, "rb").read() == payload
    assert not os.path.exists(os.path.join(TMP, "datapacks", "pack.zip"))
    assert "数据包将安装到存档「MyWorld」的 datapacks 目录" in log_text()

    # 没有存档时给提示，不启动下载
    for name in os.listdir(saves_dir):
        shutil.rmtree(os.path.join(saves_dir, name), ignore_errors=True)
    ns["refresh_saves"]()
    assert ns["save_var"].get() == ""
    warnings = []
    with mock.patch.object(ns["messagebox"], "showwarning",
                           side_effect=lambda title, msg: warnings.append(msg)):
        ns["download_modrinth_item"]()
    assert warnings and "没有找到存档" in warnings[0]
    print("[PASS] datapack goes into saves/<name>/datapacks; empty saves handled")


def test_curseforge_search_pagination():
    with open(ns["CONFIG_PATH"], "w", encoding="utf-8") as f:
        json.dump({"curseforge_api_key": "TESTKEY"}, f)
    TOTAL = 45
    calls = []

    def fake_cf_json(path, api_key, params=None, timeout=15):
        assert api_key == "TESTKEY" and timeout
        assert path == "/mods/search", path
        calls.append(dict(params))
        index = params["index"]
        size = params["pageSize"]
        mods = [{"id": 1000 + i, "slug": f"cf-{i}", "name": f"CF Mod {i}",
                 "summary": f"cf summary {i}"}
                for i in range(index, min(index + size, TOTAL))]
        return {"data": mods, "pagination": {"totalCount": TOTAL, "index": index, "pageSize": size}}

    ns["resource_source_var"].set("CurseForge")
    ns["search_entry"].delete(0, tk.END)
    ns["resource_version_entry"].delete(0, tk.END)
    ns["resource_version_entry"].insert(0, "1.21.1")
    ns["resource_type_var"].set("mod")
    ns["resource_loader_var"].set("fabric")
    ns["search_results"].clear()
    ns["result_listbox"].delete(0, tk.END)
    clear_log()
    with mock.patch.dict(ns, {"_curseforge_get_json": fake_cf_json}):
        ns["search_modrinth"]()
        wait_for(lambda: not ns["search_ctx"]["loading"] and len(ns["search_results"]) == 20,
                 what="CF first page")
        assert calls[-1]["gameId"] == 432 and calls[-1]["classId"] == 6
        assert calls[-1]["modLoaderType"] == 4 and calls[-1]["gameVersion"] == "1.21.1"
        assert calls[-1]["index"] == 0 and calls[-1]["pageSize"] == 20
        assert "searchFilter" not in calls[-1]
        assert all(item["source"] == "curseforge" for item in ns["search_results"])
        assert ns["search_count_label"].cget("text") == "已显示 20 / 45 条"
        assert state_of(ns["load_more_btn"]) == "normal"

        ns["load_more_results"]()
        wait_for(lambda: not ns["search_ctx"]["loading"] and len(ns["search_results"]) == 40,
                 what="CF second page")
        ns["load_more_results"]()
        wait_for(lambda: not ns["search_ctx"]["loading"] and len(ns["search_results"]) == 45,
                 what="CF third page")
        assert [c["index"] for c in calls] == [0, 20, 40]
        assert state_of(ns["load_more_btn"]) == "disabled"
        assert len({i["project_id"] for i in ns["search_results"]}) == 45

        # 数据包 classId = 6945，且非 mod 不带 modLoaderType
        ctx_dp = {"source": "curseforge", "api_key": "TESTKEY", "query": "",
                  "version": "1.21.1", "project_type": "datapack", "loader": "fabric",
                  "search_filter": "", "offset": 0, "total_hits": 0, "loading": True}
        captured = {}

        def capture_cf(path, api_key, params=None, timeout=15):
            captured.update(params)
            return {"data": [], "pagination": {"totalCount": 0}}

        with mock.patch.dict(ns, {"_curseforge_get_json": capture_cf}):
            ns["_fetch_curseforge_search_page"](ctx_dp, 0)
        assert captured["classId"] == 6945 and "modLoaderType" not in captured

        # 中文关键词会先用译名表转成英文 searchFilter
        seen = {}

        def capture_cf2(path, api_key, params=None, timeout=15):
            seen.update(params)
            return {"data": [], "pagination": {"totalCount": 0}}

        with mock.patch.dict(ns, {"_curseforge_get_json": capture_cf2,
                                  "match_chinese": lambda q: [{"slug": "sodium", "zh": "钠", "en": "Sodium"}]}):
            ns["_search_curseforge"]("钠", "1.21.1", "mod", "fabric")
            wait_for(lambda: not ns["search_ctx"]["loading"], what="CF zh search")
        assert seen.get("searchFilter") == "Sodium"
    ns["resource_source_var"].set("Modrinth")
    print("[PASS] CurseForge search params / pagination / classId / Chinese filter")


def test_curseforge_file_selection_and_dependencies():
    calls = []
    pages = {
        0: {"data": [
            {"id": 11, "fileName": "old.jar", "gameVersions": ["1.20.1", "Fabric"],
             "fileDate": "2024-01-01T00:00:00Z", "downloadUrl": "u-old"},
            {"id": 12, "fileName": "wrong-loader.jar", "gameVersions": ["1.21.1", "NeoForge"],
             "fileDate": "2025-05-01T00:00:00Z", "downloadUrl": "u-wrong"},
        ], "pagination": {"totalCount": 4}},
        2: {"data": [
            {"id": 13, "fileName": "older21.jar", "gameVersions": ["1.21.1", "Fabric"],
             "fileDate": "2024-06-01T00:00:00Z", "downloadUrl": "u-older21"},
            {"id": 14, "fileName": "newest21.jar", "gameVersions": ["1.21.1", "Fabric"],
             "fileDate": "2025-02-01T00:00:00Z", "downloadUrl": "u-new"},
        ], "pagination": {"totalCount": 4}},
    }

    def fake_cf(path, api_key, params=None, timeout=15):
        calls.append((path, dict(params)))
        return pages[params["index"]]

    with mock.patch.dict(ns, {"_curseforge_get_json": fake_cf}):
        file_info = ns["_get_curseforge_mod_file"]("K", 777, "1.21.1", "mod", "fabric")
    assert file_info["fileName"] == "newest21.jar", file_info
    assert [c[1]["index"] for c in calls] == [0, 2]
    assert calls[0][1]["modLoaderType"] == 4
    assert calls[0][1]["gameVersion"] == "1.21.1"

    # downloadUrl 为空的回退
    asked = []

    def fake_url(path, api_key, params=None, timeout=15):
        asked.append(path)
        return {"data": "https://cdn.example/temp.jar"}

    with mock.patch.dict(ns, {"_curseforge_get_json": fake_url}):
        url = ns["_curseforge_download_url"]("K", 777, {"id": 14, "downloadUrl": None})
    assert url == "https://cdn.example/temp.jar"
    assert asked == ["/mods/777/files/14/download-url"]
    with mock.patch.dict(ns, {"_curseforge_get_json": lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该请求"))}):
        assert ns["_curseforge_download_url"]("K", 777, {"id": 14, "downloadUrl": "https://direct"}) == "https://direct"

    # 必需前置递归 + 循环依赖 + 可选依赖忽略
    files_by_mod = {
        200: {"id": 2001, "fileName": "dep200.jar", "downloadUrl": "https://cf/dep200",
              "gameVersions": ["1.21.1", "Fabric"],
              "dependencies": [{"modId": 400, "relationType": 3}]},
        400: {"id": 4001, "fileName": "dep400.jar", "downloadUrl": "https://cf/dep400",
              "gameVersions": ["1.21.1", "Fabric"],
              "dependencies": [{"modId": 200, "relationType": 3}, {"modId": 100, "relationType": 3}]},
    }
    looked = []
    downloads = []

    def fake_get_file(api_key, mod_id, game_version, project_type, loader):
        looked.append((mod_id, project_type, loader))
        return files_by_mod.get(mod_id)

    def fake_dl(url, target_dir, filename, skip_if_exists=False):
        downloads.append((filename, url, skip_if_exists))
        write_file(os.path.join(target_dir, filename), b"cf")
        return os.path.join(target_dir, filename)

    root_file = {
        "id": 1001, "fileName": "root.jar", "downloadUrl": "https://cf/root",
        "gameVersions": ["1.21.1", "Fabric"],
        "dependencies": [
            {"modId": 200, "relationType": 3},
            {"modId": 300, "relationType": 2},
            {"modId": 200, "relationType": 3},
        ],
    }
    mods_dir = os.path.join(TMP, "mods")
    with mock.patch.dict(ns, {"_get_curseforge_mod_file": fake_get_file,
                              "_download_file_to": fake_dl}):
        ns["_install_curseforge_dependencies"]("K", root_file, "1.21.1", "fabric",
                                               {100}, mods_dir)
    assert [d[0] for d in downloads] == ["dep400.jar", "dep200.jar"], downloads
    assert [d[2] for d in downloads] == [True, True]
    assert all(d[1].startswith("https://cf/") for d in downloads)
    assert 300 not in [x[0] for x in looked]  # 可选依赖不装
    assert [x[0] for x in looked].count(200) == 1  # 循环 + 重复不重复处理
    print("[PASS] CurseForge file selection / URL fallback / required deps")


def test_curseforge_download_integration():
    with open(ns["CONFIG_PATH"], "w", encoding="utf-8") as f:
        json.dump({"curseforge_api_key": "TESTKEY"}, f)
    root_file = {
        "id": 21, "fileName": "cfroot.jar", "downloadUrl": "https://cf/cfroot.jar",
        "gameVersions": ["1.21.1", "Fabric"],
        "dependencies": [{"modId": 1002, "relationType": 3}, {"modId": 1003, "relationType": 2}],
    }
    dep_file = {
        "id": 22, "fileName": "cfdep.jar", "downloadUrl": "https://cf/cfdep.jar",
        "gameVersions": ["1.21.1", "Fabric"],
        "dependencies": [{"modId": 1001, "relationType": 3}],
    }
    looked = []

    def fake_get_file(api_key, mod_id, game_version, project_type, loader):
        assert api_key == "TESTKEY"
        looked.append(mod_id)
        return {1001: root_file, 1002: dep_file}.get(mod_id)

    downloads = []

    def fake_dl(url, target_dir, filename, skip_if_exists=False):
        downloads.append((filename, target_dir, skip_if_exists))
        write_file(os.path.join(target_dir, filename), b"cf")
        return os.path.join(target_dir, filename)

    ns["resource_source_var"].set("CurseForge")
    ns["resource_type_var"].set("mod")
    ns["resource_version_entry"].delete(0, tk.END)
    ns["resource_version_entry"].insert(0, "1.21.1")
    ns["resource_loader_var"].set("fabric")
    ns["result_listbox"].delete(0, tk.END)
    ns["search_results"].clear()
    ns["result_listbox"].insert(tk.END, "CFRoot")
    ns["search_results"].append({"project_id": 1001, "title": "CFRoot", "source": "curseforge"})
    ns["result_listbox"].selection_set(0)
    ns["download_item_btn"].config(state=tk.NORMAL)
    clear_log()
    with mock.patch.dict(ns, {"_get_curseforge_mod_file": fake_get_file,
                              "_download_file_to": fake_dl}):
        ns["download_modrinth_item"]()
        wait_for(lambda: len(downloads) >= 2 and state_of(ns["download_item_btn"]) == "normal",
                 what="CF download integration")
    pump(0.05)
    assert [d[0] for d in downloads] == ["cfdep.jar", "cfroot.jar"], downloads
    assert [d[2] for d in downloads] == [True, False]
    assert all(d[1] == os.path.join(TMP, "mods") for d in downloads)
    assert looked == [1001, 1002]
    assert "发现必需前置" in log_text()
    ns["resource_source_var"].set("Modrinth")
    print("[PASS] CurseForge end-to-end download with required dependency")


def _all_text_widget_contents(widget):
    found = []
    for child in widget.winfo_children():
        if isinstance(child, tk.Text):
            found.append(child.get("1.0", tk.END))
        found.extend(_all_text_widget_contents(child))
    return found


def test_jvm_args_and_crash_helpers():
    args = ns["build_jvm_arguments"]("6", True)
    assert args[:2] == ["-Xmx6G", "-Xms1G"]
    assert "-XX:+UseG1GC" in args and "-XX:+UnlockExperimentalVMOptions" in args
    assert ns["build_jvm_arguments"]("4", False) == ["-Xmx4G", "-Xms1G"]
    assert ns["build_jvm_arguments"]("bad", True)[0] == "-Xmx4G"

    old_dir = ns["MC_DIR"]
    game_dir = os.path.join(TMP, "crash_helper_game")
    crash_dir = os.path.join(game_dir, "crash-reports")
    os.makedirs(crash_dir, exist_ok=True)
    try:
        ns["MC_DIR"] = game_dir
        old_file = os.path.join(crash_dir, "crash-old.txt")
        write_file(old_file, b"old crash")
        old_time = time.time() - 3600
        os.utime(old_file, (old_time, old_time))
        start = time.time()
        assert ns["_find_latest_crash_artifact"](start) == (None, None)

        new_file = os.path.join(crash_dir, "crash-new.txt")
        write_file(new_file, "java.lang.RuntimeException: 中文崩溃测试\n".encode("utf-8"))
        assert ns["_find_latest_crash_artifact"](start)[0] == new_file

        hs_file = os.path.join(game_dir, "hs_err_pid1234.log")
        write_file(hs_file, b"# SIGSEGV test hs_err\n")
        os.utime(hs_file, (start + 2, start + 2))
        assert ns["_find_latest_crash_artifact"](start) == (hs_file, "JVM 致命错误日志")

        crash = ns["_collect_crash_report"](start, 3, ["stdout tail"])
        assert crash["kind"] == "JVM 致命错误日志"
        assert "SIGSEGV test" in crash["text"]
        assert crash["source_path"] == hs_file
        assert crash["saved_path"] and os.path.exists(crash["saved_path"])
        assert "SIGSEGV test" in open(crash["saved_path"], encoding="utf-8").read()

        # 没有崩溃报告时回退到最近输出
        os.remove(hs_file)
        os.remove(new_file)
        crash2 = ns["_collect_crash_report"](start, 2, ["line-alpha", "line-beta"])
        assert crash2["source_path"] is None and crash2["kind"] == "游戏输出"
        assert "line-alpha" in crash2["text"] and "line-beta" in crash2["text"]

        # 崩溃日志窗口内容
        ns["show_crash_dialog"]({**crash2, "text": "DIALOG_MARKER\n" + crash2["text"]})
        root.update_idletasks()
        win = ns["crash_window"]
        assert win is not None and win.winfo_exists()
        assert any("DIALOG_MARKER" in t for t in _all_text_widget_contents(win))
        win.destroy()
        ns["crash_window"] = None
        root.update_idletasks()
    finally:
        ns["MC_DIR"] = old_dir
        ns["refresh_version_combo"]()
    print("[PASS] JVM args + crash artifact lookup / fallback / saved copy / dialog")


def test_launch_crash_monitor_integration():
    ml = ns["minecraft_launcher_lib"]
    old_dir = ns["MC_DIR"]
    game_dir = os.path.join(TMP, "launch_sim_game")
    os.makedirs(game_dir, exist_ok=True)
    crash_script = (
        "import os\n"
        "print('fake game stdout line', flush=True)\n"
        "os.makedirs('crash-reports', exist_ok=True)\n"
        "with open(os.path.join('crash-reports', 'crash-sim.txt'), 'w', encoding='utf-8') as f:\n"
        "    f.write('java.lang.RuntimeException: simulated crash boom\\n'\n"
        "            '\\tat net.minecraft.Test.main(Test.java:1)\\n')\n"
        "raise SystemExit(3)\n"
    )
    normal_script = "print('normal exit marker', flush=True)\n"
    sleep_script = "import time\nprint('sleepy started', flush=True)\ntime.sleep(30)\n"
    holder = {"code": crash_script, "options": None}

    def fake_install(version, directory, callback=None):
        return None

    def fake_cmd(version, directory, options):
        holder["options"] = dict(options)
        return [sys.executable, "-c", holder["code"]]

    def prep(memory="4", perf=True):
        ns["name_entry"].delete(0, tk.END)
        ns["name_entry"].insert(0, "Tester")
        ns["version_var"].set("1.21.1-Fabric 0.20.1")
        ns["memory_var"].set(memory)
        ns["perf_opt_var"].set(perf)
        ns["launch_btn"].config(state=tk.NORMAL)
        ns["cancel_btn"].config(state=tk.DISABLED)
        ns["current_proc"] = None
        ns["cancel_flag"] = False

    dialogs = []
    priority_calls = []
    try:
        ns["MC_DIR"] = game_dir
        with mock.patch.object(ml.install, "install_minecraft_version", new=fake_install), \
             mock.patch.object(ml.command, "get_minecraft_command", new=fake_cmd), \
             mock.patch.dict(ns, {
                 "show_crash_dialog": lambda crash: dialogs.append(crash),
                 "_set_game_process_priority": lambda pid: priority_calls.append(pid) or True,
             }):
            # 1) 模拟崩溃
            holder["code"] = crash_script
            prep("6", True)
            clear_log()
            ns["launch"]()
            assert state_of(ns["launch_btn"]) == "disabled"
            wait_for(lambda: dialogs and state_of(ns["launch_btn"]) == "normal",
                     timeout=15, what="simulated game crash")
            pump(0.15)
            jvm = holder["options"]["jvmArguments"]
            assert "-Xmx6G" in jvm and "-XX:+UseG1GC" in jvm
            assert priority_calls, "性能模式应尝试提高进程优先级"
            assert len(dialogs) == 1
            crash = dialogs[0]
            assert crash["returncode"] == 3
            assert "simulated crash boom" in crash["text"]
            assert crash["saved_path"] and os.path.exists(crash["saved_path"])
            assert "simulated crash boom" in open(crash["saved_path"], encoding="utf-8").read()
            text = log_text()
            assert "游戏进程已启动，开始持续监测" in text
            assert "fake game stdout line" in text
            assert "游戏退出，返回码 3" in text
            assert "检测到游戏崩溃" in text
            assert "崩溃" in ns["game_status_label"].cget("text")

            # 2) 正常退出且关闭性能优化：不应弹出崩溃窗口，也不应加 GC 参数/提优先级
            dialogs.clear()
            priority_calls.clear()
            holder["options"] = None
            holder["code"] = normal_script
            prep("2", False)
            clear_log()
            ns["launch"]()
            wait_for(lambda: state_of(ns["launch_btn"]) == "normal"
                     and "已正常退出" in ns["game_status_label"].cget("text"),
                     timeout=15, what="simulated normal exit")
            pump(0.1)
            assert dialogs == []
            assert holder["options"]["jvmArguments"] == ["-Xmx2G", "-Xms1G"]
            assert priority_calls == []
            assert "normal exit marker" in log_text()

            # 3) 取消运行中的游戏：不应当作崩溃
            dialogs.clear()
            priority_calls.clear()
            holder["code"] = sleep_script
            prep("4", True)
            clear_log()
            ns["launch"]()
            wait_for(lambda: ns["current_proc"] is not None
                     and state_of(ns["cancel_btn"]) == "normal",
                     timeout=12, what="game process running")
            ns["cancel_launch"]()
            wait_for(lambda: state_of(ns["launch_btn"]) == "normal"
                     and "已取消" in ns["game_status_label"].cget("text"),
                     timeout=15, what="cancelled game")
            pump(0.1)
            assert dialogs == []
            assert "已取消（游戏进程被终止）" in log_text()
    finally:
        ns["MC_DIR"] = old_dir
        ns["current_proc"] = None
        ns["refresh_version_combo"]()
    print("[PASS] launch monitor: crash dialog capture / normal exit / cancel")


def main():
    tests = [
        test_model_helpers,
        test_download_file_helper,
        test_saves_and_version_refresh,
        test_modrinth_dependencies,
        test_modrinth_search_pagination,
        test_modrinth_chinese_hit_still_pinned,
        test_count_label_with_extra_chinese_hits,
        test_staged_download_progress,
        test_datapack_save_target,
        test_curseforge_search_pagination,
        test_curseforge_file_selection_and_dependencies,
        test_curseforge_download_integration,
        test_jvm_args_and_crash_helpers,
        test_launch_crash_monitor_integration,
    ]
    for t in tests:
        t()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            root.destroy()
        except Exception:
            pass
        shutil.rmtree(TMP, ignore_errors=True)
