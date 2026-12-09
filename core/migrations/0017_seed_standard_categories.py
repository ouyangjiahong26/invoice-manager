"""补入九个标准报销类别，排在历史类别之前。"""

from django.db import migrations

STANDARD_CATEGORIES = [
    "设备费",
    "材料费",
    "会议费",
    "差旅费",
    "出版文献费/信息传播/知识产权事务费",
    "劳务费",
    "专家咨询费",
    "办公杂支",
    "通信费",
]

HISTORY_START = len(STANDARD_CATEGORIES) + 1


def seed(apps, schema_editor):
    """以名称为键补入标准类别，其余类别按现有顺序重排到标准类别之后。

    历史类别的 order 值不固定（部分由后台手工添加），所以不能写死编号。
    先给标准类别 1 到 9，再把其余类别按 (order, id) 从 10 起连续重排，
    重复执行得到同样结果。
    """
    Category = apps.get_model("core", "Category")
    for order, name in enumerate(STANDARD_CATEGORIES, start=1):
        Category.objects.update_or_create(name=name, defaults={"order": order})
    others = list(
        Category.objects.exclude(name__in=STANDARD_CATEGORIES).order_by("order", "id")
    )
    for order, category in enumerate(others, start=HISTORY_START):
        if category.order != order:
            Category.objects.filter(pk=category.pk).update(order=order)


def unseed(apps, schema_editor):
    """不回退：类别可能已被条目引用（Item.category 为 PROTECT），原顺序也无法还原。"""


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0016_item_payer_identity_and_invoice_managers"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
