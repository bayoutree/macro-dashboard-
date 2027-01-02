# 本地 push 门禁（.githooks）

**为什么存在**：`data/` 新增文件未登记已发生 3 次——`file_tiers` 漏登、`rejected_points.json`、`qvix_rebuilt_raw.json`。
登记门禁（`tools/healthcheck/file_registry_gate.py`）早在 2027-01-02 就挂进了 `daily_update.yml`，
但那是 **CI 里机器人自己 commit** 的路径；人手 `git push` 走的是另一条路，那条路上一个拦截点都没有。
所以「门禁有了却没拦住人」不是门禁失效，是**手动路径上没装门禁**。

**启用（每份本地克隆一次）**：

```bash
git config core.hooksPath .githooks
```

**拦什么**（`pre-push`，秒级）：

| 门禁 | 拦的问题 |
| --- | --- |
| `file_registry_gate.py` | `data/**/*.json` 新增却没进 manifest / `file_tiers.json`；registry 与指标树口径不一致 |
| `anchor_placeholder_gate.py` | 日频序列出现 `null` / 占位值且不在台账豁免里 |
| `undefined_name_gate.py` | 脚本 F821 未定义名（改名后漏改引用） |
| `history_guard.py --baseline-ref HEAD` | 仅当本次推送改了 `data/*.json` 时跑（约 6-9 分钟）：点数减少、日期回退 |

**绕过**：不要用 `git push --no-verify`。某条门禁因既有红卡住时，先修门禁或修数据，并在群里报备；
绕过一次，这条线就重新变回装饰。
