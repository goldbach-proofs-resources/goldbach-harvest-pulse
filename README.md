# Goldbach Harvest Pulse

**第三方只读外挂归档播报中心**：零改动主站（`goldbach-web`）与 CI（`goldbach-ci`），单点增量追踪 [`CGandGameEngineLearner/goldbach-proofs`](https://github.com/CGandGameEngineLearner/goldbach-proofs) `main` 归档证明与反驳，一源三用：

1. **静态增量事件源 (`data/events/latest.json`)**：字段对齐 [`goldbach-web#362`](https://github.com/Goldbach-Proofs/goldbach-web/issues/362)（`schema_version = 1`、单调 `seq` 游标、确定性 `event_id`），供 [`OurGoldbachProofs/goldbach-harvest`](https://github.com/OurGoldbachProofs/goldbach-harvest) 下游仓库做 **2 秒短路触发**，避免各仓定时全量扫主站。
2. **离线自包含收割小报 & 矢量战报海报**：定时生成 `.html`（ProofMesh 风格，零外部请求、支持筛选/暗色/打印）、`.md`、`.json` 与 1080px 竖版 `.poster.svg`（Actions 中自动导出高清 `.poster.png`，可直接发微信/QQ/知乎）。
3. **反驳告警 (`*.alerts.json`)**：独立高亮 `task.refuted` 事件，防止已归档的反驳引理被下游误收割或遗漏清理。

> **只读立场**：本项目始终对主仓与主站保持只读，不创建主站 Issue/PR/评论，也不承担 Lean 核验裁决；最终收割校验由下游 `goldbach-harvest` 回源 `goldbach-proofs` `main` 哈希与依赖闭包完成。

---

## 快速开始（纯 Python 3.11+ 标准库，零依赖）

### 1. 离线一键体验（Demo）

```bash
python3 pulse.py demo --output demo-out
```

会在 `demo-out/` 跑完完整 `sync → latest.json → digest → poster.svg → site` 链路，生成：
- `demo-out/data/events/latest.json`（机器增量源）
- `demo-out/reports/2026-12-21.html`（离线交互式小报）
- `demo-out/reports/2026-12-21.md`（周报/群聊 Markdown）
- `demo-out/reports/2026-12-21.poster.svg`（矢量战报海报；若本机装有 `rsvg-convert` 自动同步输出 `.poster.png`）
- `demo-out/reports/2026-12-21.alerts.json`（反驳告警清单）
- `demo-out/site/index.html`（GitHub Pages 静态站）

### 2. 真实公开只读增量同步

```bash
# 可选设置 GH_TOKEN 提升 GitHub API 配额。首次采样可回退到免配额 Atom + patch 源。
python3 pulse.py sync --data-dir data --max-commits 30

# 生成当日/本周/快照小报与海报
python3 pulse.py digest --data-dir data --output reports --period daily
python3 pulse.py digest --data-dir data --output reports --period weekly
python3 pulse.py digest --data-dir data --output reports --period snapshot --window-events 20

# 构建 GitHub Pages 静态站点（同时发布小报与 events/latest.json）
python3 pulse.py build-site --data-dir data --reports reports --output _site
```

首次同步只采样最近的 `--max-commits` 条提交。有游标后，按 [GitHub 比较接口的时间顺序](https://docs.github.com/en/rest/commits/commits#compare-two-commits)分批追赶。每次最多检查指定数量的新提交。若 `data/state.json` 的 `pending_compare` 非空，下一次同步会从同一区间继续，可重复执行上面的同步命令直到清空。区间未完成时，当前提交只表示处理进度。Atom 不能确认合并引入的旧提交，发现新 HEAD 时须等 REST 恢复后继续。请勿用 `--ignore-state` 补漏，该选项会重新取最近的样本。

任务详情暂时不可用时，系统在 `retry_shas` 中仅保存公开提交 SHA，每次额外轮询最多 3 条，包括上游未更新时。恢复的事件会获得新序号，并按原发生日期入账。长期未恢复的 SHA 需检查源端可用性。已被旧版本跳过的历史提交需要另行对账。

### 3. 下游仓库 2 秒短路判定（配合 `goldbach-harvest`）

外部发题仓库在真正检出 `goldbach-proofs` 之前，先执行一次轻量匹配：

```bash
python3 pulse.py check-match \
  --feed https://goldbach-proofs-resources.github.io/goldbach-harvest-pulse/events/latest.json \
  --harvest-config harvest.toml \
  --after seq:42
```

- 先检查 `needs_backfill`。若为真，必须按日分片补齐缺口、核对序号后再推进游标。重试事件可能写入较早日期的分片。
- 未缺页且 `matched_count == 0` 时，直接结束，**0 次大仓 checkout、0 次主站 API 扫描**。
- `matched_count > 0`：把输出的 `focus_task_ids` 传给 `goldbach-harvest --focus-task-id` 定向收割。

### 4. 可选只读 SQLite 快照模式

若维护者后续提供只读数据库快照，可直接切换数据源，下游事件流、小报与海报零改动：

```bash
python3 pulse.py sync --source-mode sqlite --sqlite-path /path/to/readonly.sqlite3 --data-dir data
```

---

## 数据链路（为何零鉴权且不压主站）

1. **变化探测**：带 `If-None-Match`（ETag）查询 `goldbach-proofs` `main` HEAD（无新提交 304 秒退）+ `HEAD /verified-imports.json`（0 字节拿 CDN SHA）+ 公开 `GET /api/v1/overview`。
2. **提交解析**：解析 `ci-v4/merge-train` 规范化归档提交头（`Verify <task_id> (<module>)` + `CI-Job / Kind / Contributor / Model / Harness`），并扫描新增 `.lean` 的 `import` 识别 `ready` vs `needs_shim`（GRH 依赖）。
3. **单题补全**：仅对本轮新增的 `task_id` 调公开免鉴权的 `GET /api/v1/tasks/<task_id>`（带 gzip），获取权威 `status`（区分 `proved` / `refuted`）、`visibility == "public"` 过滤、`source`、`desk`、`route_id`、`entry_sha256`、`points` 与中文题面。

---

## 离线测试

```bash
python3 -m compileall -q pulse.py src tests
python3 -m unittest discover -s tests -v
```

---

## 许可证

Apache-2.0
