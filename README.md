# 旧水位基准换统查证台

档案员把旧水位档编入新库前，用本工具查明：**在哪些日期时段，旧站基准的水位值能按当时有效的基准对照换算到统一高程基准**；哪些时段缺依据、哪些时段对照互相冲突。

技术栈：**Flask + SQLite + 原生 Jinja 页面 + Docker Compose**，核心换算逻辑为纯 Python（`app/datumcore.py`，`Decimal` 精确毫米运算），带 pytest 自测。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 容器首次启动且 `/data/datum.db` 为空时，会自动载入 `samples/comparisons_sample.csv`（7 条对照，覆盖全部场景），打开首页即看到 7 个分段的完整查证结果。
- SQLite 数据保存在命名卷 `datum-conversion-archive-data`（容器内 `/data/datum.db`），`docker compose down` 不丢数据；`docker compose down -v` 才删除卷。
- 健康检查：`curl http://localhost:8000/api/health`。

本地无 Docker 时：

```bash
python3 -m pip install -r requirements.txt
python3 wsgi.py            # 默认 0.0.0.0:8000，可用 PORT 改端口
# 测试：python3 -m pytest -q
```

## CSV 对照格式（整表换报的唯一输入）

表头固定为五列（也兼容 `datum_a,datum_b,delta_mm,valid_from,valid_to` 等英文别名，支持逗号/分号/Tab 分隔与 UTF-8 BOM、GB18030 编码）：

| 列 | 说明 |
|---|---|
| `基准1` | 对照的第一个基准名 **A**（有序） |
| `基准2` | 对照的第二个基准名 **B** |
| `毫米差` | 带正负号的毫米数 δ，口径 **δ = H(B) − H(A)**；即 A→B 加 δ，**反向 B→A 加 −δ** |
| `生效起` | `YYYY-MM-DD`，**含当日** |
| `生效止` | `YYYY-MM-DD`，**不含当日**；必须晚于生效起 |

示例（见 `samples/comparisons_sample.csv`）：

```csv
基准1,基准2,毫米差,生效起,生效止
1985国家高程基准,老港站冻结基面,+300,2000-01-01,2003-01-01
1985国家高程基准,老港站冻结基面,+320,2003-01-01,2006-01-01
老港站冻结基面,吴淞高程系,+470,2005-01-01,2010-01-01
1985国家高程基准,吴淞高程系,-190,2005-01-01,2010-01-01
西闸站假定基面,1985国家高程基准,+88,2010-01-01,2014-01-01
老港站冻结基面,1985国家高程基准,-260,2014-01-01,2018-01-01
老港站冻结基面,珠江高程基准,+120,2018-01-01,2021-01-01
```

在「CSV 整表换报」页上传文件或粘贴文本即可。导入是**全量校验 + 单事务整表替换**：任一行非法（坏日期、非数值、区间倒置、两基准同名、缺列等）都会返回逐行错误，数据库完全不动；运行期写入失败则事务回滚。失败的换报会在批次记录里留一条 `failed` 审计，现行查询照旧。

随附样例：

- `samples/comparisons_sample.csv` —— 主样例，查询 `老港站冻结基面 → 1985国家高程基准`、`2000-01-01 ~ 2020-12-31`（截止日含当日）得到 7 段：
  1. `[2000,2003)` 可换算 **−300 mm**（R1 反向取反）
  2. `[2003,2005)` 可换算 **−320 mm**（R2 反向）
  3. `[2005,2006)` **冲突**：R2 直接链给出 −320，R3+R4 中转链给出 +660，三角环闭合差 **−980 mm ≠ 0**，页面列出 R2/R3/R4 三条矛盾对照及两条竞争路径
  4. `[2006,2010)` 可换算 **+660 mm**（R3 正向 +470、R4 反向 +190）
  5. `[2010,2014)` **缺依据**（本段只有西闸站 R5，与旧站不连通）
  6. `[2014,2018)` 可换算 **−260 mm**（R6 同向）
  7. `[2018,2021)` **缺依据**（旧站只连到珠江基准 R7，到不了统一基准）
- `samples/comparisons_minimal.csv` —— 两行中转链精简样例（青湾站旧基面 → 京津高程系 → 1985 国家高程基准，结果 −200 mm）。
- `samples/comparisons_bad.csv` —— 含日期倒置、非数字差值、空基准等错误，用来验证「换报失败照旧查」。

## 查询语义（核心算法）

1. 页面/API 的日期段默认按**截止日含当日**解释，内部转成半开区间 `[date_from, date_to+1天)`；API 传 `end_exclusive=1` 或 `end_mode=exclusive` 时 `date_to` 直接作为不含止点。
2. 收集查询区间内所有对照的生效起止边界（加上查询两端），排序后切成原子时段 `[b_i, b_{i+1})`。**只按有效期分段，不逐日展开**；每段内每条对照要么整段有效、要么整段无效。
3. 每段把同时有效的对照建成无向带权图：边 `(A,B,δ)` 表示 `H_B−H_A=δ`，两个方向的遍历权重分别为 `δ` 与 `−δ`。从旧基准做带符号约束传播（BFS），维护每个基准相对旧基准的毫米差。
4. 结论三态：
   - **缺依据**：目标统一基准不在旧基准的连通分量中（没有直接或中转链）。
   - **冲突**：已连通到统一基准，但分量内存在约束矛盾——某条边的声明差值与已建立的路径合计不符，即环上带符号求和（闭合差）非零。此时不给出单一换算值，而是列出证明环上的全部对照（含每条的实际走向与累加值、环闭合差）以及两条互相打架的路径。
   - **可换算**：所有约束一致，给出唯一毫米差与 BFS 确定的所据对照链（每条注明记录值、实际方向、是否取反）。
5. **一次查询只用一份快照**：请求内一条 SQL 读出全表（含批次号），分段计算全部基于该列表；换报是原子事务，所以不会出现「半新半旧」的对照。

## HTTP API

| 方法/路径 | 说明 |
|---|---|
| `GET /` | 查询网页（不带参数时用样例默认条件自动出结果） |
| `GET /records` | 现行对照表与换报批次 |
| `GET /import` | CSV 导入页 |
| `POST /import` | 表单上传/粘贴 CSV 换报（成功 303 到 `/records`，失败 400 并显示逐行错误） |
| `POST /import/sample` | 一键载入内置样例换报 |
| `GET /export.csv` | 导出当前对照（UTF-8 BOM） |
| `GET /samples/<file>.csv` | 下载随附样例 |
| `GET /api/health` | 健康检查与当前条数 |
| `GET /api/datums` | 现行表中全部基准名 |
| `GET /api/comparisons` | 现行对照 JSON + 快照批次 |
| `GET /api/batches` | 换报批次历史（含 failed） |
| `GET/POST /api/query` | 分段查询；参数 `old_datum,target_datum,date_from,date_to,end_exclusive` |
| `POST /api/import` | JSON `{"csv_text":...}` 或 `multipart` 文件换报；失败 400 + `errors` |
| `POST /api/sample` | API 方式载入样例 |

查询示例：

```bash
curl -s "http://localhost:8000/api/query?old_datum=老港站冻结基面&target_datum=1985国家高程基准&date_from=2000-01-01&date_to=2020-12-31" | python3 -m json.tool
```

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `DATUM_DB` | `<项目>/data/datum.db`（容器内 `/data/datum.db`） | SQLite 路径 |
| `SAMPLE_CSV` | `samples/comparisons_sample.csv` | 首次空库自动播种的样例 |
| `SAMPLE_DIR` | `samples/` | 样例下载目录 |
| `UNIFIED_DATUM` | `1985国家高程基准` | 查询页目标基准默认值 |
| `PORT` / `HOST` | `8000` / `0.0.0.0` | 监听地址 |
| `FLASK_SECRET_KEY` | 内置开发值 | 生产请覆盖（会话 flash） |

## 测试与自测

```bash
python3 -m pip install flask pytest        # 运行时仅需 Flask
python3 -m pytest -q                       # 30+ 用例：核心分段/取反/冲突、CSV 校验、Web/API、交付物
```

测试覆盖：样例 7 段的状态/数值/冲突环（−980 mm、ID 2/3/4）、半开边界、反向取反、等价路径一致、平行路径冲突、空表缺依据、同名基准零值、坏 CSV 逐行报错且旧表仍可查、整表替换后 ID 重排与新查询结果、页面渲染、导出与样例下载、Compose/Dockerfile 引用完整性。

## 目录结构

```
app/
  datumcore.py   # 分段、图约束传播、冲突环证据（纯逻辑）
  csvio.py       # CSV 解码/表头别名/逐行校验/导出
  db.py          # SQLite schema、事务整表换报、一致快照
  web.py         # Flask 页面与 JSON API、样例播种
  __init__.py
templates/       # base / index（查询）/ import（换报）/ records（现行表）/ _macros
static/style.css
samples/         # 完整样例、精简样例、报错样例
tests/           # pytest 套件
Dockerfile  docker-compose.yml  .dockerignore  requirements.txt  wsgi.py
```

## 已知边界（未做项）

- 未做用户登录/权限与多用户审计账号；定位为档案室内网工具，`FLASK_SECRET_KEY` 需在部署时覆盖。
- 冲突检测覆盖旧基准所在连通分量内的全部约束矛盾；若矛盾环位于与本次查询完全不连通的其他分量，不影响该查询结论（页面只对能连到统一基准的分量判冲突）。
- 未做逐日水位数据本身的存储与逐点换算（本工具只回答「时段能否换统基准、差多少、依据哪几条对照」）。
- 当前沙箱无 Docker 守护进程，Compose 编排未在本机实际 `docker compose up` 执行；应用已用与容器相同的启动命令（`python wsgi.py`）和临时 SQLite 做了 HTTP 实测，镜像构建需在装有 Docker 的环境执行。
