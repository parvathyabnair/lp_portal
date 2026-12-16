from django.db import migrations, models
from django.utils.text import slugify


def _populate_slugs(apps, schema_editor):
    ProductPackaging = apps.get_model("portal", "ProductPackaging")
    Product = apps.get_model("portal", "Product")
    Document = apps.get_model("portal", "Document")

    def assign_unique_slugs(model_cls, source_fn, reserved):
        used = set(
            model_cls.objects.exclude(slug__isnull=True)
            .exclude(slug="")
            .values_list("slug", flat=True)
        )
        for obj in model_cls.objects.order_by("created_at", "pk"):
            if obj.slug:
                continue
            base = (slugify(source_fn(obj)) or "item")[:240].rstrip("-") or "item"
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

    assign_unique_slugs(
        ProductPackaging,
        lambda p: p.name or p.code,
        {"create"},
    )
    assign_unique_slugs(
        Product,
        lambda p: p.name or p.product_code,
        {"create", "categories", "packaging"},
    )
    assign_unique_slugs(
        Document,
        lambda d: " ".join(
            part for part in (d.title, d.country_id, d.doc_type_id) if part
        ),
        {"upload", "types", "download-zip"},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0005_alter_product_product_code_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="document",
            name="slug",
            field=models.SlugField(blank=True, db_index=False,
            max_length=255, null=True),
        ),
        migrations.AddField(
            model_name="product",
            name="slug",
            field=models.SlugField(blank=True, db_index=False, 
            max_length=255, null=True),
        ),
        migrations.AddField(
            model_name="productpackaging",
            name="slug",
            field=models.SlugField(blank=True, db_index=False,
            max_length=255, null=True),
        ),
        migrations.RunPython(_populate_slugs, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="document",
            name="slug",
            field=models.SlugField(blank=True, max_length=255, unique=True),
        ),
        migrations.AlterField(
            model_name="product",
            name="slug",
            field=models.SlugField(blank=True, max_length=255, unique=True),
        ),
        migrations.AlterField(
            model_name="productpackaging",
            name="slug",
            field=models.SlugField(blank=True, max_length=255, unique=True),
        ),
        migrations.AlterField(
            model_name="incomingmailconfig",
            name="is_active",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="outgoingmailconfig",
            name="is_active",
            field=models.BooleanField(default=False),
        ),
    ]