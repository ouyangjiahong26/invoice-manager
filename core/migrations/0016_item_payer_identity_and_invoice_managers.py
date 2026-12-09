from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def fill_payer_identity(apps, schema_editor):
    Item = apps.get_model("core", "Item")
    User = apps.get_model("auth", "User")
    owners = User.objects.in_bulk(
        Item.objects.exclude(owner_id=None).values_list("owner_id", flat=True)
    )
    for item in Item.objects.exclude(owner_id=None).only("pk", "owner_id"):
        owner = owners.get(item.owner_id)
        if owner is None:
            continue
        payer_name = (
            f"{owner.first_name} {owner.last_name}".strip() or owner.username
        )[:100]
        Item.objects.filter(pk=item.pk).update(
            payer_name=payer_name, uploaded_by_id=owner.pk
        )


def clear_payer_identity(apps, schema_editor):
    Item = apps.get_model("core", "Item")
    if Item.objects.filter(owner_id=None).exists():
        raise RuntimeError("存在无账号付款人的条目，不能反向迁移 0016")
    Item.objects.update(payer_name="", uploaded_by=None)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0015_groupsettings_members_see_own_batches"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="item",
            name="payer_name",
            field=models.CharField(
                default="", max_length=100, verbose_name="付款人姓名"
            ),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="item",
            name="uploaded_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="uploaded_items",
                to=settings.AUTH_USER_MODEL,
                verbose_name="上传者",
            ),
        ),
        migrations.AlterField(
            model_name="item",
            name="owner",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="items",
                to=settings.AUTH_USER_MODEL,
                verbose_name="付款人账号",
            ),
        ),
        migrations.AddField(
            model_name="groupsettings",
            name="invoice_managers",
            field=models.ManyToManyField(
                blank=True,
                help_text="可以在批量上传页替本组任意付款人上传条目，必须是本组成员",
                related_name="invoice_managed_groups",
                to=settings.AUTH_USER_MODEL,
                verbose_name="发票管理员",
            ),
        ),
        migrations.RunPython(fill_payer_identity, clear_payer_identity),
    ]
