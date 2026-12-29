import ast
from datetime import datetime, timedelta
import hashlib
import imaplib
import io
import mimetypes
import re
import secrets
import smtplib
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import (
    login as auth_login,
    logout as auth_logout,
    update_session_auth_hash,
)
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.models import Group, Permission
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, ProtectedError, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.encoding import force_bytes, force_str
from django.utils.text import slugify
from django.utils.http import (
    url_has_allowed_host_and_scheme,
    urlsafe_base64_decode,
    urlsafe_base64_encode,
)
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django_q.models import Failure, OrmQ, Schedule, Success, Task
from django_q.tasks import async_task

from .forms import (
    BatchQccUploadForm,
    CountryForm,
    CreateUserForm,
    CustomerPasswordChangeForm,
    CustomerRegistrationForm,
    DocumentForm,
    DocumentTypeForm,
    GroupCreateForm,
    IncomingMailConfigForm,
    InviteUserForm,
    LegalEntityForm,
    LoginForm,
    OutgoingMailConfigForm,
    PasswordResetConfirmForm,
    PasswordResetRequestForm,
    PortalSettingsForm,
    ProductCategoryForm,
    ProductForm,
    ProductPackagingForm,
    ProfileUpdateForm,
    ScheduleConfigForm,
    is_bu_role_group,
    is_customer_role_group,
    is_global_role_group,
)
from .models import (
    ActivityEvent,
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
from .mail import resolve_portal_from_email, send_portal_email
from .qcc_processor import QccValidationError, enqueue_qcc_pdf, process_queue_item
from .tokens import invitation_token_generator


_DEFAULT_CUSTOMER_PERM_CODENAMES = (
    "view_product",
    "view_document",
    "view_batch",
    "view_productpackaging",
)
_CUSTOMER_READONLY_PERMS = frozenset(_DEFAULT_CUSTOMER_PERM_CODENAMES) | {
    "view_productcategory",
}


def _is_customer_user(user):
    """Return True for Customer (LP User) or read-only customer accounts."""
    if not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser or user.is_staff:
        return False
    return (
        any(is_customer_role_group(grp) for grp in user.groups.all())
        or not _can_view_dashboard(user)
    )


def _can_view_dashboard(user):
    """
    Return False for LP customers who only hold read-only catalog permissions
    """
    if user.is_superuser or user.is_staff:
        return True
    if user.has_perm("auth.view_group") or user.has_perm("auth.change_group"):
        return True
    portal_codes = set(
        user.user_permissions.filter(content_type__app_label="portal").values_list(
            "codename", flat=True
        )
    )
    return bool(portal_codes - _CUSTOMER_READONLY_PERMS)


def _default_landing_url_name(user):
    """Return default home route name for the signed-in user."""
    if _can_view_dashboard(user):
        return "dashboard"
    if _can_view_products(user):
        return "products"
    if _can_view_documents(user):
        return "documents"
    if _can_view_batches(user):
        return "batches"
    return "profile"


def _is_global_scope(user):
    """True if user can view and switch across all legal entities."""
    return user.is_superuser or user.has_perm("portal.view_all_entities")


def _can_view_products(user):
    return user.is_superuser or user.has_perm("portal.view_product")


def _can_view_documents(user):
    return user.is_superuser or user.has_perm("portal.view_document")


def _can_review_documents(user):
    return (
        user.is_superuser
        or user.has_perm("portal.change_document")
        or user.has_perm("portal.publish_document")
        or user.has_perm("portal.delete_document")
    )


def _is_uploader_only_document_scope(user, is_global):
    return (
        not is_global
        and not _can_review_documents(user)
        and user.has_perm("portal.add_document")
    )


def _can_view_batches(user):
    return (
        user.is_superuser
        or user.has_perm("portal.view_batch")
        or user.has_perm("portal.view_batchuploadqueue")
        or user.has_perm("portal.add_batchuploadqueue")
    )


def _can_view_batch_documents(user):
    return user.is_superuser or (
        user.has_perm("portal.view_batch")
        and (
            user.has_perm("portal.add_batchuploadqueue")
            or user.has_perm("portal.add_batch")
        )
    )


def _can_manage_batch_queue(user):
    return (
        user.is_superuser
        or user.has_perm("portal.change_batchuploadqueue")
        or user.has_perm("portal.change_batch")
        or user.has_perm("portal.delete_batchuploadqueue")
    )


def _is_uploader_only_queue_scope(user, is_global):
    return (
        not is_global
        and not _can_manage_batch_queue(user)
        and user.has_perm("portal.add_batchuploadqueue")
    )


def _scoped_batch_queue_queryset(user, is_global, selected_country_code):
    """
    Return BatchUploadQueue queryset scoped by user permissions:
    """
    return BatchUploadQueue.objects.select_related(
        "matched_product", "doc_type", "matched_batch", "created_by"
    ).order_by("-created_at")


def _scoped_batches_queryset(user, is_global, selected_country_code):
    """
    Return released Batch queryset scoped by user permissions:
    """
    return (
        Batch.objects.select_related("product", "doc_type", "created_by")
        .filter(status=Batch.Status.RELEASED)
        .order_by("-created_at")
    )


def _can_manage_catalog_visibility(user):
    """Return True for roles allowed to see unpublished products or toggle country visibility."""
    return (
        user.is_superuser
        or user.has_perm("portal.change_product")
        or user.has_perm("portal.add_product")
        or user.has_perm("portal.change_productcountry")
    )


def _user_assignable_countries(user, is_global=None):
    """Return operating countries the user is permitted to assign to catalog or user records."""
    if is_global is None:
        is_global = _is_global_scope(user)
    if is_global:
        return Country.objects.select_related("legal_entity").order_by("name")
    return user.countries.select_related("legal_entity").order_by("name")


def _target_country_codes(user, is_global, selected_country_code):
    """
    Resolve allowed Country ISO-2 codes for queryset filtering.

    Returns None when Global scope views "all", [] when no countries are assigned,
    or a list of uppercase country codes. If a non-global user supplies a country
    code no longer in their assigned scope (e.g., stale URL after admin reassignment),
    safely falls back to all currently assigned countries.
    """
    raw = (selected_country_code or "all").strip()
    normalized = "all" if not raw or raw.lower() == "all" else raw.upper()
    if is_global:
        return None if normalized == "all" else [normalized]
    user_codes = list(user.countries.values_list("code", flat=True))
    if not user_codes:
        return []
    if normalized != "all" and normalized in user_codes:
        return [normalized]
    return user_codes


def _has_multiple_countries(user):
    """Return True when the user has access to more than one Country."""
    return _user_assignable_countries(user).count() > 1


def _scoped_master_queryset(model_cls, user, is_global, selected_country_code):
    """Return country-scoped ProductCategory or ProductPackaging queryset."""
    qs = model_cls.objects.prefetch_related("countries", "countries__legal_entity").order_by("name")
    target_codes = _target_country_codes(user, is_global, selected_country_code)
    if target_codes is not None:
        if not target_codes:
            return model_cls.objects.none()
        qs = qs.filter(countries__code__in=target_codes)
    return qs.distinct()


def _scoped_products_queryset(user, is_global, selected_country_code, active_only=True):
    """
    Return products visible to the user based on assigned countries and publish flags.

    When ``active_only=True`` (customer/published view), both ``Product.is_active``
    and at least one in-scope ``ProductCountry.is_published`` flag must be True.
    When ``active_only=False`` (catalog management view), scoped BU/DM/Admin users
    see all products mapped to their countries regardless of publish state.
    """
    qs = (
        Product.objects.select_related("category")
        .prefetch_related(
            "countries",
            "countries__legal_entity",
            "country_mappings__country__legal_entity",
            "packaging",
        )
        .order_by("name")
    )
    target_codes = _target_country_codes(user, is_global, selected_country_code)
    if target_codes is not None and not target_codes:
        return Product.objects.none()

    if active_only:
        if target_codes is not None:
            qs = qs.filter(
                is_active=True,
                country_mappings__country_id__in=target_codes,
                country_mappings__is_published=True,
            )
        else:
            qs = qs.filter(is_active=True, country_mappings__is_published=True)
    elif target_codes is not None:
        qs = qs.filter(countries__code__in=target_codes)

    return qs.distinct()


def _scoped_published_documents_queryset(user, is_global, selected_country_code):
    """Return published regulatory documents visible within the user's country scope."""
    qs = (
        Document.objects.filter(status=Document.Status.PUBLISHED)
        .select_related(
            "product",
            "product__category",
            "package",
            "country",
            "country__legal_entity",
            "doc_type",
            "created_by",
            "reviewed_by",
        )
        .order_by("doc_type__name", "title")
    )
    target_codes = _target_country_codes(user, is_global, selected_country_code)
    if target_codes is not None:
        if not target_codes:
            return Document.objects.none()
        qs = qs.filter(
            Q(country_id__in=target_codes)
            | Q(country__isnull=True, product__countries__code__in=target_codes)
            | Q(
                country__isnull=True,
                product__isnull=True,
                package__countries__code__in=target_codes,
            )
        )
    return qs.distinct()


def _scoped_documents_queryset(user, is_global, selected_country_code):
    """
    Return Document queryset scoped by user permissions and selected country:
    - Global scope: all statuses across all or selected country.
    - Reviewers/managers (change/publish/delete_document): all statuses in assigned countries.
    - Uploaders/Suppliers (add_document only): own uploads only (created_by=user).
    - Customers (view_document only): published documents in assigned countries.
    """
    if not is_global and not _can_review_documents(user) and not user.has_perm("portal.add_document"):
        return _scoped_published_documents_queryset(user, is_global, selected_country_code)

    qs = Document.objects.select_related(
        "product",
        "product__category",
        "package",
        "country",
        "country__legal_entity",
        "doc_type",
        "created_by",
        "reviewed_by",
    ).order_by("-created_at", "title")

    target_codes = _target_country_codes(user, is_global, selected_country_code)
    is_all_selected = (selected_country_code or "all").strip().lower() in ("", "all")

    if _is_uploader_only_document_scope(user, is_global):
        qs = qs.filter(created_by=user)
        if not is_all_selected:
            if not target_codes:
                return Document.objects.none()
            qs = qs.filter(
                Q(country_id__in=target_codes)
                | Q(country__isnull=True, product__countries__code__in=target_codes)
                | Q(
                    country__isnull=True,
                    product__isnull=True,
                    package__countries__code__in=target_codes,
                )
                | Q(
                    country__isnull=True,
                    product__isnull=True,
                    package__isnull=True,
                )
            )
        return qs.distinct()

    if target_codes is None:
        return qs.distinct()

    untagged_filter = (
        Q(
            country__isnull=True,
            product__isnull=True,
            package__isnull=True,
            created_by=user,
        )
        if (not is_global and is_all_selected)
        else Q(pk__in=[])
    )
    if not target_codes:
        return qs.filter(untagged_filter) if not is_global and is_all_selected else Document.objects.none()

    return qs.filter(
        Q(country_id__in=target_codes)
        | Q(country__isnull=True, product__countries__code__in=target_codes)
        | Q(
            country__isnull=True,
            product__isnull=True,
            package__countries__code__in=target_codes,
        )
        | Q(
            country__isnull=True,
            product__isnull=True,
            package__isnull=True,
            created_by__countries__code__in=target_codes,
        )
        | untagged_filter
    ).distinct()


def _serve_file_response(file_field, as_attachment=False):
    """Stream a FileField securely as inline preview or file download."""
    if not file_field or not file_field.name:
        raise Http404("File not found.")
    if not file_field.storage.exists(file_field.name):
        raise Http404("File does not exist on storage.")
    content_type, _ = mimetypes.guess_type(file_field.name)
    return FileResponse(
        file_field.open("rb"),
        as_attachment=as_attachment,
        filename=Path(file_field.name).name,
        content_type=content_type or "application/pdf",
    )


def _user_display_role(user):
    """Return display label from assigned Group template, or fallback label."""
    groups = list(user.groups.all())
    if groups:
        return groups[0].name
    if user.is_superuser:
        return "Superuser"
    if user.status in (User.Status.PENDING_APPROVAL, User.Status.REJECTED):
        return "Role required"
    return "Custom Permissions"


_MANAGED_PERM_FILTER = (
    Q(content_type__app_label="portal")
    | Q(
        content_type__app_label="auth",
        codename__in=("view_group", "change_group"),
    )
    | Q(
        content_type__app_label="django_q",
        codename__in=("view_schedule", "change_schedule", "delete_schedule"),
    )
)


def _assignable_permissions_queryset(user):
    """
    Return portal + group-matrix permissions this user is allowed to grant.
    Non-superusers can grant permissions held directly or inherited via Groups.
    """
    base = (
        Permission.objects.filter(_MANAGED_PERM_FILTER)
        .select_related("content_type")
        .order_by("content_type__model", "codename")
    )
    if user.is_superuser:
        return base
    return base.filter(Q(user=user) | Q(group__user=user)).distinct()


def _assignable_groups_queryset(user, assignable_perms):
    """
    Return Group templates this user is allowed to select.
    - Superusers see all role templates.
    - Global Admins do not see the Global Admin template.
    - Non-global users (e.g., BU User / BUM) do not see Admin or BU User / own role templates.
    """
    all_groups = Group.objects.prefetch_related("permissions__content_type").order_by("name")
    if user.is_superuser:
        return all_groups

    is_global_actor = _is_global_scope(user)
    actor_group_ids = set(user.groups.values_list("pk", flat=True))
    allowed_ids = set(assignable_perms.values_list("pk", flat=True))
    permitted_group_ids = []
    for g in all_groups:
        name_lower = g.name.strip().lower()
        if name_lower == "global admin":
            continue
        if not is_global_actor and (
            name_lower == "bu user"
            or g.pk in actor_group_ids
            or "admin" in name_lower
        ):
            continue
        group_managed_perm_ids = {
            p.pk
            for p in g.permissions.all()
            if p.content_type.app_label == "portal"
            or (
                p.content_type.app_label == "auth"
                and p.codename in ("view_group", "change_group")
            )
            or (
                p.content_type.app_label == "django_q"
                and p.codename
                in ("view_schedule", "change_schedule", "delete_schedule")
            )
        }
        if group_managed_perm_ids.issubset(allowed_ids):
            permitted_group_ids.append(g.pk)
    return Group.objects.filter(pk__in=permitted_group_ids).order_by("name")


def _can_access_users_page(user):
    """Return True when user can access Users & Approvals via any user-management capability."""
    return (
        user.is_superuser
        or user.has_perm("portal.view_user")
        or user.has_perm("portal.invite_user")
        or user.has_perm("portal.add_user")
        or user.has_perm("portal.approve_user")
    )


def _resolve_selected_country_code(request, workspace_countries):
    """Resolve and validate the optional ?country= query parameter."""
    raw_country = (request.GET.get("country") or "").strip()
    if not raw_country or raw_country.lower() == "all":
        return "all"
    matched_country = workspace_countries.filter(code__iexact=raw_country).first()
    return matched_country.code if matched_country is not None else "all"


def _product_catalog_snapshot(
    user,
    is_global,
    selected_country_code,
    visibility="all",
    category_code="",
):
    """Return (visible_slugs, fingerprint) for live catalog visibility polling."""
    can_manage_catalog = _can_manage_catalog_visibility(user)
    qs = _scoped_products_queryset(
        user,
        is_global,
        selected_country_code,
        active_only=not can_manage_catalog,
    )
    if can_manage_catalog:
        if visibility == "active":
            qs = qs.filter(is_active=True)
        elif visibility in ("unpublished", "archived"):
            qs = qs.filter(is_active=False)
    if category_code:
        qs = qs.filter(category__code=category_code)

    prod_rows = list(qs.values_list("id", "slug", "is_active", "updated_at"))
    prod_ids = [pid for pid, _, _, _ in prod_rows]
    target_codes = _target_country_codes(user, is_global, selected_country_code)
    mapping_qs = ProductCountry.objects.filter(product_id__in=prod_ids).order_by(
        "product_id", "country_id"
    )
    if target_codes is not None:
        mapping_qs = mapping_qs.filter(country_id__in=target_codes)
    if not can_manage_catalog:
        mapping_qs = mapping_qs.filter(is_published=True)
    mapping_rows = list(
        mapping_qs.values_list("product_id", "country_id", "is_published")
    )

    parts = [
        f"m:{int(can_manage_catalog)}",
        *(
            f"p:{pid}:{slug}:{int(active)}:{ts.isoformat() if ts else ''}"
            for pid, slug, active, ts in prod_rows
        ),
        *(f"c:{pid}:{cid}:{int(pub)}" for pid, cid, pub in mapping_rows),
    ]
    fingerprint = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
    return [slug for _, slug, _, _ in prod_rows], fingerprint


def _shell_context(request, active_section):
    """Shared sidebar & topbar context for authenticated portal pages."""
    user = request.user
    is_global = _is_global_scope(user)
    role_label = _user_display_role(user)
    display_name = user.get_full_name() or role_label
    role_greeting = f"Welcome back, {display_name}"

    legal_entities = LegalEntity.objects.order_by("name")
    workspace_countries = _user_assignable_countries(user, is_global=is_global)
    show_country_workspace = is_global or workspace_countries.count() > 1
    selected_country_code = _resolve_selected_country_code(request, workspace_countries)

    initials = (
        f"{user.first_name[:1]}{user.last_name[:1]}".upper()
        or user.email[:1].upper()
        or "U"
    )
    searchable_labels = []
    if _can_view_products(user):
        searchable_labels.append("products")
    if _can_view_documents(user):
        searchable_labels.append("documents")
    if user.is_superuser or user.has_perm("portal.view_user"):
        searchable_labels.append("users")
    if user.has_perm("portal.view_legalentity") or user.has_perm("portal.view_country"):
        searchable_labels.append("entities")

    is_customer = _is_customer_user(user)
    can_view_categories = (
        not is_customer
        and (
            user.is_superuser
            or user.has_perm("portal.view_productcategory")
            or user.has_perm("portal.add_productcategory")
            or user.has_perm("portal.change_productcategory")
        )
    )

    if searchable_labels:
        global_search_placeholder = f"Search {', '.join(searchable_labels)}..."
    else:
        global_search_placeholder = "Search portal..."
    return {
        "active_section": active_section,
        "role_label": role_label,
        "role_greeting": role_greeting,
        "is_global": is_global,
        "is_customer_user": is_customer,
        "initials": initials,
        "legal_entities": legal_entities,
        "workspace_countries": workspace_countries,
        "show_country_workspace": show_country_workspace,
        "selected_country_code": selected_country_code,
        "user_countries": user.countries.all(),
        "user_entities": user.legal_entities.all(),
        "can_view_dashboard": _can_view_dashboard(user),
        "can_view_products": _can_view_products(user),
        "can_access_users": _can_access_users_page(user),
        "can_view_categories": can_view_categories,
        "can_view_documents": _can_view_documents(user),
        "can_view_batches": _can_view_batches(user),
        "global_search_placeholder": global_search_placeholder,
    }

@login_required
@never_cache
def global_search_view(request):
    """Permission-aware and country-scoped global search across portal modules."""
    ctx = _shell_context(request, "search")
    user = request.user
    is_global = ctx["is_global"]
    selected_country_code = ctx["selected_country_code"]
    target_codes = _target_country_codes(user, is_global, selected_country_code)
    query = request.GET.get("q", "").strip()

    can_search_products = _can_view_products(user)
    can_search_packaging = user.is_superuser or user.has_perm("portal.view_productpackaging")
    can_search_documents = _can_view_documents(user)
    can_search_users = user.is_superuser or user.has_perm("portal.view_user")
    can_search_entities = user.is_superuser or user.has_perm("portal.view_legalentity")
    can_search_countries = user.is_superuser or user.has_perm("portal.view_country")

    sections = {}
    if query:
        if can_search_products:
            can_manage_catalog = _can_manage_catalog_visibility(user)
            prod_qs = _scoped_products_queryset(
                user, is_global, selected_country_code, active_only=not can_manage_catalog
            ).filter(
                Q(name__icontains=query)
                | Q(description__icontains=query)
                | Q(category__name__icontains=query)
            )
            sections["products"] = {
                "count": prod_qs.count(),
                "items": list(prod_qs[:10]),
            }

        if can_search_packaging:
            pkg_qs = _scoped_master_queryset(
                ProductPackaging, user, is_global, selected_country_code
            ).filter(
                Q(name__icontains=query)
                | Q(code__icontains=query)
                | Q(description__icontains=query)
            )
            sections["packagings"] = {
                "count": pkg_qs.count(),
                "items": list(pkg_qs[:10]),
            }

        if can_search_documents:
            doc_qs = _scoped_documents_queryset(
                user, is_global, selected_country_code
            ).filter(
                Q(title__icontains=query)
                | Q(file__icontains=query)
                | Q(batch_number__icontains=query)
                | Q(product__name__icontains=query)
                | Q(package__name__icontains=query)
                | Q(package__code__icontains=query)
                | Q(doc_type__name__icontains=query)
                | Q(doc_type__code__icontains=query)
            )
            sections["documents"] = {
                "count": doc_qs.count(),
                "items": list(doc_qs[:10]),
            }

        if can_search_users:
            q_lower = query.lower()
            all_users = [
                u
                for u in _scoped_users_queryset(request, is_global, selected_country_code)
                if q_lower in u.email.lower()
                or q_lower in u.first_name.lower()
                or q_lower in u.last_name.lower()
                or q_lower in u.company_name.lower()
            ]
            for u in all_users:
                u.display_role = _user_display_role(u)
            sections["users"] = {
                "count": len(all_users),
                "items": all_users[:10],
            }

        if can_search_entities:
            ent_qs = LegalEntity.objects.order_by("name")
            if target_codes is not None:
                ent_qs = (
                    ent_qs.filter(countries__code__in=target_codes).distinct()
                    if target_codes
                    else LegalEntity.objects.none()
                )
            ent_qs = ent_qs.filter(Q(code__icontains=query) | Q(name__icontains=query))
            sections["entities"] = {
                "count": ent_qs.count(),
                "items": list(ent_qs[:10]),
            }

        if can_search_countries:
            ctry_qs = Country.objects.select_related("legal_entity").order_by("name")
            if target_codes is not None:
                ctry_qs = (
                    ctry_qs.filter(code__in=target_codes)
                    if target_codes
                    else Country.objects.none()
                )
            ctry_qs = ctry_qs.filter(
                Q(code__icontains=query)
                | Q(name__icontains=query)
                | Q(legal_entity__name__icontains=query)
            )
            sections["countries"] = {
                "count": ctry_qs.count(),
                "items": list(ctry_qs[:10]),
            }

    total_results = sum(s["count"] for s in sections.values())
    ctx.update(
        {
            "query": query,
            "sections": sections,
            "total_results": total_results,
            "has_searchable_access": any(
                [
                    can_search_products,
                    can_search_packaging,
                    can_search_documents,
                    can_search_users,
                    can_search_entities,
                    can_search_countries,
                ]
            ),
            "can_see_non_published_docs": (
                is_global
                or _can_review_documents(user)
                or _is_uploader_only_document_scope(user, is_global)
            ),
        }
    )
    return render(request, "portal/search_results.html", ctx)

def _resolve_portal_from_email():
    """Return configured sender email, preferring active OutgoingMailConfig over Django's default."""
    return resolve_portal_from_email()


def _send_portal_email(recipient_email, subject, message, html_message=None):
    """Send a portal notification email without blocking HTTP requests on slow SMTP."""
    send_portal_email(
        recipient_email,
        subject,
        message,
        html_message=html_message,
        async_dispatch=True,
    )


def _send_invitation_email(request, invited_user):
    """Generate a single-use invitation link and email it to the invited user."""
    uidb64 = urlsafe_base64_encode(force_bytes(invited_user.pk))
    token = invitation_token_generator.make_token(invited_user)
    invite_path = reverse("accept_invite", kwargs={"uidb64": uidb64, "token": token})
    invite_url = request.build_absolute_uri(invite_path)

    subject = "You are invited to CANNA LP Portal"
    message = (
        f"Hello,\n\n"
        f"You have been invited to join the CANNA LP Portal.\n"
        f"Complete your account setup using the link below:\n\n"
        f"{invite_url}\n\n"
        f"If you did not expect this invitation, please ignore this email."
    )
    _send_portal_email(invited_user.email, subject, message)
    return invite_url


def _send_approval_email(request, approved_user):
    """Send an approval confirmation email with the portal login URL."""
    login_url = request.build_absolute_uri(reverse("login"))
    recipient_name = (approved_user.first_name or "").strip()
    greeting = f"Hello {recipient_name}," if recipient_name else "Hello,"
    _send_portal_email(
        recipient_email=approved_user.email,
        subject="Your CANNA LP Portal account has been approved",
        message=(
            f"{greeting}\n\n"
            f"Your CANNA LP Portal account has been approved.\n"
            f"Try logging in using the link below:\n\n"
            f"{login_url}\n\n"
            f"If you have any questions, please contact your CANNA team."
        ),
    )


def _generate_temporary_password(length=14):
    """Generate a random strong temporary password avoiding visually ambiguous characters."""
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    symbols = "!@#$%^&*-_"
    all_chars = upper + lower + digits + symbols
    rng = secrets.SystemRandom()
    chars = [
        rng.choice(upper),
        rng.choice(lower),
        rng.choice(digits),
        rng.choice(symbols),
    ] + [rng.choice(all_chars) for _ in range(max(length - 4, 8))]
    rng.shuffle(chars)
    return "".join(chars)


def _send_internal_user_created_email(request, created_user, temporary_password):
    """Email login URL, temporary password, and My Profile reset caution to a new internal user."""
    login_url = request.build_absolute_uri(reverse("login"))
    recipient_name = (created_user.first_name or "").strip()
    greeting = f"Hello {recipient_name}," if recipient_name else "Hello,"
    _send_portal_email(
        recipient_email=created_user.email,
        subject="Your CANNA LP Portal internal account has been created",
        message=(
            f"{greeting}\n\n"
            f"A user account has been created for you on the CANNA LP Portal.\n\n"
            f"Login URL: {login_url}\n"
            f"Email: {created_user.email}\n"
            f"Temporary Password: {temporary_password}\n\n"
            f"Security Caution: Please sign in with this temporary password and change or "
            f"reset your password immediately under My Profile."
        ),
    )


def _resolve_default_invite_group():
    """Return configured General Settings Default User Role group, or fallback customer group."""
    cfg = PortalSettings.get_solo()
    if cfg.default_customer_group_id:
        return cfg.default_customer_group
    return Group.objects.filter(name__iexact="Customer (LP User)").first()


def _scoped_users_queryset(request, is_global, selected_country_code):
    """Return User queryset scoped to country access and role hierarchy visibility."""
    qs = User.objects.prefetch_related(
        "countries",
        "legal_entities",
        "groups__permissions__content_type",
        "user_permissions__content_type",
    ).order_by("-created_at")
    if not request.user.is_superuser:
        qs = qs.filter(is_superuser=False)
    if not is_global:
        qs = qs.exclude(
            Q(groups__name__iexact="Global Admin")
            | Q(
                user_permissions__codename="view_all_entities",
                user_permissions__content_type__app_label="portal",
            )
            | Q(
                groups__permissions__codename="view_all_entities",
                groups__permissions__content_type__app_label="portal",
            )
        )

    target_codes = _target_country_codes(request.user, is_global, selected_country_code)
    is_all_selected = (selected_country_code or "all").strip().lower() in ("", "all")
    if target_codes is not None:
        if not target_codes:
            return (
                qs.filter(created_by=request.user).distinct()
                if (not is_global and is_all_selected)
                else User.objects.none()
            )
        country_q = Q(countries__code__in=target_codes)
        if not is_global and is_all_selected:
            country_q |= Q(created_by=request.user)
        qs = qs.filter(country_q).distinct()
    return qs


def _assignable_countries_queryset(request, is_global):
    """Return countries the current user is permitted to assign."""
    return _user_assignable_countries(request.user, is_global=is_global)


def _build_users_context(
    request,
    status_tab="pending_approval",
    invite_form=None,
    create_form=None,
    open_modal="",
):
    """Build template context for the Users & Approvals page."""
    ctx = _shell_context(request, "users")
    is_global = ctx["is_global"]
    selected_country_code = ctx["selected_country_code"]
    search_query = request.GET.get("q", "").strip()

    all_scoped_users = list(_scoped_users_queryset(request, is_global, selected_country_code))
    if search_query:
        q_lower = search_query.lower()
        all_scoped_users = [
            u
            for u in all_scoped_users
            if q_lower in u.email.lower()
            or q_lower in u.first_name.lower()
            or q_lower in u.last_name.lower()
            or q_lower in u.company_name.lower()
        ]

    counts = {
        "pending_approval": 0,
        "invited": 0,
        "active": 0,
        "inactive": 0,
        "rejected": 0,
        "all": len(all_scoped_users),
    }
    default_invite_group = _resolve_default_invite_group()
    default_invite_role_id = default_invite_group.pk if default_invite_group else None

    for u in all_scoped_users:
        user_groups = list(u.groups.all())
        u.has_role_group = len(user_groups) > 0
        u.display_role = _user_display_role(u)
        u.is_global_scope = (
            u.is_superuser
            or any(
                p.codename == "view_all_entities"
                and p.content_type.app_label == "portal"
                for p in u.user_permissions.all()
            )
            or any(is_global_role_group(g) for g in user_groups)
        )
        u.is_customer_role = bool(
            default_invite_group and any(g.pk == default_invite_group.pk for g in user_groups)
        )
        u.is_invited = u.status == User.Status.PENDING_APPROVAL and not u.has_usable_password()
        u.perm_ids_csv = ",".join(str(p.pk) for p in u.user_permissions.all())
        if u.is_invited:
            counts["invited"] += 1
        elif u.status == User.Status.PENDING_APPROVAL:
            counts["pending_approval"] += 1
        elif u.status == User.Status.ACTIVE:
            counts["active"] += 1
        elif u.status == User.Status.INACTIVE:
            counts["inactive"] += 1
        elif u.status == User.Status.REJECTED:
            counts["rejected"] += 1

    if status_tab == "invited":
        filtered_users = [u for u in all_scoped_users if u.is_invited]
    elif status_tab == "pending_approval":
        filtered_users = [
            u
            for u in all_scoped_users
            if u.status == User.Status.PENDING_APPROVAL and not u.is_invited
        ]
    elif status_tab in ("active", "inactive", "rejected"):
        filtered_users = [u for u in all_scoped_users if u.status == status_tab]
    else:
        status_tab = "all"
        filtered_users = all_scoped_users

    assignable_countries = _assignable_countries_queryset(request, is_global)
    assignable_entities = (
        LegalEntity.objects.filter(countries__in=assignable_countries)
        .distinct()
        .order_by("name")
    )
    assignable_perms = _assignable_permissions_queryset(request.user)
    assignable_groups = _assignable_groups_queryset(request.user, assignable_perms)
    role_groups = list(assignable_groups)
    for grp in role_groups:
        grp.is_customer_role = is_customer_role_group(grp)
        grp.is_bu_role = is_bu_role_group(grp)
        grp.is_global_role = is_global_role_group(grp)
    internal_role_groups = [grp for grp in role_groups if not grp.is_customer_role]

    if invite_form is None:
        invite_form = InviteUserForm()
    invite_form.fields["country"].queryset = assignable_countries

    if create_form is None:
        create_form = CreateUserForm(role_queryset=assignable_groups)
    create_form.fields["countries"].queryset = assignable_countries
    create_form.fields["legal_entities"].queryset = assignable_entities

    selected_create_countries = set()
    if create_form.is_bound:
        raw_data = create_form.data
        if hasattr(raw_data, "getlist"):
            selected_create_countries = {v for v in raw_data.getlist("countries") if v}
        elif isinstance(raw_data, dict):
            raw_countries = raw_data.get("countries") or []
            if isinstance(raw_countries, str):
                selected_create_countries = {raw_countries} if raw_countries else set()
            else:
                selected_create_countries = {v for v in raw_countries if v}

    tabs = [
        {"id": "pending_approval", "label": "Pending approval", "count": counts["pending_approval"]},
        {"id": "invited", "label": "Invite sent", "count": counts["invited"]},
        {"id": "active", "label": "Active", "count": counts["active"]},
        {"id": "inactive", "label": "Inactive", "count": counts["inactive"]},
        {"id": "rejected", "label": "Rejected", "count": counts["rejected"]},
        {"id": "all", "label": "All", "count": counts["all"]},
    ]

    pending_missing_role = any(
        not u.has_role_group
        for u in filtered_users
        if u.status in (User.Status.PENDING_APPROVAL, User.Status.REJECTED) and not u.is_invited
    )

    last_invite = request.session.pop("last_invite_link", None)
    ctx.update(
        {
            "status_tab": status_tab,
            "tabs": tabs,
            "users_list": filtered_users,
            "pending_missing_role": pending_missing_role,
            "assignable_countries": assignable_countries,
            "assignable_entities": assignable_entities,
            "role_groups": role_groups,
            "internal_role_groups": internal_role_groups,
            "default_invite_group": default_invite_group,
            "default_invite_role_id": default_invite_role_id,
            "can_view_users_directory": (
                request.user.is_superuser
                or request.user.has_perm("portal.view_user")
                or request.user.has_perm("portal.approve_user")
            ),
            "selected_create_countries": selected_create_countries,
            "invite_form": invite_form,
            "create_form": create_form,
            "open_modal": open_modal,
            "last_invite": last_invite,
            "search_query": search_query,
            "selected_country_obj": (
                Country.objects.filter(code=selected_country_code).first()
                if selected_country_code != "all"
                else None
            ),
        }
    )
    return ctx


def _users_redirect(status_tab="pending_approval", country="all"):
    params = {"status": status_tab}
    if country and country != "all":
        params["country"] = country
    return redirect(f"{reverse('users')}?{urlencode(params)}")


def login_view(request):
    """Render and process email/password login."""
    if request.user.is_authenticated:
        return redirect(_default_landing_url_name(request.user))

    next_url = request.POST.get("next") or request.GET.get("next") or ""
    form = LoginForm(request, data=request.POST or None)

    if request.method == "POST" and form.is_valid():
        user = form.get_user()
        auth_login(request, user)
        if form.cleaned_data.get("remember_me"):
            request.session.set_expiry(settings.SESSION_COOKIE_AGE)
        else:
            request.session.set_expiry(0)
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return redirect(next_url)
        return redirect(_default_landing_url_name(user))

    return render(
        request,
        "portal/login.html",
        {"form": form, "next": next_url},
    )


def _resolve_invited_user(uidb64, token):
    """Validate an invitation uid/token pair and return the pending User or None."""
    if not uidb64 or not token:
        return None
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        invited_user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        return None

    if (
        invited_user.has_usable_password()
        or not invitation_token_generator.check_token(invited_user, token)
    ):
        return None
    return invited_user


def _render_customer_registration(request, invited_user=None, invalid_link=False):
    """Shared handler for invited customer onboarding and LP sign-up requests."""
    if request.user.is_authenticated:
        return redirect(_default_landing_url_name(request.user))

    if invalid_link:
        return render(
            request,
            "portal/signup.html",
            {"invalid_link": True, "submitted": False},
        )

    if invited_user is not None:
        first_country = invited_user.countries.first()
        initial = {
            "first_name": invited_user.first_name,
            "last_name": invited_user.last_name,
            "company_name": invited_user.company_name,
            "email": invited_user.email,
            "country": first_country.pk if first_country else "",
        }
    else:
        initial = {}
        if email := request.GET.get("email"):
            initial["email"] = email

    form = CustomerRegistrationForm(
        request.POST or None,
        initial=initial,
        invited_user=invited_user,
    )

    if request.method == "POST" and form.is_valid():
        created_user = form.save()
        return render(
            request,
            "portal/signup.html",
            {
                "form": CustomerRegistrationForm(),
                "submitted": True,
                "invalid_link": False,
                "created_user": created_user,
                "invited_user": invited_user,
            },
        )

    return render(
        request,
        "portal/signup.html",
        {
            "form": form,
            "submitted": False,
            "invalid_link": False,
            "invited_user": invited_user,
        },
    )


def signup_view(request):
    """Render and process customer registration (with optional invite query token)."""
    uidb64 = request.GET.get("uid", "")
    token = request.GET.get("token", "")
    if uidb64 or token:
        invited_user = _resolve_invited_user(uidb64, token)
        return _render_customer_registration(
            request,
            invited_user=invited_user,
            invalid_link=invited_user is None,
        )
    return _render_customer_registration(request)


def accept_invite_view(request, uidb64, token):
    """Invited customer registration page opened from the invitation email link."""
    invited_user = _resolve_invited_user(uidb64, token)
    return _render_customer_registration(
        request,
        invited_user=invited_user,
        invalid_link=invited_user is None,
    )


@require_POST
def logout_view(request):
    """Log out the current user and redirect to login."""
    auth_logout(request)
    return redirect(settings.LOGOUT_REDIRECT_URL)


def _is_eligible_for_password_reset(user):
    """Return True if an active account is allowed to reset its password."""
    return (
        user is not None
        and user.is_active
        and (user.is_superuser or user.status == User.Status.ACTIVE)
    )


def _resolve_password_reset_user(uidb64, token):
    """Decode uidb64 and validate an active user's password reset token."""
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User._default_manager.get(pk=uid)
    except (TypeError, ValueError, OverflowError, ValidationError, User.DoesNotExist):
        return None
    if not _is_eligible_for_password_reset(user):
        return None
    if not default_token_generator.check_token(user, token):
        return None
    return user


def _send_password_reset_email(request, user):
    """Send a password reset link using the configured portal mail backend."""
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    reset_url = request.build_absolute_uri(
        reverse("password_reset_confirm", kwargs={"uidb64": uid, "token": token})
    )
    recipient_name = user.first_name or user.email
    _send_portal_email(
        recipient_email=user.email,
        subject="Reset your CANNA LP Portal password",
        message=(
            f"Hello {recipient_name},\n\n"
            f"We received a request to reset your CANNA LP Portal password.\n"
            f"Open the link below to choose a new password:\n\n"
            f"{reset_url}\n\n"
            f"If you did not request this change, you can safely ignore this email."
        ),
    )


def password_reset_request_view(request):
    """Allow users to request a password reset email from the login page."""
    submitted = False
    if request.method == "POST":
        form = PasswordResetRequestForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data["email"]
            user = User.objects.filter(email__iexact=email, is_active=True).first()
            if _is_eligible_for_password_reset(user):
                _send_password_reset_email(request, user)
            submitted = True
    else:
        form = PasswordResetRequestForm()

    return render(
        request,
        "portal/password_reset.html",
        {"form": form, "submitted": submitted},
    )


def password_reset_confirm_view(request, uidb64, token):
    """Validate a password reset token and update the user's password."""
    user = _resolve_password_reset_user(uidb64, token)
    if user is None:
        return render(
            request,
            "portal/password_reset_confirm.html",
            {"invalid_link": True, "completed": False, "form": None},
        )

    if request.method == "POST":
        form = PasswordResetConfirmForm(user, request.POST)
        if form.is_valid():
            form.save()
            return render(
                request,
                "portal/password_reset_confirm.html",
                {"invalid_link": False, "completed": True, "form": None},
            )
    else:
        form = PasswordResetConfirmForm(user)

    return render(
        request,
        "portal/password_reset_confirm.html",
        {"invalid_link": False, "completed": False, "form": form},
    )


ACTIVITY_ACTION_CHOICES = [
    ("DOCUMENT_UPLOADED", "Document Uploaded"),
    ("DOCUMENT_UPDATED", "Document Updated"),
    ("DOCUMENT_PUBLISHED", "Document Published"),
    ("DOCUMENT_UNPUBLISHED", "Document Unpublished"),
    ("DOCUMENT_DELETED", "Document Deleted"),
    ("PRODUCT_CREATED", "Product Created"),
    ("PRODUCT_UPDATED", "Product Updated"),
    ("PRODUCT_UNPUBLISHED", "Product Unpublished"),
    ("CATEGORY_CREATED", "Category Created"),
    ("CATEGORY_UPDATED", "Category Updated"),
    ("PACKAGING_CREATED", "Packaging Created"),
    ("PACKAGING_UPDATED", "Packaging Updated"),
    ("BATCH_RELEASED", "Batch Released"),
    ("BATCH_QUARANTINED", "Batch Quarantined"),
    ("BATCH_PDF_UPLOADED", "Batch PDF Queued"),
    ("BATCH_QUEUE_FAILED", "Batch Queue Failed"),
    ("BATCH_QUEUE_ERROR", "Batch Queue Error"),
    ("LP_USER_INVITED", "LP User Invited"),
    ("REGISTRATION_RECEIVED", "Registration Received"),
    ("LP_USER_APPROVED", "LP User Approved"),
    ("LP_USER_REJECTED", "LP User Rejected"),
    ("USER_CREATED", "User Created"),
    ("USER_UPDATED", "User Updated"),
    ("USER_DEACTIVATED", "User Deactivated"),
    ("GENERAL_SETTINGS_UPDATED", "General Settings Updated"),
    ("EMAIL_CONFIG_UPDATED", "Email Configuration Updated"),
    ("CRON_SCHEDULE_UPDATED", "Cron Schedule Updated"),
    ("CRON_SCHEDULE_TRIGGERED", "Cron Job Run Triggered"),
    ("CRON_SCHEDULE_DELETED", "Cron Schedule Deleted"),
    ("CRON_QUEUE_CLEARED", "Cron Queue Cleared"),
]
_ACTIVITY_ACTION_LABELS = dict(ACTIVITY_ACTION_CHOICES)


def _record_activity_event(
    actor, action, details, countries=None, document_id=None
):
    """Persist an immutable activity log entry with optional document and country scope."""
    event = ActivityEvent.objects.create(
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        action=action,
        details=details,
        document_id=document_id,
    )
    if countries:
        event.countries.set(countries)
    return event


def _document_activity_countries(doc, fallback_actor=None):
    """Resolve Country objects associated with a regulatory Document."""
    if doc.country_id and doc.country:
        return [doc.country]
    if doc.product_id and doc.product:
        return list(doc.product.countries.all())
    if doc.package_id and doc.package:
        return list(doc.package.countries.all())
    if doc.created_by_id and doc.created_by:
        countries = list(doc.created_by.countries.all())
        if countries:
            return countries
    if fallback_actor is not None and getattr(fallback_actor, "is_authenticated", False):
        return list(fallback_actor.countries.all())
    return []


def _document_country_suffix(doc):
    return f" for {doc.country.name} ({doc.country.code})" if doc.country else ""


def _ensure_legacy_document_activity(doc):
    """
    Backfill upload/publish audit events for legacy Documents before appending
    new edit/status events so prior history is never lost.
    """
    if ActivityEvent.objects.filter(document_id=doc.pk).exists():
        return
    doc_countries = _document_activity_countries(doc)
    country_suffix = _document_country_suffix(doc)
    upload_actor = doc.created_by or doc.updated_by
    upload_event = _record_activity_event(
        upload_actor,
        "DOCUMENT_UPLOADED",
        f"Uploaded '{doc.title}' ({doc.doc_type_id}){country_suffix} — Not Published",
        countries=doc_countries,
        document_id=doc.pk,
    )
    ActivityEvent.objects.filter(pk=upload_event.pk).update(created_at=doc.created_at)

    if doc.status == Document.Status.PUBLISHED:
        pub_actor = doc.reviewed_by or doc.updated_by or doc.created_by
        pub_event = _record_activity_event(
            pub_actor,
            "DOCUMENT_PUBLISHED",
            f"Published '{doc.title}' ({doc.doc_type_id}){country_suffix}",
            countries=doc_countries,
            document_id=doc.pk,
        )
        ActivityEvent.objects.filter(pk=pub_event.pk).update(
            created_at=doc.published_at or doc.updated_at
        )
    elif doc.status == Document.Status.UNPUBLISHED and doc.reviewed_by is not None:
        unpub_actor = doc.reviewed_by or doc.updated_by or doc.created_by
        unpub_event = _record_activity_event(
            unpub_actor,
            "DOCUMENT_UNPUBLISHED",
            f"Unpublished '{doc.title}' ({doc.doc_type_id}){country_suffix}",
            countries=doc_countries,
            document_id=doc.pk,
        )
        ActivityEvent.objects.filter(pk=unpub_event.pk).update(created_at=doc.updated_at)


def _format_event_countries(countries, allowed_codes=None):
    """Return deduplicated comma-separated Country labels within allowed scope."""
    names = []
    seen = set()
    for c in countries:
        if c is None or c.code in seen:
            continue
        if allowed_codes is not None and c.code not in allowed_codes:
            continue
        seen.add(c.code)
        names.append(f"{c.name} ({c.code})")
    return ", ".join(names) if names else "Global"


def _actor_identity(actor):
    """Return (display_name, email) for an AuditModel user reference."""
    if actor is None:
        return "System", ""
    return actor.get_full_name() or actor.email, actor.email


def _is_initial_create(obj):
    return abs((obj.updated_at - obj.created_at).total_seconds()) < 2


def _collect_activity_events(user, is_global, selected_country_code, per_source_limit=None):
    """
    Collect and sort audit trail events across core domain tables.

    - Global Admin / Superuser: scoped by optional Country Workspace switcher.
    - Non-admin roles: strictly filtered per user (only actions attributed to ``user``)
      within their assigned operating countries.
    """
    is_admin_viewer = user.is_superuser or is_global
    target_country_codes = _target_country_codes(user, is_global, selected_country_code)
    if target_country_codes is not None and not target_country_codes:
        return []

    allowed_codes_set = (
        set(target_country_codes) if target_country_codes is not None else None
    )

    act_docs = (
        Document.objects.select_related(
            "doc_type",
            "country",
            "product",
            "package",
            "created_by",
            "updated_by",
            "reviewed_by",
        )
        .prefetch_related(
            "product__countries",
            "package__countries",
            "created_by__countries",
        )
        .order_by("-updated_at")
    )
    act_batches = (
        Batch.objects.select_related("product", "doc_type", "created_by", "updated_by")
        .prefetch_related("product__countries")
        .order_by("-updated_at")
    )
    act_queue = (
        BatchUploadQueue.objects.select_related(
            "matched_product", "doc_type", "created_by", "updated_by"
        )
        .prefetch_related("matched_product__countries", "created_by__countries")
        .order_by("-updated_at")
    )
    act_users = (
        User.objects.select_related("created_by", "updated_by", "approved_by", "rejected_by")
        .prefetch_related("countries")
        .order_by("-updated_at")
    )
    act_products = (
        Product.objects.select_related("category", "created_by", "updated_by")
        .prefetch_related("countries")
        .order_by("-updated_at")
    )
    act_categories = (
        ProductCategory.objects.select_related("created_by", "updated_by")
        .prefetch_related("countries")
        .order_by("-updated_at")
    )
    act_packaging = (
        ProductPackaging.objects.select_related("created_by", "updated_by")
        .prefetch_related("countries")
        .order_by("-updated_at")
    )
    act_system_events = (
        ActivityEvent.objects.select_related("actor")
        .prefetch_related("countries")
        .order_by("-created_at")
    )
    if target_country_codes is not None:
        if is_admin_viewer:
            act_system_events = act_system_events.filter(
                countries__code__in=target_country_codes
            ).distinct()
        else:
            act_system_events = act_system_events.filter(
                Q(actor=user)
                & (
                    Q(countries__code__in=target_country_codes)
                    | Q(countries__isnull=True)
                )
            ).distinct()
    elif not is_admin_viewer:
        act_system_events = act_system_events.filter(actor=user)

    tracked_doc_ids = set(
        ActivityEvent.objects.filter(document_id__isnull=False).values_list(
            "document_id", flat=True
        )
    )
    if tracked_doc_ids:
        act_docs = act_docs.exclude(pk__in=tracked_doc_ids)

    if target_country_codes is not None:
        act_docs = act_docs.filter(
            Q(country_id__in=target_country_codes)
            | Q(country__isnull=True, product__countries__code__in=target_country_codes)
            | Q(
                country__isnull=True,
                product__isnull=True,
                package__countries__code__in=target_country_codes,
            )
            | Q(
                country__isnull=True,
                product__isnull=True,
                package__isnull=True,
                created_by__countries__code__in=target_country_codes,
            )
        ).distinct()
        act_batches = act_batches.filter(
            product__countries__code__in=target_country_codes
        ).distinct()
        act_queue = act_queue.filter(
            Q(matched_product__countries__code__in=target_country_codes)
            | Q(
                matched_product__isnull=True,
                created_by__countries__code__in=target_country_codes,
            )
        ).distinct()
        act_users = act_users.filter(
            countries__code__in=target_country_codes
        ).distinct()
        act_products = act_products.filter(
            countries__code__in=target_country_codes
        ).distinct()
        act_categories = act_categories.filter(
            countries__code__in=target_country_codes
        ).distinct()
        act_packaging = act_packaging.filter(
            countries__code__in=target_country_codes
        ).distinct()

    if not is_admin_viewer:
        act_docs = act_docs.filter(
            Q(created_by=user) | Q(updated_by=user) | Q(reviewed_by=user)
        )
        act_batches = act_batches.filter(Q(created_by=user) | Q(updated_by=user))
        act_queue = act_queue.filter(Q(created_by=user) | Q(updated_by=user))
        act_users = act_users.filter(
            Q(pk=user.pk)
            | Q(created_by=user)
            | Q(updated_by=user)
            | Q(approved_by=user)
            | Q(rejected_by=user)
        )
        act_products = act_products.filter(Q(created_by=user) | Q(updated_by=user))
        act_categories = act_categories.filter(Q(created_by=user) | Q(updated_by=user))
        act_packaging = act_packaging.filter(Q(created_by=user) | Q(updated_by=user))

    if per_source_limit is not None:
        act_docs = act_docs[:per_source_limit]
        act_batches = act_batches[:per_source_limit]
        act_queue = act_queue[:per_source_limit]
        act_users = act_users[:per_source_limit]
        act_products = act_products[:per_source_limit]
        act_categories = act_categories[:per_source_limit]
        act_packaging = act_packaging[:per_source_limit]
        act_system_events = act_system_events[:per_source_limit]

    events = []

    def _append_event(timestamp, actor, action, country_names, details):
        user_name, actor_email = _actor_identity(actor)
        events.append(
            {
                "timestamp": timestamp,
                "actor_id": actor.pk if actor is not None else None,
                "user_name": user_name,
                "actor_email": actor_email,
                "action": action,
                "action_label": _ACTIVITY_ACTION_LABELS.get(action, action),
                "country_names": country_names,
                "details": details,
            }
        )

    for doc in act_docs:
        doc_countries = []
        if doc.country:
            doc_countries.append(doc.country)
        elif doc.product:
            doc_countries.extend(doc.product.countries.all())
        elif doc.package:
            doc_countries.extend(doc.package.countries.all())
        elif doc.created_by:
            doc_countries.extend(doc.created_by.countries.all())

        country_suffix = f" for {doc.country.name} ({doc.country.code})" if doc.country else ""
        if doc.status == Document.Status.PUBLISHED:
            action = "DOCUMENT_PUBLISHED"
            actor = doc.reviewed_by or doc.updated_by or doc.created_by
            ts = doc.published_at or doc.updated_at
            details = f"Published '{doc.title}' ({doc.doc_type_id}){country_suffix}"
        elif doc.status == Document.Status.UNPUBLISHED and doc.reviewed_by is not None:
            action = "DOCUMENT_UNPUBLISHED"
            actor = doc.reviewed_by or doc.updated_by or doc.created_by
            ts = doc.updated_at
            details = f"Unpublished '{doc.title}' ({doc.doc_type_id}){country_suffix}"
        else:
            is_new = _is_initial_create(doc)
            action = "DOCUMENT_UPLOADED" if is_new else "DOCUMENT_UPDATED"
            actor = doc.updated_by or doc.created_by
            ts = doc.updated_at
            verb = "Uploaded" if is_new else "Updated"
            details = f"{verb} '{doc.title}' ({doc.doc_type_id}){country_suffix} — Not Published"

        _append_event(
            ts,
            actor,
            action,
            _format_event_countries(doc_countries, allowed_codes_set),
            details,
        )

    for batch in act_batches:
        action = (
            "BATCH_RELEASED"
            if batch.status == Batch.Status.RELEASED
            else "BATCH_QUARANTINED"
        )
        _append_event(
            batch.updated_at,
            batch.updated_by or batch.created_by,
            action,
            _format_event_countries(batch.product.countries.all(), allowed_codes_set),
            f"Batch {batch.batch_number} ({batch.product.name}) — {batch.get_status_display()}",
        )

    for item in act_queue:
        q_countries = (
            list(item.matched_product.countries.all())
            if item.matched_product
            else (list(item.created_by.countries.all()) if item.created_by else [])
        )
        if item.status == BatchUploadQueue.Status.ERROR:
            action = "BATCH_QUEUE_ERROR"
        elif item.status == BatchUploadQueue.Status.FAILED:
            action = "BATCH_QUEUE_FAILED"
        else:
            action = "BATCH_PDF_UPLOADED"
        _append_event(
            item.updated_at,
            item.updated_by or item.created_by,
            action,
            _format_event_countries(q_countries, allowed_codes_set),
            f"Batch queue file '{item.filename}' — {item.get_status_display()}",
        )

    for u in act_users:
        u_countries = list(u.countries.all())
        if u.status == User.Status.PENDING_APPROVAL:
            if not u.has_usable_password():
                action = "LP_USER_INVITED"
                actor = u.created_by or u
                ts = u.created_at
                details = f"Invited {u.email} to complete registration"
            else:
                action = "REGISTRATION_RECEIVED"
                actor = u.updated_by or u
                ts = u.updated_at
                details = f"Registration received from {u.email} awaiting review"
        elif u.status == User.Status.REJECTED:
            action = "LP_USER_REJECTED"
            actor = u.rejected_by or u.updated_by or u
            ts = u.rejected_at or u.updated_at
            reason = " ".join((u.rejection_reason or "").split())
            details = (
                f"Rejected registration for {u.email} — Reason: {reason}"
                if reason
                else f"Rejected registration for {u.email}"
            )
        elif u.status == User.Status.INACTIVE:
            action = "USER_DEACTIVATED"
            actor = u.updated_by or u
            ts = u.updated_at
            details = f"Deactivated account {u.email}"
        else:
            if u.approved_by:
                action = "LP_USER_APPROVED"
                actor = u.approved_by
                ts = u.approved_at or u.updated_at
                details = f"Approved and activated {u.email}"
            else:
                is_new = _is_initial_create(u)
                action = "USER_CREATED" if is_new else "USER_UPDATED"
                actor = u.updated_by or u.created_by or u
                ts = u.updated_at
                details = f"Account {u.email} — {u.get_status_display()}"

        _append_event(
            ts,
            actor,
            action,
            _format_event_countries(u_countries, allowed_codes_set),
            details,
        )

    for prod in act_products:
        if not prod.is_active:
            action = "PRODUCT_UNPUBLISHED"
            state_txt = "Unpublished"
        elif _is_initial_create(prod):
            action = "PRODUCT_CREATED"
            state_txt = "Created"
        else:
            action = "PRODUCT_UPDATED"
            state_txt = "Updated"
        _append_event(
            prod.updated_at,
            prod.updated_by or prod.created_by,
            action,
            _format_event_countries(prod.countries.all(), allowed_codes_set),
            f"Product '{prod}' — {state_txt}",
        )

    for cat in act_categories:
        is_new = _is_initial_create(cat)
        _append_event(
            cat.updated_at,
            cat.updated_by or cat.created_by,
            "CATEGORY_CREATED" if is_new else "CATEGORY_UPDATED",
            _format_event_countries(cat.countries.all(), allowed_codes_set),
            f"Category '{cat.name}' ({cat.code}) — {'Created' if is_new else 'Updated'}",
        )

    for pkg in act_packaging:
        is_new = _is_initial_create(pkg)
        _append_event(
            pkg.updated_at,
            pkg.updated_by or pkg.created_by,
            "PACKAGING_CREATED" if is_new else "PACKAGING_UPDATED",
            _format_event_countries(pkg.countries.all(), allowed_codes_set),
            f"Packaging '{pkg.name}' ({pkg.code}) — {'Created' if is_new else 'Updated'}",
        )

    for ev in act_system_events:
        ev_countries = list(ev.countries.all())
        _append_event(
            ev.created_at,
            ev.actor,
            ev.action,
            _format_event_countries(ev_countries, allowed_codes_set)
            if ev_countries
            else "Global",
            ev.details,
        )

    if not is_admin_viewer:
        events = [e for e in events if e["actor_id"] == user.pk]

    events.sort(key=lambda item: item["timestamp"], reverse=True)
    return events


@login_required
@never_cache
def dashboard_view(request):
    """Render the operational compliance dashboard using permission-based RBAC."""
    user = request.user
    if not _can_view_dashboard(user):
        return redirect(_default_landing_url_name(user))
    ctx = _shell_context(request, "dashboard")
    is_global = ctx["is_global"]
    selected_country_code = ctx["selected_country_code"]
    search_query = request.GET.get("q", "").strip()

    can_review_approvals = user.has_perm("portal.approve_user")
    can_view_activity = user.has_perm("portal.view_activity_log")
    can_view_batch_queue = user.has_perm("portal.view_batchuploadqueue")
    show_customer_overview = _is_customer_user(user) or (
        not (
            can_review_approvals
            or can_view_activity
            or can_view_batch_queue
            or user.has_perm("portal.add_document")
            or user.has_perm("portal.add_batchuploadqueue")
        )
        and (
            ctx["can_view_products"]
            or ctx["can_view_documents"]
            or ctx["can_view_batches"]
        )
    )
    show_dashboard_activity = can_view_activity or (
        not show_customer_overview
        and (
            user.has_perm("portal.add_document")
            or user.has_perm("portal.add_batchuploadqueue")
        )
    )

    target_codes = _target_country_codes(user, is_global, selected_country_code)

    pending_approvals = User.objects.none()
    if can_review_approvals:
        pending_qs = (
            User.objects.filter(status=User.Status.PENDING_APPROVAL)
            .prefetch_related("countries", "legal_entities")
            .order_by("-created_at")
        )
        if target_codes is not None:
            pending_qs = (
                pending_qs.filter(countries__code__in=target_codes)
                if target_codes
                else User.objects.none()
            )
        if search_query:
            pending_qs = pending_qs.filter(
                Q(email__icontains=search_query)
                | Q(company_name__icontains=search_query)
                | Q(first_name__icontains=search_query)
                | Q(last_name__icontains=search_query)
            )
        pending_approvals = pending_qs.distinct()[:10]

    unpublished_docs_count = 0
    if user.has_perm("portal.view_document"):
        unpublished_docs_count = (
            _scoped_documents_queryset(user, is_global, selected_country_code)
            .exclude(status=Document.Status.PUBLISHED)
            .count()
        )

    recent_batch_queue = BatchUploadQueue.objects.none()
    if can_view_batch_queue:
        queue_qs = _scoped_batch_queue_queryset(user, is_global, selected_country_code)
        if search_query:
            queue_qs = queue_qs.filter(
                Q(filename__icontains=search_query)
                | Q(extracted_batch_number__icontains=search_query)
                | Q(matched_product__name__icontains=search_query)
            )
        recent_batch_queue = queue_qs[:8]

    recent_activity = []
    if show_dashboard_activity:
        recent_activity = _collect_activity_events(
            user, is_global, selected_country_code, per_source_limit=8
        )[:8]

    can_view_products = ctx["can_view_products"]
    can_view_documents = ctx["can_view_documents"]
    can_view_batches = ctx["can_view_batches"]

    customer_products_count = 0
    customer_documents_count = 0
    recent_published_docs = Document.objects.none()

    if can_view_products:
        customer_products_count = _scoped_products_queryset(
            user, is_global, selected_country_code
        ).count()
    if can_view_documents:
        scoped_docs = _scoped_documents_queryset(
            user, is_global, selected_country_code
        ).order_by("-published_at", "-created_at")
        customer_documents_count = scoped_docs.count()
        recent_published_docs = scoped_docs[:6]

    ctx.update(
        {
            "can_review_approvals": can_review_approvals,
            "can_view_activity": can_view_activity,
            "show_dashboard_activity": show_dashboard_activity,
            "can_view_batch_queue": can_view_batch_queue,
            "pending_approvals": pending_approvals,
            "unpublished_docs_count": unpublished_docs_count,
            "recent_batch_queue": recent_batch_queue,
            "recent_activity": recent_activity,
            "customer_products_count": customer_products_count,
            "customer_documents_count": customer_documents_count,
            "recent_published_docs": recent_published_docs,
            "is_uploader_only": _is_uploader_only_document_scope(user, is_global),
            "is_queue_uploader_only": _is_uploader_only_queue_scope(user, is_global),
            "show_customer_overview": show_customer_overview,
        }
    )
    return render(request, "portal/dashboard.html", ctx)


home_view = dashboard_view


_ACTIVITY_PAGE_SIZE = 20


@login_required
@permission_required("portal.view_activity_log", raise_exception=True)
def activity_log_view(request):
    """Dedicated filterable, paginated Activity Log scoped by role and operating Countries."""
    ctx = _shell_context(request, "activity")
    is_global = ctx["is_global"]
    is_activity_admin = request.user.is_superuser or is_global
    selected_country_code = ctx["selected_country_code"]

    available_countries = _user_assignable_countries(request.user, is_global=is_global)

    events = _collect_activity_events(
        request.user,
        is_global,
        selected_country_code,
    )

    search_query = request.GET.get("q", "").strip()
    selected_action = request.GET.get("action", "").strip() if is_activity_admin else ""
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()
    date_from = parse_date(date_from_raw) if date_from_raw else None
    date_to = parse_date(date_to_raw) if date_to_raw else None
    if date_from is not None and date_to is not None and date_from > date_to:
        date_from, date_to = date_to, date_from
        date_from_raw, date_to_raw = date_to_raw, date_from_raw

    recorded_actions = {e["action"] for e in events}
    action_choices = [
        (code, label)
        for code, label in ACTIVITY_ACTION_CHOICES
        if code in recorded_actions or (selected_action and code == selected_action)
    ]

    if selected_action:
        events = [e for e in events if e["action"] == selected_action]

    if date_from is not None:
        events = [
            e for e in events if timezone.localtime(e["timestamp"]).date() >= date_from
        ]
    if date_to is not None:
        events = [
            e for e in events if timezone.localtime(e["timestamp"]).date() <= date_to
        ]

    if search_query:
        q_lower = search_query.lower()
        events = [
            e
            for e in events
            if q_lower in e["user_name"].lower()
            or q_lower in e["actor_email"].lower()
            or q_lower in e["action"].lower()
            or q_lower in e["action_label"].lower()
            or q_lower in e["country_names"].lower()
            or q_lower in e["details"].lower()
        ]

    paginator = Paginator(events, _ACTIVITY_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    query_params = request.GET.copy()
    query_params.pop("page", None)
    if not is_activity_admin:
        query_params.pop("action", None)
    pagination_query = query_params.urlencode()

    ctx.update(
        {
            "is_activity_admin": is_activity_admin,
            "page_obj": page_obj,
            "activity_entries": page_obj.object_list,
            "total_events": paginator.count,
            "available_countries": available_countries,
            "action_choices": action_choices,
            "selected_action": selected_action,
            "search_query": search_query,
            "date_from": date_from_raw,
            "date_to": date_to_raw,
            "pagination_query": pagination_query,
            "has_active_filters": bool(
                search_query
                or date_from_raw
                or date_to_raw
                or (is_activity_admin and (selected_action or selected_country_code != "all"))
            ),
        }
    )
    return render(request, "portal/activity_log.html", ctx)


@login_required
def users_view(request):
    """Render Users & Approvals management page."""
    if not _can_access_users_page(request.user):
        raise PermissionDenied
    status_tab = request.GET.get("status", "pending_approval")
    return render(
        request,
        "portal/users.html",
        _build_users_context(request, status_tab=status_tab),
    )


def _default_invite_role_id(role_groups):
    """Return configured General Settings Default Customer Group ID when assignable."""
    default_id = (
        PortalSettings.objects.filter(pk=PortalSettings.SINGLETON_PK)
        .values_list("default_customer_group_id", flat=True)
        .first()
    )
    if default_id and any(g.pk == default_id for g in role_groups):
        return default_id
    return None


@login_required
@require_POST
@permission_required("portal.invite_user", raise_exception=True)
def invite_user_view(request):
    """Invite an LP user via email with pre-selected Default Customer Group; sends onboarding link."""
    is_global = _is_global_scope(request.user)
    form = InviteUserForm(request.POST)
    form.fields["country"].queryset = _assignable_countries_queryset(request, is_global)

    if not form.is_valid():
        return render(
            request,
            "portal/users.html",
            _build_users_context(
                request,
                status_tab=request.POST.get("status_tab", "pending_approval"),
                invite_form=form,
                open_modal="invite",
            ),
        )

    invited_user = User(
        email=form.cleaned_data["email"],
        first_name=form.cleaned_data.get("first_name", "").strip(),
        last_name=form.cleaned_data.get("last_name", "").strip(),
        phone=form.cleaned_data.get("phone", "").strip(),
        status=User.Status.PENDING_APPROVAL,
        is_active=True,
        is_staff=False,
        is_superuser=False,
        created_by=request.user,
        updated_by=request.user,
    )
    invited_user.set_unusable_password()
    invited_user.save()

    selected_group = _resolve_default_invite_group()
    if selected_group is not None:
        invited_user.groups.add(selected_group)
        _sync_group_permissions_to_user(
            invited_user,
            selected_group,
            selected_group.permissions.all(),
            True,
        )

    country = form.cleaned_data.get("country")
    if country:
        invited_user.countries.set([country])

    invite_url = _send_invitation_email(request, invited_user)
    request.session["last_invite_link"] = {
        "email": invited_user.email,
        "url": invite_url,
    }
    posted_country = (request.POST.get("country") or "all").strip()
    redirect_country = (
        posted_country
        if posted_country == "all" or (country and country.code.upper() == posted_country.upper())
        else "all"
    )
    messages.success(request, f"Invitation sent to {invited_user.email}.")
    return _users_redirect("invited", redirect_country)


@login_required
@require_POST
@permission_required("portal.add_user", raise_exception=True)
def create_user_view(request):
    """Create an internal portal user, generating and emailing a random temporary password."""
    is_global = _is_global_scope(request.user)
    assignable_perms = _assignable_permissions_queryset(request.user)
    assignable_groups = _assignable_groups_queryset(request.user, assignable_perms)

    form = CreateUserForm(
        request.POST,
        role_queryset=assignable_groups,
    )
    assignable_countries = _assignable_countries_queryset(request, is_global)
    form.fields["countries"].queryset = assignable_countries
    form.fields["legal_entities"].queryset = (
        LegalEntity.objects.filter(countries__in=assignable_countries)
        .distinct()
        .order_by("name")
    )

    if not form.is_valid():
        return render(
            request,
            "portal/users.html",
            _build_users_context(
                request,
                status_tab=request.POST.get("status_tab", "pending_approval"),
                create_form=form,
                open_modal="create",
            ),
        )

    group = form.cleaned_data.get("role")
    temporary_password = _generate_temporary_password()
    new_user = User.objects.create_user(
        email=form.cleaned_data["email"],
        password=temporary_password,
        first_name=form.cleaned_data.get("first_name", "").strip(),
        last_name=form.cleaned_data.get("last_name", "").strip(),
        company_name=form.cleaned_data["company_name"],
        phone=form.cleaned_data.get("phone", "").strip(),
        status=User.Status.ACTIVE,
        is_active=True,
        is_staff=False,
        is_superuser=False,
        created_by=request.user,
        updated_by=request.user,
        approved_by=request.user,
        approved_at=timezone.now(),
    )
    if group:
        new_user.groups.add(group)
        _sync_group_permissions_to_user(
            new_user,
            group,
            assignable_perms,
            request.user.is_superuser,
        )

    countries = None if is_global_role_group(group) else form.cleaned_data.get("countries")
    if countries:
        new_user.countries.set(countries)

    _send_internal_user_created_email(request, new_user, temporary_password)

    posted_country = (request.POST.get("country") or "all").strip()
    assigned_codes = {c.code.upper() for c in countries} if countries else set()
    redirect_country = (
        posted_country
        if posted_country == "all" or posted_country.upper() in assigned_codes
        else "all"
    )
    messages.success(
        request,
        f"Created internal user {new_user.email} and emailed login details.",
    )
    return _users_redirect("active", redirect_country)


def _set_managed_user_permissions(target, selected_perms, assignable_perms, is_superuser):
    """Apply manageable permissions to target while preserving non-manageable ones."""
    if is_superuser:
        target.user_permissions.set(selected_perms)
        return
    non_manageable_perms = target.user_permissions.exclude(
        pk__in=assignable_perms.values_list("pk", flat=True)
    )
    target.user_permissions.set(list(selected_perms) + list(non_manageable_perms))


def _sync_group_permissions_to_user(target, group, assignable_perms, is_superuser):
    """Sync manageable permissions from a Role Template Group into user_permissions."""
    group_perms = (
        group.permissions.all()
        if is_superuser
        else group.permissions.filter(pk__in=assignable_perms.values_list("pk", flat=True))
    )
    _set_managed_user_permissions(target, group_perms, assignable_perms, is_superuser)


@login_required
@require_POST
@permission_required("portal.change_user", raise_exception=True)
def user_edit_view(request, user_id):
    """Update a user's contact details, Role Template, and countries."""
    is_global = _is_global_scope(request.user)
    scoped = _scoped_users_queryset(request, is_global, "all")
    target = get_object_or_404(scoped, pk=user_id)

    can_edit_target_perms = request.user.is_superuser or target.pk != request.user.pk
    previous_group = target.groups.first()
    group_to_assign = None
    if can_edit_target_perms and "role" in request.POST:
        assignable_perms = _assignable_permissions_queryset(request.user)
        assignable_groups = _assignable_groups_queryset(request.user, assignable_perms)
        role_id = request.POST.get("role", "").strip()
        group_to_assign = assignable_groups.filter(pk=role_id).first() if role_id else None
        if group_to_assign is None:
            messages.error(
                request,
                "Role Template (Group) is mandatory. Please select a role template.",
            )
            return _users_redirect(
                request.POST.get("status_tab", "pending_approval"),
                request.POST.get("country", "all"),
            )

    selected_codes = [c for c in request.POST.getlist("countries") if c]
    assignable_countries = _assignable_countries_queryset(request, is_global)
    effective_group = group_to_assign or target.groups.first()
    if is_global_role_group(effective_group):
        allowed_countries = Country.objects.none()
    elif not selected_codes and is_bu_role_group(effective_group):
        selected_entity_ids = request.POST.getlist("legal_entities")
        if selected_entity_ids:
            allowed_countries = assignable_countries.filter(
                legal_entity_id__in=selected_entity_ids
            ).distinct()
        else:
            allowed_countries = Country.objects.none()
    else:
        allowed_countries = assignable_countries.filter(pk__in=selected_codes)

    if effective_group and is_customer_role_group(effective_group) and allowed_countries.count() > 1:
        messages.error(
            request,
            "Customer (LP User) accounts can only be assigned to a single country.",
        )
        return _users_redirect(
            request.POST.get("status_tab", "pending_approval"),
            request.POST.get("country", "all"),
        )

    target.first_name = request.POST.get("first_name", "").strip()
    target.last_name = request.POST.get("last_name", "").strip()
    target.phone = request.POST.get("phone", "").strip()
    target.updated_by = request.user
    target.save()

    if can_edit_target_perms:
        assignable_perms = _assignable_permissions_queryset(request.user)
        if group_to_assign is not None:
            target.groups.set([group_to_assign])

        if "permissions_submitted" in request.POST:
            selected_perm_ids = request.POST.getlist("permissions")
            allowed_selected_perms = assignable_perms.filter(pk__in=selected_perm_ids)
            _set_managed_user_permissions(
                target,
                allowed_selected_perms,
                assignable_perms,
                request.user.is_superuser,
            )
        elif group_to_assign is not None and (
            group_to_assign != previous_group or not target.user_permissions.exists()
        ):
            _sync_group_permissions_to_user(
                target,
                group_to_assign,
                assignable_perms,
                request.user.is_superuser,
            )

    target.countries.set(allowed_countries)

    messages.success(request, f"Updated {target.email}.")
    return _users_redirect(
        request.POST.get("status_tab", "pending_approval"),
        request.POST.get("country", "all"),
    )


def _activate_approved_user(request, target, actor):
    """Activate an approved user, apply fallback permissions if needed, and email login info."""
    was_already_active = target.status == User.Status.ACTIVE and target.is_active
    target.status = User.Status.ACTIVE
    target.is_active = True
    target.approved_by = actor
    target.approved_at = timezone.now()
    target.updated_by = actor
    target.save()

    if not target.user_permissions.exists():
        default_perms = Permission.objects.filter(
            content_type__app_label="portal",
            codename__in=_DEFAULT_CUSTOMER_PERM_CODENAMES,
        )
        target.user_permissions.add(*default_perms)

    if not was_already_active:
        _send_approval_email(request, target)


@login_required
@require_POST
@permission_required("portal.approve_user", raise_exception=True)
def user_approve_view(request, user_id):
    """Approve and activate a pending or rejected user."""
    is_global = _is_global_scope(request.user)
    target = get_object_or_404(_scoped_users_queryset(request, is_global, "all"), pk=user_id)
    if not target.groups.exists():
        messages.error(
            request,
            f"Please open Edit first and select a mandatory Role Template before approving {target.email}.",
        )
        return _users_redirect(
            request.POST.get("status_tab", "pending_approval"),
            request.POST.get("country", "all"),
        )
    _activate_approved_user(request, target, request.user)

    messages.success(request, f"Approved and activated {target.email}.")
    return _users_redirect(
        request.POST.get("status_tab", "pending_approval"),
        request.POST.get("country", "all"),
    )


@login_required
@require_POST
@permission_required("portal.approve_user", raise_exception=True)
def user_reject_view(request, user_id):
    """Reject a pending user with an optional reason."""
    is_global = _is_global_scope(request.user)
    target = get_object_or_404(_scoped_users_queryset(request, is_global, "all"), pk=user_id)
    target.status = User.Status.REJECTED
    target.rejection_reason = request.POST.get("rejection_reason", "").strip()
    target.rejected_by = request.user
    target.rejected_at = timezone.now()
    target.updated_by = request.user
    target.save()
    messages.success(request, f"Rejected {target.email}.")
    return _users_redirect(
        request.POST.get("status_tab", "pending_approval"),
        request.POST.get("country", "all"),
    )


@login_required
@require_POST
@permission_required("portal.change_user", raise_exception=True)
def user_toggle_status_view(request, user_id):
    """Activate or deactivate a user account (sending approval email when activating rejected users)."""
    is_global = _is_global_scope(request.user)
    target = get_object_or_404(_scoped_users_queryset(request, is_global, "all"), pk=user_id)
    if target.pk == request.user.pk:
        messages.error(request, "You cannot deactivate your own account.")
    elif target.status == User.Status.ACTIVE:
        target.status = User.Status.INACTIVE
        target.is_active = False
        target.updated_by = request.user
        target.save()
        messages.success(request, f"Deactivated {target.email}.")
    elif target.status == User.Status.REJECTED:
        if not target.groups.exists():
            messages.error(
                request,
                f"Please open Edit first and select a mandatory Role Template before activating {target.email}.",
            )
            return _users_redirect(
                request.POST.get("status_tab", "rejected"),
                request.POST.get("country", "all"),
            )
        _activate_approved_user(request, target, request.user)
        messages.success(request, f"Approved and activated {target.email}.")
    else:
        target.status = User.Status.ACTIVE
        target.is_active = True
        target.updated_by = request.user
        target.save()
        messages.success(request, f"Activated {target.email}.")
    return _users_redirect(
        request.POST.get("status_tab", "active"),
        request.POST.get("country", "all"),
    )


@login_required
@require_POST
@permission_required("portal.invite_user", raise_exception=True)
def user_resend_invite_view(request, user_id):
    """Resend an invitation email for a user who has not completed setup."""
    is_global = _is_global_scope(request.user)
    target = get_object_or_404(_scoped_users_queryset(request, is_global, "all"), pk=user_id)
    if target.has_usable_password():
        messages.error(request, f"{target.email} has already completed registration.")
    else:
        invite_url = _send_invitation_email(request, target)
        request.session["last_invite_link"] = {
            "email": target.email,
            "url": invite_url,
        }
        messages.success(request, f"Re-sent invitation to {target.email}.")
    return _users_redirect("invited", request.POST.get("country", "all"))


@login_required
@never_cache
def products_view(request):
    """Products Catalog scoped to assigned countries (with visibility filter for managers)."""
    if not _can_view_products(request.user):
        raise PermissionDenied

    ctx = _shell_context(request, "products")
    can_manage_catalog = _can_manage_catalog_visibility(request.user)

    visibility = request.GET.get("visibility", "all" if can_manage_catalog else "active")
    if not can_manage_catalog:
        visibility = "active"

    target_codes = _target_country_codes(
        request.user, ctx["is_global"], ctx["selected_country_code"]
    )
    target_codes_set = set(target_codes) if target_codes is not None else None

    base_products = _scoped_products_queryset(
        request.user,
        ctx["is_global"],
        ctx["selected_country_code"],
        active_only=not can_manage_catalog,
    )
    if can_manage_catalog:
        if visibility == "active":
            base_products = base_products.filter(is_active=True)
        elif visibility in ("unpublished", "archived"):
            base_products = base_products.filter(is_active=False)

    search_query = request.GET.get("q", "").strip()
    selected_category = request.GET.get("category", "").strip()

    category_rows = (
        ProductCategory.objects.filter(products__in=base_products)
        .annotate(product_count=Count("products", filter=Q(products__in=base_products), distinct=True))
        .order_by("name")
    )

    products_qs = base_products
    if selected_category:
        products_qs = products_qs.filter(category__code=selected_category)
    if search_query:
        products_qs = products_qs.filter(
            Q(name__icontains=search_query)
            | Q(description__icontains=search_query)
            | Q(category__name__icontains=search_query)
        )

    products_list = list(products_qs)
    for prod in products_list:
        mappings = list(prod.country_mappings.all())
        if target_codes_set is not None:
            mappings = [m for m in mappings if m.country_id in target_codes_set]
        prod.visible_country_mappings = (
            mappings if can_manage_catalog else [m for m in mappings if m.is_published]
        )

    _, catalog_fingerprint = _product_catalog_snapshot(
        request.user,
        ctx["is_global"],
        ctx["selected_country_code"],
        visibility=visibility,
        category_code=selected_category,
    )

    ctx.update(
        {
            "products": products_list,
            "total_products_count": base_products.count(),
            "categories": category_rows,
            "selected_category": selected_category,
            "search_query": search_query,
            "can_manage_catalog": can_manage_catalog,
            "visibility": visibility,
            "show_countries": _has_multiple_countries(request.user),
            "catalog_fingerprint": catalog_fingerprint,
        }
    )
    return render(request, "portal/products.html", ctx)


@login_required
@never_cache
def products_availability_view(request):
    """Return currently accessible product slugs and catalog fingerprint for live sync."""
    if not _can_view_products(request.user):
        raise PermissionDenied

    is_global = _is_global_scope(request.user)
    workspace_countries = _user_assignable_countries(request.user, is_global=is_global)
    selected_country_code = _resolve_selected_country_code(request, workspace_countries)
    visibility = request.GET.get("visibility", "all")
    category_code = (request.GET.get("category") or "").strip()
    visible_slugs, fingerprint = _product_catalog_snapshot(
        request.user,
        is_global,
        selected_country_code,
        visibility=visibility,
        category_code=category_code,
    )
    return JsonResponse(
        {
            "visible_slugs": visible_slugs,
            "fingerprint": fingerprint,
        }
    )


@login_required
@never_cache
def product_detail_view(request, slug):
    """Product detail view showing instructions, packaging sizes, and country-scoped docs."""
    if not _can_view_products(request.user):
        raise PermissionDenied

    ctx = _shell_context(request, "products")
    can_manage_catalog = _can_manage_catalog_visibility(request.user)
    scoped_products = _scoped_products_queryset(
        request.user,
        ctx["is_global"],
        ctx["selected_country_code"],
        active_only=not can_manage_catalog,
    )
    product = scoped_products.filter(slug=slug).first()
    if product is None:
        return render(
            request,
            "portal/product_not_found.html",
            {**ctx, "requested_slug": slug},
            status=404,
        )

    can_see_non_published = (
        ctx["is_global"]
        or _can_review_documents(request.user)
        or _is_uploader_only_document_scope(request.user, ctx["is_global"])
    )
    can_publish_docs = request.user.is_superuser or request.user.has_perm(
        "portal.publish_document"
    )
    target_codes = _target_country_codes(
        request.user, ctx["is_global"], ctx["selected_country_code"]
    )
    if target_codes is not None:
        packaging_variants = (
            product.packaging.filter(countries__code__in=target_codes)
            .distinct()
            .order_by("name")
            if target_codes
            else ProductPackaging.objects.none()
        )
    else:
        packaging_variants = product.packaging.all().order_by("name")

    country_mappings_qs = product.country_mappings.select_related(
        "country", "country__legal_entity"
    ).order_by("country__name")
    if target_codes is not None:
        country_mappings_qs = (
            country_mappings_qs.filter(country_id__in=target_codes)
            if target_codes
            else ProductCountry.objects.none()
        )
    if not can_manage_catalog:
        country_mappings_qs = country_mappings_qs.filter(is_published=True)

    linked_docs = Document.objects.none()
    if ctx["can_view_documents"]:
        scoped_docs = _scoped_documents_queryset(
            request.user, ctx["is_global"], ctx["selected_country_code"]
        )
        packaging_ids = list(packaging_variants.values_list("pk", flat=True))
        linked_docs = scoped_docs.filter(
            Q(product=product) | Q(product__isnull=True, package_id__in=packaging_ids)
        ).distinct()
        if can_publish_docs:
            linked_docs = _attach_publish_conflicts(linked_docs)

    show_countries = _has_multiple_countries(request.user)
    ctx.update(
        {
            "product": product,
            "packaging_variants": packaging_variants,
            "country_mappings": list(country_mappings_qs),
            "show_countries": show_countries,
            "linked_documents": linked_docs,
            "can_manage_catalog": can_manage_catalog,
            "can_see_non_published": can_see_non_published,
            "can_view_category_detail": (
                not ctx["is_customer_user"]
                and (
                    request.user.is_superuser
                    or request.user.has_perm("portal.view_productcategory")
                )
            ),
            "can_view_packaging_detail": (
                request.user.is_superuser
                or request.user.has_perm("portal.view_productpackaging")
            ),
        }
    )
    return render(request, "portal/product_detail.html", ctx)


def _safe_next_redirect(request, fallback_url_name):
    """Redirect to POST/GET next URL if same-host, else to fallback_url_name."""
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect(fallback_url_name)


def _attach_publish_conflicts(docs):
    """Attach .replaces_published_doc on non-published docs matching an active published doc."""
    docs_list = list(docs)
    pairs = {
        (d.product_id, d.country_id, d.doc_type_id)
        for d in docs_list
        if d.status != Document.Status.PUBLISHED and d.product_id and d.country_id
    }
    if not pairs:
        for d in docs_list:
            d.replaces_published_doc = None
        return docs_list

    product_ids = {p[0] for p in pairs}
    country_ids = {p[1] for p in pairs}
    doc_type_ids = {p[2] for p in pairs}
    published_map = {
        (pub.product_id, pub.country_id, pub.doc_type_id): pub
        for pub in Document.objects.filter(
            status=Document.Status.PUBLISHED,
            product_id__in=product_ids,
            country_id__in=country_ids,
            doc_type_id__in=doc_type_ids,
        ).only("id", "title", "product_id", "country_id", "doc_type_id")
    }
    for d in docs_list:
        if d.status != Document.Status.PUBLISHED and d.product_id and d.country_id:
            match = published_map.get((d.product_id, d.country_id, d.doc_type_id))
            d.replaces_published_doc = match if match and match.pk != d.pk else None
        else:
            d.replaces_published_doc = None
    return docs_list


def _published_conflicts_map(exclude_doc_id=None):
    """Map '<product_id>|<country_code>|<doc_type_code>' to active published doc titles."""
    qs = Document.objects.filter(
        status=Document.Status.PUBLISHED,
        product__isnull=False,
        country__isnull=False,
    ).only("id", "title", "product_id", "country_id", "doc_type_id")
    if exclude_doc_id is not None:
        qs = qs.exclude(pk=exclude_doc_id)
    return {
        f"{pub.product_id}|{pub.country_id}|{pub.doc_type_id}": pub.title
        for pub in qs
    }


def _apply_document_status(document, target_status, actor):
    """
    Transition document status atomically, automatically unpublishing any prior
    published document for (product, country, doc_type) when publishing.
    Returns list of superseded document titles.
    """
    replaced_titles = []
    with transaction.atomic():
        if target_status == Document.Status.PUBLISHED:
            if document.product_id is not None and document.country_id is not None:
                conflicts = list(
                    Document.objects.select_for_update()
                    .filter(
                        status=Document.Status.PUBLISHED,
                        product_id=document.product_id,
                        country_id=document.country_id,
                        doc_type_id=document.doc_type_id,
                    )
                    .exclude(pk=document.pk)
                )
                for prev in conflicts:
                    _ensure_legacy_document_activity(prev)
                    prev.status = Document.Status.UNPUBLISHED
                    prev.published_at = None
                    prev.reviewed_by = actor
                    prev.updated_by = actor
                    prev.save()
                    replaced_titles.append(prev.title)
                    _record_activity_event(
                        actor,
                        "DOCUMENT_UNPUBLISHED",
                        f"Unpublished '{prev.title}' ({prev.doc_type_id}){_document_country_suffix(prev)}",
                        countries=_document_activity_countries(prev, fallback_actor=actor),
                        document_id=prev.pk,
                    )
            if document.status != Document.Status.PUBLISHED or document.published_at is None:
                document.published_at = timezone.now()
            document.reviewed_by = actor
        elif target_status == Document.Status.UNPUBLISHED:
            document.published_at = None
            document.reviewed_by = actor
        else:
            document.published_at = None

        document.status = target_status
        document.updated_by = actor
        document.save()
    return replaced_titles


@login_required
@never_cache
def documents_view(request):
    """Documents Library scoped by permission: own uploads for Suppliers, entity scope for DM/BU, published for Customers."""
    if not _can_view_documents(request.user):
        raise PermissionDenied

    ctx = _shell_context(request, "documents")
    can_see_non_published = (
        ctx["is_global"]
        or _can_review_documents(request.user)
        or _is_uploader_only_document_scope(request.user, ctx["is_global"])
    )
    is_uploader_only = _is_uploader_only_document_scope(request.user, ctx["is_global"])
    docs_qs = _scoped_documents_queryset(
        request.user, ctx["is_global"], ctx["selected_country_code"]
    )

    available_countries = _user_assignable_countries(request.user, is_global=ctx["is_global"])
    show_country = available_countries.count() > 1

    search_query = request.GET.get("q", "").strip()
    selected_country = (
        ctx["selected_country_code"] if ctx["selected_country_code"] != "all" else ""
    )
    selected_doc_type = request.GET.get("doc_type", "").strip()
    selected_category = request.GET.get("category", "").strip()
    selected_status = request.GET.get("status", "").strip() if can_see_non_published else ""

    if selected_doc_type:
        docs_qs = docs_qs.filter(doc_type__code=selected_doc_type)
    if selected_category:
        docs_qs = docs_qs.filter(product__category__code=selected_category)
    if selected_status in (
        Document.Status.PUBLISHED,
        Document.Status.UNPUBLISHED,
    ):
        docs_qs = docs_qs.filter(status=selected_status)
    elif selected_status == "not_published":
        docs_qs = docs_qs.exclude(status=Document.Status.PUBLISHED)
    if search_query:
        docs_qs = docs_qs.filter(
            Q(title__icontains=search_query)
            | Q(file__icontains=search_query)
            | Q(batch_number__icontains=search_query)
            | Q(product__name__icontains=search_query)
            | Q(package__name__icontains=search_query)
            | Q(package__code__icontains=search_query)
            | Q(doc_type__name__icontains=search_query)
            | Q(doc_type__code__icontains=search_query)
            | Q(created_by__first_name__icontains=search_query)
            | Q(created_by__last_name__icontains=search_query)
            | Q(created_by__email__icontains=search_query)
        )

    available_doc_types = DocumentType.objects.order_by("name")
    available_categories = ProductCategory.objects.filter(
        products__in=_scoped_products_queryset(
            request.user,
            ctx["is_global"],
            ctx["selected_country_code"],
            active_only=not can_see_non_published,
        )
    ).distinct().order_by("name")

    can_publish_docs = request.user.is_superuser or request.user.has_perm(
        "portal.publish_document"
    )
    documents_list = (
        _attach_publish_conflicts(docs_qs) if can_publish_docs else docs_qs
    )

    visible_product_ids = (
        set(
            _scoped_products_queryset(
                request.user,
                ctx["is_global"],
                ctx["selected_country_code"],
                active_only=not _can_manage_catalog_visibility(request.user),
            ).values_list("pk", flat=True)
        )
        if _can_view_products(request.user)
        else set()
    )

    ctx.update(
        {
            "documents": documents_list,
            "available_countries": available_countries,
            "show_country": show_country,
            "available_doc_types": available_doc_types,
            "available_categories": available_categories,
            "selected_country": selected_country,
            "selected_doc_type": selected_doc_type,
            "selected_category": selected_category,
            "selected_status": selected_status,
            "status_choices": Document.Status.choices,
            "can_see_non_published": can_see_non_published,
            "is_uploader_only": is_uploader_only,
            "search_query": search_query,
            "visible_product_ids": visible_product_ids,
        }
    )
    return render(request, "portal/documents.html", ctx)


def _document_form_querysets(user, instance=None):
    """Return scoped Product, ProductPackaging, Country, and DocumentType querysets."""
    is_global = _is_global_scope(user)
    doc_types_qs = DocumentType.objects.order_by("name")

    if is_global:
        prod_q = Q(is_active=True)
        if instance is not None and instance.product_id:
            prod_q |= Q(pk=instance.product_id)
        products_qs = (
            Product.objects.filter(prod_q)
            .select_related("category")
            .order_by("name")
            .distinct()
        )
        packages_qs = ProductPackaging.objects.order_by("name")
        countries_qs = Country.objects.select_related("legal_entity").order_by("name")
        return products_qs, packages_qs, countries_qs, doc_types_qs

    country_ids = list(user.countries.values_list("pk", flat=True))
    country_codes = list(user.countries.values_list("code", flat=True))

    prod_q = Q(is_active=True, countries__pk__in=country_ids) if country_ids else Q(pk__in=[])
    if instance is not None and instance.product_id:
        prod_q |= Q(pk=instance.product_id)
    products_qs = (
        Product.objects.filter(prod_q)
        .select_related("category")
        .order_by("name")
        .distinct()
    )

    pkg_q = Q(countries__pk__in=country_ids) if country_ids else Q(pk__in=[])
    if instance is not None and instance.package_id:
        pkg_q |= Q(pk=instance.package_id)
    packages_qs = ProductPackaging.objects.filter(pkg_q).order_by("name").distinct()

    country_q = Q(code__in=country_codes) if country_codes else Q(pk__in=[])
    if instance is not None and instance.country_id:
        country_q |= Q(pk=instance.country_id)
    countries_qs = (
        Country.objects.filter(country_q)
        .select_related("legal_entity")
        .order_by("name")
        .distinct()
    )
    return products_qs, packages_qs, countries_qs, doc_types_qs


def _document_type_rules_map(doc_types_qs):
    """Serialize DocumentType dynamic tag booleans keyed by code."""
    return {
        dt.code: {
            "name": dt.name,
            "has_product": dt.has_product,
            "has_packaging": dt.has_packaging,
            "has_country": dt.has_country,
            "has_batch_no": dt.has_batch_no,
        }
        for dt in doc_types_qs
    }


def _render_document_form(request, ctx, form, doc_types_qs, document=None, initial=None):
    """Render upload/edit document template with SSR + JS tag-boolean metadata."""
    rules_map = _document_type_rules_map(doc_types_qs)
    if form.is_bound:
        active_code = (request.POST.get("doc_type") or "").strip()
    elif document is not None:
        active_code = document.doc_type_id
    else:
        active_code = (initial or {}).get("doc_type", "")

    active_rules = rules_map.get(
        active_code,
        {
            "has_product": False,
            "has_packaging": False,
            "has_country": False,
            "has_batch_no": False,
        },
    )
    has_assigned_scope = ctx["is_global"] or request.user.countries.exists()
    can_publish_docs = (
        document is not None
        and (request.user.is_superuser or request.user.has_perm("portal.publish_document"))
    )
    published_conflicts = (
        _published_conflicts_map(exclude_doc_id=document.pk)
        if can_publish_docs
        else {}
    )
    ctx.update(
        {
            "form": form,
            "document": document,
            "is_edit": document is not None,
            "doc_type_rules": rules_map,
            "active_rules": active_rules,
            "has_assigned_scope": has_assigned_scope,
            "can_publish_docs": can_publish_docs,
            "published_conflicts": published_conflicts,
            "conflicting_published_doc": getattr(form, "conflicting_published_doc", None),
        }
    )
    return render(request, "portal/document_form.html", ctx)


@login_required
@permission_required("portal.add_document", raise_exception=True)
def document_upload_view(request):
    """Upload a regulatory PDF with dynamic DocumentType tag mapping (defaults to Not Published)."""
    ctx = _shell_context(request, "documents")
    products_qs, packages_qs, countries_qs, doc_types_qs = _document_form_querysets(
        request.user
    )

    initial = {}
    pre_product_id = request.GET.get("product", "").strip()
    if pre_product_id and products_qs.filter(pk=pre_product_id).exists():
        initial["product"] = pre_product_id
    pre_doc_type = request.GET.get("doc_type", "").strip()
    if pre_doc_type and doc_types_qs.filter(code=pre_doc_type).exists():
        initial["doc_type"] = pre_doc_type

    form = DocumentForm(
        request.POST or None,
        request.FILES or None,
        initial=initial,
        product_queryset=products_qs,
        package_queryset=packages_qs,
        country_queryset=countries_qs,
        doc_type_queryset=doc_types_qs,
    )

    if request.method == "POST" and form.is_valid():
        cd = form.cleaned_data
        doc = Document.objects.create(
            doc_type=cd["doc_type"],
            title=cd["title"],
            product=cd.get("product"),
            package=cd.get("package"),
            country=cd.get("country"),
            batch_number=cd.get("batch_number", ""),
            file=cd["file"],
            status=Document.Status.UNPUBLISHED,
            published_at=None,
            reviewed_by=None,
            created_by=request.user,
            updated_by=request.user,
        )
        _record_activity_event(
            request.user,
            "DOCUMENT_UPLOADED",
            f"Uploaded '{doc.title}' ({doc.doc_type.code}){_document_country_suffix(doc)} — Not Published",
            countries=_document_activity_countries(doc, fallback_actor=request.user),
            document_id=doc.pk,
        )
        messages.success(
            request,
            f"Uploaded '{doc.title}' ({doc.doc_type.code}) as Not Published.",
        )
        if _can_view_documents(request.user):
            return redirect("documents")
        return redirect("document_upload")

    return _render_document_form(request, ctx, form, doc_types_qs, initial=initial)


@login_required
@permission_required("portal.change_document", raise_exception=True)
def document_edit_view(request, slug):
    """Edit metadata, tag mapping, status, or replace PDF for an existing document within user scope."""
    ctx = _shell_context(request, "documents")
    scoped_docs = _scoped_documents_queryset(request.user, ctx["is_global"], "all")
    document = get_object_or_404(scoped_docs, slug=slug)

    can_publish_docs = request.user.is_superuser or request.user.has_perm(
        "portal.publish_document"
    )
    products_qs, packages_qs, countries_qs, doc_types_qs = _document_form_querysets(
        request.user, instance=document
    )
    initial = {
        "doc_type": document.doc_type_id,
        "title": document.title,
        "product": document.product_id,
        "package": document.package_id,
        "country": document.country_id,
        "batch_number": document.batch_number,
        "status": document.status,
    }

    form = DocumentForm(
        request.POST or None,
        request.FILES or None,
        initial=initial,
        instance=document,
        product_queryset=products_qs,
        package_queryset=packages_qs,
        country_queryset=countries_qs,
        doc_type_queryset=doc_types_qs,
        allow_status_edit=can_publish_docs,
    )

    if request.method == "POST" and form.is_valid():
        cd = form.cleaned_data
        _ensure_legacy_document_activity(document)
        before_state = {
            "doc_type_id": document.doc_type_id,
            "title": document.title,
            "product_id": document.product_id,
            "package_id": document.package_id,
            "country_id": document.country_id,
            "batch_number": document.batch_number,
            "status": document.status,
        }
        replaced_file = bool(cd.get("file"))
        document.doc_type = cd["doc_type"]
        document.title = cd["title"]
        document.product = cd.get("product")
        document.package = cd.get("package")
        document.country = cd.get("country")
        document.batch_number = cd.get("batch_number", "")
        if replaced_file:
            document.file = cd["file"]
        target_status = cd.get("status") or document.status
        replaced = _apply_document_status(document, target_status, request.user)

        changed_parts = []
        if replaced_file:
            changed_parts.append("PDF file")
        if document.title != before_state["title"]:
            changed_parts.append("Title")
        if document.doc_type_id != before_state["doc_type_id"]:
            changed_parts.append("Document Type")
        if document.product_id != before_state["product_id"]:
            changed_parts.append("Product")
        if document.package_id != before_state["package_id"]:
            changed_parts.append("Packaging")
        if document.country_id != before_state["country_id"]:
            changed_parts.append("Country")
        if document.batch_number != before_state["batch_number"]:
            changed_parts.append("Batch No.")

        doc_countries = _document_activity_countries(document, fallback_actor=request.user)
        country_suffix = _document_country_suffix(document)
        status_changed = document.status != before_state["status"]
        if changed_parts or not status_changed:
            change_note = (
                f" — Changed: {', '.join(changed_parts)}"
                if changed_parts
                else ""
            )
            _record_activity_event(
                request.user,
                "DOCUMENT_UPDATED",
                f"Updated '{document.title}' ({document.doc_type.code}){country_suffix}{change_note}",
                countries=doc_countries,
                document_id=document.pk,
            )
        if status_changed:
            status_action = (
                "DOCUMENT_PUBLISHED"
                if document.status == Document.Status.PUBLISHED
                else "DOCUMENT_UNPUBLISHED"
            )
            status_verb = (
                "Published"
                if document.status == Document.Status.PUBLISHED
                else "Unpublished"
            )
            _record_activity_event(
                request.user,
                status_action,
                f"{status_verb} '{document.title}' ({document.doc_type.code}){country_suffix}",
                countries=doc_countries,
                document_id=document.pk,
            )

        if replaced:
            messages.success(
                request,
                f"Updated & published '{document.title}' ({document.doc_type.code}); automatically unpublished previous version '{', '.join(replaced)}'.",
            )
        else:
            messages.success(
                request,
                f"Updated document '{document.title}' ({document.doc_type.code}).",
            )
        if _can_view_documents(request.user):
            return redirect("documents")
        return redirect("document_edit", slug=document.slug)

    return _render_document_form(
        request, ctx, form, doc_types_qs, document=document, initial=initial
    )


@login_required
@require_POST
@permission_required("portal.publish_document", raise_exception=True)
def document_status_view(request, doc_id):
    """Toggle or set Document status (PUBLISHED / UNPUBLISHED) atomically within scope."""
    is_global = _is_global_scope(request.user)
    scoped_docs = _scoped_documents_queryset(request.user, is_global, "all")
    document = get_object_or_404(scoped_docs, pk=doc_id)

    valid_statuses = {choice for choice, _ in Document.Status.choices}
    raw_status = (request.POST.get("status") or "").strip()
    if raw_status:
        if raw_status not in valid_statuses:
            messages.error(request, "Invalid document status requested.")
            return _safe_next_redirect(request, "documents")
        target_status = raw_status
    else:
        target_status = (
            Document.Status.UNPUBLISHED
            if document.status == Document.Status.PUBLISHED
            else Document.Status.PUBLISHED
        )

    _ensure_legacy_document_activity(document)
    replaced = _apply_document_status(document, target_status, request.user)
    status_action = (
        "DOCUMENT_PUBLISHED"
        if target_status == Document.Status.PUBLISHED
        else "DOCUMENT_UNPUBLISHED"
    )
    status_verb = (
        "Published"
        if target_status == Document.Status.PUBLISHED
        else "Unpublished"
    )
    _record_activity_event(
        request.user,
        status_action,
        f"{status_verb} '{document.title}' ({document.doc_type_id}){_document_country_suffix(document)}",
        countries=_document_activity_countries(document, fallback_actor=request.user),
        document_id=document.pk,
    )
    if target_status == Document.Status.PUBLISHED:
        if replaced:
            messages.success(
                request,
                f"Published '{document.title}' and automatically unpublished previous version '{', '.join(replaced)}'.",
            )
        else:
            messages.success(request, f"Published '{document.title}'.")
    else:
        messages.success(request, f"Unpublished '{document.title}'.")

    return _safe_next_redirect(request, "documents")


@login_required
@require_POST
@permission_required("portal.delete_document", raise_exception=True)
def document_delete_view(request, doc_id):
    """Delete a regulatory document within user scope."""
    is_global = _is_global_scope(request.user)
    scoped_docs = _scoped_documents_queryset(request.user, is_global, "all")
    document = get_object_or_404(scoped_docs, pk=doc_id)
    _ensure_legacy_document_activity(document)
    title = document.title
    code = document.doc_type_id
    doc_countries = _document_activity_countries(document, fallback_actor=request.user)
    country_suffix = _document_country_suffix(document)
    document.delete()
    _record_activity_event(
        request.user,
        "DOCUMENT_DELETED",
        f"Deleted '{title}' ({code}){country_suffix}",
        countries=doc_countries,
        document_id=doc_id,
    )
    messages.success(request, f"Deleted document '{title}' ({code}).")
    return _safe_next_redirect(request, "documents")


@login_required
def document_file_view(request, slug, download=False):
    """Serve a document PDF inline or as download within user scope."""
    if not _can_view_documents(request.user):
        raise PermissionDenied

    is_global = _is_global_scope(request.user)
    scoped_docs = _scoped_documents_queryset(request.user, is_global, "all")
    document = get_object_or_404(scoped_docs, slug=slug)
    return _serve_file_response(document.file, as_attachment=download)


@login_required
def documents_zip_view(request):
    """Bundle selected (or product-linked) documents into a ZIP download within user scope."""
    if not _can_view_documents(request.user):
        raise PermissionDenied

    is_global = _is_global_scope(request.user)
    scoped_docs = _scoped_documents_queryset(request.user, is_global, "all")

    doc_ids = request.POST.getlist("doc_ids") if request.method == "POST" else []
    packaging_id = request.POST.get("packaging_id") or request.GET.get("packaging_id")
    product_id = request.POST.get("product_id") or request.GET.get("product_id")
    product = None
    packaging = None

    if doc_ids:
        docs = list(scoped_docs.filter(pk__in=doc_ids))
        zip_name = "canna_selected_documents.zip"
    elif product_id:
        can_manage_catalog = _can_manage_catalog_visibility(request.user)
        scoped_products = _scoped_products_queryset(
            request.user, is_global, "all", active_only=not can_manage_catalog
        )
        product = scoped_products.filter(pk=product_id).first()
        if product is None:
            messages.error(request, "This product is unavailable or has been unpublished.")
            return redirect("products")
        packaging_ids = list(product.packaging.values_list("pk", flat=True))
        docs = list(
            scoped_docs.filter(
                Q(product=product) | Q(product__isnull=True, package_id__in=packaging_ids)
            ).distinct()
        )
        zip_base = slugify(product.name) or "product"
        zip_name = f"{zip_base}_documents.zip"
    elif packaging_id:
        scoped_packaging = _scoped_master_queryset(
            ProductPackaging, request.user, is_global, "all"
        )
        packaging = scoped_packaging.filter(pk=packaging_id).first()
        if packaging is None and _can_view_products(request.user):
            visible_products = _scoped_products_queryset(
                request.user, is_global, "all", active_only=False
            )
            packaging = (
                ProductPackaging.objects.filter(pk=packaging_id, products__in=visible_products)
                .distinct()
                .first()
            )
        if packaging is None:
            raise Http404("Packaging not found.")
        docs = list(scoped_docs.filter(package=packaging).distinct())
        pkg_zip_base = packaging.code or slugify(packaging.name) or "packaging"
        zip_name = f"{pkg_zip_base}_documents.zip"
    else:
        messages.error(request, "Please select at least one document to download.")
        return redirect("documents")

    buffer = io.BytesIO()
    added = 0
    used_names = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for doc in docs:
            if not doc.file or not doc.file.name or not doc.file.storage.exists(doc.file.name):
                continue
            filename = Path(doc.file.name).name
            if filename in used_names:
                stem = Path(filename).stem
                suffix = Path(filename).suffix
                filename = f"{stem}_{str(doc.pk)[:8]}{suffix}"
            used_names.add(filename)
            with doc.file.open("rb") as fh:
                zf.writestr(filename, fh.read())
            added += 1

    if added == 0:
        messages.error(request, "No downloadable PDF files were found for the selection.")
        if product_id:
            product_slug = (
                product.slug
                if product is not None
                else Product.objects.filter(pk=product_id).values_list("slug", flat=True).first()
            )
            if product_slug:
                return redirect("product_detail", slug=product_slug)
        if packaging_id:
            packaging_slug = (
                packaging.slug
                if packaging is not None
                else ProductPackaging.objects.filter(pk=packaging_id).values_list("slug", flat=True).first()
            )
            if packaging_slug:
                return redirect("product_packaging_detail", slug=packaging_slug)
        return redirect("documents")

    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{zip_name}"'
    return response


@login_required
def batches_view(request):
    """Dedicated exact-match Batch QCC search, Batch Documents, and Batch Document Logs."""
    if not _can_view_batches(request.user):
        raise PermissionDenied

    ctx = _shell_context(request, "batches")
    batch_query = (request.GET.get("batch") or request.GET.get("q") or "").strip()

    matched_batch = None
    searched = bool(batch_query)
    if searched:
        batch_qs = Batch.objects.select_related("product", "doc_type")
        if not request.user.is_staff and not _can_manage_batch_queue(request.user):
            batch_qs = batch_qs.filter(status=Batch.Status.RELEASED)
        matched_batch = batch_qs.filter(batch_number__iexact=batch_query).first()

    can_view_batch_documents = _can_view_batch_documents(request.user)
    can_view_batch_logs = request.user.is_superuser or request.user.has_perm(
        "portal.view_batchuploadqueue"
    )
    can_upload_qcc = request.user.is_superuser or request.user.has_perm(
        "portal.add_batchuploadqueue"
    )
    is_queue_uploader_only = _is_uploader_only_queue_scope(
        request.user, ctx["is_global"]
    )

    requested_tab = (request.GET.get("tab") or "").strip().lower()
    if requested_tab == "logs" and can_view_batch_logs:
        active_tab = "logs"
    elif requested_tab == "documents" and can_view_batch_documents:
        active_tab = "documents"
    elif can_view_batch_documents:
        active_tab = "documents"
    elif can_view_batch_logs:
        active_tab = "logs"
    else:
        active_tab = ""

    log_status = (request.GET.get("status") or "").strip().lower()
    if log_status not in set(BatchUploadQueue.Status.values):
        log_status = ""

    batch_documents = (
        _scoped_batches_queryset(
            request.user, ctx["is_global"], ctx["selected_country_code"]
        )[:50]
        if can_view_batch_documents
        else Batch.objects.none()
    )
    if can_view_batch_logs:
        logs_qs = _scoped_batch_queue_queryset(
            request.user, ctx["is_global"], ctx["selected_country_code"]
        )
        if log_status:
            logs_qs = logs_qs.filter(status=log_status)
        upload_queue = logs_qs[:50]
    else:
        upload_queue = BatchUploadQueue.objects.none()

    ctx.update(
        {
            "batch_query": batch_query,
            "searched": searched,
            "matched_batch": matched_batch,
            "can_view_batch_documents": can_view_batch_documents,
            "can_view_batch_logs": can_view_batch_logs,
            "active_tab": active_tab,
            "log_status": log_status,
            "log_status_choices": BatchUploadQueue.Status.choices,
            "can_upload_qcc": can_upload_qcc,
            "upload_form": BatchQccUploadForm() if can_upload_qcc else None,
            "is_queue_uploader_only": is_queue_uploader_only,
            "batch_documents": batch_documents,
            "upload_queue": upload_queue,
        }
    )
    return render(request, "portal/batches.html", ctx)

@login_required
@permission_required("portal.add_batchuploadqueue", raise_exception=True)
def batches_upload_view(request):
    """Manually upload a QCC PDF, track SHA-256 duplicates, and process via XML queue."""
    if request.method != "POST":
        return redirect("batches")

    form = BatchQccUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        error_text = "; ".join(str(err) for errs in form.errors.values() for err in errs)
        messages.error(request, error_text or "Invalid QCC upload.")
        return redirect("batches")

    uploaded_file = form.cleaned_data["file"]
    queue_item, is_dup = enqueue_qcc_pdf(
        uploaded_file.name or "qcc_upload.pdf",
        uploaded_file.read(),
        created_by=request.user,
    )
    if is_dup:
        messages.error(request, queue_item.failure_reason)
        return redirect("batches")

    try:
        batch = process_queue_item(queue_item)
        messages.success(
            request,
            f"Uploaded and published Batch {batch.batch_number} ({batch.product.name}).",
        )
        return redirect(f"{reverse('batches')}?{urlencode({'batch': batch.batch_number})}")
    except QccValidationError as exc:
        messages.error(request, f"Upload failed validation: {exc}")
        return redirect("batches")
    except Exception as exc:
        messages.error(request, f"Upload failed: {exc}")
        return redirect("batches")


@login_required
def batch_certificate_view(request, batch_id, download=False):
    """Serve a released Batch Quality Control Certificate PDF inline or as download."""
    if not _can_view_batches(request.user):
        raise PermissionDenied

    batch_qs = Batch.objects.all()
    if not request.user.is_staff and not _can_manage_batch_queue(request.user):
        batch_qs = batch_qs.filter(status=Batch.Status.RELEASED)
    batch = get_object_or_404(batch_qs, pk=batch_id)
    return _serve_file_response(batch.certificate, as_attachment=download)


@login_required
def profile_view(request):
    """Customer/user self-service profile and password update page."""
    ctx = _shell_context(request, "profile")
    user = request.user

    profile_initial = {
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": user.phone,
        "company_name": user.company_name,
    }
    action = request.POST.get("action") if request.method == "POST" else None

    if action == "update_profile":
        profile_form = ProfileUpdateForm(request.POST)
        password_form = CustomerPasswordChangeForm(user)
        if profile_form.is_valid():
            user.first_name = profile_form.cleaned_data["first_name"].strip()
            user.last_name = profile_form.cleaned_data["last_name"].strip()
            user.phone = profile_form.cleaned_data.get("phone", "").strip()
            user.company_name = profile_form.cleaned_data.get("company_name", "").strip()
            user.updated_by = user
            user.save()
            messages.success(request, "Your profile contact details have been updated.")
            return redirect("profile")
    elif action == "change_password":
        profile_form = ProfileUpdateForm(initial=profile_initial)
        password_form = CustomerPasswordChangeForm(user, request.POST)
        if password_form.is_valid():
            user.set_password(password_form.cleaned_data["new_password"])
            user.updated_by = user
            user.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Your password has been updated.")
            return redirect("profile")
    else:
        profile_form = ProfileUpdateForm(initial=profile_initial)
        password_form = CustomerPasswordChangeForm(user)

    is_customer_profile = _is_customer_user(user)

    ctx.update(
        {
            "profile_form": profile_form,
            "password_form": password_form,
            "is_customer_profile": is_customer_profile,
        }
    )
    return render(request, "portal/profile.html", ctx)


def _entities_redirect(country="all"):
    if country and country != "all":
        return redirect(f"{reverse('entities')}?{urlencode({'country': country})}")
    return redirect("entities")


def _build_entities_context(
    request,
    entity_form=None,
    country_form=None,
    open_modal="",
    edit_action="",
    edit_target_code="",
    edit_target_id="",
):
    """Build template context for the Entities & Countries management screen."""
    ctx = _shell_context(request, "entities")
    is_global = ctx["is_global"]
    selected_country_code = ctx["selected_country_code"]
    search_query = request.GET.get("q", "").strip()

    entities_qs = LegalEntity.objects.prefetch_related("countries").order_by("name")
    countries_qs = Country.objects.select_related("legal_entity").order_by("name")

    target_codes = _target_country_codes(request.user, is_global, selected_country_code)
    if target_codes is not None:
        if target_codes:
            entities_qs = entities_qs.filter(countries__code__in=target_codes).distinct()
            countries_qs = countries_qs.filter(code__in=target_codes)
        else:
            entities_qs = LegalEntity.objects.none()
            countries_qs = Country.objects.none()

    if search_query:
        entities_qs = entities_qs.filter(
            Q(code__icontains=search_query) | Q(name__icontains=search_query)
        )
        countries_qs = countries_qs.filter(
            Q(code__icontains=search_query)
            | Q(name__icontains=search_query)
            | Q(legal_entity__name__icontains=search_query)
            | Q(legal_entity__code__icontains=search_query)
        )

    has_entity_or_country_write = any(
        request.user.has_perm(p)
        for p in (
            "portal.add_legalentity",
            "portal.change_legalentity",
            "portal.add_country",
            "portal.change_country",
        )
    )
    all_entities_records = (
        [
            {"id": str(e.pk), "code": e.code, "name": e.name}
            for e in LegalEntity.objects.order_by("name")
        ]
        if has_entity_or_country_write
        else []
    )
    all_countries_records = (
        [
            {"code": c.code, "name": c.name}
            for c in Country.objects.order_by("name")
        ]
        if has_entity_or_country_write
        else []
    )

    ctx.update(
        {
            "entities_list": entities_qs,
            "countries_list": countries_qs,
            "all_entities_records": all_entities_records,
            "all_countries_records": all_countries_records,
            "entity_form": entity_form or LegalEntityForm(),
            "country_form": country_form or CountryForm(),
            "open_modal": open_modal,
            "edit_action": edit_action,
            "edit_target_code": edit_target_code,
            "edit_target_id": edit_target_id,
            "search_query": search_query,
        }
    )
    return ctx


@login_required
def entities_view(request):
    """Render the Entities & Countries management page."""
    if not (
        request.user.has_perm("portal.view_legalentity")
        or request.user.has_perm("portal.view_country")
    ):
        raise PermissionDenied
    return render(request, "portal/entities.html", _build_entities_context(request))


@login_required
@require_POST
@permission_required("portal.add_legalentity", raise_exception=True)
def entity_create_view(request):
    """Create a new LegalEntity."""
    form = LegalEntityForm(request.POST)
    if not form.is_valid():
        return render(
            request,
            "portal/entities.html",
            _build_entities_context(
                request,
                entity_form=form,
                open_modal="create-entity",
            ),
        )

    entity = LegalEntity.objects.create(
        code=form.cleaned_data["code"],
        name=form.cleaned_data["name"],
        created_by=request.user,
        updated_by=request.user,
    )
    messages.success(request, f"Created legal entity {entity.name} ({entity.code}).")
    return _entities_redirect(request.POST.get("country", "all"))
@login_required
@require_POST
@permission_required("portal.change_legalentity", raise_exception=True)
def entity_edit_view(request, entity_id):
    """Update an existing LegalEntity."""
    entity = get_object_or_404(LegalEntity, pk=entity_id)
    form = LegalEntityForm(request.POST, instance=entity)
    if not form.is_valid():
        return render(
            request,
            "portal/entities.html",
            _build_entities_context(
                request,
                entity_form=form,
                open_modal="edit-entity",
                edit_action=reverse("entity_edit", args=[entity.pk]),
                edit_target_id=str(entity.pk),
            ),
        )

    entity.code = form.cleaned_data["code"]
    entity.name = form.cleaned_data["name"]
    entity.updated_by = request.user
    entity.save()
    messages.success(request, f"Updated legal entity {entity.name} ({entity.code}).")
    return _entities_redirect(request.POST.get("country", "all"))
@login_required
@require_POST
@permission_required("portal.delete_legalentity", raise_exception=True)
def entity_delete_view(request, entity_id):
    """Delete an unlinked LegalEntity or report protected references."""
    entity = get_object_or_404(LegalEntity, pk=entity_id)
    label = f"{entity.name} ({entity.code})"
    try:
        entity.delete()
        messages.success(request, f"Deleted legal entity {label}.")
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete {label} while countries or catalog records are linked to it.",
        )
    return _entities_redirect(request.POST.get("country", "all"))
@login_required
@require_POST
@permission_required("portal.add_country", raise_exception=True)
def country_create_view(request):
    """Create a new operating Country assigned to a LegalEntity."""
    form = CountryForm(request.POST)
    if not form.is_valid():
        return render(
            request,
            "portal/entities.html",
            _build_entities_context(
                request,
                country_form=form,
                open_modal="create-country",
            ),
        )

    country = Country.objects.create(
        code=form.cleaned_data["code"],
        name=form.cleaned_data["name"],
        legal_entity=form.cleaned_data["legal_entity"],
        created_by=request.user,
        updated_by=request.user,
    )
    messages.success(request, f"Created country {country.name} ({country.code}).")
    return _entities_redirect(request.POST.get("country", "all"))
@login_required
@require_POST
@permission_required("portal.change_country", raise_exception=True)
def country_edit_view(request, country_code):
    """Update a Country's name or governing LegalEntity (auto-syncs assigned users)."""
    country = get_object_or_404(Country, pk=country_code)
    form = CountryForm(request.POST, instance=country)
    if not form.is_valid():
        return render(
            request,
            "portal/entities.html",
            _build_entities_context(
                request,
                country_form=form,
                open_modal="edit-country",
                edit_action=reverse("country_edit", args=[country.code]),
                edit_target_code=country.code,
            ),
        )

    country.name = form.cleaned_data["name"]
    country.legal_entity = form.cleaned_data["legal_entity"]
    country.updated_by = request.user
    country.save()
    messages.success(request, f"Updated country {country.name} ({country.code}).")
    return _entities_redirect(request.POST.get("country", "all"))
@login_required
@require_POST
@permission_required("portal.delete_country", raise_exception=True)
def country_delete_view(request, country_code):
    """Delete an unlinked Country or report protected document references."""
    country = get_object_or_404(Country, pk=country_code)
    label = f"{country.name} ({country.code})"
    affected_users = list(country.users.all())
    try:
        country.delete()
        for u in affected_users:
            u.sync_legal_entities()
        messages.success(request, f"Deleted country {label}.")
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete {label} while regulatory documents are linked to it.",
        )
    return _entities_redirect(request.POST.get("country", "all"))


PERMISSION_MATRIX_MODULES = [
    ("Legal Entities", "view_legalentity", "add_legalentity", "change_legalentity", "delete_legalentity", None),
    ("Countries", "view_country", "add_country", "change_country", "delete_country", None),
    ("Product Categories", "view_productcategory", "add_productcategory", "change_productcategory", "delete_productcategory", None),
    ("Products", "view_product", "add_product", "change_product", "delete_product", None),
    ("Product Country Visibility", "view_productcountry", "add_productcountry", "change_productcountry", "delete_productcountry", None),
    ("Packaging", "view_productpackaging", "add_productpackaging", "change_productpackaging", "delete_productpackaging", None),
    ("Document Types", "view_documenttype", "add_documenttype", "change_documenttype", "delete_documenttype", None),
    ("Documents", "view_document", "add_document", "change_document", "delete_document", "publish_document"),
    ("Batches", "view_batch", "add_batch", "change_batch", "delete_batch", None),
    ("Batch Document Logs", "view_batchuploadqueue", "add_batchuploadqueue", "change_batchuploadqueue", "delete_batchuploadqueue", None),
    ("Users", "view_user", None, "change_user", "delete_user", None),
    ("Create Internal User", None, "add_user", None, None, None),
    ("Invite User", None, "invite_user", None, None, None),
    ("LP User Approvals", None, None, None, None, "approve_user"),
    ("Permissions Matrix (Groups)", "view_group", None, "change_group", None, None),
    ("Global Workspace Scope", "view_all_entities", None, None, None, None),
    ("Activity Log", "view_activity_log", None, None, None, None),
    ("General Settings", "view_portalsettings", None, "change_portalsettings", None, None),
    ("Outgoing Email Config", "view_outgoingmailconfig", "add_outgoingmailconfig", "change_outgoingmailconfig", "delete_outgoingmailconfig", None),
    ("Incoming Email Config", "view_incomingmailconfig", "add_incomingmailconfig", "change_incomingmailconfig", "delete_incomingmailconfig", None),
    ("Cron & Background Jobs", "view_schedule", None, "change_schedule", "delete_schedule", None),
]


def _permissions_redirect(group_id=None):
    if group_id:
        return redirect(f"{reverse('permissions_matrix')}?{urlencode({'group': group_id})}")
    return redirect("permissions_matrix")


def _build_permissions_context(request, selected_group=None, group_form=None, open_modal=""):
    """Build template context for the Permissions Matrix screen."""
    ctx = _shell_context(request, "permissions")
    groups = list(Group.objects.prefetch_related("permissions").order_by("name"))
    if selected_group is None:
        req_group_id = request.GET.get("group")
        if req_group_id:
            selected_group = next((g for g in groups if str(g.pk) == str(req_group_id)), None)
        if selected_group is None and groups:
            selected_group = groups[0]

    assignable_perms = _assignable_permissions_queryset(request.user)
    assignable_perm_ids = set(assignable_perms.values_list("pk", flat=True))
    perms_by_code = {
        p.codename: p
        for p in Permission.objects.filter(_MANAGED_PERM_FILTER)
    }
    selected_perm_ids = (
        set(selected_group.permissions.values_list("pk", flat=True))
        if selected_group
        else set()
    )
    can_edit_permissions = request.user.is_superuser or request.user.has_perm(
        "auth.change_group"
    )

    matrix_rows = []
    for label, read_c, create_c, edit_c, delete_c, publish_c in PERMISSION_MATRIX_MODULES:
        def _cell(codename):
            perm = perms_by_code.get(codename) if codename else None
            return {
                "perm": perm,
                "checked": perm.pk in selected_perm_ids if perm else False,
                "editable": can_edit_permissions and (
                    request.user.is_superuser or (perm is not None and perm.pk in assignable_perm_ids)
                ),
            }

        matrix_rows.append(
            {
                "label": label,
                "read": _cell(read_c),
                "create": _cell(create_c),
                "edit": _cell(edit_c),
                "delete": _cell(delete_c),
                "publish": _cell(publish_c),
            }
        )

    ctx.update(
        {
            "groups_list": groups,
            "selected_group": selected_group,
            "selected_group_user_count": (
                selected_group.user_set.count() if selected_group else 0
            ),
            "selected_group_settings_refs": (
                PortalSettings.referencing_labels_for_group(selected_group)
                if selected_group
                else []
            ),
            "matrix_rows": matrix_rows,
            "group_form": group_form or GroupCreateForm(),
            "open_modal": open_modal,
            "can_create_groups": request.user.is_superuser,
            "can_delete_groups": request.user.is_superuser,
            "can_edit_permissions": can_edit_permissions,
        }
    )
    return ctx


@login_required
def permissions_matrix_view(request):
    """Render the module-level Permissions Matrix across Django Groups."""
    if not (
        request.user.is_superuser
        or request.user.has_perm("auth.view_group")
        or request.user.has_perm("auth.change_group")
    ):
        raise PermissionDenied
    return render(
        request,
        "portal/permissions.html",
        _build_permissions_context(request),
    )


@login_required
@require_POST
def permissions_matrix_save_view(request, group_id):
    """Map module permissions onto a Django Group and sync existing non-superuser members."""
    if not (request.user.is_superuser or request.user.has_perm("auth.change_group")):
        raise PermissionDenied

    target_group = get_object_or_404(Group, pk=group_id)
    assignable_perms = _assignable_permissions_queryset(request.user)
    assignable_perm_ids = set(assignable_perms.values_list("pk", flat=True))
    selected_perm_ids = request.POST.getlist("permissions")
    allowed_perms = list(assignable_perms.filter(pk__in=selected_perm_ids))

    with transaction.atomic():
        if request.user.is_superuser:
            target_group.permissions.set(allowed_perms)
        else:
            non_manageable = target_group.permissions.exclude(pk__in=assignable_perm_ids)
            target_group.permissions.set(allowed_perms + list(non_manageable))

        for member in target_group.user_set.filter(is_superuser=False):
            non_manageable_member = member.user_permissions.exclude(
                pk__in=assignable_perm_ids
            )
            member.user_permissions.set(allowed_perms + list(non_manageable_member))

    messages.success(
        request,
        f"Saved module permissions for group '{target_group.name}' and applied them to existing group members.",
    )
    return _permissions_redirect(target_group.pk)


@login_required
@require_POST
def group_create_view(request):
    """Superuser-only endpoint to create a new Django Group role template."""
    if not request.user.is_superuser:
        raise PermissionDenied

    form = GroupCreateForm(request.POST)
    if not form.is_valid():
        return render(
            request,
            "portal/permissions.html",
            _build_permissions_context(
                request,
                group_form=form,
                open_modal="create-group",
            ),
        )

    new_group = Group.objects.create(name=form.cleaned_data["name"])
    copy_from = form.cleaned_data.get("copy_from")
    if copy_from is not None:
        new_group.permissions.set(copy_from.permissions.all())

    messages.success(request, f"Created group '{new_group.name}'.")
    return _permissions_redirect(new_group.pk)


@login_required
@require_POST
def group_delete_view(request, group_id):
    """Superuser-only endpoint to delete an unused Django Group role template."""
    if not request.user.is_superuser:
        raise PermissionDenied

    target_group = get_object_or_404(Group, pk=group_id)
    user_count = target_group.user_set.count()
    if user_count > 0:
        messages.error(
            request,
            f"Cannot delete role '{target_group.name}' while {user_count} user(s) are assigned to it.",
        )
        return _permissions_redirect(target_group.pk)

    settings_refs = PortalSettings.referencing_labels_for_group(target_group)
    if settings_refs:
        messages.error(
            request,
            f"Cannot delete role '{target_group.name}' while it is assigned in General Settings ({', '.join(settings_refs)}).",
        )
        return _permissions_redirect(target_group.pk)

    group_name = target_group.name
    target_group.delete()
    messages.success(request, f"Deleted role group '{group_name}'.")
    return redirect("permissions_matrix")

def _catalog_master_redirect(url_name, country="all"):
    if country and country != "all":
        return redirect(f"{reverse(url_name)}?{urlencode({'country': country})}")
    return redirect(url_name)


def _catalog_master_link_info(obj, is_global, user_country_ids):
    """Collect linked products/documents and country IDs using a Category or Packaging Variant."""
    all_products = list(obj.products.all())
    total_products = len(all_products)
    if is_global:
        visible_products = all_products
    else:
        visible_products = [
            p
            for p in all_products
            if any(c.pk in user_country_ids for c in p.countries.all())
        ]

    preview_names = [str(p) for p in visible_products[:5]]
    hidden_count = total_products - len(preview_names)

    all_docs = list(obj.documents.all()) if hasattr(obj, "documents") else []
    total_docs = len(all_docs)

    used_country_ids = set()
    for prod in all_products:
        for country in prod.countries.all():
            used_country_ids.add(country.pk)
    for doc in all_docs:
        if doc.country_id:
            used_country_ids.add(doc.country_id)
    existing_country_ids = {c.pk for c in obj.countries.all()}
    used_country_ids &= existing_country_ids

    total_links = total_products + total_docs
    warning_text = ""
    if total_links > 0:
        parts = []
        if total_products:
            if preview_names:
                names_text = ", ".join(preview_names)
                if hidden_count > 0:
                    names_text = f"{names_text}, and {hidden_count} more"
                parts.append(f"{total_products} product(s) ({names_text})")
            else:
                parts.append(f"{total_products} product(s)")
        if total_docs:
            parts.append(f"{total_docs} document(s)")
        target_summary = " and ".join(parts)
        warning_text = (
            f"Currently linked to {target_summary}. Changing the code, name, or removing an "
            f"active country will affect those linked items."
        )

    return {
        "total_links": total_links,
        "used_country_ids": used_country_ids,
        "warning_text": warning_text,
    }


def _catalog_master_edit_warning(obj, cleaned_data, is_global, user_country_ids):
    """Return a confirmation warning string if editing a linked record changes key identifiers."""
    info = _catalog_master_link_info(obj, is_global, user_country_ids)
    if info["total_links"] == 0:
        return None

    code_changed = cleaned_data["code"].strip().upper() != (obj.code or "").strip().upper()
    name_changed = cleaned_data["name"].strip() != (obj.name or "").strip()
    submitted_country_ids = {c.pk for c in cleaned_data["countries"]}
    existing_country_ids = set(obj.countries.values_list("pk", flat=True))
    removed_used_ids = (existing_country_ids - submitted_country_ids) & info["used_country_ids"]

    if not (code_changed or name_changed or removed_used_ids):
        return None

    changed_parts = []
    if code_changed:
        changed_parts.append("code")
    if name_changed:
        changed_parts.append("name")
    if removed_used_ids:
        removed_codes = ", ".join(
            Country.objects.filter(pk__in=removed_used_ids)
            .order_by("code")
            .values_list("code", flat=True)
        )
        changed_parts.append(f"country access ({removed_codes})")

    return (
        f"{info['warning_text']} Requested change to {', '.join(changed_parts)} requires confirmation."
    )


def _build_catalog_master_context(
    request,
    model_cls,
    form_cls,
    active_tab,
    form=None,
    open_modal="",
    edit_action="",
    edit_target=None,
    confirm_linked_warning="",
):
    """Shared context builder for Product Categories and Packaging Variants."""
    ctx = _shell_context(request, "products")
    is_global = ctx["is_global"]
    items_qs = _scoped_master_queryset(
        model_cls, request.user, is_global, ctx["selected_country_code"]
    )
    prefetch_fields = ["countries", "countries__legal_entity", "products__countries"]
    if model_cls is ProductPackaging:
        prefetch_fields.append("documents__country")
    items_qs = items_qs.prefetch_related(*prefetch_fields)

    search_query = request.GET.get("q", "").strip()
    if search_query:
        items_qs = items_qs.filter(
            Q(code__icontains=search_query)
            | Q(name__icontains=search_query)
            | Q(description__icontains=search_query)
        )

    assignable_countries = _user_assignable_countries(request.user, is_global=is_global)
    show_countries = assignable_countries.count() > 1
    user_country_ids = set(assignable_countries.values_list("pk", flat=True))
    items_list = list(items_qs)
    for item in items_list:
        info = _catalog_master_link_info(item, is_global, user_country_ids)
        item.linked_count = info["total_links"]
        item.linked_warning = info["warning_text"]
        item.used_country_ids_csv = ",".join(
            str(pk) for pk in sorted(info["used_country_ids"], key=str)
        )

    edit_target_used_countries = ""
    edit_target_linked_warning = ""
    if edit_target is not None:
        target_info = _catalog_master_link_info(edit_target, is_global, user_country_ids)
        edit_target_linked_warning = target_info["warning_text"]
        edit_target_used_countries = ",".join(
            str(pk) for pk in sorted(target_info["used_country_ids"], key=str)
        )
    ctx.update(
        {
            "catalog_tab": active_tab,
            "items_list": items_list,
            "assignable_countries": assignable_countries,
            "show_countries": show_countries,
            "master_form": form or form_cls(country_queryset=assignable_countries),
            "open_modal": open_modal,
            "edit_action": edit_action,
            "edit_target": edit_target,
            "edit_target_used_countries": edit_target_used_countries,
            "edit_target_linked_warning": edit_target_linked_warning,
            "confirm_linked_warning": confirm_linked_warning,
            "search_query": search_query,
        }
    )
    return ctx


def _handle_catalog_master_save(
    request,
    model_cls,
    form_cls,
    template_name,
    url_name,
    active_tab,
    label,
    edit_url_name,
    instance=None,
):
    """Shared create/update handler for ProductCategory and ProductPackaging."""
    is_global = _is_global_scope(request.user)
    assignable_countries = _user_assignable_countries(request.user, is_global=is_global)
    user_country_ids = set(assignable_countries.values_list("pk", flat=True))
    form = form_cls(
        request.POST,
        instance=instance,
        country_queryset=assignable_countries,
    )
    if instance is not None and model_cls is ProductCategory and form.is_valid():
        old_country_ids = set(instance.countries.values_list("pk", flat=True))
        new_country_ids = {c.pk for c in form.cleaned_data["countries"]}
        removed_country_ids = old_country_ids - new_country_ids
        if removed_country_ids:
            blocking_products = [
                prod.name
                for prod in instance.products.prefetch_related("countries")
                if set(prod.countries.values_list("pk", flat=True)) & removed_country_ids
            ]
            if blocking_products:
                form.add_error(
                    "countries",
                    f"Cannot remove country access while product(s) {', '.join(sorted(blocking_products)[:5])} depend on this {label}.",
                )

    if not form.is_valid():
        return render(
            request,
            template_name,
            _build_catalog_master_context(
                request,
                model_cls,
                form_cls,
                active_tab,
                form=form,
                open_modal="edit" if instance else "create",
                edit_action=reverse(edit_url_name, args=[instance.pk]) if instance else "",
                edit_target=instance,
            ),
        )

    if instance is not None:
        linked_warning = _catalog_master_edit_warning(
            instance, form.cleaned_data, is_global, user_country_ids
        )
        if linked_warning and request.POST.get("confirm_linked_edit") != "1":
            return render(
                request,
                template_name,
                _build_catalog_master_context(
                    request,
                    model_cls,
                    form_cls,
                    active_tab,
                    form=form,
                    open_modal="edit",
                    edit_action=reverse(edit_url_name, args=[instance.pk]),
                    edit_target=instance,
                    confirm_linked_warning=linked_warning,
                ),
            )

    if instance is None:
        obj = model_cls.objects.create(
            code=form.cleaned_data["code"],
            name=form.cleaned_data["name"],
            description=form.cleaned_data.get("description", "").strip(),
            created_by=request.user,
            updated_by=request.user,
        )
        verb = "Created"
    else:
        obj = instance
        obj.code = form.cleaned_data["code"]
        obj.name = form.cleaned_data["name"]
        obj.description = form.cleaned_data.get("description", "").strip()
        obj.updated_by = request.user
        obj.save()
        verb = "Updated"

    obj.countries.set(form.cleaned_data["countries"])
    messages.success(request, f"{verb} {label} {obj.name} ({obj.code}).")
    return _catalog_master_redirect(url_name, request.POST.get("country", "all"))


def _handle_catalog_master_delete(request, model_cls, obj_id, url_name, label):
    """Shared delete handler for country-scoped master records."""
    is_global = _is_global_scope(request.user)
    scoped = _scoped_master_queryset(model_cls, request.user, is_global, "all")
    obj = get_object_or_404(scoped, pk=obj_id)
    display = f"{obj.name} ({obj.code})"
    try:
        obj.delete()
        messages.success(request, f"Deleted {label} {display}.")
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete {display} while products or documents are linked to it.",
        )
    return _catalog_master_redirect(url_name, request.POST.get("country", "all"))


@login_required
def product_categories_view(request):
    """List Product Categories scoped to the user's countries (non-customer users only)."""
    if _is_customer_user(request.user) or not (
        request.user.is_superuser
        or request.user.has_perm("portal.view_productcategory")
        or request.user.has_perm("portal.add_productcategory")
        or request.user.has_perm("portal.change_productcategory")
    ):
        raise PermissionDenied
    return render(
        request,
        "portal/product_categories.html",
        _build_catalog_master_context(
            request, ProductCategory, ProductCategoryForm, "categories"
        ),
    )


@login_required
@never_cache
def product_category_detail_view(request, slug):
    """Read-only category detail page listing scoped products assigned to this category."""
    if _is_customer_user(request.user) or not (
        request.user.is_superuser
        or request.user.has_perm("portal.view_productcategory")
    ):
        raise PermissionDenied

    ctx = _shell_context(request, "products")
    can_manage_catalog = _can_manage_catalog_visibility(request.user)

    scoped_categories = _scoped_master_queryset(
        ProductCategory, request.user, ctx["is_global"], "all"
    )
    category = scoped_categories.filter(slug=slug).first()
    if category is None and _can_view_products(request.user):
        visible_products = _scoped_products_queryset(
            request.user,
            ctx["is_global"],
            "all",
            active_only=not can_manage_catalog,
        )
        category = (
            ProductCategory.objects.prefetch_related("countries", "countries__legal_entity")
            .filter(slug=slug, products__in=visible_products)
            .distinct()
            .first()
        )
    if category is None:
        raise Http404("Category not found.")

    back_product = None
    back_product_ref = request.GET.get("product", "").strip()
    if back_product_ref and _can_view_products(request.user):
        scoped_products_all = _scoped_products_queryset(
            request.user,
            ctx["is_global"],
            "all",
            active_only=not can_manage_catalog,
        )
        back_product = scoped_products_all.filter(slug=back_product_ref).first()

    category_products_list = []
    target_codes = _target_country_codes(
        request.user, ctx["is_global"], ctx["selected_country_code"]
    )
    target_codes_set = set(target_codes) if target_codes is not None else None
    if ctx["can_view_products"]:
        category_products_qs = (
            _scoped_products_queryset(
                request.user,
                ctx["is_global"],
                ctx["selected_country_code"],
                active_only=not can_manage_catalog,
            )
            .filter(category=category)
            .order_by("name")
        )
        category_products_list = list(category_products_qs)
        for prod in category_products_list:
            mappings = list(prod.country_mappings.all())
            if target_codes_set is not None:
                mappings = [m for m in mappings if m.country_id in target_codes_set]
            prod.visible_country_mappings = (
                mappings if can_manage_catalog else [m for m in mappings if m.is_published]
            )

    available_countries = _user_assignable_countries(request.user, is_global=ctx["is_global"])
    show_countries = available_countries.count() > 1
    category_countries = (
        category.countries.filter(pk__in=available_countries.values_list("pk", flat=True))
        .select_related("legal_entity")
        .order_by("name")
    )

    catalog_fingerprint = ""
    if ctx["can_view_products"]:
        _, catalog_fingerprint = _product_catalog_snapshot(
            request.user,
            ctx["is_global"],
            ctx["selected_country_code"],
            category_code=category.code,
        )

    ctx.update(
        {
            "category": category,
            "category_countries": list(category_countries),
            "category_products": category_products_list,
            "back_product": back_product,
            "can_manage_catalog": can_manage_catalog,
            "show_countries": show_countries,
            "catalog_fingerprint": catalog_fingerprint,
        }
    )
    return render(request, "portal/product_category_detail.html", ctx)


@login_required
@require_POST
@permission_required("portal.add_productcategory", raise_exception=True)
def product_category_create_view(request):
    """Create a ProductCategory scoped to selected legal entities."""
    return _handle_catalog_master_save(
        request,
        ProductCategory,
        ProductCategoryForm,
        "portal/product_categories.html",
        "product_categories",
        "categories",
        "category",
        "product_category_edit",
    )


@login_required
@require_POST
@permission_required("portal.change_productcategory", raise_exception=True)
def product_category_edit_view(request, category_id):
    """Update an entity-scoped ProductCategory."""
    is_global = _is_global_scope(request.user)
    scoped = _scoped_master_queryset(ProductCategory, request.user, is_global, "all")
    category = get_object_or_404(scoped, pk=category_id)
    return _handle_catalog_master_save(
        request,
        ProductCategory,
        ProductCategoryForm,
        "portal/product_categories.html",
        "product_categories",
        "categories",
        "category",
        "product_category_edit",
        instance=category,
    )


@login_required
@require_POST
@permission_required("portal.delete_productcategory", raise_exception=True)
def product_category_delete_view(request, category_id):
    """Delete an unlinked ProductCategory."""
    return _handle_catalog_master_delete(
        request, ProductCategory, category_id, "product_categories", "category"
    )


@login_required
def product_packaging_view(request):
    """List Product Packaging Variants scoped to the user's legal entities."""
    if not (
        request.user.has_perm("portal.view_productpackaging")
        or request.user.has_perm("portal.add_productpackaging")
        or request.user.has_perm("portal.change_productpackaging")
    ):
        raise PermissionDenied
    return render(
        request,
        "portal/product_packaging.html",
        _build_catalog_master_context(
            request, ProductPackaging, ProductPackagingForm, "packaging"
        ),
    )


@login_required
@never_cache
@permission_required("portal.view_productpackaging", raise_exception=True)
def product_packaging_detail_view(request, slug):
    """Read-only packaging detail page listing all scoped documents linked to this packaging."""
    ctx = _shell_context(request, "products")

    scoped_packaging = _scoped_master_queryset(
        ProductPackaging, request.user, ctx["is_global"], "all"
    )
    packaging = scoped_packaging.filter(slug=slug).first()
    if packaging is None and _can_view_products(request.user):
        visible_products = _scoped_products_queryset(
            request.user,
            ctx["is_global"],
            "all",
            active_only=not _can_manage_catalog_visibility(request.user),
        )
        packaging = (
            ProductPackaging.objects.prefetch_related("countries", "countries__legal_entity")
            .filter(slug=slug, products__in=visible_products)
            .distinct()
            .first()
        )
    if packaging is None:
        raise Http404("Packaging not found.")

    back_product = None
    back_product_ref = request.GET.get("product", "").strip()
    if back_product_ref and _can_view_products(request.user):
        scoped_products = _scoped_products_queryset(
            request.user,
            ctx["is_global"],
            "all",
            active_only=not _can_manage_catalog_visibility(request.user),
        )
        back_product = scoped_products.filter(slug=back_product_ref).first()

    can_see_non_published = (
        ctx["is_global"]
        or _can_review_documents(request.user)
        or _is_uploader_only_document_scope(request.user, ctx["is_global"])
    )

    linked_docs = Document.objects.none()
    if ctx["can_view_documents"]:
        scoped_docs = _scoped_documents_queryset(
            request.user, ctx["is_global"], ctx["selected_country_code"]
        )
        linked_docs = scoped_docs.filter(package=packaging).distinct()

    available_countries = _user_assignable_countries(request.user, is_global=ctx["is_global"])
    show_country = available_countries.count() > 1

    ctx.update(
        {
            "packaging": packaging,
            "packaging_countries": packaging.countries.select_related("legal_entity").order_by("name"),
            "linked_documents": linked_docs,
            "back_product": back_product,
            "can_see_non_published": can_see_non_published,
            "show_country": show_country,
        }
    )
    return render(request, "portal/product_packaging_detail.html", ctx)


@login_required
@require_POST
@permission_required("portal.add_productpackaging", raise_exception=True)
def product_packaging_create_view(request):
    """Create a ProductPackaging variant scoped to selected legal entities."""
    return _handle_catalog_master_save(
        request,
        ProductPackaging,
        ProductPackagingForm,
        "portal/product_packaging.html",
        "product_packaging",
        "packaging",
        "packaging",
        "product_packaging_edit",
    )


@login_required
@require_POST
@permission_required("portal.change_productpackaging", raise_exception=True)
def product_packaging_edit_view(request, packaging_id):
    """Update a country-scoped ProductPackaging record."""
    is_global = _is_global_scope(request.user)
    scoped = _scoped_master_queryset(ProductPackaging, request.user, is_global, "all")
    packaging = get_object_or_404(scoped, pk=packaging_id)
    return _handle_catalog_master_save(
        request,
        ProductPackaging,
        ProductPackagingForm,
        "portal/product_packaging.html",
        "product_packaging",
        "packaging",
        "packaging",
        "product_packaging_edit",
        instance=packaging,
    )


@login_required
@require_POST
@permission_required("portal.delete_productpackaging", raise_exception=True)
def product_packaging_delete_view(request, packaging_id):
    """Delete an unlinked ProductPackaging record."""
    return _handle_catalog_master_delete(
        request, ProductPackaging, packaging_id, "product_packaging", "packaging"
    )


def _product_form_querysets(user):
    """Return country-scoped querysets for ProductForm."""
    is_global = _is_global_scope(user)
    return (
        _user_assignable_countries(user, is_global=is_global),
        _scoped_master_queryset(ProductCategory, user, is_global, "all"),
        _scoped_master_queryset(ProductPackaging, user, is_global, "all"),
    )


def _product_form_country_maps(categories_qs, packaging_qs):
    """Map category and packaging UUID strings to allowed Country UUID lists for UI filtering."""
    category_country_map = {
        str(cat.pk): [str(c.pk) for c in cat.countries.all()]
        for cat in categories_qs
    }
    packaging_country_map = {
        str(pkg.pk): [str(c.pk) for c in pkg.countries.all()]
        for pkg in packaging_qs
    }
    return category_country_map, packaging_country_map


def _product_form_country_rows(form):
    """Pair each country checkbox with its per-country publish toggle state."""
    selected_raw = form["countries"].value() or []
    published_raw = form["published_countries"].value() or []
    selected_ids = {str(getattr(v, "value", v)) for v in selected_raw}
    published_ids = {str(getattr(v, "value", v)) for v in published_raw}
    rows = []
    for cb in form["countries"]:
        raw_val = cb.data.get("value")
        country_id = str(getattr(raw_val, "value", raw_val))
        is_selected = country_id in selected_ids
        is_published = is_selected and (country_id in published_ids)
        rows.append(
            {
                "cb": cb,
                "country_id": country_id,
                "pub_id": f"id_pub_{country_id}",
                "is_selected": is_selected,
                "is_published": is_published,
            }
        )
    return rows


def _sync_product_countries(
    product, selected_countries, published_countries, actor, scoped_country_ids=None
):
    """Sync ProductCountry mappings and per-country publish visibility."""
    selected_ids = {c.pk for c in selected_countries}
    published_ids = {c.pk for c in (published_countries or [])} & selected_ids

    stale_qs = ProductCountry.objects.filter(product=product).exclude(
        country_id__in=selected_ids
    )
    if scoped_country_ids is not None:
        stale_qs = stale_qs.filter(country_id__in=scoped_country_ids)
    stale_qs.delete()

    existing = {
        m.country_id: m for m in ProductCountry.objects.filter(product=product)
    }
    for country in selected_countries:
        should_publish = country.pk in published_ids
        mapping = existing.get(country.pk)
        if mapping is None:
            ProductCountry.objects.create(
                product=product,
                country=country,
                is_published=should_publish,
                created_by=actor,
                updated_by=actor,
            )
        elif mapping.is_published != should_publish:
            mapping.is_published = should_publish
            mapping.updated_by = actor
            mapping.save(update_fields=["is_published", "updated_by", "updated_at"])


@login_required
@permission_required("portal.add_product", raise_exception=True)
def product_create_view(request):
    """Create a new Product in the catalog."""
    ctx = _shell_context(request, "products")
    countries_qs, categories_qs, packaging_qs = _product_form_querysets(request.user)

    form = ProductForm(
        request.POST or None,
        request.FILES or None,
        country_queryset=countries_qs,
        category_queryset=categories_qs,
        packaging_queryset=packaging_qs,
    )

    if request.method == "POST" and form.is_valid():
        selected_countries = list(form.cleaned_data["countries"])
        published_countries = list(form.cleaned_data.get("published_countries") or [])
        with transaction.atomic():
            product = Product.objects.create(
                name=form.cleaned_data["name"],
                category=form.cleaned_data["category"],
                description=form.cleaned_data.get("description", "").strip(),
                usage_instructions=form.cleaned_data.get("usage_instructions", "").strip(),
                image=form.cleaned_data.get("image") or None,
                is_active=bool(published_countries),
                created_by=request.user,
                updated_by=request.user,
            )
            _sync_product_countries(
                product,
                selected_countries,
                published_countries,
                request.user,
            )
            product.packaging.set(form.cleaned_data.get("packaging") or [])
        messages.success(request, f"Created product {product.name}.")
        return redirect("product_detail", slug=product.slug)

    cat_map, pkg_map = _product_form_country_maps(categories_qs, packaging_qs)
    ctx.update(
        {
            "form": form,
            "country_rows": _product_form_country_rows(form),
            "product": None,
            "is_edit": False,
            "category_country_map": cat_map,
            "packaging_country_map": pkg_map,
        }
    )
    return render(request, "portal/product_form.html", ctx)


@login_required
@permission_required("portal.change_product", raise_exception=True)
def product_edit_view(request, slug):
    """Edit an existing Product or update its per-country published visibility."""
    ctx = _shell_context(request, "products")
    scoped_products = _scoped_products_queryset(
        request.user, ctx["is_global"], "all", active_only=False
    )
    product = scoped_products.filter(slug=slug).first()
    if product is None:
        return render(
            request,
            "portal/product_not_found.html",
            {**ctx, "requested_slug": slug},
            status=404,
        )
    countries_qs, categories_qs, packaging_qs = _product_form_querysets(request.user)
    scoped_country_ids = (
        None if ctx["is_global"] else set(countries_qs.values_list("pk", flat=True))
    )

    initial = {
        "name": product.name,
        "category": product.category_id,
        "countries": list(product.countries.values_list("pk", flat=True)),
        "published_countries": list(
            product.country_mappings.filter(is_published=True).values_list(
                "country_id", flat=True
            )
        ),
        "packaging": list(product.packaging.values_list("pk", flat=True)),
        "description": product.description,
        "usage_instructions": product.usage_instructions,
    }

    form = ProductForm(
        request.POST or None,
        request.FILES or None,
        initial=initial,
        instance=product,
        country_queryset=countries_qs,
        category_queryset=categories_qs,
        packaging_queryset=packaging_qs,
    )

    if request.method == "POST" and form.is_valid():
        selected_countries = list(form.cleaned_data["countries"])
        published_countries = list(form.cleaned_data.get("published_countries") or [])
        with transaction.atomic():
            product.name = form.cleaned_data["name"]
            product.category = form.cleaned_data["category"]
            product.description = form.cleaned_data.get("description", "").strip()
            product.usage_instructions = form.cleaned_data.get("usage_instructions", "").strip()
            if request.POST.get("clear_image") == "1":
                product.image = None
            elif form.cleaned_data.get("image"):
                product.image = form.cleaned_data["image"]
            if published_countries:
                product.is_active = True
            product.updated_by = request.user
            product.save()

            _sync_product_countries(
                product,
                selected_countries,
                published_countries,
                request.user,
                scoped_country_ids=scoped_country_ids,
            )
            product.packaging.set(form.cleaned_data.get("packaging") or [])
        messages.success(request, f"Updated product {product.name}.")
        return redirect("product_detail", slug=product.slug)

    cat_map, pkg_map = _product_form_country_maps(categories_qs, packaging_qs)
    ctx.update(
        {
            "form": form,
            "country_rows": _product_form_country_rows(form),
            "product": product,
            "is_edit": True,
            "category_country_map": cat_map,
            "packaging_country_map": pkg_map,
        }
    )
    return render(request, "portal/product_form.html", ctx)


@login_required
@require_POST
@permission_required("portal.change_product", raise_exception=True)
def product_toggle_active_view(request, product_id):
    """
    Publish or unpublish the main Product status.

    Unpublishing turns all Country Visibility mappings to Unpublished as well;
    publishing only enables the main Product status without auto-publishing countries.
    """
    is_global = _is_global_scope(request.user)
    scoped_products = _scoped_products_queryset(
        request.user, is_global, "all", active_only=False
    )
    product = get_object_or_404(scoped_products, pk=product_id)
    with transaction.atomic():
        product.is_active = not product.is_active
        product.updated_by = request.user
        product.save(update_fields=["is_active", "updated_by", "updated_at"])
        if not product.is_active:
            product.country_mappings.update(
                is_published=False,
                updated_by=request.user,
                updated_at=timezone.now(),
            )

    state_label = "Published" if product.is_active else "Unpublished"
    messages.success(request, f"{state_label} {product}.")

    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect("products")


@login_required
@require_POST
def product_country_toggle_view(request, slug, country_code):
    """Publish or unpublish a Product for a single scoped Country."""
    if not (
        request.user.is_superuser
        or request.user.has_perm("portal.change_productcountry")
        or request.user.has_perm("portal.change_product")
    ):
        raise PermissionDenied
    is_global = _is_global_scope(request.user)
    scoped_products = _scoped_products_queryset(
        request.user, is_global, "all", active_only=False
    )
    product = get_object_or_404(scoped_products, slug=slug)
    if not is_global and not request.user.countries.filter(code=country_code).exists():
        raise PermissionDenied

    mapping = get_object_or_404(
        ProductCountry.objects.select_related("country", "product"),
        product=product,
        country__code=country_code,
    )
    mapping.is_published = not mapping.is_published
    mapping.updated_by = request.user
    mapping.save()
    product.updated_by = request.user
    product.save(update_fields=["updated_by", "updated_at"])

    state_label = "Published" if mapping.is_published else "Unpublished"
    messages.success(
        request,
        f"{state_label} {product.name} for {mapping.country.name} ({mapping.country.code}).",
    )
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect("product_detail", slug=product.slug)


@login_required
@require_POST
@permission_required("portal.delete_product", raise_exception=True)
def product_delete_view(request, product_id):
    """Delete an unreferenced Product or advise unpublishing when protected."""
    is_global = _is_global_scope(request.user)
    scoped_products = _scoped_products_queryset(
        request.user, is_global, "all", active_only=False
    )
    product = get_object_or_404(scoped_products, pk=product_id)
    label = str(product)
    try:
        product.delete()
        messages.success(request, f"Deleted product {label}.")
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete {label} because batches or documents are linked to it. Unpublish it instead.",
        )
    return redirect("products")


def _build_document_types_context(
    request, form=None, open_modal="", edit_action=""
):
    """Build template context for the Document Types Master screen."""
    ctx = _shell_context(request, "documents")
    types_qs = DocumentType.objects.order_by("name")
    search_query = request.GET.get("q", "").strip()
    if search_query:
        types_qs = types_qs.filter(
            Q(code__icontains=search_query)
            | Q(name__icontains=search_query)
            | Q(description__icontains=search_query)
        )

    ctx.update(
        {
            "doc_types_list": types_qs,
            "doc_type_form": form or DocumentTypeForm(),
            "open_modal": open_modal,
            "edit_action": edit_action,
            "search_query": search_query,
        }
    )
    return ctx


@login_required
def document_types_view(request):
    """Render Document Types Master with dynamic metadata tag booleans."""
    if not (
        request.user.has_perm("portal.view_documenttype")
        or request.user.has_perm("portal.add_documenttype")
        or request.user.has_perm("portal.change_documenttype")
    ):
        raise PermissionDenied
    return render(
        request,
        "portal/document_types.html",
        _build_document_types_context(request),
    )


@login_required
@require_POST
@permission_required("portal.add_documenttype", raise_exception=True)
def document_type_create_view(request):
    """Create a DocumentType and its dynamic tag booleans."""
    form = DocumentTypeForm(request.POST)
    if not form.is_valid():
        return render(
            request,
            "portal/document_types.html",
            _build_document_types_context(
                request, form=form, open_modal="create"
            ),
        )

    dt = DocumentType.objects.create(
        code=form.cleaned_data["code"],
        name=form.cleaned_data["name"],
        description=form.cleaned_data.get("description", "").strip(),
        has_batch_no=bool(form.cleaned_data.get("has_batch_no")),
        has_country=bool(form.cleaned_data.get("has_country")),
        has_product=bool(form.cleaned_data.get("has_product")),
        has_packaging=bool(form.cleaned_data.get("has_packaging")),
        created_by=request.user,
        updated_by=request.user,
    )
    messages.success(request, f"Created document type {dt.name} ({dt.code}).")
    return redirect("document_types")


@login_required
@require_POST
@permission_required("portal.change_documenttype", raise_exception=True)
def document_type_edit_view(request, doc_type_id):
    """Update a DocumentType and its dynamic tag booleans."""
    dt = get_object_or_404(DocumentType, pk=doc_type_id)
    form = DocumentTypeForm(request.POST, instance=dt)
    if not form.is_valid():
        return render(
            request,
            "portal/document_types.html",
            _build_document_types_context(
                request,
                form=form,
                open_modal="edit",
                edit_action=reverse("document_type_edit", args=[dt.pk]),
            ),
        )

    dt.code = form.cleaned_data["code"]
    dt.name = form.cleaned_data["name"]
    dt.description = form.cleaned_data.get("description", "").strip()
    dt.has_batch_no = bool(form.cleaned_data.get("has_batch_no"))
    dt.has_country = bool(form.cleaned_data.get("has_country"))
    dt.has_product = bool(form.cleaned_data.get("has_product"))
    dt.has_packaging = bool(form.cleaned_data.get("has_packaging"))
    dt.updated_by = request.user
    dt.save()
    messages.success(request, f"Updated document type {dt.name} ({dt.code}).")
    return redirect("document_types")


@login_required
@require_POST
@permission_required("portal.delete_documenttype", raise_exception=True)
def document_type_delete_view(request, doc_type_id):
    """Delete an unlinked DocumentType or report protected references."""
    dt = get_object_or_404(DocumentType, pk=doc_type_id)
    label = f"{dt.name} ({dt.code})"
    try:
        dt.delete()
        messages.success(request, f"Deleted document type {label}.")
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete {label} while documents or batches reference it.",
        )
    return redirect("document_types")

def _split_imap_url(raw_url):
    """Extract clean IMAP host/URL and any embedded password from IncomingMailConfig.url."""
    if not raw_url:
        return "", ""
    if "://" in raw_url:
        parsed = urlsplit(raw_url)
        host_port = parsed.netloc.rsplit("@", 1)[-1]
        try:
            clean_host = parsed.hostname or ""
            if parsed.port:
                clean_host = f"{clean_host}:{parsed.port}"
        except ValueError:
            clean_host = host_port
        if parsed.path and parsed.path != "/":
            clean_host = f"{clean_host}{parsed.path}"
        return clean_host or raw_url, unquote(parsed.password or "")
    return raw_url, ""


def _build_imap_url(clean_url, username, password):
    """Build IncomingMailConfig.url, embedding credentials only when a password is set."""
    host_part, _ = _split_imap_url(clean_url.strip())
    if password:
        user_q = quote(username.strip(), safe="")
        pw_q = quote(password, safe="")
        candidate = f"imap+ssl://{user_q}:{pw_q}@{host_part}"
        if len(candidate) <= 255:
            return candidate
    return host_part[:255]


def _check_outgoing_connection(host, port, username, password):
    """Test SMTP connectivity and authentication using submitted credentials."""
    if not password:
        return False, "Admin mailbox password is required to verify the SMTP connection."
    smtp_conn = None
    try:
        if port == 465:
            smtp_conn = smtplib.SMTP_SSL(host, port, timeout=10)
        else:
            smtp_conn = smtplib.SMTP(host, port, timeout=10)
            if port == 587:
                smtp_conn.ehlo()
                smtp_conn.starttls()
                smtp_conn.ehlo()
        smtp_conn.login(username, password)
        return True, ""
    except Exception as exc:
        return False, str(exc) or exc.__class__.__name__
    finally:
        if smtp_conn is not None:
            try:
                smtp_conn.quit()
            except Exception:
                try:
                    smtp_conn.close()
                except Exception:
                    pass


def _check_incoming_connection(imap_url, username, password):
    """Test IMAP SSL connectivity and authentication using submitted credentials."""
    if not password:
        return False, "Document fetching password is required to verify the IMAP connection."
    clean_url, _ = _split_imap_url(imap_url)
    candidate = clean_url if "://" in clean_url else f"imap+ssl://{clean_url}"
    try:
        parsed = urlsplit(candidate)
        host = parsed.hostname or ""
        port = parsed.port or 993
    except ValueError as exc:
        return False, f"Invalid IMAP URL or port: {exc}"
    if not host:
        return False, "IMAP host is missing."

    mail = None
    try:
        mail = imaplib.IMAP4_SSL(host, port, timeout=10)
        status, _ = mail.login(username, password)
        if status != "OK":
            return False, f"IMAP login returned status '{status}'."
        return True, ""
    except Exception as exc:
        return False, str(exc) or exc.__class__.__name__
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass


@login_required
def general_settings_view(request):
    """View and update singleton General Settings role-group mappings."""
    can_view_settings = (
        request.user.has_perm("portal.view_portalsettings")
        or request.user.has_perm("portal.change_portalsettings")
    )
    if not can_view_settings:
        raise PermissionDenied("You do not have permission to view general settings.")

    can_edit_settings = request.user.has_perm("portal.change_portalsettings")
    settings_obj = PortalSettings.get_solo()
    ctx = _shell_context(request, "general_settings")

    if request.method == "POST":
        if not can_edit_settings:
            raise PermissionDenied("You do not have permission to update general settings.")
        form = PortalSettingsForm(request.POST, instance=settings_obj)
        if form.is_valid():
            saved = form.save(commit=False)
            if saved.created_by_id is None:
                saved.created_by = request.user
            saved.updated_by = request.user
            saved.save()
            form.save_m2m()
            role_name = (
                saved.default_customer_group.name
                if saved.default_customer_group
                else "None"
            )
            qcc_groups = (
                ", ".join(
                    saved.weekly_qcc_mail_groups.order_by("name").values_list(
                        "name", flat=True
                    )
                )
                or "None"
            )
            other_groups = (
                ", ".join(
                    saved.weekly_other_doc_mail_groups.order_by("name").values_list(
                        "name", flat=True
                    )
                )
                or "None"
            )
            _record_activity_event(
                request.user,
                "GENERAL_SETTINGS_UPDATED",
                f"Updated General Settings — Default LP User Role: {role_name}; "
                f"Weekly QCC Mail Groups: {qcc_groups}; "
                f"Weekly Other Document Mail Groups: {other_groups}",
            )
            messages.success(request, "General settings updated.")
            return redirect("general_settings")
        messages.error(request, "Please correct the highlighted General Settings errors.")
    else:
        form = PortalSettingsForm(instance=settings_obj)

    ctx.update(
        {
            "settings_obj": settings_obj,
            "form": form,
            "can_edit_settings": can_edit_settings,
        }
    )
    return render(request, "portal/general_settings.html", ctx)


@login_required
def mail_config_view(request):
    """View and update outbound SMTP and inbound IMAP QCC mailbox settings independently."""
    can_view_outgoing = request.user.has_perm("portal.view_outgoingmailconfig")
    can_view_incoming = request.user.has_perm("portal.view_incomingmailconfig")
    if not (can_view_outgoing or can_view_incoming):
        raise PermissionDenied("You do not have permission to view email configuration.")
    can_edit_outgoing = can_view_outgoing and (
            request.user.has_perm("portal.change_outgoingmailconfig")
            or request.user.has_perm("portal.add_outgoingmailconfig")
    )
    can_edit_incoming = can_view_incoming and (
            request.user.has_perm("portal.change_incomingmailconfig")
            or request.user.has_perm("portal.add_incomingmailconfig")
    )

    ctx = _shell_context(request, "mail_config")
    out_cfg = (
        OutgoingMailConfig.objects.order_by("-updated_at").first()
        if can_view_outgoing
        else None
    )
    in_cfg = (
        IncomingMailConfig.objects.order_by("-updated_at").first()
        if can_view_incoming
        else None
    )

    clean_imap_url, existing_imap_pw = _split_imap_url(in_cfg.url if in_cfg else "")
    if request.method == "GET" and clean_imap_url:
        try:
            parsed_check = urlsplit(
                clean_imap_url if "://" in clean_imap_url else f"imap+ssl://{clean_imap_url}"
            )
            _ = parsed_check.port
        except ValueError as exc:
            messages.warning(
                request,
                f"Saved IMAP URL '{clean_imap_url}' has an invalid port ({exc}). "
                "Please update it to a valid host:port (e.g. imap.canna-compliance.eu:993).",
            )
    has_smtp_pw = bool(out_cfg and out_cfg.password)
    has_imap_pw = bool(existing_imap_pw)

    outgoing_initial = {
        "smtp_server": out_cfg.host if out_cfg else "",
        "smtp_port": out_cfg.port if out_cfg else 587,
        "admin_mailbox_email": out_cfg.username if out_cfg else "",
    }
    incoming_initial = {
        "imap_url": clean_imap_url,
        "doc_fetching_email": in_cfg.username if in_cfg else "",
    }

    outgoing_form = (
        OutgoingMailConfigForm(initial=outgoing_initial, has_smtp_pw=has_smtp_pw)
        if can_view_outgoing
        else None
    )
    incoming_form = (
        IncomingMailConfigForm(initial=incoming_initial, has_imap_pw=has_imap_pw)
        if can_view_incoming
        else None
    )

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save_outgoing":
            if not can_edit_outgoing:
                raise PermissionDenied(
                    "You do not have permission to update outgoing email configuration.")
            outgoing_form = OutgoingMailConfigForm(request.POST,
                                                   has_smtp_pw=has_smtp_pw)
            if outgoing_form.is_valid():
                cd = outgoing_form.cleaned_data
                host = cd["smtp_server"].strip()
                port = cd["smtp_port"]
                username = cd["admin_mailbox_email"].strip()
                new_smtp_pw = cd["admin_mailbox_password"] or (
                    out_cfg.password if out_cfg else "")
                is_connected, conn_error = _check_outgoing_connection(
                    host, port, username, new_smtp_pw
                )
                if out_cfg is None:
                    out_cfg = OutgoingMailConfig(
                        name="Outbound SMTP Relay",
                        host=host,
                        port=port,
                        username=username,
                        password=new_smtp_pw,
                        is_active=is_connected,
                        created_by=request.user,
                        updated_by=request.user,
                    )
                else:
                    out_cfg.host = host
                    out_cfg.port = port
                    out_cfg.username = username
                    out_cfg.password = new_smtp_pw
                    out_cfg.is_active = is_connected
                    out_cfg.updated_by = request.user
                out_cfg.save()
                OutgoingMailConfig.objects.exclude(pk=out_cfg.pk).filter(
                    is_active=True
                ).update(is_active=False)
                _record_activity_event(
                    request.user,
                    "EMAIL_CONFIG_UPDATED",
                    f"Updated Outbound SMTP configuration ({host}:{port}, {username}) — "
                    f"{'Connected' if is_connected else 'Connection failed'}",
                )
                if is_connected:
                    messages.success(
                        request,
                        "Outbound SMTP configuration saved and connection verified.",
                    )
                else:
                    messages.error(
                        request,
                        f"Outbound SMTP configuration saved, but connection failed: {conn_error}",
                    )
                return redirect("mail_config")
        elif action == "save_incoming":
            if not can_edit_incoming:
                raise PermissionDenied(
                    "You do not have permission to update incoming email configuration.")
            incoming_form = IncomingMailConfigForm(request.POST,
                                                   has_imap_pw=has_imap_pw)
            if incoming_form.is_valid():
                cd = incoming_form.cleaned_data
                imap_url = cd["imap_url"].strip()
                username = cd["doc_fetching_email"].strip()
                new_imap_pw = cd["doc_fetching_password"] or existing_imap_pw
                built_url = _build_imap_url(
                    imap_url,
                    username,
                    new_imap_pw,
                )
                is_connected, conn_error = _check_incoming_connection(
                    imap_url, username, new_imap_pw
                )
                if in_cfg is None:
                    in_cfg = IncomingMailConfig(
                        name="Inbound IMAP QCC",
                        url=built_url,
                        username=username,
                        is_active=is_connected,
                        created_by=request.user,
                        updated_by=request.user,
                    )
                else:
                    in_cfg.url = built_url
                    in_cfg.username = username
                    in_cfg.is_active = is_connected
                    in_cfg.updated_by = request.user
                in_cfg.save()
                IncomingMailConfig.objects.exclude(pk=in_cfg.pk).filter(
                    is_active=True
                ).update(is_active=False)
                _record_activity_event(
                    request.user,
                    "EMAIL_CONFIG_UPDATED",
                    f"Updated Inbound IMAP configuration ({imap_url}, {username}) — "
                    f"{'Connected' if is_connected else 'Connection failed'}",
                )
                if is_connected:
                    messages.success(
                        request,
                        "Inbound IMAP configuration saved and connection verified.",
                    )
                else:
                    messages.error(
                        request,
                        f"Inbound IMAP configuration saved, but connection failed: {conn_error}",
                    )
                return redirect("mail_config")
        else:
            if not (can_edit_outgoing or can_edit_incoming):
                raise PermissionDenied(
                    "You do not have permission to update email configuration.")
            messages.error(request, "Invalid email configuration action.")

    ctx.update(
        {
            "can_view_outgoing": can_view_outgoing,
            "can_view_incoming": can_view_incoming,
            "can_edit_outgoing": can_edit_outgoing,
            "can_edit_incoming": can_edit_incoming,
            "outgoing_form": outgoing_form,
            "incoming_form": incoming_form,
            "outgoing_configured": out_cfg is not None,
            "outgoing_connected": bool(out_cfg and out_cfg.is_active),
            "incoming_configured": in_cfg is not None,
            "incoming_connected": bool(in_cfg and in_cfg.is_active),
            "outgoing_updated_at": out_cfg.updated_at if out_cfg else None,
            "incoming_updated_at": in_cfg.updated_at if in_cfg else None,
        }
    )
    return render(request, "portal/mail_config.html", ctx)


_CRON_TASK_DESCRIPTIONS = {
    "portal.tasks.run_fetch_qcc_emails": (
        "Checks incoming QCC emails and processes attached batch certificates."
    ),
    "portal.tasks.run_fetch_qcc_emails_only": (
        "Checks incoming QCC emails and queues new PDF attachments."
    ),
    "portal.tasks.run_process_qcc_queue": (
        "Processes pending batch certificate PDFs waiting in the queue."
    ),
    "portal.tasks.run_prune_task_history": (
        "Removes old completed job history records automatically."
    ),
    "portal.tasks.run_weekly_status_mails": (
        "Sends weekly QCC and document status summary emails to selected groups."
    ),
}


def _schedule_friendly_description(func_path: str | None) -> str:
    """Return a plain-English description for a background job."""
    func = (func_path or "").strip()
    if func in _CRON_TASK_DESCRIPTIONS:
        return _CRON_TASK_DESCRIPTIONS[func]
    if func:
        return func.rsplit(".", 1)[-1].replace("_", " ").strip().capitalize()
    return "Automated background job"


def _format_cron_result(raw_result, *, success: bool = True) -> str:
    """Format worker output or error details into plain, non-technical text."""
    if raw_result is None:
        return ""
    text = str(raw_result).strip()
    if not text:
        return ""

    prune_match = re.fullmatch(
        r"deleted_successful_tasks=(\d+)\s*\(older than (\d+)d\)",
        text,
    )
    if prune_match:
        count = int(prune_match.group(1))
        days = int(prune_match.group(2))
        noun = "record" if count == 1 else "records"
        return f"Removed {count} old completed {noun} (older than {days} days)"

    if text.startswith("Skipped:"):
        return "Skipped — another run of this job was already in progress"
    skip_match = re.match(r"Skipped \(([^)]+)\)", text)
    if skip_match:
        reason_code = skip_match.group(1).strip()
        friendly_reasons = {
            "no_new_data": "No new updates to send",
            "no_recipients": "No recipient roles selected in General Settings",
        }
        return f"Skipped — {friendly_reasons.get(reason_code, reason_code.replace('_', ' '))}"

    kv = dict(re.findall(r"([a-z_]+)=(\d+)", text))
    if kv:
        if "sent" in kv:
            sent = int(kv["sent"])
            failed = int(kv.get("failed", 0))
            qcc_items = int(kv.get("qcc_items", 0))
            other_docs = int(kv.get("other_docs", 0))
            parts = [f"Sent {sent} email{'s' if sent != 1 else ''}"]
            if failed:
                parts[0] += f" ({failed} failed)"
            parts.append(f"{qcc_items} QCC item{'s' if qcc_items != 1 else ''}")
            parts.append(f"{other_docs} other document{'s' if other_docs != 1 else ''}")
            return " · ".join(parts)
        if "unread" in kv:
            unread = int(kv["unread"])
            queued = int(kv.get("queued", 0))
            duplicates = int(kv.get("duplicates", 0))
            email_errors = int(kv.get("email_errors", 0))
            processed = int(kv.get("processed", 0))
            failed = int(kv.get("failed", 0))
            parts = [
                f"{unread} unread email{'s' if unread != 1 else ''}",
                f"{queued} queued",
                f"{processed} processed",
            ]
            if duplicates:
                parts.append(f"{duplicates} duplicate{'s' if duplicates != 1 else ''}")
            if email_errors:
                parts.append(f"{email_errors} email error{'s' if email_errors != 1 else ''}")
            if failed:
                parts.append(f"{failed} failed")
            return " · ".join(parts)
        if "processed" in kv:
            processed = int(kv["processed"])
            failed = int(kv.get("failed", 0))
            return f"{processed} processed · {failed} failed"

    if not success:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            last_line = lines[-1]
            if last_line.startswith("CommandError:"):
                return last_line[len("CommandError:"):].strip()
            return last_line
    return text


def _schedule_cadence_label(schedule: Schedule) -> str:
    """Return a concise human-readable frequency description for a scheduled job."""
    if schedule.schedule_type == Schedule.MINUTES:
        mins = schedule.minutes or 1
        return "Every minute" if mins == 1 else f"Every {mins} minutes"
    if schedule.schedule_type == Schedule.DAILY:
        if schedule.next_run:
            local_nr = timezone.localtime(schedule.next_run)
            time_str = local_nr.strftime("%I:%M %p").lstrip("0")
            return f"Daily at {time_str} UTC"
        return "Daily"
    if schedule.schedule_type == Schedule.WEEKLY:
        if schedule.next_run:
            local_nr = timezone.localtime(schedule.next_run)
            time_str = local_nr.strftime("%I:%M %p").lstrip("0")
            return f"Weekly · {local_nr.strftime('%A')} at {time_str} UTC"
        return "Weekly"
    if schedule.schedule_type == Schedule.CRON:
        return f"Custom schedule ({schedule.cron or '-'})"
    return dict(Schedule.TYPE).get(schedule.schedule_type, schedule.schedule_type)


def _to_aware_current_tz(dt: datetime | None) -> datetime | None:
    """Ensure a datetime from a form input is timezone-aware in the active timezone."""
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _resolve_next_run(
    schedule: Schedule,
    cleaned_data: dict,
    *,
    prev_type: str,
    prev_cron: str | None,
    prev_next_run: datetime | None,
) -> datetime:
    """Compute the next execution timestamp from the edited schedule cadence and time fields."""
    tz = timezone.get_current_timezone()
    now = timezone.localtime(timezone.now(), tz)
    stype = cleaned_data["schedule_type"]
    submitted_next = _to_aware_current_tz(cleaned_data.get("next_run"))
    run_time = cleaned_data.get("run_time")

    if stype == Schedule.DAILY and run_time is not None:
        base_date = (
            timezone.localtime(submitted_next, tz).date()
            if submitted_next
            else now.date()
        )
        if base_date < now.date():
            base_date = now.date()
        candidate = timezone.make_aware(datetime.combine(base_date, run_time), tz)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    if stype == Schedule.WEEKLY and run_time is not None:
        target_day = int(cleaned_data["weekly_day"])
        base_date = (
            timezone.localtime(submitted_next, tz).date()
            if submitted_next
            else now.date()
        )
        if base_date < now.date():
            base_date = now.date()
        days_ahead = (target_day - base_date.weekday()) % 7
        candidate_date = base_date + timedelta(days=days_ahead)
        candidate = timezone.make_aware(datetime.combine(candidate_date, run_time), tz)
        if candidate <= now:
            candidate += timedelta(days=7)
        return candidate

    if stype == Schedule.CRON:
        prev_minute = (
            timezone.localtime(prev_next_run, tz).replace(second=0, microsecond=0)
            if prev_next_run
            else None
        )
        submitted_minute = (
            timezone.localtime(submitted_next, tz).replace(second=0, microsecond=0)
            if submitted_next
            else None
        )
        if submitted_next is not None and submitted_minute != prev_minute:
            return submitted_next
        if prev_type != Schedule.CRON or prev_cron != schedule.cron or submitted_next is None:
            return schedule.calculate_next_run()
        return submitted_next

    if submitted_next is not None:
        return submitted_next
    return timezone.now()


def _build_cron_jobs_context(
    request,
    *,
    schedule_form=None,
    open_modal: str = "",
    editing_schedule: Schedule | None = None,
):
    """Build template context for the Cron & Background Jobs management screen."""
    ctx = _shell_context(request, "cron_jobs")
    can_edit = request.user.has_perm("django_q.change_schedule")
    can_delete = request.user.has_perm("django_q.delete_schedule")

    schedules = list(Schedule.objects.order_by("next_run", "id"))
    task_ids = [s.task for s in schedules if s.task]
    tasks_by_id = {
        t.id: t for t in Task.objects.filter(id__in=task_ids)
    } if task_ids else {}

    schedule_rows = []
    active_count = 0
    for sched in schedules:
        is_active = sched.repeats != 0
        if is_active:
            active_count += 1
        last_task = tasks_by_id.get(sched.task) if sched.task else None
        local_nr = timezone.localtime(sched.next_run) if sched.next_run else None
        schedule_rows.append(
            {
                "schedule": sched,
                "description": _schedule_friendly_description(sched.func),
                "cadence_label": _schedule_cadence_label(sched),
                "is_active": is_active,
                "last_task": last_task,
                "last_result_summary": (
                    _format_cron_result(last_task.result, success=last_task.success)
                    if last_task
                    else ""
                ),
                "kwargs_text": sched.kwargs or "",
                "next_run_input": local_nr.strftime("%Y-%m-%dT%H:%M") if local_nr else "",
                "run_time_input": local_nr.strftime("%H:%M") if local_nr else "02:00",
                "weekly_day_input": str(local_nr.weekday()) if local_nr else "0",
            }
        )

    tab = request.GET.get("tab", "all")
    if tab not in ("all", "success", "failed", "queued"):
        tab = "all"

    if tab == "success":
        recent_tasks = list(Success.objects.order_by("-stopped")[:30])
    elif tab == "failed":
        recent_tasks = list(Failure.objects.order_by("-stopped")[:30])
    else:
        recent_tasks = list(Task.objects.order_by("-stopped")[:30])

    for task in recent_tasks:
        task.friendly_description = _schedule_friendly_description(task.func)
        task.formatted_result = _format_cron_result(task.result, success=task.success)

    retry_seconds = int(getattr(settings, "Q_CLUSTER", {}).get("retry", 600))
    stale_cutoff = timezone.now() - timedelta(seconds=retry_seconds)
    queued_items = list(OrmQ.objects.order_by("lock", "id")[:50])
    for item in queued_items:
        item.friendly_description = _schedule_friendly_description(item.func())
    queued_count = OrmQ.objects.count()
    stale_queued_count = OrmQ.objects.filter(lock__lt=stale_cutoff).count()

    ctx.update(
        {
            "can_edit_schedule": can_edit,
            "can_delete_schedule": can_delete,
            "schedule_rows": schedule_rows,
            "total_schedules": len(schedules),
            "active_schedules": active_count,
            "queued_count": queued_count,
            "stale_queued_count": stale_queued_count,
            "queued_items": queued_items,
            "success_count": Success.objects.count(),
            "failure_count": Failure.objects.count(),
            "recent_tasks": recent_tasks,
            "active_tab": tab,
            "schedule_form": schedule_form or ScheduleConfigForm(),
            "open_modal": open_modal,
            "editing_schedule_id": str(editing_schedule.pk) if editing_schedule else "",
            "editing_schedule_func": editing_schedule.func if editing_schedule else "",
            "editing_schedule_description": (
                _schedule_friendly_description(editing_schedule.func)
                if editing_schedule
                else ""
            ),
            "q_cluster_cfg": getattr(settings, "Q_CLUSTER", {}),
            "stale_cutoff": stale_cutoff,
        }
    )
    return ctx


@login_required
def cron_jobs_view(request):
    """Display Django Q2 scheduled jobs, broker queue state, and execution history."""
    if not request.user.has_perm("django_q.view_schedule"):
        raise PermissionDenied("You do not have permission to view cron schedules.")
    return render(request, "portal/cron_jobs.html", _build_cron_jobs_context(request))


@login_required
@require_POST
def cron_schedule_edit_view(request, schedule_id):
    """Update cadence, run time, next execution time, and active state for an existing Schedule."""
    if not request.user.has_perm("django_q.change_schedule"):
        raise PermissionDenied("You do not have permission to edit cron schedules.")
    schedule = get_object_or_404(Schedule, pk=schedule_id)

    form = ScheduleConfigForm(request.POST)
    if not form.is_valid():
        return render(
            request,
            "portal/cron_jobs.html",
            _build_cron_jobs_context(
                request,
                schedule_form=form,
                open_modal="schedule-dialog",
                editing_schedule=schedule,
            ),
        )

    cd = form.cleaned_data
    prev_type = schedule.schedule_type
    prev_cron = schedule.cron
    prev_next_run = schedule.next_run

    schedule.name = cd["name"]
    schedule.schedule_type = cd["schedule_type"]
    schedule.minutes = cd["minutes"]
    schedule.cron = cd["cron"] or None
    if "kwargs_text" in request.POST:
        schedule.kwargs = cd["kwargs_text"] or None
    schedule.repeats = -1 if cd["is_active"] else 0
    schedule.next_run = _resolve_next_run(
        schedule,
        cd,
        prev_type=prev_type,
        prev_cron=prev_cron,
        prev_next_run=prev_next_run,
    )
    schedule.save()
    _record_activity_event(
        request.user,
        "CRON_SCHEDULE_UPDATED",
        f"Updated scheduled job '{schedule.name or schedule.func}' "
        f"({_schedule_cadence_label(schedule)}, {'Active' if cd['is_active'] else 'Inactive'})",
    )
    messages.success(request, f"Schedule '{schedule.name or schedule.func}' updated.")
    return redirect("cron_jobs")


@login_required
@require_POST
def cron_schedule_toggle_view(request, schedule_id):
    """Activate or deactivate an existing Django Q2 Schedule via its repeats counter."""
    if not request.user.has_perm("django_q.change_schedule"):
        raise PermissionDenied("You do not have permission to update cron schedules.")
    schedule = get_object_or_404(Schedule, pk=schedule_id)
    if schedule.repeats == 0:
        schedule.repeats = -1
        now = timezone.now()
        if schedule.schedule_type == Schedule.CRON:
            schedule.next_run = schedule.calculate_next_run()
        elif schedule.next_run is None or schedule.next_run <= now:
            if schedule.schedule_type == Schedule.DAILY and schedule.next_run is not None:
                local_prev = timezone.localtime(schedule.next_run)
                local_now = timezone.localtime(now)
                candidate = local_now.replace(
                    hour=local_prev.hour,
                    minute=local_prev.minute,
                    second=0,
                    microsecond=0,
                )
                if candidate <= local_now:
                    candidate += timedelta(days=1)
                schedule.next_run = candidate
            elif schedule.schedule_type == Schedule.WEEKLY and schedule.next_run is not None:
                local_prev = timezone.localtime(schedule.next_run)
                local_now = timezone.localtime(now)
                days_ahead = (local_prev.weekday() - local_now.weekday()) % 7
                candidate = (local_now + timedelta(days=days_ahead)).replace(
                    hour=local_prev.hour,
                    minute=local_prev.minute,
                    second=0,
                    microsecond=0,
                )
                if candidate <= local_now:
                    candidate += timedelta(days=7)
                schedule.next_run = candidate
            else:
                schedule.next_run = now
        schedule.save()
        _record_activity_event(
            request.user,
            "CRON_SCHEDULE_UPDATED",
            f"Activated scheduled job '{schedule.name or schedule.func}'",
        )
        messages.success(request, f"Schedule '{schedule.name or schedule.func}' activated.")
    else:
        schedule.repeats = 0
        schedule.save(update_fields=["repeats"])
        _record_activity_event(
            request.user,
            "CRON_SCHEDULE_UPDATED",
            f"Deactivated scheduled job '{schedule.name or schedule.func}'",
        )
        messages.success(request, f"Schedule '{schedule.name or schedule.func}' deactivated.")
    return redirect("cron_jobs")


@login_required
@require_POST
def cron_schedule_run_now_view(request, schedule_id):
    """Enqueue an immediate asynchronous execution for an existing Schedule."""
    if not request.user.has_perm("django_q.change_schedule"):
        raise PermissionDenied("You do not have permission to trigger cron schedules.")
    schedule = get_object_or_404(Schedule, pk=schedule_id)
    if not schedule.func:
        raise PermissionDenied("Schedule has no configured task function.")

    task_kwargs = {}
    if schedule.kwargs:
        try:
            parsed = ast.literal_eval(schedule.kwargs)
            if isinstance(parsed, dict):
                task_kwargs = parsed
        except (SyntaxError, ValueError):
            task_kwargs = {}

    task_id = async_task(
        schedule.func,
        group=schedule.name or str(schedule.pk),
        **task_kwargs,
    )
    schedule.task = task_id
    schedule.save(update_fields=["task"])
    _record_activity_event(
        request.user,
        "CRON_SCHEDULE_TRIGGERED",
        f"Triggered manual run for scheduled job '{schedule.name or schedule.func}'",
    )
    messages.success(
        request,
        f"Queued immediate run for '{schedule.name or schedule.func}'.",
    )
    return redirect("cron_jobs")


@login_required
@require_POST
def cron_schedule_delete_view(request, schedule_id):
    """Delete a scheduled job."""
    if not request.user.has_perm("django_q.delete_schedule"):
        raise PermissionDenied("You do not have permission to delete cron schedules.")
    schedule = get_object_or_404(Schedule, pk=schedule_id)
    label = schedule.name or schedule.func
    schedule.delete()
    _record_activity_event(
        request.user,
        "CRON_SCHEDULE_DELETED",
        f"Deleted scheduled job '{label}'",
    )
    messages.success(request, f"Schedule '{label}' deleted.")
    return redirect("cron_jobs")


@login_required
@require_POST
def cron_ormq_purge_view(request):
    """Remove delayed or specific orphaned queue items when manual recovery is needed."""
    if not request.user.has_perm("django_q.delete_schedule"):
        raise PermissionDenied("You do not have permission to manage queued jobs.")
    ormq_id = (request.POST.get("ormq_id") or "").strip()
    if ormq_id:
        item = get_object_or_404(OrmQ, pk=ormq_id)
        item.delete()
        _record_activity_event(
            request.user,
            "CRON_QUEUE_CLEARED",
            f"Removed queued job #{ormq_id} from pending queue",
        )
        messages.success(request, f"Removed queued job #{ormq_id} from pending queue.")
    else:
        retry_seconds = int(getattr(settings, "Q_CLUSTER", {}).get("retry", 600))
        stale_cutoff = timezone.now() - timedelta(seconds=retry_seconds)
        deleted_count, _ = OrmQ.objects.filter(lock__lt=stale_cutoff).delete()
        _record_activity_event(
            request.user,
            "CRON_QUEUE_CLEARED",
            f"Cleared {deleted_count} delayed job(s) from pending queue",
        )
        messages.success(
            request,
            f"Cleared {deleted_count} delayed job(s) from pending queue.",
        )
    return redirect(f"{reverse('cron_jobs')}?tab=queued")


def healthz_view(request):
    """Lightweight container health check verifying PostgreSQL connectivity."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({"status": "ok"})
    except DatabaseError:
        return JsonResponse({"status": "error"}, status=503)

def _send_weekly_status_mail(request=None):
    """Trigger weekly status digest via shared background task helper."""
    from .tasks import send_weekly_status_mails

    return send_weekly_status_mails(days=7)