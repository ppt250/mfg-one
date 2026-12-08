# AGENTS.md — 本仓库协作规则

1. 开工前先读 `AGENT-MEMORY.md`（共享记忆），再读任务书指定的规格文件（BRIEF-vX.md、BLUEPRINT.md、DESIGN.md）。
2. 只改任务书授权的文件范围；数据层与应用层分工见 AGENT-MEMORY.md。
3. 回执末尾必须有一节「记忆回写建议」：本轮产生的新事实、口径变化、完成事项各一行，供集成方合并回写 AGENT-MEMORY.md。施工 agent 不直接修改 AGENT-MEMORY.md。
4. 与 AGENT-MEMORY.md 中「已定口径」冲突的做法一律不做；认为口径有误时在回执中提出，不自行更改。
5. **验收锁（2026-11-26 起）**：`acceptance/` 目录是 Agent 的集成验收资产（INTEGRATION-*.py、GOLDEN-CHAIN.py），施工与互检 agent 只许运行、**不许修改**；发现验收脚本本身有误时在回执中提出，由 Agent 修订。自身测试（tests/）的任何改动必须在回执中逐条声明改了哪条断言及理由。
