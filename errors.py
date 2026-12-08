"""把领域层抛上来的技术异常，翻成用户能照做的一句话。

领域层（stock / mes / sales ...）的消息是给日志、接口和单元测试看的：英文、
带表 id、带浮点噪声（`delta=-9999.0`）。用户看到这些等于没看到——他不知道
是哪张单、还剩多少、下一步该找谁。

这一层只做一件事：认出常见拒绝原因，换成一句中文 + 具体数字 + 下一步。
认不出来的（含 SQLite/框架异常）统一给一句「操作没有完成」，原始英文只进
stderr 日志，不上页面。反过来，消息本身已经是中文的（app.py 自己抛的那些）
原样放行，不重复包装。

两类规则：
1. 精确规则——能算出「还剩多少 / 差多少」的，一定算出来告诉用户，别让他自己减；
2. 通用家族——`X not found`、`... status 'draft'`、`X is required` 这类模板句，
   靠名词/状态/字段词典换成中文。领域层新增同类消息自动被覆盖，不用逐条登记。
"""

from __future__ import annotations

import re
import sys
from decimal import Decimal, InvalidOperation

# 认不出来的技术异常，页面上只出现这一句；细节留在 stderr。
FALLBACK = "操作没有完成，请检查填写内容后重试。"

_CJK = re.compile(r"[\u4e00-\u9fff]")

# 单据 / 主数据名词：`Sales order 12 not found` → 销售单不存在
NOUNS = {
    "Customer": "客户", "Partner": "往来单位", "Supplier": "供应商",
    "Sales order": "销售单", "Sales line": "销售明细行",
    "Quotation": "报价单", "Delivery": "发货单", "Delivery line": "发货明细行",
    "Purchase order": "采购单", "Purchase line": "采购明细行",
    "Production plan": "生产计划", "Work order": "工单", "Operation": "工序",
    "Item": "物料", "Parent item": "上级物料", "Component item": "组件物料",
    "Warehouse": "仓库", "Stocktake": "盘点单", "Stock freeze": "库存冻结",
    "Freeze": "库存冻结", "Equipment": "设备", "Repair": "维修单",
    "Inspection": "检验单", "Case": "质量案件", "Approval": "审批单",
    "Todo": "待办", "Message": "消息", "User": "用户", "BOM": "BOM",
}

# 状态码：`Cannot post delivery in status 'draft'` → 当前状态（草稿）不允许这一步
STATUSES = {
    "draft": "草稿", "confirmed": "已确认", "planned": "已计划", "shipped": "已发货",
    "released": "已下达", "in_progress": "进行中", "completed": "已完工",
    "closed": "已关闭", "cancelled": "已取消", "done": "已完成",
    "ordered": "已下单", "partial": "部分到货", "received": "已到货",
    "counted": "已盘点", "adjusted": "已调整", "posted": "已过账",
    "sent": "已发送", "accepted": "已接受", "rejected": "已驳回",
    "pending": "待审批", "approved": "已批准", "frozen": "已冻结",
    "scrapped": "已报废", "expired": "已过期", "open": "进行中",
}

# 字段名：`Item code is required` → 请填写物料编码
FIELDS = {
    "Item code": "物料编码", "Item name": "物料名称",
    "Partner code": "往来单位编码", "Partner name": "往来单位名称",
    "Warehouse code": "仓库编码", "Warehouse name": "仓库名称",
    "Equipment code": "设备编码", "Equipment name": "设备名称",
    "Case title": "案件标题", "title": "标题", "Step name": "工序名称",
    "Routing version": "工艺版本", "Repair description": "维修说明",
    "user_role": "处理角色", "to_role": "接收角色", "applicant": "申请人",
    "approver": "审批人", "warehouse_id": "仓库", "safety_stock": "安全库存",
    "cost_cents": "成本", "ref_type": "关联单据类型", "ref_id": "关联单据",
}


def _qty(text: str) -> str:
    """把 150.0 / 9999.0 / 2.50 这类浮点输入写成 150 / 9999 / 2.5。"""
    try:
        value = Decimal(str(text))
    except (InvalidOperation, ValueError):
        return str(text)
    # 小数最多两位（系统口径），去掉尾随 0 才能去掉浮点噪声
    text = format(value.quantize(Decimal("0.01")), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _left(total: str, done: str) -> str:
    try:
        gap = Decimal(str(total)) - Decimal(str(done))
    except (InvalidOperation, ValueError):
        return ""
    return _qty(str(gap))


def _noun(text: str) -> str:
    return NOUNS.get(text.strip(), text.strip())


def _status(code: str) -> str:
    return STATUSES.get(code, code)


def _field(text: str) -> str:
    key = text.strip()
    if key in FIELDS:
        return FIELDS[key]
    # `Duplicate equipment code:` 这类全小写写法也归到同一个词条
    lowered = {name.lower(): label for name, label in FIELDS.items()}
    return lowered.get(key.lower(), key)


def _stock_short(*groups: str) -> str:
    """Insufficient stock ... current=A, available=B, delta=D（available 可能没有）。"""
    if len(groups) == 5:
        _item, _wh, current, available, delta = groups
        return (f"库存不足：这个仓库现有 {_qty(current)}，可用 {_qty(available)}，"
                f"本次要出 {_qty(abs(Decimal(delta)))}。")
    _item, _wh, current, delta = groups
    return (f"库存不足：这个仓库现有 {_qty(current)}，"
            f"本次要出 {_qty(abs(Decimal(delta)))}。")


def _over_report_wo(no: str, total: str, done: str, attempt: str) -> str:
    left = _left(total, done)
    return (f"超量报工：工单 {no} 共 {_qty(total)}，已报 {_qty(done)}，"
            f"本次填了 {_qty(attempt)}" + (f"，最多还能报 {left}。" if left else "。"))


def _over_report_op(name: str, upstream: str, op_done: str, can: str, attempt: str) -> str:
    return (f"超量报工：工序「{name}」上游只完工 {_qty(upstream)}，本工序已报 {_qty(op_done)}，"
            f"本次填了 {_qty(attempt)}，最多还能报 {_qty(can)}。")


def _receive_over(qty: str, pending: str, no: str) -> str:
    return f"入库数量超过待入库量：工单 {no} 还剩 {_qty(pending)} 没入库，本次填了 {_qty(qty)}。"


def _over_delivery_line(ordered: str, shipped: str, attempt: str) -> str:
    left = _left(ordered, shipped)
    return (f"超量发货：这一行订了 {_qty(ordered)}，已发 {_qty(shipped)}，"
            f"本次填了 {_qty(attempt)}" + (f"，最多还能发 {left}。" if left else "。"))


# 精确规则：(正则, 生成器)。分组数即生成器入参个数。
_RULES: tuple[tuple[re.Pattern[str], object], ...] = (
    (re.compile(r"Insufficient stock for item \d+ in warehouse \d+: "
                r"current=(-?[\d.]+), available=(-?[\d.]+), delta=(-?[\d.]+)"),
     lambda c, a, d: _stock_short("", "", c, a, d)),
    (re.compile(r"Insufficient stock for item \d+ in warehouse \d+: "
                r"current=(-?[\d.]+), delta=(-?[\d.]+)"),
     lambda c, d: _stock_short("", "", c, d)),
    (re.compile(r"Insufficient stock.*for item \d+.*? warehouse \d+:.*?shortfall=(-?[\d.]+)"),
     lambda short: f"库存不足：还差 {_qty(abs(Decimal(short)))} 才够这次出库。"),
    (re.compile(r"Insufficient stock.*for item \d+.*? warehouse \d+:.*?"
                r"available=(-?[\d.]+), requested=(-?[\d.]+)"),
     lambda available, requested: (f"库存不足：可用 {_qty(available)}"
                                   f"（其余被冻结或占用），本次要出 {_qty(requested)}。")),
    (re.compile(r"Insufficient lot stock for item \d+ lot '([^']*)' in warehouse \d+: "
                r"current=(-?[\d.]+), delta=(-?[\d.]+)"),
     lambda lot, current, delta: (f"批次 {lot} 库存不足：这个批次现有 {_qty(current)}，"
                                  f"本次要出 {_qty(abs(Decimal(delta)))}。")),
    (re.compile(r"Over-report rejected for work order (\S+): "
                r"qty=(-?[\d.]+), done=(-?[\d.]+), attempt=(-?[\d.]+)"),
     _over_report_wo),
    (re.compile(r"Over-report rejected for operation '(.+?)': "
                r"upstream_done=(-?[\d.]+), op_done=(-?[\d.]+), "
                r"max_reportable=(-?[\d.]+), attempt=(-?[\d.]+)"),
     _over_report_op),
    (re.compile(r"Receive quantity (-?[\d.]+) exceeds pending quantity (-?[\d.]+) "
                r"for work order (\S+)"),
     _receive_over),
    (re.compile(r"Over-delivery rejected for sales line \d+: "
                r"ordered=(-?[\d.]+), shipped=(-?[\d.]+), attempt=(-?[\d.]+)"),
     _over_delivery_line),
    (re.compile(r"Over-delivery rejected for item \d+ on order (\S+): excess=(-?[\d.]+)"),
     lambda no, excess: f"超量发货：订单 {no} 的可发数量不够，还差 {_qty(abs(Decimal(excess)))}。"),
    (re.compile(r"Over-receipt rejected for line \d+: "
                r"ordered=(-?[\d.]+), already_received=(-?[\d.]+), attempt=(-?[\d.]+)"),
     lambda ordered, got, attempt: (
         f"超量收货：这一行订了 {_qty(ordered)}，已收 {_qty(got)}，本次填了 {_qty(attempt)}"
         + (f"，最多还能收 {_left(ordered, got)}。" if _left(ordered, got) else "。"))),
    (re.compile(r"Return quantity (-?[\d.]+) exceeds net issued quantity (-?[\d.]+) "
                r"for work order (\S+)"),
     lambda qty, net, no: (f"退料数量超过净领料量：工单 {no} 净领 {_qty(net)}，"
                           f"本次要退 {_qty(qty)}。")),
    (re.compile(r"Only in_progress work orders can accept (?:reports|operation updates) "
                r"\(got '(\w+)'\)"),
     lambda code: f"只有「进行中」的工单才能报工，这张工单现在是「{_status(code)}」。"),
    (re.compile(r"Quotation \d+ already converted to order \d+"),
     lambda: "这张报价单已经转过销售单了，不能重复转。"),
    (re.compile(r"Only accepted quotations can be converted \(got '\w+'\)"),
     lambda: "只有「已接受」的报价单才能转销售单。"),
    (re.compile(r"Direct transition to '(\w+)' is not allowed; use post_delivery\(\)"),
     lambda _to: "发货要通过「发货单 → 过账」完成，不能直接把订单改成已发货。"),
    (re.compile(r"Delivery \d+ has no lines to post"), lambda: "这张发货单还没有明细行，先加行再过账。"),
    (re.compile(r"Cannot receive finished goods for work order \d+ in status '(\w+)'; "
                r"it must be completed first"),
     lambda code: f"工单还没完工（当前「{_status(code)}」），不能入库成品。"),
    (re.compile(r"Cannot issue material to work order \d+ in status '(\w+)'"),
     lambda code: f"工单当前「{_status(code)}」，不能领料。"),
    (re.compile(r"Cannot complete work order \d+ before done_qty equals qty"), 
     lambda: "还有没报工的数量，不能直接完工。"),
    (re.compile(r"Cannot complete work order \d+ while operations are unfinished"),
     lambda: "还有工序没报完工，不能整单完工。"),
    (re.compile(r"Work order \d+ has routing operations; please report progress per operation"),
     lambda: "这张工单走了工艺路线，报工要按工序报，不能整单报。"),
    (re.compile(r"Operation \d+ \(\w+\) is outsource; use send_outsource / receive_outsource"),
     lambda: "这道工序是委外工序，请用「委外发出 / 委外收回」。"),
    (re.compile(r"Operation \d+ \(\w+\) is internal; use report_operation"),
     lambda: "这道工序是内部工序，请用「工序报工」。"),
    (re.compile(r"Outsource operation \d+ has no snapshotted supplier"),
     lambda: "这道委外工序没有记录供应商，请先补工艺路线里的供应商。"),
    (re.compile(r"Over-send rejected for outsource operation '(.+?)': "
                r"upstream_done=(-?[\d.]+), out_qty=(-?[\d.]+), "
                r"max_sendable=(-?[\d.]+), attempt=(-?[\d.]+)"),
     lambda name, up, out, can, attempt: (
         f"超量委外发出：工序「{name}」上游完工 {_qty(up)}，已发出 {_qty(out)}，"
         f"本次填了 {_qty(attempt)}，最多还能发 {_qty(can)}。")),
    (re.compile(r"Over-receive rejected for outsource operation '(.+?)': "
                r"out_qty=(-?[\d.]+), returned_qty=(-?[\d.]+), "
                r"max_receivable=(-?[\d.]+), attempt=(-?[\d.]+)"),
     lambda name, out, back, can, attempt: (
         f"超量委外收回：工序「{name}」已发出 {_qty(out)}，已收回 {_qty(back)}，"
         f"本次填了 {_qty(attempt)}，最多还能收 {_qty(can)}。")),
    (re.compile(r"Stocktake \d+ must be in '\w+' status to finish counting"),
     lambda: "这张盘点单已经结束录入了，不能重复结束。"),
    (re.compile(r"Stocktake \d+ must be in '\w+' status to adjust"),
     lambda: "盘点单还没结束录入，先「结束录入」再执行调整。"),
    (re.compile(r"Stocktake \d+ has no lines to adjust"), lambda: "这张盘点单没有可调整的行。"),
    (re.compile(r".*no counted lines.*"),
     lambda: "还没有录入任何实盘数量，先填至少一行再结束录入。"),
    (re.compile(r"Stock freeze \d+ is already '(\w+)' and cannot be (?:released|scrapped)"),
     lambda code: f"这条冻结记录已经是「{_status(code)}」，不能再处置。"),
    (re.compile(r"Freeze \d+ (?:does not belong to|belongs to another)"), 
     lambda: "这条冻结记录不属于当前单据，请刷新页面后重试。"),
    (re.compile(r"Freeze quantity (-?[\d.]+) exceeds available stock (-?[\d.]+)"),
     lambda qty, avail: f"冻结数量超过可用库存：可用 {_qty(avail)}，本次要冻 {_qty(qty)}。"),
    (re.compile(r"Case \d+ is already closed"), lambda: "案件已关闭，不能再改。"),
    (re.compile(r"Cannot delete case \d+ with active stock freezes; release or scrap first"),
     lambda: "这个案件还有未处置的库存冻结，先放行或报废再删除。"),
    (re.compile(r"Approval \d+ already decided"), lambda: "这条审批已经处理过了，不能重复审批。"),
    (re.compile(r"Todo \d+ is already done"), lambda: "这条待办已经完成过了。"),
    (re.compile(r"Stock move quantity cannot be zero"), lambda: "数量不能为 0。"),
    (re.compile(r"Stock adjustment \(kind='adjust'\) requires a non-empty note"),
     lambda: "库存调整必须填写原因。"),
    (re.compile(r"Inbound move '\w+' requires positive qty"), lambda: "入库数量必须大于 0。"),
    (re.compile(r"FIFO outbound requires an outbound kind"),
     lambda: "出库类型无效，请刷新页面后重试。"),
    (re.compile(r"BOM cannot reference its own parent item as a component"),
     lambda: "BOM 不能把自己当组件。"),
    (re.compile(r"Password must be at least (\d+) characters"), lambda n: f"密码至少 {n} 位。"),
    (re.compile(r"No valid fields provided for update"), lambda: "没有需要修改的内容。"),
)

# 通用家族：领域层新增同类消息自动被覆盖，不用逐条登记。
_FAMILIES: tuple[tuple[re.Pattern[str], object], ...] = (
    # Sales order 12 not found / Operation 3 not found for work order 9
    (re.compile(r"^([A-Z][\w ]*?) \d+ not found(?: for .+)?$"),
     lambda noun: f"{_noun(noun)}不存在，可能已被删除，请刷新页面后重选。"),
    # Partner 3 is not a customer / (kind=supplier)
    (re.compile(r"^Partner \d+ is not a (customer|supplier)(?: \(kind=\w+\))?$"),
     lambda kind: f"这个往来单位不是{'客户' if kind == 'customer' else '供应商'}，请在主数据里改类型。"),
    # Cannot add lines to sales order in status 'draft' / Cannot post delivery in status 'x'
    (re.compile(r"^Cannot .+? in status '(\w+)'$"),
     lambda code: f"当前状态是「{_status(code)}」，不允许这一步，请刷新页面看最新状态。"),
    # Cannot receive against purchase order in status 'x'
    (re.compile(r"^Cannot .+? against .+? in status '(\w+)'$"),
     lambda code: f"当前状态是「{_status(code)}」，不允许这一步，请刷新页面看最新状态。"),
    # Sales order 3 must be in 'planned' status to deliver (got 'confirmed')
    (re.compile(r"^\w[\w ]*? \d+ must be in '\w+' status to .+? \(got '(\w+)'\)$"),
     lambda code: f"当前状态是「{_status(code)}」，还不能做这一步，请先走完前一步。"),
    # Item code is required / title is required
    (re.compile(r"^([\w][\w ]*?) is required$"),
     lambda name: f"请填写{_field(name)}。"),
    # Item name cannot be empty
    (re.compile(r"^([\w][\w ]*?) cannot be empty$"),
     lambda name: f"{_field(name)}不能为空。"),
    # Duplicate item code: X
    (re.compile(r"^Duplicate ([\w][\w ]*): (.+)$"),
     lambda name, value: f"{_field(name)}「{value}」已存在，换一个。"),
    # Invalid item kind: x / Invalid step_type: x
    (re.compile(r"^Invalid [\w ]+: .*$"), lambda: "选项无效，请刷新页面后重新选择。"),
    (re.compile(r"^\w[\w ]* must be (?:a non-negative|a finite|positive|finite).*$"),
     lambda: "数量必须大于 0（最多两位小数）。"),
    (re.compile(r"^\w[\w ]* (?:cannot be negative|must be finite and >= 0)$"),
     lambda: "不能填负数。"),
    (re.compile(r"^\w[\w ]* cannot be negative$"), lambda: "不能填负数。"),
    (re.compile(r"Report hours cannot be negative"), lambda: "工时不能填负数。"),
    (re.compile(r"^\w* ?quantity (?:must be positive|cannot be negative)$"),
     lambda: "数量必须大于 0。"),
    (re.compile(r"quantity (?:must be positive|cannot be negative)"), lambda: "数量必须大于 0。"),
    # ref_type is required when ref_id is specified / warehouse_id is required to post delivery
    (re.compile(r"^([\w][\w ]*?) is required(?: to .+| when .+| unless .+)?$"),
     lambda name: f"请填写{_field(name)}。"),
    (re.compile(r"^Invalid [\w ]+$"), lambda: "参数无效，请刷新页面后重试。"),
    (re.compile(r"^Cannot freeze stock for closed case (\S+)$"),
     lambda no: f"案件 {no} 已关闭，不能再冻结库存。"),
    (re.compile(r"^.+ \d+ does not belong to .+$"),
     lambda: "这条记录不属于当前单据，请刷新页面后重试。"),
    (re.compile(r"^.+ item mismatch: .+$"), lambda: "明细行的物料对不上，请刷新页面后重选。"),
    (re.compile(r"^Item \d+ is not on .+ \d+$"), lambda: "这个物料不在这张单据上，请刷新页面后重选。"),
    (re.compile(r"^.+ \d+ has no lines$"), lambda: "这张单据还没有明细行，先加行再操作。"),
    (re.compile(r"spans multiple sales lines"), 
     lambda: "这一行对应多个销售明细，请先指定具体哪一行再过账。"),
    (re.compile(r"^Invalid .* numeric values.*$"), lambda: "数值填写有误，请检查后重填。"),
    (re.compile(r"^.+ requires? supplier_id$"), lambda: "委外工序必须选供应商。"),
    (re.compile(r"^.+ cannot specify supplier_id$"), lambda: "内部工序不能选供应商。"),
)


def humanize(error: BaseException) -> str:
    """异常 → 页面上那一句话。"""
    message = str(error).strip()
    if not message:
        return FALLBACK
    for pattern, build in (*_RULES, *_FAMILIES):
        match = pattern.search(message)
        if match is not None:
            return build(*match.groups())  # type: ignore[operator]
    if _CJK.search(message):
        # app.py 自己抛的中文校验消息，本来就是给用户看的
        return message
    # 落到这里说明没人认领：页面给通用中文，原文进日志，别让英文栈漏到用户眼前
    print(f"[mfg] 未翻译的业务异常: {type(error).__name__}: {message}", file=sys.stderr)
    return FALLBACK
