from django.conf import settings

from apps.accounts.demo_roles import DEMO_ROLES
from apps.accounts.rbac import nav_permissions_for
from apps.portal.authority import authority_dashboard_label
from apps.complaints.models import CitizenNotification
from apps.portal.i18n import STATUS_LABELS, URGENCY_LABELS, get_portal_strings

DEMO_ROLE_LABELS_BN: dict[str, str] = {
    "citizen_demo": "নাগরিক",
    "whistleblower_demo": "গোপন তথ্যদাতা",
    "udc_operator": "ইউডিসি উদ্যোক্তা",
    "gro_dncc": "অনিক (ডিএনসিসি)",
    "supervisor_dpdc": "সুপারভাইজার (ডিপিডিসি)",
    "field_worker_1": "মাঠকর্মী",
    "dc_dhaka_arbitrator": "জেলা প্রশাসক (সালিশি)",
    "command_admin": "কমান্ড অ্যাডমিন",
}


def portal_i18n(request):
    lang = request.session.get("portal_lang") or request.GET.get("lang") or "en"
    if lang not in ("en", "bn"):
        lang = "en"
    demo_enabled = bool(getattr(settings, "DEBUG", False) or getattr(settings, "DEMO_MODE", False))
    enriched_roles = []
    active_demo_role = None
    user = getattr(request, "user", None)
    current_username = user.username if user and user.is_authenticated else ""

    if demo_enabled:
        for r in DEMO_ROLES:
            item = {
                **r,
                "display_label": DEMO_ROLE_LABELS_BN.get(r["username"], r["label"]) if lang == "bn" else r["label"],
            }
            enriched_roles.append(item)
            if current_username and r["username"] == current_username:
                active_demo_role = item

    # FR09: per-user Multi-Channel Notification Center for EVERY authenticated role
    # (Citizen, Field Worker, GRO/Officer, Authority Officer, Command Admin).
    # Strictly scoped to the signed-in user — never leak another user's alerts;
    # guests see none.
    try:
        if user and user.is_authenticated:
            notif_qs = CitizenNotification.objects.filter(user=user)
            recent_notifications = list(
                notif_qs.select_related("complaint").order_by("-created_at")[:8]
            )
            unread_notifications_count = notif_qs.filter(is_read=False).count()
        else:
            recent_notifications = []
            unread_notifications_count = 0
    except Exception:
        recent_notifications = []
        unread_notifications_count = 0

    # RBAC: expose per-role navbar permissions so base.html only renders the
    # workspace tabs the active user is authorised to open. Never let a failure
    # here break page rendering — fall back to the public-only navbar.
    try:
        nav_permissions = nav_permissions_for(user)
        if nav_permissions.get("can_access_authority") and user and user.is_authenticated:
            nav_permissions["authority_label"] = authority_dashboard_label(user, lang)
    except Exception:
        # Deny-by-default on error: hide every role workspace tab, keep only the
        # always-public Transparency & analytics (and Sign in, rendered separately).
        nav_permissions = {
            "role": "GUEST",
            "is_authenticated": bool(user and user.is_authenticated),
            "is_super_admin": False,
            "can_access_citizen": False,
            "can_access_whistleblower": False,
            "can_access_analytics": True,
            "can_access_srs": True,
            "can_access_udc": False,
            "can_access_officer": False,
            "can_access_field": False,
            "can_access_command": False,
            "can_access_authority": False,
            "authority_label": "Authority",
        }

    return {
        "portal_lang": lang,
        "t": get_portal_strings(lang),
        "urgency_labels": URGENCY_LABELS[lang],
        "status_labels": STATUS_LABELS[lang],
        "demo_mode": demo_enabled,
        "demo_roles": enriched_roles,
        "active_demo_role": active_demo_role,
        "recent_notifications": recent_notifications,
        "unread_notifications_count": unread_notifications_count,
        "nav_permissions": nav_permissions,
        "portal_role": nav_permissions.get("role", "GUEST"),
        "GOOGLE_MAPS_API_KEY": getattr(settings, "GOOGLE_MAPS_API_KEY", ""),
    }
