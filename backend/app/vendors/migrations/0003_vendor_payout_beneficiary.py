from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("vendors", "0002_vendor_organization")]

    operations = [
        migrations.AddField(
            model_name="vendor",
            name="bank_account_holder_name",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="vendor",
            name="bank_account_number",
            field=models.CharField(blank=True, default="", max_length=34),
        ),
        migrations.AddField(
            model_name="vendor",
            name="bank_ifsc",
            field=models.CharField(blank=True, default="", max_length=11),
        ),
        migrations.AddField(
            model_name="vendor",
            name="upi_id",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
    ]
