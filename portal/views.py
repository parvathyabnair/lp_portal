import imaplib
import io
import mimetypes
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
from django.core.mail import send_mail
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
from django.views.decorators.http import require_POST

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
    ProductCategoryForm,
    ProductForm,
    ProductPackagingForm,
    ProfileUpdateForm,
    is_customer_role_group,
)
from .models import (
    Batch,
    BatchUploadQueue,
    Country,
    Document,
    DocumentType,
    IncomingMailConfig,
    LegalEntity,
    OutgoingMailConfig,
    Product,
    ProductCategory,
    ProductPackaging,
    User,
)
from .qcc_processor import QccValidationError, enqueue_qcc_pdf, process_queue_item
from .tokens import invitation_token_generator


_DEFAULT_CUSTOMER_PERM_CODENAMES = (
    "view_product",
    "view_document",
    "view_batch",
    "view_productcategory",
    "view_productpackaging",
)
_CUSTOMER_READONLY_PERMS = frozenset(_DEFAULT_CUSTOMER_PERM_CODENAMES)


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


def _scoped_batch_queue_queryset(user, is_global, selected_entity_id):
    """
    Return BatchUploadQueue queryset scoped by user permissions:
    """
    return BatchUploadQueue.objects.select_related(
        "matched_product", "doc_type", "matched_batch", "created_by"
    ).order_by("-created_at")


def _scoped_batches_queryset(user, is_global, selected_entity_id):
    """
    Return released Batch queryset scoped by user permissions:
    """
    return (
        Batch.objects.select_related("product", "doc_type", "created_by")
        .filter(status=Batch.Status.RELEASED)
        .order_by("-created_at")
    )


def _assignable_legal_entities_queryset(user):
    """Return legal entities this user is permitted to assign to catalog records."""
    if _is_global_scope(user):
        return LegalEntity.objects.order_by("name")
    return user.legal_entities.order_by("name")


def _has_multiple_legal_entities(user):
    """Return True when the user has access to more than one LegalEntity."""
    return _assignable_legal_entities_queryset(user).count() > 1


def _scoped_master_queryset(model_cls, user, is_global, selected_entity_id):
    """Return entity-scoped ProductCategory or ProductPackaging queryset."""
    qs = model_cls.objects.prefetch_related("legal_entities").order_by("name")
    if is_global:
        if selected_entity_id != "all":
            qs = qs.filter(legal_entities__pk=selected_entity_id)
        return qs.distinct()

    entity_ids = list(user.legal_entities.values_list("pk", flat=True))
    if not entity_ids:
        return model_cls.objects.none()
    return qs.filter(legal_entities__pk__in=entity_ids).distinct()


def _scoped_products_queryset(user, is_global, selected_entity_id, active_only=True):
    """Return products visible to the user based on assigned countries/entities."""
    qs = (
        Product.objects.select_related("category")
        .prefetch_related("legal_entities", "packaging")
        .order_by("name")
    )
    if active_only:
        qs = qs.filter(is_active=True)
    if is_global:
        if selected_entity_id != "all":
            qs = qs.filter(legal_entities__pk=selected_entity_id)
        return qs.distinct()

    entity_ids = list(user.legal_entities.values_list("pk", flat=True))
    if not entity_ids:
        return Product.objects.none()
    return qs.filter(legal_entities__pk__in=entity_ids).distinct()


def _scoped_published_documents_queryset(user, is_global, selected_entity_id):
    """Return published regulatory documents visible within the user's country/entity scope."""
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
    if is_global:
        if selected_entity_id != "all":
            qs = qs.filter(
                Q(country__legal_entity_id=selected_entity_id)
                | Q(country__isnull=True, product__legal_entities__pk=selected_entity_id)
                | Q(
                    country__isnull=True,
                    product__isnull=True,
                    package__legal_entities__pk=selected_entity_id,
                )
            )
        return qs.distinct()

    country_codes = list(user.countries.values_list("code", flat=True))
    entity_ids = list(user.legal_entities.values_list("pk", flat=True))
    if not country_codes and not entity_ids:
        return Document.objects.none()
    return qs.filter(
        Q(country__code__in=country_codes)
        | Q(country__isnull=True, product__legal_entities__pk__in=entity_ids)
        | Q(
            country__isnull=True,
            product__isnull=True,
            package__legal_entities__pk__in=entity_ids,
        )
    ).distinct()


def _scoped_documents_queryset(user, is_global, selected_entity_id):
    """
    Return Document queryset scoped by user permissions:
    - Global scope: all statuses across all or selected legal entities.
    - Reviewers/managers (change/publish/delete_document): all statuses in assigned scope.
    - Uploaders/Suppliers (add_document only): own uploads only (created_by=user).
    - Customers (view_document only): published documents in assigned scope.
    """
    if not is_global and not _can_review_documents(user) and not user.has_perm("portal.add_document"):
        return _scoped_published_documents_queryset(user, is_global, selected_entity_id)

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

    if is_global:
        if selected_entity_id != "all":
            qs = qs.filter(
                Q(country__legal_entity_id=selected_entity_id)
                | Q(country__isnull=True, product__legal_entities__pk=selected_entity_id)
                | Q(
                    country__isnull=True,
                    product__isnull=True,
                    package__legal_entities__pk=selected_entity_id,
                )
                | Q(
                    country__isnull=True,
                    product__isnull=True,
                    package__isnull=True,
                    created_by__legal_entities__pk=selected_entity_id,
                )
            )
        return qs.distinct()

    if _is_uploader_only_document_scope(user, is_global):
        return qs.filter(created_by=user)

    country_codes = list(user.countries.values_list("code", flat=True))
    entity_ids = list(user.legal_entities.values_list("pk", flat=True))
    untagged_filter = Q(
        country__isnull=True,
        product__isnull=True,
        package__isnull=True,
        created_by=user,
    )
    if not country_codes and not entity_ids:
        return qs.filter(untagged_filter)

    return qs.filter(
        Q(country__code__in=country_codes)
        | Q(country__isnull=True, product__legal_entities__pk__in=entity_ids)
        | Q(
            country__isnull=True,
            product__isnull=True,
            package__legal_entities__pk__in=entity_ids,
        )
        | Q(
            country__isnull=True,
            product__isnull=True,
            package__isnull=True,
            created_by__legal_entities__pk__in=entity_ids,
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


_MANAGED_PERM_FILTER = Q(content_type__app_label="portal") | Q(
    content_type__app_label="auth",
    codename__in=("view_group", "change_group"),
)


def _assignable_permissions_queryset(user):
    """
    Return portal + group-matrix permissions this user is allowed to grant.
    Non-superusers can only assign permissions they already hold (prevents escalation).
    """
    base = (
        Permission.objects.filter(_MANAGED_PERM_FILTER)
        .select_related("content_type")
        .order_by("content_type__model", "codename")
    )
    if user.is_superuser:
        return base
    return (
        user.user_permissions.filter(_MANAGED_PERM_FILTER)
        .select_related("content_type")
        .order_by("content_type__model", "codename")
    )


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
        }
        if group_managed_perm_ids.issubset(allowed_ids):
            permitted_group_ids.append(g.pk)
    return Group.objects.filter(pk__in=permitted_group_ids).order_by("name")


def _shell_context(request, active_section):
    """Shared sidebar & topbar context for authenticated portal pages."""
    user = request.user
    is_global = _is_global_scope(user)
    role_label = _user_display_role(user)
    display_name = user.get_full_name() or role_label
    role_greeting = f"Welcome back, {display_name}"

    legal_entities = LegalEntity.objects.all()
    selected_entity_id = request.GET.get("entity", "all")
    if selected_entity_id != "all" and not legal_entities.filter(pk=selected_entity_id).exists():
        selected_entity_id = "all"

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

    if searchable_labels:
        global_search_placeholder = f"Search {', '.join(searchable_labels)}..."
    else:
        global_search_placeholder = "Search portal..."
    return {
        "active_section": active_section,
        "role_label": role_label,
        "role_greeting": role_greeting,
        "is_global": is_global,
        "initials": initials,
        "legal_entities": legal_entities,
        "selected_entity_id": selected_entity_id,
        "user_countries": user.countries.all(),
        "user_entities": user.legal_entities.all(),
        "can_view_dashboard": _can_view_dashboard(user),
        "can_view_products": _can_view_products(user),
        "can_view_documents": _can_view_documents(user),
        "can_view_batches": _can_view_batches(user),
        "global_search_placeholder": global_search_placeholder,
    }

@login_required
def global_search_view(request):
    """Permission-aware and entity/country-scoped global search across portal modules."""
    ctx = _shell_context(request, "search")
    user = request.user
    is_global = ctx["is_global"]
    selected_entity_id = ctx["selected_entity_id"]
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
            can_manage_catalog = (
                user.is_superuser
                or user.has_perm("portal.change_product")
                or user.has_perm("portal.add_product")
            )
            prod_qs = _scoped_products_queryset(
                user, is_global, selected_entity_id, active_only=not can_manage_catalog
            ).filter(
                Q(name__icontains=query)
                | Q(product_code__icontains=query)
                | Q(short_description__icontains=query)
                | Q(description__icontains=query)
            )
            sections["products"] = {
                "count": prod_qs.count(),
                "items": list(prod_qs[:10]),
            }

        if can_search_packaging:
            pkg_qs = _scoped_master_queryset(
                ProductPackaging, user, is_global, selected_entity_id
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
                user, is_global, selected_entity_id
            ).filter(
                Q(title__icontains=query)
                | Q(file__icontains=query)
                | Q(batch_number__icontains=query)
                | Q(product__name__icontains=query)
                | Q(product__product_code__icontains=query)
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
                for u in _scoped_users_queryset(request, is_global, selected_entity_id)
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
            if is_global and selected_entity_id != "all":
                ent_qs = ent_qs.filter(pk=selected_entity_id)
            elif not is_global:
                ent_qs = ent_qs.filter(
                    pk__in=user.legal_entities.values_list("pk", flat=True)
                )
            ent_qs = ent_qs.filter(Q(code__icontains=query) | Q(name__icontains=query))
            sections["entities"] = {
                "count": ent_qs.count(),
                "items": list(ent_qs[:10]),
            }

        if can_search_countries:
            ctry_qs = Country.objects.select_related("legal_entity").order_by("name")
            if is_global and selected_entity_id != "all":
                ctry_qs = ctry_qs.filter(legal_entity_id=selected_entity_id)
            elif not is_global:
                ctry_qs = ctry_qs.filter(
                    legal_entity_id__in=user.legal_entities.values_list("pk", flat=True)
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
    configured = getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
    if configured and configured != "webmaster@localhost":
        return configured
    cfg = OutgoingMailConfig.objects.filter(is_active=True).order_by("-updated_at").first()
    if cfg and "@" in cfg.username:
        return cfg.username
    return configured or "noreply@canna.com"


def _send_portal_email(recipient_email, subject, message):
    """Send a portal notification email without failing requests on SMTP errors."""
    send_mail(
        subject=subject,
        message=message,
        from_email=_resolve_portal_from_email(),
        recipient_list=[recipient_email],
        fail_silently=True,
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
            f"If you have any questions, please contact your regional CANNA team."
        ),
    )


def _scoped_users_queryset(request, is_global, selected_entity_id):
    """Return User queryset scoped to entity/country and role hierarchy visibility."""
    qs = User.objects.prefetch_related(
        "countries", "legal_entities", "groups", "user_permissions"
    ).order_by("-created_at")
    if not request.user.is_superuser:
        qs = qs.filter(is_superuser=False)
    if is_global and selected_entity_id != "all":
        qs = qs.filter(legal_entities__pk=selected_entity_id).distinct()
    elif not is_global:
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
        user_entity_ids = list(request.user.legal_entities.values_list("pk", flat=True))
        user_country_codes = list(request.user.countries.values_list("code", flat=True))
        qs = qs.filter(
            Q(legal_entities__pk__in=user_entity_ids)
            | Q(countries__code__in=user_country_codes)
            | Q(created_by=request.user)
        ).distinct()
    return qs


def _assignable_countries_queryset(request, is_global):
    """Return countries the current user is permitted to assign."""
    qs = Country.objects.select_related("legal_entity").order_by("name")
    if not is_global:
        qs = qs.filter(pk__in=request.user.countries.values_list("pk", flat=True))
    return qs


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
    selected_entity_id = ctx["selected_entity_id"]
    search_query = request.GET.get("q", "").strip()

    all_scoped_users = list(_scoped_users_queryset(request, is_global, selected_entity_id))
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
    for u in all_scoped_users:
        u.has_role_group = len(list(u.groups.all())) > 0
        u.display_role = _user_display_role(u)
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
    assignable_perms = _assignable_permissions_queryset(request.user)
    assignable_groups = _assignable_groups_queryset(request.user, assignable_perms)
    role_groups = list(assignable_groups)
    for grp in role_groups:
        grp.is_customer_role = is_customer_role_group(grp)

    if invite_form is None:
        invite_form = InviteUserForm()
    invite_form.fields["country"].queryset = assignable_countries

    if create_form is None:
        create_form = CreateUserForm(role_queryset=assignable_groups)
    create_form.fields["countries"].queryset = assignable_countries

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
            "role_groups": role_groups,
            "selected_create_countries": selected_create_countries,
            "invite_form": invite_form,
            "create_form": create_form,
            "open_modal": open_modal,
            "last_invite": last_invite,
            "search_query": search_query,
        }
    )
    return ctx


def _users_redirect(status_tab="pending_approval", entity="all"):
    params = {"status": status_tab}
    if entity and entity != "all":
        params["entity"] = entity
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
    ("PRODUCT_CREATED", "Product Created"),
    ("PRODUCT_UPDATED", "Product Updated"),
    ("PRODUCT_ARCHIVED", "Product Archived"),
    ("CATEGORY_CREATED", "Category Created"),
    ("CATEGORY_UPDATED", "Category Updated"),
    ("PACKAGING_CREATED", "Packaging Created"),
    ("PACKAGING_UPDATED", "Packaging Updated"),
    ("BATCH_RELEASED", "Batch Released"),
    ("BATCH_QUARANTINED", "Batch Quarantined"),
    ("BATCH_PDF_UPLOADED", "Batch PDF Queued"),
    ("BATCH_QUEUE_FAILED", "Batch Queue Failed"),
    ("LP_USER_INVITED", "LP User Invited"),
    ("REGISTRATION_RECEIVED", "Registration Received"),
    ("LP_USER_APPROVED", "LP User Approved"),
    ("LP_USER_REJECTED", "LP User Rejected"),
    ("USER_CREATED", "User Created"),
    ("USER_UPDATED", "User Updated"),
    ("USER_DEACTIVATED", "User Deactivated"),
]
_ACTIVITY_ACTION_LABELS = dict(ACTIVITY_ACTION_CHOICES)


def _format_event_entities(entities, allowed_ids=None):
    """Return deduplicated comma-separated LegalEntity names within allowed scope."""
    names = []
    seen = set()
    for le in entities:
        if le is None or le.pk in seen:
            continue
        if allowed_ids is not None and str(le.pk) not in allowed_ids:
            continue
        seen.add(le.pk)
        names.append(le.name)
    return ", ".join(names) if names else "Global"


def _actor_identity(actor):
    """Return (display_name, email) for an AuditModel user reference."""
    if actor is None:
        return "System", ""
    return actor.get_full_name() or actor.email, actor.email


def _is_initial_create(obj):
    return abs((obj.updated_at - obj.created_at).total_seconds()) < 2


def _collect_activity_events(user, is_global, selected_entity_id, per_source_limit=None):
    """
    Collect and sort audit trail events across core domain tables, strictly scoped
    by LegalEntity for Global Admin (optional switcher) and DM/BU Users (assigned entities).
    """
    target_entity_ids = None
    if is_global:
        if selected_entity_id != "all":
            target_entity_ids = [selected_entity_id]
    else:
        user_entity_ids = [str(pk) for pk in user.legal_entities.values_list("pk", flat=True)]
        if not user_entity_ids:
            return []
        if selected_entity_id != "all":
            if selected_entity_id not in user_entity_ids:
                return []
            target_entity_ids = [selected_entity_id]
        else:
            target_entity_ids = user_entity_ids

    allowed_ids_set = set(target_entity_ids) if target_entity_ids is not None else None

    act_docs = (
        Document.objects.select_related(
            "doc_type",
            "country__legal_entity",
            "product",
            "package",
            "created_by",
            "updated_by",
            "reviewed_by",
        )
        .prefetch_related(
            "product__legal_entities",
            "package__legal_entities",
            "created_by__legal_entities",
        )
        .order_by("-updated_at")
    )
    act_batches = (
        Batch.objects.select_related("product", "doc_type", "created_by", "updated_by")
        .prefetch_related("product__legal_entities")
        .order_by("-updated_at")
    )
    act_queue = (
        BatchUploadQueue.objects.select_related(
            "matched_product", "doc_type", "created_by", "updated_by"
        )
        .prefetch_related("matched_product__legal_entities", "created_by__legal_entities")
        .order_by("-updated_at")
    )
    act_users = (
        User.objects.select_related("created_by", "updated_by", "approved_by", "rejected_by")
        .prefetch_related("legal_entities", "countries__legal_entity")
        .order_by("-updated_at")
    )
    act_products = (
        Product.objects.select_related("category", "created_by", "updated_by")
        .prefetch_related("legal_entities")
        .order_by("-updated_at")
    )
    act_categories = (
        ProductCategory.objects.select_related("created_by", "updated_by")
        .prefetch_related("legal_entities")
        .order_by("-updated_at")
    )
    act_packaging = (
        ProductPackaging.objects.select_related("created_by", "updated_by")
        .prefetch_related("legal_entities")
        .order_by("-updated_at")
    )

    if target_entity_ids is not None:
        act_docs = act_docs.filter(
            Q(country__legal_entity_id__in=target_entity_ids)
            | Q(country__isnull=True, product__legal_entities__pk__in=target_entity_ids)
            | Q(
                country__isnull=True,
                product__isnull=True,
                package__legal_entities__pk__in=target_entity_ids,
            )
            | Q(
                country__isnull=True,
                product__isnull=True,
                package__isnull=True,
                created_by__legal_entities__pk__in=target_entity_ids,
            )
        ).distinct()
        act_batches = act_batches.filter(
            product__legal_entities__pk__in=target_entity_ids
        ).distinct()
        act_queue = act_queue.filter(
            Q(matched_product__legal_entities__pk__in=target_entity_ids)
            | Q(
                matched_product__isnull=True,
                created_by__legal_entities__pk__in=target_entity_ids,
            )
        ).distinct()
        act_users = act_users.filter(
            Q(legal_entities__pk__in=target_entity_ids)
            | Q(countries__legal_entity_id__in=target_entity_ids)
        ).distinct()
        act_products = act_products.filter(
            legal_entities__pk__in=target_entity_ids
        ).distinct()
        act_categories = act_categories.filter(
            legal_entities__pk__in=target_entity_ids
        ).distinct()
        act_packaging = act_packaging.filter(
            legal_entities__pk__in=target_entity_ids
        ).distinct()

    if per_source_limit is not None:
        act_docs = act_docs[:per_source_limit]
        act_batches = act_batches[:per_source_limit]
        act_queue = act_queue[:per_source_limit]
        act_users = act_users[:per_source_limit]
        act_products = act_products[:per_source_limit]
        act_categories = act_categories[:per_source_limit]
        act_packaging = act_packaging[:per_source_limit]

    events = []

    def _append_event(timestamp, actor, action, entity_names, details):
        user_name, actor_email = _actor_identity(actor)
        events.append(
            {
                "timestamp": timestamp,
                "user_name": user_name,
                "actor_email": actor_email,
                "action": action,
                "action_label": _ACTIVITY_ACTION_LABELS.get(action, action),
                "entity_names": entity_names,
                "details": details,
            }
        )

    for doc in act_docs:
        doc_entities = []
        if doc.country and doc.country.legal_entity:
            doc_entities.append(doc.country.legal_entity)
        elif doc.product:
            doc_entities.extend(doc.product.legal_entities.all())
        elif doc.package:
            doc_entities.extend(doc.package.legal_entities.all())
        elif doc.created_by:
            doc_entities.extend(doc.created_by.legal_entities.all())

        country_suffix = f" for {doc.country.name} ({doc.country.code})" if doc.country else ""
        if doc.status == Document.Status.PUBLISHED:
            action = "DOCUMENT_PUBLISHED"
            actor = doc.reviewed_by or doc.updated_by or doc.created_by
            ts = doc.published_at or doc.updated_at
            details = f"Published '{doc.title}' ({doc.doc_type_id}){country_suffix}"
        elif doc.status == Document.Status.UNPUBLISHED:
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
            details = f"{verb} '{doc.title}' ({doc.doc_type_id}){country_suffix} — Pending Review"

        _append_event(
            ts,
            actor,
            action,
            _format_event_entities(doc_entities, allowed_ids_set),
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
            _format_event_entities(batch.product.legal_entities.all(), allowed_ids_set),
            f"Batch {batch.batch_number} ({batch.product.name}) — {batch.get_status_display()}",
        )

    for item in act_queue:
        q_entities = (
            list(item.matched_product.legal_entities.all())
            if item.matched_product
            else (list(item.created_by.legal_entities.all()) if item.created_by else [])
        )
        action = (
            "BATCH_QUEUE_FAILED"
            if item.status == BatchUploadQueue.Status.FAILED
            else "BATCH_PDF_UPLOADED"
        )
        _append_event(
            item.updated_at,
            item.updated_by or item.created_by,
            action,
            _format_event_entities(q_entities, allowed_ids_set),
            f"Batch queue file '{item.filename}' — {item.get_status_display()}",
        )

    for u in act_users:
        u_entities = list(u.legal_entities.all()) + [
            c.legal_entity for c in u.countries.all() if c.legal_entity_id
        ]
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
            details = f"Rejected registration for {u.email}"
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
            _format_event_entities(u_entities, allowed_ids_set),
            details,
        )

    for prod in act_products:
        if not prod.is_active:
            action = "PRODUCT_ARCHIVED"
            state_txt = "Archived"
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
            _format_event_entities(prod.legal_entities.all(), allowed_ids_set),
            f"Product '{prod}' — {state_txt}",
        )

    for cat in act_categories:
        is_new = _is_initial_create(cat)
        _append_event(
            cat.updated_at,
            cat.updated_by or cat.created_by,
            "CATEGORY_CREATED" if is_new else "CATEGORY_UPDATED",
            _format_event_entities(cat.legal_entities.all(), allowed_ids_set),
            f"Category '{cat.name}' ({cat.code}) — {'Created' if is_new else 'Updated'}",
        )

    for pkg in act_packaging:
        is_new = _is_initial_create(pkg)
        _append_event(
            pkg.updated_at,
            pkg.updated_by or pkg.created_by,
            "PACKAGING_CREATED" if is_new else "PACKAGING_UPDATED",
            _format_event_entities(pkg.legal_entities.all(), allowed_ids_set),
            f"Packaging '{pkg.name}' ({pkg.code}) — {'Created' if is_new else 'Updated'}",
        )

    events.sort(key=lambda item: item["timestamp"], reverse=True)
    return events


@login_required
def dashboard_view(request):
    """Render the operational compliance dashboard using permission-based RBAC."""
    user = request.user
    if not _can_view_dashboard(user):
        return redirect(_default_landing_url_name(user))
    ctx = _shell_context(request, "dashboard")
    is_global = ctx["is_global"]
    selected_entity_id = ctx["selected_entity_id"]
    search_query = request.GET.get("q", "").strip()

    can_review_approvals = user.has_perm("portal.approve_user")
    can_view_activity = user.has_perm("portal.view_activity_log")
    can_view_batch_queue = user.has_perm("portal.view_batchuploadqueue")

    user_entity_ids = list(user.legal_entities.values_list("pk", flat=True))
    user_country_codes = list(user.countries.values_list("code", flat=True))

    # Pending LP Approvals
    pending_approvals = User.objects.none()
    if can_review_approvals:
        pending_qs = (
            User.objects.filter(status=User.Status.PENDING_APPROVAL)
            .prefetch_related("countries", "legal_entities")
            .order_by("-created_at")
        )
        if is_global and selected_entity_id != "all":
            pending_qs = pending_qs.filter(legal_entities__pk=selected_entity_id)
        elif not is_global:
            pending_qs = pending_qs.filter(
                Q(legal_entities__pk__in=user_entity_ids)
                | Q(countries__code__in=user_country_codes)
            )
        if search_query:
            pending_qs = pending_qs.filter(
                Q(email__icontains=search_query)
                | Q(company_name__icontains=search_query)
                | Q(first_name__icontains=search_query)
                | Q(last_name__icontains=search_query)
            )
        pending_approvals = pending_qs.distinct()[:10]

    # Unpublished / Pending Review Documents count (only if user can view documents)
    unpublished_docs_count = 0
    if user.has_perm("portal.view_document"):
        unpublished_docs_count = (
            _scoped_documents_queryset(user, is_global, selected_entity_id)
            .exclude(status=Document.Status.PUBLISHED)
            .count()
        )

    # Recent Batch Upload Queue
    recent_batch_queue = BatchUploadQueue.objects.none()
    if can_view_batch_queue:
        queue_qs = _scoped_batch_queue_queryset(user, is_global, selected_entity_id)
        if search_query:
            queue_qs = queue_qs.filter(
                Q(filename__icontains=search_query)
                | Q(extracted_batch_number__icontains=search_query)
                | Q(matched_product__name__icontains=search_query)
            )
        recent_batch_queue = queue_qs[:8]

    # Recent Activity derived from AuditModel timestamps across core tables
    recent_activity = []
    if can_view_activity:
        recent_activity = _collect_activity_events(
            user, is_global, selected_entity_id, per_source_limit=8
        )[:8]

    can_view_products = ctx["can_view_products"]
    can_view_documents = ctx["can_view_documents"]
    can_view_batches = ctx["can_view_batches"]

    customer_products_count = 0
    customer_documents_count = 0
    recent_published_docs = Document.objects.none()

    if can_view_products:
        customer_products_count = _scoped_products_queryset(
            user, is_global, selected_entity_id
        ).count()
    if can_view_documents:
        scoped_docs = _scoped_documents_queryset(
            user, is_global, selected_entity_id
        ).order_by("-published_at", "-created_at")
        customer_documents_count = scoped_docs.count()
        recent_published_docs = scoped_docs[:6]

    ctx.update(
        {
            "can_review_approvals": can_review_approvals,
            "can_view_activity": can_view_activity,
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
            "show_customer_overview": not (
                can_review_approvals or can_view_activity or can_view_batch_queue
            )
            and (can_view_products or can_view_documents or can_view_batches),
        }
    )
    return render(request, "portal/dashboard.html", ctx)


home_view = dashboard_view


_ACTIVITY_PAGE_SIZE = 20


@login_required
@permission_required("portal.view_activity_log", raise_exception=True)
def activity_log_view(request):
    """Dedicated filterable, paginated Activity Log scoped by legal_entities."""
    ctx = _shell_context(request, "activity")
    is_global = ctx["is_global"]
    selected_entity_id = ctx["selected_entity_id"]

    available_entities = (
        LegalEntity.objects.order_by("name")
        if is_global
        else request.user.legal_entities.order_by("name")
    )

    events = _collect_activity_events(
        request.user,
        is_global,
        selected_entity_id,
    )

    search_query = request.GET.get("q", "").strip()
    selected_action = request.GET.get("action", "").strip()
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()
    date_from = parse_date(date_from_raw) if date_from_raw else None
    date_to = parse_date(date_to_raw) if date_to_raw else None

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
            or q_lower in e["entity_names"].lower()
            or q_lower in e["details"].lower()
        ]

    paginator = Paginator(events, _ACTIVITY_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    query_params = request.GET.copy()
    query_params.pop("page", None)
    pagination_query = query_params.urlencode()

    ctx.update(
        {
            "page_obj": page_obj,
            "activity_entries": page_obj.object_list,
            "total_events": paginator.count,
            "available_entities": available_entities,
            "action_choices": ACTIVITY_ACTION_CHOICES,
            "selected_action": selected_action,
            "search_query": search_query,
            "date_from": date_from_raw,
            "date_to": date_to_raw,
            "pagination_query": pagination_query,
            "has_active_filters": bool(
                search_query
                or selected_action
                or date_from_raw
                or date_to_raw
                or selected_entity_id != "all"
            ),
        }
    )
    return render(request, "portal/activity_log.html", ctx)


@login_required
@permission_required("portal.view_user", raise_exception=True)
def users_view(request):
    """Render Users & Approvals management page."""
    status_tab = request.GET.get("status", "pending_approval")
    return render(
        request,
        "portal/users.html",
        _build_users_context(request, status_tab=status_tab),
    )


@login_required
@require_POST
@permission_required("portal.invite_user", raise_exception=True)
def invite_user_view(request):
    """Invite an LP user via email only mandatory; sends onboarding link."""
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

    country = form.cleaned_data.get("country")
    if country:
        invited_user.countries.set([country])

    invite_url = _send_invitation_email(request, invited_user)
    request.session["last_invite_link"] = {
        "email": invited_user.email,
        "url": invite_url,
    }
    messages.success(request, f"Invitation sent to {invited_user.email}.")
    return _users_redirect("invited", request.POST.get("entity", "all"))


@login_required
@require_POST
@permission_required("portal.add_user", raise_exception=True)
def create_user_view(request):
    """Create a user directly with mandatory Company Name and Role Template."""
    is_global = _is_global_scope(request.user)
    assignable_perms = _assignable_permissions_queryset(request.user)
    assignable_groups = _assignable_groups_queryset(request.user, assignable_perms)

    form = CreateUserForm(
        request.POST,
        role_queryset=assignable_groups,
    )
    form.fields["countries"].queryset = _assignable_countries_queryset(request, is_global)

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
    new_user = User.objects.create_user(
        email=form.cleaned_data["email"],
        password=form.cleaned_data["password"],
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

    countries = form.cleaned_data.get("countries")
    if countries:
        new_user.countries.set(countries)

    messages.success(request, f"Created user {new_user.email}.")
    return _users_redirect("active", request.POST.get("entity", "all"))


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
                request.POST.get("entity", "all"),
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

    selected_codes = request.POST.getlist("countries")
    allowed_countries = _assignable_countries_queryset(request, is_global).filter(
        pk__in=selected_codes
    )
    target.countries.set(allowed_countries)

    messages.success(request, f"Updated {target.email}.")
    return _users_redirect(
        request.POST.get("status_tab", "pending_approval"),
        request.POST.get("entity", "all"),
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
            request.POST.get("entity", "all"),
        )
    _activate_approved_user(request, target, request.user)

    messages.success(request, f"Approved and activated {target.email}.")
    return _users_redirect(
        request.POST.get("status_tab", "pending_approval"),
        request.POST.get("entity", "all"),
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
        request.POST.get("entity", "all"),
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
                request.POST.get("entity", "all"),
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
        request.POST.get("entity", "all"),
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
    return _users_redirect("invited", request.POST.get("entity", "all"))


@login_required
def products_view(request):
    """Products Catalog scoped to assigned countries/entities (with visibility filter for managers)."""
    if not _can_view_products(request.user):
        raise PermissionDenied

    ctx = _shell_context(request, "products")
    can_manage_catalog = request.user.is_superuser or request.user.has_perm(
        "portal.change_product"
    ) or request.user.has_perm("portal.add_product")

    visibility = request.GET.get("visibility", "all" if can_manage_catalog else "active")
    if not can_manage_catalog:
        visibility = "active"

    base_products = _scoped_products_queryset(
        request.user,
        ctx["is_global"],
        ctx["selected_entity_id"],
        active_only=not can_manage_catalog,
    )
    if can_manage_catalog:
        if visibility == "active":
            base_products = base_products.filter(is_active=True)
        elif visibility == "archived":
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
            | Q(product_code__icontains=search_query)
            | Q(short_description__icontains=search_query)
            | Q(description__icontains=search_query)
        )

    ctx.update(
        {
            "products": products_qs,
            "total_products_count": base_products.count(),
            "categories": category_rows,
            "selected_category": selected_category,
            "search_query": search_query,
            "can_manage_catalog": can_manage_catalog,
            "visibility": visibility,
            "show_legal_entities": _has_multiple_legal_entities(request.user),
        }
    )
    return render(request, "portal/products.html", ctx)


@login_required
def product_detail_view(request, slug):
    """Product detail view showing instructions, packaging sizes, and published docs."""
    if not _can_view_products(request.user):
        raise PermissionDenied

    ctx = _shell_context(request, "products")
    can_manage_catalog = request.user.is_superuser or request.user.has_perm(
        "portal.change_product"
    ) or request.user.has_perm("portal.add_product")
    scoped_products = _scoped_products_queryset(
        request.user,
        ctx["is_global"],
        ctx["selected_entity_id"],
        active_only=not can_manage_catalog,
    )
    product = get_object_or_404(scoped_products, slug=slug)

    can_see_non_published = (
        ctx["is_global"]
        or _can_review_documents(request.user)
        or _is_uploader_only_document_scope(request.user, ctx["is_global"])
    )
    can_publish_docs = request.user.is_superuser or request.user.has_perm(
        "portal.publish_document"
    )
    if not ctx["is_global"]:
        user_entity_ids = list(request.user.legal_entities.values_list("pk", flat=True))
        packaging_variants = (
            product.packaging.filter(legal_entities__pk__in=user_entity_ids)
            .distinct()
            .order_by("name")
        )
    elif ctx["selected_entity_id"] != "all":
        packaging_variants = (
            product.packaging.filter(legal_entities__pk=ctx["selected_entity_id"])
            .distinct()
            .order_by("name")
        )
    else:
        packaging_variants = product.packaging.all().order_by("name")

    linked_docs = Document.objects.none()
    if ctx["can_view_documents"]:
        scoped_docs = _scoped_documents_queryset(
            request.user, ctx["is_global"], ctx["selected_entity_id"]
        )
        packaging_ids = list(packaging_variants.values_list("pk", flat=True))
        linked_docs = scoped_docs.filter(
            Q(product=product) | Q(product__isnull=True, package_id__in=packaging_ids)
        ).distinct()
        if can_publish_docs:
            linked_docs = _attach_publish_conflicts(linked_docs)

    show_legal_entities = _has_multiple_legal_entities(request.user)
    ctx.update(
        {
            "product": product,
            "packaging_variants": packaging_variants,
            "product_entities": (
                product.legal_entities.all().order_by("name")
                if show_legal_entities
                else LegalEntity.objects.none()
            ),
            "show_legal_entities": show_legal_entities,
            "linked_documents": linked_docs,
            "can_manage_catalog": can_manage_catalog,
            "can_see_non_published": can_see_non_published,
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
                    prev.status = Document.Status.UNPUBLISHED
                    prev.published_at = None
                    prev.reviewed_by = actor
                    prev.updated_by = actor
                    prev.save()
                    replaced_titles.append(prev.title)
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
        request.user, ctx["is_global"], ctx["selected_entity_id"]
    )

    if ctx["is_global"]:
        available_countries = Country.objects.order_by("name")
        if ctx["selected_entity_id"] != "all":
            available_countries = available_countries.filter(
                legal_entity_id=ctx["selected_entity_id"]
            )
        show_country = (
            ctx["legal_entities"].count() > 1
            or available_countries.count() > 1
        )
    else:
        available_countries = request.user.countries.order_by("name")
        show_country = (
            request.user.legal_entities.count() > 1
            or available_countries.count() > 1
        )

    search_query = request.GET.get("q", "").strip()
    selected_country = request.GET.get("country", "").strip() if show_country else ""
    selected_doc_type = request.GET.get("doc_type", "").strip()
    selected_category = request.GET.get("category", "").strip()
    selected_status = request.GET.get("status", "").strip() if can_see_non_published else ""

    if selected_country:
        docs_qs = docs_qs.filter(country__code=selected_country)
    if selected_doc_type:
        docs_qs = docs_qs.filter(doc_type__code=selected_doc_type)
    if selected_category:
        docs_qs = docs_qs.filter(product__category__code=selected_category)
    if selected_status in (
        Document.Status.PENDING_REVIEW,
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
            | Q(product__product_code__icontains=search_query)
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
            ctx["selected_entity_id"],
            active_only=not can_see_non_published,
        )
    ).distinct().order_by("name")

    can_publish_docs = request.user.is_superuser or request.user.has_perm(
        "portal.publish_document"
    )
    documents_list = (
        _attach_publish_conflicts(docs_qs) if can_publish_docs else docs_qs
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

    entity_ids = list(user.legal_entities.values_list("pk", flat=True))
    country_codes = list(user.countries.values_list("code", flat=True))

    prod_q = Q(is_active=True, legal_entities__pk__in=entity_ids) if entity_ids else Q(pk__in=[])
    if instance is not None and instance.product_id:
        prod_q |= Q(pk=instance.product_id)
    products_qs = (
        Product.objects.filter(prod_q)
        .select_related("category")
        .order_by("name")
        .distinct()
    )

    pkg_q = Q(legal_entities__pk__in=entity_ids) if entity_ids else Q(pk__in=[])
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
    """Upload a regulatory PDF with dynamic DocumentType tag mapping (defaults to Pending Review)."""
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
            status=Document.Status.PENDING_REVIEW,
            published_at=None,
            reviewed_by=None,
            created_by=request.user,
            updated_by=request.user,
        )
        messages.success(
            request,
            f"Uploaded '{doc.title}' ({doc.doc_type.code}) as Pending Review.",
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
        document.doc_type = cd["doc_type"]
        document.title = cd["title"]
        document.product = cd.get("product")
        document.package = cd.get("package")
        document.country = cd.get("country")
        document.batch_number = cd.get("batch_number", "")
        if cd.get("file"):
            document.file = cd["file"]
        target_status = cd.get("status") or document.status
        replaced = _apply_document_status(document, target_status, request.user)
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
    """Toggle or set Document status (PENDING_REVIEW / PUBLISHED / UNPUBLISHED) atomically within scope."""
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

    replaced = _apply_document_status(document, target_status, request.user)
    if target_status == Document.Status.PUBLISHED:
        if replaced:
            messages.success(
                request,
                f"Published '{document.title}' and automatically unpublished previous version '{', '.join(replaced)}'.",
            )
        else:
            messages.success(request, f"Published '{document.title}'.")
    elif target_status == Document.Status.UNPUBLISHED:
        messages.success(request, f"Unpublished '{document.title}'.")
    else:
        messages.success(request, f"Moved '{document.title}' to Pending Review.")

    return _safe_next_redirect(request, "documents")


@login_required
@require_POST
@permission_required("portal.delete_document", raise_exception=True)
def document_delete_view(request, doc_id):
    """Delete a regulatory document within user scope."""
    is_global = _is_global_scope(request.user)
    scoped_docs = _scoped_documents_queryset(request.user, is_global, "all")
    document = get_object_or_404(scoped_docs, pk=doc_id)
    title = document.title
    code = document.doc_type_id
    document.delete()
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
        scoped_products = _scoped_products_queryset(request.user, is_global, "all")
        product = get_object_or_404(scoped_products, pk=product_id)
        packaging_ids = list(product.packaging.values_list("pk", flat=True))
        docs = list(
            scoped_docs.filter(
                Q(product=product) | Q(product__isnull=True, package_id__in=packaging_ids)
            ).distinct()
        )
        zip_base = product.product_code or slugify(product.name) or "product"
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
            raise Http404("Packaging variant not found.")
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
            request.user, ctx["is_global"], ctx["selected_entity_id"]
        )[:50]
        if can_view_batch_documents
        else Batch.objects.none()
    )
    if can_view_batch_logs:
        logs_qs = _scoped_batch_queue_queryset(
            request.user, ctx["is_global"], ctx["selected_entity_id"]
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

    is_customer_profile = (
        not user.is_superuser
        and not user.is_staff
        and (is_customer_role_group(user.groups.first()) or not _can_view_dashboard(user))
    )

    ctx.update(
        {
            "profile_form": profile_form,
            "password_form": password_form,
            "is_customer_profile": is_customer_profile,
        }
    )
    return render(request, "portal/profile.html", ctx)


def _entities_redirect(entity="all"):
    if entity and entity != "all":
        return redirect(f"{reverse('entities')}?{urlencode({'entity': entity})}")
    return redirect("entities")


def _build_entities_context(
    request,
    entity_form=None,
    country_form=None,
    open_modal="",
    edit_action="",
    edit_target_code="",
):
    """Build template context for the Entities & Countries management screen."""
    ctx = _shell_context(request, "entities")
    is_global = ctx["is_global"]
    selected_entity_id = ctx["selected_entity_id"]
    search_query = request.GET.get("q", "").strip()

    entities_qs = LegalEntity.objects.prefetch_related("countries").order_by("name")
    countries_qs = Country.objects.select_related("legal_entity").order_by("name")

    if is_global and selected_entity_id != "all":
        entities_qs = entities_qs.filter(pk=selected_entity_id)
        countries_qs = countries_qs.filter(legal_entity_id=selected_entity_id)
    elif not is_global:
        user_entity_ids = list(request.user.legal_entities.values_list("pk", flat=True))
        entities_qs = entities_qs.filter(pk__in=user_entity_ids)
        countries_qs = countries_qs.filter(legal_entity_id__in=user_entity_ids)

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

    ctx.update(
        {
            "entities_list": entities_qs,
            "countries_list": countries_qs,
            "entity_form": entity_form or LegalEntityForm(),
            "country_form": country_form or CountryForm(),
            "open_modal": open_modal,
            "edit_action": edit_action,
            "edit_target_code": edit_target_code,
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
    return _entities_redirect(request.POST.get("entity", "all"))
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
            ),
        )

    entity.code = form.cleaned_data["code"]
    entity.name = form.cleaned_data["name"]
    entity.updated_by = request.user
    entity.save()
    messages.success(request, f"Updated legal entity {entity.name} ({entity.code}).")
    return _entities_redirect(request.POST.get("entity", "all"))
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
    return _entities_redirect(request.POST.get("entity", "all"))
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
    return _entities_redirect(request.POST.get("entity", "all"))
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
    return _entities_redirect(request.POST.get("entity", "all"))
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
    return _entities_redirect(request.POST.get("entity", "all"))


PERMISSION_MATRIX_MODULES = [
    ("Legal Entities", "view_legalentity", "add_legalentity", "change_legalentity", "delete_legalentity", None),
    ("Countries", "view_country", "add_country", "change_country", "delete_country", None),
    ("Product Categories", "view_productcategory", "add_productcategory", "change_productcategory", "delete_productcategory", None),
    ("Products", "view_product", "add_product", "change_product", "delete_product", None),
    ("Packaging Variants", "view_productpackaging", "add_productpackaging", "change_productpackaging", "delete_productpackaging", None),
    ("Document Types", "view_documenttype", "add_documenttype", "change_documenttype", "delete_documenttype", None),
    ("Documents", "view_document", "add_document", "change_document", "delete_document", "publish_document"),
    ("Batches", "view_batch", "add_batch", "change_batch", "delete_batch", None),
    ("Batch Document Logs", "view_batchuploadqueue", "add_batchuploadqueue", "change_batchuploadqueue", "delete_batchuploadqueue", None),
    ("Users", "view_user", "add_user", "change_user", "delete_user", None),
    ("Permissions Matrix (Groups)", "view_group", None, "change_group", None, None),
    ("LP Invitations & Approvals", None, "invite_user", None, None, "approve_user"),
    ("Global Workspace Scope", "view_all_entities", None, None, None, None),
    ("Activity Log", "view_activity_log", None, None, None, None),
    ("Outgoing Email Config", "view_outgoingmailconfig", "add_outgoingmailconfig", "change_outgoingmailconfig", "delete_outgoingmailconfig", None),
    ("Incoming Email Config", "view_incomingmailconfig", "add_incomingmailconfig", "change_incomingmailconfig", "delete_incomingmailconfig", None),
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
            "matrix_rows": matrix_rows,
            "group_form": group_form or GroupCreateForm(),
            "open_modal": open_modal,
            "can_create_groups": request.user.is_superuser,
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

def _catalog_master_redirect(url_name, entity="all"):
    if entity and entity != "all":
        return redirect(f"{reverse(url_name)}?{urlencode({'entity': entity})}")
    return redirect(url_name)


def _catalog_master_link_info(obj, is_global, user_entity_ids):
    """Collect linked products/documents and entity IDs using a Category or Packaging Variant."""
    all_products = list(obj.products.all())
    total_products = len(all_products)
    if is_global:
        visible_products = all_products
    else:
        visible_products = [
            p
            for p in all_products
            if any(le.pk in user_entity_ids for le in p.legal_entities.all())
        ]

    preview_names = [str(p) for p in visible_products[:5]]
    hidden_count = total_products - len(preview_names)

    all_docs = list(obj.documents.all()) if hasattr(obj, "documents") else []
    total_docs = len(all_docs)

    used_entity_ids = set()
    for prod in all_products:
        for le in prod.legal_entities.all():
            used_entity_ids.add(le.pk)
    for doc in all_docs:
        if doc.country_id and doc.country.legal_entity_id:
            used_entity_ids.add(doc.country.legal_entity_id)
    existing_entity_ids = {le.pk for le in obj.legal_entities.all()}
    used_entity_ids &= existing_entity_ids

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
            f"active legal entity will affect those linked items."
        )

    return {
        "total_links": total_links,
        "used_entity_ids": used_entity_ids,
        "warning_text": warning_text,
    }


def _catalog_master_edit_warning(obj, cleaned_data, is_global, user_entity_ids):
    """Return a confirmation warning string if editing a linked record changes key identifiers."""
    info = _catalog_master_link_info(obj, is_global, user_entity_ids)
    if info["total_links"] == 0:
        return None

    code_changed = cleaned_data["code"].strip().upper() != (obj.code or "").strip().upper()
    name_changed = cleaned_data["name"].strip() != (obj.name or "").strip()
    submitted_entity_ids = {le.pk for le in cleaned_data["legal_entities"]}
    existing_entity_ids = set(obj.legal_entities.values_list("pk", flat=True))
    removed_used_ids = (existing_entity_ids - submitted_entity_ids) & info["used_entity_ids"]

    if not (code_changed or name_changed or removed_used_ids):
        return None

    changed_parts = []
    if code_changed:
        changed_parts.append("code")
    if name_changed:
        changed_parts.append("name")
    if removed_used_ids:
        removed_codes = ", ".join(
            LegalEntity.objects.filter(pk__in=removed_used_ids)
            .order_by("code")
            .values_list("code", flat=True)
        )
        changed_parts.append(f"legal entity access ({removed_codes})")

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
        model_cls, request.user, is_global, ctx["selected_entity_id"]
    )
    prefetch_fields = ["legal_entities", "products__legal_entities"]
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

    assignable_entities = _assignable_legal_entities_queryset(request.user)
    show_legal_entities = assignable_entities.count() > 1
    user_entity_ids = set(assignable_entities.values_list("pk", flat=True))
    items_list = list(items_qs)
    for item in items_list:
        info = _catalog_master_link_info(item, is_global, user_entity_ids)
        item.linked_count = info["total_links"]
        item.linked_warning = info["warning_text"]
        item.used_entity_ids_csv = ",".join(
            str(pk) for pk in sorted(info["used_entity_ids"], key=str)
        )

    edit_target_used_entities = ""
    edit_target_linked_warning = ""
    if edit_target is not None:
        target_info = _catalog_master_link_info(edit_target, is_global, user_entity_ids)
        edit_target_linked_warning = target_info["warning_text"]
        edit_target_used_entities = ",".join(
            str(pk) for pk in sorted(target_info["used_entity_ids"], key=str)
        )
    ctx.update(
        {
            "catalog_tab": active_tab,
            "items_list": items_list,
            "assignable_entities": assignable_entities,
            "show_legal_entities": show_legal_entities,
            "master_form": form or form_cls(entity_queryset=assignable_entities),
            "open_modal": open_modal,
            "edit_action": edit_action,
            "edit_target": edit_target,
            "edit_target_used_entities": edit_target_used_entities,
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
    assignable_entities = _assignable_legal_entities_queryset(request.user)
    is_global = _is_global_scope(request.user)
    user_entity_ids = set(assignable_entities.values_list("pk", flat=True))
    form = form_cls(
        request.POST,
        instance=instance,
        entity_queryset=assignable_entities,
    )
    if instance is not None and model_cls is ProductCategory and form.is_valid():
        old_entity_ids = set(instance.legal_entities.values_list("pk", flat=True))
        new_entity_ids = {le.pk for le in form.cleaned_data["legal_entities"]}
        removed_entity_ids = old_entity_ids - new_entity_ids
        if removed_entity_ids:
            blocking_products = [
                prod.product_code
                for prod in instance.products.prefetch_related("legal_entities")
                if set(prod.legal_entities.values_list("pk", flat=True)) & removed_entity_ids
            ]
            if blocking_products:
                form.add_error(
                    "legal_entities",
                    f"Cannot remove legal entity access while product(s) {', '.join(sorted(blocking_products)[:5])} depend on this {label}.",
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
            instance, form.cleaned_data, is_global, user_entity_ids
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

    obj.legal_entities.set(form.cleaned_data["legal_entities"])
    messages.success(request, f"{verb} {label} {obj.name} ({obj.code}).")
    return _catalog_master_redirect(url_name, request.POST.get("entity", "all"))


def _handle_catalog_master_delete(request, model_cls, obj_id, url_name, label):
    """Shared delete handler for entity-scoped master records."""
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
    return _catalog_master_redirect(url_name, request.POST.get("entity", "all"))


@login_required
def product_categories_view(request):
    """List Product Categories scoped to the user's legal entities."""
    if not (
        request.user.has_perm("portal.view_productcategory")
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
            active_only=not (
                request.user.is_superuser
                or request.user.has_perm("portal.change_product")
                or request.user.has_perm("portal.add_product")
            ),
        )
        packaging = (
            ProductPackaging.objects.prefetch_related("legal_entities")
            .filter(slug=slug, products__in=visible_products)
            .distinct()
            .first()
        )
    if packaging is None:
        raise Http404("Packaging variant not found.")

    back_product = None
    back_product_ref = request.GET.get("product", "").strip()
    if back_product_ref and _can_view_products(request.user):
        scoped_products = _scoped_products_queryset(
            request.user, ctx["is_global"], "all", active_only=False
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
            request.user, ctx["is_global"], ctx["selected_entity_id"]
        )
        linked_docs = scoped_docs.filter(package=packaging).distinct()

    if ctx["is_global"]:
        available_countries = Country.objects.order_by("name")
        if ctx["selected_entity_id"] != "all":
            available_countries = available_countries.filter(
                legal_entity_id=ctx["selected_entity_id"]
            )
        show_country = (
            ctx["legal_entities"].count() > 1
            or available_countries.count() > 1
        )
    else:
        available_countries = request.user.countries.order_by("name")
        show_country = (
            request.user.legal_entities.count() > 1
            or available_countries.count() > 1
        )

    ctx.update(
        {
            "packaging": packaging,
            "packaging_entities": packaging.legal_entities.all().order_by("name"),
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
        "packaging variant",
        "product_packaging_edit",
    )


@login_required
@require_POST
@permission_required("portal.change_productpackaging", raise_exception=True)
def product_packaging_edit_view(request, packaging_id):
    """Update an entity-scoped ProductPackaging variant."""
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
        "packaging variant",
        "product_packaging_edit",
        instance=packaging,
    )


@login_required
@require_POST
@permission_required("portal.delete_productpackaging", raise_exception=True)
def product_packaging_delete_view(request, packaging_id):
    """Delete an unlinked ProductPackaging variant."""
    return _handle_catalog_master_delete(
        request, ProductPackaging, packaging_id, "product_packaging", "packaging variant"
    )


def _product_form_querysets(user):
    """Return legal-entity-scoped querysets for ProductForm."""
    is_global = _is_global_scope(user)
    return (
        _assignable_legal_entities_queryset(user),
        _scoped_master_queryset(ProductCategory, user, is_global, "all"),
        _scoped_master_queryset(ProductPackaging, user, is_global, "all"),
    )


def _product_form_entity_maps(categories_qs, packaging_qs):
    """Map category and packaging UUID strings to allowed LegalEntity UUID lists for UI filtering."""
    category_entity_map = {
        str(cat.pk): [str(le.pk) for le in cat.legal_entities.all()]
        for cat in categories_qs
    }
    packaging_entity_map = {
        str(pkg.pk): [str(le.pk) for le in pkg.legal_entities.all()]
        for pkg in packaging_qs
    }
    return category_entity_map, packaging_entity_map


@login_required
@permission_required("portal.add_product", raise_exception=True)
def product_create_view(request):
    """Create a new Product in the catalog."""
    ctx = _shell_context(request, "products")
    entities_qs, categories_qs, packaging_qs = _product_form_querysets(request.user)

    form = ProductForm(
        request.POST or None,
        request.FILES or None,
        entity_queryset=entities_qs,
        category_queryset=categories_qs,
        packaging_queryset=packaging_qs,
    )

    if request.method == "POST" and form.is_valid():
        product = Product.objects.create(
            product_code=form.cleaned_data["product_code"],
            name=form.cleaned_data["name"],
            category=form.cleaned_data["category"],
            short_description=form.cleaned_data.get("short_description", "").strip(),
            description=form.cleaned_data.get("description", "").strip(),
            usage_instructions=form.cleaned_data.get("usage_instructions", "").strip(),
            image=form.cleaned_data.get("image") or None,
            is_active=bool(form.cleaned_data.get("is_active")),
            created_by=request.user,
            updated_by=request.user,
        )
        product.legal_entities.set(form.cleaned_data["legal_entities"])
        product.packaging.set(form.cleaned_data.get("packaging") or [])
        messages.success(request, f"Created product {product.name} ({product.product_code}).")
        return redirect("product_detail", slug=product.slug)

    cat_map, pkg_map = _product_form_entity_maps(categories_qs, packaging_qs)
    ctx.update(
        {
            "form": form,
            "product": None,
            "is_edit": False,
            "category_entity_map": cat_map,
            "packaging_entity_map": pkg_map,
        }
    )
    return render(request, "portal/product_form.html", ctx)


@login_required
@permission_required("portal.change_product", raise_exception=True)
def product_edit_view(request, slug):
    """Edit an existing Product or update its active/archived visibility."""
    ctx = _shell_context(request, "products")
    scoped_products = _scoped_products_queryset(
        request.user, ctx["is_global"], "all", active_only=False
    )
    product = get_object_or_404(scoped_products, slug=slug)
    entities_qs, categories_qs, packaging_qs = _product_form_querysets(request.user)

    initial = {
        "product_code": product.product_code,
        "name": product.name,
        "category": product.category_id,
        "legal_entities": list(product.legal_entities.values_list("pk", flat=True)),
        "packaging": list(product.packaging.values_list("pk", flat=True)),
        "short_description": product.short_description,
        "description": product.description,
        "usage_instructions": product.usage_instructions,
        "is_active": product.is_active,
    }

    form = ProductForm(
        request.POST or None,
        request.FILES or None,
        initial=initial,
        instance=product,
        entity_queryset=entities_qs,
        category_queryset=categories_qs,
        packaging_queryset=packaging_qs,
    )

    if request.method == "POST" and form.is_valid():
        product.product_code = form.cleaned_data["product_code"]
        product.name = form.cleaned_data["name"]
        product.category = form.cleaned_data["category"]
        product.short_description = form.cleaned_data.get("short_description", "").strip()
        product.description = form.cleaned_data.get("description", "").strip()
        product.usage_instructions = form.cleaned_data.get("usage_instructions", "").strip()
        product.is_active = bool(form.cleaned_data.get("is_active"))
        if request.POST.get("clear_image") == "1":
            product.image = None
        elif form.cleaned_data.get("image"):
            product.image = form.cleaned_data["image"]
        product.updated_by = request.user
        product.save()

        product.legal_entities.set(form.cleaned_data["legal_entities"])
        product.packaging.set(form.cleaned_data.get("packaging") or [])
        messages.success(request, f"Updated product {product.name} ({product.product_code}).")
        return redirect("product_detail", slug=product.slug)

    cat_map, pkg_map = _product_form_entity_maps(categories_qs, packaging_qs)
    ctx.update(
        {
            "form": form,
            "product": product,
            "is_edit": True,
            "category_entity_map": cat_map,
            "packaging_entity_map": pkg_map,
        }
    )
    return render(request, "portal/product_form.html", ctx)


@login_required
@require_POST
@permission_required("portal.change_product", raise_exception=True)
def product_toggle_active_view(request, product_id):
    """Archive or publish (activate) a Product in the catalog."""
    is_global = _is_global_scope(request.user)
    scoped_products = _scoped_products_queryset(
        request.user, is_global, "all", active_only=False
    )
    product = get_object_or_404(scoped_products, pk=product_id)
    product.is_active = not product.is_active
    product.updated_by = request.user
    product.save()
    state_label = "Published" if product.is_active else "Archived"
    messages.success(request, f"{state_label} {product}.")

    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect("products")


@login_required
@require_POST
@permission_required("portal.delete_product", raise_exception=True)
def product_delete_view(request, product_id):
    """Delete an unreferenced Product or advise archiving when protected."""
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
            f"Cannot delete {label} because batches are linked to it. Archive it instead.",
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


def healthz_view(request):
    """Lightweight container health check verifying PostgreSQL connectivity."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({"status": "ok"})
    except DatabaseError:
        return JsonResponse({"status": "error"}, status=503)
