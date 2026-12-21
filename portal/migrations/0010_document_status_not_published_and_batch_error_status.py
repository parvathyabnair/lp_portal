from django.db import migrations, models


def _convert_pending_review_documents(apps, schema_editor):
    Document = apps.get_model("portal", "Document")
    Document.objects.filter(status="pending_review").update(status="unpublished")


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0009_productcategory_slug_and_remove_customer_cat_perm"),
    ]

    operations = [
        migrations.RunPython(
            _convert_pending_review_documents,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="batchuploadqueue",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("parsed", "Parsed"),
                    ("processed", "Processed"),
                    ("failed", "Failed"),
                    ("error", "Error"),
                ],
                db_index=True,
                default="pending",
                max_length=30,
            ),
        ),
        migrations.AlterField(
            model_name="document",
            name="status",
            field=models.CharField(
                choices=[
                    ("published", "Published"),
                    ("unpublished", "Not Published"),
                ],
                db_index=True,
                default="unpublished",
                max_length=20,
            ),
        ),
    ]
