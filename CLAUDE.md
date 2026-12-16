# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目状态（重要）

**爬虫、用户配置页、选课主界面与自动选课已实现**。`README.md` 是面向用户的使用教程；功能与设计规格见 `docs/design.md`，自动选课详细设计见 `docs/auto-select.md`，动手实现前先读它们。

现有实际内容：

| 路径 | 作用 |
| --- | --- |
| `README.md` | 用户使用教程：一键启动、登录爬取、选课、自动抢课操作步骤 |
| `docs/design.md` | 面向开发者的需求规格、界面与功能设计、系统架构、数据结构、开发计划与测试验收 |
| `app.py` | Flask 入口：配置页、`/app` 主界面、`/selection` 自动选课任务页、爬虫接口、自动选课接口 `/api/selection/*` |
| `templates/selection.html` | 独立自动选课任务页面：阶段、目标状态、日志与停止按钮，1s 轮询状态 |
| `crawler.py` | 只读爬虫：SSO 登录、自动发现批次、抓取 5 类课程、去重归档 |
| `selector.py` | 自动选课：五类提交通道、只读自检、批次监控、`SelectionRunner` 后台任务引擎 |
| `core/loader.py` | 原始 JSON → 主界面课程结构（含 `raw_type`、`kcid`）；按 mtime 缓存；最新文件损坏时回退最近归档 |
| `docs/auto-select.md` | 自动选课系统设计方案（接口映射、任务引擎、验证策略、实现路径） |
| `templates/config.html` | 学号密码配置页 + 状态/日志 + 刷新/进入按钮 |
| `templates/app.html` | A 版选课主界面：课程浏览、筛选、课表、冲突、`localStorage` |
| `requirements.txt` | flask、requests、pycryptodome |
| `data/选课数据_最新.json` | 深技大 `2026-2027-1` 选课数据快照，2456 条教学班记录 |
| `ui-mockup.html` | 单文件界面原型，内含 A/B/C 三种方案与演示数据 |
| `docs/ui-preview.png` | A 版界面截图 |
| `data/REQUIREMENTS/` | 课程要求 PDF：大作业说明、课程设计说明书、报告模板与样例 |

README 中的 `tests/` 仍是**规划**，对应文件尚不存在。

## 常用命令

```bash
# 首次安装
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 启动（配置页 http://127.0.0.1:5000，主界面 http://127.0.0.1:5000/app）
python app.py
PORT=5055 python app.py              # 换端口

# 脱离网页直接爬取（交互式输入学号密码）
python crawler.py

# 预览界面原型（静态文件，无需构建）
python3 -m http.server 8000
# 浏览器打开 http://127.0.0.1:8000/ui-mockup.html?variant=A

# 快速查看数据概况
python3 -c "import json; d=json.load(open('data/选课数据_最新.json')); print(len(d), len({r['kch'] for r in d}))"
```

测试仍是规划（`tests/` 不存在）：

```bash
python -m pytest tests/ -q
python -m pytest tests/test_schedule.py::test_x -q
```

## 架构

三层结构：**原生 HTML/CSS/JS 前端 → Flask 本地服务 → JSON 文件**。无前端框架，仅本地回环 `127.0.0.1`，不做多用户与公网部署。

- **已实现**：`app.py` 提供配置页、`/app` 主界面与 `/api/crawl`、`/api/refresh`、`/api/status`、`/api/data`；爬取在后台线程执行，凭据只存进程内存；`crawler.py` 独立可运行，导入无副作用。
- **数据流**：爬虫抓取后原子覆盖 `data/选课数据_最新.json` 并复制到 `data/archive/`（保留 20 份）；`core/loader.py` 读取并转换数据（按 mtime 缓存），最新文件缺失/损坏时自动回退到最近归档；主界面从 `/api/data` 取数，已选方案存 `localStorage`，课表、学分、冲突由前端实时重算。
- **数据层与界面解耦**：爬虫输出保持现有 JSON 格式，前端不应依赖具体抓取方式。

### 爬虫要点

- 登录参考 `SZTU-Course-Selector-Self`：手动跟随 302 完成 SSO，密码用 DES-ECB（密钥 `PassB01Il71`）加密；`verify=False` 沿用参考实现。
- 批次 ID 不手工填写：登录后请求 `xklc_list`，用正则提取 32 位十六进制 ID，取第一个。
- 抓取 5 类入口：`xsxkBxqjhxk`、`xsxkKnjxk`（按首字符遍历）、`xsxkGgxxkxk`、`xsxkSyxk`、`xsxkFawxk`（按首字符遍历）；`sfym/sfct/sfxx=false` 确保已满、冲突、限选课程都返回。
- 响应为 DataTables，课程在 `aaData`；全局按 `jx0404id` 去重并写入 `_course_type`。
- 单次抓取失败不要清空旧数据：只有拿到课程后才写文件；写入用临时文件 + `os.replace`。
- 密码不得出现在日志、状态接口、响应或磁盘中。

## 领域规则（实现时必须遵守）

- **三级层级**：选课类型（`_course_type`）→ 课程（按 `kch` 聚合）→ 教学班（主键 `jx0404id`，`kxh` 全为空，不要用它区分）。
- **`_course_type` 是每条教学班记录自带的字段**，由爬虫写入。`core/loader.py` 映射为界面分组：`本学期计划选课`→plan、`跨专业选课`/`专业内跨年级选课`→cross、`公选课选课`→public、`实验选课`→lab、未知→other；标签和课程数由数据动态生成，不要在前端硬编码类型列表。当前快照的课程数为 plan 9 / cross 823 / public 45（229 条计划内记录归并为 9 门课）。
- **时间解析以 `kkapList` 为主**，`sksj` 文本仅用于展示和兜底。周次文本需支持 `6周`、`1-18周`、`2-3,5-6,9-18周`。当前数据无单双周标记，本期不处理。
- **冲突判定**：两个时段 `weekday` 相同、节次集合相交、**且**周次集合相交才算冲突；同一课程的不同教学班之间不算冲突；多选课程 vs 单选课程按上述规则判冲突（淡化班同样计入且参与判定），两门课程都多选时互不标记冲突；淡化只影响视觉显示。无固定时间的 113 条课程不参与判定。
- **无固定时间课程**：`kkapList` 为空且 `sksj` 为 `&nbsp;`（当前 113 条，如军事理论、实习、实验、网课），没有可解析的时段。不要伪造网格位置；主界面把它们列在周课表卡片内、网格上方，选中后立即可见。
- **`ctsm` 字段不可使用**：它是按某个账号预先计算的个人冲突提示，程序必须自行判定冲突。
- **数据边界**：节次覆盖 1–15，周次覆盖 1–20；正式课表网格必须能渲染到这些边界。原型为演示方便只画 1–12 节，不能照搬。
- **容量**：`pkrs` 为容量、`xkrs` 为已选人数；已满课程仍可加入方案，只显示「已满」标记，不阻止。
- **同一课程可多选教学班**：已选的多个教学班都在课表中显示（重叠时段并排分栏）；多选时可把某一班以外的其他已选班「淡化」，淡化仅影响展示、不改变冲突判定；全部已选班都会带入自动选课目标。
- **学生身份**：本期在根目录 `config.json` 中配置 `grade`/`major`/`class_name`，用 `fzmc`、`ktmc` 匹配「本学期计划选课」。账号密码等敏感配置须加入 `.gitignore`，不得入库。
- 数据约定：真实选课数据按项目组决定直接入库；公开仓库前需确认无个人敏感信息。

## 前端约定

- **A 版「经典双栏」是唯一正式方案**；B/C 仅作设计参考，不进入实现。
- 正式页面 `templates/app.html` 从 `/api/data` 取真实数据，已选方案存 `localStorage`（键 `courseplanner.selected.v1`），课表/冲突全部前端计算。原型 `ui-mockup.html` 仍是硬编码演示数据，只用于设计参考，不要把它当数据源。
- `/api/data` 合约：`courses[]`（`code/name/credits/nature/category/type/raw_type/classes[]`）、`types[]`（`key/label/full/count`）、`max_period`、`total_courses`、`total_classes`、`semester`、`source`（`latest`/`archive`）、`updated_at`。每个教学班含 `id/kcid/section/teacher/time/room/capacity/enrolled/weeksText/sessions[]`（`section` 来自 `ktmc`/`fzmc`，体育俱乐部各班以它区分篮球、排球等内容；`kcid` 来自 `jx02id`，供自动选课使用）；`sessions` 为 `{day,start,end,weeks[]}`。
- 自动选课 API：`POST /api/selection/start`、`POST /api/selection/stop`、`GET /api/selection/status`、`POST /api/selection/verify`；凭据复用进程内存 `CREDENTIALS`，不落盘；自动选课与爬取任务互斥。抢到某个教学班后，其他待抢课程中与之时间冲突的教学班自动移出抢课列表（状态 `removed`），互不冲突的课程组才并发提交。时间窗口外任务自动休眠，并在窗口开始前 1 分钟自动唤醒准备（`selector.WAKE_LEAD_SECONDS`）。
- 视觉规范：暖白纸张底色；计划内深绿、跨专业琥珀、公选紫、实验蓝、冲突红；卡片 10–18px 圆角；数字使用等宽数字。

## 协作约定

- 使用中文回答。
- 提交信息不添加 Claude/AI 署名，贡献记录只显示本人。
- 未经用户明确批准，不修改项目目录以外的文件。
