# pcb-designer

制約ベースの中間表現（JSON IR: `project_ir.json`）を唯一の正データ（Source of Truth）とし、LLM が MCP サーバーまたは CLI 経由で安全に基板設計・検証・自動配線・製造データ生成までを行える Python ツールです。

## 設計原則

1. **責務の分離**: LLM には座標や KiCad の S 式ファイルを直接編集させません。部品追加・ネット接続・相対配置制約といった高レベル API のみを操作します。
2. **Source of Truth**: 設計の正データは Pydantic v2 で厳密にバリデーションされた `project_ir.json` です。`.kicad_pcb`・`.dsn`・BOM/CPL・Gerber は IR から一方向に生成されるコンパイル成果物です。
3. **構造化フィードバック**: すべてのツールは `{"ok", "data", "summary", "warnings", "errors"}` の統一 JSON 構造を返します。生のログ全文は返さず、LLM が自己修正しやすい要約・エラーコード・簡易 ERC 結果を返却します。
4. **決定論的検証・出力**: 幾何計算、配置ソルバ、シルクスクリーン回避、ERC/DRC、KiCad 10 出力はすべて Python ロジックおよび `kicad-cli` / Freerouting などの決定論的ツールで行います（同一 IR から同一の `.kicad_pcb` / `.dsn` を生成）。

---

## アーキテクチャ

```text
  LLM / MCP Client / CLI
            │  高レベル操作 (JSON)
            ▼
  ┌─────────────────────────┐
  │ 1. JSON IR & 状態管理    │  project_ir.json (Pydantic v2 クロス検証)
  │    ・チェックポイント     │  簡易 ERC (power_out/output衝突, 未駆動power_in, 浮きinput)
  │    ・部品カタログ (15種)  │  <project_dir>/custom_parts.json 自動マージ/リロード
  └────────────┬────────────┘
               ▼
  ┌─────────────────────────┐
  │ 2. 相対配置ソルバ        │  place_relative / keep_out / コートヤード衝突解消
  │    (基板左上 (0,0) 基準) │  決定論的座標 (x, y, rotation, layer) 算出
  └────────────┬────────────┘
               ▼
  ┌─────────────────────────┐
  │ 3. KiCad 10 出力         │  .kicad_pcb (format 20260206, 文字列ネット, uuid)
  │    (A4中央寄せオフセット) │  デフォルト原点 (100, 80) mm / パッド非干渉 F.SilkS & 極性マーク
  └────────────┬────────────┘
               ├──────────────────────────┐
               ▼                          ▼
  ┌─────────────────────────┐  ┌─────────────────────────┐
  │ 4a. 検証ループ (DRC/SVG) │  │ 4b. 自動配線 & 製造出力  │
  │    kicad-cli pcb drc    │  │  Specctra DSN -> SES    │
  │    SVG プレビュー出力    │  │  (Freerouting ヘッドレス)│
  │                         │  │  BOM / CPL / Gerber ZIP │
  └─────────────────────────┘  └─────────────────────────┘
```

- **内部座標とシート原点**: `project_ir.json`・配置ソルバ・`cpl.csv` は基板左上 `(0, 0)` 基準のまま維持します。`.kicad_pcb` 出力および Specctra DSN 出力時にのみデフォルト原点オフセット `(origin_x_mm=100.0, origin_y_mm=80.0)` を適用し、KiCad の A4 図面枠の中央付近に配置されるようにしています。

---

## セットアップ

Python 3.11 以上が必要です。

### `python3 -m venv` + `pip`

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### `uv`

```bash
uv venv .venv
uv pip install -e ".[dev]"
```

### テスト実行

```bash
.venv/bin/pytest -v
```

> **Note**: `kicad-cli` や Freerouting が未導入の環境でも全単体テスト・モック統合テストが通過します。実機ツール依存の 3 件のテストは環境に応じて自動で `SKIPPED` となります。

---

## 外部ツール環境変数（任意）

| 環境変数 | 用途 | 解決順序 |
| :--- | :--- | :--- |
| `PCB_PROJECT_DIR` | MCP サーバー起動時の既定プロジェクトディレクトリ | `--project-dir` 引数 → `PCB_PROJECT_DIR` → `./pcb_project` |
| `KICAD_CLI_PATH` | DRC / SVG プレビュー / Gerber・Drill 出力用 `kicad-cli` パス | 引数 → `KICAD_CLI_PATH` → `PATH` 上の `kicad-cli` |
| `FREEROUTING_JAR` | ヘッドレス自動配線用 `freerouting.jar` パス | 引数 → `FREEROUTING_JAR` / `FREEROUTING_CMD` → `PATH` 上の `freerouting` |
| `FREEROUTING_CMD` | Freerouting ラッパースクリプトや実行コマンドの上書き | 同上 |

---

## MCP サーバー登録方法

MCP クライアント設定（例: `mcp_config.json`）に以下を追加します。パスは環境に合わせて置き換えてください。

```json
{
  "mcpServers": {
    "pcb-designer": {
      "command": "/path/to/pcb-designer/.venv/bin/pcb-designer-mcp",
      "args": [
        "--project-dir",
        "/path/to/pcb_projects/default"
      ],
      "env": {
        "KICAD_CLI_PATH": "/usr/bin/kicad-cli",
        "FREEROUTING_JAR": "/path/to/freerouting.jar"
      }
    }
  }
}
```

- 起動ディレクトリに既存の `project_ir.json` がある場合は自動で読み込まれます（再起動後も `create_project` なしで作業を継続できます）。
- 起動ディレクトリに `custom_parts.json` を配置・更新した場合も、再起動不要で自動リロードされます。

---

## CLI 基本コマンド例

すべてのコマンドは構造化 JSON を標準出力へ返します（成功時 exit code `0`、失敗時 `1`）。

```bash
# 1. カタログ部品確認
.venv/bin/pcb-designer --project-dir ./my_board list-catalog-parts

# 2. プロジェクト作成 (30mm x 20mm, 2層)
.venv/bin/pcb-designer --project-dir ./my_board create-project led_demo 30 20 --layers 2

# 3. 部品追加
.venv/bin/pcb-designer --project-dir ./my_board add-component Header_1x02 J1 --value 5V_IN
.venv/bin/pcb-designer --project-dir ./my_board add-component R_0603 R1 --value 330
.venv/bin/pcb-designer --project-dir ./my_board add-component LED_0603 D1 --value RED

# 4. ネット接続
.venv/bin/pcb-designer --project-dir ./my_board connect-net VCC '[{"ref":"J1","pin":"1"},{"ref":"R1","pin":"1"}]'
.venv/bin/pcb-designer --project-dir ./my_board connect-net N_LED '[{"ref":"R1","pin":"2"},{"ref":"D1","pin":"1"}]'
.venv/bin/pcb-designer --project-dir ./my_board connect-net GND '[{"ref":"D1","pin":"2"},{"ref":"J1","pin":"2"}]'

# 5. 相対配置制約・配線幅制約の追加
.venv/bin/pcb-designer --project-dir ./my_board add-constraint '{"type":"place_relative","target_ref":"R1","anchor_ref":"J1","relation":"right_of","distance_mm":3.0}'
.venv/bin/pcb-designer --project-dir ./my_board add-constraint '{"type":"trace_width","net":"VCC","width_mm":0.4,"clearance_mm":0.2}'

# 6. 配置計算と KiCad 10 .kicad_pcb 出力
.venv/bin/pcb-designer --project-dir ./my_board solve-placement
.venv/bin/pcb-designer --project-dir ./my_board export-kicad-pcb

# 7. DRC / SVG プレビュー (要 kicad-cli)
.venv/bin/pcb-designer --project-dir ./my_board run-drc
.venv/bin/pcb-designer --project-dir ./my_board render-board-preview

# 8. Freerouting 自動配線 (要 Freerouting)
.venv/bin/pcb-designer --project-dir ./my_board autoroute-pcb

# 9. 製造データ一括出力 (BOM/CPL のみなら --no-gerbers で kicad-cli 不要)
.venv/bin/pcb-designer --project-dir ./my_board export-manufacturing-package --no-gerbers
```

---

## MCP ツール一覧（全17ツール）

| カテゴリ | ツール名 | 概要 |
| :--- | :--- | :--- |
| カタログ | `list_catalog_parts` | 内蔵15部品＋`custom_parts.json` の一覧を返却 |
| プロジェクト | `create_project` | 新規 `project_ir.json` を作成・保存 |
| プロジェクト | `get_project_summary` | 部品・ネット・制約・未接続ピン・簡易 ERC の要約を返却 |
| プロジェクト | `set_board_outline` | 基板サイズ（幅・高さ・層数）を変更 |
| 編集 | `add_component` | カタログの `part_id` からピン定義を展開して部品を追加 |
| 編集 | `remove_component` | 部品を安全に削除（参照が残る場合は `cascade=True` で一括解除） |
| 編集 | `connect_net` | ネットの新規作成または既存ネットへのピン追記 |
| 編集 | `add_constraint` | `place_relative` / `keep_out` / `trace_width` 制約を追加 |
| 状態管理 | `save_checkpoint` | 現在の IR スナップショットを保存 |
| 状態管理 | `list_checkpoints` | 保存済みチェックポイント一覧を返却 |
| 状態管理 | `rollback_checkpoint` | 指定チェックポイント ID の状態へ復元 |
| 配置・出力 | `solve_placement` | 制約を満たす決定論的配置座標を算出（IR は未変更） |
| 配置・出力 | `export_kicad_pcb` | KiCad 10 `.kicad_pcb`（原点オフセット・シルク自動生成付き）を出力 |
| 検証 | `run_drc` | `kicad-cli` で DRC を実行し、違反と未配線を分離した軽量 JSON を返却 |
| 検証 | `render_board_preview` | `kicad-cli` で SVG プレビューを生成 |
| 配線 | `autoroute_pcb` | DSN 出力 → Freerouting 実行 → SES マージで配線済み `.kicad_pcb` を生成 |
| 製造 | `export_manufacturing_package` | `bom.csv`・`cpl.csv`・（`include_gerbers=True` 時）Gerber/Drill ZIP を一括生成 |

---

## 内蔵部品カタログ（15部品）

| `part_id` | カテゴリ | フットプリント | ピン数 |
| :--- | :--- | :--- | :---: |
| `R_0603` / `R_0402` | resistor | `Resistor_SMD:R_0603_1608Metric` / `R_0402_1005Metric` | 2 |
| `C_0603` / `C_0402` | capacitor | `Capacitor_SMD:C_0603_1608Metric` / `C_0402_1005Metric` | 2 |
| `LED_0603` / `LED_0402` | led | `LED_SMD:LED_0603_1608Metric` / `LED_0402_1005Metric` | 2 |
| `Diode_SOD323` | diode | `Diode_SMD:D_SOD-323` | 2 |
| `Header_1x02` | connector | `Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical` | 2 |
| `Header_1x04` | connector | `Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical` | 4 |
| `Header_1x06` | connector | `Connector_PinHeader_2.54mm:PinHeader_1x06_P2.54mm_Vertical` | 6 |
| `JST_PH_1x02` | connector | `Connector_JST:JST_PH_B2B-PH-K_1x02_P2.00mm_Vertical` | 2 |
| `Tactile_Switch_SMD` | switch | `Button_Switch_SMD:SW_SPST_TL3342` | 4 |
| `SOT23_3_MOSFET` | transistor | `Package_TO_SOT_SMD:SOT-23` | 3 |
| `SOT23_5_LDO` | regulator | `Package_TO_SOT_SMD:SOT-23-5` | 5 |
| `XIAO_Module` | mcu_module | `Module:Seeed_XIAO` | 14 |

### カスタム部品の追加（`<project_dir>/custom_parts.json`）

プロジェクトディレクトリに `parts_catalog.json` と同一スキーマの `custom_parts.json` を配置すると、内蔵カタログへ自動でマージされます。同一 `part_id` を定義した場合はカスタム側が優先され、ファイルの追加・更新は次回ツール呼び出し時に自動検知されます。

```json
{
  "schema_version": "1.0",
  "parts": [
    {
      "part_id": "My_Sensor_3P",
      "category": "sensor",
      "ref_prefix": "U",
      "footprint": "Custom:My_Sensor_3P",
      "default_value": "MY_SNS",
      "description": "Custom 3-pin sensor module",
      "pins": [
        {"number": "1", "name": "VCC", "pin_type": "power_in"},
        {"number": "2", "name": "GND", "pin_type": "power_in"},
        {"number": "3", "name": "OUT", "pin_type": "output"}
      ],
      "courtyard_mm": {"width": 6.0, "height": 4.0},
      "pads": [
        {"number": "1", "x_mm": -1.8, "y_mm": 0.0, "width_mm": 1.2, "height_mm": 1.2, "pad_type": "thru_hole", "shape": "rect", "drill_mm": 0.7},
        {"number": "2", "x_mm": 0.0, "y_mm": 0.0, "width_mm": 1.2, "height_mm": 1.2, "pad_type": "thru_hole", "shape": "circle", "drill_mm": 0.7},
        {"number": "3", "x_mm": 1.8, "y_mm": 0.0, "width_mm": 1.2, "height_mm": 1.2, "pad_type": "thru_hole", "shape": "circle", "drill_mm": 0.7}
      ]
    }
  ]
}
```

- すべての `pads` は `courtyard_mm` 内に収まり、`pins` と `pads` のピン番号集合が一致している必要があります。
- 構文エラーや物理バリデーション違反がある場合もクラッシュせず、`CUSTOM_CATALOG_INVALID` の構造化エラー JSON を返します。

---

## 簡易 ERC（IR レベル電気ルールチェック）

`get_project_summary` や各変更ツールの返却時、`summary`（`erc_error_count` / `erc_errors` / `erc_warning_count` / `erc_warnings`）と `warnings` に以下のチェック結果が含まれます。

- **`ERC_POWER_OUTPUT_CONFLICT` (error)**: 同一ネットに複数の `power_out` ピンが接続されている
- **`ERC_SIGNAL_OUTPUT_CONFLICT` (error)**: 同一ネットに複数の `output` ピンが接続されている
- **`ERC_UNDRIVEN_POWER_IN` (warning)**: `power_in` ピンを含むネットに供給源（`power_out` または `passive`）が接続されていない
- **`ERC_FLOATING_INPUT` (warning)**: `input` ピンが未接続、または 1 ピンだけの浮きネットになっている
