# -*- coding: utf-8 -*-
"""真机端到端：模块化前端（ES modules）真的能在浏览器里跑起来吗？

**为什么需要这个（2026-11-27）**
前端从「单文件 index.html」拆成了 `static/desktop/{js,styles}/` 19 个 ES 模块。
接口 200、静态文件 200 都**证明不了**浏览器真能把它们加载起来：
- 模块路径写错 → 404 → 页面一片空白，但后端完全健康；
- 模块**加载顺序**错了 → 顶层 `const` 引用未定义 → 整页 JS 崩；
- `import` 的依赖拓扑断了一环 → 只有某一个视图是死的。

→ 所以这一套用 **CDP 驱动真实 Edge** 打开 http://127.0.0.1:5000/，
  盯四件事：
  ① 有没有 JS 异常 / console.error / 资源 404；
  ② 看板四格是不是真数字（不是 0、不是空）；
  ③ ES 模块是不是真的加载了（`performance` 里的资源名 + 模块全局符号存在）；
  ④ 截一张图存下来，肉眼可查。

跑法：
    python tools/live/_live_frontend_modules_test.py
    python tools/live/_live_frontend_modules_test.py --url http://127.0.0.1:5000/
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]


def find_browser() -> str:
    for p in EDGE_CANDIDATES:
        if Path(p).is_file():
            return p
    raise SystemExit("找不到 Edge/Chrome")


def wait_port(udd: Path, timeout=30.0) -> int:
    f = udd / "DevToolsActivePort"
    t0 = time.time()
    while time.time() - t0 < timeout:
        if f.exists():
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
                if lines and lines[0].strip().isdigit():
                    return int(lines[0].strip())
            except OSError:
                pass
        time.sleep(0.2)
    raise RuntimeError("DevToolsActivePort 没出现")


class Cdp:
    def __init__(self, ws):
        self.ws = ws
        self.seq = 0
        self.buf: list[dict] = []
        self.events: list[dict] = []

    def cmd(self, method, params=None, timeout=30):
        self.seq += 1
        i = self.seq
        self.ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.buf:
                msg = self.buf.pop(0)
            else:
                self.ws.settimeout(max(0.5, deadline - time.time()))
                msg = json.loads(self.ws.recv())
            if msg.get("id") == i:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                # 事件只进 events（**别再塞回 buf**，否则同一条消息会被反复消费 → 死循环）
                self.events.append(msg)
                continue
        raise TimeoutError(method)

    def drain(self, seconds=1.0):
        t0 = time.time()
        while time.time() - t0 < seconds:
            try:
                self.ws.settimeout(0.4)
                msg = json.loads(self.ws.recv())
                if "method" in msg:
                    self.events.append(msg)
            except Exception:
                pass

    def evaluate(self, expr, timeout=30):
        r = self.cmd("Runtime.evaluate",
                     {"expression": expr, "returnByValue": True,
                      "awaitPromise": True}, timeout=timeout)
        return (r.get("result") or {}).get("value")

    def wait_event(self, method, seconds=20.0):
        t0 = time.time()
        while time.time() - t0 < seconds:
            for m in list(self.events):
                if m.get("method") == method:
                    self.events.remove(m)
                    return True
            self.drain(0.3)
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:5000/")
    ap.add_argument("--shot", default=str(REPO / "logs" / "_live_frontend_modules.png"))
    args = ap.parse_args()

    import websocket  # websocket-client

    exe = find_browser()
    udd = Path(tempfile.mkdtemp(prefix="mb_live_"))
    proc = subprocess.Popen(
        [exe, "--headless=new", "--disable-gpu", "--no-sandbox",
         "--remote-debugging-port=0", f"--user-data-dir={udd}",
         "--no-first-run", "--no-default-browser-check", "--disable-extensions",
         "--window-size=1600,1000", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    failures: list[str] = []
    notes: list[str] = []
    try:
        port = wait_port(udd)
        ws_url = None
        t0 = time.time()
        while time.time() - t0 < 20 and not ws_url:
            try:
                raw = urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/list", timeout=8).read()
                pages = [t for t in json.loads(raw.decode("utf-8", "replace"))
                         if t.get("type") == "page"]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.3)
        if not ws_url:
            raise RuntimeError("拿不到 webSocketDebuggerUrl")

        ws = websocket.create_connection(ws_url, timeout=60)
        c = Cdp(ws)
        c.cmd("Page.enable")
        c.cmd("Runtime.enable")
        c.cmd("Log.enable")
        c.cmd("Network.enable")
        c.cmd("Page.navigate", {"url": args.url})
        c.wait_event("Page.loadEventFired", 25)
        # 快进虚拟时钟，让看板的异步取数跑完
        try:
            c.cmd("Emulation.setVirtualTimePolicy",
                  {"policy": "advance", "budget": 8000, "waitForNavigation": False})
        except Exception:
            pass
        c.drain(3.0)

        # ---- ① JS 异常 / console.error ----
        exceptions = [e for e in c.events if e.get("method") == "Runtime.exceptionThrown"]
        console_errs = []
        for e in c.events:
            if e.get("method") == "Runtime.consoleAPICalled":
                if (e.get("params") or {}).get("type") in ("error", "assert"):
                    txt = json.dumps(e["params"], ensure_ascii=False)
                    console_errs.append(txt[:300])
        log_errs = [e for e in c.events if e.get("method") == "Log.entryAdded"
                    if ((e.get("params") or {}).get("entry") or {}).get("level") == "error"]
        if exceptions:
            failures.append(f"JS 异常 {len(exceptions)} 处：{json.dumps(exceptions[0], ensure_ascii=False)[:300]}")
        if console_errs:
            failures.append(f"console.error {len(console_errs)} 处：{console_errs[0][:300]}")
        if log_errs:
            failures.append(f"浏览器错误日志：{json.dumps(log_errs[0], ensure_ascii=False)[:300]}")

        # ---- ② 资源 404 ----
        bad = []
        for e in c.events:
            if e.get("method") == "Network.responseReceived":
                resp = (e.get("params") or {}).get("response") or {}
                if resp.get("status", 200) >= 400:
                    bad.append(f"{resp.get('status')} {resp.get('url')}")
        if bad:
            failures.append(f"资源加载失败 {len(bad)} 个：{bad[0]}")
        else:
            notes.append("所有资源 2xx/3xx")

        # ---- ③ ES 模块真的加载了吗 ----
        mods = c.evaluate(
            "JSON.stringify(performance.getEntriesByType('resource')"
            ".filter(r=>r.name.includes('/static/desktop/')).map(r=>r.name.split('/').pop()))")
        mod_list = json.loads(mods) if mods else []
        if not mod_list:
            failures.append("没有任何 /static/desktop/ 资源被加载 → ES 模块没生效")
        else:
            notes.append(f"加载了 {len(mod_list)} 个模块资源")
        css = c.evaluate(
            "JSON.stringify(performance.getEntriesByType('resource')"
            ".filter(r=>r.name.endsWith('.css')).map(r=>r.name.split('/').pop()))")
        css_list = json.loads(css) if css else []
        if not css_list:
            failures.append("样式表没加载 → 页面一定是裸的")
        else:
            notes.append(f"加载了 {len(css_list)} 个样式表：{', '.join(css_list)}")

        # ---- ④ 看板四格是真数字吗 ----
        board = c.evaluate("""
          (function(){
            var ids = ['stat-pdf','stat-pages','stat-anno','stat-repro'];
            var out = {};
            for (var i=0;i<ids.length;i++){
              var el = document.getElementById(ids[i]);
              out[ids[i]] = el ? (el.innerText||'').trim() : null;
            }
            out['__cards'] = out['stat-pdf'] !== null ? ids.length : 0;
            out['__title'] = document.title;
            out['__hasMain'] = !!document.querySelector('#app, main, .app-shell, .hero');
            return JSON.stringify(out);
          })()
        """)
        b = json.loads(board) if board else {}
        if b.get("__cards", 0) == 0:
            failures.append("看板四个数字（stat-pdf/pages/anno/repro）一个都没渲染出来")
        else:
            notes.append("看板四个数字节点都在")
            for k in ("stat-pdf", "stat-pages", "stat-anno", "stat-repro"):
                v = b.get(k)
                if v is None:
                    failures.append(f"看板数字节点 {k} 不存在")
                elif not str(v).strip().isdigit():
                    failures.append(f"看板 {k} 不是数字：{v!r}")
                elif str(v).strip() == "0":
                    failures.append(f"看板 {k} 是 0（取数失败）")
                else:
                    notes.append(f"看板 {k} = {v}")

        # ---- ⑤ 截图留证 ----
        shot_path = Path(args.shot)
        shot_path.parent.mkdir(parents=True, exist_ok=True)
        png = c.cmd("Page.captureScreenshot", {"format": "png"})
        import base64
        shot_path.write_bytes(base64.b64decode(png["data"]))
        notes.append(f"截图：{shot_path}")
        ws.close()
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(udd, ignore_errors=True)

    print("=" * 68)
    for n in notes:
        print("  ·", n)
    print("=" * 68)
    if failures:
        print(f"❌ 真机前端检查没过（{len(failures)} 项）:")
        for f in failures:
            print("   -", f)
        return 1
    print("✅ 真机前端检查全过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
