import uuid
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from .models import (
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


class LPProfileInline(admin.StackedInline):
    model = LPProfile
    can_delete = False
    verbose_name_plural = "LP Profile"
    fk_name = "user"
    extra = 0


@admin.register(LegalEntity)
class LegalEntityAdmin(admin.ModelAdmin):
    list_display = ["name", "code", "countries_count", "created_at"]
    search_fields = ["name", "code"]

    @admin.display(description="Assigned Countries")
    def countries_count(self, obj):
        return ", ".join(obj.countries.values_list("code", flat=True)) or "None"


@admin.register(ProductCategory)
class ProductCategoryAdmin(admin.ModelAdmin):
    list_display = ["name", "code", "created_at"]
    search_fields = ["name", "code"]


@admin.register(User)
class CustomUserAdmin(BaseUserAdmin):
    ordering = ["email"]
    list_display = ["email", "get_company", "role", "status", "country", "legal_entity", "is_staff"]
    list_filter = ["role", "status", "country", "legal_entity", "is_staff"]
    search_fields = ["email", "first_name", "last_name", "lp_profile__company_name"]
    inlines = [LPProfileInline]

    fieldsets = (
        (None, {"fields": ("email", "password")}),
        (_("Personal Info"), {"fields": ("first_name", "last_name")}),
        (_("Role, Country & Legal Entity"), {"fields": ("role", "status", "country", "legal_entity", "business_unit")}),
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
                "fields": ("email", "password", "role", "status", "country", "legal_entity"),
            },
        ),
    )

    actions = ["approve_users", "deactivate_users"]

    @admin.display(description="Company")
    def get_company(self, obj):
        return obj.lp_profile.company_name if hasattr(obj, "lp_profile") else "-"

    @admin.action(description="Approve & Activate selected users")
    def approve_users(self, request, queryset):
        count = 0
        now = timezone.now()
        for user in queryset:
            user.status = User.AccountStatus.ACTIVE
            user.save(update_fields=["status"])
            if hasattr(user, "lp_profile"):
                user.lp_profile.approved_by = request.user
                user.lp_profile.approved_at = now
                user.lp_profile.rejection_reason = ""
                user.lp_profile.save(update_fields=["approved_by", "approved_at", "rejection_reason"])
            count += 1
        self.message_user(request, f"{count} user(s) approved and activated.")

    @admin.action(description="Deactivate selected users")
    def deactivate_users(self, request, queryset):
        updated = queryset.update(status=User.AccountStatus.DEACTIVATED)
        self.message_user(request, f"{updated} user(s) deactivated.")


@admin.register(LPProfile)
class LPProfileAdmin(admin.ModelAdmin):
    list_display = ["company_name", "user_email", "country", "phone", "approved_by", "approved_at"]
    search_fields = ["company_name", "user__email", "phone"]
    list_filter = ["country", "user__status"]

    @admin.display(description="User Email")
    def user_email(self, obj):
        return obj.user.email


@admin.register(BusinessUnit)
class BusinessUnitAdmin(admin.ModelAdmin):
    list_display = ["name", "code", "created_at"]
    search_fields = ["name", "code"]


@admin.register(Country)
class CountryAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "legal_entity", "default_language"]
    search_fields = ["name", "code"]
    list_filter = ["legal_entity", "default_language"]


@admin.register(Language)
class LanguageAdmin(admin.ModelAdmin):
    list_display = ["code", "name"]
    search_fields = ["name", "code"]


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ["product_code", "name", "category", "is_active", "external_erp_id", "created_at"]
    search_fields = ["product_code", "name", "external_erp_id"]
    list_filter = ["category", "is_active", "countries"]
    filter_horizontal = ["countries"]


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    list_display = ["title", "doc_type", "product", "country", "language", "version", "effective_date"]
    list_filter = ["doc_type", "country", "language", "product"]
    search_fields = ["title", "product__name", "product__product_code"]


@admin.register(Batch)
class BatchAdmin(admin.ModelAdmin):
    list_display = ["batch_number", "product", "status", "production_date", "expiry_date", "certificate"]
    list_filter = ["status", "product"]
    search_fields = ["batch_number", "product__name", "product__product_code"]
