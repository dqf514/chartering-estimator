# 航次报价估算器 / Voyage Quotation Estimator

散货船航次成本核算与报价工具。把原来那套手工 Excel「查半天资料 + 凭经验拍数字」
的流程，变成「填货源 → 自动取数 → 出带依据的报价单」。

面向干杂货/散货船东（Panamax 为主）的日常揽货报价。

---

## 快速开始

```bash
cd "chartering estimator"
python run.py
```

打开 http://127.0.0.1:8000，注册一个账号即可使用。

**无需安装任何依赖** —— 本机已有 fastapi / openpyxl / pydantic / bcrypt / sqlalchemy。

首次启动会自动建库，并把模型表里的航线导入 SQLite。
模型表路径按 `CHARTERING_XLSX` → `voyage_model.xlsx` → `data/sample.xlsx` 的顺序查找。

### 可选：启用 AI 功能

复制 `.env.example` 为 `.env` 并填入 key，或在「设置」页直接添加模型条目。
不配置也能用 —— AI 只影响「粘贴识别」和「市场判断建议」，**报价计算不依赖它**。

---

## 功能

### 报价

- **计算引擎与 Excel 逐格对账**：4 条航线 × 21 项指标，误差 0（见下方「验证」）
- 自动取数：布伦特油价、BDI 干散货指数、加油港 VLSFO、各国假期、港口海况
- 报价 = 盈亏平衡价反解毛价，使**扣佣后利润正好等于目标利润率**

### 航线管理

- 航线可新建、复制、复用，不必每次从零录
- 货源明细与港口挂靠顺序在界面上直接编辑
- 每条航线独立保存口径修正开关与利润率参数

### 主数据

单页多 tab 维护：船舶 / 港口 / 货种 / 使费与租金。改一处，所有航线都变。

### 设置

- 多个 LLM 条目，按顺序冗余，任一失败自动切换下一个
- 每个条目带「测试连通」按钮
- 数据源可用性一览（哪些免费可抓、哪些明确没有源）

### 反馈队列

形似 PR 的内部评审流：提交（可附截图，支持 Ctrl+V 粘图）→ 待评审 → 采纳/驳回。
可选推成 GitHub Issue。

---

## ⚠ 两个容易致命的报价陷阱

代码里已处理，但改代码时别改回去：

1. **盈亏平衡价必须含租船费。**
   租船常占总成本 60% 以上。只算燃油+使费会把平衡价压低约 40%，
   报出去的价直接亏损，而且**不会报任何错**。

2. **佣金是从收入里扣的**，加价率不能直接套在平衡价上。
   对平衡价 ×1.08，扣完 4.6% 佣金实际利润率只有 3%，不是 8%。

---

## 数字来源分三档（界面显式标注）

| 档次 | 含义 | 例子 |
|---|---|---|
| ① 实测抓取 | 有来源与时间 | 布伦特、BDI、新加坡 VLSFO、假期、海况 |
| ② 内置基准 | 来自用户维护的主数据 | 港口装卸率、船龄折价、季节系数 |
| ③ AI 推断 | 必附理由与置信度 | 市场运价区间、战争风险等级 |

**铁律**：抓不到的一律标「⚠ 参考价」或直接报失败，绝不让估算值冒充实测值。
例如泰州坐标在长江口，海洋模式无波浪数据 —— 代码会报「查不到」，
而不是返回「波高 0 米」。

**AI 推断项只出现在来源清单供人工确认，不参与自动计算** ——
报价的可预测性不应被 LLM 的随机性破坏。

---

## 数据源能力与边界（本机实测）

| 数据 | 源 | 状态 |
|---|---|---|
| 布伦特原油 | FRED | ✓ 免 key |
| BDI 干散货指数 | Hellenic Shipping News | ✓ 免 key（唯一免费的干散货运价基准）|
| 加油港 VLSFO | Ship & Bunker | 仅约 19 港免费 |
| 各国假期 | Nager.Date | ✓ 免 key（中国不含调休）|
| 港口海况 | Open-Meteo | ✓ 免 key |
| 船舶位置 (AIS) | — | ✗ 无免费源 |
| 港口拥堵/等泊 | — | ✗ 无免费源 |
| 港口装卸率 | — | ✗ 无免费源，需自己维护 |
| 同航线成交运价 | Platts/Argus | ✗ 付费墙 |

---

## 关于原始模型表的 4 处口径问题

原表有重复计入/未剔除的问题，导致 **TCE 被系统性低估 3~11%**。
工具默认 **1:1 照搬**，另设修正开关（默认全关），保持与手工算账一致。

| # | 问题 | 影响 |
|---|---|---|
| 1 | 首港航段判断条件恒假 | 当前航线首段为 0，暂无影响（潜在问题）|
| 2 | PORT D/A 重复计入 | **影响最大** |
| 3 | CARGO CLAIM 与 MISC 重复 | 同一笔计两次 |
| 4 | 油耗固定 20.5t/天 | 未按航速区分 |

全部开启后 TCE 会上升 —— 意味着按原表 TCE 判断「能不能接」偏保守。

---

## 验证

```bash
python recalc_truth.py   # 用 Excel 重算真实表，生成 data/truth.json（需 Excel）
python recalc_truth_sample.py  # 重算合成示例，生成 data/sample_truth.json
python selftest.py       # 引擎 vs Excel 对账，必须误差 0
python test_migration.py # xlsx → SQLite → 引擎 是否改变了数字
python test_quirks.py    # 4 个口径修正开关的行为
python test_round2.py    # 数据层/鉴权/LLM降级/粘贴识别 回归测试
```

`selftest.py` 的验收标准是**误差 0**。仓库自带合成示例
`data/sample.xlsx`，新克隆的人可直接跑通，不需要装 Excel。

---

## 示例数据

仓库里的 `data/sample.xlsx` 是**合成数据** —— 结构与真实模型逐格对齐，
但船名、货种、港口、运价、租金全部是编造的（船名 `MV SAMPLE VOYAGER`，
港口 `sample-alpha` 之类）。用 `python make_sample.py` 可重新生成。

你自己的真实模型表放在项目根目录（命名为 `voyage_model.xlsx`，
或设 `CHARTERING_XLSX` 指向它）。所有 `*.xlsx` 已被 `.gitignore` 排除。

---

## 结构

```
run.py              启动
make_sample.py      生成合成示例数据
import_xlsx.py      把 Excel 导入 SQLite（首次启动自动执行）
selftest.py         引擎 vs Excel 对账
test_*.py           各回归测试

app/
  engine.py         计算核心（纯函数，无 I/O）
  model.py          pydantic 数据模型（引擎的输入契约）
  models.py         SQLAlchemy ORM（数据库表）
  db.py             数据库引擎与幂等建表
  repo.py           ORM ↔ pydantic 转换、航线 CRUD
  auth.py           bcrypt + session
  pricing.py        报价策略
  quote.py          编排：取数 → 计算 → 报价 → 来源标注
  parse.py          粘贴文本 → 结构化字段
  feedback.py       反馈队列
  llm_admin.py      LLM 多条目管理与连通测试
  xlsx_loader.py    Excel 读取（播种用）
  intel/            各数据源适配器
  web/              FastAPI 路由与模板
```

**`engine.py` 是刻意保持不变的** —— 它与 Excel 的对账是整套工具的信任基础。
所有改动都在数据层与界面层。