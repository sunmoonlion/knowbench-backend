"""名称：多仓订单履约核对
用途：核对批次截止日的签收、在途与退货，依承诺日分配可用库存，列出缺货、逾期和待核原件。
"""

import argparse
import csv
import io
import json
import os
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

DETAILS = {
    "orders": "order,sku,preferred,quantity,due",
    "shipments": "shipment,order,sku,warehouse,quantity,sent,status,signed",
    "returns": "return_id,shipment,quantity,received",
}
TABLES = (*DETAILS, "inventory")
# Quantity is net of reservations in both approved layouts. The second export
# counts unopened two-piece packs and separately reports any loose piece.
STOCK_FORMATS = {
    "each-v1": ("piece", 1, "sku,warehouse,available"),
    "packs-v2": ("pack-of-two", 2, "depot,product,available,singles"),
}
STOCK_BASIS = "net-after-reserve"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def day(value):
    parsed = date.fromisoformat(value)
    require(parsed.isoformat() == value, "日期需按年月日填写")
    return parsed


def records(name, raw, batch, cutoff, columns, *terms):
    reader = csv.reader(io.StringIO(raw, newline=""), strict=True)
    header = next(reader, [])
    require(
        header[:-1] == [name, batch, cutoff, *terms],
        f"{name} 表名、批次、日期或导出口径不符",
    )
    columns = columns.split(",")
    require(next(reader, []) == columns, f"{name} 字段不符")
    rows = list(reader)
    require(
        header[-1] == str(len(rows)) and len(rows) <= 100,
        f"{name} 记录数不符或超出样例上限",
    )
    for index, values in enumerate(rows, 1):
        ref = f"{name}/{index}"
        require(len(values) == len(columns), f"{ref} 列数不符")
        item = {}
        for key, value in zip(columns, values, strict=True):
            item[key] = value
            if key in {"quantity", "available", "singles"}:
                require(re.fullmatch(r"0|[1-9][0-9]{0,5}", value), f"{ref} 数量不符")
                parsed = int(value)
                require(key != "quantity" or parsed > 0, f"{ref} 数量须为正")
                item[key] = parsed
            elif key in {"sent", "signed", "due", "received"}:
                if key != "signed" or value:
                    require(
                        day(value) <= day(cutoff) or key == "due", f"{ref} 晚于截止日"
                    )
            elif key == "status":
                require(value in {"signed", "in_transit", "unknown"}, f"{ref} 状态无效")
            else:
                require(re.fullmatch("[A-Z0-9-]{1,32}", value), f"{ref} 标识不符")
        yield ref, item


def stock_report(raw, batch, cutoff, layout):
    require(layout in STOCK_FORMATS, "未核准的库存格式")
    unit, size, columns = STOCK_FORMATS[layout]
    rows = []
    for ref, item in records(
        "inventory", raw, batch, cutoff, columns, layout, STOCK_BASIS, unit
    ):
        if layout == "packs-v2":
            item["sku"] = item.pop("product")
            item["warehouse"] = item.pop("depot")
        singles = item.get("singles", 0)
        require(singles < size, f"{ref} 散件数不符")
        pieces = item["available"] * size + singles
        require(pieces <= 999999, f"{ref} 换算结果超限")
        rows.append({"ref": ref, **item, "pieces": pieces})
    return {
        "layout": layout,
        "basis": STOCK_BASIS,
        "unit": unit,
        "pieces_per_unit": size,
        "rows": rows,
    }


def distinct(rows, key, duplicates):
    """Keep the first identical row. Conflicts retain every variant for review."""
    result = defaultdict(list)
    for ref, item in rows:
        group = result[key(item)]
        if item in group:
            duplicates.append(ref)
        else:
            group.append(item)
    return result


def inventory(rows, stores):
    stock = defaultdict(dict)
    stock_refs = defaultdict(list)
    conflicts = set()
    for ref, item in rows:
        sku, warehouse = item["sku"], item["warehouse"]
        stock_refs[sku].append(ref)
        if len(stores[sku, warehouse]) > 1:
            conflicts.add(sku)
        stock[sku][warehouse] = item["available"]

    return stock, stock_refs, conflicts


def check_shipments(rows, orders, shipments, evidence, issues):
    affected = defaultdict(set)
    # A contradictory ID can affect more than one order. Link every affected
    # case before deciding whether a shipment or return is countable.
    for ref, line in rows:
        order = line["order"]
        require(order in orders, f"{ref} 找不到原订单")
        affected[line["shipment"]].add(order)
    for ref, line in rows:
        sid = line["shipment"]
        for order in affected[sid]:
            evidence[order].append(ref)
            if len(shipments[sid]) > 1:
                issues.setdefault(order, "同号发货记录冲突")
            elif line["sku"] != orders[order][0]["sku"]:
                issues.setdefault(order, "发货商品不符")
            elif line["status"] == "unknown" or (line["status"] == "signed") != bool(
                line["signed"]
            ):
                issues.setdefault(order, "签收状态待核")
            elif line["signed"] and line["signed"] < line["sent"]:
                issues.setdefault(order, "签收早于发货")


def check_returns(rows, returns, shipments, evidence, issues):
    refund = defaultdict(int)
    for ref, line in rows:
        matches = returns[line["return_id"]]
        targets = set()
        for item in matches:
            require(item["shipment"] in shipments, f"{ref} 找不到原发货单")
            targets.update(s["order"] for s in shipments[item["shipment"]])
        for order in targets:
            evidence[order].append(ref)
            if len(matches) > 1:
                issues.setdefault(order, "同号退货记录冲突")
    for matches in returns.values():
        if len(matches) != 1:
            continue
        item = matches[0]
        sid = item["shipment"]
        sent = shipments[sid][0]
        refund[sid] += item["quantity"]
        if not sent["signed"] or item["received"] < sent["signed"]:
            issues.setdefault(sent["order"], "退货缺少有效签收")
        if refund[sid] > sent["quantity"]:
            issues.setdefault(sent["order"], "累计退货超过签收量")

    return refund


def allocate(stock, preferred, need):
    allocation = {}
    shortage = need
    for warehouse in sorted(stock, key=lambda w: (w != preferred, w)):
        picked = min(shortage, stock[warehouse])
        if picked:
            allocation[warehouse] = picked
            stock[warehouse] -= picked
            shortage -= picked
    return allocation, shortage


def reconcile(params, tables):
    require(tables.keys() == set(TABLES), "请交齐且只交约定的四张表")
    batch, cutoff = params["batch"], params["as_of"]
    today = day(cutoff)
    data = {
        name: list(records(name, tables[name], batch, cutoff, columns))
        for name, columns in DETAILS.items()
    }
    report = stock_report(tables["inventory"], batch, cutoff, params["stock_format"])
    balances = [
        (
            r["ref"],
            {"sku": r["sku"], "warehouse": r["warehouse"], "available": r["pieces"]},
        )
        for r in report["rows"]
    ]
    duplicates = []
    orders = distinct(data["orders"], lambda r: r["order"], duplicates)
    stores = distinct(balances, lambda r: (r["sku"], r["warehouse"]), duplicates)
    shipments = distinct(data["shipments"], lambda r: r["shipment"], duplicates)
    returns = distinct(data["returns"], lambda r: r["return_id"], duplicates)
    require(bool(orders), "订单表为空")
    evidence = defaultdict(list)
    issues = {}
    for ref, item in data["orders"]:
        order = item["order"]
        evidence[order].append(ref)
        if len(orders[order]) > 1:
            issues[order] = "同号订单冲突"
    stock, stock_refs, conflicts = inventory(balances, stores)
    check_shipments(data["shipments"], orders, shipments, evidence, issues)
    refund = check_returns(data["returns"], returns, shipments, evidence, issues)

    signed = defaultdict(int)
    transit = defaultdict(int)
    last = {}
    for sid, matches in shipments.items():
        item = matches[0]
        order = item["order"]
        if order in issues:
            continue
        if item["status"] == "in_transit":
            transit[order] += item["quantity"]
        else:
            signed[order] += item["quantity"] - refund[sid]
            last[order] = max(last.get(order, date.min), day(item["signed"]))

    verified = []
    pending = []
    blocked = set()
    for order, variants in orders.items():
        if order in issues or signed[order] + transit[order] > variants[0]["quantity"]:
            issues.setdefault(order, "净签收加在途超过订单量")
            blocked.update(item["sku"] for item in variants)
    # The export lists all available warehouses for a reported SKU. A missing
    # SKU is an unknown snapshot, whereas an explicit zero is a known shortage.
    for order in sorted(orders, key=lambda key: (orders[key][0]["due"], key)):
        item = orders[order][0]
        sku = item["sku"]
        need = item["quantity"] - signed[order] - transit[order]
        refs = evidence[order]
        if order not in issues and need:
            refs.extend(stock_refs[sku])
            if not stock_refs[sku]:
                issues[order] = "缺少该商品的库存快照"
            elif sku in conflicts:
                issues[order] = "同仓库存快照冲突"
            elif sku in blocked:
                issues[order] = "同商品有未核订单，暂不分配"
        if order in issues:
            pending.append({"order": order, "reason": issues[order], "evidence": refs})
            continue
        allocation, shortage = allocate(stock[sku], item["preferred"], need)
        completed = today if need or transit[order] else last[order]
        verified.append(
            {
                "order": order,
                "net_signed": signed[order],
                "in_transit": transit[order],
                "unshipped": need,
                "late_days": max(0, (completed - day(item["due"])).days),
                "allocation": allocation,
                "shortage": shortage,
                "evidence": refs,
            }
        )

    verified.sort(key=lambda x: x["order"])
    pending.sort(key=lambda x: x["order"])
    summary = {
        "stock": report,
        "orders": len(orders),
        "verified": len(verified),
        "review": len(pending),
        "overdue": sum(row["late_days"] > 0 for row in verified),
    }
    for field in ("net_signed", "in_transit", "unshipped", "shortage"):
        summary[field] = sum(row[field] for row in verified)
    return {
        "batch": batch,
        "as_of": cutoff,
        "summary": summary,
        "verified": verified,
        "review": pending,
        "duplicates": duplicates,
    }


def read_tables(folder, params):
    files = {name: folder / f"{name}.csv" for name in TABLES}
    if params["source_mode"] == "sample":
        require(
            "tables" in params and not any(p.exists() for p in files.values()),
            "样例和原件不可混用",
        )
        return params["tables"]
    require(
        params["source_mode"] == "originals" and "tables" not in params,
        "原件模式需逐份交接文件",
    )
    require(
        {p.name for p in folder.iterdir()}
        == {"arguments.json", *(p.name for p in files.values())},
        "原件清单不符",
    )
    return {name: path.read_bytes().decode("utf-8") for name, path in files.items()}


def fulfillment(*, batch, as_of, source_mode, stock_format, tables=None):
    params = dict(
        batch=batch, as_of=as_of, source_mode=source_mode, stock_format=stock_format
    )
    if tables is not None:
        params["tables"] = tables
    folder = Path(os.environ["SUNMOON_INPUT_DIR"])
    return reconcile(params, read_tables(folder, params))


def main():
    source = Path(os.environ["SUNMOON_INPUT_DIR"]) / "arguments.json"
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--input", type=Path)
    requested = parser.parse_args().input
    require(requested is None or requested == source, "输入必须是本次交接的参数文件")
    result = fulfillment(**json.loads(source.read_text(encoding="utf-8")))
    if requested is not None:
        print(json.dumps(result, ensure_ascii=False))
        return
    Path(os.environ["SUNMOON_OUTPUT_DIR"], "result.json").write_text(
        json.dumps(result, ensure_ascii=False), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
