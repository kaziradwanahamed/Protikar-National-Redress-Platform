from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0003_sync_field_metadata"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="is_whistleblower",
            field=models.BooleanField(
                default=False,
                db_index=True,
                help_text=(
                    "Marks a citizen-type account as a protected Whistleblower. Resolves to the "
                    "WHISTLEBLOWER portal role (dedicated /whistleblower/ portal; anonymous, "
                    "Vault-sealed filing) instead of the regular Citizen portal."
                ),
            ),
        ),
    ]
