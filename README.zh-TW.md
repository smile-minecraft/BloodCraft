# BloodCraft（`mcbot`）

[English](./README.md) | 繁體中文

**BloodCraft** 是以 [Blood](https://github.com/anomalyco/blood) 系統語言撰寫的零 GC、無頭（Headless）、高頻率 Minecraft 機器人引擎（`mcbot`），對外只保留一層刻意極薄的 C 邊界（`ffi-thin`），整條流程不需 Java Runtime。

## 專案定位

`mcbot` 採用雙腦架構，同時支援兩大核心場景：

- **System 2（CLI 與原生 MCP Server）**：供自動化測試腳本、開發 Agent 與 LLM 代理連線真實 Minecraft 伺服器，進行功能驗證、行為回歸測試、雙服差分測試（Differential Testing）與高層遊玩。
- **System 1（即時決策控制）**：透過無鎖 POSIX Shared Memory 的 observation/action 通道，支援強化學習策略或行為樹——單一 versioned 表頭、每個方向各一個生產者與一個消費者、以 C11 acquire/release 排序、資料本體原地讀寫（零拷貝）——以 20 Hz 即時運行或純記憶體 >1,000 TPS 超即時模擬。

## 架構

```
ffi-thin/            C11 與 OS 符號：ABI 版本介面與共享記憶體通道
packages/mc_proto/   線路型別與 codegen 產物
packages/mc_core/    工作階段、唯一的 FFI 綁定、通道框裝
packages/mc_mcp/     MCP 介面用的 JSON-RPC 信封
packages/mc_render/  對打包快照的唯讀視圖
packages/mc_cli/     `mcbot` 執行檔，entry `mc_cli.main`
sdk/python/          Python SDK 骨架（第零階段只做 ABI 契約）
tools/codegen/       框表與 minecraft-data 快照 → Blood 表格（僅 Python 標準庫）
tests/integration/   跨套件相依方向的煙霧測試
```

依賴方向單向，並由 `scripts/check-dep-matrix.py` 強制檢查：

| 模組 | 可用 | 禁用 |
| --- | --- | --- |
| `ffi-thin` | OS 符號、選配 OpenSSL | 任何 Blood 業務邏輯 |
| `mc_proto` | Blood std、codegen 產物、verify | mc_core、mc_mcp、mc_cli |
| `mc_core` | mc_proto、ffi-thin（僅共享記憶體） | mc_mcp、mc_cli、mc_render |
| `mc_mcp` | mc_core、`jsonrpc` | mc_cli、SDK |
| `mc_render` | mc_core 唯讀快照、std | mc_mcp、mc_cli |
| `mc_cli` | mc_core、mc_mcp、mc_render、ffi-thin | SDK |
| `sdk/python` | ffi-thin/include/mcbot.h、mcbot_shm.h | 任何 Blood 原始碼、libmcbot |
| `tools/codegen` | Python 標準庫 | 其他任何東西 |

閘門會讀取每個 `package.blood` 的 `deps` 清單、workspace 成員清單與實際的 Blood 命名空間引用，因此 `jsonrpc` 僅 `mc_mcp` 可用。`mc_cli` 允許 `ffi-thin` 是刻意設計：`mc_cli` 自行宣告 `ffi` 區塊，接上 `mcbot_*` 加密符號。

## 核心紅線

- **終端使用者零 Blood 依賴**：透過原生 CLI 執行檔、C ABI、`py3-none-<platform>` PyPI Wheel 與 Docker 映像分發，無須安裝 Blood 工具鏈。
- **嚴守資產版權邊界**：嚴禁將 Mojang 原版貼圖、`client.jar`、音效或受版權保護資源包納入 Git 儲存庫、Release、Wheel 或容器映像。
- **不依賴 Java Runtime**：物理、協定、尋路、粒子聚類、CPU 語意射線與選配 GPU 離屏渲染全為原生實作。

## 開發狀態

第零階段的項目已納入閘門：工具鏈以 `workspace.blood` 的 `toolchain: "0.0.19"` 釘選，`make verify` 跑完所有閘門，共享記憶體 FFI 鏈已跨行程驗證：Blood 建立 versioned `McShmChannel`，獨立的 Python 行程映射同一段記憶體，兩者完成 100,000 次零拷貝 observation/action 往返，零錯誤、常駐記憶體平穩、AddressSanitizer 乾淨（`make shm-roundtrip`、`make shm-asan`）。排序由計數器上的 C11 acquire/release 負責；Python 端沒有 atomic，因此透過 ctypes 走同一份 C 程式碼，只原地讀寫資料本體。每個方向都是單一生產者／單一消費者，等待一律有上限，對方不在、表頭版本不符或計數器對不上時都會回傳明確錯誤碼。

六階段閘門路線圖：

0. 工具鏈釘選與共享記憶體 FFI 驗證
1. Codegen、`verify.Spec` 狀態機與最小客戶端
2. 物理、完整操作集與粒子聚類
3. `provide` 三模式執行期與共享記憶體／Python SDK
4. 完整 CLI、MCP Server 與雙服 `diff-test`
5. 渲染分級與跨平台 CI/CD

## 建置與驗證

```sh
make verify     # 第零階段所有閘門；CI 呼叫的就是 scripts/verify.sh
make codegen    # 重新產生 packages/mc_proto/src/generated.blood
make build      # 建置 build/bin/mcbot
make smoke      # 執行執行檔的 --version 與 --self-check
```

`make verify` 涵蓋：工具鏈釘選（`scripts/toolchain.lock`）、codegen 是否最新、Python 單元測試、C 與 Blood 的零警告閘門（各自含負向自測）、單向依賴矩陣（含負向自測）、`blood check`、`blood test`、CLI 煙霧測試，以及確認第二次執行由編譯器 store 與快取服務的增量驗證。其中三道閘門針對共享記憶體通道：`make shm-contract` 比對 Python 端鏡射的表頭佈局與編譯出的函式庫、`make shm-roundtrip` 執行 100,000 次 Blood ↔ Python 往返與表頭竄改負向測試、`make shm-asan` 以 AddressSanitizer 執行同一份 C 程式碼。這三者使用真實的 POSIX 共享記憶體（`shm_open`），沙箱若拒絕便會帶著回傳的錯誤碼失敗，不會跳過。另有一道閘門守住連線的逾時：`make session-timeout` 會開真實的 TCP listener，要求 `mcbot connect` 在預算附近帶著具名錯誤結束：一個對端接受連線後一個位元組都不送，另一個送出半包資料後每次只滴一個位元組；只在接收逾時才扣預算的寫法，在後者永遠不會到期。
