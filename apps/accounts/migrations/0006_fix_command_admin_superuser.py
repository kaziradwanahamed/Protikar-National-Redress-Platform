"""Data migration: strictly separate Command Admin from Super Admin on existing DBs.

Older seeds created Command Admin (+8801711100008) with is_superuser=True, which
makes get_portal_role() resolve it to SUPER_ADMIN (full cross-role access). Because
render_start.sh only seeds an empty database, the live Neon DB keeps that stale flag.
This migration runs on every `manage.py migrate` (i.e. every Render deploy) and:

  1. Demotes any existing Command Admin (+8801711100008 / username "command_admin")
     to a strict COMMAND-tier account (is_superuser=False, account_type=ARBITRATOR,
     doptor_role_level=APPELLATE) so it is confined to /command/.
  2. Ensures a separate Super Admin (+8801711100009 / username "super_admin") exists
     as the only is_superuser account, so the "Admin / Super Admin" demo login works.
"""

from django.contrib.auth.hashers import make_password
from django.db import migrations
from django.db.models import Q

COMMAND_PHONE = "+8801711100008"
SUPER_PHONE = "+8801711100009"
DEMO_PASSWORD = "Demo@2026"


def forwards(apps, schema_editor):
    User = apps.get_model("accounts", "User")

    # 1. Demote any existing Command Admin from superuser to strict COMMAND tier.
    User.objects.filter(
        Q(phone_number=COMMAND_PHONE) | Q(username="command_admin")
    ).update(
        is_superuser=False,
        account_type="ARBITRATOR",
        doptor_role_level="APPELLATE",
        authority_tier="",
        authority_scope_code="",
        is_whistleblower=False,
        is_staff=True,
        is_active=True,
        phone_number=COMMAND_PHONE,
    )

    # 2. Ensure the separate Super Admin exists (the only is_superuser account).
    sup = User.objects.filter(
        Q(phone_number=SUPER_PHONE) | Q(username="super_admin")
    ).first()
    if sup is None:
        User.objects.create(
            username="super_admin",
            first_name="System",
            last_name="Administrator",
            email="superadmin@protikar.gov.bd",
            phone_number=SUPER_PHONE,
            account_type="SYSTEM",
            is_superuser=True,
            is_staff=True,
            is_active=True,
            password=make_password(DEMO_PASSWORD),
        )
    else:
        sup.is_superuser = True
        sup.is_staff = True
        sup.is_active = True
        sup.account_type = "SYSTEM"
        sup.phone_number = SUPER_PHONE
        sup.save(update_fields=["is_superuser", "is_staff", "is_active", "account_type", "phone_number"])


def backwards(apps, schema_editor):
    # Intentionally irreversible-safe: never re-grant superuser to Command Admin.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0005_user_authority_tier_scope"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
