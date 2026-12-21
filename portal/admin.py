from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group
from django.utils.translation import gettext_lazy as _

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
    ProductCountry,
    ProductPackaging,
    User,
)


class CountryInline(admin.TabularInline):
    model = Country
    extra = 1
    fields = ("code", "name")


@admin.register(LegalEntity)
class LegalEntityAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "created_at")
    search_fields = ("code", "name")
    inlines = [CountryInline]


@admin.register(Country)
class CountryAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "legal_entity", "created_at")
    list_filter = ("legal_entity",)
    search_fields = ("code", "name")


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    ordering = ("email",)
    list_display = (
        "email",
        "company_name",
        "status",
        "is_staff",
        "is_active",
    )
    list_filter = ("status", "countries", "legal_entities", "is_staff", "is_active")
    search_fields = ("email", "company_name", "first_name", "last_name")
    filter_horizontal = ("countries", "groups", "user_permissions")
    readonly_fields = ("legal_entities",)

    fieldsets = (
        (None, {"fields": ("email", "password")}),
        (
            _("Profile & Organization"),
            {
                "fields": (
                    "company_name",
                    "first_name",
                    "last_name",
                    "phone",
                    "countries",
                    "legal_entities",
                )
            },
        ),
        (
            _("Approval & Status"),
            {
                "fields": (
                    "status",
                    "approved_by",
                    "approved_at",
                    "rejected_by",
                    "rejected_at",
                    "rejection_reason",
                )
            },
        ),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
    )

    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "company_name",
                    "countries",
                    "status",
                    "password1",
                    "password2",
                ),
            },
        ),
    )


@admin.register(DocumentType)
class DocumentTypeAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "has_batch_no",
        "has_country",
        "has_product",
        "has_packaging",
    )
    search_fields = ("code", "name")


@admin.register(ProductCategory)
class ProductCategoryAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "created_at")
    list_filter = ("countries",)
    search_fields = ("code", "name")
    filter_horizontal = ("countries",)


@admin.register(ProductPackaging)
class ProductPackagingAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "created_at")
    list_filter = ("countries",)
    search_fields = ("code", "name")
    filter_horizontal = ("countries",)


class ProductCountryInline(admin.TabularInline):
    model = ProductCountry
    extra = 1
    fields = ("country", "is_published")


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "is_active", "created_at")
    list_filter = ("category", "countries", "is_active")
    search_fields = ("name",)
    filter_horizontal = ("packaging",)
    inlines = [ProductCountryInline]


@admin.register(ProductCountry)
class ProductCountryAdmin(admin.ModelAdmin):
    list_display = ("product", "country", "is_published", "updated_at")
    list_filter = ("is_published", "country", "country__legal_entity")
    search_fields = ("product__name", "country__name", "country__code")


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    list_display = ("title", "doc_type", "product", "country", "batch_number", "status", "published_at")
    list_filter = ("status", "doc_type", "country")
    search_fields = ("title", "batch_number", "product__name")


@admin.register(Batch)
class BatchAdmin(admin.ModelAdmin):
    list_display = (
        "batch_number",
        "product",
        "doc_type",
        "status",
        "production_date",
        "expiry_date",
    )
    list_filter = ("status", "doc_type", "product")
    search_fields = ("batch_number", "product__name")


@admin.register(BatchUploadQueue)
class BatchUploadQueueAdmin(admin.ModelAdmin):
    list_display = (
        "filename",
        "status",
        "extracted_batch_number",
        "matched_product",
        "matched_batch",
        "created_at",
    )
    list_filter = ("status", "doc_type")
    search_fields = ("filename", "extracted_batch_number")


@admin.register(OutgoingMailConfig)
class OutgoingMailConfigAdmin(admin.ModelAdmin):
    list_display = ("name", "host", "port", "username", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "host", "username")


@admin.register(IncomingMailConfig)
class IncomingMailConfigAdmin(admin.ModelAdmin):
    list_display = ("name", "username", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "username", "url")


admin.site.unregister(Group)


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin):
    """Prevent deletion of role groups that still have assigned users."""

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.user_set.exists():
            return False
        return super().has_delete_permission(request, obj=obj)

    def delete_queryset(self, request, queryset):
        blocked = [g for g in queryset if g.user_set.exists()]
        if blocked:
            names = ", ".join(g.name for g in blocked)
            self.message_user(
                request,
                f"Cannot delete group(s) with assigned users: {names}.",
                level=messages.ERROR,
            )
            queryset = queryset.exclude(pk__in=[g.pk for g in blocked])
        if queryset.exists():
            super().delete_queryset(request, queryset)
