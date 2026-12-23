# BloodCraft（`mcbot`）

[English](./README.md) | 繁體中文

**BloodCraft** 是以 [Blood](https://github.com/jkindrix/blood) 系統語言（LLVM 18 後端）與 C11 系統底座（`c-sys`）打造的零 GC、無頭（Headless）、高頻率 Minecraft 機器人引擎（`mcbot`）。

## 專案定位

`mcbot` 採用雙腦架構，同時支援兩大核心場景：

- **System 2（原生 CLI 與 MCP Server）**：供開發 Agent、自動化測試腳本與 LLM 代理快速連線 Minecraft 伺服器，進行功能驗證、行為回歸測試、雙服差分測試（Differential Testing）與高層生存／建造遊玩。
- **System 1（Decision Model 原生即時控制）**：透過無鎖 POSIX Shared Memory 零拷貝雙環緩衝（及選配 C FFI 內嵌推理介面），支援強化學習策略或行為樹以即時 20 Hz 或純記憶體超即時 >1,000 TPS 直接接管底層操作。

## 核心紅線

- **終端使用者零 Blood 依賴**：透過原生 CLI 執行檔、C ABI、`py3-none-<platform>` PyPI Wheel 與 Docker 映像分發，無須安裝 Blood 或 LLVM 工具鏈。
- **嚴守資產版權邊界**：嚴禁將 Mojang 原版貼圖、`client.jar`、音效或受版權保護資源包納入 Git 儲存庫、Release、Wheel 或容器映像。
- **不依賴 Java Runtime**：全程無需啟動原版 Minecraft Java 客戶端。

## 開發狀態

專案已完成初始化，將依六個閘門階段（第零階段至第五階段）循序推進：

0. Blood 工具鏈鎖定與 C11 FFI / GAP-15 / GAP-16 風險驗證（PoC）
1. `c-sys` 系統底座、資料驅動協議 Codegen 與線性狀態機最小連線客戶端
2. 20 TPS 原版物理、全操作集與雙源粒子空間聚類引擎
3. Algebraic Effects 三模式引擎（Live / Sim / DiffReplay）與無鎖 SHM + Python SDK
4. 完整 CLI、多機器人 Daemon、雙服差分測試與原生 MCP Server
5. 選配離屏渲染外掛（CPU DDA + GPU 外掛）與跨平台 CI/CD 發布
