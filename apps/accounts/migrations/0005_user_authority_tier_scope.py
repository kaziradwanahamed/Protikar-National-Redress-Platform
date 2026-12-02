from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0004_user_is_whistleblower"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="authority_tier",
            field=models.CharField(
                blank=True,
                db_index=True,
                max_length=16,
                choices=[
                    ("MINISTRY", "Ministry / Division (মন্ত্রণালয়)"),
                    ("DISTRICT_DC", "Deputy Commissioner / District (জেলা প্রশাসক)"),
                    ("UPAZILA", "Upazila (উপজেলা)"),
                    ("UNION", "Union Parishad (ইউনিয়ন পরিষদ)"),
                    ("CITY_CORP", "City Corporation (সিটি কর্পোরেশন)"),
                ],
                help_text="Multi-tier oversight authority tier; when set, resolves to the AUTHORITY_OFFICER role.",
            ),
        ),
        migrations.AddField(
            model_name="user",
            name="authority_scope_code",
            field=models.CharField(
                blank=True,
                db_index=True,
                max_length=32,
                help_text="Jurisdiction scope, e.g. MIN-POWER, DC-DHAKA, UPZ-SAVAR, UP-ASHULIA, CC-DNCC.",
            ),
        ),
    ]
