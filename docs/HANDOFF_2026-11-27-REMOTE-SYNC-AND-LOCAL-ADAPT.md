# 交接文档 · 2026-11-27 同步远端 8 笔提交 + 25353 本机适配

> 这份文档给**另一台设备（30461）**的 agent 看，也给以后接手的 agent 看。
> 状态：改动在**本机（25353）**改完并验证；**未推 GitHub**（推之前先看 §6）。

---

## 0. 一句话

用户：「检验远端有没有新的提交，然后同步所有新的提交，合并一下和本机适配一下。」

远端确实有 **8 笔新提交**（一次大重构：前端拆 ES 模块 + 后端抽 `routers/`/`services/`/`core/`），
本机**干净快进**合并（无冲突）；合并后做**四项本机适配**，
并把本机失效的 **9 个渲染护栏**修好（**headless Edge 在本机吐不出 DOM** → 加 CDP 回退）。

---

## 1. 远端同步了什么（`965e4b9..0e74e45`，8 笔）

| 提交 | 内容 |
|---|---|
| `edd6b08` | 全代码库审计落地：P0 5 项 + P1 12 项（后端流水线 / 前端浮层 / 模型层 / 替换版排版） |
| `70c25ba` | 新增 2 套行为级护栏 + 真机脚本 + 对齐 5 个被波及的旧探针 |
| `94bbfdd` | 补修：「生成物当论文原文」判据收敛到 `app._is_replaced_output_pdf()`，三个扫描点全走它 |
| `dbaf16e` / `9639b0b` / `bcb5440` | 文档回填 + 真机脚本文案修正 |
| `0e74e45` | **前后端模块化拆分**：前端 19 个 ES 模块（`index.html` 12678 → 830 行）、后端 `routers/workbench.py` / `services/vault_index.py` / `core/{schemas,security}.py`、24 个 async 端点改回同步 `def`、SSE 加心跳、40 个探针搬家到 `tools/diag` + `tools/live` |

**合并方式**：`git merge --ff-only origin/main` —— 本机工作区干净、无独有提交，**零冲突快进**。
（远端改动已含 30461 那台的全部成果，**没有回退**，本地一行没丢。）

---

## 2. 本机（25353）适配了什么

### 2.1 渲染护栏全灭 → 加 CDP 第三条回退（**本轮最大的一件事**）

**症状**：合并后全量测试 **9 failed / 1850 passed**，
9 个失败全是同一个根因：

```
RuntimeError: headless 浏览器都没吐出 DOM：
C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe --headless=new: 无输出；
                                                    ... --headless: 无输出
```

**根因**：本机（25353）的系统 Edge 是 **158.0.4370.45**（新版本），
`--headless --dump-dom` **stdout 恒为 0** —— 实测 **7 种参数组合**
（`--headless=new` / `--headless` / `--headless=old` × 带不带
`--user-data-dir` / `--no-first-run` / `--no-default-browser-check`）
**全部 rc=0 且输出为空**；进程其实起来了（连 `--user-data-dir` 里都写出了 lockfile），
就是不往 stdout 吐 DOM。
回退链里本来有 Playwright Chromium，但本机 `ms-playwright/` 目录**只有 `.links`**（没下过浏览器）。

**修法**（`microbench/_headless_browser.py`）：加**第三条回退 —— CDP**
（Chrome DevTools 协议）：

```
--remote-debugging-port=0 → 读 DevToolsActivePort 拿端口 → WebSocket 连上
→ Page.navigate → Emulation.setVirtualTimePolicy(advance) → Runtime.evaluate(outerHTML)
```

⚠ **两个必须补齐的点**（少一个就不work）：
1. `--virtual-time-budget` **在 CDP 下没有对应开关** —— 它的语义是「快进页面的虚拟时钟」，
   探针全是 `await sleep(ms)`，不快进就永远等不到结果
   → 用 `Emulation.setVirtualTimePolicy {policy:"advance", budget:ms}` 还原；
2. CDP 的消息分「id 回应」和「method 事件」两类 —— 等事件的逻辑必须把事件**存进缓冲**，
   不能在等 id 时把它丢掉（丢了就永远等不到 `virtualTimeBudgetExpired`）。

**顺带把本机缺的补齐**：装了 `playwright` pip 包 + 下好 Chromium
（`PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright` 镜像下载，
默认源慢）。→ 本机现在与 30461 **三条路径齐备**：Playwright Chromium → 系统 Edge → CDP。
依赖 `websocket-client>=1.6` 已登记进 `requirements.txt` + `constraints.txt`。

**结果**：9 个渲染护栏 **全部复活**（`tests/test_pdf_layout_guardrails.py` 9 passed）。

### 2.2 构建脚本加「签名密钥闸门」（防呆）

`android/build_apk.ps1` 原逻辑是「`.jks` 不在 → 自动 `keytool -genkeypair` 生成一把」。
**本机（25353）没有 `.jks`** → 任何一次误跑都会产出一把**新证书**的 APK
→ 平板**无法覆盖安装** → 只能卸载重装 → **本地笔记/批注全丢**。

改成**先于一切构建动作**就检查：
- 缺 `.jks` 且没给 `-AllowNewKey` → **立刻 throw**（不再走到第 8 步签名才炸），
  报错里给三条出路：从备份拷回 / 显式 `-AllowNewKey` / `--no-apk` 只同步代码；
- 给了 `-AllowNewKey` → 才生成，并打醒目的红色警告。

**实测**（本机，无 `.jks`）：退出码 1、报错清晰、**`.jks` 没被生成** ✅。

### 2.3 AGENTS.md 的过期路径（**文档自己也会骗人**）

远端把 40 个探针搬到了 `tools/diag/`（33 个）+ `tools/live/`（7 个），
AGENTS.md 里还写着 `microbench/_live_ui_test.py` 这类旧路径 → 下一个 agent 照着敲会「文件不存在」。
已改 3 处，并在 §0/§3 补上「前端已拆 ES 模块」「工具在哪」两条定位信息。

### 2.4 新增真机探针 `tools/live/_live_frontend_modules_test.py`

前端刚被拆成 19 个 ES 模块 —— 接口 200、静态文件 200 **都证明不了浏览器真能加载**：
模块路径写错 → 404 → 页面空白但后端完全健康；模块顺序错 → 顶层引用未定义 → 整页 JS 崩。

这套用 CDP 驱动**真实 Edge** 打开 `http://127.0.0.1:5000/`，盯五件事：
JS 异常 / console.error / 资源 404 / ES 模块与样式表是否真的加载 / 看板四格是不是真数字。

**实测全过**：19 个模块资源 + 5 个样式表全部加载、**零 JS 异常、零 404**、
看板 **27 / 136 / 24 / 3**（与 `/api/stats` 一致），截图存 `logs/_live_frontend_modules.png`。

---

## 3. 验证结果（本机 25353）

| 项 | 结果 |
|---|---|
| 合并 | `965e4b9..0e74e45` **干净快进**，零冲突，本地改动零丢失 |
| 服务 | 重启后 `GET /api/health` → **HTTP 200**（`llm_configured:true` / `sync_configured:true`） |
| 静态资源 | `/static/desktop/js/main.js`、`styles/00-tokens.css`、`js/reader/pdf-reader.js` 等 **全 200** |
| API | `/api/stats`（27/136/24/3）、`/api/vault/literature`、`/api/sync/status`（指向本机坚果云）、`/api/vault/search`、`/api/paper/list_vault_pdfs`（**25 篇** = 27 篇排除 2 篇替换版生成物，P0 修复生效）**全 200** |
| 渲染护栏 | 合并后 **9 failed** → 加 CDP 回退 → **9 passed** ✅ |
| 全量测试 | 合并后基线 **1850 passed / 9 failed / 9 skipped**（总数 1868，与远端一致）；
  适配后复跑见 §6 |
| 真机前端 | `tools/live/_live_frontend_modules_test.py` **全过**（截图留证） |

---

## 4. ⚠ 平板 / APK：**本机不能碰**（务必读）

- 本机（25353）**没有** `android/microbench-tablet.jks`（被 `.gitignore` 排除），
  **不要**在这台机器上跑 `android/build_apk.ps1` → 见 §2.2 的闸门。
- 本轮远端**改了平板端源码**（`static/tablet/app.js`：段落译文从导出版种子回落、
  PDF blob 落本地缓存；`MainActivity.java`：Toast 改回 UI 线程）→
  **要生效必须在 30461 那台（有 `.jks`）重打 APK**。
- 本机**没有**仓库根的 `MicroBench_平板工作台.html` / `.apk` →
  `tests/test_apk_delivery.py` 在本机是 **skip**（不是绿）。
- 本机**没有**任何自动调度会跑 `auto_sync.py`
  （注册表 Run / 启动文件夹 / 计划任务全查过，**都没有**）——
  AGENTS.md 里「每 2 小时自动同步」在这台机器上**并未启用**。

---

## 5. 本轮**没有**做的（明确留白）

1. **没有推 GitHub**（见 §6）。
2. **没有重打 APK / 离线阅读版 HTML**（本机无 `.jks`，且不该在这台打）。
3. **没有清理** `microbench/` 下的历史探针（远端文档已列为留白项）。
4. **没有改** `EXTRACTOR_VERSION`（仍是 5）、**没有动** `BLOCK_TRANSLATION_VERSION`
   → 另一台设备的段落快照不受影响。
5. **没有改** `01_Literature/` 下任何路径/文件名（红线）。

---

## 6. 交接与同步

- 本轮改动**在本机（25353）**，**尚未推 GitHub**。
- 推送前先跑：`python -m pytest tests -q`（仓库根 `pytest.ini` 已默认排除 slow）。
- 推的时候按 AGENTS.md §2.7：**先清代理**再推
  （`$env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; git -c http.proxy= -c https.proxy= push`）。
- 推完把 commit 号回填到 `AGENTS.md` §7「关键 commit 索引」。
- **平板端那台**：25353 上**不要**重打 APK（见 §4）。

---

## 7. 本轮关键文件清单

| 文件 | 改了什么 |
|---|---|
| `microbench/_headless_browser.py` | **加 CDP 第三条回退**（`--dump-dom` 吐不出 DOM 时的兜底）+ 虚拟时间快进 |
| `android/build_apk.ps1` | **签名密钥闸门**（缺 `.jks` 默认拒绝，`-AllowNewKey` 才生成） |
| `tools/live/_live_frontend_modules_test.py` | **新增**：真机验证 ES 模块前端（JS 异常 / 404 / 看板数字 / 截图） |
| `requirements.txt` / `constraints.txt` | 加 `websocket-client`（CDP 回退依赖） |
| `AGENTS.md` | §0/§3 定位信息校正（旧路径 3 处）+ 坑记 **§4.148~4.151** |
