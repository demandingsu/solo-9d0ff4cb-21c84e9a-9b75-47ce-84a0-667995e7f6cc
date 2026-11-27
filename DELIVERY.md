# 交付说明（实现 / 验证 / 未完成）

## 本次修复：更正单必须给出“当次生效时”的答案编号

### 问题

教务员按已生效更正单安排重评时，拆拼新生成的答案已经可以被领取（`answer`
表中有真实 `answer_id`），但更正单（生效响应、详情、列表）里对应项的
`answer_id` 一律是 `null`，无法按单领题。根因在 `_reconcile_conn`：
生效时把实际编号写到了入参 `norm` 上，而返回并存档的是此前由
`_build_plan_conn` 生成的另一份 `plan` 结构，两者不是同一对象，编号丢失。

### 修复内容

- **`app/service.py`**
  - `_reconcile_conn` 改为以 `plan.assignments` 为权威工作副本（按有序块
    `seq_key` 定位方案项）：拆拼/调序**新生成**的答案把实际 `answer_id`
    回写到对应方案项；**原样保留**（含换卷）的答案回写原编号；**空卷**保持
    `null`。返回的 plan 与写入 `correction.plan_json` 的即同一份带编号数据。
  - 同一写事务内把每项的“当次编号”固化进新表 `correction_answer`。
  - `_correction_row_to_dict` 读取已生效单时用快照覆盖 `plan.assignments`
    的 `answer_id`，并新增 `effective_answers` 快照字段；详情、列表走同一逻辑。
  - 已生效暂存单幂等重试（`POST /corrections/{id}/apply`）改为返回经快照
    合并的同一 plan，保证与首次生效结果完全一致。
  - verify / stage 路径不生成答案，`needs_grading` 项仍为 `null`（未改动）。
- **`app/db.py`**
  - 新表 `correction_answer(correction_id, paper_no, position, answer_id,
    seq_key, disposition, created_at)`，主键 `(correction_id, paper_no)`，
    并对 `answer_id` 建索引。
  - 启动迁移 `_backfill_correction_answers`：沿用旧 SQLite 数据卷时，为历史
    已生效单补建快照。拆拼新答案按一直存在的 `answer.born_correction_id`
    找回（该出生登记不可变，答案事后作废/同块重拼也不影响匹配）；原样保留项
    从旧 `plan_json` 取原编号；空卷为 NULL。迁移幂等，可重复重启。
- **为什么旧单不受后续变化影响**：快照在生效事务内固化，之后答案换卷只改
  `answer.current_paper_no`、作废只改 `answer.status`、同块重拼只会插入带新
  `born_correction_id` 的新答案行，均不回写历史快照，因此旧单永远指向当次身份。
- **测试/文档**：新增 `tests/test_correction_answer_ids.py`（5 个用例）；
  `scripts/smoke.py` 新增 18 项 HTTP 检查（按单上编号领题、详情/列表回查、
  作废重拼后旧单不变、暂存单重试同编号）；README 补充编号规则与演示步骤。

---

## 已实现

一个可直接 `docker compose up --build` 启动的 FastAPI + SQLite 服务，全部围绕“同一题”：

- **基础数据**
  - 原扫描块批量登记（`POST /blocks`，幂等，可带文字内容供教师评阅）、列表与当前归属。
  - 按卷录入有序块串：`PUT /papers/{卷号}/blocks`；另有 `POST /assignments` 整批录入。
  - 录入时未登记的块号自动成为“原扫描块”；同卷重复块、跨卷抢块均被拒绝。
- **教师领取与交分**
  - `POST /claims` 按队列领取答案，响应**不含卷号**（测试用醒目卷号断言整个响应文本不泄露）。
  - 返回整数**领题号 `claim_no`**；`POST /claims/{id}/score`（兼容 PUT、`POST /scores`）凭号交分。
  - 支持重复交分（旧分 `superseded` 留痕）、查询领题号状态、释放领取、按 `answer_id` 指定领取。
- **整批更正（核心）**
  - `POST /corrections` 提交 `{assignments:[{paper_no, blocks:[...]}]}`；只允许原扫描块，
    且全部原块**恰好一次**：未知块 / 缺失块 / 重复块 / 同批重复卷都有结构化错误。
  - **完整有序序列不变** → 同一答案身份：评分与领题号随答案迁移，支持“换卷也一样”。
  - **拆分 / 合并 / 调序** → 旧答案、旧领题号、有效评分全部置 `void`，生成新的待评答案。
  - 作废身份不再参与序列匹配，因此**后来拼回原样仍是新身份、仍须重评**。
  - `POST /corrections/verify` 只核对出方案；`mode=stage` 暂存，
    `POST /corrections/{id}/apply|cancel` 控制生效/取消。
  - 核对暂存期间旧领题号照常交分；生效后作废领题号交分返回 `409 CLAIM_VOID`。
  - 更正的校验 + 归卷重写 + 身份/领题号/评分迁移在**单个 `BEGIN IMMEDIATE` 事务**内，
    失败整体回滚，不留更正单、不动归卷与已入账评分。
- **查询**
  - `GET /papers/{卷号}`：`scored + score` 或 `pending + grading_status(unclaimed/claimed)`
    或 `empty`，并返回当前领题号、评语、有序块列。
  - `GET /papers`、`/overview`、`/blocks`、`/claims`、`/corrections` 等列表/总览。
- **交付/运维**
  - `Dockerfile`（python:3.11-slim、非 root、volume `/data`、HEALTHCHECK）。
  - `docker-compose.yml`（端口默认 8000，可用 `HOST_PORT` 覆盖；命名卷持久化；健康检查）。
  - 交互式文档 `/docs`（含请求示例）、`/redoc`、`/openapi.json`。
  - `POST /admin/seed-demo` 一键造演示数据、`POST /admin/reset?confirm=true` 清空自测。
  - `README.md` 含规则表、Compose/本地启动、curl 走查、API 与错误码速览。

## 已验证

在本工作区用 Python 3.11（依赖安装在独立用户目录，未改动系统环境）实际执行：

1. **pytest：41 个用例全部通过**（`python -m pytest tests/ -q`）。原 36 个用例
   （健康检查、录入冲突、盲领/交分、原样换卷保分、拆拼调序作废、拼回仍重评、
   4 类非法更正回滚、stage 窗口、apply 幂等/cancel、并发串行化）全部保持通过；
   新增 5 个用例覆盖：
   - 直接生效响应/详情/列表三处当次编号一致，新答案可凭编号领取，原样项沿用
     原编号，空卷为 null；
   - verify / stage 不预填编号，stage 生效后才有编号且幂等重试同编号；
   - 后续换卷/作废/同块重拼后，旧更正单详情与列表仍指向当次编号；
   - 快照在答案本体被置 void 后仍保留其当次 `answer_id`；
   - 模拟旧数据卷（删除快照表、抹掉旧 plan_json 编号）重启后，迁移按
     `born_correction_id` 找回当次编号，二次重启结果稳定且业务数据完好。
2. **真实 uvicorn HTTP 冒烟：88 项检查全部通过**
   （按 Dockerfile 的 `CMD` 实跑 `uvicorn app.main:app`，
   `python scripts/smoke.py http://127.0.0.1:8000`，脚本仅用标准库），
   完整走了“登记→录入→盲领→交分→原样换卷保分→拆分（带编号、按编号领重评）
   →拼回仍重评→旧单回查编号不变→非法更正回滚→stage 窗口→apply 幂等同编号
   →总览”。
3. **持久化 / 重启**：用同一 SQLite 文件写入含 3 张更正单的数据后杀掉进程，
   以相同 `DB_PATH` 重新启动服务，旧单快照编号与当前归卷均可正常回查；
   直接打开库文件可见 `correction_answer` 各行与响应一一对应。
4. 服务日志中冒烟期间只有预期的 `200/409/422`，无 traceback / 500。
5. `docker-compose.yml` 已用 PyYAML 解析校验语法与端口/卷/健康检查结构。

## 未完成 / 受环境限制未验证

- **本运行环境没有安装 docker / docker compose（无 root、无 docker.sock，
  无法自行安装），因此 `docker compose up --build` 未在本机实际跑过**。
  替代验证：按 Dockerfile 的 `CMD` 用等价的
  `uvicorn app.main:app --host 0.0.0.0 --port 8000` 实跑并通过全部 88 项 HTTP
  冒烟；另用同一 SQLite 文件杀进程重启验证了命名卷持久化与历史单迁移；
  requirements 版本即实测版本，compose YAML 已解析校验。镜像构建/容器健康检查
  需在有 Docker 的环境最终确认一次（预期无问题；`/docs` 已在实跑服务上验证可打开）。
- 需求未要求登录鉴权，因此“教务员 / 教师”只通过字段（`teacher_id`）和路径语义区分，
  **没有做身份认证与权限控制**；如公网部署需另加鉴权。
- “扫描块”只保存块号与可选文字 `content`，**没有做扫描图片/文件上传与对象存储**；
  教师在 `/docs` 看到的是块号序列和文字内容。若要原图评阅，可在 `block` 上加 URL/对象键。
- 按题意服务被设计成**单题**（顶部有单例 question，可改标题/满分但不区分多题）；
  没有实现多题目隔离。
- 评分默认不设上限（避免误拒不同试卷的分值），仅拒绝非有限数值与负分；
  通过 `PUT /question` 设置 `full_score` 后，交分超过满分会返回 `422 SCORE_OUT_OF_RANGE`。
- 未配置 CI workflow；测试以仓库内 pytest + 冒烟脚本形式交付。
