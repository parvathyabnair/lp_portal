import os
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Count
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .forms import CustomerRegistrationForm, PortalLoginForm, RejectionForm
from .models import (
    Batch,
    BusinessUnit,
    Country,
    Document,
    Language,
    LegalEntity,
    ProductCategory,
    Product,
    User,
    LPProfile,
)


def get_user_allowed_countries(user):
    """
    Returns the queryset of countries the user is allowed to access.
    - Global Admin: all countries
    - Entity Admin: countries in their legal entity
    - LP User: strictly their assigned country
    """
    if not user.is_authenticated:
        return Country.objects.none()
    if user.is_global_admin:
        return Country.objects.all().order_by("name")
    if user.is_entity_admin:
        if user.legal_entity:
            return Country.objects.filter(legal_entity=user.legal_entity).order_by("name")
        if user.user_country:
            return Country.objects.filter(code=user.user_country.code)
        return Country.objects.all().order_by("name")
    # LP User
    user_country = user.user_country
    if user_country:
        return Country.objects.filter(code=user_country.code)
    return Country.objects.none()


def entity_admin_or_global_admin_required(view_func):
    """Decorator ensuring the user is an Entity Admin or Global Admin."""
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if not (request.user.is_entity_admin or request.user.is_global_admin):
            raise PermissionDenied(_("You do not have permission to access Entity Administrator approvals."))
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def home(request):
    if request.user.is_authenticated:
        if request.user.is_entity_admin and not request.user.is_global_admin:
            return redirect("approval_dashboard")
        return redirect("product_catalog")
    return redirect("login")


def portal_login(request):
    if request.user.is_authenticated:
        return redirect("home")

    form = PortalLoginForm(request=request, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.get_user()
        login(request, user)
        messages.success(request, f"Welcome back, {user.first_name or user.email}!")
        next_url = request.GET.get("next") or ("approval_dashboard" if (user.is_entity_admin and not user.is_global_admin) else "product_catalog")
        return redirect(next_url)

    return render(request, "portal/login.html", {"form": form})


def portal_logout(request):
    logout(request)
    messages.info(request, "You have been logged out.")
    return redirect("login")


def portal_register(request):
    if request.user.is_authenticated:
        return redirect("home")

    form = CustomerRegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        return redirect("registration_pending")

    return render(request, "portal/register.html", {"form": form})


def registration_pending(request):
    return render(request, "portal/registration_pending.html")


@login_required
def product_catalog(request):
    """
    5.2.5 Product Menu & Discovery Page
    - Visually structured grid/tile layout
    - Grouped and filterable by Category tabs
    - Product tile: Image, Name, Short Description, and document badges
    - Segregated by user's assigned Country
    """
    allowed_countries = get_user_allowed_countries(request.user)
    user_country = request.user.user_country

    selected_country_code = request.GET.get("country", "")
    if not selected_country_code and user_country:
        selected_country_code = user_country.code
    elif selected_country_code == "ALL" and request.user.is_global_admin:
        selected_country_code = "ALL"

    selected_category_code = request.GET.get("category", "ALL")
    search_query = request.GET.get("q", "").strip()

    products_qs = Product.objects.filter(is_active=True).select_related("category").prefetch_related("countries")

    # Country Segregation
    if selected_country_code and selected_country_code != "ALL":
        products_qs = products_qs.filter(countries__code=selected_country_code)
    elif not request.user.is_global_admin:
        products_qs = products_qs.filter(countries__in=allowed_countries)

    # Category Filter
    if selected_category_code and selected_category_code != "ALL":
        products_qs = products_qs.filter(category__code=selected_category_code)

    # Search Query
    if search_query:
        products_qs = products_qs.filter(
            Q(name__icontains=search_query)
            | Q(product_code__icontains=search_query)
            | Q(short_description__icontains=search_query)
            | Q(description__icontains=search_query)
        )

    products_qs = products_qs.distinct().order_by("name")

    # Categories for tabs
    categories = ProductCategory.objects.all().order_by("name")

    context = {
        "products": products_qs,
        "categories": categories,
        "selected_category": selected_category_code,
        "selected_country": selected_country_code,
        "allowed_countries": allowed_countries,
        "search_query": search_query,
        "total_count": products_qs.count(),
    }
    return render(request, "portal/product_catalog.html", context)


@login_required
def product_detail(request, product_id):
    """
    5.2.6 Product Detail Page
    - Product Name, Full Description, Usage Instructions
    - Aggregated related documents in one place:
      SDS, TDS, Product Labels, Registration Certificates, and COA / DoC.
    - Inline preview + individual downloads (5.2.7)
    - Country-segregated
    """
    allowed_countries = get_user_allowed_countries(request.user)
    product = get_object_or_404(Product.objects.select_related("category").prefetch_related("countries"), id=product_id)

    # Enforce country segregation for LP users
    if request.user.is_lp_user and request.user.user_country:
        if not product.countries.filter(code=request.user.user_country.code).exists():
            raise PermissionDenied(_("This product is not authorized for your operating country."))

    selected_country_code = request.GET.get("country", "")
    if not selected_country_code and request.user.user_country:
        selected_country_code = request.user.user_country.code

    documents_qs = Document.objects.filter(product=product).select_related("country", "language")

    if selected_country_code and selected_country_code != "ALL":
        documents_qs = documents_qs.filter(country__code=selected_country_code)
    elif not request.user.is_global_admin:
        documents_qs = documents_qs.filter(country__in=allowed_countries)

    # Group documents by Type
    docs_by_type = {
        "SDS": documents_qs.filter(doc_type=Document.DocumentType.SDS),
        "TDS": documents_qs.filter(doc_type=Document.DocumentType.TDS),
        "LABEL": documents_qs.filter(doc_type=Document.DocumentType.LABEL),
        "REG_CERT": documents_qs.filter(doc_type=Document.DocumentType.REG_CERT),
        "DOC": documents_qs.filter(doc_type=Document.DocumentType.DOC),
        "COA": documents_qs.filter(doc_type=Document.DocumentType.COA),
    }

    # Batches released for this product
    batches = Batch.objects.filter(product=product).order_by("-production_date")[:5]

    context = {
        "product": product,
        "docs_by_type": docs_by_type,
        "total_docs": documents_qs.count(),
        "batches": batches,
        "selected_country": selected_country_code,
        "allowed_countries": allowed_countries,
    }
    return render(request, "portal/product_detail.html", context)


@login_required
def global_search(request):
    """
    5.2.8 Unified Global Search
    - Single unified search bar with consistent relational logic
    - Users can input Batch Number, Product Name, or Product Category
    - Relational: Searching a batch number returns batch details + Product info + QCC certificate
    """
    query = request.GET.get("q", "").strip()
    allowed_countries = get_user_allowed_countries(request.user)

    batch_matches = []
    product_matches = []
    category_matches = []
    document_matches = []

    if query:
        # 1. Batch Search (Relational: Batch + Product + QCC Certificate)
        batch_matches = (
            Batch.objects.filter(
                Q(batch_number__icontains=query)
                | Q(external_erp_id__icontains=query)
            )
            .select_related("product", "product__category")
            .order_by("-created_at")
        )

        # 2. Product Search
        prod_qs = Product.objects.filter(is_active=True).select_related("category").prefetch_related("countries")
        if not request.user.is_global_admin:
            prod_qs = prod_qs.filter(countries__in=allowed_countries)

        product_matches = prod_qs.filter(
            Q(name__icontains=query)
            | Q(product_code__icontains=query)
            | Q(short_description__icontains=query)
            | Q(description__icontains=query)
        ).distinct()[:10]

        # 3. Category Search
        cat_matches = ProductCategory.objects.filter(
            Q(name__icontains=query) | Q(description__icontains=query)
        )
        if cat_matches.exists():
            category_matches = [
                {"category": cat, "products": prod_qs.filter(category=cat).distinct()[:10]}
                for cat in cat_matches
            ]

        # 4. Document Search
        doc_qs = Document.objects.select_related("product", "country", "language")
        if not request.user.is_global_admin:
            doc_qs = doc_qs.filter(country__in=allowed_countries)

        document_matches = doc_qs.filter(
            Q(title__icontains=query)
            | Q(doc_type__icontains=query)
            | Q(product__name__icontains=query)
        )[:15]

    has_results = bool(batch_matches or product_matches or category_matches or document_matches)

    context = {
        "query": query,
        "batch_matches": batch_matches,
        "product_matches": product_matches,
        "category_matches": category_matches,
        "document_matches": document_matches,
        "has_results": has_results,
    }
    return render(request, "portal/global_search.html", context)


@login_required
def document_library(request):
    """
    Document Library: Filterable general documentation (SDS, TDS, DoC, Labels, Reg Certs)
    Enforces country-level segregation.
    """
    allowed_countries = get_user_allowed_countries(request.user)
    user_country = request.user.user_country

    search_query = request.GET.get("q", "").strip()
    country_code = request.GET.get("country", "")
    language_code = request.GET.get("lang", "")
    doc_type = request.GET.get("type", "")
    category_code = request.GET.get("category", "")

    # Default to user's assigned country if not specified
    if not country_code and user_country:
        country_code = user_country.code
    elif country_code == "ALL" and request.user.is_global_admin:
        country_code = "ALL"

    documents = (
        Document.objects.select_related("product", "product__category", "country", "language")
        .order_by("product__name", "doc_type", "title")
    )

    # Country Segregation
    if country_code and country_code != "ALL":
        documents = documents.filter(country__code=country_code)
    elif not request.user.is_global_admin:
        documents = documents.filter(country__in=allowed_countries)

    if search_query:
        documents = documents.filter(
            Q(product__name__icontains=search_query)
            | Q(product__product_code__icontains=search_query)
            | Q(title__icontains=search_query)
        )

    if language_code and language_code != "ALL":
        documents = documents.filter(language__code=language_code)

    if doc_type and doc_type in Document.DocumentType.values:
        documents = documents.filter(doc_type=doc_type)

    if category_code and category_code != "ALL":
        documents = documents.filter(product__category__code=category_code)

    languages = Language.objects.all().order_by("name")
    categories = ProductCategory.objects.all().order_by("name")

    context = {
        "documents": documents,
        "allowed_countries": allowed_countries,
        "languages": languages,
        "categories": categories,
        "doc_types": Document.DocumentType.choices,
        "selected_q": search_query,
        "selected_country": country_code,
        "selected_lang": language_code,
        "selected_type": doc_type,
        "selected_category": category_code,
        "total_count": documents.count(),
    }
    return render(request, "portal/document_library.html", context)


@login_required
def download_document(request, doc_id):
    """5.2.7 Individual document download."""
    document = get_object_or_404(Document, id=doc_id)
    if not document.file or not os.path.exists(document.file.path):
        raise Http404(_("Requested document file does not exist."))

    filename = os.path.basename(document.file.name)
    return FileResponse(
        open(document.file.path, "rb"),
        as_attachment=True,
        filename=filename,
        content_type="application/pdf",
    )


@login_required
def preview_document(request, doc_id):
    """5.2.7 Modernized Document Experience: Inline browser preview of PDF."""
    document = get_object_or_404(Document, id=doc_id)
    if not document.file or not os.path.exists(document.file.path):
        raise Http404(_("Requested document file does not exist."))

    filename = os.path.basename(document.file.name)
    response = FileResponse(
        open(document.file.path, "rb"),
        as_attachment=False,
        content_type="application/pdf",
    )
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response


@login_required
def batch_search(request):
    """
    FR07 & FR08 Batch Number Search
    - Any authenticated LP user can enter physically received batch code
    - Relational output: Batch details, Product info, and QCC Certificate
    - No restriction based on sales-order history
    """
    query = request.GET.get("batch_number", "").strip()
    batch = None
    has_searched = bool(query)

    if has_searched:
        batch = (
            Batch.objects.select_related("product", "product__category")
            .filter(batch_number__iexact=query)
            .first()
        )

    sample_batches = Batch.objects.select_related("product").order_by("-created_at")[:5]

    context = {
        "query": query,
        "batch": batch,
        "has_searched": has_searched,
        "sample_batches": sample_batches,
    }
    return render(request, "portal/batch_search.html", context)


@login_required
def download_certificate(request, batch_id):
    """Individual QCC Certificate download."""
    batch = get_object_or_404(Batch, id=batch_id)
    if not batch.certificate or not os.path.exists(batch.certificate.path):
        raise Http404(_("Certificate file does not exist for this batch."))

    filename = os.path.basename(batch.certificate.name)
    return FileResponse(
        open(batch.certificate.path, "rb"),
        as_attachment=True,
        filename=filename,
        content_type="application/pdf",
    )


@login_required
def preview_certificate(request, batch_id):
    """Inline browser preview of QCC Certificate."""
    batch = get_object_or_404(Batch, id=batch_id)
    if not batch.certificate or not os.path.exists(batch.certificate.path):
        raise Http404(_("Certificate file does not exist for this batch."))

    filename = os.path.basename(batch.certificate.name)
    response = FileResponse(
        open(batch.certificate.path, "rb"),
        as_attachment=False,
        content_type="application/pdf",
    )
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response


@entity_admin_or_global_admin_required
def approval_dashboard(request):
    """
    FR03 & FR04 Profile Approval Dashboard
    - Scoped to Entity Administrator's legal entity or countries
    - Global Administrators have full cross-entity visibility
    """
    status_filter = request.GET.get("status", User.AccountStatus.PENDING_APPROVAL)
    entity_filter = request.GET.get("entity", "")
    country_filter = request.GET.get("country", "")
    search_query = request.GET.get("q", "").strip()

    users_qs = User.objects.filter(role=User.Role.LP_USER).select_related(
        "lp_profile", "country", "legal_entity"
    )

    # Entity Scoping for Entity Admins
    if not request.user.is_global_admin:
        if request.user.legal_entity:
            users_qs = users_qs.filter(legal_entity=request.user.legal_entity)
        elif request.user.user_country:
            users_qs = users_qs.filter(country=request.user.user_country)

    if status_filter and status_filter != "ALL":
        users_qs = users_qs.filter(status=status_filter)

    if entity_filter and entity_filter != "ALL":
        users_qs = users_qs.filter(legal_entity__code=entity_filter)

    if country_filter and country_filter != "ALL":
        users_qs = users_qs.filter(country__code=country_filter)

    if search_query:
        users_qs = users_qs.filter(
            Q(email__icontains=search_query)
            | Q(first_name__icontains=search_query)
            | Q(last_name__icontains=search_query)
            | Q(lp_profile__company_name__icontains=search_query)
        )

    users_qs = users_qs.order_by("-created_at")

    # Scoped counts
    base_count_qs = User.objects.filter(role=User.Role.LP_USER)
    if not request.user.is_global_admin:
        if request.user.legal_entity:
            base_count_qs = base_count_qs.filter(legal_entity=request.user.legal_entity)
        elif request.user.user_country:
            base_count_qs = base_count_qs.filter(country=request.user.user_country)

    pending_count = base_count_qs.filter(status=User.AccountStatus.PENDING_APPROVAL).count()
    active_count = base_count_qs.filter(status=User.AccountStatus.ACTIVE).count()
    rejected_count = base_count_qs.filter(status=User.AccountStatus.REJECTED).count()
    deactivated_count = base_count_qs.filter(status=User.AccountStatus.DEACTIVATED).count()

    entities = LegalEntity.objects.all().order_by("name")
    countries = get_user_allowed_countries(request.user)

    context = {
        "lp_users": users_qs,
        "selected_status": status_filter,
        "selected_entity": entity_filter,
        "selected_country": country_filter,
        "search_query": search_query,
        "pending_count": pending_count,
        "active_count": active_count,
        "rejected_count": rejected_count,
        "deactivated_count": deactivated_count,
        "legal_entities": entities,
        "countries": countries,
        "rejection_form": RejectionForm(),
    }
    return render(request, "portal/approval_dashboard.html", context)


@entity_admin_or_global_admin_required
def approve_user(request, user_id):
    if request.method != "POST":
        return redirect("approval_dashboard")

    user = get_object_or_404(User, id=user_id, role=User.Role.LP_USER)
    user.status = User.AccountStatus.ACTIVE
    user.save(update_fields=["status"])

    if hasattr(user, "lp_profile"):
        user.lp_profile.approved_by = request.user
        user.lp_profile.approved_at = timezone.now()
        user.lp_profile.rejection_reason = ""
        user.lp_profile.save(update_fields=["approved_by", "approved_at", "rejection_reason"])

    messages.success(request, f"Account for {user.email} has been APPROVED and activated.")
    return redirect(request.META.get("HTTP_REFERER", "approval_dashboard"))


@entity_admin_or_global_admin_required
def reject_user(request, user_id):
    if request.method != "POST":
        return redirect("approval_dashboard")

    user = get_object_or_404(User, id=user_id, role=User.Role.LP_USER)
    form = RejectionForm(request.POST)
    reason = form.cleaned_data.get("reason", "") if form.is_valid() else "Requirements not met."

    user.status = User.AccountStatus.REJECTED
    user.save(update_fields=["status"])

    if hasattr(user, "lp_profile"):
        user.lp_profile.rejection_reason = reason
        user.lp_profile.approved_by = request.user
        user.lp_profile.save(update_fields=["rejection_reason", "approved_by"])

    messages.warning(request, f"Account for {user.email} has been REJECTED.")
    return redirect(request.META.get("HTTP_REFERER", "approval_dashboard"))


@entity_admin_or_global_admin_required
def toggle_user_active(request, user_id):
    if request.method != "POST":
        return redirect("approval_dashboard")

    user = get_object_or_404(User, id=user_id, role=User.Role.LP_USER)
    if user.status == User.AccountStatus.ACTIVE:
        user.status = User.AccountStatus.DEACTIVATED
        messages.info(request, f"Account {user.email} is now DEACTIVATED.")
    else:
        user.status = User.AccountStatus.ACTIVE
        messages.success(request, f"Account {user.email} is now ACTIVE.")
    user.save(update_fields=["status"])

    return redirect(request.META.get("HTTP_REFERER", "approval_dashboard"))
