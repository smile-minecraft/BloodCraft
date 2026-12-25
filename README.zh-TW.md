# BloodCraft（`bloodcraft`）

[English](./README.md) | 繁體中文

**BloodCraft** 是以 [Blood](https://github.com/anomalyco/blood) 系統語言撰寫的零 GC、無頭（Headless）、高頻率 Minecraft 機器人引擎（`bloodcraft`），對外僅保留極薄一層 C11 ABI 邊界（`ffi-thin`），終端使用者完全不需安裝 Java、Node.js 或 Blood 工具鏈。

目前目標協定為 **Minecraft 26.1 / 26.2（protocol 775）**，整合了供 LLM 代理使用的原生 MCP Server、供強化學習策略使用的次毫秒 POSIX 共享記憶體控制介面（`bloodcraft-sdk`）、決定性封包錄製重播、純記憶體模擬世界、多機器人 Daemon 排程、雙服差分測試，以及無版權資產的雙層離屏渲染系統。

---

## 核心能力

### 1. 單一原生執行檔（`bloodcraft`）

終端使用者只需單一原生執行檔 `bloodcraft`，不依賴 JVM、Node.js Runtime 或 Blood 編譯器。

完整 CLI 指令與模式如下：

| 指令／旗標 | 用途 |
| --- | --- |
| `bloodcraft connect --host H [--port P] [--user U] [--auth offline\|microsoft] [--duration-s N] [--query x,y,z] [--walk-to x,y,z] [--shm NAME] [--json]` | 連線伺服器、查詢方塊狀態、尋路步行，或掛載即時 POSIX 共享記憶體策略通道（`--shm`）。 |
| `bloodcraft dig --host H --target x,y,z [--port P] [--user U] [--face N] [--tool NAME] [--efficiency N] [--stop-after N] [--abort-after N] [--duration-s N] [--json]` | 對真實伺服器進行挖掘預測與方塊破壞實測。 |
| `bloodcraft attack --host H [--entity ID] [--near x,y,z] [--port P] [--user U] [--weapon NAME] [--swings N] [--interval N] [--use-item N] [--duration-s N] [--json]` | 執行即時實體攻擊與物品使用測試。 |
| `bloodcraft particles --host H [--port P] [--user U] [--duration-s N] [--json]` | 擷取並聚類分析伺服器即時粒子。 |
| `bloodcraft survive --host H [--port P] [--user U] [--duration-s N] [--samples] [--json]` | 執行內建端到端生存鏈，可選配逐 tick CPU 週期取樣。 |
| `bloodcraft daemon [--socket PATH] [--max-bots N] [--render-plugin PATH] [--json]` | 透過僅限本機擁有者存取的 Unix Domain Socket 啟動多機器人控制 Daemon（上限 `60` 隻）。 |
| `bloodcraft mcp [--transport stdio\|sse] [--port P] [--max-bots N] [--allow-raw-packets] [--json]` | 啟動原生 MCP Server（`stdio` 或僅限 `127.0.0.1` 的 SSE，預設埠 `8765`，上限 `16` 隻）。 |
| `bloodcraft record --out PATH [--duration-s N] [--host H] [--port P] [--user U] [--json]` | 將原始連線封包與逐 tick 狀態雜湊寫入 `BCTR` v3 錄製檔。 |
| `bloodcraft replay --trace PATH [--verify-hash] [--json]` | 在虛擬時鐘上決定性重播 `BCTR` v3 錄製檔並逐 tick 驗證狀態雜湊。 |
| `bloodcraft diff-test --server-a HOST[:PORT] --server-b HOST[:PORT] --scenario FILE [--json]` | 同步對兩台伺服器執行相同劇本並比對每一步的狀態差異。 |
| `bloodcraft render-selftest --out PATH [--render-plugin PATH] [--assets-dir DIR] [--require-gpu] [--json]` | 使用 Tier 1 CPU DDA 或選配 Tier 2 Vulkan 外掛將內建自測場景輸出為 PNG。 |
| `bloodcraft login [--client-id ID] [--ca-file PEM] [--timeout-s N] [--json]` | 透過 Microsoft OAuth2 Device Code 驗證帳號並顯示角色名稱／UUID（不將任何憑證寫入磁碟）。 |
| `bloodcraft --version` / `--self-check` / `--shm-roundtrip <token>` / `shm-core ...` | 版本與 ABI 檢查、內部自測、SHM 跨行程壓測與 SDK 核心測試對端。 |

---

### 2. 雙腦 AI 架構

#### System 2：原生 MCP Server（`bloodcraft mcp`）

- 實作 MCP（`2025-06-18`，相容 `2025-03-26` 與 `2024-11-05`），`initialize` 回傳 `serverInfo.name = "bloodcraft"`，支援 `stdio` 與僅限本機迴路的 HTTP/SSE（`127.0.0.1:8765`）。
- 提供 **11 個分類共 23 個工具**（`tools/list` 預設只暴露 `lifecycle` 與 `observe`，可透過 `category` 或 `categories` 參數按需展開 `query`、`movement`、`build`、`item`、`combat`、`social`、`debug`、`policy`、`event`）。
- 支援透過 `bot_set_policy_mode` 熱切換控制權（`manual`／`assist`／`policy`）與 `bot_set_goal` 更新目標（`low`／`normal`／`high`），並在掛載 `--shm`／`shm` 通道時即時回報 `model_connected` 連線狀態。
- `bot_raw_packet` 預設關閉，須顯式傳入 `--allow-raw-packets` 才會啟用。

`stdio` MCP 用戶端設定範例：

```json
{
  "mcpServers": {
    "bloodcraft": {
      "command": "bloodcraft",
      "args": ["mcp", "--transport", "stdio", "--max-bots", "4"]
    }
  }
}
```

本機 `sse` 啟動與連線位址範例：

```sh
bloodcraft mcp --transport sse --port 8765 --max-bots 4
# 用戶端連線位址：http://127.0.0.1:8765/sse
```

#### System 1：次毫秒 POSIX 共享記憶體 + Python SDK（`bloodcraft-sdk`）

- **套件與介面**：透過 `pip install ./sdk/python` 或發布的 `dist/bloodcraft_sdk-<v>-py3-none-<platform>.whl` 安裝（`import bloodcraft_sdk`）。公開介面包含 `BloodCraftEnv`（`gymnasium.Env`，支援 `"live"` 與 `"train"` 模式）、`BloodCraftVectorEnv`、`ObservationView`、`Action` 與 `ShmChannel`。
- **零拷貝共享記憶體**：由 `libmcbot` 實作的雙向無鎖單一生產者／單一消費者（SPSC）環狀緩衝區，以 C11 acquire/release 排序（`152`-word `McObservationFrame`、`16`-word `McActionFrame`、`384`-byte `MCB2` 表頭）。Python 端以 `ShmChannel.attach_name(name)`（以 FNV-1a 64-bit 對應 `--shm NAME` 與 MCP `bot_spawn(..., shm=NAME)`）掛載，並透過 `numpy` 與 `torch` 提供零拷貝張量視圖（`tensor.data_ptr()` 直接指向映射槽位）。
- **20 Hz 真實觀測與動作回寫**：即時發布座標、朝向與速度、血量、飢餓度、維度、目標向量、最近 8 個實體（含玩家／敵對旗標）與 8 個粒子聚類，並將策略回寫的移動、視角增量、攻擊／使用／快捷欄動作直接送回真實 TCP 工作階段。
- **實測延遲與容錯特性**：
  - **20 Hz 往返延遲實測 p95 約 321 µs**（`make sdk-bench` 以 `< 1 ms` 作為閘門）。
  - **模型靜默容錯**：當 Python 端停止回應時，`bloodcraft` 會自動切回安全預設動作（`flags & 1`）、持續正常推進 tick 與回覆伺服器 `KeepAlive` 不斷線，並同步反映於 MCP `model_connected` 狀態。
  - **多機器人併發執行緒安全**：`ffi-thin` 採 per-slot handle-table 鎖定與執行緒區域錯誤隔離，支援多通道併發（`make shm-thread-safety` 實測 16 條同時通道／32 個 handle；`make shm-create-race` 驗證並行回收競爭）。

---

### 3. 統一核心：即時連線 × 決定性重播 × 純記憶體模擬

所有運行模式共用同一套以 `provide` 效果層隔離的 `mc_core`（僅抽換傳輸層與時鐘）：

- **即時連線**：對接真實 TCP socket 與系統時鐘。在 Apple M4（macOS 27.2，release build）對本機 Folia 26.2 實測 5,656 ticks，`bloodcraft survive` 平均每 tick 僅耗 **0.405 ms CPU 時間**，其中即時粒子聚類平均 **0.007 ms/tick**（詳見 [benchmarks/README.md](./benchmarks/README.md)）。
- **決定性封包重播**：`bloodcraft record` 將原始壓縮／框裝的伺服器封包與逐 tick 狀態雜湊寫入 **`BCTR` v3** 錄製檔（含 16-byte 表頭與整段 body 的 IEEE CRC-32 校驗碼）。`bloodcraft replay --verify-hash` 以虛擬時鐘重播並核對 **9 段逐 tick 狀態雜湊**（`tick`、`position`、`look`、`vitals`、`inventory`、`window`、`particles`、`packets`、`plan`），實測重播吞吐達 **~17k–19.5k TPS**（[benchmarks/README.md](./benchmarks/README.md) 實測 13.5k–17.7k TPS，即時錄製額外開銷約 0.5%）。
- **純記憶體模擬世界**：`packages/mc_core/src/session/memory_world.blood` 在無 socket 下直接回應協議封包；`blood bench -k bench_memory` 單實例中位數為 **~3.1–3.4 µs/tick（~300k–320k TPS）**。

---

### 4. 多機器人 Daemon 與雙服差分測試

- **`bloodcraft daemon`**：透過僅限目前使用者的 Unix Domain Socket（預設 `~/.bloodcraft/daemon.sock`，目錄權限 `0700` 並驗證對端 EUID）管理最多 **60 隻併發機器人**（`MAX_DAEMON_BOTS = 60`），支援 JSON-line 指令（`spawn`、`list`、`stop`、`shutdown`）。60 隻在線機器人閒置實測僅耗 **約 1.0% 單核 CPU**，結束時可線性排空積壓。
- **`bloodcraft diff-test`**：對 `--server-a` 與 `--server-b` 同步執行 `.scenario`（`version 1`）劇本，於同服測試時自動區分登入名稱，並逐 step 比對**座標／視角**（容許誤差 `0.0001`）、**`u32` 方塊狀態**、**背包欄位**、**鄰近粒子**（容許誤差 `0.001`）、**快照截斷數**與**步驟執行結果**。

---

### 5. Clean-Room 雙層無頭渲染與封裝分發

- **Tier 1（內建純 CPU DDA）**：純 CPU 語意光線投射，輸出深度、方塊、光照、實體與粒子像素統計及 PNG 檔，零外部依賴。
- **Tier 2（選配無頭 Vulkan 外掛）**：`plugins/render/` 編譯出的 `libbloodcraft_render.{dylib,so}` 僅在使用者傳入 `--render-plugin PATH` 時以 `dlopen()` 動態載入（`bloodcraft` 主程式本身絕不連結 Vulkan 或外掛）。外掛採用 Greedy Meshing、Clean-Room 程序化貼圖與最小化自宣告 Vulkan 1.0 結構（建置時無需 Vulkan SDK）。
  - 可在無 GPU 容器中透過 **Mesa Lavapipe** 運行（`docker/Dockerfile.render`）。
  - 找不到外掛、ABI 不符或無 Vulkan 裝置時自動優雅降級回 Tier 1（除非顯式加上 `--require-gpu`）。
  - `--assets-dir DIR` 僅在明確指定時讀取操作者自備的本機 PNG 方塊貼圖覆寫，並拒絕包含 `..` 的路徑遍歷。
- **發布產物（`make package`）**：
  - `dist/bloodcraft`（以 `BLOOD_CPU=generic` 編譯之原生 CLI 執行檔）
  - `dist/lib/libmcbot.{dylib,so}` + `dist/include/mcbot.h`、`mcbot_shm.h`
  - `dist/lib/libmcbot_engine.{dylib,so}` + `dist/include/mcbot_engine.h`
  - `dist/plugins/libbloodcraft_render.{dylib,so}`
  - `dist/bloodcraft_sdk-<v>-py3-none-<platform>.whl`（位元組級可重現且內建 `libmcbot` 與標頭檔的 Wheel）
  - `docker/Dockerfile`（精簡版執行映像）與 `docker/Dockerfile.render`（精簡版 + Mesa Lavapipe + 渲染外掛）

> **底層 C ABI 命名說明**：在對外統一為 `bloodcraft`、`bloodcraft-sdk` 與 `libbloodcraft_render` 的同時，底層 `ffi-thin` C ABI 函式庫、標頭檔與匯出符號仍保留 `mcbot_` 前綴（`libmcbot`、`mcbot.h`、`mcbot_shm.h`、`mcbot_*`、`mcbot_render_*`）以維持 ABI 相容性。

---

## 架構與單向依賴矩陣

```text
ffi-thin/            僅含 C11 與 OS 符號：ABI 介面、POSIX SHM、加密／TLS 邊界、外掛載入器
plugins/render/      選配 Tier 2 無頭 Vulkan 渲染外掛（libbloodcraft_render）
packages/mc_proto/   線路編解碼、登入／TLS 綁定與 codegen 表格（Minecraft 26.1 / protocol 775）
packages/mc_core/    工作階段、物理、尋路、生存規劃器、粒子聚類、重播、memory_world、SHM 橋接
packages/mc_mcp/     MCP 2025-06-18 JSON-RPC 伺服器、stdio 與迴路 SSE 傳輸、23 個工具註冊表
packages/mc_render/  唯讀快照光線投射器（Tier 1）與 Tier 2 外掛載入器綁定
packages/mc_cli/     `bloodcraft` 主執行檔（mc_cli.main）、daemon、diff-test、login、shm-core
sdk/python/          `bloodcraft-sdk` Python 套件（ctypes ABI 鏡射、numpy/torch 零拷貝、gymnasium 環境）
tools/codegen/       框架表與 minecraft-data 26.1 快照 → Blood 表格（僅 Python 標準庫）
tests/               單元測試、ASan/UBSan、SHM 競爭與執行緒安全、MCP E2E、Daemon E2E、diff-test、渲染與零資產稽核
```

模組依賴方向為嚴格單向，並由 `scripts/check-dep-matrix.py` 強制檢查：

| 模組 | 允許依賴 | 禁用 |
| --- | --- | --- |
| `ffi-thin` | OS 符號、選配 OpenSSL | 任何 Blood 業務邏輯 |
| `mc_proto` | Blood `std`、codegen 產物、`verify`、`ffi-thin`（加密／TLS） | `mc_core`、`mc_mcp`、`mc_cli` |
| `mc_core` | `mc_proto`、Blood `std`、`ffi-thin`（僅共享記憶體） | `mc_mcp`、`mc_cli`、`mc_render` |
| `mc_mcp` | `mc_core`、Blood `std`、`jsonrpc` | `mc_cli`、`bloodcraft_sdk` |
| `mc_render` | `mc_core`（唯讀快照）、Blood `std`、`ffi-thin`（`mcbot_render_*` 載入器） | `mc_mcp`、`mc_cli` |
| `mc_cli` | `mc_core`、`mc_mcp`、`mc_render`、`ffi-thin`、`mc_proto`（僅限 `login`） | `bloodcraft_sdk` |
| `sdk/python` | `ffi-thin/include/mcbot.h`、`mcbot_shm.h`、`numpy`、`torch`、`gymnasium` | 任何 Blood 原始碼、`libmcbot_engine` |
| `tools/codegen` | 僅 Python 標準庫 | 其他任何套件 |

---

## 建置、驗證與封裝

工具鏈版本釘選於 `workspace.blood`（`toolchain: "0.0.19"`）。

```sh
make verify           # 執行全套閘門（工具鏈、codegen、零警告、依賴矩陣、Blood/C/Python/E2E 測試、封裝與映像煙霧測試）
make build            # 建置 build/bin/bloodcraft
make smoke            # 執行 bloodcraft --version 與 --self-check
make codegen          # 重新產生 tools/codegen/spec/26.1 對應的協定與快照 Blood 表格
make blood-check      # 檢查整個 Blood workspace 的型別與效果
make blood-test       # 執行所有 workspace 成員的 Blood 單元測試
make mcp-e2e          # 執行 MCP stdio/SSE 傳輸與迴路機器人端到端測試
make daemon-e2e       # 執行多機器人 daemon 端到端測試
make diff-test-e2e    # 執行雙服差分測試
make sdk-check        # 比對 bloodcraft_sdk ABI 佈局與 mcbot_shm.h 是否一致
make sdk-test         # 執行 Python SDK 零拷貝與 E2E 測試（需 numpy、torch、gymnasium 與 shm_open）
make sdk-bench        # 執行 20 Hz SHM 往返延遲基準測試（p95 >= 1 ms 即失敗）
make package          # 建置並稽核 dist/ 下的發布產物
make package-verify   # 於全新虛擬環境安裝 Wheel 並驗證 C ABI 獨立運作
make image-smoke      # 於本機對 dist/ 執行四項容器驗收煙霧腳本
make clean            # 清除 build/、dist/、.tmp/、.blood/ 與 packages/*/native/
```

---

## 已知邊界與誠實說明

- **目標協定版本**：目前釘選並測試 **Minecraft 26.1 / 26.2（protocol `775`）**。
- **驗證與連線模式**：`bloodcraft connect`、`daemon` 與 `mcp` 目前僅支援 **offline 模式**連線（`connect --auth microsoft` 會回傳 `not_implemented`，結束碼 `3`）。`bloodcraft login` 已實作 Microsoft OAuth2 Device Code 登入流程（於 `make auth-tls` 本機 TLS 測試套件通過契約與 ASan/UBSan 驗證），且刻意不將 token 寫入磁碟。
- **選配 GPU 渲染**：Tier 2 Vulkan 外掛（`libbloodcraft_render`）僅於指定 `--render-plugin` 時動態載入；未指定或主機無 Vulkan 驅動時，`bloodcraft` 維持純 Tier 1 CPU DDA 運作。
- **基準數據環境**：文中引用的延遲、TPS 與 CPU 數據係於 Apple M4（macOS 27.2）對本機 Folia 26.2 與迴路伺服器實測所得；實際表現依硬體與伺服器負載而異，可依 [benchmarks/README.md](./benchmarks/README.md) 與 [sdk/python/README.md](./sdk/python/README.md) 自行重現。

---

## 安全性與授權

- 安全政策與本機安全邊界說明：[SECURITY.md](./SECURITY.md)
- 授權條款：[MIT](./LICENSE)

---

## 免責聲明與零資產政策

**NOT AN OFFICIAL MINECRAFT PRODUCT. NOT APPROVED BY OR ASSOCIATED WITH MOJANG OR MICROSOFT.**

（本專案並非 Minecraft 官方產品，亦未獲 Mojang 或 Microsoft 核准或與其有任何關聯。）

BloodCraft 嚴格禁止納入任何受 Mojang 版權保護的資源。儲存庫、原生執行檔、Python Wheel、渲染外掛與 Docker 映像皆不包含原版貼圖、`client.jar`、音效或 `.minecraft` 資源包，並由 [tests/render/test_no_mojang_assets.py](./tests/render/test_no_mojang_assets.py)、`packaging/check-wheel.py` 與 `packaging/check-artifacts.py` 持續自動化稽核。
