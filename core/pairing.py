"""批量配对：把混合上传的票据记录按确定性规则配成报销组。

纯函数模块：不调 LLM、不碰 Django ORM（Decimal 除外），可独立单测。
输入 records：[{id, kind, amount, order_no, merchant_no, invoice_no, remark_order_no, file_hash}]，
kind ∈ invoice/payment/transfer/personal_transfer/refund/order/support/item/unknown，amount 为 Decimal/int/float/数字串
（入口统一转 Decimal，解析失败按 None）。支付记录与两类转账凭证合称付款凭证，金额配平、
退款挂组与证明材料命中按同一口径处理。file_hash 为文件字节的 sha256，duplicates() 用它识别
内容相同的文件，配对规则不使用。多余键（如 items_summary）忽略。

规则按序执行：
1. 单号互证：发票备注单号 = 支付平台单号/商户单号时归同组。同单号多张发票、多笔支付并入，
   一张发票命中多组支付时并为一组。同发票号码的多张发票视为重复拍摄并为一组。
2. 退款挂组：退款单号命中任一支付侧凭证的同名字段时挂入该凭证所在组。挂不上单号时，金额与
   某唯一组的支付侧合计相等（容差 AMOUNT_TOLERANCE）也挂入。仍挂不上进 unmatched。
3. 平台订单截图挂组：订单号或商户单号命中某个组里的支付记录、退款记录或发票备注单号时挂入
   该组，含单边发票组。命中多个组时不自动挂接，留在 unmatched。订单截图不参与金额配平。
4. 金额兜底：单边发票组与单边支付侧组总额配平，含一笔支付侧凭证对应多张发票的合付组合（发票侧
   组合总额 = 支付侧总额）。组合唯一（同一发票/支付侧不被多个匹配占用）时直接成组，否则连通后
   整体进 pending（待确认组，由用户在预览页手动并组）。
5. 证明材料挂组：不带平台单号与商户单号、金额大于 0 的证明材料，金额与某个含发票的组（发票加
   支付侧组或单边发票组）里某张发票或某笔支付侧凭证的金额相等（容差 AMOUNT_TOLERANCE）、整批
   只有一个组命中，且该金额在其他候选证明材料里也唯一时挂入该组。命中单边发票组时在 unmatched
   条目带 attach_to，由视图随组提交。多组命中、同额多张或没有命中时留在 unmatched。带平台单号
   或商户单号的证明材料不自动挂组，留给配对智能体重读核对类型。证明材料不参与金额配平，也不按
   单号挂组。
6. 剩余进 unmatched：发票找不到支付、支付找不到发票、退款找不到支付、订单截图与证明材料
   挂不上、unknown 未能识别类型。
"""

from collections import Counter
from decimal import Decimal, InvalidOperation

# 与 validation.AMOUNT_TOLERANCE 同值。独立定义以保持本模块零 Django 依赖
AMOUNT_TOLERANCE = Decimal("0.005")

# 规则 4 发票侧组合枚举的组件数上限，超过只做单张对单笔比对，避免子集枚举爆炸
MAX_SUBSET_ROOTS = 15

KIND_INVOICE, KIND_PAYMENT, KIND_REFUND, KIND_ORDER = "invoice", "payment", "refund", "order"
KIND_TRANSFER, KIND_SUPPORT = "transfer", "support"
KIND_PERSONAL_TRANSFER = "personal_transfer"
# 付款凭证：支付记录与两类转账凭证按同一口径参与金额配平与挂组
PAYMENT_SIDE_KINDS = (KIND_PAYMENT, KIND_TRANSFER, KIND_PERSONAL_TRANSFER)

REASON_NO_PAYMENT = "找不到对应支付记录"
REASON_NO_INVOICE = "找不到对应发票"
REASON_REFUND_NO_PAYMENT = "退款记录找不到对应支付记录"
REASON_ORDER = "平台订单截图不参与金额配平，请加入对应组"
REASON_ORDER_AMBIGUOUS = "平台订单截图单号命中多个组，请手动加入对应组"
REASON_SUPPORT = "证明材料金额没有唯一对应的组，请加入对应组"
REASON_SUPPORT_AMBIGUOUS = "证明材料同额多于一张，请加入对应组"
REASON_SUPPORT_NUMBER = "证明材料带平台单号或商户单号，请核对类型或加入对应组"
REASON_ITEM = "实物图不参与自动配对，请加入对应组"
REASON_UNKNOWN_KIND = "未能识别票据类型"


def pair(records):  # noqa: C901
    """按规则 1-6 配对。返回 {"groups", "pending", "unmatched"}。"""
    records = [dict(record) for record in records]
    for record in records:
        amount = record.get("amount")
        if amount is not None and not isinstance(amount, Decimal):
            record["amount"] = _to_decimal(amount)
    union = _Union([record["id"] for record in records])
    invoices = [r for r in records if r.get("kind") == KIND_INVOICE]
    payments = [r for r in records if r.get("kind") in PAYMENT_SIDE_KINDS]
    refunds = [r for r in records if r.get("kind") == KIND_REFUND]

    # 规则 1 单号互证：发票备注单号 ↔ 支付平台单号/商户单号
    payments_by_no = {}
    for payment in payments:
        for no in (_norm(payment.get("order_no")), _norm(payment.get("merchant_no"))):
            if no:
                payments_by_no.setdefault(no, []).append(payment["id"])
    for invoice in invoices:
        remark = _norm(invoice.get("remark_order_no"))
        if remark:
            for pid in payments_by_no.get(remark, []):
                union.union(invoice["id"], pid)

    # 规则 1b 同发票号码并组：同号视为同一张发票的重复拍摄
    invoices_by_no = {}
    for invoice in invoices:
        no = _norm(invoice.get("invoice_no"))
        if no:
            invoices_by_no.setdefault(no, []).append(invoice["id"])
    for ids in invoices_by_no.values():
        for rid in ids[1:]:
            union.union(ids[0], rid)

    # 规则 2a 退款单号挂组：退款单号命中任一支付的同名字段
    for refund in refunds:
        for no in (_norm(refund.get("order_no")), _norm(refund.get("merchant_no"))):
            for pid in payments_by_no.get(no, []):
                union.union(refund["id"], pid)

    # 规则 2b 退款金额兜底：金额与唯一组的支付合计相等
    components = _components(records, union)
    payment_sums = {root: _payment_side_total(members) for root, members in components.items()}
    for refund in refunds:
        amount = refund.get("amount")
        members = components[union.find(refund["id"])]
        if amount is None or _has_payment_side(members):
            continue
        candidates = [
            root
            for root, total in payment_sums.items()
            if total is not None and abs(total - amount) <= AMOUNT_TOLERANCE
        ]
        if len(candidates) == 1:
            union.union(candidates[0], refund["id"])
    components = _components(records, union)

    # 规则 3 平台订单截图挂组：订单号/商户单号命中某个组里的支付记录、退款记录或发票备注单号
    # 即挂入该组（含单边发票组）。命中多个组不自动挂接。订单不参与金额配平。
    order_number_roots = {}
    for root, members in components.items():
        if any(member.get("kind") == KIND_ORDER for member in members):
            continue
        for member in members:
            for no in _platform_numbers(member):
                order_number_roots.setdefault(no, set()).add(root)
    order_hits = {}
    for order in [r for r in records if r.get("kind") == KIND_ORDER]:
        hits = set()
        for no in _platform_numbers(order):
            hits |= order_number_roots.get(no, set())
        order_hits[order["id"]] = hits
        if len(hits) == 1:
            union.union(next(iter(hits)), order["id"])
    components = _components(records, union)

    # 规则 4 金额兜底：单边发票组与单边支付侧组总额配平（含一笔支付侧对多张发票的合付）。
    # 唯一匹配（发票组合、支付各不被其他匹配占用）直接并成一组。多候选连成连通块进 pending。
    invoice_only = {
        root: members
        for root, members in components.items()
        if _has_kind(members, KIND_INVOICE) and not _has_payment_side(members)
    }
    payment_only = {
        root: members
        for root, members in components.items()
        if _has_payment_side(members) and not _has_kind(members, KIND_INVOICE)
    }
    matches = _amount_matches(invoice_only, payment_only)
    iroot_use = Counter(iroot for iroots, _ in matches for iroot in iroots)
    proot_use = Counter(proot for _, proot in matches)
    link = _Union(list(components))
    for iroots, proot in matches:
        if proot_use[proot] > 1 or any(iroot_use[iroot] > 1 for iroot in iroots):
            for iroot in iroots:  # 多候选：连成连通块，交由下方整体判 pending
                link.union(iroot, proot)
        else:
            for iroot in iroots:  # 唯一匹配：直接并组（含多张发票合付一笔支付）
                union.union(iroot, proot)
    components = _components(records, union)

    # 含发票+支付的连通块即成组（规则 1/2/3 组 + 规则 4 唯一匹配）。多候选连通块整体待确认
    group_ids = {
        root: _ids(members)
        for root, members in components.items()
        if _has_kind(members, KIND_INVOICE) and _has_payment_side(members)
    }
    pending = []
    clusters = {}
    for root in list(invoice_only) + list(payment_only):
        clusters.setdefault(link.find(root), []).append(root)
    for roots in clusters.values():
        iroots = [root for root in roots if root in invoice_only]
        proots = [root for root in roots if root in payment_only]
        if not iroots or not proots:
            continue
        members = [
            member for root in roots for member in (invoice_only.get(root) or payment_only[root])
        ]
        pending.append(_ids(members))

    # 规则 5 证明材料挂组：金额与含发票的组里某张发票或某笔支付相等且唯一命中时挂入。
    # 单边发票组此时还只是未配对发票，挂上的证明材料在 unmatched 条目带 attach_to，由视图随组提交。
    pending_ids = {rid for ids in pending for rid in ids}
    target_amounts, solo_invoice = {}, {}
    for root, members in components.items():
        if not _has_kind(members, KIND_INVOICE):
            continue
        if {member["id"] for member in members} & pending_ids:
            continue
        target_amounts[root] = [
            member["amount"]
            for member in members
            if member.get("kind") in (KIND_INVOICE, *PAYMENT_SIDE_KINDS)
            and member.get("amount") is not None
        ]
        if root not in group_ids:
            solo_invoice[root] = next(
                member["id"] for member in members if member.get("kind") == KIND_INVOICE
            )
    support_roots, numbered_supports, ambiguous_supports = {}, set(), set()
    support_candidates = []
    for support in [record for record in records if record.get("kind") == KIND_SUPPORT]:
        if _norm(support.get("order_no")) or _norm(support.get("merchant_no")):
            # 带单号的证明材料可能是误判的支付记录，留给配对智能体重读改判，不自动挂组
            numbered_supports.add(support["id"])
            continue
        amount = support.get("amount")
        if amount is None or amount <= 0:
            continue
        support_candidates.append((support["id"], amount))
    for rid, amount in support_candidates:
        # 金额在候选证明材料里也必须唯一：同额多张不自动挂组，留给人工或模型建议
        same_amount = sum(
            1 for _, other in support_candidates if abs(other - amount) <= AMOUNT_TOLERANCE
        )
        if same_amount > 1:
            ambiguous_supports.add(rid)
            continue
        hits = [
            root
            for root, amounts in target_amounts.items()
            if any(abs(value - amount) <= AMOUNT_TOLERANCE for value in amounts)
        ]
        if len(hits) == 1:
            support_roots[rid] = hits[0]

    position = {record["id"]: index for index, record in enumerate(records)}
    groups = list(group_ids.values())
    groups.sort(key=lambda ids: min(position[i] for i in ids))
    pending.sort(key=lambda ids: min(position[i] for i in ids))
    for rid, root in support_roots.items():
        if root in group_ids:
            group_ids[root].append(rid)
    paired = {rid for ids in groups + pending for rid in ids}

    unmatched = []
    for record in records:
        rid = record["id"]
        if rid in paired:
            continue
        kind = record.get("kind")
        if kind == KIND_INVOICE:
            reason = REASON_NO_PAYMENT
        elif kind in PAYMENT_SIDE_KINDS:
            reason = REASON_NO_INVOICE
        elif kind == KIND_REFUND:
            members = components[union.find(rid)]
            reason = REASON_NO_INVOICE if _has_payment_side(members) else REASON_REFUND_NO_PAYMENT
        elif kind == KIND_ORDER:
            entry = {"id": rid, "reason": REASON_ORDER}
            if len(order_hits.get(rid, ())) > 1:
                entry["reason"] = REASON_ORDER_AMBIGUOUS
            else:
                # 已挂入单边发票组：带上发票 id，视图把订单截图并入该单边组一起提交
                invoice_id = next(
                    (
                        member["id"]
                        for member in components[union.find(rid)]
                        if member.get("kind") == KIND_INVOICE
                    ),
                    None,
                )
                if invoice_id is not None:
                    entry["attach_to"] = invoice_id
            unmatched.append(entry)
            continue
        elif kind == KIND_SUPPORT:
            if rid in numbered_supports:
                reason = REASON_SUPPORT_NUMBER
            elif rid in ambiguous_supports:
                reason = REASON_SUPPORT_AMBIGUOUS
            else:
                reason = REASON_SUPPORT
            entry = {"id": rid, "reason": reason}
            root = support_roots.get(rid)
            if root in solo_invoice:
                # 已挂入单边发票组：带上发票 id，视图把证明材料并入该单边组一起提交
                entry["attach_to"] = solo_invoice[root]
            unmatched.append(entry)
            continue
        elif kind == "item":
            reason = REASON_ITEM
        else:
            reason = REASON_UNKNOWN_KIND
        unmatched.append({"id": rid, "reason": reason})
    return {"groups": groups, "pending": pending, "unmatched": unmatched}


def duplicates(records):
    """本批次内的疑似重复组。

    证据：文件内容哈希（任意类型）、发票号码（仅发票）、平台单号或商户单号（仅支付与平台订单
    截图，同类型之间比对）。金额不参与，退款与支付的同名单号是配对证据而非重复，平台订单截图
    与支付记录同号同样不算重复。命中同一证据的记录并为一组，证据按输入顺序传递闭包。
    返回 {"summary": {"groups", "files"}, "groups": [{"ids", "evidence"}]}。
    """
    union = _Union([record["id"] for record in records])
    hits = {}
    for record in records:
        for key, value in _duplicate_keys(record):
            hits.setdefault((key, value), []).append(record["id"])
    for ids in hits.values():
        for rid in ids[1:]:
            union.union(ids[0], rid)

    groups = []
    for members in _components(records, union).values():
        if len(members) < 2:
            continue
        ids = _ids(members)
        id_set = set(ids)
        evidence = [
            {"key": key[0], "value": value}
            for (key, value), hit_ids in hits.items()
            if len(hit_ids) > 1 and id_set.issuperset(hit_ids)
        ]
        groups.append({"ids": ids, "evidence": evidence})
    return {
        "summary": {"groups": len(groups), "files": sum(len(group["ids"]) for group in groups)},
        "groups": groups,
    }


def _duplicate_keys(record):
    """一条记录可用于判重的 ((证据字段, 判重域), 值)。空值不参与。

    文件哈希跨类型比对。单号只在同类型内比对，平台订单截图与支付记录同号是配对证据。
    """
    kind = record.get("kind")
    hash_value = _norm(record.get("file_hash"))
    if hash_value:
        yield ("file_hash", None), hash_value
    fields = {
        KIND_INVOICE: ("invoice_no",),
        KIND_PAYMENT: ("order_no", "merchant_no"),
        KIND_ORDER: ("order_no", "merchant_no"),
    }.get(kind, ())
    for field in fields:
        value = _norm(record.get(field))
        if value:
            yield (field, kind), value


def _components(records, union):
    """按并查集根聚合记录，保持输入顺序。"""
    result = {}
    for record in records:
        result.setdefault(union.find(record["id"]), []).append(record)
    return result


def _has_kind(members, kind):
    return any(member.get("kind") == kind for member in members)


def _has_payment_side(members):
    return any(member.get("kind") in PAYMENT_SIDE_KINDS for member in members)


def _kind_total(members, kind):
    """某类成员金额合计。无该类成员或有成员缺金额时返回 None（总额不可信，不参与互证）。"""
    amounts = [member.get("amount") for member in members if member.get("kind") == kind]
    if not amounts or any(amount is None for amount in amounts):
        return None
    return sum(amounts, Decimal("0"))


def _payment_side_total(members):
    """付款凭证合计（支付记录加转账凭证）。口径同 _kind_total。"""
    amounts = [
        member.get("amount") for member in members if member.get("kind") in PAYMENT_SIDE_KINDS
    ]
    if not amounts or any(amount is None for amount in amounts):
        return None
    return sum(amounts, Decimal("0"))


def _to_decimal(raw):
    """金额统一转 Decimal。解析失败返回 None（原值不可信，等同缺金额）。"""
    try:
        return Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None


def _amount_matches(invoice_only, payment_only):
    """规则 4 的金额匹配全集：[(发票组件集合, 支付组件)]，总额相等（容差内）即一条。

    发票侧组件数超过 MAX_SUBSET_ROOTS 时退化为单张发票对单笔支付，不枚举组合。
    """
    itotals = {root: _kind_total(members, KIND_INVOICE) for root, members in invoice_only.items()}
    roots = [root for root, total in itotals.items() if total is not None]
    multi = len(roots) <= MAX_SUBSET_ROOTS
    matches = []
    for proot, pmembers in payment_only.items():
        ptotal = _payment_side_total(pmembers)
        if ptotal is None:
            continue
        matches.extend(
            (subset, proot) for subset in _subsets_totaling(roots, itotals, ptotal, multi)
        )
    return matches


def _subsets_totaling(roots, totals, target, multi):
    """总额等于 target（容差内）的组件子集。multi=False 时只比单张。"""
    result = [frozenset({root}) for root in roots if abs(totals[root] - target) <= AMOUNT_TOLERANCE]
    if not multi:
        return result

    def walk(index, chosen, total):
        if len(chosen) > 1 and abs(total - target) <= AMOUNT_TOLERANCE:
            result.append(frozenset(chosen))
        for i in range(index, len(roots)):
            walk(i + 1, chosen + [roots[i]], total + totals[roots[i]])

    walk(0, [], Decimal("0"))
    return result


def _ids(members):
    return [member["id"] for member in members]


def _norm(no):
    return str(no or "").strip()


def _platform_numbers(record):
    """订单截图可比对的单号：支付与退款看平台单号、商户单号，发票看备注区单号。"""
    fields = {
        KIND_INVOICE: ("remark_order_no",),
        KIND_PAYMENT: ("order_no", "merchant_no"),
        KIND_REFUND: ("order_no", "merchant_no"),
        KIND_ORDER: ("order_no", "merchant_no"),
    }.get(record.get("kind"), ())
    return [number for number in (_norm(record.get(field)) for field in fields) if number]


class _Union:
    """并查集：key 需可哈希且互异。"""

    def __init__(self, keys):
        self.parent = {key: key for key in keys}

    def find(self, key):
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]  # 路径减半
            key = self.parent[key]
        return key

    def union(self, a, b):
        root_a, root_b = self.find(a), self.find(b)
        if root_a != root_b:
            self.parent[root_b] = root_a
