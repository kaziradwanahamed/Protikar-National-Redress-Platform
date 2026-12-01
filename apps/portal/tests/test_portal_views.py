import json
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

User = get_user_model()

# Workspaces that are gated by RBAC (require an authorised staff/command role).
PROTECTED_PAGE_NAMES = (
    "portal:udc-desk",
    "portal:officer-workspace",
    "portal:field-worker",
    "portal:command-center",
    "portal:export-ddcc-pdf",
)


class PortalViewsAndI18nTests(TestCase):
    def setUp(self):
        # A superuser resolves to the COMMAND tier and may open every workspace.
        self.command_user = User.objects.create_superuser(
            username="t_command_admin",
            email="command@cabinet.gov.bd",
            password="Demo@2026-TEST",
        )

    def test_guest_redirected_to_login_from_citizen_and_protected_pages(self):
        # Role-first: / is no longer public; guests are redirected to /login/.
        for name in ("portal:home", *PROTECTED_PAGE_NAMES):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, f"Expected redirect (guest) for {name}")
            self.assertTrue(resp["Location"].startswith("/login/"))

    def test_all_portal_pages_render_200_for_super_admin(self):
        self.client.force_login(self.command_user)  # superuser -> Super Admin
        for name in ("portal:home", *PROTECTED_PAGE_NAMES):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {name}")

    def test_ddcc_csv_export_headers(self):
        # Guest redirected; Super Admin can export.
        self.assertEqual(self.client.get(reverse("portal:export-ddcc-csv")).status_code, 302)
        self.client.force_login(self.command_user)
        resp = self.client.get(reverse("portal:export-ddcc-csv"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        self.assertIn("Tracking Code", resp.content.decode("utf-8"))

    def test_bangla_english_language_switch(self):
        resp = self.client.post(
            reverse("portal:set-language"),
            {"lang": "bn", "next": reverse("portal:home")},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'lang="bn"')
        # Bangla Government-of-Bangladesh banner confirms the bn locale rendered.
        self.assertContains(resp, "গণপ্রজাতন্ত্রী বাংলাদেশ সরকার")

    def test_pwa_manifest_and_service_worker_endpoints(self):
        manifest_resp = self.client.get(reverse("portal:pwa-manifest"))
        self.assertEqual(manifest_resp.status_code, 200)
        data = json.loads(manifest_resp.content.decode("utf-8"))
        self.assertEqual(data["start_url"], "/officer/field/")

        sw_resp = self.client.get(reverse("portal:pwa-sw"))
        self.assertEqual(sw_resp.status_code, 200)
        self.assertEqual(sw_resp["Service-Worker-Allowed"], "/")
        self.assertIn("sync-field-resolutions", sw_resp.content.decode("utf-8"))
