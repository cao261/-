# -*- coding: utf-8 -*-
"""headless 浏览器的**回退链**：系统 Edge/Chrome → Playwright 自带的 Chromium。

**为什么需要（2026-11-17 实测）**

本机（设备 30461）的系统 Edge 157 **headless 模式直接不输出任何东西**：

    msedge.exe --headless=new --disable-gpu --no-sandbox --dump-dom 平凡.html
    → stdout 长度 0，连 --user-data-dir 目录都建不出来（进程根本没启动）

（连版本目录里的 `157.0.4341.60\\msedge.exe` 也一样。）

后果很严重：**5 个渲染护栏集体失效** ——
`_test_desktop_bilingual_render.py` / `_test_desktop_ink_render.py` /
`_test_tablet_bilingual_render.py` / `_test_tablet_region_render.py` /
`_test_tablet_pdf_layout.py`
全都报「没拿到探针结果（DOM 长度 0）」→ 它们保护的
「对照模式真的左右分栏」「手写笔迹真的画出来」「圈选区域真的换算成坐标」…
**全都测不了了**（护栏失效 = 改坏了也没人知道，AGENTS §4.16 同型复发）。

而 **Playwright 自带的 Chromium 是好的**（`%LOCALAPPDATA%\\ms-playwright\\chromium-*`）。

→ 所以这里的策略是：**系统浏览器优先**（对方设备 25353 上它一直好用，
  行为完全不变），**拿不到输出就回退**到 Playwright 的 Chromium。
  两个都没有 → 抛错（护栏必须红，不许静默跳过）。

⚠ 回退**不依赖 playwright 这个 pip 包**（只用它的浏览器缓存目录）：
   对方设备上没装 playwright 时，回退自动失效 → 行为跟今天完全一样。

**第三条回退：CDP（2026-11-27 加，设备 25353 实测）**
   本机（25353）的系统 Edge 158 是**新版本**，`--headless --dump-dom`
   **stdout 恒为 0**：进程起得来（连 `--user-data-dir` 都写出了 lockfile），
   就是不往 stdout 吐 DOM —— 7 种参数组合（`--headless=new` / `--headless` /
   `--headless=old` × 带不带 `--user-data-dir` / `--no-first-run` …）全试过，
   全部 rc=0 且输出为空。
   → 9 个渲染护栏（`_test_*_render.py` / `_test_readpos_resume.py` …）集体失效。
   → 改走 **CDP（Chrome DevTools 协议）**：起浏览器 + `--remote-debugging-port=0`
   → 读 `DevToolsActivePort` 拿端口 → WebSocket 连上 → `Page.navigate`
   → `Runtime.evaluate` 取 `document.documentElement.outerHTML`。
   实测本机 Edge 158 **可用**（2.2s，JS 执行过的 DOM 一字不差）。
   ⚠ CDP 这条依赖 `websocket-client`（本机已装）；**没装就跳过这条回退**，
     不会让情况变坏（前面的 exe+flag 组合照旧试）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

# 系统浏览器候选（跟各探针脚本里原有的 EDGE_CANDIDATES 一致）
SYSTEM_BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def find_system_browser() -> str | None:
    """第一个存在的系统 Edge/Chrome（找不到就 None）。"""
    for p in SYSTEM_BROWSERS:
        if Path(p).is_file():
            return p
    for name in ("msedge", "chrome"):
        from shutil import which
        got = which(name)
        if got:
            return got
    return None


def find_playwright_chromium() -> str | None:
    """Playwright 下载的 Chromium（不依赖 playwright 这个 pip 包）。

    只扫浏览器缓存目录：
      %PLAYWRIGHT_BROWSERS_PATH% / %LOCALAPPDATA%\\ms-playwright /
      ~/AppData/Local/ms-playwright
    """
    roots: list[Path] = []
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env:
        roots.append(Path(env))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "ms-playwright")
    roots.append(Path.home() / "AppData" / "Local" / "ms-playwright")
    roots.append(Path.home() / ".cache" / "ms-playwright")

    rels = (
        "chrome-win64/chrome.exe",
        "chrome-win/chrome.exe",
        "chrome-headless-shell-win64/chrome-headless-shell.exe",
        "chrome-linux/chrome",
        "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    )
    for root in roots:
        if not root.is_dir():
            continue
        # 版本号大的优先（chromium-1228 > chromium-1223）
        for d in sorted(root.glob("chromium*"), key=lambda p: p.name, reverse=True):
            for rel in rels:
                p = d / rel
                if p.is_file():
                    return str(p)
    return None


_WORKING_PAIR: tuple[str, str] | None = None
_WORKING_CDP_EXE: str | None = None


# ---------------------------------------------------------------------------
# 第三条回退：CDP（DevTools 协议）取 DOM
# ---------------------------------------------------------------------------

def _wait_devtools_port(user_data_dir: Path, timeout: float = 30.0) -> int | None:
    """等 Edge 把实际调试端口写进 `DevToolsActivePort`（用端口 0 让它自己挑，避免撞端口）。"""
    f = user_data_dir / "DevToolsActivePort"
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if f.is_file():
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
                if lines and lines[0].strip().isdigit():
                    return int(lines[0].strip())
        except OSError:
            pass
        time.sleep(0.2)
    return None


def _cdp_dump_dom(html_path: Path, *, exe: str, window_size: str = "1400,1000",
                  virtual_time_budget: int = 3000, timeout: int = 120) -> str:
    """用 CDP 驱动浏览器渲染并取回最终 DOM 文本。

    与 `--dump-dom` 的产物等价（都是渲染后的 `outerHTML` 序列化），
    差别只在驱动方式 —— 新版 Edge 的 `--dump-dom` 不吐输出，CDP 照常可用。
    """
    import websocket  # websocket-client（缺了就让调用方跳过这条回退）

    udd = Path(tempfile.mkdtemp(prefix="mb_cdp_"))
    cmd = [
        exe, "--headless=new", "--disable-gpu", "--no-sandbox",
        "--remote-debugging-port=0", f"--user-data-dir={udd}",
        "--no-first-run", "--no-default-browser-check", "--disable-extensions",
        f"--window-size={window_size}",
        "about:blank",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        port = _wait_devtools_port(udd, timeout=min(float(timeout), 30.0))
        if not port:
            raise RuntimeError("DevToolsActivePort 没出现（浏览器没开 CDP 端口）")

        ws_url = None
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                raw = urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/list", timeout=8).read()
                tabs = json.loads(raw.decode("utf-8", "replace"))
                pages = [t for t in tabs if t.get("type") == "page"]
                if pages:
                    ws_url = pages[0].get("webSocketDebuggerUrl")
                    break
            except Exception:
                pass
            time.sleep(0.3)
        if not ws_url:
            raise RuntimeError("拿不到 page 的 webSocketDebuggerUrl")

        ws = websocket.create_connection(ws_url, timeout=timeout)
        seq = [0]
        buf: list[dict] = []

        def _cmd(method: str, params: dict | None = None) -> dict:
            seq[0] += 1
            i = seq[0]
            ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
            while True:
                msg = buf.pop(0) if buf else json.loads(ws.recv())
                if msg.get("id") == i:
                    if "error" in msg:
                        raise RuntimeError(f"{method} 报错: {msg['error']}")
                    return msg.get("result") or {}
                # 事件类消息留着（等事件的逻辑要从这里取）

        def _wait_event(method: str, wait_s: float) -> bool:
            t0 = time.time()
            while time.time() - t0 < wait_s:
                for m in list(buf):
                    if m.get("method") == method:
                        buf.remove(m)
                        return True
                try:
                    ws.settimeout(max(0.3, wait_s - (time.time() - t0)))
                    buf.append(json.loads(ws.recv()))
                except Exception:
                    pass
            return False

        _cmd("Page.enable")
        _cmd("Runtime.enable")
        _cmd("Page.navigate", {"url": html_path.resolve().as_uri()})

        # `--virtual-time-budget` 的语义是「快进页面的虚拟时钟」，
        # 页面里的 setTimeout 才能立刻跑完。CDP 下没有这个命令行开关，
        # 用 Emulation.setVirtualTimePolicy 拿到等价行为（探针是 async 的，
        # 全靠 await sleep(ms) 才推进，不快进就永远等不到结果）。
        budget_ms = max(0, int(virtual_time_budget))
        if budget_ms:
            _wait_event("Page.loadEventFired", wait_s=min(budget_ms / 1000.0, 10.0))
            try:
                _cmd("Emulation.setVirtualTimePolicy", {
                    "policy": "advance",
                    "budget": budget_ms,
                    "waitForNavigation": False,
                    "maxVirtualTimeTaskStarvationCount": 100,
                })
            except Exception:
                pass
            _wait_event("Emulation.virtualTimeBudgetExpired", wait_s=20.0)
        else:
            _wait_event("Page.loadEventFired", wait_s=10.0)
        time.sleep(0.2)

        out = _cmd("Runtime.evaluate", {
            "expression": "document.documentElement.outerHTML",
            "returnByValue": True})
        dom = (out.get("result") or {}).get("value") or ""
        if not dom.strip():
            raise RuntimeError("CDP 取回的 DOM 是空的")
        return dom
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(udd, ignore_errors=True)


def _has_websocket_client() -> bool:
    """CDP 回退需要 websocket-client；没装就安静地跳过这条回退。"""
    try:
        import websocket  # noqa: F401
    except Exception:
        return False
    return True


def dump_dom(html_path: Path, *, browser: str | None = None,
             window_size: str = "1400,1000", virtual_time_budget: int = 3000,
             timeout: int = 120) -> str:
    """把一个本地 HTML 用 headless 浏览器渲染，取回最终 DOM 文本。

    优先使用缓存的可用 `(exe, flag)` 组合；若无缓存，依次尝试：
    Playwright Chromium（专为 headless 优化，无系统 Edge 16s 卡顿）→ 系统浏览器。
    **返回空字符串视为失败**，继续试下一个；
    全都吐不出东西时再走 **CDP**（新版 Edge 的 `--dump-dom` 不吐输出时的兜底）；
    真的一条路都走不通才抛错。
    """
    global _WORKING_PAIR, _WORKING_CDP_EXE
    html_path = Path(html_path)
    uri = html_path.resolve().as_uri()
    candidates: list[str] = []
    if browser:
        candidates.append(browser)
    pw = find_playwright_chromium()
    if pw and pw not in candidates:
        candidates.append(pw)
    sys_b = find_system_browser()
    if sys_b and sys_b not in candidates:
        candidates.append(sys_b)

    if not candidates:
        raise RuntimeError(
            "找不到可用的 headless 浏览器（系统 Edge/Chrome 与 Playwright Chromium 都没有）")

    pairs: list[tuple[str, str]] = []
    if _WORKING_PAIR is not None and _WORKING_PAIR[0] in candidates:
        pairs.append(_WORKING_PAIR)
    for exe in candidates:
        # ⚠ `--headless=new` 与 `--headless` 都试：
        #   新版 Edge/Chrome 与 Playwright Chromium 上 `--headless=new` 更稳更快，
        #   旧版 Chromium <112 才需要 `--headless`。
        for headless_flag in ("--headless=new", "--headless"):
            pair = (exe, headless_flag)
            if pair not in pairs:
                pairs.append(pair)

    tried: list[str] = []
    for exe, headless_flag in pairs:
        cmd = [
            exe, headless_flag, "--disable-gpu", "--no-sandbox",
            f"--window-size={window_size}",
            f"--virtual-time-budget={virtual_time_budget}",
            "--dump-dom", uri,
        ]
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            tried.append(f"{exe} {headless_flag}: 超时")
            continue
        except Exception as e:                      # 启动失败等
            tried.append(f"{exe} {headless_flag}: {e}")
            continue
        dom = p.stdout.decode("utf-8", errors="replace")
        if dom.strip():
            _WORKING_PAIR = (exe, headless_flag)
            return dom
        tried.append(f"{exe} {headless_flag}: 无输出")

    # ---- 第三条回退：CDP（新版 Edge 的 --dump-dom 吐不出东西时）----
    if _has_websocket_client():
        cdp_candidates = list(dict.fromkeys(candidates))
        if _WORKING_CDP_EXE and _WORKING_CDP_EXE in cdp_candidates:
            cdp_candidates.remove(_WORKING_CDP_EXE)
            cdp_candidates.insert(0, _WORKING_CDP_EXE)   # 上次跑通的排第一
        for exe in cdp_candidates:
            try:
                dom = _cdp_dump_dom(html_path, exe=exe,
                                    window_size=window_size,
                                    virtual_time_budget=virtual_time_budget,
                                    timeout=timeout)
                _WORKING_CDP_EXE = exe
                return dom
            except Exception as e:
                tried.append(f"{exe} [CDP]: {e}")
    else:
        tried.append("[CDP]: 没装 websocket-client，跳过这条回退")

    raise RuntimeError("headless 浏览器都没吐出 DOM：" + "；".join(tried))


def find_browser() -> str | None:
    """优先 Playwright Chromium（稳且快）；缺失时回退系统 Edge/Chrome。

    ⚠ 对方设备 25353 没装 playwright 时 `find_playwright_chromium()` 返回 None，
      自动落回系统浏览器，两边都能用且不静默跳过护栏。
    """
    return find_playwright_chromium() or find_system_browser()
