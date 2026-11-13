import os
import shutil
from datetime import date
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from portal.models import (
    User,
    LPProfile,
    LegalEntity,
    BusinessUnit,
    Country,
    Language,
    ProductCategory,
    Product,
    Document,
    Batch,
)

TEST_MEDIA_DIR = settings.BASE_DIR / "test_media"


@override_settings(MEDIA_ROOT=TEST_MEDIA_DIR)
class LPPortalMVPComprehensiveTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        if os.path.exists(TEST_MEDIA_DIR):
            shutil.rmtree(TEST_MEDIA_DIR, ignore_errors=True)

    def setUp(self):
        self.client = Client()

        # Languages
        self.lang_en = Language.objects.create(code="en", name="English")
        self.lang_de = Language.objects.create(code="de", name="German")

        # 5.2.1 Multi-Entity setup (1:1 and 1:N)
        self.entity_de = LegalEntity.objects.create(code="CANNA-DE", name="CANNA Deutschland GmbH")
        self.entity_intl = LegalEntity.objects.create(code="CANNA-INTL", name="CANNA International NV")

        # Country DE -> 1:1 with CANNA Deutschland GmbH
        self.country_de = Country.objects.create(code="DE", name="Germany", default_language=self.lang_de, legal_entity=self.entity_de)
        # Country NL & GB -> 1:N with CANNA International NV
        self.country_nl = Country.objects.create(code="NL", name="Netherlands", default_language=self.lang_en, legal_entity=self.entity_intl)
        self.country_gb = Country.objects.create(code="GB", name="United Kingdom", default_language=self.lang_en, legal_entity=self.entity_intl)

        self.bu = BusinessUnit.objects.create(code="BU-GLOBAL", name="CANNA Corporate")

        # Product Categories
        self.cat_nutrients = ProductCategory.objects.create(code="NUTRIENTS", name="Liquid Nutrients", description="Complete nutrients")
        self.cat_boosters = ProductCategory.objects.create(code="BOOSTERS", name="Additives & Boosters", description="Bloom enhancers")

        # Products
        self.product_terra = Product.objects.create(
            product_code="CANNA-TF-1L",
            name="CANNA Terra Flores 1L",
            category=self.cat_nutrients,
            short_description="Flowering nutrient for soil.",
            description="CANNA Terra Flores is a complete liquid nutrient.",
            usage_instructions="Dilute 50ml in 10L water.",
        )
        self.product_terra.countries.add(self.country_de, self.country_nl)

        self.product_boost = Product.objects.create(
            product_code="CANNA-BOOST-1L",
            name="CANNA Boost Accelerator 1L",
            category=self.cat_boosters,
            short_description="Metabolism accelerator.",
            description="Increases quality and bloom speed.",
            usage_instructions="Apply 20-40ml per 10L water.",
        )
        # Only in NL (not available in DE for testing country segregation)
        self.product_boost.countries.add(self.country_nl)

        # Documents
        dummy_sds = SimpleUploadedFile("sds_de.pdf", b"%PDF-1.4 test SDS content", content_type="application/pdf")
        self.doc_sds = Document.objects.create(
            product=self.product_terra,
            doc_type=Document.DocumentType.SDS,
            title="Safety Data Sheet - Terra Flores (DE)",
            country=self.country_de,
            language=self.lang_de,
            file=dummy_sds,
            version="2.1",
            effective_date=date(2025, 1, 1),
        )

        dummy_tds = SimpleUploadedFile("tds_de.pdf", b"%PDF-1.4 test TDS content", content_type="application/pdf")
        self.doc_tds = Document.objects.create(
            product=self.product_terra,
            doc_type=Document.DocumentType.TDS,
            title="Technical Data Sheet - Terra Flores (DE)",
            country=self.country_de,
            language=self.lang_de,
            file=dummy_tds,
            version="3.0",
            effective_date=date(2025, 1, 1),
        )

        # Batch
        dummy_qcc = SimpleUploadedFile("qcc_cert.pdf", b"%PDF-1.4 test QCC cert", content_type="application/pdf")
        self.batch = Batch.objects.create(
            product=self.product_terra,
            batch_number="BN-2026-TF881",
            production_date=date(2026, 1, 1),
            expiry_date=date(2028, 1, 1),
            certificate=dummy_qcc,
            status="released",
        )

        # Users
        # Global Admin
        self.global_admin = User.objects.create_superuser(
            email="global.admin@canna.com",
            password="AdminPassword123!",
            role=User.Role.GLOBAL_ADMIN,
            status=User.AccountStatus.ACTIVE,
        )

        # Entity Admin DE
        self.entity_admin_de = User.objects.create_user(
            email="de.admin@canna.com",
            password="AdminPassword123!",
            role=User.Role.ENTITY_ADMIN,
            status=User.AccountStatus.ACTIVE,
            legal_entity=self.entity_de,
            country=self.country_de,
            is_staff=True,
        )

        # Active LP User DE
        self.lp_user_de = User.objects.create_user(
            email="user.de@farm.de",
            password="UserPassword123!",
            role=User.Role.LP_USER,
            status=User.AccountStatus.ACTIVE,
            legal_entity=self.entity_de,
            country=self.country_de,
        )
        LPProfile.objects.create(user=self.lp_user_de, company_name="German Green GmbH", country=self.country_de)

        # Active LP User NL
        self.lp_user_nl = User.objects.create_user(
            email="user.nl@farm.nl",
            password="UserPassword123!",
            role=User.Role.LP_USER,
            status=User.AccountStatus.ACTIVE,
            legal_entity=self.entity_intl,
            country=self.country_nl,
        )
        LPProfile.objects.create(user=self.lp_user_nl, company_name="Dutch Hydro B.V.", country=self.country_nl)

    def test_multi_entity_relationships(self):
        """Test 1:1 and 1:N legal entity to country associations."""
        # 1:1 Entity
        self.assertEqual(self.country_de.legal_entity.code, "CANNA-DE")
        self.assertEqual(self.entity_de.countries.count(), 1)

        # 1:N Entity
        self.assertEqual(self.entity_intl.countries.count(), 2)
        self.assertIn(self.country_nl, self.entity_intl.countries.all())
        self.assertIn(self.country_gb, self.entity_intl.countries.all())

    def test_country_specific_product_catalog_segregation(self):
        """LP user in Germany only sees products enabled for Germany."""
        self.client.force_login(self.lp_user_de)
        response = self.client.get(reverse("product_catalog"))
        self.assertEqual(response.status_code, 200)

        # Terra Flores is enabled for DE -> visible
        self.assertContains(response, "CANNA Terra Flores 1L")
        # Boost Accelerator is only enabled for NL -> NOT visible to German user
        self.assertNotContains(response, "CANNA Boost Accelerator 1L")

    def test_product_detail_page_aggregates_documents(self):
        """Product Detail Page displays full description, instructions, and aggregated documents."""
        self.client.force_login(self.lp_user_de)
        response = self.client.get(reverse("product_detail", args=[self.product_terra.id]))
        self.assertEqual(response.status_code, 200)

        # Details & Usage
        self.assertContains(response, "Dilute 50ml in 10L water.")
        # Aggregated Docs
        self.assertContains(response, "Safety Data Sheets")
        self.assertContains(response, "Technical Data Sheet - Terra Flores (DE)")

    def test_modernized_document_inline_preview_and_download(self):
        """Test 5.2.7 inline browser preview vs download disposition."""
        self.client.force_login(self.lp_user_de)

        # Preview: inline Content-Disposition
        preview_resp = self.client.get(reverse("preview_document", args=[self.doc_sds.id]))
        self.assertEqual(preview_resp.status_code, 200)
        self.assertIn("inline", preview_resp["Content-Disposition"])

        # Download: attachment Content-Disposition
        download_resp = self.client.get(reverse("download_document", args=[self.doc_sds.id]))
        self.assertEqual(download_resp.status_code, 200)
        self.assertIn("attachment", download_resp["Content-Disposition"])

    def test_unified_global_search_relational_batch_lookup(self):
        """Unified global search: entering a batch code returns batch details, product, and QCC."""
        self.client.force_login(self.lp_user_de)
        response = self.client.get(reverse("global_search") + "?q=BN-2026-TF881")
        self.assertEqual(response.status_code, 200)

        # Relational check
        self.assertContains(response, "BN-2026-TF881")
        self.assertContains(response, "CANNA Terra Flores 1L")
        self.assertContains(response, "Quality Control Certificate")
        self.assertContains(response, "Preview QCC Inline")

    def test_unified_global_search_by_category_and_product(self):
        """Unified global search: searching a category returns category and products."""
        self.client.force_login(self.lp_user_de)
        response = self.client.get(reverse("global_search") + "?q=Nutrients")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Liquid Nutrients")
        self.assertContains(response, "CANNA Terra Flores 1L")

    def test_entity_admin_scoped_approvals(self):
        """Entity Admin in DE only sees pending users for CANNA Deutschland GmbH."""
        # Pending user in DE
        pend_de = User.objects.create_user(
            email="pend.de@test.de",
            password="Password123!",
            role=User.Role.LP_USER,
            status=User.AccountStatus.PENDING_APPROVAL,
            legal_entity=self.entity_de,
            country=self.country_de,
        )
        LPProfile.objects.create(user=pend_de, company_name="DE Farm", country=self.country_de)

        # Pending user in NL
        pend_nl = User.objects.create_user(
            email="pend.nl@test.nl",
            password="Password123!",
            role=User.Role.LP_USER,
            status=User.AccountStatus.PENDING_APPROVAL,
            legal_entity=self.entity_intl,
            country=self.country_nl,
        )
        LPProfile.objects.create(user=pend_nl, company_name="NL Farm", country=self.country_nl)

        # DE Entity Admin logs in
        self.client.force_login(self.entity_admin_de)
        response = self.client.get(reverse("approval_dashboard"))
        self.assertEqual(response.status_code, 200)

        # DE pending user is visible
        self.assertContains(response, "pend.de@test.de")
        # NL pending user is NOT visible to German Entity Admin
        self.assertNotContains(response, "pend.nl@test.nl")

        # Now approve DE user
        approve_resp = self.client.post(reverse("approve_user", args=[pend_de.id]))
        self.assertEqual(approve_resp.status_code, 302)
        pend_de.refresh_from_db()
        self.assertEqual(pend_de.status, User.AccountStatus.ACTIVE)
