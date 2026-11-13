import os
from datetime import date
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.utils import timezone
from portal.models import (
    LegalEntity,
    BusinessUnit,
    Country,
    Language,
    ProductCategory,
    Product,
    Document,
    Batch,
    User,
    LPProfile,
)


class Command(BaseCommand):
    help = "Seeds comprehensive reference data for CANNA Multi-Entity LP Portal."

    def handle(self, *args, **options):
        # 1. Languages
        languages_data = [
            ("en", "English"),
            ("de", "German"),
            ("fr", "French"),
            ("es", "Spanish"),
            ("it", "Italian"),
            ("nl", "Dutch"),
        ]
        lang_objs = {}
        for code, name in languages_data:
            obj, _ = Language.objects.get_or_create(code=code, defaults={"name": name})
            lang_objs[code] = obj
        self.stdout.write(self.style.SUCCESS("✓ Languages seeded."))

        # 2. Legal Entities (Multi-Entity / Multi-Company Support)
        entities_data = [
            ("CANNA-DE", "CANNA Deutschland GmbH"),
            ("CANNA-FR", "CANNA France Sarl"),
            ("CANNA-ES", "CANNA Espana Fertilizantes S.L."),
            ("CANNA-CA", "CANNA Canada Corp."),
            ("CANNA-INTL", "CANNA International NV"),
        ]
        entity_objs = {}
        for code, name in entities_data:
            obj, _ = LegalEntity.objects.get_or_create(code=code, defaults={"name": name})
            entity_objs[code] = obj
        self.stdout.write(self.style.SUCCESS("✓ Legal Entities seeded."))

        # Business Units (backward compatibility)
        bu_obj, _ = BusinessUnit.objects.get_or_create(code="BU-GLOBAL", defaults={"name": "CANNA Corporate & LP Services"})

        # 3. Countries (Linked to Legal Entities: 1:1 and 1:N)
        countries_data = [
            # 1:1 Entities
            ("DE", "Germany", "de", "CANNA-DE"),
            ("FR", "France", "fr", "CANNA-FR"),
            ("ES", "Spain", "es", "CANNA-ES"),
            ("CA", "Canada", "en", "CANNA-CA"),
            # 1:N Entity: CANNA International NV governs NL, GB, IT, US
            ("NL", "Netherlands", "nl", "CANNA-INTL"),
            ("GB", "United Kingdom", "en", "CANNA-INTL"),
            ("IT", "Italy", "it", "CANNA-INTL"),
            ("US", "United States", "en", "CANNA-INTL"),
        ]
        country_objs = {}
        for code, name, default_lang, entity_code in countries_data:
            c_obj, _ = Country.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "default_language": lang_objs[default_lang],
                    "legal_entity": entity_objs[entity_code],
                },
            )
            # Ensure entity is set
            if not c_obj.legal_entity:
                c_obj.legal_entity = entity_objs[entity_code]
                c_obj.save()
            country_objs[code] = c_obj
        self.stdout.write(self.style.SUCCESS("✓ Countries seeded and linked to Legal Entities."))

        # 4. Product Categories
        categories_data = [
            ("NUTRIENTS", "Liquid Nutrients", "Complete primary feeding nutrients for hydro, coco, and soil."),
            ("SUBSTRATES", "Cultivation Substrates", "Professional RHP-certified coco, peat, and clay pebble media."),
            ("BOOSTERS", "Additives & Boosters", "Specialized enhancers for root health, metabolism, and bloom density."),
            ("CARE", "Plant Care & Flush", "Formulations for medium cleaning, flushing, and salt removal."),
        ]
        cat_objs = {}
        for code, name, desc in categories_data:
            cat_obj, _ = ProductCategory.objects.get_or_create(
                code=code,
                defaults={"name": name, "description": desc},
            )
            cat_objs[code] = cat_obj
        self.stdout.write(self.style.SUCCESS("✓ Product Categories seeded."))

        # 5. Products with Full Details, Usage Instructions, and Country mappings
        products_data = [
            (
                "CANNA-TF-1L",
                "CANNA Terra Flores 1L",
                "NUTRIENTS",
                "Complete liquid nutrient specifically developed for the flowering phase of plants in peat/soil substrates.",
                "CANNA Terra Flores is an easy-to-use, professional complete nutrient formulated for fast-growing plants during their flowering phase in peat/soil. It stimulates the fruit-formation and contains all the nutritional elements that the plant requires during this critical stage. Rich in chelated trace elements in a form that can be absorbed directly, guaranteeing lavish flowering.",
                "Shake bottle well before use. Dissolve 50 ml concentrate per 10 litres of water (1:200). Recommended EC is 0.9 - 1.6 mS/cm (= ec of the concentrate + ec of the tap water). Recommended pH: 5.8 - 6.2. In intensive growing feed plants regularly with this solution.",
                ["DE", "FR", "ES", "NL", "GB", "CA", "US"],
                "ODOO-ART-1001",
            ),
            (
                "CANNA-AV-1L",
                "CANNA Aqua Vega 1L",
                "NUTRIENTS",
                "Dedicated growth nutrient formulated for recirculating hydroponic systems (NFT, Aeroponics, Flood & Drain).",
                "CANNA Aqua Vega is a fast working nutrient for plants containing all the essential elements for optimal growing. The growing phase is important because during this phase the plants lay the foundation for an exuberant bloom. Contains pH-stabilisers, silicon, humic and fulvic acids.",
                "Shake well before use. Mix 20 ml per 10 L of water (1:500). Maintain pH between 5.2 - 6.2. Change reservoir solution every 1-2 weeks.",
                ["DE", "FR", "ES", "NL", "GB", "CA", "US"],
                "ODOO-ART-1002",
            ),
            (
                "CANNA-BOOST-1L",
                "CANNA Boost Accelerator 1L",
                "BOOSTERS",
                "Premium metabolism accelerator that enhances crop quality, trichome production, and overall dry yield.",
                "CANNA BOOST Accelerator is a powerful flowering stimulator that increases the yield and quality, specially developed for short cycle plants. It stimulates the development of newly formed flowers, which makes the fruits fuller than usual. This also results in a more homogeneous harvest because the fruits mature gradually.",
                "Dilute 20 ml to 40 ml per 10 Litres of water (1:500 to 1:250). Apply from the moment that flowers start to form. Can be given manually, through drip irrigation or as a foliar spray (2ml / Litre).",
                ["DE", "FR", "ES", "NL", "GB", "CA", "US"],
                "ODOO-ART-1003",
            ),
            (
                "CANNA-COCO-50L",
                "CANNA Coco Professional Plus 50L",
                "SUBSTRATES",
                "100% organic buffered coco medium washed to the strictest RHP quality standards for commercial LP growers.",
                "CANNA Coco Professional Plus is a pure organic product with a homogeneous structure and has had a complete buffering, eliminating the negative effects of coco coir, which could otherwise consume some of the nutrients. Free of harmful viruses and soil diseases. Ready for immediate cultivation.",
                "Open bag, loosen medium gently, fill pots or containers, and pre-irrigate with CANNA Coco A&B nutrient solution until slight runoff is achieved before planting.",
                ["DE", "FR", "ES", "NL", "GB", "CA"],
                "ODOO-ART-2001",
            ),
            (
                "CANNA-CLAY-45L",
                "CANNA Aqua Clay Pebbles 45L",
                "SUBSTRATES",
                "Baked expanded clay pellets with porous structure for superior drainage and aeration in recirculating setups.",
                "CANNA Aqua Clay Pebbles are baked clay pellets that form an ideal substrate for use by experienced growers. Aqua Clay Pebbles are ideal for growers who want to control the application of nutrients and the humidity level of their plants throughout the entire cultivation process.",
                "Rinse pebbles with fresh water prior to initial filling of hydroponic baskets or pots to wash off harmless transit dust.",
                ["DE", "NL", "GB", "US"],
                "ODOO-ART-2002",
            ),
            (
                "CANNA-FLUSH-1L",
                "CANNA Flush 1L",
                "CARE",
                "Cleaner formulation designed to eliminate excess nutrient salts from substrates without damaging beneficial biology.",
                "CANNA Flush is an additive to clean substrates and plants from any excess nutrients. This is necessary because excess nutrients can have a bad influence on your next growing cycle. CANNA Flush effectively cleans the substrate without killing any useful bacteria or beneficial fungi.",
                "Dilute 20 ml to 40 ml per 10 Litres of water. Feed once to achieve 10-20% drain, wait 24 hours, then feed normal watering.",
                ["DE", "FR", "ES", "NL", "GB"],
                "ODOO-ART-3001",
            ),
        ]

        product_objs = {}
        for p_code, name, cat_code, s_desc, f_desc, instructions, country_codes, erp_id in products_data:
            p_obj, _ = Product.objects.get_or_create(
                product_code=p_code,
                defaults={
                    "name": name,
                    "category": cat_objs[cat_code],
                    "short_description": s_desc,
                    "description": f_desc,
                    "usage_instructions": instructions,
                    "is_active": True,
                    "external_erp_id": erp_id,
                },
            )
            # Update fields if existed
            p_obj.category = cat_objs[cat_code]
            p_obj.short_description = s_desc
            p_obj.description = f_desc
            p_obj.usage_instructions = instructions
            p_obj.save()

            for c_code in country_codes:
                if c_code in country_objs:
                    p_obj.countries.add(country_objs[c_code])

            product_objs[p_code] = p_obj

        self.stdout.write(self.style.SUCCESS("✓ Products seeded with categories, descriptions, instructions & countries."))

        # 6. Aggregated Documents (SDS, TDS, DOC, LABEL, REG_CERT)
        docs_data = [
            # Terra Flores
            ("CANNA-TF-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Terra Flores (DE)", "DE", "de", "v2.1"),
            ("CANNA-TF-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Terra Flores (NL)", "NL", "nl", "v2.1"),
            ("CANNA-TF-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Terra Flores (FR)", "FR", "fr", "v2.1"),
            ("CANNA-TF-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Terra Flores (EN)", "GB", "en", "v2.1"),
            ("CANNA-TF-1L", Document.DocumentType.TDS, "Technical Data Sheet - CANNA Terra Flores", "DE", "de", "v3.0"),
            ("CANNA-TF-1L", Document.DocumentType.TDS, "Technical Data Sheet - CANNA Terra Flores (EN)", "GB", "en", "v3.0"),
            ("CANNA-TF-1L", Document.DocumentType.DOC, "Declaration of Conformity - Heavy Metals & Purity", "DE", "de", "v1.0"),
            ("CANNA-TF-1L", Document.DocumentType.DOC, "Declaration of Conformity - EU Standards", "NL", "nl", "v1.0"),
            ("CANNA-TF-1L", Document.DocumentType.LABEL, "Official Packaging Compliance Label 1L (DE)", "DE", "de", "v1.2"),
            ("CANNA-TF-1L", Document.DocumentType.REG_CERT, "BVL Fertilizer Registration Certificate (DE)", "DE", "de", "v2025"),
            # Aqua Vega
            ("CANNA-AV-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Aqua Vega (DE)", "DE", "de", "v2.0"),
            ("CANNA-AV-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Aqua Vega (EN)", "GB", "en", "v2.0"),
            ("CANNA-AV-1L", Document.DocumentType.TDS, "Technical Data Sheet - CANNA Aqua Vega (EN)", "GB", "en", "v1.5"),
            ("CANNA-AV-1L", Document.DocumentType.DOC, "Declaration of Conformity - Recirculation Grade", "NL", "nl", "v1.0"),
            ("CANNA-AV-1L", Document.DocumentType.LABEL, "Official Packaging Label 1L (EU)", "NL", "nl", "v1.0"),
            # Boost Accelerator
            ("CANNA-BOOST-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Boost Accelerator (DE)", "DE", "de", "v4.0"),
            ("CANNA-BOOST-1L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Boost Accelerator (EN)", "GB", "en", "v4.0"),
            ("CANNA-BOOST-1L", Document.DocumentType.TDS, "Technical Data Sheet - CANNA Boost Accelerator (EN)", "GB", "en", "v2.2"),
            ("CANNA-BOOST-1L", Document.DocumentType.DOC, "Declaration of Conformity - Organic Enhancer", "DE", "de", "v1.2"),
            ("CANNA-BOOST-1L", Document.DocumentType.LABEL, "Official Compliance Label (DE)", "DE", "de", "v2.0"),
            ("CANNA-BOOST-1L", Document.DocumentType.REG_CERT, "European Biostimulant Compliance Certificate", "NL", "en", "v2026"),
            # Coco Professional Plus
            ("CANNA-COCO-50L", Document.DocumentType.SDS, "Safety Data Sheet - CANNA Coco Professional Plus (EN)", "GB", "en", "v1.4"),
            ("CANNA-COCO-50L", Document.DocumentType.SDS, "Sicherheitsdatenblatt - CANNA Coco Professional Plus (DE)", "DE", "de", "v1.4"),
            ("CANNA-COCO-50L", Document.DocumentType.TDS, "Technical Data Sheet - CANNA Coco Professional Plus", "DE", "de", "v2.0"),
            ("CANNA-COCO-50L", Document.DocumentType.DOC, "Declaration of Conformity - RHP Certification", "NL", "en", "v2.0"),
            ("CANNA-COCO-50L", Document.DocumentType.REG_CERT, "RHP Certified Substrate Certificate", "NL", "nl", "v2025"),
        ]

        for p_code, d_type, title, c_code, l_code, ver in docs_data:
            doc, created = Document.objects.get_or_create(
                product=product_objs[p_code],
                doc_type=d_type,
                country=country_objs[c_code],
                language=lang_objs[l_code],
                title=title,
                defaults={
                    "version": ver,
                    "effective_date": date(2025, 1, 15),
                },
            )
            if created or not doc.file:
                sample_pdf_content = (
                    f"%PDF-1.4 sample\n"
                    f"CANNA Corporate Official Document\n"
                    f"Document: {title}\n"
                    f"Product: {product_objs[p_code].name} ({p_code})\n"
                    f"Doc Type: {d_type}\n"
                    f"Entity: {country_objs[c_code].legal_entity.name if country_objs[c_code].legal_entity else 'CANNA Corporate'}\n"
                    f"Country: {country_objs[c_code].name} ({c_code})\n"
                    f"Version: {ver}\n"
                    f"Status: Certified for Licensed Producer Use\n"
                ).encode("utf-8")
                filename = f"{p_code.lower()}_{d_type.lower()}_{c_code.lower()}.pdf"
                doc.file.save(filename, ContentFile(sample_pdf_content), save=True)

        self.stdout.write(self.style.SUCCESS("✓ Multi-entity documents (SDS, TDS, DOC, LABEL, REG_CERT) seeded."))

        # 7. Batches with Certificates (QCC / COA)
        batches_data = [
            ("CANNA-TF-1L", "BN-2026-TF881", date(2026, 1, 10), date(2028, 1, 10), "released", "PO-994101"),
            ("CANNA-TF-1L", "BN-2026-TF882", date(2026, 2, 14), date(2028, 2, 14), "released", "PO-994102"),
            ("CANNA-AV-1L", "BN-2026-AV412", date(2026, 1, 20), date(2028, 1, 20), "released", "PO-994201"),
            ("CANNA-BOOST-1L", "BN-2026-BA773", date(2026, 3, 5), date(2028, 3, 5), "released", "PO-994301"),
            ("CANNA-COCO-50L", "BN-2026-CC109", date(2026, 2, 1), date(2029, 2, 1), "released", "PO-994401"),
            ("CANNA-CLAY-45L", "BN-2026-CP554", date(2026, 1, 5), date(2030, 1, 5), "released", "PO-994501"),
            ("CANNA-FLUSH-1L", "BN-2026-FL302", date(2026, 2, 10), date(2029, 2, 10), "released", "PO-994601"),
        ]

        for p_code, b_num, p_date, e_date, status, po_num in batches_data:
            batch, b_created = Batch.objects.get_or_create(
                batch_number=b_num,
                defaults={
                    "product": product_objs[p_code],
                    "production_date": p_date,
                    "expiry_date": e_date,
                    "status": status,
                    "external_erp_id": po_num,
                },
            )
            if b_created or not batch.certificate:
                sample_cert = (
                    f"%PDF-1.4 sample\n"
                    f"CANNA Corporate - Quality Control Certificate (QCC / COA)\n"
                    f"Laboratory / QC Entity: Distrifill / Plant Research\n"
                    f"Batch Number: {b_num}\n"
                    f"Product: {product_objs[p_code].name} ({p_code})\n"
                    f"Production Date: {p_date}\n"
                    f"Expiry Date: {e_date}\n"
                    f"Inspection Status: RELEASED - PASS\n"
                    f"Heavy Metals, Purity, EC, and pH Analysis: FULLY CONFORMANT\n"
                ).encode("utf-8")
                batch.certificate.save(f"qcc_{b_num.lower()}.pdf", ContentFile(sample_cert), save=True)

        self.stdout.write(self.style.SUCCESS("✓ Batches & Quality Certificates seeded."))

        # 8. Seed Users with Roles & Entity/Country Assignments
        # Global Administrator (cross-entity visibility)
        if not User.objects.filter(email="admin@canna.com").exists():
            User.objects.create_superuser(
                email="admin@canna.com",
                password="Admin1234!",
                first_name="Global",
                last_name="Administrator",
                role=User.Role.GLOBAL_ADMIN,
                status=User.AccountStatus.ACTIVE,
                legal_entity=entity_objs["CANNA-INTL"],
                country=country_objs["NL"],
            )
            self.stdout.write(self.style.SUCCESS("✓ Global Admin created (admin@canna.com / Admin1234!)"))

        # Entity Administrator: CANNA Deutschland GmbH (Germany)
        if not User.objects.filter(email="de.admin@canna.com").exists():
            User.objects.create_user(
                email="de.admin@canna.com",
                password="DeAdmin1234!",
                first_name="Hans",
                last_name="Mueller",
                role=User.Role.ENTITY_ADMIN,
                status=User.AccountStatus.ACTIVE,
                legal_entity=entity_objs["CANNA-DE"],
                country=country_objs["DE"],
                is_staff=True,
            )
            self.stdout.write(self.style.SUCCESS("✓ Entity Admin DE created (de.admin@canna.com / DeAdmin1234!)"))

        # Entity Administrator: CANNA International NV (governing NL, GB, IT, etc.)
        if not User.objects.filter(email="intl.admin@canna.com").exists():
            User.objects.create_user(
                email="intl.admin@canna.com",
                password="IntlAdmin1234!",
                first_name="Marco",
                last_name="Vermeulen",
                role=User.Role.ENTITY_ADMIN,
                status=User.AccountStatus.ACTIVE,
                legal_entity=entity_objs["CANNA-INTL"],
                country=country_objs["NL"],
                is_staff=True,
            )
            self.stdout.write(self.style.SUCCESS("✓ Entity Admin INTL created (intl.admin@canna.com / IntlAdmin1234!)"))

        # Active LP User: Germany (CANNA Deutschland GmbH)
        if not User.objects.filter(email="kunde@bioharvest.de").exists():
            u_de = User.objects.create_user(
                email="kunde@bioharvest.de",
                password="Kunde1234!",
                first_name="Lukas",
                last_name="Weber",
                role=User.Role.LP_USER,
                status=User.AccountStatus.ACTIVE,
                legal_entity=entity_objs["CANNA-DE"],
                country=country_objs["DE"],
            )
            LPProfile.objects.create(
                user=u_de,
                company_name="BioHarvest Cultivation GmbH",
                country=country_objs["DE"],
                phone="+49 30 555 1234",
                approved_at=timezone.now(),
            )
            self.stdout.write(self.style.SUCCESS("✓ LP User Germany created (kunde@bioharvest.de / Kunde1234!)"))

        # Active LP User: Netherlands (CANNA International NV)
        if not User.objects.filter(email="customer@greengro.com").exists():
            u_nl = User.objects.create_user(
                email="customer@greengro.com",
                password="Customer1234!",
                first_name="Sophie",
                last_name="De Jong",
                role=User.Role.LP_USER,
                status=User.AccountStatus.ACTIVE,
                legal_entity=entity_objs["CANNA-INTL"],
                country=country_objs["NL"],
            )
            LPProfile.objects.create(
                user=u_nl,
                company_name="GreenGro Licensed Producers B.V.",
                country=country_objs["NL"],
                phone="+31 20 555 0199",
                approved_at=timezone.now(),
            )
            self.stdout.write(self.style.SUCCESS("✓ LP User Netherlands created (customer@greengro.com / Customer1234!)"))

        # Pending LP User: Germany (for testing approval flow)
        if not User.objects.filter(email="pending@agritech.de").exists():
            u_pend = User.objects.create_user(
                email="pending@agritech.de",
                password="Pending1234!",
                first_name="Klara",
                last_name="Schmidt",
                role=User.Role.LP_USER,
                status=User.AccountStatus.PENDING_APPROVAL,
                legal_entity=entity_objs["CANNA-DE"],
                country=country_objs["DE"],
            )
            LPProfile.objects.create(
                user=u_pend,
                company_name="AgriTech Deutschland GmbH",
                country=country_objs["DE"],
                phone="+49 89 223344",
            )
            self.stdout.write(self.style.SUCCESS("✓ Pending LP User created (pending@agritech.de / Pending1234!)"))

        self.stdout.write(self.style.SUCCESS("All multi-entity CANNA portal seed data successfully created!"))
