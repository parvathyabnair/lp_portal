from django.db import migrations, models
from django.utils.text import slugify


def _populate_category_slugs_and_cleanup_customer_perms(apps, schema_editor):
    ProductCategory = apps.get_model("portal", "ProductCategory")
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    User = apps.get_model("portal", "User")

    reserved = {"create"}
    used = set(
        ProductCategory.objects.exclude(slug__isnull=True)
        .exclude(slug="")
        .values_list("slug", flat=True)
    )
    for obj in ProductCategory.objects.order_by("created_at", "pk"):
        if obj.slug:
            continue
        base = (slugify(obj.name or obj.code) or "item")[:240].rstrip("-") or "item"
        if base in reserved:
            base = f"{base}-item"
        candidate = base
        counter = 2
        while candidate in used:
            candidate = f"{base}-{counter}"
            counter += 1
        used.add(candidate)
        obj.slug = candidate
        obj.save(update_fields=["slug"])

    view_cat_perm = Permission.objects.filter(
        content_type__app_label="portal",
        codename="view_productcategory",
    ).first()
    if view_cat_perm is not None:
        customer_groups = Group.objects.filter(name__iexact="Customer (LP User)")
        for grp in customer_groups:
            grp.permissions.remove(view_cat_perm)
            for member in User.objects.filter(
                groups=grp,
                is_superuser=False,
                user_permissions=view_cat_perm,
            ):
                member.user_permissions.remove(view_cat_perm)


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0008_product_usage_instructions"),
    ]

    operations = [
        migrations.AddField(
            model_name="productcategory",
            name="slug",
            field=models.SlugField(
                blank=True, db_index=False, max_length=255, null=True
            ),
        ),
        migrations.RunPython(
            _populate_category_slugs_and_cleanup_customer_perms,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="productcategory",
            name="slug",
            field=models.SlugField(blank=True, max_length=255, unique=True),
        ),
    ]
