import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("complaints", "0004_part14_progress_and_notifications"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="resolutionreport",
            name="admin_approval_status",
            field=models.CharField(
                max_length=20,
                db_index=True,
                default="PENDING",
                choices=[
                    ("PENDING", "Pending Admin/Authority Approval"),
                    ("APPROVED", "Approved by Admin/Authority"),
                    ("REWORK_REQUESTED", "Rework Requested"),
                ],
                help_text="Command/Authority approval gate before the citizen is notified of completion.",
            ),
        ),
        migrations.AddField(
            model_name="resolutionreport",
            name="approved_by",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="approved_resolution_reports",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="resolutionreport",
            name="approved_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
    ]
