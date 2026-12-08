# OPENSOURCE-REFS.md — 开源调研（六道关，2026-11-25 实测 GitHub API）

π 规矩：任何项目先过开源调研。本项目 v0.1 施工与本调研并行，调研结论在互检轮强制对表：两个 agent 互检时必须逐项比对本文件「可借鉴点」，偏离处在回执中列明理由，Agent 裁定。

| 候选 | 热度/最近更新 | 许可证（原文口径） | 判定 | 可借鉴点（只学设计，洁净自研） |
|---|---|---|---|---|
| frappe/erpnext | ★41,617，2026-11-25 当日仍在推 | GPL-3.0 | 主参考 | 制造域数据模型：Work Order / BOM / Job Card / Stock Entry 的单据拆分；库存以 Stock Ledger Entry 流水记账、余额为派生值（与本项目「只走流水」铁律同向）；MRP 以 Production Plan 按 BOM 展开出物料需求与采购建议（与 v0.1 简易 MRP 同构，校验字段口径用） |
| odoo/odoo | ★56,082，2026-11-25 当日仍在推 | LGPL-3.0（根 LICENSE 原文已于 2026-11-24 核；API 显示 NOASSERTION 不采信） | 架构参考 | 模块边界：sale/purchase/stock/mrp 解耦 + mail.thread 式的单据动态流（chatter）——对应本项目「单据状态变→自动落待办/消息」的设计；mrp 的 Work Order 与 Work Center 分离留给 v0.2 MES |
| Dolibarr/dolibarr | ★7,898，2026-11-25 当日仍在推 | GPL-3.0 | 备选参考 | 中小企业取向的模块开关与权限粒度；MRP 模块（mrp）单据流可作对照，不深读 |
| Mes-Open/OpenMes | ★206，2026-11-24 仍在更新 | AGPL-3.0 | 只学设计（v0.2 MES 参考） | 工单派工/报工/设备状态的 MES 领域划分；AGPL 不复用代码 |
| metaxk-company/free-mes | ★457，2026-03-07 | GPL-3.0 | 只学设计（v0.2 MES 参考） | 国内制造业 MES 的车间术语与单据习惯（派工单/报工单/检验单命名），对照本项目中文单据口径 |
| ricefishtech/industry4.0-mes | ★518，2026-02-12 | 无 LICENSE | 一票否决复用，只读思路 | 仅看其模块清单，不抄代码 |

未入选说明：Tryton 本轮 API 未取到数据（未核实，不引用）；其余低星 MES 多为多年未更新或无许可证，按六道关淘汰。

## 对 v0.1 的三条校验口径（互检必查）

1. 库存：余额必须是流水的派生/缓存且只能由流水更新（ERPNext Stock Ledger 模式）——查 stock.py 有无绕过流水改余额的路径。
2. 单据动态：每次状态推进应同时产生事件记录 + 待办/消息（Odoo chatter 模式）——查 sales/plan/quality 的 transition 是否都落了 workflow/inbox。
3. MRP：展开结果落表可追溯到计划与 BOM 版本（ERPNext Production Plan 模式）——查 mrp_runs/mrp_lines 是否保留 bom_id/version 溯源字段；缺失列为互检问题。
