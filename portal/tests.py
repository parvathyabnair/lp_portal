import io
import tempfile
import zipfile
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import Group, Permission
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .models import (
    Batch,
    BatchUploadQueue,
    Country,
    Document,
    DocumentType,
    IncomingMailConfig,
    LegalEntity,
    OutgoingMailConfig,
    PortalSettings,
    Product,
    ProductCategory,
    ProductCountry,
    ProductPackaging,
    User,
)
from .tokens import invitation_token_generator


class CustomerSignupTests(TestCase):
    """Tests for invited customer registration and access requests."""

    def setUp(self):
        self.entity = LegalEntity.objects.create(
            code="CANNA_CA",
            name="CANNA Canada Corp.",
        )
        self.country = Country.objects.create(
            code="CA",
            name="Canada",
            legal_entity=self.entity,
        )
        self.other_country = Country.objects.create(
            code="DE",
            name="Germany",
            legal_entity=self.entity,
        )
        self.invited_user = User(
            email="grower@northstarlp.ca",
            status=User.Status.PENDING_APPROVAL,
            is_active=True,
        )
        self.invited_user.set_unusable_password()
        self.invited_user.save()

        self.uidb64 = urlsafe_base64_encode(force_bytes(self.invited_user.pk))
        self.token = invitation_token_generator.make_token(self.invited_user)
        self.invite_url = reverse(
            "accept_invite",
            kwargs={"uidb64": self.uidb64, "token": self.token},
        )

    def test_invited_customer_renders_registration_page(self):
        response = self.client.get(self.invite_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "LP Portal Account")
        self.assertContains(response, self.invited_user.email)
        self.assertContains(response, "Submit Registration")
        self.assertNotContains(response, "Back to Sign in")
        self.assertContains(response, 'name="confirm_password"')
        self.assertNotContains(response, 'name="phone"')
        self.assertNotContains(response, "Phone number")
        self.assertNotContains(response, 'placeholder="Jane"')
        self.assertNotContains(response, 'placeholder="Doe"')
        self.assertContains(response, 'name="company_name"')
        reg_form = response.context["form"]
        self.assertTrue(reg_form.fields["company_name"].required)
        self.assertFalse(reg_form.fields["last_name"].required)
        self.assertNotIn("required", reg_form.fields["last_name"].widget.attrs)

    def test_invited_customer_registration_updates_user_and_syncs_entity(self):
        response = self.client.post(
            self.invite_url,
            {
                "first_name": "Claire",
                "last_name": "Bouchard",
                "company_name": "NorthStar LP",
                "email": self.invited_user.email,
                "country": self.country.pk,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Registration submitted and awaiting approval.")
        self.assertContains(
            response,
            f"Your request for <strong>{self.invited_user.email}</strong> is currently",
        )
        self.assertContains(response, "Pending Approval")
        self.assertContains(
            response,
            "You will receive an email notification once your account is approved and ready for sign-in.",
        )
        self.assertNotContains(response, "Back to Sign in")
        self.assertNotContains(response, "LP Portal Account")
        self.assertNotContains(response, "Create your account to request portal access.")

        self.invited_user.refresh_from_db()
        self.assertEqual(self.invited_user.first_name, "Claire")
        self.assertEqual(self.invited_user.last_name, "Bouchard")
        self.assertEqual(self.invited_user.company_name, "NorthStar LP")
        self.assertTrue(self.invited_user.check_password("StrongPassword123!"))
        self.assertEqual(self.invited_user.status, User.Status.PENDING_APPROVAL)
        self.assertEqual(
            list(self.invited_user.countries.values_list("code", flat=True)),
            ["CA"],
        )
        self.assertEqual(
            list(self.invited_user.legal_entities.values_list("code", flat=True)),
            ["CANNA_CA"],
        )

        revisit = self.client.get(self.invite_url)
        self.assertEqual(revisit.status_code, 200)
        self.assertContains(revisit, "Invitation link is invalid or has already been used.")
        self.assertContains(revisit, "Please ask your administrator to resend an invitation.")
        self.assertNotContains(revisit, "LP Portal Account")
        self.assertNotContains(revisit, "Create your account to request portal access.")
        self.assertNotContains(revisit, "Back to Sign in")

    def test_customer_registration_allows_blank_last_name(self):
        response = self.client.post(
            reverse("signup"),
            {
                "first_name": "Claire",
                "last_name": "",
                "company_name": "GreenLeaf Co",
                "email": "nolastname@northstarlp.ca",
                "country": self.country.pk,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Registration submitted and awaiting approval.")
        self.assertNotContains(response, "Back to Sign in")
        self.assertNotContains(response, "LP Portal Account")
        self.assertNotContains(response, "Create your account to request portal access.")
        user = User.objects.get(email="nolastname@northstarlp.ca")
        self.assertEqual(user.first_name, "Claire")
        self.assertEqual(user.last_name, "")
        self.assertEqual(user.company_name, "GreenLeaf Co")

    def test_signup_requires_company_name(self):
        response = self.client.post(
            reverse("signup"),
            {
                "first_name": "Claire",
                "last_name": "",
                "company_name": "   ",
                "email": "nocompany@northstarlp.ca",
                "country": self.country.pk,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please enter your company name.")
        self.assertFalse(User.objects.filter(email="nocompany@northstarlp.ca").exists())

    def test_signup_password_confirmation_mismatch_rejected(self):
        response = self.client.post(
            reverse("signup"),
            {
                "first_name": "Claire",
                "last_name": "",
                "company_name": "NorthStar LP",
                "email": "mismatch@northstarlp.ca",
                "country": self.country.pk,
                "password": "StrongPassword123!",
                "confirm_password": "DifferentPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Password and confirmation do not match.")
        self.assertFalse(User.objects.filter(email="mismatch@northstarlp.ca").exists())

    def test_invited_customer_cannot_change_email_to_different_address(self):
        response = self.client.post(
            self.invite_url,
            {
                "first_name": "Claire",
                "last_name": "Bouchard",
                "company_name": "NorthStar LP",
                "email": "attacker@other.com",
                "country": self.country.pk,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please enter the invited email address")
        self.invited_user.refresh_from_db()
        self.assertFalse(self.invited_user.has_usable_password())

    def test_invalid_invite_token_shows_error(self):
        bad_url = reverse(
            "accept_invite",
            kwargs={"uidb64": self.uidb64, "token": "invalid-token"},
        )
        response = self.client.get(bad_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invitation link is invalid or has already been used.")
        self.assertContains(response, "Please ask your administrator to resend an invitation.")
        self.assertNotContains(response, "LP Portal Account")
        self.assertNotContains(response, "Create your account to request portal access.")
        self.assertNotContains(response, "Back to Sign in")

    def test_signup_with_uid_and_token_query_params_onboards_invited_user(self):
        url = f"{reverse('signup')}?uid={self.uidb64}&token={self.token}"
        response = self.client.post(
            url,
            {
                "first_name": "Marcus",
                "last_name": "Lindqvist",
                "company_name": "Berlin Growers GmbH",
                "email": self.invited_user.email,
                "country": self.other_country.pk,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Registration submitted and awaiting approval.")
        self.invited_user.refresh_from_db()
        self.assertEqual(
            list(self.invited_user.countries.values_list("code", flat=True)),
            ["DE"],
        )

    def test_direct_signup_cannot_claim_existing_invited_email(self):
        response = self.client.post(
            reverse("signup"),
            {
                "first_name": "Fake",
                "last_name": "User",
                "company_name": "Fake Corp",
                "email": self.invited_user.email,
                "country": self.country.pk,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "An account with this email address already exists.")
        self.invited_user.refresh_from_db()
        self.assertFalse(self.invited_user.has_usable_password())


class PasswordResetTests(TestCase):
    """Tests for login page Reset Password option and token reset flow."""

    def setUp(self):
        self.active_user = User.objects.create_user(
            email="active-lp@northstarlp.ca",
            password="InitialPassword123!",
            first_name="Alice",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.pending_user = User.objects.create_user(
            email="pending-lp@northstarlp.ca",
            password="InitialPassword123!",
            first_name="Pending",
            status=User.Status.PENDING_APPROVAL,
            is_active=True,
        )
        self.inactive_user = User.objects.create_user(
            email="inactive-lp@northstarlp.ca",
            password="InitialPassword123!",
            first_name="Inactive",
            status=User.Status.ACTIVE,
            is_active=False,
        )

    def test_login_page_shows_reset_password_option(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("password_reset"))
        self.assertContains(response, "Forgot password?")
        self.assertNotContains(response, "Reset Password")

    def test_password_reset_full_flow_updates_password_and_invalidates_token(self):
        reset_get = self.client.get(reverse("password_reset"))
        self.assertEqual(reset_get.status_code, 200)
        self.assertNotContains(reset_get, "Back to Sign in")

        resp = self.client.post(
            reverse("password_reset"),
            {"email": "Active-LP@northstarlp.ca"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Check your email.")
        self.assertNotContains(resp, "Back to Sign in")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.active_user.email])

        uidb64 = urlsafe_base64_encode(force_bytes(self.active_user.pk))
        token = default_token_generator.make_token(self.active_user)
        confirm_url = reverse(
            "password_reset_confirm",
            kwargs={"uidb64": uidb64, "token": token},
        )
        self.assertIn(confirm_url, mail.outbox[0].body)

        get_confirm = self.client.get(confirm_url)
        self.assertEqual(get_confirm.status_code, 200)
        self.assertContains(get_confirm, "Choose New Password")
        self.assertNotContains(get_confirm, "Back to Sign in")

        mismatch = self.client.post(
            confirm_url,
            {
                "new_password": "UpdatedPassword123!",
                "confirm_password": "DifferentPassword123!",
            },
        )
        self.assertEqual(mismatch.status_code, 200)
        self.assertContains(mismatch, "New password and confirmation do not match.")
        self.active_user.refresh_from_db()
        self.assertTrue(self.active_user.check_password("InitialPassword123!"))

        success = self.client.post(
            confirm_url,
            {
                "new_password": "UpdatedPassword123!",
                "confirm_password": "UpdatedPassword123!",
            },
        )
        self.assertEqual(success.status_code, 200)
        self.assertContains(success, "Password updated.")

        self.active_user.refresh_from_db()
        self.assertTrue(self.active_user.check_password("UpdatedPassword123!"))
        self.assertFalse(self.active_user.check_password("InitialPassword123!"))

        reuse = self.client.get(confirm_url)
        self.assertEqual(reuse.status_code, 200)
        self.assertContains(reuse, "Password reset link is invalid or has expired.")

        login_resp = self.client.post(
            reverse("login"),
            {
                "email": self.active_user.email,
                "password": "UpdatedPassword123!",
            },
        )
        self.assertRedirects(login_resp, reverse("profile"))

    def test_password_reset_ignores_pending_inactive_and_unknown_emails(self):
        for email in (
            self.pending_user.email,
            self.inactive_user.email,
            "unknown@northstarlp.ca",
        ):
            resp = self.client.post(reverse("password_reset"), {"email": email})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Check your email.")
        self.assertEqual(len(mail.outbox), 0)

    def test_invalid_password_reset_token_or_uid_shows_error(self):
        bad_token_url = reverse(
            "password_reset_confirm",
            kwargs={
                "uidb64": urlsafe_base64_encode(force_bytes(self.active_user.pk)),
                "token": "invalid-token",
            },
        )
        resp_bad_token = self.client.get(bad_token_url)
        self.assertEqual(resp_bad_token.status_code, 200)
        self.assertContains(resp_bad_token, "Password reset link is invalid or has expired.")

        bad_uid_url = reverse(
            "password_reset_confirm",
            kwargs={
                "uidb64": urlsafe_base64_encode(force_bytes("not-a-uuid")),
                "token": "invalid-token",
            },
        )
        resp_bad_uid = self.client.get(bad_uid_url)
        self.assertEqual(resp_bad_uid.status_code, 200)
        self.assertContains(resp_bad_uid, "Password reset link is invalid or has expired.")

    def test_invitation_and_password_reset_tokens_expire_after_24_hours(self):
        from datetime import datetime
        from django.conf import settings as django_settings
        from .tokens import invitation_token_generator

        self.assertEqual(django_settings.PASSWORD_RESET_TIMEOUT, 86400)
        t0 = datetime(2026, 12, 1, 10, 0, 0)
        within_24h = datetime(2026, 12, 2, 9, 59, 0)
        after_24h = datetime(2026, 12, 2, 10, 0, 5)

        with patch.object(default_token_generator, "_now", return_value=t0):
            reset_token = default_token_generator.make_token(self.active_user)
        with patch.object(invitation_token_generator, "_now", return_value=t0):
            invite_token = invitation_token_generator.make_token(self.pending_user)

        with patch.object(default_token_generator, "_now", return_value=within_24h):
            self.assertTrue(default_token_generator.check_token(self.active_user, reset_token))
        with patch.object(invitation_token_generator, "_now", return_value=within_24h):
            self.assertTrue(invitation_token_generator.check_token(self.pending_user, invite_token))

        with patch.object(default_token_generator, "_now", return_value=after_24h):
            self.assertFalse(default_token_generator.check_token(self.active_user, reset_token))
        with patch.object(invitation_token_generator, "_now", return_value=after_24h):
            self.assertFalse(invitation_token_generator.check_token(self.pending_user, invite_token))


class CustomerPortalViewsTests(TestCase):
    """Tests for approved LP customer views: Dashboard, Products, Documents, Batches, Profile."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.entity_ca = LegalEntity.objects.create(code="CANNA_CA", name="CANNA Canada Corp.")
        self.entity_de = LegalEntity.objects.create(code="CANNA_DE", name="CANNA Deutschland GmbH")

        self.country_ca = Country.objects.create(code="CA", name="Canada", legal_entity=self.entity_ca)
        self.country_de = Country.objects.create(code="DE", name="Germany", legal_entity=self.entity_de)

        self.cat_base = ProductCategory.objects.create(code="BASE", name="Base Nutrients")
        self.cat_base.countries.add(self.country_ca, self.country_de)

        self.pkg_1l = ProductPackaging.objects.create(code="1L", name="1 L Bottle")
        self.pkg_1l.countries.add(self.country_ca)

        self.prod_ca = Product.objects.create(
            category=self.cat_base,
            name="Terra Vega",
            description="Vegetative nutrient.",
            usage_instructions="Mix 50 ml per 10 L water.",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_ca, country=self.country_ca, is_published=True)
        self.prod_ca.packaging.add(self.pkg_1l)

        self.prod_de = Product.objects.create(
            category=self.cat_base,
            name="Germany Exclusive",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_de, country=self.country_de, is_published=True)

        self.dt_sds = DocumentType.objects.create(
            code="SDS", name="Safety Data Sheet", has_country=True, has_product=True
        )
        self.dt_doc = DocumentType.objects.create(
            code="DOC", name="Declaration of Conformity", has_country=True, has_packaging=True
        )
        self.dt_qcc = DocumentType.objects.create(
            code="QCC", name="Quality Control Certificate", has_batch_no=True, has_product=True
        )

        self.doc_ca_pub = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Terra Vega SDS Canada",
            file=SimpleUploadedFile("terra_vega_sds_ca.pdf", b"%PDF-1.4 CA SDS", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
        )
        self.doc_pkg_ca_pub = Document.objects.create(
            package=self.pkg_1l,
            country=self.country_ca,
            doc_type=self.dt_doc,
            title="1L Bottle DoC Canada",
            file=SimpleUploadedFile("doc_1l_ca.pdf", b"%PDF-1.4 CA DOC", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
        )
        self.doc_ca_unpub = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_doc,
            title="Unpublished Draft CA",
            file=SimpleUploadedFile("draft_ca.pdf", b"%PDF-1.4 DRAFT", content_type="application/pdf"),
            status=Document.Status.UNPUBLISHED,
        )
        self.doc_de_pub = Document.objects.create(
            product=self.prod_de,
            country=self.country_de,
            doc_type=self.dt_sds,
            title="Germany SDS",
            file=SimpleUploadedFile("terra_vega_sds_de.pdf", b"%PDF-1.4 DE SDS", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
        )

        self.batch_released = Batch.objects.create(
            product=self.prod_de,
            doc_type=self.dt_qcc,
            batch_number="DE-24118",
            certificate=SimpleUploadedFile("QCC_DE_24118.pdf", b"%PDF-1.4 QCC", content_type="application/pdf"),
            status=Batch.Status.RELEASED,
        )
        self.batch_quarantine = Batch.objects.create(
            product=self.prod_ca,
            doc_type=self.dt_qcc,
            batch_number="CA-99999",
            certificate=SimpleUploadedFile("QCC_CA_99999.pdf", b"%PDF-1.4 QUARANTINE", content_type="application/pdf"),
            status=Batch.Status.QUARANTINE,
        )

        self.customer = User.objects.create_user(
            email="lp_ca@northstar.ca",
            password="Password123!",
            first_name="Claire",
            last_name="Bouchard",
            phone="+1 416 555 0100",
            company_name="NorthStar LP",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.customer.countries.set([self.country_ca])
        customer_perms = Permission.objects.filter(
            content_type__app_label="portal",
            codename__in=[
                "view_product",
                "view_document",
                "view_batch",
                "view_productpackaging",
            ],
        )
        self.customer.user_permissions.add(*customer_perms)
        self.client.force_login(self.customer)

    def test_customer_dashboard_shows_overview_and_counts(self):
        response = self.client.get(reverse("dashboard"))
        self.assertRedirects(response, reverse("products"))

    def test_products_catalog_and_detail_scoped_to_customer_entity(self):
        resp = self.client.get(reverse("products"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Terra Vega")
        self.assertContains(resp, "Base Nutrients")
        self.assertNotContains(resp, f'href="{reverse("product_categories")}"')
        self.assertNotContains(resp, "Manage Categories")
        self.assertContains(
            resp,
            f'href="{reverse("product_detail", args=[self.prod_ca.slug])}" aria-label="View Terra Vega"',
        )
        self.assertContains(
            resp,
            f'<a href="{reverse("product_detail", args=[self.prod_ca.slug])}" class="hover:text-[#00685E] transition-colors">',
        )
        self.assertNotContains(resp, "Germany Exclusive")

        pkg_list_resp = self.client.get(reverse("product_packaging"))
        self.assertEqual(pkg_list_resp.status_code, 200)
        self.assertNotContains(pkg_list_resp, f'href="{reverse("product_categories")}"')
        self.assertEqual(self.client.get(reverse("product_categories")).status_code, 403)
        self.assertEqual(
            self.client.get(
                reverse("product_category_detail", args=[self.cat_base.slug])
            ).status_code,
            403,
        )

        detail = self.client.get(reverse("product_detail", args=[self.prod_ca.slug]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Base Nutrients")
        self.assertNotContains(
            detail,
            reverse("product_category_detail", args=[self.cat_base.slug]),
        )
        self.assertContains(detail, "Usage Instructions")
        self.assertContains(detail, "Mix 50 ml per 10 L water.")
        self.assertContains(detail, "1 L Bottle")
        self.assertContains(detail, "Terra Vega SDS Canada")
        self.assertContains(detail, "1L Bottle DoC Canada")
        self.assertNotContains(detail, "Unpublished Draft CA")

        blocked = self.client.get(reverse("product_detail", args=[self.prod_de.slug]))
        self.assertEqual(blocked.status_code, 404)

        legacy_cat_perm = Permission.objects.get(
            content_type__app_label="portal", codename="view_productcategory"
        )
        self.customer.user_permissions.add(legacy_cat_perm)
        self.assertNotContains(
            self.client.get(reverse("products")), f'href="{reverse("product_categories")}"'
        )
        self.assertEqual(self.client.get(reverse("product_categories")).status_code, 403)
        self.assertEqual(
            self.client.get(
                reverse("product_category_detail", args=[self.cat_base.slug])
            ).status_code,
            403,
        )
        self.assertNotContains(
            self.client.get(reverse("product_detail", args=[self.prod_ca.slug])),
            reverse("product_category_detail", args=[self.cat_base.slug]),
        )

    def test_documents_library_preview_download_and_zip(self):
        resp = self.client.get(reverse("documents"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Terra Vega SDS Canada")
        self.assertContains(resp, "1L Bottle DoC Canada")
        self.assertNotContains(resp, "Unpublished Draft CA")
        self.assertNotContains(resp, "Germany SDS")
        self.assertContains(resp, 'id="pdf-viewer-dialog"')
        self.assertContains(resp, 'id="pdf-viewer-loading-text"')
        self.assertContains(resp, "pdfBytesCache")
        self.assertContains(resp, "vendor/pdfjs/pdf.min.mjs")
        self.assertContains(resp, "data-pdf-viewer")
        self.assertNotContains(resp, 'target="_blank"')

        preview = self.client.get(reverse("document_preview", args=[self.doc_ca_pub.slug]))
        self.assertEqual(preview.status_code, 200)
        self.assertIn("inline", preview["Content-Disposition"])

        download = self.client.get(reverse("document_download", args=[self.doc_ca_pub.slug]))
        self.assertEqual(download.status_code, 200)
        self.assertIn("attachment", download["Content-Disposition"])

        self.assertEqual(
            self.client.get(reverse("document_preview", args=[self.doc_ca_unpub.slug])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("document_download", args=[self.doc_de_pub.slug])).status_code,
            404,
        )

        zip_resp = self.client.post(
            reverse("documents_zip"),
            {"doc_ids": [str(self.doc_ca_pub.pk), str(self.doc_de_pub.pk)]},
        )
        self.assertEqual(zip_resp.status_code, 200)
        self.assertEqual(zip_resp["Content-Type"], "application/zip")
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            self.assertEqual(len(zf.namelist()), 1)
            self.assertIn("terra_vega_sds_ca", zf.namelist()[0])

    def test_batches_exact_match_search_and_certificate_access(self):
        resp = self.client.get(reverse("batches"), {"batch": "de-24118"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "DE-24118")
        self.assertContains(resp, "Germany Exclusive")

        partial = self.client.get(reverse("batches"), {"batch": "24118"})
        self.assertEqual(partial.status_code, 200)
        self.assertContains(partial, "No released batch certificate matched")

        quarantined = self.client.get(reverse("batches"), {"batch": "CA-99999"})
        self.assertEqual(quarantined.status_code, 200)
        self.assertContains(quarantined, "No released batch certificate matched")
        self.assertEqual(
            self.client.get(reverse("batch_certificate_download", args=[self.batch_quarantine.pk])).status_code,
            404,
        )

        cert = self.client.get(reverse("batch_certificate_download", args=[self.batch_released.pk]))
        self.assertEqual(cert.status_code, 200)
        self.assertIn("attachment", cert["Content-Disposition"])

    def test_profile_update_and_password_change(self):
        profile_get = self.client.get(reverse("profile"))
        self.assertEqual(profile_get.status_code, 200)
        profile_html = profile_get.content.decode()
        self.assertContains(profile_get, "Work Email")
        self.assertContains(profile_get, "Country")
        self.assertNotContains(profile_get, "Account &amp; Scope")
        self.assertNotContains(profile_get, "Account Status &amp; Role")
        self.assertNotContains(profile_get, "Assigned Countries")
        self.assertNotContains(profile_get, "Governing Legal Entities")
        self.assertEqual(profile_html.count("<section"), 1)
        self.assertContains(profile_get, "Contact Information")
        self.assertContains(profile_get, "Change Password")
        self.assertContains(profile_get, "lg:grid-cols-2")

        resp = self.client.post(
            reverse("profile"),
            {
                "action": "update_profile",
                "first_name": "Claire-Marie",
                "last_name": "Bouchard",
                "phone": "+1 416 555 0199",
                "company_name": "NorthStar Growers",
            },
        )
        self.assertRedirects(resp, reverse("profile"))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.first_name, "Claire-Marie")
        self.assertEqual(self.customer.company_name, "NorthStar Growers")

        pw_resp = self.client.post(
            reverse("profile"),
            {
                "action": "change_password",
                "current_password": "Password123!",
                "new_password": "NewStrongPassword99!",
                "confirm_password": "NewStrongPassword99!",
            },
        )
        self.assertRedirects(pw_resp, reverse("profile"))
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_password("NewStrongPassword99!"))

        admin = User.objects.create_superuser(
            email="profile-admin@canna.com",
            password="AdminPassword123!",
        )
        self.client.force_login(admin)
        admin_profile = self.client.get(reverse("profile"))
        self.assertContains(admin_profile, "Account &amp; Scope")
        self.assertContains(admin_profile, "Account Status &amp; Role")
        self.assertContains(admin_profile, "Assigned Countries")
        self.assertContains(admin_profile, "Governing Legal Entities")


class EntitiesAndCountriesTests(TestCase):
    """Tests for LegalEntity & Country CRUD and permissions on /entities/."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            email="admin@canna.com",
            password="AdminPassword123!",
        )
        self.entity = LegalEntity.objects.create(
            code="CANNA-CA",
            name="CANNA Canada Corp.",
        )
        self.entity_alt = LegalEntity.objects.create(
            code="CANNA-INTL",
            name="CANNA International NV",
        )
        self.country = Country.objects.create(
            code="CA",
            name="Canada",
            legal_entity=self.entity,
        )
        self.customer = User.objects.create_user(
            email="lp@canna.com",
            password="UserPassword123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.customer.countries.set([self.country])

    def test_customer_cannot_access_entities_page(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("entities")).status_code, 403)

    def test_readonly_user_can_view_but_cannot_mutate_entities(self):
        perm_view_le = Permission.objects.get(
            content_type__app_label="portal", codename="view_legalentity"
        )
        self.customer.user_permissions.add(perm_view_le)
        self.client.force_login(self.customer)

        resp = self.client.get(reverse("entities"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "CANNA Canada Corp.")
        self.assertNotContains(resp, "+ Add Entity")

        create_resp = self.client.post(
            reverse("entity_create"),
            {"code": "CANNA-FR", "name": "CANNA France"},
        )
        self.assertEqual(create_resp.status_code, 403)

    def test_admin_can_create_and_edit_legal_entity_and_country(self):
        self.client.force_login(self.admin)

        resp = self.client.post(
            reverse("entity_create"),
            {"code": "canna-de", "name": "CANNA Deutschland GmbH"},
        )
        self.assertRedirects(resp, reverse("entities"))
        entity_de = LegalEntity.objects.get(code="CANNA-DE")
        self.assertEqual(entity_de.name, "CANNA Deutschland GmbH")

        dup = self.client.post(
            reverse("entity_create"),
            {"code": "CANNA-DE", "name": "Duplicate"},
        )
        self.assertEqual(dup.status_code, 200)
        self.assertContains(dup, "already exists")

        edit_resp = self.client.post(
            reverse("entity_edit", args=[entity_de.pk]),
            {"code": "CANNA-DE", "name": "CANNA Germany GmbH"},
        )
        self.assertRedirects(edit_resp, reverse("entities"))
        entity_de.refresh_from_db()
        self.assertEqual(entity_de.name, "CANNA Germany GmbH")

        c_resp = self.client.post(
            reverse("country_create"),
            {"code": "nl", "name": "Netherlands", "legal_entity": str(self.entity_alt.pk)},
        )
        self.assertRedirects(c_resp, reverse("entities"))
        nl = Country.objects.get(code="NL")
        self.assertEqual(nl.legal_entity, self.entity_alt)

        c_edit = self.client.post(
            reverse("country_edit", args=[self.country.code]),
            {"name": "Canada Updated", "legal_entity": str(self.entity_alt.pk)},
        )
        self.assertRedirects(c_edit, reverse("entities"))
        self.country.refresh_from_db()
        self.assertEqual(self.country.name, "Canada Updated")
        self.assertEqual(
            list(self.customer.legal_entities.values_list("code", flat=True)),
            ["CANNA-INTL"],
        )

    def test_case_insensitive_conflict_errors_on_entity_and_country_create_and_edit(self):
        from django.core.exceptions import ValidationError

        self.client.force_login(self.admin)

        # Case-insensitive LegalEntity code conflict on create & edit
        dup_entity_code = self.client.post(
            reverse("entity_create"),
            {"code": "canna-ca", "name": "New Distinct Name"},
        )
        self.assertEqual(dup_entity_code.status_code, 200)
        self.assertContains(dup_entity_code, "A legal entity with code &#x27;CANNA-CA&#x27; already exists.")
        self.assertEqual(LegalEntity.objects.count(), 2)

        edit_entity_code_conflict = self.client.post(
            reverse("entity_edit", args=[self.entity_alt.pk]),
            {"code": "canna-ca", "name": "CANNA International NV"},
        )
        self.assertEqual(edit_entity_code_conflict.status_code, 200)
        self.assertContains(
            edit_entity_code_conflict,
            "A legal entity with code &#x27;CANNA-CA&#x27; already exists.",
        )

        # Case-insensitive LegalEntity name conflict on create & edit
        dup_entity_name = self.client.post(
            reverse("entity_create"),
            {"code": "CANNA-CT", "name": "  canna canada corp.  "},
        )
        self.assertEqual(dup_entity_name.status_code, 200)
        self.assertContains(
            dup_entity_name,
            "A legal entity with name &#x27;canna canada corp.&#x27; already exists.",
        )
        self.assertFalse(LegalEntity.objects.filter(code="CANNA-CT").exists())

        edit_entity_name_conflict = self.client.post(
            reverse("entity_edit", args=[self.entity_alt.pk]),
            {"code": "CANNA-INTL", "name": "CANNA CANADA CORP."},
        )
        self.assertEqual(edit_entity_name_conflict.status_code, 200)
        self.assertContains(
            edit_entity_name_conflict,
            "A legal entity with name &#x27;CANNA CANADA CORP.&#x27; already exists.",
        )

        # Updating same entity preserving its own code & name still succeeds
        self_edit_entity = self.client.post(
            reverse("entity_edit", args=[self.entity.pk]),
            {"code": "canna-ca", "name": "CANNA Canada Corp."},
        )
        self.assertRedirects(self_edit_entity, reverse("entities"))

        # Case-insensitive Country ISO code & name conflicts on create & edit
        dup_country_code = self.client.post(
            reverse("country_create"),
            {"code": "ca", "name": "Distinct Country", "legal_entity": str(self.entity.pk)},
        )
        self.assertEqual(dup_country_code.status_code, 200)
        self.assertContains(dup_country_code, "Country code &#x27;CA&#x27; already exists.")
        self.assertEqual(Country.objects.count(), 1)

        dup_country_name = self.client.post(
            reverse("country_create"),
            {"code": "GB", "name": "  canada ", "legal_entity": str(self.entity_alt.pk)},
        )
        self.assertEqual(dup_country_name.status_code, 200)
        self.assertContains(dup_country_name, "A country with name &#x27;canada&#x27; already exists.")
        self.assertFalse(Country.objects.filter(code="GB").exists())

        de = Country.objects.create(code="DE", name="Germany", legal_entity=self.entity_alt)
        edit_country_name_conflict = self.client.post(
            reverse("country_edit", args=[de.code]),
            {"name": "CANADA", "legal_entity": str(self.entity_alt.pk)},
        )
        self.assertEqual(edit_country_name_conflict.status_code, 200)
        self.assertContains(
            edit_country_name_conflict,
            "A country with name &#x27;CANADA&#x27; already exists.",
        )
        de.refresh_from_db()
        self.assertEqual(de.name, "Germany")

        # Updating same country preserving its own name still succeeds
        self_edit_country = self.client.post(
            reverse("country_edit", args=[de.code]),
            {"name": "germany", "legal_entity": str(self.entity_alt.pk)},
        )
        self.assertRedirects(self_edit_country, reverse("entities"))
        de.refresh_from_db()
        self.assertEqual(de.name, "germany")

        # Entities page embeds full conflict catalog even when workspace country filter hides DE
        filtered_page = self.client.get(f"{reverse('entities')}?country=CA")
        self.assertEqual(filtered_page.status_code, 200)
        self.assertContains(filtered_page, 'id="entities-conflict-records"')
        self.assertContains(filtered_page, 'id="countries-conflict-records"')
        self.assertContains(filtered_page, "CANNA-INTL")
        self.assertContains(filtered_page, '"DE"')

        search_page = self.client.get(reverse("entities"), {"q": "International"})
        self.assertEqual(search_page.status_code, 200)
        self.assertNotContains(search_page, "Clear search")
        self.assertContains(search_page, "Reset")

        # Model full_clean() also enforces case-insensitive uniqueness
        with self.assertRaises(ValidationError):
            LegalEntity(code="canna-ca", name="Other Corp").full_clean()
        with self.assertRaises(ValidationError):
            LegalEntity(code="CANNA-XX", name="canna canada corp.").full_clean()
        with self.assertRaises(ValidationError):
            Country(code="ca", name="Other", legal_entity=self.entity).full_clean()
        with self.assertRaises(ValidationError):
            Country(code="US", name="canada", legal_entity=self.entity).full_clean()

    def test_delete_protected_entity_shows_error_and_unlinked_deletes(self):
        self.client.force_login(self.admin)

        del_protected = self.client.post(
            reverse("entity_delete", args=[self.entity.pk]),
            follow=True,
        )
        self.assertEqual(del_protected.status_code, 200)
        self.assertContains(del_protected, "Cannot delete")
        self.assertTrue(LegalEntity.objects.filter(pk=self.entity.pk).exists())

        del_country = self.client.post(
            reverse("country_delete", args=[self.country.code]),
            follow=True,
        )
        self.assertEqual(del_country.status_code, 200)
        self.assertFalse(Country.objects.filter(code="CA").exists())
        self.assertEqual(list(self.customer.legal_entities.all()), [])

        del_entity = self.client.post(
            reverse("entity_delete", args=[self.entity.pk]),
            follow=True,
        )
        self.assertEqual(del_entity.status_code, 200)
        self.assertFalse(LegalEntity.objects.filter(pk=self.entity.pk).exists())


class SeedPortalAndPermissionsTests(TestCase):
    """Tests for seed_portal, approval default permissions, and superuser-only Permissions Matrix."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="superadmin@canna.com",
            password="SuperPassword123!",
        )

    def test_seed_portal_is_idempotent(self):
        call_command("seed_portal")
        call_command("seed_portal")

        self.assertEqual(
            set(Group.objects.values_list("name", flat=True)),
            {"Global Admin", "DM Role", "BU User", "Supplier", "Customer (LP User)"},
        )
        self.assertEqual(
            set(DocumentType.objects.values_list("code", flat=True)),
            {"SDS", "TDS", "DOC", "REG_CERT", "QCC"},
        )
        self.assertEqual(LegalEntity.objects.count(), 5)
        self.assertEqual(Country.objects.count(), 6)

    def test_approve_user_grants_customer_permissions_independent_of_group_name(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        pending = User.objects.create_user(
            email="pending_lp@canna.com",
            password="Password123!",
            status=User.Status.PENDING_APPROVAL,
            is_active=True,
        )
        pending.countries.set([ca])

        grp = Group.objects.get(name="Customer (LP User)")
        grp.name = "Renamed Buyers"
        grp.save()
        pending.groups.add(grp)

        self.client.force_login(self.superuser)
        resp = self.client.post(reverse("user_approve", args=[pending.pk]))
        self.assertRedirects(resp, f"{reverse('users')}?status=pending_approval")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [pending.email])
        self.assertIn("approved", mail.outbox[0].subject.lower())
        self.assertIn(f"http://testserver{reverse('login')}", mail.outbox[0].body)

        pending = User.objects.get(pk=pending.pk)
        self.assertEqual(pending.status, User.Status.ACTIVE)
        self.assertTrue(pending.has_perm("portal.view_product"))
        self.assertTrue(pending.has_perm("portal.view_document"))
        self.assertTrue(pending.has_perm("portal.view_batch"))

        self.client.force_login(pending)
        self.assertEqual(self.client.get(reverse("products")).status_code, 200)
        self.assertEqual(self.client.get(reverse("documents")).status_code, 200)
        self.assertEqual(self.client.get(reverse("batches")).status_code, 200)

    def test_approve_user_sends_approval_email_with_login_url_and_skips_duplicate(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        customer_grp = Group.objects.get(name="Customer (LP User)")
        OutgoingMailConfig.objects.create(
            host="smtp.canna.com",
            port=587,
            name="Primary SMTP",
            username="portal-noreply@canna.com",
            password="smtp-secret-password",
            is_active=True,
        )
        pending = User.objects.create_user(
            email="approved_lp@canna.com",
            password="Password123!",
            first_name="Customer",
            status=User.Status.PENDING_APPROVAL,
            is_active=True,
        )
        pending.countries.set([ca])

        self.client.force_login(self.superuser)

        list_before = self.client.get(f"{reverse('users')}?status=pending_approval")
        self.assertEqual(list_before.status_code, 200)
        self.assertNotContains(list_before, "Custom / No template")
        self.assertNotContains(list_before, "Edit &amp; Map")
        self.assertNotContains(list_before, 'id="edit-user-email"')
        self.assertNotContains(list_before, "Auto-derived Legal Entity")
        self.assertNotContains(list_before, "User Permissions")
        self.assertNotContains(list_before, "User action needed")
        self.assertNotContains(list_before, "Deactivated")
        self.assertContains(list_before, "Invite sent")
        self.assertContains(list_before, "Inactive")
        self.assertContains(list_before, "Legal Entity:")
        self.assertContains(list_before, "Role selection mandatory before approval:")
        self.assertContains(list_before, "Edit first: select mandatory role to enable Approve")
        self.assertContains(list_before, "Role required")
        self.assertContains(list_before, 'type="button" disabled aria-disabled="true"')

        blocked_resp = self.client.post(
            reverse("user_approve", args=[pending.pk]),
            follow=True,
        )
        self.assertContains(blocked_resp, "select a mandatory Role Template before approving")
        pending.refresh_from_db()
        self.assertEqual(pending.status, User.Status.PENDING_APPROVAL)
        self.assertEqual(len(mail.outbox), 0)

        missing_role_edit = self.client.post(
            reverse("user_edit", args=[pending.pk]),
            {
                "first_name": "Customer",
                "last_name": "One",
                "phone": "",
                "role": "",
                "countries": [ca.code],
            },
            follow=True,
        )
        self.assertContains(missing_role_edit, "Role Template (Group) is mandatory.")
        self.assertFalse(pending.groups.exists())

        create_missing_role = self.client.post(
            reverse("create_user"),
            {
                "first_name": "New",
                "last_name": "User",
                "company_name": "CANNA Partner",
                "email": "norole-created@canna.com",
                "role": "",
            },
        )
        self.assertEqual(create_missing_role.status_code, 200)
        self.assertContains(create_missing_role, "Please select a mandatory Role Template.")
        self.assertFalse(User.objects.filter(email="norole-created@canna.com").exists())

        self.client.post(
            reverse("user_edit", args=[pending.pk]),
            {
                "first_name": "Customer",
                "last_name": "One",
                "phone": "",
                "role": str(customer_grp.pk),
                "countries": [ca.code],
            },
        )
        pending.refresh_from_db()
        self.assertEqual(
            set(pending.user_permissions.values_list("pk", flat=True)),
            set(customer_grp.permissions.values_list("pk", flat=True)),
        )
        list_after = self.client.get(f"{reverse('users')}?status=pending_approval")
        self.assertNotContains(list_after, "Edit first: select mandatory role to enable Approve")
        self.assertContains(list_after, f'action="{reverse("user_approve", args=[pending.pk])}"')

        resp = self.client.post(reverse("user_approve", args=[pending.pk]))
        self.assertRedirects(resp, f"{reverse('users')}?status=pending_approval")

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, [pending.email])
        self.assertEqual(sent.from_email, "portal-noreply@canna.com")
        self.assertEqual(sent.subject, "Your CANNA LP Portal account has been approved")
        self.assertIn("Your CANNA LP Portal account has been approved.", sent.body)
        self.assertIn(f"http://testserver{reverse('login')}", sent.body)

        self.client.post(reverse("user_approve", args=[pending.pk]))
        self.assertEqual(len(mail.outbox), 1)

    def test_create_user_company_name_country_mode_and_status_labels(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        de = Country.objects.get(code="DE")
        customer_grp = Group.objects.get(name="Customer (LP User)")
        bu_grp = Group.objects.get(name="BU User")

        invited = User(
            email="invited_only@canna.com",
            status=User.Status.PENDING_APPROVAL,
            is_active=True,
        )
        invited.set_unusable_password()
        invited.save()

        inactive = User.objects.create_user(
            email="inactive_lp@canna.com",
            password="Password123!",
            company_name="Inactive LP",
            status=User.Status.INACTIVE,
            is_active=False,
        )

        self.client.force_login(self.superuser)

        invited_resp = self.client.get(f"{reverse('users')}?status=invited")
        self.assertContains(invited_resp, invited.email)
        self.assertContains(invited_resp, "Invite sent")
        self.assertNotContains(invited_resp, "User action needed")
        self.assertContains(invited_resp, 'id="id_create_company_name"')
        self.assertContains(invited_resp, 'id="id_create_country_single"')
        self.assertNotContains(invited_resp, 'id="id_create_password"')
        create_select_html = invited_resp.content.decode().split('id="id_create_role"')[1].split("</select>")[0]
        self.assertNotIn(f'value="{customer_grp.pk}"', create_select_html)
        self.assertIn(f'value="{bu_grp.pk}"', create_select_html)

        inactive_resp = self.client.get(f"{reverse('users')}?status=inactive")
        self.assertContains(inactive_resp, inactive.email)
        self.assertContains(inactive_resp, "Inactive")
        self.assertNotContains(inactive_resp, "Deactivated")

        missing_first_name = self.client.post(
            reverse("create_user"),
            {
                "first_name": "   ",
                "last_name": "User",
                "company_name": "CANNA CA",
                "email": "nofirstname@canna.com",
                "role": str(bu_grp.pk),
                "countries": [ca.code],
            },
        )
        self.assertEqual(missing_first_name.status_code, 200)
        self.assertContains(missing_first_name, "Please enter a first name.")
        self.assertFalse(User.objects.filter(email="nofirstname@canna.com").exists())
        self.assertContains(missing_first_name, 'id="id_create_first_name" name="first_name" type="text" required')

        missing_company = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Missing",
                "last_name": "Company",
                "company_name": "   ",
                "email": "nocompany@canna.com",
                "role": str(bu_grp.pk),
                "countries": [ca.code],
            },
        )
        self.assertEqual(missing_company.status_code, 200)
        self.assertContains(missing_company, "Please enter a company name.")

        customer_in_create = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Customer",
                "last_name": "Attempt",
                "company_name": "Canada LP",
                "email": "customer-viacreate@canna.com",
                "role": str(customer_grp.pk),
                "countries": [ca.code],
            },
        )
        self.assertEqual(customer_in_create.status_code, 200)
        self.assertFalse(User.objects.filter(email="customer-viacreate@canna.com").exists())

        edit_lp = User.objects.create_user(
            email="single-lp@canna.com",
            password="Password123!",
            company_name="Single Country LP",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        multi_country_customer = self.client.post(
            reverse("user_edit", args=[edit_lp.pk]),
            {
                "first_name": "Multi",
                "last_name": "Country",
                "phone": "",
                "role": str(customer_grp.pk),
                "countries": [ca.code, de.code],
            },
            follow=True,
        )
        self.assertContains(
            multi_country_customer,
            "Customer (LP User) accounts can only be assigned to a single country.",
        )

        mail.outbox.clear()
        create_bu = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Multi",
                "last_name": "BU",
                "company_name": "CANNA Regional",
                "email": "multi-bu@canna.com",
                "role": str(bu_grp.pk),
                "countries": [ca.code, de.code],
            },
        )
        self.assertRedirects(create_bu, f"{reverse('users')}?status=active")
        bu_user = User.objects.get(email="multi-bu@canna.com")
        self.assertEqual(bu_user.company_name, "CANNA Regional")
        self.assertEqual(
            set(bu_user.countries.values_list("code", flat=True)),
            {"CA", "DE"},
        )
        self.assertEqual(
            set(bu_user.user_permissions.values_list("pk", flat=True)),
            set(bu_grp.permissions.values_list("pk", flat=True)),
        )

        active_resp = self.client.get(f"{reverse('users')}?status=active")
        self.assertContains(active_resp, '<th scope="col" class="py-3 px-4">Company Name</th>', html=False)
        self.assertContains(active_resp, "Multi BU")
        self.assertContains(active_resp, "CANNA Regional")
        self.assertContains(active_resp, 'id="edit-country-single"')
        self.assertContains(active_resp, 'id="id_edit_country_single"')
        self.assertContains(active_resp, 'id="edit-country-multi"')
        edit_select_html = active_resp.content.decode().split('id="id_edit_role"')[1].split("</select>")[0]
        self.assertIn(
            f'<option value="{customer_grp.pk}" data-single-country="1"',
            edit_select_html,
        )
        self.assertIn(
            f'<option value="{bu_grp.pk}" data-single-country="0"',
            edit_select_html,
        )

        # Updating a user to Customer with a single country saves cleanly
        single_customer_resp = self.client.post(
            reverse("user_edit", args=[bu_user.pk]),
            {
                "first_name": "Converted",
                "last_name": "Customer",
                "phone": "",
                "role": str(customer_grp.pk),
                "countries": [de.code],
                "status_tab": "active",
            },
        )
        self.assertRedirects(single_customer_resp, f"{reverse('users')}?status=active")
        bu_user.refresh_from_db()
        self.assertEqual(list(bu_user.countries.values_list("code", flat=True)), [de.code])
        converted_resp = self.client.get(f"{reverse('users')}?status=active")
        self.assertContains(
            converted_resp,
            f'data-action="{reverse("user_edit", args=[bu_user.pk])}"',
        )
        converted_btn_html = (
            converted_resp.content.decode()
            .split(f'data-action="{reverse("user_edit", args=[bu_user.pk])}"')[1]
            .split(">")[0]
        )
        self.assertIn('data-is-customer="1"', converted_btn_html)

    def test_create_user_clears_mismatched_country_filter_and_shows_banner(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        dm_grp = Group.objects.get(name="DM Role")

        self.client.force_login(self.superuser)

        filtered_resp = self.client.get(
            reverse("users"), {"status": "active", "country": "DE"}
        )
        self.assertEqual(filtered_resp.status_code, 200)
        self.assertContains(filtered_resp, "Filtered by Country Workspace:")
        self.assertContains(filtered_resp, "Germany (DE)")
        self.assertContains(filtered_resp, "Show all countries")

        resp = self.client.post(
            reverse("create_user"),
            {
                "first_name": "NorthStar",
                "company_name": "NorthStar CA",
                "email": "northstar-ca@test.com",
                "role": str(dm_grp.pk),
                "countries": [ca.code],
                "country": "DE",
            },
            follow=True,
        )
        self.assertRedirects(resp, f"{reverse('users')}?status=active")
        self.assertContains(resp, "northstar-ca@test.com")

    def test_bu_role_legal_entity_assignment_and_country_customization(self):
        call_command("seed_portal")
        entity_intl = LegalEntity.objects.get(code="CANNA-INTL")
        bu_grp = Group.objects.get(name="BU User")
        dm_grp = Group.objects.get(name="DM Role")

        self.client.force_login(self.superuser)
        users_page = self.client.get(reverse("users"))
        self.assertEqual(users_page.status_code, 200)
        self.assertContains(users_page, f'data-bu-role="1"')
        self.assertContains(users_page, 'data-bu-entity-wrap')
        self.assertContains(users_page, entity_intl.name)

        resp_default = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Intl",
                "last_name": "BU",
                "company_name": "CANNA International",
                "email": "bu-intl-all@canna.com",
                "role": str(bu_grp.pk),
                "legal_entities": [str(entity_intl.pk)],
            },
        )
        self.assertRedirects(resp_default, f"{reverse('users')}?status=active")
        bu_all = User.objects.get(email="bu-intl-all@canna.com")
        self.assertEqual(
            set(bu_all.countries.values_list("code", flat=True)),
            {"NL", "GB"},
        )
        self.assertEqual(
            list(bu_all.legal_entities.values_list("code", flat=True)),
            ["CANNA-INTL"],
        )

        resp_custom = self.client.post(
            reverse("create_user"),
            {
                "first_name": "NL",
                "last_name": "BU",
                "company_name": "CANNA NL",
                "email": "bu-intl-nl@canna.com",
                "role": str(bu_grp.pk),
                "legal_entities": [str(entity_intl.pk)],
                "countries": ["NL"],
            },
        )
        self.assertRedirects(resp_custom, f"{reverse('users')}?status=active")
        bu_nl = User.objects.get(email="bu-intl-nl@canna.com")
        self.assertEqual(list(bu_nl.countries.values_list("code", flat=True)), ["NL"])

        self.client.post(
            reverse("user_edit", args=[bu_nl.pk]),
            {
                "first_name": "NL",
                "last_name": "BU",
                "phone": "",
                "role": str(bu_grp.pk),
                "legal_entities": [str(entity_intl.pk)],
            },
        )
        self.assertEqual(
            set(bu_nl.countries.values_list("code", flat=True)),
            {"NL", "GB"},
        )
        self.client.post(
            reverse("user_edit", args=[bu_nl.pk]),
            {
                "first_name": "NL",
                "last_name": "BU",
                "phone": "",
                "role": str(bu_grp.pk),
                "legal_entities": [str(entity_intl.pk)],
                "countries": ["GB"],
            },
        )
        self.assertEqual(list(bu_nl.countries.values_list("code", flat=True)), ["GB"])

        self.client.post(
            reverse("create_user"),
            {
                "first_name": "DM",
                "last_name": "CountryOnly",
                "company_name": "CANNA DM",
                "email": "dm-no-entity@canna.com",
                "role": str(dm_grp.pk),
                "legal_entities": [str(entity_intl.pk)],
            },
        )
        dm_user = User.objects.get(email="dm-no-entity@canna.com")
        self.assertEqual(dm_user.countries.count(), 0)

    def test_users_and_role_dropdown_visibility_for_global_admin_and_bu_user(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        global_admin_grp = Group.objects.get(name="Global Admin")
        bu_grp = Group.objects.get(name="BU User")
        customer_grp = Group.objects.get(name="Customer (LP User)")

        global_admin = User.objects.create_user(
            email="ga_actor@canna.com",
            password="Password123!",
            company_name="CANNA Global",
            status=User.Status.ACTIVE,
            is_active=True,
            is_superuser=False,
        )
        global_admin.groups.add(global_admin_grp)
        global_admin.user_permissions.set(global_admin_grp.permissions.all())
        global_admin.countries.set([ca])

        bu_actor = User.objects.create_user(
            email="bu_actor@canna.com",
            password="Password123!",
            company_name="CANNA CA",
            status=User.Status.ACTIVE,
            is_active=True,
            is_superuser=False,
        )
        bu_actor.groups.add(bu_grp)
        bu_actor.user_permissions.set(bu_grp.permissions.all())
        bu_actor.countries.set([ca])

        cust_user = User.objects.create_user(
            email="ca_lp@northstar.ca",
            password="Password123!",
            company_name="NorthStar LP",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        cust_user.groups.add(customer_grp)
        cust_user.countries.set([ca])

        self.client.force_login(self.superuser)
        super_resp = self.client.get(f"{reverse('users')}?status=active")
        self.assertContains(super_resp, self.superuser.email)
        self.assertContains(super_resp, f'<option value="{global_admin_grp.pk}"')

        pc_perms = Permission.objects.filter(
            content_type__app_label="portal",
            codename__in=("view_productcountry", "change_productcountry"),
        )
        global_admin.user_permissions.remove(*pc_perms)
        self.client.force_login(global_admin)
        ga_resp = self.client.get(f"{reverse('users')}?status=active")
        self.assertEqual(ga_resp.status_code, 200)
        self.assertNotContains(ga_resp, self.superuser.email)
        self.assertContains(ga_resp, bu_actor.email)
        self.assertNotContains(ga_resp, f'value="{global_admin_grp.pk}"')
        dm_grp = Group.objects.get(name="DM Role")
        supplier_grp = Group.objects.get(name="Supplier")
        self.assertContains(ga_resp, f'value="{bu_grp.pk}"')
        self.assertContains(ga_resp, f'value="{dm_grp.pk}"')
        self.assertContains(ga_resp, f'value="{customer_grp.pk}"')
        self.assertContains(ga_resp, f'value="{supplier_grp.pk}"')

        matrix_resp = self.client.get(reverse("permissions_matrix"))
        self.assertContains(matrix_resp, "Product Country Visibility")

        ga_all_resp = self.client.get(f"{reverse('users')}?status=all")
        self.assertNotContains(ga_all_resp, self.superuser.email)

        ga_create_admin = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Escalated",
                "company_name": "Escalated Co",
                "email": "escalated-ga@canna.com",
                "role": str(global_admin_grp.pk),
            },
        )
        self.assertEqual(ga_create_admin.status_code, 200)
        self.assertFalse(User.objects.filter(email="escalated-ga@canna.com").exists())

        add_user_perm = Permission.objects.get(
            content_type__app_label="portal", codename="add_user"
        )
        bu_actor.user_permissions.add(add_user_perm)
        self.client.force_login(bu_actor)
        bu_resp = self.client.get(f"{reverse('users')}?status=active")
        self.assertEqual(bu_resp.status_code, 200)
        self.assertContains(bu_resp, "+ Create Internal User")
        self.assertNotContains(bu_resp, self.superuser.email)
        self.assertNotContains(bu_resp, global_admin.email)
        self.assertContains(bu_resp, cust_user.email)
        self.assertNotContains(bu_resp, f'value="{global_admin_grp.pk}"')
        self.assertNotContains(bu_resp, f'value="{bu_grp.pk}"')
        self.assertContains(bu_resp, f'value="{customer_grp.pk}"')
        bu_create_select = bu_resp.content.decode().split('id="id_create_role"')[1].split("</select>")[0]
        self.assertNotIn(f'value="{customer_grp.pk}"', bu_create_select)

        bu_all_resp = self.client.get(f"{reverse('users')}?status=all")
        self.assertNotContains(bu_all_resp, self.superuser.email)
        self.assertNotContains(bu_all_resp, global_admin.email)

        for forbidden_grp in (global_admin_grp, bu_grp):
            bu_create_forbidden = self.client.post(
                reverse("create_user"),
                {
                    "first_name": "Blocked",
                    "company_name": "Blocked Role Co",
                    "email": f"blocked-{forbidden_grp.pk}@canna.com",
                    "role": str(forbidden_grp.pk),
                },
            )
            self.assertEqual(bu_create_forbidden.status_code, 200)
            self.assertFalse(
                User.objects.filter(email=f"blocked-{forbidden_grp.pk}@canna.com").exists()
            )

    def test_rejected_user_can_be_activated_with_role_and_triggers_approval_email(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        customer_grp = Group.objects.get(name="Customer (LP User)")
        rejected_user = User.objects.create_user(
            email="rejected-lp@northstar.ca",
            password="Password123!",
            first_name="Rejected",
            company_name="NorthStar Rejected LP",
            status=User.Status.REJECTED,
            is_active=True,
        )
        rejected_user.countries.set([ca])

        self.client.force_login(self.superuser)

        rej_tab = self.client.get(f"{reverse('users')}?status=rejected")
        self.assertEqual(rej_tab.status_code, 200)
        self.assertContains(rej_tab, "Role required")
        self.assertContains(rej_tab, "Activate")
        self.assertContains(rej_tab, 'type="button" disabled aria-disabled="true"')

        self.client.post(reverse("user_approve", args=[rejected_user.pk]), {"status_tab": "rejected"})
        rejected_user.refresh_from_db()
        self.assertEqual(rejected_user.status, User.Status.REJECTED)
        self.assertEqual(len(mail.outbox), 0)

        self.client.post(
            reverse("user_edit", args=[rejected_user.pk]),
            {
                "first_name": "Rejected",
                "last_name": "Customer",
                "phone": "",
                "role": str(customer_grp.pk),
                "countries": [ca.code],
                "status_tab": "rejected",
            },
        )
        rej_after_role = self.client.get(f"{reverse('users')}?status=rejected")
        self.assertContains(
            rej_after_role,
            f'action="{reverse("user_approve", args=[rejected_user.pk])}"',
        )

        activate_resp = self.client.post(
            reverse("user_approve", args=[rejected_user.pk]),
            {"status_tab": "rejected"},
        )
        self.assertRedirects(activate_resp, f"{reverse('users')}?status=rejected")
        rejected_user.refresh_from_db()
        self.assertEqual(rejected_user.status, User.Status.ACTIVE)
        self.assertTrue(rejected_user.is_active)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [rejected_user.email])
        self.assertIn("Your CANNA LP Portal account has been approved", mail.outbox[0].subject)
        self.assertIn(f"http://testserver{reverse('login')}", mail.outbox[0].body)

        self.client.post(
            reverse("user_reject", args=[rejected_user.pk]),
            {"rejection_reason": "Needs re-review"},
        )
        rejected_user.refresh_from_db()
        self.assertEqual(rejected_user.status, User.Status.REJECTED)

        toggle_resp = self.client.post(
            reverse("user_toggle_status", args=[rejected_user.pk]),
            {"status_tab": "rejected"},
        )
        self.assertRedirects(toggle_resp, f"{reverse('users')}?status=rejected")
        rejected_user.refresh_from_db()
        self.assertEqual(rejected_user.status, User.Status.ACTIVE)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].to, [rejected_user.email])

    def test_only_superuser_can_create_groups_and_map_permissions(self):
        call_command("seed_portal")
        non_super = User.objects.create_user(
            email="manager@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        view_group_perm = Permission.objects.get(
            content_type__app_label="auth", codename="view_group"
        )
        non_super.user_permissions.add(view_group_perm)

        self.client.force_login(non_super)
        view_resp = self.client.get(reverse("permissions_matrix"))
        self.assertEqual(view_resp.status_code, 200)
        self.assertNotContains(view_resp, "+ Create Group")

        self.assertEqual(
            self.client.post(reverse("group_create"), {"name": "Unauthorized Group"}).status_code,
            403,
        )
        customer_grp = Group.objects.get(name="Customer (LP User)")
        self.assertEqual(
            self.client.post(
                reverse("permissions_matrix_save", args=[customer_grp.pk]),
                {"permissions": []},
            ).status_code,
            403,
        )

        self.client.force_login(self.superuser)
        create_resp = self.client.post(
            reverse("group_create"),
            {"name": "Regional Auditor", "copy_from": str(customer_grp.pk)},
        )
        auditor_grp = Group.objects.get(name="Regional Auditor")
        self.assertRedirects(
            create_resp,
            f"{reverse('permissions_matrix')}?group={auditor_grp.pk}",
        )
        self.assertEqual(auditor_grp.permissions.count(), customer_grp.permissions.count())

        member = User.objects.create_user(
            email="auditor@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        member.groups.add(auditor_grp)

        perm_activity = Permission.objects.get(
            content_type__app_label="portal", codename="view_activity_log"
        )
        save_resp = self.client.post(
            reverse("permissions_matrix_save", args=[auditor_grp.pk]),
            {"permissions": [str(perm_activity.pk)], "sync_members": "1"},
        )
        self.assertRedirects(
            save_resp,
            f"{reverse('permissions_matrix')}?group={auditor_grp.pk}",
        )
        self.assertEqual(
            list(auditor_grp.permissions.values_list("codename", flat=True)),
            ["view_activity_log"],
        )
        member = User.objects.get(pk=member.pk)
        self.assertTrue(member.has_perm("portal.view_activity_log"))
        self.assertFalse(member.has_perm("portal.view_product"))

    def test_background_angle_elements_rendered_on_app_and_auth_pages(self):
        call_command("seed_portal")
        self.client.force_login(self.superuser)

        for url_name in ("dashboard", "products", "documents", "users", "profile"):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "bg-angle-element-left.svg")
            self.assertContains(resp, "bg%20angle%20element.svg")
            self.assertContains(resp, 'class="canna-bg-angle-left"')
            self.assertContains(resp, 'class="canna-bg-angle-right"')

        self.client.logout()
        for url_name in ("signup", "password_reset"):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "bg%20angle%20element.svg")
            self.assertContains(resp, 'class="canna-bg-angle-left-corner"')
            self.assertContains(resp, 'class="canna-bg-angle-right"')

    def test_global_admin_can_view_and_edit_permissions_but_cannot_create_groups(self):
        call_command("seed_portal")
        global_admin_grp = Group.objects.get(name="Global Admin")
        global_admin = User.objects.create_user(
            email="global_admin@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
            is_superuser=False,
        )
        global_admin.groups.add(global_admin_grp)
        global_admin.user_permissions.set(global_admin_grp.permissions.all())

        self.client.force_login(global_admin)

        resp = self.client.get(reverse("permissions_matrix"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Save Permissions")
        self.assertContains(resp, "matrix-bulk-confirm-dialog")
        self.assertNotContains(resp, "+ Create Group")
        self.assertNotContains(resp, 'data-open-dialog="delete-group-dialog"')
        self.assertNotContains(resp, "Delete Role")

        self.assertEqual(
            self.client.post(reverse("group_create"), {"name": "Blocked Group"}).status_code,
            403,
        )
        supplier_grp = Group.objects.get(name="Supplier")
        self.assertEqual(
            self.client.post(reverse("group_delete", args=[supplier_grp.pk])).status_code,
            403,
        )

        perm_view_prod = Permission.objects.get(
            content_type__app_label="portal", codename="view_product"
        )
        save_resp = self.client.post(
            reverse("permissions_matrix_save", args=[supplier_grp.pk]),
            {"permissions": [str(perm_view_prod.pk)]},
        )
        self.assertRedirects(
            save_resp,
            f"{reverse('permissions_matrix')}?group={supplier_grp.pk}",
        )
        self.assertEqual(
            list(supplier_grp.permissions.values_list("codename", flat=True)),
            ["view_product"],
        )

    def test_cannot_delete_group_with_assigned_users(self):
        from django.contrib import admin
        from django.test import RequestFactory

        temp_role = Group.objects.create(name="Temp QA Role")
        unused_role = Group.objects.create(name="Unused Temp Role")
        assigned_user = User.objects.create_user(
            email="qa-member@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        assigned_user.groups.add(temp_role)

        self.client.force_login(self.superuser)

        matrix_resp = self.client.get(
            reverse("permissions_matrix"), {"group": temp_role.pk}
        )
        self.assertEqual(matrix_resp.status_code, 200)
        self.assertContains(matrix_resp, 'data-open-dialog="delete-group-dialog"')
        self.assertContains(matrix_resp, "Delete Role")
        self.assertContains(matrix_resp, "1 user")

        blocked_resp = self.client.post(
            reverse("group_delete", args=[temp_role.pk]),
            follow=True,
        )
        self.assertTrue(Group.objects.filter(pk=temp_role.pk).exists())
        self.assertContains(
            blocked_resp,
            "Cannot delete role &#x27;Temp QA Role&#x27; while 1 user(s) are assigned to it.",
        )

        ok_resp = self.client.post(
            reverse("group_delete", args=[unused_role.pk]),
            follow=True,
        )
        self.assertFalse(Group.objects.filter(pk=unused_role.pk).exists())
        self.assertContains(ok_resp, "Deleted role group &#x27;Unused Temp Role&#x27;.")

        group_admin = admin.site._registry[Group]
        rf = RequestFactory()
        req = rf.post("/admin/auth/group/")
        req.user = self.superuser
        self.assertFalse(group_admin.has_delete_permission(req, temp_role))
        self.assertTrue(group_admin.has_delete_permission(req, Group.objects.create(name="Empty Role")))


class MasterDataAndCatalogManagementTests(TestCase):
    """Tests for Phase 2 UI: Categories, Packaging Variants, Products CRUD, and Document Types."""

    def setUp(self):
        call_command("seed_portal")
        self.entity_ca = LegalEntity.objects.get(code="CANNA-CA")
        self.entity_de = LegalEntity.objects.get(code="CANNA-DE")
        self.country_ca = Country.objects.get(code="CA")

        dm_grp = Group.objects.get(name="DM Role")
        self.dm_user = User.objects.create_user(
            email="dm_ca@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.dm_user.groups.add(dm_grp)
        self.dm_user.user_permissions.set(dm_grp.permissions.all())
        self.dm_user.countries.set([self.country_ca])

        cust_grp = Group.objects.get(name="Customer (LP User)")
        self.customer = User.objects.create_user(
            email="cust_ca@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.customer.groups.add(cust_grp)
        self.customer.user_permissions.set(cust_grp.permissions.all())
        self.customer.countries.set([self.country_ca])

    def test_dm_can_crud_categories_and_packaging_scoped_to_country(self):
        self.client.force_login(self.dm_user)

        cat_resp = self.client.post(
            reverse("product_category_create"),
            {
                "code": "substrates",
                "name": "Substrates",
                "description": "Growing media",
                "countries": [str(self.country_ca.pk)],
            },
        )
        self.assertRedirects(cat_resp, reverse("product_categories"))
        cat = ProductCategory.objects.get(code="SUBSTRATES")
        self.assertEqual(list(cat.countries.all()), [self.country_ca])

        edit_cat = self.client.post(
            reverse("product_category_edit", args=[cat.pk]),
            {
                "code": "SUBSTRATES",
                "name": "Substrates & Coco",
                "description": "Updated",
                "countries": [str(self.country_ca.pk)],
            },
        )
        self.assertRedirects(edit_cat, reverse("product_categories"))
        cat.refresh_from_db()
        self.assertEqual(cat.name, "Substrates & Coco")

        pkg_resp = self.client.post(
            reverse("product_packaging_create"),
            {
                "code": "20l",
                "name": "20 L Jerrycan",
                "description": "20 L",
                "countries": [str(self.country_ca.pk)],
            },
        )
        self.assertRedirects(pkg_resp, reverse("product_packaging"))
        pkg = ProductPackaging.objects.get(code="20L")

        edit_pkg = self.client.post(
            reverse("product_packaging_edit", args=[pkg.pk]),
            {
                "code": "20L",
                "name": "20 L Canister",
                "description": "Updated",
                "countries": [str(self.country_ca.pk)],
            },
        )
        self.assertRedirects(edit_pkg, reverse("product_packaging"))
        pkg.refresh_from_db()
        self.assertEqual(pkg.name, "20 L Canister")

        self.assertFalse(self.customer.has_perm("portal.view_productcategory"))
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("product_categories")).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("product_category_detail", args=[cat.slug])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("product_category_create"), {}).status_code, 403
        )
        self.assertEqual(
            self.client.post(reverse("product_packaging_create"), {}).status_code, 403
        )

    def test_products_crud_permissions_and_unpublish_visibility(self):
        cat = ProductCategory.objects.create(code="BASE", name="Base Nutrients")
        cat.countries.add(self.country_ca)
        pkg = ProductPackaging.objects.create(code="1L", name="1 L Bottle")
        pkg.countries.add(self.country_ca)

        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("product_create")).status_code, 403)

        self.client.force_login(self.dm_user)
        self.assertEqual(self.client.get(reverse("product_create")).status_code, 200)
        create_resp = self.client.post(
            reverse("product_create"),
            {
                "name": "Terra Vega",
                "category": str(cat.pk),
                "countries": [str(self.country_ca.pk)],
                "published_countries": [str(self.country_ca.pk)],
                "packaging": [str(pkg.pk)],
                "description": "Full description",
                "usage_instructions": "Mix 50 ml per 10 L",
            },
        )
        prod = Product.objects.get(name="Terra Vega")
        self.assertRedirects(create_resp, reverse("product_detail", args=[prod.slug]))
        self.assertTrue(prod.is_active)
        self.assertEqual(prod.usage_instructions, "Mix 50 ml per 10 L")
        self.assertTrue(
            ProductCountry.objects.filter(
                product=prod, country=self.country_ca, is_published=True
            ).exists()
        )

        edit_resp = self.client.post(
            reverse("product_edit", args=[prod.slug]),
            {
                "name": "Terra Vega Pro",
                "category": str(cat.pk),
                "countries": [str(self.country_ca.pk)],
                "published_countries": [str(self.country_ca.pk)],
                "packaging": [str(pkg.pk)],
                "description": "Updated desc",
                "usage_instructions": "Mix 40 ml per 10 L",
            },
        )
        self.assertRedirects(edit_resp, reverse("product_detail", args=[prod.slug]))
        prod.refresh_from_db()
        self.assertEqual(prod.name, "Terra Vega Pro")
        self.assertEqual(prod.usage_instructions, "Mix 40 ml per 10 L")

        toggle_resp = self.client.post(reverse("product_toggle_active", args=[prod.pk]))
        self.assertRedirects(toggle_resp, reverse("products"))
        prod.refresh_from_db()
        self.assertFalse(prod.is_active)
        self.assertFalse(
            ProductCountry.objects.get(
                product=prod, country=self.country_ca
            ).is_published
        )

        self.assertEqual(
            self.client.get(reverse("product_detail", args=[prod.slug])).status_code, 200
        )
        self.client.force_login(self.customer)
        self.assertEqual(
            self.client.get(reverse("product_detail", args=[prod.slug])).status_code, 404
        )
        self.assertEqual(
            self.client.get(reverse("product_edit", args=[prod.slug])).status_code, 403
        )

    def test_document_types_crud_and_tag_booleans(self):
        self.client.force_login(self.dm_user)

        resp = self.client.get(reverse("document_types"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Safety Data Sheet (SDS)")

        create_resp = self.client.post(
            reverse("document_type_create"),
            {
                "code": "coa",
                "name": "Certificate of Analysis",
                "description": "Lot lab report",
                "has_batch_no": "on",
                "has_product": "on",
            },
        )
        self.assertRedirects(create_resp, reverse("document_types"))
        dt = DocumentType.objects.get(code="COA")
        self.assertTrue(dt.has_batch_no)
        self.assertFalse(dt.has_country)
        self.assertTrue(dt.has_product)
        self.assertFalse(dt.has_packaging)

        edit_resp = self.client.post(
            reverse("document_type_edit", args=[dt.pk]),
            {
                "code": "COA",
                "name": "Certificate of Analysis (Updated)",
                "description": "Lot lab report",
                "has_batch_no": "on",
                "has_country": "on",
                "has_product": "on",
            },
        )
        self.assertRedirects(edit_resp, reverse("document_types"))
        dt.refresh_from_db()
        self.assertEqual(dt.name, "Certificate of Analysis (Updated)")
        self.assertTrue(dt.has_country)

        self.assertEqual(
            self.client.post(reverse("document_type_delete", args=[dt.pk])).status_code,
            403,
        )
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("document_types")).status_code, 403)


class DocumentUploadAndMappingTests(TestCase):
    """Tests for Phase 3 Item 1: PDF Upload, Dynamic Tag Mapping, and Supplier Visibility."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        call_command("seed_portal")
        self.entity_ca = LegalEntity.objects.get(code="CANNA-CA")
        self.entity_de = LegalEntity.objects.get(code="CANNA-DE")
        self.country_ca = Country.objects.get(code="CA")
        self.country_de = Country.objects.get(code="DE")

        self.cat_base = ProductCategory.objects.create(code="BASE", name="Base Nutrients")
        self.cat_base.countries.add(self.country_ca, self.country_de)

        self.pkg_1l = ProductPackaging.objects.create(code="1L", name="1 L Bottle")
        self.pkg_1l.countries.add(self.country_ca)

        self.prod_ca = Product.objects.create(
            category=self.cat_base,
            name="Terra Vega",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_ca, country=self.country_ca, is_published=True)
        self.prod_ca.packaging.add(self.pkg_1l)

        self.prod_de = Product.objects.create(
            category=self.cat_base,
            name="Terra Flores DE",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_de, country=self.country_de, is_published=True)

        self.dt_sds = DocumentType.objects.get(code="SDS")
        self.dt_doc = DocumentType.objects.get(code="DOC")
        self.dt_qcc = DocumentType.objects.get(code="QCC")
        self.dt_policy = DocumentType.objects.create(
            code="POLICY",
            name="Compliance Policy",
            has_batch_no=False,
            has_country=False,
            has_product=False,
            has_packaging=False,
        )

        self.admin = User.objects.create_superuser(
            email="admin@canna.com",
            password="Password123!",
        )

        supplier_grp = Group.objects.get(name="Supplier")
        self.supplier1 = User.objects.create_user(
            email="supplier1@plantresearch.com",
            password="Password123!",
            first_name="Hendrik",
            last_name="Jansen",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.supplier1.groups.add(supplier_grp)
        self.supplier1.user_permissions.set(supplier_grp.permissions.all())
        self.supplier1.countries.set([self.country_ca])

        self.supplier2 = User.objects.create_user(
            email="supplier2@distrifill.com",
            password="Password123!",
            first_name="Sven",
            last_name="Bakker",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.supplier2.groups.add(supplier_grp)
        self.supplier2.user_permissions.set(supplier_grp.permissions.all())
        self.supplier2.countries.set([self.country_ca])

        dm_grp = Group.objects.get(name="DM Role")
        self.dm_ca = User.objects.create_user(
            email="dm_ca@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.dm_ca.groups.add(dm_grp)
        self.dm_ca.user_permissions.set(dm_grp.permissions.all())
        self.dm_ca.countries.set([self.country_ca])

        bu_grp = Group.objects.get(name="BU User")
        self.bu_ca = User.objects.create_user(
            email="bu_ca@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.bu_ca.groups.add(bu_grp)
        self.bu_ca.user_permissions.set(bu_grp.permissions.all())
        self.bu_ca.countries.set([self.country_ca])

        cust_grp = Group.objects.get(name="Customer (LP User)")
        self.customer_ca = User.objects.create_user(
            email="cust_ca@northstar.ca",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.customer_ca.groups.add(cust_grp)
        self.customer_ca.user_permissions.set(cust_grp.permissions.all())
        self.customer_ca.countries.set([self.country_ca])

    def _pdf(self, name="sample.pdf", payload=b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"):
        return SimpleUploadedFile(name, payload, content_type="application/pdf")

    def test_pdf_only_validation_rejects_bad_extensions_and_bad_magic_headers(self):
        self.client.force_login(self.supplier1)

        bad_ext = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "SDS",
                "title": "Archive Upload",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "file": SimpleUploadedFile("bundle.zip", b"%PDF-1.4 fake", content_type="application/zip"),
            },
        )
        self.assertEqual(bad_ext.status_code, 200)
        self.assertContains(bad_ext, "Only PDF files (.pdf) are allowed")
        self.assertEqual(Document.objects.count(), 0)

        bad_magic = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "SDS",
                "title": "Spoofed PDF",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "file": SimpleUploadedFile("spoof.pdf", b"PK\x03\x04ZIPPAYLOAD", content_type="application/pdf"),
            },
        )
        self.assertEqual(bad_magic.status_code, 200)
        self.assertContains(bad_magic, "valid PDF header (%PDF-)")
        self.assertEqual(Document.objects.count(), 0)

        empty_pdf = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "SDS",
                "title": "Empty PDF",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "file": SimpleUploadedFile("empty.pdf", b"", content_type="application/pdf"),
            },
        )
        self.assertEqual(empty_pdf.status_code, 200)
        self.assertContains(empty_pdf, "empty")
        self.assertEqual(Document.objects.count(), 0)

        raw_bytes = b"%PDF-1.7\n%CANNA-TEST-CONTENT\n"
        ok_resp = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "SDS",
                "title": "Valid Uppercase PDF",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "file": self._pdf("TERRA_VEGA_SDS.PDF", raw_bytes),
            },
        )
        self.assertRedirects(ok_resp, reverse("documents"))
        doc = Document.objects.get(title="Valid Uppercase PDF")
        self.assertEqual(doc.status, Document.Status.UNPUBLISHED)
        self.assertIsNone(doc.published_at)
        self.assertIsNone(doc.reviewed_by)
        self.assertEqual(doc.created_by, self.supplier1)
        with doc.file.open("rb") as fh:
            self.assertEqual(fh.read(), raw_bytes)

    def test_dynamic_tag_boolean_requirements_by_document_type(self):
        self.client.force_login(self.supplier1)

        get_resp = self.client.get(reverse("document_upload"))
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'id="doc-type-rules"')
        self.assertContains(get_resp, 'data-tag-field="batch_number"')
        upload_html = get_resp.content.decode()
        self.assertIn("Choose PDF File", upload_html)
        self.assertIn("applySelectedFile", upload_html)
        self.assertIn("opacity: 0", upload_html)
        self.assertNotIn("Document Mapping Tags", upload_html)
        self.assertNotIn("dynamic-tags-hint", upload_html)
        self.assertNotIn("Maximum 15 MB.", upload_html)
        self.assertNotIn("%PDF-</span> header", upload_html)
        self.assertIn("Uploads default to <strong class=\"text-slate-900\">unpublished</strong> until reviewed and published by CANNA Regulatory or Business Unit teams.", upload_html)
        self.assertIn('id="dynamic-tag-fields"', upload_html)
        self.assertLess(upload_html.index('id="pdf-dropzone"'), upload_html.index('id="id_doc_type"'))
        self.assertLess(upload_html.index('id="pdf-dropzone"'), upload_html.index('id="id_title"'))
        self.assertLess(upload_html.index('id="id_title"'), upload_html.index('id="dynamic-tag-fields"'))
        self.assertEqual(str(DocumentType(code="SDS", name="Safety Data Sheet (SDS)")), "Safety Data Sheet (SDS)")
        self.assertEqual(str(DocumentType(code="TDS", name="Technical Data Sheet / PDS (TDS)")), "Technical Data Sheet / PDS (TDS)")
        self.assertEqual(str(DocumentType(code="DOC", name="Declaration of Conformity (DoC)")), "Declaration of Conformity (DoC)")
        self.assertEqual(str(DocumentType(code="QCC", name="Quality Control Certificate")), "Quality Control Certificate (QCC)")

        missing_sds = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "SDS",
                "title": "Incomplete SDS",
                "file": self._pdf("sds.pdf"),
            },
        )
        self.assertEqual(missing_sds.status_code, 200)
        self.assertContains(missing_sds, "Product is required for SDS documents.")
        self.assertContains(missing_sds, "Country is required for SDS documents.")

        missing_doc = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "DOC",
                "title": "Incomplete DoC",
                "product": str(self.prod_ca.pk),
                "file": self._pdf("doc.pdf"),
            },
        )
        self.assertEqual(missing_doc.status_code, 200)
        self.assertContains(missing_doc, "Packaging is required for DOC documents.")
        self.assertContains(missing_doc, "Country is required for DOC documents.")

        valid_doc = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "DOC",
                "title": "1L Bottle DoC Canada",
                "product": str(self.prod_ca.pk),
                "package": str(self.pkg_1l.pk),
                "country": "CA",
                "file": self._pdf("doc_1l_ca.pdf"),
            },
        )
        self.assertRedirects(valid_doc, reverse("documents"))
        doc_obj = Document.objects.get(title="1L Bottle DoC Canada")
        self.assertIsNone(doc_obj.product)
        self.assertEqual(doc_obj.package, self.pkg_1l)
        self.assertEqual(doc_obj.country, self.country_ca)
        self.assertEqual(doc_obj.status, Document.Status.UNPUBLISHED)

        missing_qcc = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "QCC",
                "title": "Missing Batch QCC",
                "product": str(self.prod_ca.pk),
                "file": self._pdf("qcc.pdf"),
            },
        )
        self.assertEqual(missing_qcc.status_code, 200)
        self.assertContains(missing_qcc, "Batch number is required for QCC documents.")

        valid_qcc = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "QCC",
                "title": "Lot CA-24118 Certificate",
                "product": str(self.prod_ca.pk),
                "batch_number": "CA-24118",
                "file": self._pdf("qcc_ca24118.pdf"),
            },
        )
        self.assertRedirects(valid_qcc, reverse("documents"))
        qcc_obj = Document.objects.get(title="Lot CA-24118 Certificate")
        self.assertEqual(qcc_obj.batch_number, "CA-24118")
        self.assertEqual(qcc_obj.product, self.prod_ca)
        self.assertIsNone(qcc_obj.country)
        self.assertEqual(qcc_obj.status, Document.Status.UNPUBLISHED)

        valid_policy = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "POLICY",
                "title": "General Compliance Charter",
                "file": self._pdf("charter.pdf"),
            },
        )
        self.assertRedirects(valid_policy, reverse("documents"))
        pol_obj = Document.objects.get(title="General Compliance Charter")
        self.assertIsNone(pol_obj.product)
        self.assertIsNone(pol_obj.package)
        self.assertIsNone(pol_obj.country)
        self.assertEqual(pol_obj.batch_number, "")

    def test_suppliers_only_see_own_uploads_while_dm_bu_and_customer_follow_scope(self):
        doc_s1 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Supplier 1 Pending SDS",
            file=self._pdf("s1_sds.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier1,
        )
        doc_s2 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_doc,
            package=self.pkg_1l,
            title="Supplier 2 Pending DoC",
            file=self._pdf("s2_doc.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier2,
        )
        doc_pub_ca = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Official Published CA SDS",
            file=self._pdf("official_ca.pdf"),
            status=Document.Status.PUBLISHED,
            created_by=self.admin,
        )
        doc_de = Document.objects.create(
            product=self.prod_de,
            country=self.country_de,
            doc_type=self.dt_sds,
            title="Germany Pending SDS",
            file=self._pdf("de_sds.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.admin,
        )

        self.client.force_login(self.supplier1)
        list_s1 = self.client.get(reverse("documents"))
        self.assertEqual(list_s1.status_code, 200)
        self.assertContains(list_s1, "Supplier 1 Pending SDS")
        self.assertNotContains(list_s1, "Supplier 2 Pending DoC")
        self.assertNotContains(list_s1, "Official Published CA SDS")
        self.assertNotContains(list_s1, "Germany Pending SDS")

        detail_s1 = self.client.get(reverse("product_detail", args=[self.prod_ca.slug]))
        self.assertEqual(detail_s1.status_code, 200)
        self.assertContains(detail_s1, "Supplier 1 Pending SDS")
        self.assertNotContains(detail_s1, "Official Published CA SDS")

        self.assertEqual(
            self.client.get(reverse("document_preview", args=[doc_s1.slug])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("document_preview", args=[doc_s2.slug])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("document_download", args=[doc_pub_ca.slug])).status_code,
            404,
        )

        cross_entity = self.client.post(
            reverse("document_upload"),
            {
                "doc_type": "SDS",
                "title": "Cross Entity Attempt",
                "product": str(self.prod_de.pk),
                "country": "DE",
                "file": self._pdf("de.pdf"),
            },
        )
        self.assertEqual(cross_entity.status_code, 200)
        self.assertFalse(Document.objects.filter(title="Cross Entity Attempt").exists())

        self.client.force_login(self.customer_ca)
        list_cust = self.client.get(reverse("documents"))
        self.assertEqual(list_cust.status_code, 200)
        self.assertContains(list_cust, "Official Published CA SDS")
        self.assertNotContains(list_cust, "Supplier 1 Pending SDS")
        self.assertNotContains(list_cust, "Supplier 2 Pending DoC")
        self.assertEqual(self.client.get(reverse("document_upload")).status_code, 403)

        self.client.force_login(self.bu_ca)
        list_bu = self.client.get(reverse("documents"))
        self.assertEqual(list_bu.status_code, 200)
        self.assertContains(list_bu, "Supplier 1 Pending SDS")
        self.assertContains(list_bu, "Supplier 2 Pending DoC")
        self.assertContains(list_bu, "Official Published CA SDS")
        self.assertNotContains(list_bu, "Germany Pending SDS")
        self.assertEqual(self.client.get(reverse("document_upload")).status_code, 403)
        self.assertEqual(self.client.get(reverse("document_edit", args=[doc_s1.slug])).status_code, 403)

    def test_document_edit_permissions_dynamic_mapping_and_file_replacement(self):
        doc_s1 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Initial Supplier Upload",
            file=self._pdf("initial.pdf", b"%PDF-1.4 INITIAL"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier1,
        )
        doc_de = Document.objects.create(
            product=self.prod_de,
            country=self.country_de,
            doc_type=self.dt_sds,
            title="Germany SDS",
            file=self._pdf("de.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.admin,
        )

        self.client.force_login(self.supplier1)
        self.assertEqual(
            self.client.get(reverse("document_edit", args=[doc_s1.slug])).status_code,
            403,
        )

        self.client.force_login(self.dm_ca)
        self.assertEqual(
            self.client.get(reverse("document_edit", args=[doc_de.slug])).status_code,
            404,
        )
        edit_get = self.client.get(reverse("document_edit", args=[doc_s1.slug]))
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "initial.pdf")
        self.assertContains(edit_get, 'class="min-w-0 flex-1"')
        self.assertContains(edit_get, 'titleInput.dataset.userEdited = "0"')

        bad_replace = self.client.post(
            reverse("document_edit", args=[doc_s1.slug]),
            {
                "doc_type": "SDS",
                "title": "Updated Title",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "file": SimpleUploadedFile("bad.pdf", b"NOT_A_PDF", content_type="application/pdf"),
            },
        )
        self.assertEqual(bad_replace.status_code, 200)
        self.assertContains(bad_replace, "valid PDF header (%PDF-)")

        edit_post = self.client.post(
            reverse("document_edit", args=[doc_s1.slug]),
            {
                "doc_type": "QCC",
                "title": "Remapped Lot Certificate",
                "product": str(self.prod_ca.pk),
                "batch_number": "CA-24999",
            },
        )
        self.assertRedirects(edit_post, reverse("documents"))
        doc_s1.refresh_from_db()
        self.assertEqual(doc_s1.title, "Remapped Lot Certificate")
        self.assertEqual(doc_s1.doc_type, self.dt_qcc)
        self.assertEqual(doc_s1.batch_number, "CA-24999")
        self.assertIsNone(doc_s1.country)
        self.assertEqual(doc_s1.status, Document.Status.UNPUBLISHED)
        self.assertEqual(doc_s1.updated_by, self.dm_ca)
        with doc_s1.file.open("rb") as fh:
            self.assertEqual(fh.read(), b"%PDF-1.4 INITIAL")

        replace_post = self.client.post(
            reverse("document_edit", args=[doc_s1.slug]),
            {
                "doc_type": "QCC",
                "title": "Remapped Lot Certificate v2",
                "product": str(self.prod_ca.pk),
                "batch_number": "CA-24999",
                "file": self._pdf("replaced.pdf", b"%PDF-1.7 REPLACED"),
            },
        )
        self.assertRedirects(replace_post, reverse("documents"))
        doc_s1.refresh_from_db()
        with doc_s1.file.open("rb") as fh:
            self.assertEqual(fh.read(), b"%PDF-1.7 REPLACED")

        pub_1 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Published SDS 1",
            file=self._pdf("p1.pdf"),
            status=Document.Status.PUBLISHED,
            created_by=self.admin,
        )
        pub_2 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_doc,
            package=self.pkg_1l,
            title="Published DoC 2",
            file=self._pdf("p2.pdf"),
            status=Document.Status.PUBLISHED,
            created_by=self.admin,
        )
        collide = self.client.post(
            reverse("document_edit", args=[pub_2.slug]),
            {
                "doc_type": "SDS",
                "title": "Published DoC 2",
                "product": str(self.prod_ca.pk),
                "country": "CA",
            },
        )
        self.assertEqual(collide.status_code, 200)
        self.assertContains(collide, "Another published SDS document already exists")
        pub_2.refresh_from_db()
        self.assertEqual(pub_2.doc_type, self.dt_doc)
        self.assertEqual(pub_1.status, Document.Status.PUBLISHED)


class DocumentPublishingLifecycleTests(TestCase):
    """Tests for Phase 3 Item 2: DM / BU Document Review, Status Switch, Rename/Delete, and UniqueConstraint Handling."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        call_command("seed_portal")
        self.entity_ca = LegalEntity.objects.get(code="CANNA-CA")
        self.entity_de = LegalEntity.objects.get(code="CANNA-DE")
        self.country_ca = Country.objects.get(code="CA")
        self.country_de = Country.objects.get(code="DE")

        self.cat_base = ProductCategory.objects.create(code="BASE", name="Base Nutrients")
        self.cat_base.countries.add(self.country_ca, self.country_de)

        self.pkg_1l = ProductPackaging.objects.create(code="1L", name="1 L Bottle")
        self.pkg_1l.countries.add(self.country_ca)
        self.pkg_5l = ProductPackaging.objects.create(code="5L", name="5 L Canister")
        self.pkg_5l.countries.add(self.country_ca)

        self.prod_ca = Product.objects.create(
            category=self.cat_base,
            name="Terra Vega",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_ca, country=self.country_ca, is_published=True)
        self.prod_ca.packaging.add(self.pkg_1l, self.pkg_5l)

        self.prod_de = Product.objects.create(
            category=self.cat_base,
            name="Terra Flores DE",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_de, country=self.country_de, is_published=True)

        self.dt_sds = DocumentType.objects.get(code="SDS")
        self.dt_doc = DocumentType.objects.get(code="DOC")

        self.admin = User.objects.create_superuser(
            email="admin@canna.com",
            password="Password123!",
        )

        supplier_grp = Group.objects.get(name="Supplier")
        self.supplier_ca = User.objects.create_user(
            email="supplier@plantresearch.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.supplier_ca.groups.add(supplier_grp)
        self.supplier_ca.user_permissions.set(supplier_grp.permissions.all())
        self.supplier_ca.countries.set([self.country_ca])

        dm_grp = Group.objects.get(name="DM Role")
        self.dm_ca = User.objects.create_user(
            email="dm_ca@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.dm_ca.groups.add(dm_grp)
        self.dm_ca.user_permissions.set(dm_grp.permissions.all())
        self.dm_ca.countries.set([self.country_ca])

        bu_grp = Group.objects.get(name="BU User")
        self.bu_ca = User.objects.create_user(
            email="bu_ca@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.bu_ca.groups.add(bu_grp)
        self.bu_ca.user_permissions.set(bu_grp.permissions.all())
        self.bu_ca.countries.set([self.country_ca])

        cust_grp = Group.objects.get(name="Customer (LP User)")
        self.customer_ca = User.objects.create_user(
            email="cust_ca@northstar.ca",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.customer_ca.groups.add(cust_grp)
        self.customer_ca.user_permissions.set(cust_grp.permissions.all())
        self.customer_ca.countries.set([self.country_ca])

    def _pdf(self, name="doc.pdf"):
        return SimpleUploadedFile(name, b"%PDF-1.4\n%%EOF\n", content_type="application/pdf")

    def test_bu_and_dm_can_toggle_all_three_statuses_within_scope(self):
        doc_ca = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Terra Vega SDS CA v1",
            file=self._pdf("tv_sds_ca.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier_ca,
        )
        doc_de = Document.objects.create(
            product=self.prod_de,
            country=self.country_de,
            doc_type=self.dt_sds,
            title="Terra Flores SDS DE",
            file=self._pdf("tf_sds_de.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.admin,
        )

        self.client.force_login(self.supplier_ca)
        self.assertEqual(
            self.client.post(reverse("document_status", args=[doc_ca.pk]), {"status": "published"}).status_code,
            403,
        )
        self.client.force_login(self.customer_ca)
        self.assertEqual(
            self.client.post(reverse("document_status", args=[doc_ca.pk]), {"status": "published"}).status_code,
            403,
        )

        self.client.force_login(self.bu_ca)
        self.assertEqual(
            self.client.post(reverse("document_status", args=[doc_de.pk]), {"status": "published"}).status_code,
            404,
        )

        pub_resp = self.client.post(
            reverse("document_status", args=[doc_ca.pk]),
            {"status": "published"},
        )
        self.assertRedirects(pub_resp, reverse("documents"))
        doc_ca.refresh_from_db()
        self.assertEqual(doc_ca.status, Document.Status.PUBLISHED)
        self.assertIsNotNone(doc_ca.published_at)
        self.assertEqual(doc_ca.reviewed_by, self.bu_ca)

        self.client.force_login(self.customer_ca)
        self.assertContains(self.client.get(reverse("documents")), "Terra Vega SDS CA v1")

        self.client.force_login(self.bu_ca)
        toggle_resp = self.client.post(reverse("document_status", args=[doc_ca.pk]))
        self.assertRedirects(toggle_resp, reverse("documents"))
        doc_ca.refresh_from_db()
        self.assertEqual(doc_ca.status, Document.Status.UNPUBLISHED)
        self.assertIsNone(doc_ca.published_at)

        self.client.force_login(self.customer_ca)
        self.assertNotContains(self.client.get(reverse("documents")), "Terra Vega SDS CA v1")

        self.client.force_login(self.dm_ca)
        dm_docs = self.client.get(reverse("documents"))
        self.assertContains(dm_docs, "Uploaded Date")
        self.assertContains(dm_docs, "Not Published")
        self.assertNotContains(dm_docs, "Mark Pending Review")
        self.assertNotContains(dm_docs, "Pending Review")

        invalid_resp = self.client.post(
            reverse("document_status", args=[doc_ca.pk]),
            {"status": "pending_review"},
        )
        self.assertRedirects(invalid_resp, reverse("documents"))
        doc_ca.refresh_from_db()
        self.assertEqual(doc_ca.status, Document.Status.UNPUBLISHED)

    def test_publishing_new_version_atomically_unpublishes_previous_doc_for_same_mapping(self):
        doc_v1 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Terra Vega SDS CA v1",
            file=self._pdf("sds_v1.pdf"),
            status=Document.Status.PUBLISHED,
            created_by=self.admin,
        )
        doc_v2 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Terra Vega SDS CA v2",
            file=self._pdf("sds_v2.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier_ca,
        )

        # Documents page renders conflict metadata for confirmation modal
        self.client.force_login(self.bu_ca)
        list_resp = self.client.get(reverse("documents"))
        self.assertContains(list_resp, "data-confirm-publish-form")
        self.assertContains(list_resp, 'data-replace-title="Terra Vega SDS CA v1"')

        # Publishing v2 automatically unpublishes v1 inside transaction.atomic()
        replace_resp = self.client.post(
            reverse("document_status", args=[doc_v2.pk]),
            {"status": "published"},
            follow=True,
        )
        self.assertEqual(replace_resp.status_code, 200)
        self.assertContains(replace_resp, "automatically unpublished previous version")

        doc_v1.refresh_from_db()
        doc_v2.refresh_from_db()
        self.assertEqual(doc_v1.status, Document.Status.UNPUBLISHED)
        self.assertIsNone(doc_v1.published_at)
        self.assertEqual(doc_v1.reviewed_by, self.bu_ca)
        self.assertEqual(doc_v2.status, Document.Status.PUBLISHED)
        self.assertEqual(doc_v2.reviewed_by, self.bu_ca)

        # Customer sees v2 and not v1
        self.client.force_login(self.customer_ca)
        cust_resp = self.client.get(reverse("documents"))
        self.assertContains(cust_resp, "Terra Vega SDS CA v2")
        self.assertNotContains(cust_resp, "Terra Vega SDS CA v1")

        # Packaging-only DOCs (product=None) for different packages in same country remain independently published
        doc_1l = Document.objects.create(
            package=self.pkg_1l,
            country=self.country_ca,
            doc_type=self.dt_doc,
            title="1L DoC CA",
            file=self._pdf("doc_1l.pdf"),
            status=Document.Status.PUBLISHED,
            created_by=self.admin,
        )
        doc_5l = Document.objects.create(
            package=self.pkg_5l,
            country=self.country_ca,
            doc_type=self.dt_doc,
            title="5L DoC CA",
            file=self._pdf("doc_5l.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier_ca,
        )
        self.client.force_login(self.dm_ca)
        self.client.post(reverse("document_status", args=[doc_5l.pk]), {"status": "published"})
        doc_1l.refresh_from_db()
        doc_5l.refresh_from_db()
        self.assertEqual(doc_1l.status, Document.Status.PUBLISHED)
        self.assertEqual(doc_5l.status, Document.Status.PUBLISHED)

    def test_dm_rename_edit_confirm_replace_and_delete(self):
        doc_v1 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Active SDS v1",
            file=self._pdf("v1.pdf"),
            status=Document.Status.PUBLISHED,
            created_by=self.admin,
        )
        doc_v2 = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Draft SDS v2",
            file=self._pdf("v2.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier_ca,
        )
        doc_de = Document.objects.create(
            product=self.prod_de,
            country=self.country_de,
            doc_type=self.dt_sds,
            title="Germany SDS",
            file=self._pdf("de.pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.admin,
        )

        # BU User & Supplier cannot delete documents (403)
        self.client.force_login(self.bu_ca)
        self.assertEqual(
            self.client.post(reverse("document_delete", args=[doc_v2.pk])).status_code,
            403,
        )
        self.client.force_login(self.supplier_ca)
        self.assertEqual(
            self.client.post(reverse("document_delete", args=[doc_v2.pk])).status_code,
            403,
        )

        # DM edits/renames v2 and sets status=published without confirm_replace -> shows confirmation prompt
        self.client.force_login(self.dm_ca)
        unconfirmed = self.client.post(
            reverse("document_edit", args=[doc_v2.slug]),
            {
                "doc_type": "SDS",
                "title": "Terra Vega SDS CA Official v2",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "status": "published",
            },
        )
        self.assertEqual(unconfirmed.status_code, 200)
        self.assertContains(unconfirmed, "Another published SDS document already exists")
        self.assertContains(unconfirmed, "Confirm replacement")

        # Submitting with confirm_replace=on renames, publishes v2, and unpublishes v1 atomically
        confirmed = self.client.post(
            reverse("document_edit", args=[doc_v2.slug]),
            {
                "doc_type": "SDS",
                "title": "Terra Vega SDS CA Official v2",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "status": "published",
                "confirm_replace": "on",
            },
        )
        self.assertRedirects(confirmed, reverse("documents"))
        doc_v1.refresh_from_db()
        doc_v2.refresh_from_db()
        self.assertEqual(doc_v1.status, Document.Status.UNPUBLISHED)
        self.assertEqual(doc_v2.status, Document.Status.PUBLISHED)
        self.assertEqual(doc_v2.title, "Terra Vega SDS CA Official v2")

        # DM cannot delete out-of-scope DE doc (404), can delete in-scope CA doc
        self.assertEqual(
            self.client.post(reverse("document_delete", args=[doc_de.pk])).status_code,
            404,
        )
        del_resp = self.client.post(reverse("document_delete", args=[doc_v1.pk]))
        self.assertRedirects(del_resp, reverse("documents"))
        self.assertFalse(Document.objects.filter(pk=doc_v1.pk).exists())


class ActivityLogTests(TestCase):
    """Tests for Full Activity Log Page (/activity/): RBAC, entity scoping, filters, and pagination."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        call_command("seed_portal")
        self.entity_ca = LegalEntity.objects.get(code="CANNA-CA")
        self.entity_de = LegalEntity.objects.get(code="CANNA-DE")
        self.country_ca = Country.objects.get(code="CA")
        self.country_de = Country.objects.get(code="DE")

        self.cat_base = ProductCategory.objects.create(code="BASE", name="Base Nutrients")
        self.cat_base.countries.add(self.country_ca, self.country_de)

        self.prod_ca = Product.objects.create(
            category=self.cat_base,
            name="Terra Vega",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_ca, country=self.country_ca, is_published=True)

        self.prod_de = Product.objects.create(
            category=self.cat_base,
            name="Terra Flores DE",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_de, country=self.country_de, is_published=True)

        self.dt_sds = DocumentType.objects.get(code="SDS")
        self.dt_qcc = DocumentType.objects.get(code="QCC")

        ga_grp = Group.objects.get(name="Global Admin")
        self.global_admin = User.objects.create_user(
            email="ga@canna.com",
            password="Password123!",
            first_name="Elena",
            last_name="Vermeer",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.global_admin.groups.add(ga_grp)
        self.global_admin.user_permissions.set(ga_grp.permissions.all())

        dm_grp = Group.objects.get(name="DM Role")
        self.dm_ca = User.objects.create_user(
            email="dm_ca@canna.com",
            password="Password123!",
            first_name="Marcus",
            last_name="Lindqvist",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.dm_ca.groups.add(dm_grp)
        self.dm_ca.user_permissions.set(dm_grp.permissions.all())
        self.dm_ca.countries.set([self.country_ca])

        bu_grp = Group.objects.get(name="BU User")
        self.bu_ca = User.objects.create_user(
            email="bu_ca@canna.com",
            password="Password123!",
            first_name="Claire",
            last_name="Bouchard",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.bu_ca.groups.add(bu_grp)
        self.bu_ca.user_permissions.set(bu_grp.permissions.all())
        self.bu_ca.countries.set([self.country_ca])

        supplier_grp = Group.objects.get(name="Supplier")
        self.supplier_ca = User.objects.create_user(
            email="supplier@plantresearch.com",
            password="Password123!",
            first_name="Hendrik",
            last_name="Jansen",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.supplier_ca.groups.add(supplier_grp)
        self.supplier_ca.user_permissions.set(supplier_grp.permissions.all())
        self.supplier_ca.countries.set([self.country_ca])

        cust_grp = Group.objects.get(name="Customer (LP User)")
        self.customer_ca = User.objects.create_user(
            email="cust_ca@northstar.ca",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.customer_ca.groups.add(cust_grp)
        self.customer_ca.user_permissions.set(cust_grp.permissions.all())
        self.customer_ca.countries.set([self.country_ca])

        self.doc_ca = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="CA_Terra_Vega_SDS.pdf",
            file=SimpleUploadedFile("ca_sds.pdf", b"%PDF-1.4 CA", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
            published_at=timezone.now(),
            created_by=self.supplier_ca,
            updated_by=self.dm_ca,
            reviewed_by=self.dm_ca,
        )
        self.doc_de = Document.objects.create(
            product=self.prod_de,
            country=self.country_de,
            doc_type=self.dt_sds,
            title="DE_Terra_Flores_SDS.pdf",
            file=SimpleUploadedFile("de_sds.pdf", b"%PDF-1.4 DE", content_type="application/pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.global_admin,
            updated_by=self.global_admin,
        )
        self.batch_ca = Batch.objects.create(
            product=self.prod_ca,
            doc_type=self.dt_qcc,
            batch_number="CA-24118",
            status=Batch.Status.RELEASED,
            created_by=self.dm_ca,
            updated_by=self.dm_ca,
        )

        self.bu_action_user = User.objects.create_user(
            email="bu_approved@northstar.ca",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
            created_by=self.bu_ca,
            updated_by=self.bu_ca,
            approved_by=self.bu_ca,
            approved_at=timezone.now(),
        )
        self.bu_action_user.countries.set([self.country_ca])

    def test_activity_log_permissions_and_entity_scoping(self):
        # Supplier & Customer get 403
        self.client.force_login(self.supplier_ca)
        self.assertEqual(self.client.get(reverse("activity_log")).status_code, 403)

        self.client.force_login(self.customer_ca)
        self.assertEqual(self.client.get(reverse("activity_log")).status_code, 403)

        # Global Admin sees all users' CA and DE events, Action/Country filters, and Date Range
        self.client.force_login(self.global_admin)
        dash_ga = self.client.get(reverse("dashboard"))
        self.assertContains(dash_ga, "Full Log")
        ga_all = self.client.get(reverse("activity_log"))
        self.assertEqual(ga_all.status_code, 200)
        self.assertContains(ga_all, 'id="id_activity_action"')
        self.assertContains(ga_all, 'id="id_activity_country"')
        self.assertContains(ga_all, 'id="id_activity_date_from"')
        self.assertContains(ga_all, 'id="id_activity_date_to"')
        self.assertContains(ga_all, "Date Range")
        self.assertContains(ga_all, "CA_Terra_Vega_SDS.pdf")
        self.assertContains(ga_all, "DE_Terra_Flores_SDS.pdf")
        self.assertContains(ga_all, "CA-24118")
        self.assertContains(ga_all, "bu_approved@northstar.ca")
        # Action dropdown hides (CODE) suffix and includes only action types with recorded events
        self.assertContains(ga_all, '<option value="DOCUMENT_PUBLISHED" >\n          Document Published\n        </option>', html=True)
        self.assertNotContains(ga_all, "(DOCUMENT_PUBLISHED)")
        self.assertNotContains(ga_all, "Batch Quarantined")
        self.assertNotContains(ga_all, "LP User Rejected")
        ga_action_codes = [code for code, _ in ga_all.context["action_choices"]]
        self.assertIn("DOCUMENT_PUBLISHED", ga_action_codes)
        self.assertIn("BATCH_RELEASED", ga_action_codes)
        self.assertNotIn("BATCH_QUARANTINED", ga_action_codes)
        self.assertNotIn("LP_USER_REJECTED", ga_action_codes)

        ga_de = self.client.get(reverse("activity_log"), {"country": "DE"})
        self.assertContains(ga_de, "DE_Terra_Flores_SDS.pdf")
        self.assertNotContains(ga_de, "CA_Terra_Vega_SDS.pdf")
        self.assertNotContains(ga_de, "CA-24118")
        de_action_codes = [code for code, _ in ga_de.context["action_choices"]]
        self.assertIn("DOCUMENT_UPLOADED", de_action_codes)
        self.assertNotIn("BATCH_RELEASED", de_action_codes)

        # Non-admin users (DM Role and BU User) only see their own events and do not see Action/Country filters
        self.client.force_login(self.dm_ca)
        dm_resp = self.client.get(reverse("activity_log"))
        self.assertEqual(dm_resp.status_code, 200)
        self.assertNotContains(dm_resp, 'id="id_activity_action"')
        self.assertNotContains(dm_resp, 'id="id_activity_country"')
        self.assertContains(dm_resp, "Date Range")
        self.assertContains(dm_resp, "CA_Terra_Vega_SDS.pdf")
        self.assertContains(dm_resp, "CA-24118")
        self.assertNotContains(dm_resp, "bu_approved@northstar.ca")
        self.assertNotContains(dm_resp, "DE_Terra_Flores_SDS.pdf")

        # Direct action query parameter is ignored for non-admin users
        dm_action_bypass = self.client.get(
            reverse("activity_log"),
            {"action": "BATCH_RELEASED"},
        )
        self.assertContains(dm_action_bypass, "CA_Terra_Vega_SDS.pdf")

        # BU User sees only BU User's own events (never DM's docs/batches or Admin's DE docs)
        self.client.force_login(self.bu_ca)
        bu_resp = self.client.get(reverse("activity_log"))
        self.assertEqual(bu_resp.status_code, 200)
        self.assertNotContains(bu_resp, 'id="id_activity_action"')
        self.assertNotContains(bu_resp, 'id="id_activity_country"')
        self.assertContains(bu_resp, "Date Range")
        self.assertContains(bu_resp, "bu_approved@northstar.ca")
        self.assertNotContains(bu_resp, "CA_Terra_Vega_SDS.pdf")
        self.assertNotContains(bu_resp, "CA-24118")
        self.assertNotContains(bu_resp, "DE_Terra_Flores_SDS.pdf")

        # Cannot bypass country restriction via query param
        blocked_country = self.client.get(
            reverse("activity_log"),
            {"country": "DE"},
        )
        self.assertEqual(blocked_country.status_code, 200)
        self.assertNotContains(blocked_country, "DE_Terra_Flores_SDS.pdf")
        self.assertContains(blocked_country, "bu_approved@northstar.ca")

    def test_activity_log_filters_and_pagination(self):
        # Create 22 additional CA documents to span 2 pages (20 per page)
        for i in range(22):
            Document.objects.create(
                product=self.prod_ca,
                country=self.country_ca,
                doc_type=self.dt_sds,
                title=f"Bulk_Upload_Doc_{i:02d}.pdf",
                file=SimpleUploadedFile(f"bulk_{i}.pdf", b"%PDF-1.4", content_type="application/pdf"),
                status=Document.Status.UNPUBLISHED,
                created_by=self.dm_ca,
                updated_by=self.dm_ca,
            )

        # Global Admin filters by Action, Search, Date Range, and paginates
        self.client.force_login(self.global_admin)

        p1 = self.client.get(reverse("activity_log"))
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(len(p1.context["activity_entries"]), 20)
        self.assertGreater(p1.context["total_events"], 20)

        p2 = self.client.get(reverse("activity_log"), {"page": 2})
        self.assertEqual(p2.status_code, 200)
        self.assertGreater(len(p2.context["activity_entries"]), 0)

        # Action filter (Admin only)
        pub_only = self.client.get(reverse("activity_log"), {"action": "DOCUMENT_PUBLISHED"})
        self.assertContains(pub_only, "CA_Terra_Vega_SDS.pdf")
        self.assertNotContains(pub_only, "CA-24118")
        self.assertNotContains(pub_only, "Bulk_Upload_Doc_00.pdf")

        # Action + pagination preserved across pages (22 CA + 1 DE = 23 uploaded docs)
        uploaded_p2 = self.client.get(
            reverse("activity_log"),
            {"action": "DOCUMENT_UPLOADED", "page": 2},
        )
        self.assertEqual(uploaded_p2.status_code, 200)
        self.assertEqual(len(uploaded_p2.context["activity_entries"]), 3)
        self.assertIn("action=DOCUMENT_UPLOADED", uploaded_p2.context["pagination_query"])

        uploaded_ca_p2 = self.client.get(
            reverse("activity_log"),
            {"country": "CA", "action": "DOCUMENT_UPLOADED", "page": 2},
        )
        self.assertEqual(uploaded_ca_p2.status_code, 200)
        self.assertEqual(len(uploaded_ca_p2.context["activity_entries"]), 2)

        # Search query filter
        q_resp = self.client.get(reverse("activity_log"), {"q": "CA-24118"})
        self.assertContains(q_resp, "CA-24118")
        self.assertNotContains(q_resp, "CA_Terra_Vega_SDS.pdf")

        # Date range filter (also works for non-admin users, including inverted bounds)
        self.client.force_login(self.dm_ca)
        today_local = timezone.localdate()
        future_day = (today_local + timedelta(days=5)).isoformat()
        empty_date = self.client.get(reverse("activity_log"), {"date_from": future_day})
        self.assertContains(empty_date, "No audit events match your filters")

        today_str = today_local.isoformat()
        yesterday_str = (today_local - timedelta(days=1)).isoformat()
        today_resp = self.client.get(
            reverse("activity_log"),
            {"date_from": today_str, "date_to": yesterday_str},
        )
        self.assertGreater(today_resp.context["total_events"], 20)
        self.assertEqual(today_resp.context["date_from"], yesterday_str)
        self.assertEqual(today_resp.context["date_to"], today_str)

        # Dashboard Recent Activity for bu_ca still shows bu_ca's own event even with >8 dm_ca docs
        self.client.force_login(self.bu_ca)
        bu_dash = self.client.get(reverse("dashboard"))
        self.assertContains(bu_dash, "bu_approved@northstar.ca")
        self.assertNotContains(bu_dash, "Bulk_Upload_Doc_")

    def test_activity_log_shows_rejection_reason_when_provided(self):
        with_reason = User.objects.create_user(
            email="rejected_with_reason@northstar.ca",
            password="Password123!",
            status=User.Status.PENDING_APPROVAL,
            is_active=True,
        )
        with_reason.countries.set([self.country_ca])

        without_reason = User.objects.create_user(
            email="rejected_blank_reason@northstar.ca",
            password="Password123!",
            status=User.Status.PENDING_APPROVAL,
            is_active=True,
        )
        without_reason.countries.set([self.country_ca])

        self.client.force_login(self.global_admin)
        self.client.post(
            reverse("user_reject", args=[with_reason.pk]),
            {"rejection_reason": "Missing LP license\nverification document"},
        )
        self.client.post(
            reverse("user_reject", args=[without_reason.pk]),
            {"rejection_reason": "   "},
        )

        log_resp = self.client.get(reverse("activity_log"), {"action": "LP_USER_REJECTED"})
        self.assertEqual(log_resp.status_code, 200)
        self.assertContains(
            log_resp,
            "Rejected registration for rejected_with_reason@northstar.ca — Reason: Missing LP license verification document",
        )
        self.assertContains(
            log_resp,
            "Rejected registration for rejected_blank_reason@northstar.ca",
        )
        self.assertNotContains(
            log_resp,
            "Rejected registration for rejected_blank_reason@northstar.ca — Reason:",
        )

        # Search filter in /activity/ matches rejection reason details as well
        search_resp = self.client.get(
            reverse("activity_log"),
            {"q": "Missing LP license"},
        )
        self.assertContains(search_resp, "rejected_with_reason@northstar.ca")
        self.assertNotContains(search_resp, "rejected_blank_reason@northstar.ca")

        # Dashboard Recent Activity shares the same rejection detail formatting
        dash_resp = self.client.get(reverse("dashboard"))
        self.assertContains(
            dash_resp,
            "Rejected registration for rejected_with_reason@northstar.ca — Reason: Missing LP license verification document",
        )

    def test_activity_log_tracks_document_edits_for_respective_user(self):
        # Grant BU User change_document so BU User can edit alongside DM and Global Admin
        change_doc_perm = Permission.objects.get(
            content_type__app_label="portal", codename="change_document"
        )
        self.bu_ca.user_permissions.add(change_doc_perm)

        # 1. Global Admin edits an already-published CA document (previously created by supplier/DM)
        self.client.force_login(self.global_admin)
        ga_edit = self.client.post(
            reverse("document_edit", args=[self.doc_ca.slug]),
            {
                "doc_type": "SDS",
                "title": "CA_Terra_Vega_SDS_AdminEdit",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "status": Document.Status.PUBLISHED,
                "file": SimpleUploadedFile(
                    "ca_sds_v2.pdf", b"%PDF-1.4 V2", content_type="application/pdf"
                ),
            },
        )
        self.assertRedirects(ga_edit, reverse("documents"))

        # 2. DM User (CA) edits the same published document (title change while staying Published)
        self.client.force_login(self.dm_ca)
        dm_edit = self.client.post(
            reverse("document_edit", args=[self.doc_ca.slug]),
            {
                "doc_type": "SDS",
                "title": "CA_Terra_Vega_SDS_DMEdit",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "status": Document.Status.PUBLISHED,
            },
        )
        self.assertRedirects(dm_edit, reverse("documents"))

        # DM's own activity log shows DM's DOCUMENT_UPDATED edit (not GA's edit or BU's events)
        dm_log = self.client.get(reverse("activity_log"))
        self.assertEqual(dm_log.status_code, 200)
        self.assertContains(dm_log, "DOCUMENT_UPDATED")
        self.assertContains(dm_log, "CA_Terra_Vega_SDS_DMEdit")
        self.assertContains(dm_log, "Changed: Title")
        self.assertNotContains(dm_log, "CA_Terra_Vega_SDS_AdminEdit")

        # BU User edits the document too -> appears in BU User's own activity log (and not DM's)
        self.client.force_login(self.bu_ca)
        bu_edit = self.client.post(
            reverse("document_edit", args=[self.doc_ca.slug]),
            {
                "doc_type": "SDS",
                "title": "CA_Terra_Vega_SDS_BUEdit",
                "product": str(self.prod_ca.pk),
                "country": "CA",
                "status": Document.Status.PUBLISHED,
            },
        )
        self.assertRedirects(bu_edit, reverse("documents"))

        bu_log = self.client.get(reverse("activity_log"))
        self.assertContains(bu_log, "DOCUMENT_UPDATED")
        self.assertContains(bu_log, "CA_Terra_Vega_SDS_BUEdit")
        self.assertNotContains(bu_log, "CA_Terra_Vega_SDS_DMEdit")
        self.assertNotContains(bu_log, "CA_Terra_Vega_SDS_AdminEdit")

        # Global Admin sees all edits across users and can filter by action & country
        self.client.force_login(self.global_admin)
        ga_updated = self.client.get(
            reverse("activity_log"),
            {"action": "DOCUMENT_UPDATED", "country": "CA"},
        )
        self.assertEqual(ga_updated.status_code, 200)
        self.assertContains(ga_updated, "CA_Terra_Vega_SDS_AdminEdit")
        self.assertContains(ga_updated, "Changed: PDF file, Title")
        self.assertContains(ga_updated, "CA_Terra_Vega_SDS_DMEdit")
        self.assertContains(ga_updated, "CA_Terra_Vega_SDS_BUEdit")


class SupplierBatchesMenuTests(TestCase):
    """Tests for Supplier Batches menu visibility, queue scoping, and QCC release guard."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        call_command("seed_portal")
        self.entity_ca = LegalEntity.objects.get(code="CANNA-CA")
        self.country_ca = Country.objects.get(code="CA")
        self.cat_base = ProductCategory.objects.create(code="BASE", name="Base Nutrients")
        self.cat_base.countries.add(self.country_ca)
        self.prod_ca = Product.objects.create(
            category=self.cat_base,
            name="Terra Vega",
            is_active=True,
        )
        ProductCountry.objects.create(product=self.prod_ca, country=self.country_ca, is_published=True)
        self.dt_qcc = DocumentType.objects.get(code="QCC")

        ga_grp = Group.objects.get(name="Global Admin")
        self.global_admin = User.objects.create_user(
            email="ga@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.global_admin.groups.add(ga_grp)
        self.global_admin.user_permissions.set(ga_grp.permissions.all())

        supplier_grp = Group.objects.get(name="Supplier")
        self.supplier1 = User.objects.create_user(
            email="supplier1@plantresearch.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.supplier1.groups.add(supplier_grp)
        self.supplier1.user_permissions.set(supplier_grp.permissions.all())
        self.supplier1.countries.set([self.country_ca])

        self.supplier2 = User.objects.create_user(
            email="supplier2@distrifill.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.supplier2.groups.add(supplier_grp)
        self.supplier2.user_permissions.set(supplier_grp.permissions.all())
        self.supplier2.countries.set([self.country_ca])

        self.batch_released = Batch.objects.create(
            product=self.prod_ca,
            doc_type=self.dt_qcc,
            batch_number="CA-24118",
            certificate=SimpleUploadedFile("qcc_ca24118.pdf", b"%PDF-1.4 REL", content_type="application/pdf"),
            status=Batch.Status.RELEASED,
        )
        self.batch_quarantine = Batch.objects.create(
            product=self.prod_ca,
            doc_type=self.dt_qcc,
            batch_number="CA-99999",
            certificate=SimpleUploadedFile("qcc_ca99999.pdf", b"%PDF-1.4 QUAR", content_type="application/pdf"),
            status=Batch.Status.QUARANTINE,
        )

        self.queue_s1 = BatchUploadQueue.objects.create(
            filename="QCC_CA-24118_Supplier1.pdf",
            file=SimpleUploadedFile("q1.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=BatchUploadQueue.Status.PROCESSED,
            extracted_batch_number="CA-24118",
            matched_product=self.prod_ca,
            doc_type=self.dt_qcc,
            matched_batch=self.batch_released,
            created_by=self.supplier1,
        )
        self.queue_s2 = BatchUploadQueue.objects.create(
            filename="QCC_CA-24119_Supplier2.pdf",
            file=SimpleUploadedFile("q2.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=BatchUploadQueue.Status.PENDING,
            extracted_batch_number="CA-24119",
            matched_product=self.prod_ca,
            doc_type=self.dt_qcc,
            created_by=self.supplier2,
        )

    def test_supplier_sees_batches_menu_and_only_own_queue_and_released_batches(self):
        Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_qcc,
            title="Supplier 1 Uploaded Doc",
            file=SimpleUploadedFile("s1.pdf", b"%PDF-1.4 S1", content_type="application/pdf"),
            status=Document.Status.UNPUBLISHED,
            created_by=self.supplier1,
            updated_by=self.supplier1,
        )
        self.client.force_login(self.supplier1)

        dash = self.client.get(reverse("dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, reverse("batches"))
        self.assertContains(dash, "QCC_CA-24118_Supplier1.pdf")
        self.assertContains(dash, "QCC_CA-24119_Supplier2.pdf")
        self.assertContains(dash, "Recent Activity")
        self.assertContains(dash, "Supplier 1 Uploaded Doc")
        self.assertNotContains(dash, "Full Log")

        batches_page = self.client.get(reverse("batches"))
        self.assertEqual(batches_page.status_code, 200)
        self.assertContains(batches_page, "Batch Documents")
        self.assertContains(batches_page, "Batch Document Logs")
        self.assertContains(batches_page, '<th scope="col" class="py-3 px-4">Uploaded Date</th>', html=False)
        self.assertNotContains(batches_page, '<th scope="col" class="py-3 px-4">Created</th>', html=False)
        self.assertContains(batches_page, "CA-24118")
        self.assertNotContains(batches_page, "CA-99999")

        logs_page = self.client.get(reverse("batches"), {"tab": "logs"})
        self.assertEqual(logs_page.status_code, 200)
        self.assertContains(logs_page, "Batch Document Logs")
        self.assertContains(logs_page, '<th scope="col" class="py-3 px-4">Uploaded Date</th>', html=False)
        self.assertNotContains(logs_page, '<th scope="col" class="py-3 px-4">Uploaded</th>', html=False)
        self.assertContains(logs_page, "QCC_CA-24118_Supplier1.pdf")
        self.assertContains(logs_page, "QCC_CA-24119_Supplier2.pdf")

        # Supplier can search released batch but not quarantined batch
        rel_search = self.client.get(reverse("batches"), {"batch": "CA-24118"})
        self.assertContains(rel_search, "Terra Vega")
        self.assertEqual(
            self.client.get(reverse("batch_certificate_download", args=[self.batch_released.pk])).status_code,
            200,
        )

        quar_search = self.client.get(reverse("batches"), {"batch": "CA-99999"})
        self.assertContains(quar_search, "No released batch certificate matched")
        self.assertEqual(
            self.client.get(reverse("batch_certificate_download", args=[self.batch_quarantine.pk])).status_code,
            404,
        )

        # Global Admin sees Batch Documents and all queue logs across suppliers
        self.client.force_login(self.global_admin)
        ga_docs = self.client.get(reverse("batches"))
        self.assertEqual(ga_docs.status_code, 200)
        self.assertContains(ga_docs, "CA-24118")
        self.assertNotContains(ga_docs, "CA-99999")

        ga_logs = self.client.get(reverse("batches"), {"tab": "logs"})
        self.assertEqual(ga_logs.status_code, 200)
        self.assertContains(ga_logs, "QCC_CA-24118_Supplier1.pdf")
        self.assertContains(ga_logs, "QCC_CA-24119_Supplier2.pdf")

        health_resp = self.client.get(reverse("healthz"))
        self.assertEqual(health_resp.status_code, 200)
        self.assertJSONEqual(health_resp.content, {"status": "ok"})

    def test_batch_tabs_permission_gating(self):
        from django.contrib.auth.models import Permission

        view_batch_perm = Permission.objects.get(codename="view_batch")
        add_queue_perm = Permission.objects.get(codename="add_batchuploadqueue")
        view_queue_perm = Permission.objects.get(codename="view_batchuploadqueue")

        # 1. Customer (view_batch only): sees search only, neither tab
        customer_grp = Group.objects.get(name="Customer (LP User)")
        customer = User.objects.create_user(
            email="lp_batch@example.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        customer.groups.add(customer_grp)
        customer.user_permissions.set(customer_grp.permissions.all())
        customer.countries.set([self.country_ca])
        self.client.force_login(customer)
        cust_resp = self.client.get(reverse("batches"))
        self.assertEqual(cust_resp.status_code, 200)
        self.assertContains(cust_resp, "Batch QCC Search")
        self.assertNotContains(cust_resp, "Batch Documents")
        self.assertNotContains(cust_resp, "Batch Document Logs")

        # 2. Uploader without view_batchuploadqueue: sees Batch Documents only
        uploader_no_logs = User.objects.create_user(
            email="uploader_nologs@example.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        uploader_no_logs.user_permissions.set([view_batch_perm, add_queue_perm])
        uploader_no_logs.legal_entities.set([self.entity_ca])
        self.client.force_login(uploader_no_logs)
        resp_doc_only = self.client.get(reverse("batches"), {"tab": "logs"})
        self.assertEqual(resp_doc_only.status_code, 200)
        self.assertContains(resp_doc_only, "Batch Documents")
        self.assertNotContains(resp_doc_only, "Batch Document Logs")
        self.assertNotContains(resp_doc_only, "QCC_CA-24118_Supplier1.pdf")

        # 3. Queue viewer without add permissions: sees Batch Document Logs only
        logs_only = User.objects.create_user(
            email="logs_only@example.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        logs_only.user_permissions.set([view_batch_perm, view_queue_perm])
        logs_only.legal_entities.set([self.entity_ca])
        self.client.force_login(logs_only)
        resp_logs_only = self.client.get(reverse("batches"), {"tab": "documents"})
        self.assertEqual(resp_logs_only.status_code, 200)
        self.assertNotContains(resp_logs_only, "Batch Documents")
        self.assertContains(resp_logs_only, "Batch Document Logs")
        self.assertContains(resp_logs_only, "QCC_CA-24118_Supplier1.pdf")

    def test_batch_logs_status_filter(self):
        queue_failed = BatchUploadQueue.objects.create(
            filename="QCC_CA-BAD_Validation.pdf",
            file=SimpleUploadedFile("qbad.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=BatchUploadQueue.Status.FAILED,
            failure_reason="Duplicate file",
            created_by=self.supplier1,
        )
        queue_error = BatchUploadQueue.objects.create(
            filename="QCC_CA-ERR_System.pdf",
            file=SimpleUploadedFile("qerr.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=BatchUploadQueue.Status.ERROR,
            failure_reason="Unexpected storage exception",
            created_by=self.supplier1,
        )

        self.client.force_login(self.global_admin)

        processed_resp = self.client.get(
            reverse("batches"), {"tab": "logs", "status": "processed"}
        )
        self.assertEqual(processed_resp.status_code, 200)
        self.assertContains(processed_resp, "QCC_CA-24118_Supplier1.pdf")
        self.assertNotContains(processed_resp, "QCC_CA-24119_Supplier2.pdf")
        # Timestamp includes AM/PM indicator ("a.m." or "p.m.")
        self.assertRegex(processed_resp.content.decode(), r"\b\d{2}:\d{2}\s+(a\.m\.|p\.m\.)")

        docs_resp = self.client.get(reverse("batches"), {"tab": "documents"})
        self.assertEqual(docs_resp.status_code, 200)
        self.assertRegex(docs_resp.content.decode(), r"\b\d{2}:\d{2}\s+(a\.m\.|p\.m\.)")

        pending_resp = self.client.get(
            reverse("batches"), {"tab": "logs", "status": "pending"}
        )
        self.assertEqual(pending_resp.status_code, 200)
        self.assertNotContains(pending_resp, "QCC_CA-24118_Supplier1.pdf")
        self.assertContains(pending_resp, "QCC_CA-24119_Supplier2.pdf")

        failed_resp = self.client.get(
            reverse("batches"), {"tab": "logs", "status": "failed"}
        )
        self.assertEqual(failed_resp.status_code, 200)
        self.assertContains(failed_resp, queue_failed.filename)
        self.assertNotContains(failed_resp, queue_error.filename)

        error_resp = self.client.get(
            reverse("batches"), {"tab": "logs", "status": "error"}
        )
        self.assertEqual(error_resp.status_code, 200)
        self.assertContains(error_resp, queue_error.filename)
        self.assertContains(error_resp, "Error")
        self.assertNotContains(error_resp, queue_failed.filename)

        invalid_resp = self.client.get(
            reverse("batches"), {"tab": "logs", "status": "unknown"}
        )
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertContains(invalid_resp, "QCC_CA-24118_Supplier1.pdf")
        self.assertContains(invalid_resp, "QCC_CA-24119_Supplier2.pdf")
        self.assertContains(invalid_resp, queue_failed.filename)
        self.assertContains(invalid_resp, queue_error.filename)

        # process_queue_item records ERROR for non-QccValidationError exceptions
        from portal.qcc_processor import process_queue_item

        unexpected_item = BatchUploadQueue.objects.create(
            filename="QCC_Crash.pdf",
            file=SimpleUploadedFile("qcrash.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=BatchUploadQueue.Status.PENDING,
            created_by=self.supplier1,
        )
        with patch("portal.qcc_processor.parse_with_templates", side_effect=RuntimeError("Disk I/O crash")):
            with self.assertRaises(RuntimeError):
                process_queue_item(unexpected_item)
        unexpected_item.refresh_from_db()
        self.assertEqual(unexpected_item.status, BatchUploadQueue.Status.ERROR)
        self.assertIn("Disk I/O crash", unexpected_item.failure_reason)


class MailConfigConnectionTests(TestCase):
    """Tests for SMTP and IMAP connection checks on /mail_config/."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            email="mailadmin@canna.com",
            password="Password123!",
        )
        self.client.force_login(self.admin)
        self.url = reverse("mail_config")

    def test_unconfigured_shows_not_configured_badges(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content.decode().count("Not Configured"), 2)

    @patch("portal.views.smtplib.SMTP")
    def test_save_outgoing_success_sets_active_and_connected_badge(self, mock_smtp_cls):
        mock_smtp = MagicMock()
        mock_smtp_cls.return_value = mock_smtp

        resp = self.client.post(
            self.url,
            {
                "action": "save_outgoing",
                "smtp_server": "smtp.example.com",
                "smtp_port": "587",
                "admin_mailbox_email": "noreply@example.com",
                "admin_mailbox_password": "secret",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        cfg = OutgoingMailConfig.objects.get()
        self.assertTrue(cfg.is_active)
        mock_smtp_cls.assert_called_once_with("smtp.example.com", 587, timeout=10)
        mock_smtp.starttls.assert_called_once()
        mock_smtp.login.assert_called_once_with("noreply@example.com", "secret")
        mock_smtp.quit.assert_called_once()
        self.assertContains(resp, "Connected")
        self.assertContains(resp, "connection verified")
        act_resp = self.client.get(
            reverse("activity_log"), {"action": "EMAIL_CONFIG_UPDATED"}
        )
        self.assertContains(
            act_resp,
            "Updated Outbound SMTP configuration (smtp.example.com:587, noreply@example.com) — Connected",
        )

    @patch("portal.views.smtplib.SMTP_SSL")
    @patch("portal.views.smtplib.SMTP")
    def test_save_outgoing_failure_sets_inactive_and_disconnected_badge(
        self, mock_smtp_cls, mock_smtp_ssl_cls
    ):
        mock_smtp = MagicMock()
        mock_smtp.login.side_effect = OSError("Authentication failed")
        mock_smtp_cls.return_value = mock_smtp

        resp = self.client.post(
            self.url,
            {
                "action": "save_outgoing",
                "smtp_server": "smtp.example.com",
                "smtp_port": "587",
                "admin_mailbox_email": "noreply@example.com",
                "admin_mailbox_password": "wrong",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        cfg = OutgoingMailConfig.objects.get()
        self.assertFalse(cfg.is_active)
        self.assertContains(resp, "Disconnected")
        self.assertContains(resp, "Authentication failed")

        # Re-saving with blank password reuses stored password and uses SMTP_SSL on port 465
        mock_smtp_ssl = MagicMock()
        mock_smtp_ssl_cls.return_value = mock_smtp_ssl
        resp2 = self.client.post(
            self.url,
            {
                "action": "save_outgoing",
                "smtp_server": "smtp.example.com",
                "smtp_port": "465",
                "admin_mailbox_email": "noreply@example.com",
                "admin_mailbox_password": "",
            },
            follow=True,
        )
        self.assertEqual(resp2.status_code, 200)
        cfg.refresh_from_db()
        self.assertTrue(cfg.is_active)
        mock_smtp_ssl_cls.assert_called_once_with("smtp.example.com", 465, timeout=10)
        mock_smtp_ssl.login.assert_called_once_with("noreply@example.com", "wrong")
        mock_smtp_ssl.quit.assert_called_once()

    @patch("portal.views.imaplib.IMAP4_SSL")
    def test_save_incoming_success_and_failure_updates_is_active(self, mock_imap_cls):
        mock_imap = MagicMock()
        mock_imap.login.return_value = ("OK", [b"Logged in"])
        mock_imap_cls.return_value = mock_imap

        resp = self.client.post(
            self.url,
            {
                "action": "save_incoming",
                "imap_url": "imap.example.com:993",
                "doc_fetching_email": "qcc@example.com",
                "doc_fetching_password": "imap-secret",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        cfg = IncomingMailConfig.objects.get()
        self.assertTrue(cfg.is_active)
        mock_imap_cls.assert_called_once_with("imap.example.com", 993, timeout=10)
        mock_imap.login.assert_called_once_with("qcc@example.com", "imap-secret")
        mock_imap.logout.assert_called_once()
        self.assertContains(resp, "Connected")

        # Simulate failed auth on update with blank password (reuses stored password)
        mock_imap.login.side_effect = Exception("LOGIN failed")
        resp2 = self.client.post(
            self.url,
            {
                "action": "save_incoming",
                "imap_url": "imap.example.com:993",
                "doc_fetching_email": "qcc@example.com",
                "doc_fetching_password": "",
            },
            follow=True,
        )
        self.assertEqual(resp2.status_code, 200)
        cfg.refresh_from_db()
        self.assertFalse(cfg.is_active)
        self.assertEqual(mock_imap.login.call_args.args, ("qcc@example.com", "imap-secret"))
        self.assertContains(resp2, "Disconnected")
        self.assertContains(resp2, "LOGIN failed")
        act_in_resp = self.client.get(
            reverse("activity_log"), {"action": "EMAIL_CONFIG_UPDATED"}
        )
        self.assertContains(
            act_in_resp,
            "Updated Inbound IMAP configuration (imap.example.com:993, qcc@example.com) — Connected",
        )


class SluggedUrlTests(TestCase):
    """Tests for unique slug generation and slug-based URLs across Product, ProductPackaging, and Document."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            email="slugadmin@canna.com",
            password="Password123!",
        )
        self.entity = LegalEntity.objects.create(code="CA", name="CANNA Canada")
        self.country = Country.objects.create(
            code="CA", name="Canada", legal_entity=self.entity
        )
        self.category = ProductCategory.objects.create(code="NUT", name="Nutrients")
        self.category.countries.add(self.country)
        self.doc_type = DocumentType.objects.create(
            code="SDS", name="Safety Data Sheet", has_product=True, has_country=True
        )
        self.client.force_login(self.admin)

    def test_unique_and_reserved_slugs_and_packaging_back_link(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(MEDIA_ROOT=tmpdir):
                reserved_prod = Product.objects.create(
                    category=self.category, name="create"
                )
                self.assertEqual(reserved_prod.slug, "create-item")

                p1 = Product.objects.create(
                    category=self.category, name="Terra Vega"
                )
                p2 = Product.objects.create(
                    category=self.category, name="Terra Vega"
                )
                ProductCountry.objects.create(product=p1, country=self.country, is_published=True)
                self.assertEqual(p1.slug, "terra-vega")
                self.assertEqual(p2.slug, "terra-vega-2")

                pkg1 = ProductPackaging.objects.create(code="PKG-1L", name="1 L Bottle")
                pkg2 = ProductPackaging.objects.create(code="PKG-1L-ALT", name="1 L Bottle")
                pkg1.countries.add(self.country)
                p1.packaging.add(pkg1)
                self.assertEqual(pkg1.slug, "1-l-bottle")
                self.assertEqual(pkg2.slug, "1-l-bottle-2")

                doc = Document.objects.create(
                    product=p1,
                    package=pkg1,
                    country=self.country,
                    doc_type=self.doc_type,
                    title="Terra Vega SDS",
                    file="documents/missing.pdf",
                    status=Document.Status.PUBLISHED,
                )
                self.assertEqual(doc.slug, "terra-vega-sds-ca-sds")

                reserved_cat = ProductCategory.objects.create(
                    code="CREATE-CAT", name="create"
                )
                self.assertEqual(reserved_cat.slug, "create-item")
                dup_cat = ProductCategory.objects.create(
                    code="NUT-ALT", name="Nutrients"
                )
                self.assertEqual(self.category.slug, "nutrients")
                self.assertEqual(dup_cat.slug, "nutrients-2")

                pkg_url = reverse("product_packaging_detail", args=[pkg1.slug])
                resp = self.client.get(f"{pkg_url}?product={p1.slug}")
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, reverse("product_detail", args=[p1.slug]))
                self.assertContains(resp, "<span>Back</span>")
                self.assertNotContains(resp, f"Back to {p1.name}")
                self.assertContains(resp, reverse("document_preview", args=[doc.slug]))

                pkg_direct = self.client.get(pkg_url)
                self.assertEqual(pkg_direct.status_code, 200)
                self.assertContains(pkg_direct, reverse("product_packaging"))
                self.assertContains(pkg_direct, "<span>Back</span>")
                self.assertNotContains(pkg_direct, "Back to Products")
                self.assertNotContains(pkg_direct, "Packaging Variant")

                cat_url = reverse("product_category_detail", args=[self.category.slug])
                cat_from_prod = self.client.get(f"{cat_url}?product={p1.slug}")
                self.assertEqual(cat_from_prod.status_code, 200)
                self.assertContains(cat_from_prod, self.category.name)
                self.assertContains(cat_from_prod, self.category.code)
                self.assertContains(cat_from_prod, p1.name)
                self.assertContains(cat_from_prod, "<span>Back</span>")
                self.assertNotContains(cat_from_prod, f"Back to {p1.name}")
                self.assertContains(cat_from_prod, reverse("product_categories"))

                cat_direct = self.client.get(cat_url)
                self.assertEqual(cat_direct.status_code, 200)
                self.assertContains(cat_direct, reverse("product_categories"))
                self.assertContains(cat_direct, "<span>Back</span>")

                prod_detail = self.client.get(reverse("product_detail", args=[p1.slug]))
                self.assertEqual(prod_detail.status_code, 200)
                self.assertContains(
                    prod_detail,
                    f"{cat_url}?product={p1.slug}",
                )
                self.assertContains(prod_detail, "Assigned Packaging")
                self.assertNotContains(prod_detail, "Assigned Packaging Variants")
                self.assertNotContains(prod_detail, "+ Upload PDF")
                self.assertNotContains(
                    prod_detail,
                    "Includes mapped SDS, TDS/PDS, Registration Certificates",
                )

                for list_url in (
                    reverse("products"),
                    reverse("product_packaging"),
                    reverse("product_categories"),
                    reverse("document_types"),
                ):
                    list_resp = self.client.get(list_url)
                    self.assertNotContains(list_resp, "Packaging (Variants)")
                    self.assertNotContains(list_resp, "Packaging Variant")

                # ZIP fallback when doc_ids is sent alongside product_id and no file exists on disk
                zip_resp = self.client.post(
                    reverse("documents_zip"),
                    {"doc_ids": [str(doc.pk)], "product_id": str(p1.pk)},
                )
                self.assertRedirects(zip_resp, reverse("product_detail", args=[p1.slug]))


class GlobalSearchTests(TestCase):
    """Tests for permission-aware and entity/country-scoped /search/ global search."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.entity_ca = LegalEntity.objects.create(code="CA", name="CANNA Canada")
        self.entity_de = LegalEntity.objects.create(code="DE", name="CANNA Germany")
        self.country_ca = Country.objects.create(
            code="CA", name="Canada", legal_entity=self.entity_ca
        )
        self.country_de = Country.objects.create(
            code="DE", name="Germany", legal_entity=self.entity_de
        )
        self.category = ProductCategory.objects.create(code="NUT", name="Nutrients")
        self.category.countries.add(self.country_ca, self.country_de)

        self.prod_ca = Product.objects.create(
            category=self.category, name="Terra Vega CA"
        )
        ProductCountry.objects.create(product=self.prod_ca, country=self.country_ca, is_published=True)

        self.prod_de = Product.objects.create(
            category=self.category, name="Terra Vega DE"
        )
        ProductCountry.objects.create(product=self.prod_de, country=self.country_de, is_published=True)

        self.dt_sds = DocumentType.objects.create(
            code="SDS", name="Safety Data Sheet", has_product=True, has_country=True
        )
        self.dt_qcc = DocumentType.objects.create(
            code="QCC", name="Quality Control Certificate", has_batch_no=True, has_product=True
        )

        self.doc_ca_pub = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Terra Vega SDS Published",
            file=SimpleUploadedFile("ca_pub.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
        )
        self.doc_ca_pending = Document.objects.create(
            product=self.prod_ca,
            country=self.country_ca,
            doc_type=self.dt_sds,
            title="Terra Vega SDS Pending",
            file=SimpleUploadedFile("ca_pend.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=Document.Status.UNPUBLISHED,
        )
        self.doc_de_pub = Document.objects.create(
            product=self.prod_de,
            country=self.country_de,
            doc_type=self.dt_sds,
            title="Terra Vega DE Published",
            file=SimpleUploadedFile("de_pub.pdf", b"%PDF-1.4", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
        )

        self.batch_rel = Batch.objects.create(
            product=self.prod_ca,
            doc_type=self.dt_qcc,
            batch_number="CA-24118",
            status=Batch.Status.RELEASED,
        )
        self.batch_quar = Batch.objects.create(
            product=self.prod_ca,
            doc_type=self.dt_qcc,
            batch_number="CA-99999",
            status=Batch.Status.QUARANTINE,
        )

        self.admin = User.objects.create_superuser(
            email="terra-admin@canna.com",
            password="Password123!",
        )
        self.user_ca = User.objects.create_user(
            email="terra-buyer@northstar.ca",
            password="Password123!",
            first_name="Terra",
            last_name="Buyer",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.user_ca.countries.set([self.country_ca])

    def test_user_with_no_search_permissions_gets_200_and_empty_access_notice(self):
        self.client.force_login(self.user_ca)
        resp = self.client.get(reverse("global_search"), {"q": "Terra"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp,
            "Your account does not currently have search permissions for any portal modules.",
        )
        self.assertNotContains(resp, "Terra Vega CA")
        self.assertNotContains(resp, "Terra Vega SDS Published")

    def test_product_only_user_searches_only_in_scope_products(self):
        perm_view_prod = Permission.objects.get(
            content_type__app_label="portal", codename="view_product"
        )
        self.user_ca.user_permissions.add(perm_view_prod)
        self.client.force_login(self.user_ca)

        resp = self.client.get(reverse("global_search"), {"q": "Terra"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Products (1)")
        self.assertContains(resp, "Terra Vega CA")
        self.assertNotContains(resp, "Terra Vega DE")
        self.assertNotIn("documents", resp.context["sections"])
        self.assertNotIn("users", resp.context["sections"])
        self.assertNotIn("entities", resp.context["sections"])
        self.assertNotContains(resp, "terra-admin@canna.com")
        self.assertNotContains(resp, "CANNA Canada")
        self.assertContains(resp, 'placeholder="Search products..."')

    def test_customer_with_product_doc_and_batch_respects_publish_and_no_batch_search(self):
        perms = Permission.objects.filter(
            content_type__app_label="portal",
            codename__in=["view_product", "view_document", "view_batch"],
        )
        self.user_ca.user_permissions.set(perms)
        self.client.force_login(self.user_ca)

        resp = self.client.get(reverse("global_search"), {"q": "Terra"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Products (1)")
        self.assertContains(resp, "Documents (1)")
        self.assertContains(resp, "Terra Vega SDS Published")
        self.assertNotContains(resp, "Terra Vega SDS Pending")
        self.assertNotContains(resp, "Terra Vega DE Published")
        self.assertContains(resp, 'placeholder="Search products, documents..."')

        # Global search excludes Batch records even with view_batch
        for batch_q in ("24118", "ca-24118", "CA-99999"):
            batch_resp = self.client.get(reverse("global_search"), {"q": batch_q})
            self.assertEqual(batch_resp.status_code, 200)
            self.assertEqual(batch_resp.context["total_results"], 0)
            self.assertNotIn("batches", batch_resp.context["sections"])

    def test_global_admin_searches_across_all_permitted_modules(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("global_search"), {"q": "Terra"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Products (2)")
        self.assertContains(resp, "Documents (3)")
        self.assertContains(resp, "Users (2)")
        self.assertContains(resp, "terra-buyer@northstar.ca")

        ent_resp = self.client.get(reverse("global_search"), {"q": "Canada"})
        self.assertEqual(ent_resp.status_code, 200)
        self.assertContains(ent_resp, "Entities &amp; Countries")
        self.assertContains(ent_resp, "CANNA Canada")


class ProductCountryScopingAndMigrationTests(TestCase):
    """Tests for country-scoped catalog records and per-country publish controls."""

    def setUp(self):
        call_command("seed_portal")
        self.country_ca = Country.objects.get(code="CA")
        self.country_de = Country.objects.get(code="DE")

        self.cat_base = ProductCategory.objects.create(code="NUT", name="Nutrients")
        self.cat_base.countries.add(self.country_ca, self.country_de)

        self.pkg_1l = ProductPackaging.objects.create(code="1L", name="1 L Bottle")
        self.pkg_1l.countries.add(self.country_ca, self.country_de)

        self.product = Product.objects.create(
            category=self.cat_base,
            name="CANNA Coco A",
            description="Dual-country nutrient",
            is_active=True,
        )
        ProductCountry.objects.create(
            product=self.product, country=self.country_ca, is_published=True
        )
        ProductCountry.objects.create(
            product=self.product, country=self.country_de, is_published=True
        )
        self.product.packaging.add(self.pkg_1l)

        bu_grp = Group.objects.get(name="BU User")
        cust_grp = Group.objects.get(name="Customer (LP User)")

        self.bu_de = User.objects.create_user(
            email="bu.de@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.bu_de.groups.add(bu_grp)
        self.bu_de.user_permissions.set(bu_grp.permissions.all())
        self.bu_de.countries.set([self.country_de])

        self.cust_ca = User.objects.create_user(
            email="buyer.ca@northstar.ca",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.cust_ca.groups.add(cust_grp)
        self.cust_ca.user_permissions.set(cust_grp.permissions.all())
        self.cust_ca.countries.set([self.country_ca])

        self.cust_de = User.objects.create_user(
            email="buyer.de@hemp.de",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.cust_de.groups.add(cust_grp)
        self.cust_de.user_permissions.set(cust_grp.permissions.all())
        self.cust_de.countries.set([self.country_de])

    def test_per_country_unpublish_hides_from_country_customer_but_keeps_scoped_bu_access(self):
        # Both CA and DE customers see the product initially
        self.client.force_login(self.cust_de)
        self.assertContains(self.client.get(reverse("products")), "CANNA Coco A")
        self.assertEqual(
            self.client.get(reverse("product_detail", args=[self.product.slug])).status_code, 200
        )

        # BU DE unpublishes ONLY Germany
        self.client.force_login(self.bu_de)
        detail_bu = self.client.get(reverse("product_detail", args=[self.product.slug]))
        self.assertEqual(detail_bu.status_code, 200)
        self.assertContains(detail_bu, "Germany")
        self.assertNotContains(detail_bu, "Canada (CA)")

        # Out-of-scope country toggle for CA is forbidden for bu_de
        self.assertEqual(
            self.client.post(
                reverse("product_country_toggle", args=[self.product.slug, "CA"])
            ).status_code,
            403,
        )

        # Toggle DE -> Unpublished
        resp = self.client.post(
            reverse("product_country_toggle", args=[self.product.slug, "DE"])
        )
        self.assertRedirects(resp, reverse("product_detail", args=[self.product.slug]))

        de_map = ProductCountry.objects.get(product=self.product, country=self.country_de)
        ca_map = ProductCountry.objects.get(product=self.product, country=self.country_ca)
        self.assertFalse(de_map.is_published)
        self.assertTrue(ca_map.is_published)

        # Customer in DE no longer sees the product; Customer in CA still does
        self.client.force_login(self.cust_de)
        self.assertNotContains(self.client.get(reverse("products")), "CANNA Coco A")
        self.assertEqual(
            self.client.get(reverse("product_detail", args=[self.product.slug])).status_code, 404
        )

        self.client.force_login(self.cust_ca)
        self.assertContains(self.client.get(reverse("products")), "CANNA Coco A")
        self.assertEqual(
            self.client.get(reverse("product_detail", args=[self.product.slug])).status_code, 200
        )

        # Scoped BU DE STILL sees the unpublished product in management views and can re-publish it
        self.client.force_login(self.bu_de)
        self.assertContains(self.client.get(reverse("products")), "CANNA Coco A")
        self.assertEqual(
            self.client.get(reverse("product_detail", args=[self.product.slug])).status_code, 200
        )
        self.client.post(reverse("product_country_toggle", args=[self.product.slug, "DE"]))
        de_map.refresh_from_db()
        self.assertTrue(de_map.is_published)

        self.client.force_login(self.cust_de)
        self.assertEqual(
            self.client.get(reverse("product_detail", args=[self.product.slug])).status_code, 200
        )

    def test_migration_0007_backfill_helper_preserves_country_links_and_publish_state(self):
        import importlib

        mig = importlib.import_module("portal.migrations.0007_productcountry_and_more")

        fake_cat = MagicMock()
        fake_cat.legal_entities.values_list.return_value = [self.country_ca.legal_entity_id]

        fake_pkg = MagicMock()
        fake_pkg.legal_entities.values_list.return_value = [self.country_de.legal_entity_id]

        fake_prod = MagicMock()
        fake_prod.pk = self.product.pk
        fake_prod.is_active = False
        fake_prod.legal_entities.values_list.return_value = [self.country_ca.legal_entity_id]

        fake_pc_mgr = MagicMock()
        fake_country_model = MagicMock()
        fake_country_model.objects.using.return_value.values_list.return_value = [
            (self.country_ca.pk, self.country_ca.legal_entity_id),
            (self.country_de.pk, self.country_de.legal_entity_id),
        ]
        fake_cat_model = MagicMock()
        fake_cat_model.objects.using.return_value.all.return_value = [fake_cat]
        fake_pkg_model = MagicMock()
        fake_pkg_model.objects.using.return_value.all.return_value = [fake_pkg]
        fake_prod_model = MagicMock()
        fake_prod_model.objects.using.return_value.all.return_value = [fake_prod]
        fake_pc_model = MagicMock()
        fake_pc_model.objects.using.return_value = fake_pc_mgr

        model_map = {
            ("portal", "Country"): fake_country_model,
            ("portal", "ProductCategory"): fake_cat_model,
            ("portal", "ProductPackaging"): fake_pkg_model,
            ("portal", "Product"): fake_prod_model,
            ("portal", "ProductCountry"): fake_pc_model,
        }
        fake_apps = MagicMock()
        fake_apps.get_model.side_effect = lambda app, name: model_map[(app, name)]
        fake_schema_editor = MagicMock()
        fake_schema_editor.connection.alias = "default"

        mig._backfill_catalog_countries(fake_apps, fake_schema_editor)

        fake_cat.countries.add.assert_called_once_with(self.country_ca.pk)
        fake_pkg.countries.add.assert_called_once_with(self.country_de.pk)
        fake_pc_mgr.get_or_create.assert_called_once_with(
            product_id=self.product.pk,
            country_id=self.country_ca.pk,
            defaults={"is_published": False},
        )

    def test_country_workspace_switcher_filters_catalog_and_documents_and_enforces_country_access(self):
        country_nl = Country.objects.get(code="NL")
        country_gb = Country.objects.get(code="GB")

        cat_nl = ProductCategory.objects.create(code="HYDRO", name="Hydroponics")
        cat_nl.countries.add(country_nl)
        cat_gb = ProductCategory.objects.create(code="BIO", name="Bio Line")
        cat_gb.countries.add(country_gb)

        pkg_nl = ProductPackaging.objects.create(code="10L-NL", name="10 L Dutch Jug")
        pkg_nl.countries.add(country_nl)
        pkg_gb = ProductPackaging.objects.create(code="25L-GB", name="25 L UK Barrel")
        pkg_gb.countries.add(country_gb)

        prod_nl = Product.objects.create(category=cat_nl, name="CANNA Aqua NL", is_active=True)
        ProductCountry.objects.create(product=prod_nl, country=country_nl, is_published=True)
        prod_nl.packaging.add(pkg_nl)

        prod_gb = Product.objects.create(category=cat_gb, name="CANNA Bio GB", is_active=True)
        ProductCountry.objects.create(product=prod_gb, country=country_gb, is_published=True)
        prod_gb.packaging.add(pkg_gb)

        dt_sds = DocumentType.objects.get(code="SDS")
        doc_nl = Document.objects.create(
            product=prod_nl,
            country=country_nl,
            doc_type=dt_sds,
            title="Aqua NL SDS",
            file=SimpleUploadedFile("aqua_nl.pdf", b"%PDF-1.4 NL", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
        )
        doc_gb = Document.objects.create(
            product=prod_gb,
            country=country_gb,
            doc_type=dt_sds,
            title="Bio GB SDS",
            file=SimpleUploadedFile("bio_gb.pdf", b"%PDF-1.4 GB", content_type="application/pdf"),
            status=Document.Status.PUBLISHED,
        )

        # Global Admin sees Country Workspace switcher across all modules
        ga = User.objects.create_superuser(email="ga-ws@canna.com", password="Password123!")
        self.client.force_login(ga)

        all_prods = self.client.get(reverse("products"))
        self.assertContains(all_prods, "Country Workspace")
        self.assertContains(all_prods, "All countries")
        self.assertNotContains(all_prods, "Entity Workspace")
        self.assertNotContains(all_prods, "All legal entities")
        self.assertContains(all_prods, "CANNA Aqua NL")
        self.assertContains(all_prods, "CANNA Bio GB")

        nl_prods = self.client.get(reverse("products"), {"country": "NL"})
        self.assertContains(nl_prods, "CANNA Aqua NL")
        self.assertNotContains(nl_prods, "CANNA Bio GB")

        nl_cats = self.client.get(reverse("product_categories"), {"country": "NL"})
        self.assertContains(nl_cats, "Hydroponics")
        self.assertNotContains(nl_cats, "Bio Line")

        nl_pkgs = self.client.get(reverse("product_packaging"), {"country": "NL"})
        self.assertContains(nl_pkgs, "10 L Dutch Jug")
        self.assertNotContains(nl_pkgs, "25 L UK Barrel")

        nl_docs = self.client.get(reverse("documents"), {"country": "NL"})
        self.assertContains(nl_docs, "Aqua NL SDS")
        self.assertNotContains(nl_docs, "Bio GB SDS")

        # Switching back to "all" restores all records
        all_docs = self.client.get(reverse("documents"), {"country": "all"})
        self.assertContains(all_docs, "Aqua NL SDS")
        self.assertContains(all_docs, "Bio GB SDS")

        # Same-LegalEntity (CANNA-INTL) user assigned ONLY NL cannot access GB records
        dm_grp = Group.objects.get(name="DM Role")
        dm_nl = User.objects.create_user(
            email="dm.nl@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        dm_nl.groups.add(dm_grp)
        dm_nl.user_permissions.set(dm_grp.permissions.all())
        dm_nl.countries.set([country_nl])

        self.client.force_login(dm_nl)
        dm_nl_prods = self.client.get(reverse("products"))
        self.assertContains(dm_nl_prods, "CANNA Aqua NL")
        self.assertNotContains(dm_nl_prods, "CANNA Bio GB")
        self.assertNotContains(dm_nl_prods, "Country Workspace")
        self.assertNotContains(self.client.get(reverse("product_categories")), "Bio Line")
        self.assertContains(
            self.client.get(reverse("product_category_detail", args=[cat_nl.slug])),
            "CANNA Aqua NL",
        )
        self.assertEqual(
            self.client.get(reverse("product_category_detail", args=[cat_gb.slug])).status_code,
            404,
        )
        self.assertNotContains(self.client.get(reverse("product_packaging")), "25 L UK Barrel")
        self.assertNotContains(self.client.get(reverse("documents")), "Bio GB SDS")
        # Attempting to force GB via query param falls back safely to own NL scope (no leak)
        forced_gb = self.client.get(reverse("products"), {"country": "GB"})
        self.assertNotContains(forced_gb, "CANNA Bio GB")
        self.assertContains(forced_gb, "CANNA Aqua NL")
        self.assertEqual(
            self.client.get(reverse("product_detail", args=[prod_gb.slug])).status_code, 404
        )
        self.assertEqual(
            self.client.get(reverse("document_preview", args=[doc_gb.slug])).status_code, 404
        )

        # Multi-country user [CA, NL] sees switcher without Go button and never GB
        dm_multi = User.objects.create_user(
            email="dm.multi@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        dm_multi.groups.add(dm_grp)
        dm_multi.user_permissions.set(dm_grp.permissions.all())
        dm_multi.countries.set([self.country_ca, country_nl])

        self.client.force_login(dm_multi)
        multi_all = self.client.get(reverse("products"))
        self.assertContains(multi_all, "Country Workspace")
        self.assertNotContains(multi_all, ">Go<")
        self.assertContains(multi_all, "CANNA Coco A")
        self.assertContains(multi_all, "CANNA Aqua NL")
        self.assertNotContains(multi_all, "CANNA Bio GB")
        self.assertNotContains(multi_all, doc_gb.title)

        multi_ca = self.client.get(reverse("products"), {"country": "CA"})
        self.assertContains(multi_ca, "CANNA Coco A")
        self.assertNotContains(multi_ca, "CANNA Aqua NL")
        self.assertEqual(
            self.client.get(reverse("document_download", args=[doc_nl.slug])).status_code, 200
        )

        # Admin reassigning BU/DM countries dynamically updates products/categories/packaging
        # even when refreshing a URL carrying the previously selected ?country=CA param.
        bu_grp = Group.objects.get(name="BU User")
        bu_user = User.objects.create_user(
            email="bu.reassigned@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        bu_user.groups.add(bu_grp)
        bu_user.user_permissions.set(bu_grp.permissions.all())
        bu_user.countries.set([self.country_ca, country_nl])

        # BU user is currently viewing ?country=CA before admin removes CA
        self.client.force_login(bu_user)
        before_prods = self.client.get(reverse("products"), {"country": "CA"})
        self.assertContains(before_prods, "CANNA Coco A")
        self.assertNotContains(before_prods, "CANNA Aqua NL")
        self.assertNotContains(before_prods, ">Go<")

        # Separate admin action reassigns BU user from [CA, NL] to [NL, GB]
        bu_user.countries.set([country_nl, country_gb])

        # Refreshing the same ?country=CA URL immediately falls back to [NL, GB] across all catalog tabs
        refreshed_prods = self.client.get(reverse("products"), {"country": "CA"})
        self.assertEqual(refreshed_prods.context["selected_country_code"], "all")
        self.assertContains(refreshed_prods, "CANNA Aqua NL")
        self.assertContains(refreshed_prods, "CANNA Bio GB")
        self.assertNotContains(refreshed_prods, "CANNA Coco A")

        refreshed_cats = self.client.get(reverse("product_categories"), {"country": "CA"})
        self.assertContains(refreshed_cats, "Hydroponics")
        self.assertContains(refreshed_cats, "Bio Line")

        refreshed_pkgs = self.client.get(reverse("product_packaging"), {"country": "CA"})
        self.assertContains(refreshed_pkgs, "10 L Dutch Jug")
        self.assertContains(refreshed_pkgs, "25 L UK Barrel")

    def test_add_and_edit_product_per_country_publish_controls_and_toggle_independence(self):
        admin_grp = Group.objects.get(name="Global Admin")
        global_admin = User.objects.create_user(
            email="admin.catalog@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        global_admin.groups.add(admin_grp)
        global_admin.user_permissions.set(admin_grp.permissions.all())

        # GET /products/create/ shows per-country toggles defaulted to unpublished and omits is_active
        self.client.force_login(global_admin)
        create_get = self.client.get(reverse("product_create"))
        self.assertEqual(create_get.status_code, 200)
        self.assertContains(create_get, 'name="published_countries"')
        self.assertContains(create_get, "Countries &amp; Publish Status")
        self.assertNotContains(create_get, 'name="is_active"')
        self.assertTrue(
            all(not r["is_published"] for r in create_get.context["country_rows"])
        )

        # Create product leaving all countries Unpublished by default
        self.client.post(
            reverse("product_create"),
            {
                "name": "CANNA Coco HC A",
                "category": str(self.cat_base.pk),
                "countries": [str(self.country_ca.pk), str(self.country_de.pk)],
                "packaging": [str(self.pkg_1l.pk)],
                "description": "Created unpublished by default",
            },
            follow=True,
        )
        staged = Product.objects.get(name="CANNA Coco HC A")
        self.assertFalse(staged.is_active)
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_ca).is_published
        )
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_de).is_published
        )

        # Clicking Publish Product toggles main Product.is_active=True while keeping
        # Country Visibility statuses Unpublished (untouched)
        self.client.post(reverse("product_toggle_active", args=[staged.pk]), follow=True)
        staged.refresh_from_db()
        self.assertTrue(staged.is_active)
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_ca).is_published
        )
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_de).is_published
        )
        detail_resp = self.client.get(reverse("product_detail", args=[staged.slug]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "Unpublish Product")
        self.assertNotContains(detail_resp, reverse("product_country_toggle", args=[staged.slug, "CA"]))

        # Neither CA nor DE customers see it while their Country Visibility is Unpublished
        self.client.force_login(self.cust_ca)
        self.assertNotContains(self.client.get(reverse("products")), "CANNA Coco HC A")
        self.client.force_login(self.cust_de)
        self.assertNotContains(self.client.get(reverse("products")), "CANNA Coco HC A")

        # Edit to publish CA only; Unpublish Product pauses main switch without wiping CA
        self.client.force_login(global_admin)
        self.client.post(
            reverse("product_edit", args=[staged.slug]),
            {
                "name": "CANNA Coco HC A",
                "category": str(self.cat_base.pk),
                "countries": [str(self.country_ca.pk), str(self.country_de.pk)],
                "published_countries": [str(self.country_ca.pk)],
                "packaging": [str(self.pkg_1l.pk)],
            },
            follow=True,
        )
        staged.refresh_from_db()
        self.assertTrue(staged.is_active)
        self.assertTrue(
            ProductCountry.objects.get(product=staged, country=self.country_ca).is_published
        )
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_de).is_published
        )

        # Unpublish Product turns main status AND all Country Visibility rows to Unpublished
        self.client.post(reverse("product_toggle_active", args=[staged.pk]), follow=True)
        staged.refresh_from_db()
        self.assertFalse(staged.is_active)
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_ca).is_published
        )
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_de).is_published
        )
        self.client.force_login(self.cust_ca)
        blocked_resp = self.client.get(reverse("product_detail", args=[staged.slug]))
        self.assertEqual(blocked_resp.status_code, 404)
        self.assertContains(blocked_resp, "Product Not Found", status_code=404)
        self.assertContains(blocked_resp, "Back to Products", status_code=404)
        self.assertIn("no-store", blocked_resp.get("Cache-Control", ""))

        avail_after_unpub = self.client.get(reverse("products_availability"))
        self.assertEqual(avail_after_unpub.status_code, 200)
        self.assertNotIn(staged.slug, avail_after_unpub.json()["visible_slugs"])

        # Re-publishing main switch turns Product.is_active=True, NOT countries (stays Unpublished)
        self.client.force_login(global_admin)
        self.client.post(reverse("product_toggle_active", args=[staged.pk]), follow=True)
        staged.refresh_from_db()
        self.assertTrue(staged.is_active)
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_ca).is_published
        )
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_de).is_published
        )
        self.client.force_login(self.cust_ca)
        self.assertNotContains(self.client.get(reverse("products")), "CANNA Coco HC A")
        self.client.force_login(self.cust_de)
        self.assertNotContains(self.client.get(reverse("products")), "CANNA Coco HC A")

        # Edit to publish CA when Product is Unpublished also ensures Product.is_active=True
        self.client.force_login(global_admin)
        self.client.post(reverse("product_toggle_active", args=[staged.pk]), follow=True)
        staged.refresh_from_db()
        self.assertFalse(staged.is_active)
        self.client.post(
            reverse("product_edit", args=[staged.slug]),
            {
                "name": "CANNA Coco HC A",
                "category": str(self.cat_base.pk),
                "countries": [str(self.country_ca.pk), str(self.country_de.pk)],
                "published_countries": [str(self.country_ca.pk)],
                "packaging": [str(self.pkg_1l.pk)],
            },
            follow=True,
        )
        staged.refresh_from_db()
        self.assertTrue(staged.is_active)
        self.assertTrue(
            ProductCountry.objects.get(product=staged, country=self.country_ca).is_published
        )
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_de).is_published
        )
        self.client.force_login(self.cust_ca)
        self.assertContains(self.client.get(reverse("products")), "CANNA Coco HC A")

        # Edit to unpublish all countries keeps main Product.is_active untouched
        self.client.force_login(global_admin)
        self.client.post(
            reverse("product_edit", args=[staged.slug]),
            {
                "name": "CANNA Coco HC A",
                "category": str(self.cat_base.pk),
                "countries": [str(self.country_ca.pk), str(self.country_de.pk)],
                "packaging": [str(self.pkg_1l.pk)],
            },
            follow=True,
        )
        staged.refresh_from_db()
        self.assertTrue(staged.is_active)
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_ca).is_published
        )
        self.assertFalse(
            ProductCountry.objects.get(product=staged, country=self.country_de).is_published
        )

        # Validation error on Add Product preserves per-country publish toggle state
        invalid_resp = self.client.post(
            reverse("product_create"),
            {
                "name": "",
                "category": str(self.cat_base.pk),
                "countries": [str(self.country_ca.pk), str(self.country_de.pk)],
                "published_countries": [str(self.country_ca.pk)],
            },
        )
        self.assertEqual(invalid_resp.status_code, 200)
        invalid_rows = {r["country_id"]: r for r in invalid_resp.context["country_rows"]}
        self.assertTrue(invalid_rows["CA"]["is_selected"])
        self.assertTrue(invalid_rows["CA"]["is_published"])
        self.assertTrue(invalid_rows["DE"]["is_selected"])
        self.assertFalse(invalid_rows["DE"]["is_published"])

        # Products page visibility filter filters by main Product.is_active
        self.assertContains(
            self.client.get(reverse("products"), {"visibility": "active"}),
            "CANNA Coco HC A",
        )
        self.assertNotContains(
            self.client.get(reverse("products"), {"visibility": "unpublished"}),
            "CANNA Coco HC A",
        )

        # Live availability fingerprint changes when a published product is unpublished or deleted
        self.client.post(reverse("product_country_toggle", args=[staged.slug, "CA"]), follow=True)
        self.client.force_login(self.cust_ca)
        prod_page = self.client.get(reverse("products"))
        self.assertIn("no-store", prod_page.get("Cache-Control", ""))
        self.assertContains(prod_page, "data-product-sync")
        avail_pub = self.client.get(reverse("products_availability")).json()
        self.assertIn(staged.slug, avail_pub["visible_slugs"])

        self.client.force_login(global_admin)
        self.client.post(reverse("product_delete", args=[staged.pk]), follow=True)
        self.client.force_login(self.cust_ca)
        avail_del = self.client.get(reverse("products_availability")).json()
        self.assertNotIn(staged.slug, avail_del["visible_slugs"])
        self.assertNotEqual(avail_pub["fingerprint"], avail_del["fingerprint"])
        del_detail = self.client.get(reverse("product_detail", args=[staged.slug]))
        self.assertEqual(del_detail.status_code, 404)
        self.assertContains(del_detail, "Product Not Found", status_code=404)


class DjangoQ2CronTests(TestCase):
    """Tests for Django Q2 cron schedule UI, RBAC permissions, OrmQ purge, and fault-isolated polling."""

    def setUp(self):
        from django_q.models import Schedule

        self.Schedule = Schedule
        self.admin = User.objects.create_user(
            email="cron-admin@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
            is_superuser=True,
        )
        self.viewer = User.objects.create_user(
            email="cron-viewer@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.viewer.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="django_q", codename="view_schedule"
            )
        )
        self.basic_user = User.objects.create_user(
            email="cron-basic@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )

    def test_cron_jobs_permissions_enforced(self):
        sched = self.Schedule.objects.create(
            name="QCC Poller",
            func="portal.tasks.run_fetch_qcc_emails",
            schedule_type=self.Schedule.MINUTES,
            minutes=5,
            repeats=-1,
        )
        self.client.force_login(self.basic_user)
        self.assertEqual(self.client.get(reverse("cron_jobs")).status_code, 403)

        # Viewer with view_schedule can read page with user-friendly labels, cannot edit/toggle/run/delete
        from django_q.models import Task

        Task.objects.create(
            id="task-cron-friendly-001",
            name="QCC Poller",
            func="portal.tasks.run_fetch_qcc_emails",
            group="QCC Poller",
            started=timezone.now(),
            stopped=timezone.now(),
            success=True,
            result="unread=0, queued=0, duplicates=0, email_errors=0, processed=0, failed=0",
        )
        self.client.force_login(self.viewer)
        resp = self.client.get(reverse("cron_jobs"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Queued Jobs")
        self.assertContains(resp, "Checks incoming QCC emails and processes attached batch certificates.")
        self.assertContains(resp, "0 unread emails · 0 queued · 0 processed")
        self.assertNotContains(resp, "portal.tasks.run_fetch_qcc_emails")
        self.assertNotContains(resp, "Broker Queue (OrmQ)")
        self.assertNotContains(resp, "ack_failures")
        self.assertNotContains(resp, "python manage.py qcluster")
        self.assertNotContains(resp, "New Schedule")
        self.assertNotContains(resp, "Run Now")
        self.assertNotContains(resp, "Deactivate")
        self.assertEqual(
            self.client.post(
                reverse("cron_schedule_edit", args=[sched.pk]),
                {"name": "Blocked", "schedule_type": "I", "minutes": 5},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("cron_schedule_toggle", args=[sched.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("cron_schedule_run_now", args=[sched.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("cron_schedule_delete", args=[sched.pk])).status_code,
            403,
        )

    def test_edit_daily_weekly_next_run_toggle_run_and_delete_schedule(self):
        sched = self.Schedule.objects.create(
            name="QCC Poller",
            func="portal.tasks.run_fetch_qcc_emails",
            schedule_type=self.Schedule.MINUTES,
            minutes=5,
            repeats=-1,
        )
        self.client.force_login(self.admin)

        # Admin view renders inline status toggle switch and icon actions
        self.client.force_login(self.admin)
        admin_resp = self.client.get(reverse("cron_jobs"))
        self.assertEqual(admin_resp.status_code, 200)
        self.assertContains(admin_resp, 'role="switch"')
        self.assertContains(admin_resp, 'title="Run Now"')
        self.assertContains(admin_resp, 'title="Edit schedule"')
        self.assertContains(admin_resp, 'title="Delete schedule"')

        # Invalid cron expression shows validation error inside edit modal
        bad_resp = self.client.post(
            reverse("cron_schedule_edit", args=[sched.pk]),
            {
                "name": "QCC Poller",
                "schedule_type": "C",
                "cron": "not-a-cron",
                "is_active": "on",
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, "schedule-dialog")
        sched.refresh_from_db()
        self.assertEqual(sched.schedule_type, self.Schedule.MINUTES)

        # Update to Daily with specific run_time (HH:MM UTC)
        daily_resp = self.client.post(
            reverse("cron_schedule_edit", args=[sched.pk]),
            {
                "name": "QCC Daily",
                "schedule_type": "D",
                "run_time": "14:30",
                "is_active": "on",
            },
        )
        self.assertRedirects(daily_resp, reverse("cron_jobs"))
        sched.refresh_from_db()
        self.assertEqual(sched.func, "portal.tasks.run_fetch_qcc_emails")
        self.assertEqual(sched.schedule_type, self.Schedule.DAILY)
        local_daily = timezone.localtime(sched.next_run)
        self.assertEqual((local_daily.hour, local_daily.minute), (14, 30))
        self.assertGreater(sched.next_run, timezone.now())

        # Update to Weekly with Wednesday (2) and time 09:15 UTC
        weekly_resp = self.client.post(
            reverse("cron_schedule_edit", args=[sched.pk]),
            {
                "name": "QCC Weekly",
                "schedule_type": "W",
                "weekly_day": "2",
                "run_time": "09:15",
                "is_active": "on",
            },
        )
        self.assertRedirects(weekly_resp, reverse("cron_jobs"))
        sched.refresh_from_db()
        self.assertEqual(sched.schedule_type, self.Schedule.WEEKLY)
        local_weekly = timezone.localtime(sched.next_run)
        self.assertEqual(local_weekly.weekday(), 2)
        self.assertEqual((local_weekly.hour, local_weekly.minute), (9, 15))
        self.assertGreater(sched.next_run, timezone.now())

        # Update interval + explicit future next_run
        custom_next = (timezone.now() + timedelta(hours=3)).replace(
            second=0, microsecond=0
        )
        edit_resp = self.client.post(
            reverse("cron_schedule_edit", args=[sched.pk]),
            {
                "name": "QCC Interval",
                "schedule_type": "I",
                "minutes": 15,
                "next_run": timezone.localtime(custom_next).strftime("%Y-%m-%dT%H:%M"),
                "kwargs_text": "{'days': 14}",
                "is_active": "on",
            },
        )
        self.assertRedirects(edit_resp, reverse("cron_jobs"))
        sched.refresh_from_db()
        self.assertEqual(sched.schedule_type, self.Schedule.MINUTES)
        self.assertEqual(sched.minutes, 15)
        self.assertEqual(sched.next_run, custom_next)
        self.assertEqual(sched.kwargs, "{'days': 14}")
        self.assertEqual(sched.func, "portal.tasks.run_fetch_qcc_emails")

        # Toggle deactivate / activate
        self.assertRedirects(
            self.client.post(reverse("cron_schedule_toggle", args=[sched.pk])),
            reverse("cron_jobs"),
        )
        sched.refresh_from_db()
        self.assertEqual(sched.repeats, 0)

        self.assertRedirects(
            self.client.post(reverse("cron_schedule_toggle", args=[sched.pk])),
            reverse("cron_jobs"),
        )
        sched.refresh_from_db()
        self.assertEqual(sched.repeats, -1)

        # Run Now queues async_task and stores task id
        with patch("portal.views.async_task", return_value="abc12345deadbeef") as mock_async:
            run_resp = self.client.post(
                reverse("cron_schedule_run_now", args=[sched.pk])
            )
            self.assertRedirects(run_resp, reverse("cron_jobs"))
            mock_async.assert_called_once_with(
                "portal.tasks.run_fetch_qcc_emails",
                group="QCC Interval",
                days=14,
            )
        sched.refresh_from_db()
        self.assertEqual(sched.task, "abc12345deadbeef")

        preserve_resp = self.client.post(
            reverse("cron_schedule_edit", args=[sched.pk]),
            {
                "name": "QCC Interval Preserved",
                "schedule_type": "I",
                "minutes": 20,
                "is_active": "on",
            },
        )
        self.assertRedirects(preserve_resp, reverse("cron_jobs"))
        sched.refresh_from_db()
        self.assertEqual(sched.minutes, 20)
        self.assertEqual(sched.kwargs, "{'days': 14}")

        # Delete schedule
        del_resp = self.client.post(reverse("cron_schedule_delete", args=[sched.pk]))
        self.assertRedirects(del_resp, reverse("cron_jobs"))
        self.assertFalse(self.Schedule.objects.filter(pk=sched.pk).exists())

        # Cron schedule edit, toggle, run_now, and delete appear in Activity Log
        cron_updated_log = self.client.get(
            reverse("activity_log"), {"action": "CRON_SCHEDULE_UPDATED"}
        )
        self.assertContains(cron_updated_log, "Activated scheduled job &#x27;QCC Interval&#x27;")
        cron_triggered_log = self.client.get(
            reverse("activity_log"), {"action": "CRON_SCHEDULE_TRIGGERED"}
        )
        self.assertContains(cron_triggered_log, "Triggered manual run for scheduled job &#x27;QCC Interval&#x27;")
        cron_deleted_log = self.client.get(
            reverse("activity_log"), {"action": "CRON_SCHEDULE_DELETED"}
        )
        self.assertContains(cron_deleted_log, "Deleted scheduled job &#x27;QCC Interval Preserved&#x27;")

    def test_ormq_stale_lock_purge(self):
        from django_q.models import OrmQ

        stale_row = OrmQ.objects.create(
            key="canna_lp_portal",
            payload="stale-payload",
            lock=timezone.now() - timedelta(hours=2),
        )
        fresh_row = OrmQ.objects.create(
            key="canna_lp_portal",
            payload="fresh-payload",
            lock=timezone.now(),
        )

        self.client.force_login(self.admin)
        resp = self.client.post(reverse("cron_ormq_purge"))
        self.assertRedirects(resp, f"{reverse('cron_jobs')}?tab=queued")
        self.assertFalse(OrmQ.objects.filter(pk=stale_row.pk).exists())
        self.assertTrue(OrmQ.objects.filter(pk=fresh_row.pk).exists())
        queue_log = self.client.get(reverse("activity_log"), {"action": "CRON_QUEUE_CLEARED"})
        self.assertContains(queue_log, "Cleared 1 delayed job(s) from pending queue")

    def test_seed_schedules_is_idempotent(self):
        from portal.tasks import (
            _LOCK_PROCESS_QCC,
            _LOCK_WEEKLY_STATUS_MAILS,
            run_weekly_status_mails,
        )

        call_command("seed_schedules")
        self.assertEqual(self.Schedule.objects.count(), 3)
        weekly = self.Schedule.objects.get(func="portal.tasks.run_weekly_status_mails")
        self.assertEqual(weekly.schedule_type, self.Schedule.WEEKLY)
        self.assertEqual(weekly.repeats, -1)
        self.assertNotEqual(_LOCK_WEEKLY_STATUS_MAILS, _LOCK_PROCESS_QCC)
        self.assertIn("no_new_data", run_weekly_status_mails())
        call_command("seed_schedules")
        self.assertEqual(self.Schedule.objects.count(), 3)

    def test_weekly_status_mails_scoping_tables_and_single_email(self):
        from portal.tasks import run_weekly_status_mails, send_weekly_status_mails

        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        de = Country.objects.get(code="DE")
        sds_type = DocumentType.objects.get(code="SDS")
        cat = ProductCategory.objects.create(code="NUTRIENTS", name="Nutrients")
        cat.countries.add(ca)
        prod = Product.objects.create(
            name="CANNA Terra Vega",
            category=cat,
        )
        ProductCountry.objects.create(product=prod, country=ca, is_published=True)
        pkg = ProductPackaging.objects.create(code="1L-BTL", name="1L Bottle")
        pkg.countries.add(ca)

        uploader = User.objects.create_user(
            email="uploader@canna.com",
            password="Password123!",
            first_name="Liam",
            last_name="Uploader",
            status=User.Status.ACTIVE,
            is_active=True,
        )

        # Last-week QCC items (one processed, one failed with failure_reason) + 1 older (>7d)
        qcc_ok = BatchUploadQueue.objects.create(
            filename="QCC_OK_2410.pdf",
            file=SimpleUploadedFile("QCC_OK_2410.pdf", b"%PDF-1.4\n"),
            status=BatchUploadQueue.Status.PROCESSED,
            extracted_batch_number="B2410",
            matched_product=prod,
        )
        qcc_fail = BatchUploadQueue.objects.create(
            filename="QCC_BAD_2411.pdf",
            file=SimpleUploadedFile("QCC_BAD_2411.pdf", b"%PDF-1.4\n"),
            status=BatchUploadQueue.Status.FAILED,
            extracted_batch_number="B2411",
            failure_reason="Missing matching product",
        )
        qcc_old = BatchUploadQueue.objects.create(
            filename="QCC_OLD_1000.pdf",
            file=SimpleUploadedFile("QCC_OLD_1000.pdf", b"%PDF-1.4\n"),
            status=BatchUploadQueue.Status.PROCESSED,
            extracted_batch_number="B1000",
        )
        old_dt = timezone.now() - timedelta(days=10)
        BatchUploadQueue.objects.filter(pk=qcc_old.pk).update(created_at=old_dt)

        # Last-week Other Document + 1 older (>7d)
        doc_recent = Document.objects.create(
            title="Terra Vega Safety Sheet",
            doc_type=sds_type,
            product=prod,
            package=pkg,
            country=ca,
            file=SimpleUploadedFile("terra_sds.pdf", b"%PDF-1.4\n"),
            status=Document.Status.PUBLISHED,
            published_at=timezone.now(),
            created_by=uploader,
        )
        doc_de = Document.objects.create(
            title="Germany Safety Sheet",
            doc_type=sds_type,
            country=de,
            file=SimpleUploadedFile("de_sds.pdf", b"%PDF-1.4\n"),
            status=Document.Status.PUBLISHED,
            published_at=timezone.now(),
            created_by=uploader,
        )
        doc_old = Document.objects.create(
            title="Legacy Safety Sheet",
            doc_type=sds_type,
            product=prod,
            country=ca,
            file=SimpleUploadedFile("legacy_sds.pdf", b"%PDF-1.4\n"),
            status=Document.Status.UNPUBLISHED,
            created_by=uploader,
        )
        Document.objects.filter(pk=doc_old.pk).update(created_at=old_dt)

        qcc_group = Group.objects.create(name="Weekly QCC Recipients")
        other_group = Group.objects.create(name="Weekly Other Recipients")
        cfg = PortalSettings.get_solo()
        cfg.weekly_qcc_mail_groups.set([qcc_group])
        cfg.weekly_other_doc_mail_groups.set([other_group])

        user_qcc_only = User.objects.create_user(
            email="qcc-only@canna.com",
            password="Password123!",
            first_name="QccOnly",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        user_qcc_only.groups.add(qcc_group)

        user_other_only = User.objects.create_user(
            email="other-only@canna.com",
            password="Password123!",
            first_name="OtherOnly",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        user_other_only.groups.add(other_group)
        user_other_only.countries.add(ca)

        user_both = User.objects.create_user(
            email="both-access@canna.com",
            password="Password123!",
            first_name="BothAccess",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        user_both.groups.add(qcc_group, other_group)
        view_all_perm = Permission.objects.get(
            content_type__app_label="portal", codename="view_all_entities"
        )
        user_both.user_permissions.add(view_all_perm)

        # Inactive user must be skipped
        user_inactive = User.objects.create_user(
            email="inactive-weekly@canna.com",
            password="Password123!",
            status=User.Status.PENDING_APPROVAL,
            is_active=False,
        )
        user_inactive.groups.add(qcc_group, other_group)

        mail.outbox.clear()
        result_str = run_weekly_status_mails()
        self.assertIn("sent=3, failed=0, qcc_items=2, other_docs=2", result_str)
        self.assertEqual(len(mail.outbox), 3)

        by_to = {msg.to[0]: msg for msg in mail.outbox}
        self.assertNotIn("inactive-weekly@canna.com", by_to)

        # QCC-only user receives QCC rows + failure reason, never Other Docs
        qcc_msg = by_to["qcc-only@canna.com"]
        qcc_html = qcc_msg.alternatives[0][0]
        self.assertIn("QCC_OK_2410.pdf", qcc_html)
        self.assertIn("QCC_BAD_2411.pdf", qcc_html)
        self.assertIn("Missing matching product", qcc_html)
        self.assertNotIn("QCC_OLD_1000.pdf", qcc_html)
        self.assertNotIn("Terra Vega Safety Sheet", qcc_html)

        # Other-only user (CA only) receives CA doc, never DE doc, Legacy doc, or QCC rows
        other_msg = by_to["other-only@canna.com"]
        other_html = other_msg.alternatives[0][0]
        self.assertIn("Terra Vega Safety Sheet", other_html)
        self.assertIn("SDS", other_html)
        self.assertIn("CANNA Terra Vega", other_html)
        self.assertIn("Canada (CA)", other_html)
        self.assertIn("Liam Uploader", other_html)
        self.assertIn("Published", other_html)
        self.assertNotIn("Germany Safety Sheet", other_html)
        self.assertNotIn("Legacy Safety Sheet", other_html)
        self.assertNotIn("QCC_OK_2410.pdf", other_html)

        # Global user in BOTH groups receives QCC + CA + DE docs in ONE single email
        both_msg = by_to["both-access@canna.com"]
        both_html = both_msg.alternatives[0][0]
        self.assertIn("QCC_OK_2410.pdf", both_html)
        self.assertIn("Missing matching product", both_html)
        self.assertIn("Terra Vega Safety Sheet", both_html)
        self.assertIn("Germany Safety Sheet", both_html)
        self.assertEqual(len(both_msg.alternatives), 1)
        self.assertEqual(both_msg.alternatives[0][1], "text/html")

        # SMTP error on one recipient does not stop remaining recipients
        def _flaky_send(recipient_email, subject, message, *, html_message=None, fail_silently=True):
            if recipient_email == "other-only@canna.com":
                raise RuntimeError("Simulated SMTP failure")

        with patch("portal.tasks.send_portal_email", side_effect=_flaky_send):
            summary = send_weekly_status_mails(days=7)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(summary["failed"], 1)

        # User in Both groups with QCC data but NO matching country Other Docs gets QCC only (no empty heading)
        fr = Country.objects.get(code="FR")
        user_both_fr = User.objects.create_user(
            email="both-fr@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        user_both_fr.groups.add(qcc_group, other_group)
        user_both_fr.countries.add(fr)

        # FR-only Other Doc user with 0 FR docs and no QCC access receives NO email at all
        user_fr_other_only = User.objects.create_user(
            email="fr-other@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        user_fr_other_only.groups.add(other_group)
        user_fr_other_only.countries.add(fr)

        mail.outbox.clear()
        run_weekly_status_mails()
        by_to_partial = {msg.to[0]: msg for msg in mail.outbox}
        self.assertNotIn("fr-other@canna.com", by_to_partial)
        both_fr_html = by_to_partial["both-fr@canna.com"].alternatives[0][0]
        self.assertIn("QCC_OK_2410.pdf", both_fr_html)
        self.assertNotIn("Other Documents", both_fr_html)

        # If neither QCC nor Other Docs has data in window, skip sending altogether
        BatchUploadQueue.objects.all().delete()
        Document.objects.all().delete()
        mail.outbox.clear()
        empty_res = run_weekly_status_mails()
        self.assertIn("no_new_data", empty_res)
        self.assertEqual(len(mail.outbox), 0)

    def test_fetch_qcc_emails_job_isolates_single_bad_email(self):
        from email.message import EmailMessage
        from portal.tasks import fetch_qcc_emails_job

        IncomingMailConfig.objects.create(
            name="Inbound IMAP",
            url="imap+ssl://qcc%40canna.com:secret@imap.canna.test:993",
            username="qcc@canna.com",
            is_active=True,
        )

        good_msg = EmailMessage()
        good_msg["Subject"] = "Good QCC"
        good_msg["From"] = "lab@canna.test"
        good_msg.set_content("See attached QCC.")
        good_msg.add_attachment(
            b"%PDF-1.4\n%good-test-pdf\n",
            maintype="application",
            subtype="pdf",
            filename="good_qcc.pdf",
        )
        good_bytes = good_msg.as_bytes()

        mock_imap = MagicMock()
        mock_imap.login.return_value = ("OK", [b"Logged in"])
        mock_imap.select.return_value = ("OK", [b"1"])
        mock_imap.uid.side_effect = [
            ("OK", [b"1 2"]),              # SEARCH UNSEEN
            ("NO", []),                    # UID 1 fetch fails -> must not stop UID 2
            ("OK", [(b"2 (BODY[] {100})", good_bytes)]),  # UID 2 fetch succeeds
            ("OK", [b"Stored"]),           # UID 2 STORE \Seen
        ]

        with (
            patch("portal.tasks.imaplib.IMAP4_SSL", return_value=mock_imap),
            patch("portal.tasks.process_pending_queue", return_value=(1, 0)),
        ):
            summary = fetch_qcc_emails_job(dry_run=False, fetch_only=False)

        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["unread"], 2)
        self.assertEqual(summary["email_errors"], 1)
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["processed"], 1)
        self.assertEqual(BatchUploadQueue.objects.count(), 1)
        self.assertEqual(BatchUploadQueue.objects.first().filename, "good_qcc.pdf")


class GeneralSettingsTests(TestCase):
    """Tests for singleton PortalSettings, General Settings UI, dynamic role matching, and delete guards."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            email="gs-admin@canna.com",
            password="Password123!",
        )

    def test_seed_portal_initializes_default_customer_group_and_sidebar_menu(self):
        call_command("seed_portal")
        cfg = PortalSettings.get_solo()
        customer_grp = Group.objects.get(name="Customer (LP User)")
        self.assertEqual(cfg.default_customer_group, customer_grp)

        self.client.force_login(self.superuser)
        resp = self.client.get(reverse("general_settings"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "General Settings")
        self.assertContains(resp, "General Configuration")
        self.assertContains(resp, "Email Configuration")
        self.assertContains(resp, "Cron &amp; Jobs")
        self.assertContains(resp, reverse("general_settings"))
        self.assertContains(resp, reverse("mail_config"))
        self.assertContains(resp, reverse("cron_jobs"))

    def test_save_general_settings_updates_customer_role_behavior_without_hardcoding(self):
        from .forms import CreateUserForm, is_customer_role_group

        call_command("seed_portal")
        custom_customer = Group.objects.create(name="Distributor Partner")
        dm_grp = Group.objects.get(name="DM Role")
        bu_grp = Group.objects.get(name="BU User")

        self.client.force_login(self.superuser)
        settings_get = self.client.get(reverse("general_settings"))
        self.assertEqual(settings_get.status_code, 200)
        self.assertNotContains(settings_get, "Updated ")
        self.assertNotContains(settings_get, "Default configuration")
        self.assertContains(settings_get, '<option value="" disabled hidden')
        # Default LP User Role is mandatory
        missing_role_resp = self.client.post(
            reverse("general_settings"),
            {
                "default_customer_group": "",
                "weekly_qcc_mail_groups": [str(dm_grp.pk)],
            },
        )
        self.assertEqual(missing_role_resp.status_code, 200)
        self.assertContains(missing_role_resp, "Please select a default LP user role.")

        resp = self.client.post(
            reverse("general_settings"),
            {
                "default_customer_group": str(custom_customer.pk),
                "weekly_qcc_mail_groups": [str(dm_grp.pk), str(bu_grp.pk)],
                "weekly_other_doc_mail_groups": [str(dm_grp.pk)],
            },
            follow=True,
        )
        self.assertRedirects(resp, reverse("general_settings"))
        self.assertContains(resp, "General settings updated.")
        self.assertNotContains(resp, "Updated ")

        act_gs_resp = self.client.get(
            reverse("activity_log"), {"action": "GENERAL_SETTINGS_UPDATED"}
        )
        self.assertContains(
            act_gs_resp,
            "Updated General Settings — Default LP User Role: Distributor Partner",
        )

        cfg = PortalSettings.get_solo()
        self.assertEqual(cfg.default_customer_group, custom_customer)
        self.assertEqual(
            set(cfg.weekly_qcc_mail_groups.values_list("pk", flat=True)),
            {dm_grp.pk, bu_grp.pk},
        )
        self.assertEqual(
            set(cfg.weekly_other_doc_mail_groups.values_list("pk", flat=True)),
            {dm_grp.pk},
        )

        # Dynamic customer role check now matches configured custom group rather than old name
        orig_customer = Group.objects.get(name="Customer (LP User)")
        self.assertTrue(is_customer_role_group(custom_customer))
        self.assertFalse(is_customer_role_group(orig_customer))

        form = CreateUserForm(
            data={
                "company_name": "Partner Co",
                "email": "partner@canna.com",
                "role": str(custom_customer.pk),
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("role", form.errors)

        partner_user = User.objects.create_user(
            email="partner@canna.com",
            password="Password123!",
            company_name="Partner Co",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        edit_multi_resp = self.client.post(
            reverse("user_edit", args=[partner_user.pk]),
            {
                "role": str(custom_customer.pk),
                "countries": ["CA", "DE"],
            },
            follow=True,
        )
        self.assertContains(
            edit_multi_resp,
            "Customer (LP User) accounts can only be assigned to a single country.",
        )

        users_custom_resp = self.client.get(f"{reverse('users')}?status=active")
        custom_edit_select_html = (
            users_custom_resp.content.decode()
            .split('id="id_edit_role"')[1]
            .split("</select>")[0]
        )
        self.assertIn(
            f'<option value="{custom_customer.pk}" data-single-country="1"',
            custom_edit_select_html,
        )
        self.assertIn(
            f'<option value="{orig_customer.pk}" data-single-country="0"',
            custom_edit_select_html,
        )

    def test_permissions_and_group_delete_guard_for_general_settings(self):
        from django.contrib import admin
        from django.test import RequestFactory

        call_command("seed_portal")
        viewer = User.objects.create_user(
            email="gs-viewer@canna.com",
            password="Password123!",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse("general_settings")).status_code, 403)

        view_perm = Permission.objects.get(
            content_type__app_label="portal", codename="view_portalsettings"
        )
        viewer.user_permissions.add(view_perm)
        viewer_get = self.client.get(reverse("general_settings"))
        self.assertEqual(viewer_get.status_code, 200)
        self.assertNotContains(viewer_get, "Save General Settings")
        self.assertEqual(self.client.post(reverse("general_settings"), {}).status_code, 403)

        # Referenced group in General Settings cannot be deleted via UI or Django Admin
        self.client.force_login(self.superuser)
        mail_only_role = Group.objects.create(name="Weekly Digest Recipient")
        cfg = PortalSettings.get_solo()
        cfg.weekly_qcc_mail_groups.add(mail_only_role)

        matrix_resp = self.client.get(
            reverse("permissions_matrix"), {"group": mail_only_role.pk}
        )
        self.assertContains(matrix_resp, "assigned in General Settings")
        self.assertContains(matrix_resp, "Weekly QCC Mail Group")

        del_resp = self.client.post(
            reverse("group_delete", args=[mail_only_role.pk]),
            follow=True,
        )
        self.assertTrue(Group.objects.filter(pk=mail_only_role.pk).exists())
        self.assertContains(del_resp, "assigned in General Settings")

        group_admin = admin.site._registry[Group]
        rf = RequestFactory()
        req = rf.post("/admin/auth/group/")
        req.user = self.superuser
        self.assertFalse(group_admin.has_delete_permission(req, mail_only_role))

    def test_invite_user_auto_assigns_default_customer_group_without_dropdown(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        cust_grp = Group.objects.get(name="Customer (LP User)")
        supplier_grp = Group.objects.get(name="Supplier")
        custom_cust = Group.objects.create(name="LP Partner Default")
        custom_cust.permissions.set(cust_grp.permissions.all())

        cfg = PortalSettings.get_solo()
        cfg.default_customer_group = custom_cust
        cfg.save()

        self.client.force_login(self.superuser)

        # Invite modal removes the role selection dropdown altogether
        users_page = self.client.get(reverse("users"))
        self.assertEqual(users_page.status_code, 200)
        self.assertNotContains(users_page, 'id="id_invite_role"')

        # Submitting invite automatically assigns the General Settings default role & permissions
        resp_default = self.client.post(
            reverse("invite_user"),
            {
                "email": "default-invited@canna.com",
                "country": ca.code,
            },
        )
        self.assertRedirects(resp_default, f"{reverse('users')}?status=invited&country={ca.code}")
        invited_default = User.objects.get(email="default-invited@canna.com")
        self.assertEqual(invited_default.groups.get(), custom_cust)
        self.assertEqual(
            set(invited_default.user_permissions.values_list("pk", flat=True)),
            set(custom_cust.permissions.values_list("pk", flat=True)),
        )

        # Submitting a spoofed role field on invite POST is ignored in favor of default group
        resp_ignored = self.client.post(
            reverse("invite_user"),
            {
                "email": "forced-default-invited@canna.com",
                "role": str(supplier_grp.pk),
                "country": ca.code,
            },
        )
        self.assertRedirects(resp_ignored, f"{reverse('users')}?status=invited&country={ca.code}")
        invited_forced = User.objects.get(email="forced-default-invited@canna.com")
        self.assertEqual(invited_forced.groups.get(), custom_cust)
        self.assertEqual(
            set(invited_forced.user_permissions.values_list("pk", flat=True)),
            set(custom_cust.permissions.values_list("pk", flat=True)),
        )

    def test_invite_user_redirects_cleanly_without_blocking_on_smtp(self):
        import threading
        from portal.mail import DEFAULT_EMAIL_TIMEOUT, DatabaseSmtpEmailBackend, send_portal_email

        call_command("seed_portal")
        ca = Country.objects.get(code="CA")

        OutgoingMailConfig.objects.create(
            host="smtp.example.com",
            port=587,
            username="noreply@example.com",
            password="secret",
            is_active=True,
        )
        backend = DatabaseSmtpEmailBackend()
        self.assertEqual(backend.host, "smtp.example.com")
        self.assertTrue(backend.use_tls)
        self.assertEqual(backend.timeout, DEFAULT_EMAIL_TIMEOUT)

        # Invite form enforces single submit lock and closes dialog after redirect
        self.client.force_login(self.superuser)
        users_get = self.client.get(reverse("users"))
        self.assertContains(users_get, 'data-single-submit="Sending Invite..."')

        mail.outbox.clear()
        invite_resp = self.client.post(
            reverse("invite_user"),
            {
                "first_name": "Async",
                "last_name": "Invitee",
                "email": "async-invite@canna.com",
                "country": ca.code,
            },
            follow=True,
        )
        self.assertRedirects(invite_resp, f"{reverse('users')}?status=invited&country={ca.code}")
        self.assertContains(invite_resp, 'const reopenModal = "";')
        self.assertContains(invite_resp, "Invitation sent to async-invite@canna.com.")
        self.assertContains(invite_resp, "async-invite@canna.com")
        self.assertEqual(len(mail.outbox), 1)

        # Live SMTP backend + async_dispatch=True runs off the request thread
        dispatched = threading.Event()
        fake_smtp = DatabaseSmtpEmailBackend(fail_silently=True)

        def _fake_send(messages):
            dispatched.set()
            return len(messages)

        with (
            patch("portal.mail.get_connection", return_value=fake_smtp),
            patch.object(fake_smtp, "send_messages", side_effect=_fake_send),
        ):
            send_portal_email(
                "async-invite@canna.com",
                "Test Subject",
                "Test Body",
                async_dispatch=True,
            )
            self.assertTrue(dispatched.wait(timeout=2.0))


class InternalOnboardingLoginAndProductEnhancementTests(TestCase):
    """Verify Create Internal User email flow, split access, WebP, odd country card, header, and login UI."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.superuser = User.objects.create_superuser(
            email="enhance-admin@canna.com",
            password="Password123!",
        )
        self.entity_ca = LegalEntity.objects.create(code="ENH_CA", name="CANNA Enhance CA")
        self.country_ca = Country.objects.create(
            code="CA", name="Canada", legal_entity=self.entity_ca
        )
        self.country_de = Country.objects.create(
            code="DE", name="Germany", legal_entity=self.entity_ca
        )
        self.cat_base = ProductCategory.objects.create(code="ENH", name="Enhance Nutrients")
        self.cat_base.countries.add(self.country_ca, self.country_de)

    def test_create_internal_user_generates_random_password_and_emails_reset_caution(self):
        import re

        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        dm_grp = Group.objects.get(name="DM Role")
        cust_grp = Group.objects.get(name="Customer (LP User)")

        self.client.force_login(self.superuser)
        users_get = self.client.get(reverse("users"))
        self.assertContains(users_get, "+ Create Internal User")
        self.assertContains(users_get, "Create Internal User")
        self.assertNotContains(users_get, 'id="id_create_password"')
        create_select = users_get.content.decode().split('id="id_create_role"')[1].split("</select>")[0]
        self.assertNotIn(f'value="{cust_grp.pk}"', create_select)
        self.assertIn(f'value="{dm_grp.pk}"', create_select)

        mail.outbox.clear()
        resp1 = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Alex",
                "last_name": "Reg",
                "company_name": "CANNA Regulatory",
                "email": "alex.reg@canna.com",
                "role": str(dm_grp.pk),
                "countries": [ca.code],
            },
        )
        self.assertRedirects(resp1, f"{reverse('users')}?status=active")
        self.assertEqual(len(mail.outbox), 1)
        body1 = mail.outbox[0].body
        self.assertEqual(mail.outbox[0].to, ["alex.reg@canna.com"])
        self.assertIn(f"http://testserver{reverse('login')}", body1)
        self.assertIn("My Profile", body1)
        self.assertIn("change or reset", body1.lower())
        match1 = re.search(r"Temporary Password:\s*(\S+)", body1)
        self.assertIsNotNone(match1)
        pw1 = match1.group(1)
        self.assertGreaterEqual(len(pw1), 12)

        resp2 = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Sam",
                "last_name": "Reg",
                "company_name": "CANNA Regulatory",
                "email": "sam.reg@canna.com",
                "role": str(dm_grp.pk),
                "countries": [ca.code],
            },
        )
        self.assertRedirects(resp2, f"{reverse('users')}?status=active")
        self.assertEqual(len(mail.outbox), 2)
        match2 = re.search(r"Temporary Password:\s*(\S+)", mail.outbox[1].body)
        self.assertIsNotNone(match2)
        self.assertNotEqual(pw1, match2.group(1))

        # Newly created internal user can sign in with emailed random temporary password
        self.client.logout()
        login_resp = self.client.post(
            reverse("login"),
            {"email": "alex.reg@canna.com", "password": pw1},
        )
        self.assertEqual(login_resp.status_code, 302)

    def test_separate_access_for_invite_user_and_create_internal_user(self):
        call_command("seed_portal")
        ca = Country.objects.get(code="CA")
        dm_grp = Group.objects.get(name="DM Role")
        cust_grp = Group.objects.get(name="Customer (LP User)")

        self.client.force_login(self.superuser)
        matrix_resp = self.client.get(reverse("permissions_matrix"))
        self.assertContains(matrix_resp, "Create Internal User")
        self.assertContains(matrix_resp, "Invite User")
        self.assertContains(matrix_resp, "LP User Approvals")

        invite_perm = Permission.objects.get(content_type__app_label="portal", codename="invite_user")
        add_perm = Permission.objects.get(content_type__app_label="portal", codename="add_user")
        view_prod_perm = Permission.objects.get(content_type__app_label="portal", codename="view_product")

        invite_only = User.objects.create_user(
            email="invite-only@canna.com",
            password="Password123!",
            first_name="Invite",
            last_name="Only",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        invite_only.user_permissions.add(invite_perm)
        invite_only.countries.add(ca)

        self.client.force_login(invite_only)
        page_inv = self.client.get(reverse("users"))
        self.assertEqual(page_inv.status_code, 200)
        self.assertContains(page_inv, reverse("users"))
        self.assertContains(page_inv, 'id="invite-dialog"')
        self.assertNotContains(page_inv, 'id="create-dialog"')
        self.assertNotContains(page_inv, "+ Create Internal User")

        mail.outbox.clear()
        inv_post = self.client.post(
            reverse("invite_user"),
            {"email": "scoped-lp@canna.com", "country": ca.code},
            follow=True,
        )
        self.assertEqual(inv_post.status_code, 200)
        invited = User.objects.get(email="scoped-lp@canna.com")
        self.assertEqual(invited.groups.get(), cust_grp)
        self.assertTrue(invited.has_perm("portal.view_product"))
        self.assertEqual(
            self.client.post(
                reverse("create_user"),
                {"company_name": "Denied Co", "email": "denied@canna.com", "role": str(dm_grp.pk)},
            ).status_code,
            403,
        )

        # Create-only actor has access to Create Internal User without Invite User
        dm_grp.permissions.set([view_prod_perm])
        create_only = User.objects.create_user(
            email="create-only@canna.com",
            password="Password123!",
            first_name="Create",
            last_name="Only",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        create_only.user_permissions.add(add_perm, view_prod_perm)
        create_only.countries.add(ca)

        self.client.force_login(create_only)
        page_create = self.client.get(reverse("users"))
        self.assertEqual(page_create.status_code, 200)
        self.assertContains(page_create, 'id="create-dialog"')
        self.assertContains(page_create, "+ Create Internal User")
        self.assertNotContains(page_create, 'id="invite-dialog"')
        self.assertNotContains(page_create, "+ Invite User")

        create_post = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Internal",
                "company_name": "Internal Co",
                "email": "created-by-createonly@canna.com",
                "role": str(dm_grp.pk),
                "countries": [ca.code],
            },
            follow=True,
        )
        self.assertEqual(create_post.status_code, 200)
        self.assertTrue(User.objects.filter(email="created-by-createonly@canna.com").exists())
        self.assertEqual(
            self.client.post(
                reverse("invite_user"),
                {"email": "blocked-invite@canna.com", "country": ca.code},
            ).status_code,
            403,
        )

    def test_product_odd_country_grid_full_width_and_webp_image_upload(self):
        import io
        from PIL import Image

        # Setup has 2 countries (CA, DE -> even): sm:col-span-2 should not appear on add product
        self.client.force_login(self.superuser)
        even_get = self.client.get(reverse("product_create"))
        self.assertEqual(even_get.status_code, 200)
        self.assertContains(even_get, "Product Image (.png, .jpg, .jpeg, .webp)")
        self.assertContains(even_get, 'id="product-image-picker"')
        self.assertContains(even_get, 'id="product-image-btn"')
        self.assertContains(even_get, 'id="product-image-filename"')
        self.assertContains(even_get, ".webp")
        self.assertNotContains(even_get, "sm:col-span-2")

        # Adding a 3rd country (odd total) makes the last country card span full card width
        Country.objects.create(code="NL", name="Netherlands", legal_entity=self.entity_ca)
        odd_get = self.client.get(reverse("product_create"))
        self.assertContains(odd_get, "sm:col-span-2")

        # Valid WebP upload succeeds on Product creation
        webp_buf = io.BytesIO()
        Image.new("RGB", (12, 12), color=(0, 104, 94)).save(webp_buf, format="WEBP")
        webp_file = SimpleUploadedFile(
            "terra_flores.webp",
            webp_buf.getvalue(),
            content_type="image/webp",
        )
        post_webp = self.client.post(
            reverse("product_create"),
            {
                "name": "Terra Flores WebP",
                "category": str(self.cat_base.pk),
                "countries": [self.country_ca.code],
                "published_countries": [self.country_ca.code],
                "image": webp_file,
            },
        )
        self.assertEqual(post_webp.status_code, 302)
        created_prod = Product.objects.get(name="Terra Flores WebP")
        self.assertTrue(created_prod.image.name.endswith(".webp"))

        # Unsupported image extension (e.g. .gif) is rejected cleanly
        gif_buf = io.BytesIO()
        Image.new("RGB", (8, 8), color=(0, 104, 94)).save(gif_buf, format="GIF")
        gif_file = SimpleUploadedFile("bad.gif", gif_buf.getvalue(), content_type="image/gif")
        post_gif = self.client.post(
            reverse("product_create"),
            {
                "name": "Bad Format Product",
                "category": str(self.cat_base.pk),
                "countries": [self.country_ca.code],
                "image": gif_file,
            },
        )
        self.assertEqual(post_gif.status_code, 200)
        self.assertContains(post_gif, "Only PNG, JPG, JPEG, and WebP images are allowed.")

    def test_topbar_shows_only_username_and_login_split_layout_with_remember_me(self):
        call_command("seed_portal")
        cust_grp = Group.objects.get(name="Customer (LP User)")
        cust = User.objects.create_user(
            email="s.sathyan@cit-services.eu",
            password="Password123!",
            first_name="Siddharth",
            last_name="Haria",
            status=User.Status.ACTIVE,
            is_active=True,
        )
        cust.groups.add(cust_grp)
        cust.user_permissions.set(cust_grp.permissions.all())
        cust.countries.add(self.country_ca)

        # Unauthenticated login screen renders Adobe XD 2-column branding & links
        login_get = self.client.get(reverse("login"))
        self.assertEqual(login_get.status_code, 200)
        self.assertContains(login_get, "Regulatory Documentation for Licensed Producers")
        self.assertContains(login_get, "Sign In to CANNA LP Portal")
        self.assertContains(login_get, "Remember me")
        self.assertContains(login_get, "Forgot password?")
        self.assertContains(login_get, "Request LP Access")
        self.assertContains(login_get, "canna-agri-logo.svg")
        self.assertContains(login_get, "login-hero-bg.png")
        self.assertContains(login_get, "&copy; 2026 CANNA AGRI SOLUTIONS")

        # Without Remember me: session expires on browser close
        self.client.post(
            reverse("login"),
            {"email": cust.email, "password": "Password123!"},
        )
        self.assertTrue(self.client.session.get_expire_at_browser_close())

        # Authenticated topbar displays only user's name (not role badge)
        prod_resp = self.client.get(reverse("products"))
        self.assertEqual(prod_resp.status_code, 200)
        header_html = prod_resp.content.decode().split("<header")[1].split("</header>")[0]
        self.assertIn("Siddharth Haria", header_html)
        self.assertNotIn("Customer (LP User)", header_html)

        self.client.logout()
        self.client.post(
            reverse("login"),
            {"email": cust.email, "password": "Password123!", "remember_me": "on"},
        )
        self.assertFalse(self.client.session.get_expire_at_browser_close())

    def test_global_role_group_displays_all_countries_and_skips_country_assignment(self):
        from django.contrib.auth.models import Permission
        from .forms import is_global_role_group

        call_command("seed_portal")
        global_grp = Group.objects.get(name="Global Admin")
        dm_grp = Group.objects.get(name="DM Role")
        custom_global = Group.objects.create(name="Regional Oversight")
        view_all_perm = Permission.objects.get(
            content_type__app_label="portal", codename="view_all_entities"
        )
        custom_global.permissions.add(view_all_perm)

        self.assertTrue(is_global_role_group(global_grp))
        self.assertTrue(is_global_role_group(custom_global))
        self.assertFalse(is_global_role_group(dm_grp))

        self.client.force_login(self.superuser)
        create_resp = self.client.post(
            reverse("create_user"),
            {
                "first_name": "Global",
                "company_name": "CANNA Global",
                "email": "created-global@canna.com",
                "role": str(global_grp.pk),
                "countries": [self.country_ca.code],
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        global_user = User.objects.get(email="created-global@canna.com")
        self.assertEqual(global_user.countries.count(), 0)

        users_get = self.client.get(reverse("users") + "?status=active")
        self.assertEqual(users_get.status_code, 200)
        self.assertContains(users_get, "All countries (Global scope)")
        self.assertContains(users_get, "All legal entities")
        self.assertContains(users_get, 'data-global-role="1"')
        self.assertContains(users_get, 'data-role-name="Global Admin"')

        self.client.post(
            reverse("user_edit", args=[global_user.pk]),
            {
                "first_name": "Global",
                "last_name": "Scoped",
                "role": str(dm_grp.pk),
                "countries": [self.country_ca.code],
                "status_tab": "active",
            },
        )
        global_user.refresh_from_db()
        self.assertEqual(list(global_user.countries.values_list("code", flat=True)), [self.country_ca.code])

        self.client.post(
            reverse("user_edit", args=[global_user.pk]),
            {
                "first_name": "Global",
                "last_name": "Admin",
                "role": str(custom_global.pk),
                "countries": [self.country_ca.code],
                "status_tab": "active",
            },
        )
        global_user.refresh_from_db()
        self.assertEqual(global_user.countries.count(), 0)


class RoleMatrixAndWorkflowEndToEndTests(TestCase):
    """End-to-end backend matrix covering all 6 roles, profile updates, permissions sync, and QCC batch upload."""

    def setUp(self):
        call_command("seed_portal")
        self.ca = Country.objects.get(code="CA")
        self.de = Country.objects.get(code="DE")

        self.superuser = User.objects.create_superuser(
            email="root@canna.com",
            password="Password123!",
            first_name="Root",
            last_name="Admin",
        )
        self.users_by_role = {}
        for role_name in (
            "Global Admin",
            "DM Role",
            "BU User",
            "Supplier",
            "Customer (LP User)",
        ):
            grp = Group.objects.get(name=role_name)
            slug = role_name.lower().replace(" ", "_").replace("(", "").replace(")", "")
            u = User.objects.create_user(
                email=f"{slug}@canna.com",
                password="Password123!",
                first_name=role_name,
                last_name="Tester",
                company_name="CANNA Test Co",
                status=User.Status.ACTIVE,
                is_active=True,
            )
            u.groups.add(grp)
            u.user_permissions.set(grp.permissions.all())
            if role_name != "Global Admin":
                u.countries.add(self.ca)
            self.users_by_role[role_name] = u

    def test_profile_optional_last_name_and_healthz(self):
        health = self.client.get(reverse("healthz"))
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {"status": "ok"})

        cust = self.users_by_role["Customer (LP User)"]
        self.client.force_login(cust)
        get_resp = self.client.get(reverse("profile"))
        self.assertEqual(get_resp.status_code, 200)
        self.assertFalse(get_resp.context["profile_form"].fields["last_name"].required)

        post_resp = self.client.post(
            reverse("profile"),
            {
                "action": "update_profile",
                "first_name": "Mononym",
                "last_name": "",
                "phone": "+1 555 0100",
                "company_name": "Single Name LP",
            },
        )
        self.assertRedirects(post_resp, reverse("profile"))
        cust.refresh_from_db()
        self.assertEqual(cust.first_name, "Mononym")
        self.assertEqual(cust.last_name, "")
        self.assertEqual(cust.get_full_name(), "Mononym")

    def test_all_seeded_roles_endpoint_access_matrix(self):
        def assert_access(user, allowed_gets, denied_gets, denied_posts=()):
            self.client.force_login(user)
            for name in allowed_gets:
                resp = self.client.get(reverse(name))
                self.assertIn(
                    resp.status_code,
                    (200, 302),
                    f"{user.email} expected 200/302 on GET {name}, got {resp.status_code}",
                )
            for name in denied_gets:
                resp = self.client.get(reverse(name))
                self.assertEqual(
                    resp.status_code,
                    403,
                    f"{user.email} expected 403 on GET {name}, got {resp.status_code}",
                )
            for name in denied_posts:
                resp = self.client.post(reverse(name), {})
                self.assertEqual(
                    resp.status_code,
                    403,
                    f"{user.email} expected 403 on POST {name}, got {resp.status_code}",
                )

        assert_access(
            self.users_by_role["Customer (LP User)"],
            allowed_gets=("dashboard", "products", "product_packaging", "documents", "batches", "profile", "global_search"),
            denied_gets=(
                "product_create",
                "product_categories",
                "document_upload",
                "document_types",
                "batches_upload",
                "users",
                "permissions_matrix",
                "entities",
                "activity_log",
                "general_settings",
                "mail_config",
                "cron_jobs",
            ),
            denied_posts=("invite_user", "create_user", "product_packaging_create", "entity_create"),
        )

        assert_access(
            self.users_by_role["Supplier"],
            allowed_gets=("dashboard", "products", "product_categories", "product_packaging", "documents", "document_upload", "document_types", "batches", "profile"),
            denied_gets=(
                "product_create",
                "users",
                "permissions_matrix",
                "entities",
                "activity_log",
                "general_settings",
                "mail_config",
                "cron_jobs",
            ),
            denied_posts=("invite_user", "create_user", "product_category_create", "product_packaging_create", "document_type_create", "entity_create"),
        )

        assert_access(
            self.users_by_role["DM Role"],
            allowed_gets=(
                "dashboard",
                "products",
                "product_create",
                "product_categories",
                "product_packaging",
                "document_types",
                "documents",
                "batches",
                "users",
                "activity_log",
                "entities",
                "profile",
            ),
            denied_gets=("document_upload", "permissions_matrix", "general_settings", "mail_config", "cron_jobs"),
            denied_posts=("invite_user", "create_user", "entity_create"),
        )

        assert_access(
            self.users_by_role["BU User"],
            allowed_gets=(
                "dashboard",
                "products",
                "product_categories",
                "product_packaging",
                "document_types",
                "documents",
                "batches",
                "users",
                "activity_log",
                "entities",
                "profile",
            ),
            denied_gets=(
                "product_create",
                "document_upload",
                "batches_upload",
                "permissions_matrix",
                "general_settings",
                "mail_config",
                "cron_jobs",
            ),
            denied_posts=("create_user", "product_category_create", "document_type_create", "entity_create"),
        )

        assert_access(
            self.users_by_role["Global Admin"],
            allowed_gets=(
                "dashboard",
                "products",
                "product_create",
                "product_categories",
                "product_packaging",
                "document_upload",
                "document_types",
                "documents",
                "batches",
                "users",
                "permissions_matrix",
                "entities",
                "activity_log",
                "general_settings",
                "mail_config",
                "cron_jobs",
                "profile",
            ),
            denied_gets=(),
            denied_posts=("group_create",),
        )

        assert_access(
            self.superuser,
            allowed_gets=(
                "dashboard",
                "users",
                "permissions_matrix",
                "entities",
                "general_settings",
                "mail_config",
                "cron_jobs",
            ),
            denied_gets=(),
        )

    def test_end_to_end_permissions_matrix_sync_and_qcc_batch_upload(self):
        from django.contrib.auth.models import Permission
        from .models import BatchUploadQueue, DocumentType, Product, ProductCategory

        bu_user = self.users_by_role["BU User"]
        bu_grp = Group.objects.get(name="BU User")
        add_doc_perm = Permission.objects.get(content_type__app_label="portal", codename="add_document")
        self.assertFalse(bu_user.has_perm("portal.add_document"))

        self.client.force_login(self.superuser)
        new_perm_ids = [str(p.pk) for p in bu_grp.permissions.all()] + [str(add_doc_perm.pk)]
        save_resp = self.client.post(
            reverse("permissions_matrix_save", args=[bu_grp.pk]),
            {"permissions": new_perm_ids},
        )
        self.assertEqual(save_resp.status_code, 302)
        bu_user = User.objects.get(pk=bu_user.pk)
        self.assertTrue(bu_user.has_perm("portal.add_document"))

        self.client.force_login(bu_user)
        self.assertEqual(self.client.get(reverse("document_upload")).status_code, 200)

        cat = ProductCategory.objects.create(code="BASE", name="Base Nutrients")
        cat.countries.add(self.ca)
        prod = Product.objects.create(name="Terra Vega", category=cat, is_active=True)
        prod.countries.add(self.ca)
        dt_qcc = DocumentType.objects.get(code="QCC")

        supplier = self.users_by_role["Supplier"]
        self.client.force_login(supplier)
        pdf_payload = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"
        with patch("portal.views.process_queue_item") as mock_proc:
            def _fake_process(queue_item):
                batch = Batch.objects.create(
                    product=prod,
                    doc_type=dt_qcc,
                    batch_number="CA-77701",
                    certificate=SimpleUploadedFile("qcc_ca77701.pdf", pdf_payload, content_type="application/pdf"),
                    status=Batch.Status.RELEASED,
                    created_by=queue_item.created_by,
                )
                queue_item.status = BatchUploadQueue.Status.PROCESSED
                queue_item.extracted_batch_number = "CA-77701"
                queue_item.matched_product = prod
                queue_item.doc_type = dt_qcc
                queue_item.matched_batch = batch
                queue_item.save()
                return batch

            mock_proc.side_effect = _fake_process
            up_resp = self.client.post(
                reverse("batches_upload"),
                {"file": SimpleUploadedFile("qcc_upload.pdf", pdf_payload, content_type="application/pdf")},
            )
            self.assertEqual(up_resp.status_code, 302)
            self.assertIn("batch=CA-77701", up_resp["Location"])
            mock_proc.assert_called_once()

        dup_resp = self.client.post(
            reverse("batches_upload"),
            {"file": SimpleUploadedFile("qcc_dup.pdf", pdf_payload, content_type="application/pdf")},
            follow=True,
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertContains(dup_resp, "Duplicate file: identical PDF was already processed")
