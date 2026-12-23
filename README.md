# 歐馬的家 — Home Assistant 自動化與儀表板設定

本倉庫保存由米家自動化極客版完整搬移至 Home Assistant 的自動化、共用腳本、輔助變數與兩套儀表板設定。

## 目錄結構

- `automations/`：全屋自動化 YAML（含 19 條搬移並優化後的自動化＋原有 13 條自動化備份）
- `scripts/`：11 個可重複呼叫的場景與元件腳本（含分時段護眼閱讀開燈、日夜窗簾控制、臥室睡眠模式切換等）
- `helpers/`：輔助實體設定（14 個亮度／色溫數值變數、出門與電影模式旗標、門鈴計數器、5 大自動化分類）
- `dashboards/`：
  - `omar-home.yaml`：**歐馬的家**（家人簡易版直式 3D 鳥瞰格局圖＋Bubble-Card 彈出抽屜）
  - `smart-home-control.yaml`：**智慧家中控**（4 分頁完整管理與變數調整面板）
- `assets/floorplan/`：直式 3D 鳥瞰彩色格局圖與乾淨 2D 平面參考圖
- `blueprints/`：自訂自動化藍圖
- `docs/migration_plan.md`：米家極客版 → HA 搬移對照說明
- `tools/ha_sync.py`：HA 設定一鍵匯出／套用工具

## 日常備份與同步方式

1. 複製 `.env.example` 為 `.env`，填入你的 `HA_URL` 與 Long-Lived Access Token（`.env` 已在 `.gitignore` 中，不會被上傳）。
2. 從 HA 匯出最新設定到本地：
   ```bash
   python tools/ha_sync.py export
   ```
3. 將本地 YAML 修改套用回 HA：
   ```bash
   python tools/ha_sync.py apply
   ```
