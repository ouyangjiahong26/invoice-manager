"""差旅费拆为五类：原地改名并补入市内交通费、订票费、住宿费、差旅其他。"""

from django.db import migrations

TRAVEL_BATCH = "20261116北京"
TRAVEL_OLD = "差旅费"
TRAVEL_RENAMED = "高铁/飞机/火车"
FALLBACK_DESCRIPTION = "不属于市内交通费、高铁/飞机/火车、订票费、住宿费的差旅支出"

STANDARD_CATEGORIES = [
    "设备费",
    "材料费",
    "会议费",
    "市内交通费",
    "高铁/飞机/火车",
    "订票费",
    "住宿费",
    "差旅其他",
    "出版文献费/信息传播/知识产权事务费",
    "劳务费",
    "专家咨询费",
    "办公杂支",
    "通信费",
]

HISTORY_START = len(STANDARD_CATEGORIES) + 1


def seed(apps, schema_editor):  # noqa: C901
    """以名称为键幂等写入差旅五类与标准类别顺序。

    改名保留原类别主键与条目外键。差旅费名下出现其他批次或已上报批次时中止，
    交人工确认映射，不猜测条目归属。历史类别的 order 值不固定，按现有顺序重排。
    """
    Category = apps.get_model("core", "Category")
    Item = apps.get_model("core", "Item")
    old = Category.objects.filter(name=TRAVEL_OLD).first()
    target = Category.objects.filter(name=TRAVEL_RENAMED).first()
    if old is not None and target is not None:
        raise RuntimeError(
            f"{TRAVEL_OLD}与{TRAVEL_RENAMED}同时存在，请人工确认类别映射后重跑迁移"
        )
    if old is not None:
        items = list(Item.objects.filter(category=old).select_related("batch"))
        foreign = sorted({item.batch.name for item in items if item.batch.name != TRAVEL_BATCH})
        if foreign:
            raise RuntimeError(
                f"{TRAVEL_OLD}名下有不在批次 {TRAVEL_BATCH} 的条目，"
                f"涉及批次：{'、'.join(foreign)}。请人工确认映射后重跑迁移"
            )
        if any(item.batch.submitted_at is not None for item in items):
            raise RuntimeError(
                f"{TRAVEL_OLD}名下条目所属批次已上报，请人工确认映射后重跑迁移"
            )
        old.name = TRAVEL_RENAMED
        old.save(update_fields=["name"])

    for order, name in enumerate(STANDARD_CATEGORIES, start=1):
        category, _ = Category.objects.get_or_create(name=name, defaults={"order": order})
        fields = []
        if category.order != order:
            category.order = order
            fields.append("order")
        if name == "差旅其他" and not category.description:
            category.description = FALLBACK_DESCRIPTION
            fields.append("description")
        if fields:
            category.save(update_fields=fields)

    others = list(
        Category.objects.exclude(name__in=STANDARD_CATEGORIES).order_by("order", "id")
    )
    for order, category in enumerate(others, start=HISTORY_START):
        if category.order != order:
            Category.objects.filter(pk=category.pk).update(order=order)


def unseed(apps, schema_editor):
    """不回退：原差旅费主键被改名后已承载条目，原顺序也无法还原。"""


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0021_item_split_group"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
