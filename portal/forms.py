import ast
from pathlib import Path
from urllib.parse import urlsplit

from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _
from django_q.models import Schedule, validate_cron

from .models import (
    Country,
    Document,
    DocumentType,
    LegalEntity,
    PortalSettings,
    Product,
    ProductCategory,
    ProductPackaging,
    User,
    find_case_insensitive_conflict,
)


_BASE_INPUT_CLASS = (
    "w-full min-h-11 rounded border border-[#BFD9D7] px-3 py-2 text-sm "
    "text-[#00685E] placeholder:text-[#80B4AF] focus:border-[#00685E] focus-visible:outline-2 "
    "focus-visible:outline-offset-2 focus-visible:outline-[#00685E]"
)


def _apply_input_classes(form, extra_classes=None):
    """Apply consistent Tailwind classes and ARIA error attributes to form widgets."""
    extra_classes = extra_classes or {}
    for name, field in form.fields.items():
        if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
            continue
        extra = extra_classes.get(name, "")
        existing = field.widget.attrs.get("class", "")
        field.widget.attrs["class"] = f"{_BASE_INPUT_CLASS} {extra} {existing}".strip()
        if form.is_bound and form.errors.get(name):
            field.widget.attrs["aria-invalid"] = "true"
            field.widget.attrs["aria-describedby"] = f"id_{name}_error"


def _validate_unique_ci_value(
    model_cls,
    field_name,
    value,
    instance,
    error_template,
    label=None,
    *,
    uppercase=False,
):
    """Normalize value and raise ValidationError when another row matches case-insensitively."""
    exclude_pk = instance.pk if instance is not None else None
    cleaned, exists = find_case_insensitive_conflict(
        model_cls,
        field_name,
        value,
        exclude_pk=exclude_pk,
        uppercase=uppercase,
    )
    if exists:
        params = {"value": cleaned, "code": cleaned, "name": cleaned}
        if label is not None:
            params["label"] = label
        raise forms.ValidationError(error_template, params=params)
    return cleaned


def _validate_unique_upper_code(model_cls, field_name, value, instance, label):
    """Normalize a master-data code to uppercase and enforce uniqueness."""
    return _validate_unique_ci_value(
        model_cls,
        field_name,
        value,
        instance,
        _("%(label)s with code '%(code)s' already exists."),
        label=label,
        uppercase=True,
    )


def is_customer_role_group(group):
    """Return True when the Role Template matches the configured default customer group."""
    if not group:
        return False
    try:
        configured_id = (
            PortalSettings.objects.filter(pk=PortalSettings.SINGLETON_PK)
            .values_list("default_customer_group_id", flat=True)
            .first()
        )
    except Exception:
        configured_id = None
    if configured_id is not None:
        return group.pk == configured_id
    return group.name.strip().lower() == "customer (lp user)"


def is_bu_role_group(group):
    """Return True when the Role Template corresponds to Business Unit (BU)."""
    if not group:
        return False
    return group.name.strip().lower() in (
        "bu user",
        "business unit",
        "business unit (bu)",
    )


def is_global_role_group(group):
    """Return True when the Role Template grants portal.view_all_entities."""
    if not group:
        return False
    return any(
        p.content_type.app_label == "portal" and p.codename == "view_all_entities"
        for p in group.permissions.all()
    )


def _clean_required_company_name(value):
    """Normalize and enforce a non-empty company name."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise forms.ValidationError(_("Please enter a company name."))
    return cleaned


def _validate_password_confirmation(
    form,
    cleaned,
    *,
    password_field="password",
    confirm_field="confirm_password",
    message=_("Password and confirmation do not match."),
):
    """Add a field error when password confirmation does not match."""
    pw = cleaned.get(password_field)
    confirm = cleaned.get(confirm_field)
    if pw and confirm and pw != confirm:
        form.add_error(confirm_field, message)
    return cleaned


class LoginForm(forms.Form):
    """Email and password authentication form."""

    email = forms.EmailField(
        label=_("Email address"),
        widget=forms.EmailInput(
            attrs={
                "id": "id_email",
                "autocomplete": "username",
                "spellcheck": "false",
                "enterkeyhint": "next",
                "placeholder": "user@company.com",
                "required": True,
            }
        ),
    )
    password = forms.CharField(
        label=_("Password"),
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "id": "id_password",
                "autocomplete": "current-password",
                "enterkeyhint": "done",
                "placeholder": "••••••••",
                "required": True,
            }
        ),
    )
    remember_me = forms.BooleanField(
        label=_("Remember me"),
        required=False,
    )

    def __init__(self, request=None, *args, **kwargs):
        self.request = request
        self.user_cache = None
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned_data = super().clean()
        email = cleaned_data.get("email")
        password = cleaned_data.get("password")

        if email and password:
            self.user_cache = authenticate(
                self.request, username=email, password=password
            )
            if self.user_cache is None:
                raise forms.ValidationError(
                    _("Invalid email address or password."),
                    code="invalid_login",
                )
            if not self.user_cache.is_active:
                raise forms.ValidationError(
                    _("This account is inactive."),
                    code="inactive",
                )
            if (
                not self.user_cache.is_superuser
                and self.user_cache.status != User.Status.ACTIVE
            ):
                raise forms.ValidationError(
                    _("Your account is currently '%(status)s' and cannot sign in yet."),
                    code="status_blocked",
                    params={"status": self.user_cache.get_status_display()},
                )
        return cleaned_data

    def get_user(self):
        return self.user_cache


class CustomerRegistrationForm(forms.Form):
    """Customer / LP registration form for invited onboarding and access requests."""

    first_name = forms.CharField(
        label=_("First name"),
        max_length=150,
        required=True,
        widget=forms.TextInput(
            attrs={
                "id": "id_first_name",
                "autocomplete": "given-name",
                "enterkeyhint": "next",
                "required": True,
            }
        ),
    )
    last_name = forms.CharField(
        label=_("Last name"),
        max_length=150,
        required=False,
        widget=forms.TextInput(
            attrs={
                "id": "id_last_name",
                "autocomplete": "family-name",
                "enterkeyhint": "next",
            }
        ),
    )
    company_name = forms.CharField(
        label=_("Company name"),
        max_length=255,
        required=True,
        widget=forms.TextInput(
            attrs={
                "id": "id_company_name",
                "autocomplete": "organization",
                "enterkeyhint": "next",
                "required": True,
            }
        ),
        error_messages={"required": _("Please enter your company name.")},
    )
    email = forms.EmailField(
        label=_("Email"),
        required=True,
        widget=forms.EmailInput(
            attrs={
                "id": "id_email",
                "autocomplete": "username",
                "spellcheck": "false",
                "enterkeyhint": "next",
                "required": True,
            }
        ),
    )
    country = forms.ModelChoiceField(
        label=_("Operating country"),
        queryset=Country.objects.select_related("legal_entity").order_by("name"),
        required=True,
        empty_label=_("Select operating country"),
        widget=forms.Select(
            attrs={
                "id": "id_country",
                "autocomplete": "country-name",
                "required": True,
            }
        ),
        error_messages={"required": _("Please select your operating country.")},
    )
    password = forms.CharField(
        label=_("Password"),
        min_length=8,
        strip=False,
        required=True,
        widget=forms.PasswordInput(
            attrs={
                "id": "id_password",
                "autocomplete": "new-password",
                "minlength": "8",
                "enterkeyhint": "next",
                "placeholder": "Minimum 8 characters",
                "required": True,
            }
        ),
    )
    confirm_password = forms.CharField(
        label=_("Confirm password"),
        min_length=8,
        strip=False,
        required=True,
        widget=forms.PasswordInput(
            attrs={
                "id": "id_confirm_password",
                "autocomplete": "new-password",
                "minlength": "8",
                "enterkeyhint": "done",
                "placeholder": "Repeat password",
                "required": True,
            }
        ),
    )

    def __init__(self, *args, invited_user=None, **kwargs):
        self.invited_user = invited_user
        super().__init__(*args, **kwargs)
        # Allow completion even if no countries exist yet in an unseeded DB
        if not self.fields["country"].queryset.exists():
            self.fields["country"].required = False
            self.fields["country"].widget.attrs.pop("required", None)

        _apply_input_classes(
            self,
            extra_classes={
                "country": "bg-white",
                "password": "pr-14",
                "confirm_password": "pr-14",
            },
        )

    def clean_email(self):
        email = User.objects.normalize_email(self.cleaned_data["email"]).strip()
        if self.invited_user is not None:
            if email.lower() != self.invited_user.email.lower():
                raise forms.ValidationError(
                    _("Please enter the invited email address (%(email)s)."),
                    params={"email": self.invited_user.email},
                )
            return self.invited_user.email
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(
                _("An account with this email address already exists.")
            )
        return email

    def clean_company_name(self):
        return _clean_required_company_name(self.cleaned_data.get("company_name"))

    def clean(self):
        return _validate_password_confirmation(
            self,
            super().clean(),
            password_field="password",
            confirm_field="confirm_password",
            message=_("Password and confirmation do not match."),
        )

    def save(self):
        first_name = self.cleaned_data["first_name"].strip()
        last_name = (self.cleaned_data.get("last_name") or "").strip()
        company_name = self.cleaned_data["company_name"]
        country = self.cleaned_data.get("country")
        password = self.cleaned_data["password"]

        if self.invited_user is not None:
            user = self.invited_user
            user.first_name = first_name
            user.last_name = last_name
            user.company_name = company_name
            user.set_password(password)
            user.status = User.Status.PENDING_APPROVAL
            user.is_active = True
            user.updated_by = user
            user.save()
        else:
            user = User.objects.create_user(
                email=self.cleaned_data["email"],
                password=password,
                first_name=first_name,
                last_name=last_name,
                company_name=company_name,
                status=User.Status.PENDING_APPROVAL,
                is_active=True,
                is_staff=False,
                is_superuser=False,
            )

        if country:
            user.countries.set([country])
        return user


class InviteUserForm(forms.Form):
    """Admin/BU invite form: email only mandatory, default role auto-assigned, single optional country."""

    first_name = forms.CharField(label=_("First Name"), max_length=150, required=False)
    last_name = forms.CharField(label=_("Last Name"), max_length=150, required=False)
    email = forms.EmailField(label=_("Work Email"), required=True)
    phone = forms.CharField(label=_("Phone"), max_length=50, required=False)
    country = forms.ModelChoiceField(
        label=_("Assigned Country"),
        queryset=Country.objects.select_related("legal_entity").all(),
        required=False,
        empty_label=_("— Select a country (optional) —"),
        widget=forms.Select,
    )

    def clean_email(self):
        email = User.objects.normalize_email(self.cleaned_data["email"])
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(
                _("A user with this email address already exists.")
            )
        return email


class CreateUserForm(forms.Form):
    """Direct user creation form with mandatory First Name, Company Name, and Role Template."""

    first_name = forms.CharField(
        label=_("First Name"),
        max_length=150,
        required=True,
        error_messages={"required": _("Please enter a first name.")},
    )
    last_name = forms.CharField(label=_("Last Name"), max_length=150, required=False)
    company_name = forms.CharField(
        label=_("Company Name"),
        max_length=255,
        required=True,
        error_messages={"required": _("Please enter a company name.")},
    )
    email = forms.EmailField(label=_("Email"), required=True)
    role = forms.ModelChoiceField(
        label=_("Role Template (Group)"),
        queryset=Group.objects.all().order_by("name"),
        required=True,
        empty_label=_("Select a role template"),
        error_messages={"required": _("Please select a mandatory Role Template.")},
    )
    phone = forms.CharField(label=_("Phone"), max_length=50, required=False)
    legal_entities = forms.ModelMultipleChoiceField(
        label=_("Legal Entities"),
        queryset=LegalEntity.objects.order_by("name"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    countries = forms.ModelMultipleChoiceField(
        label=_("Countries"),
        queryset=Country.objects.select_related("legal_entity").all(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(
        self,
        data=None,
        *args,
        role_queryset=None,
        **kwargs,
    ):
        # Single-country <select> submits "" when left on the empty option; drop blanks before field cleaning.
        if data is not None and "countries" in data:
            if hasattr(data, "getlist"):
                data = data.copy()
                data.setlist("countries", [v for v in data.getlist("countries") if v])
            elif isinstance(data, dict):
                raw_countries = data.get("countries")
                if isinstance(raw_countries, (list, tuple)):
                    data = {**data, "countries": [v for v in raw_countries if v]}
                elif raw_countries == "":
                    data = {**data, "countries": []}
        super().__init__(data, *args, **kwargs)
        base_qs = role_queryset if role_queryset is not None else Group.objects.order_by("name")
        internal_ids = [g.pk for g in base_qs if not is_customer_role_group(g)]
        self.fields["role"].queryset = base_qs.filter(pk__in=internal_ids)

    def clean_role(self):
        role = self.cleaned_data.get("role")
        if role and is_customer_role_group(role):
            raise forms.ValidationError(
                _("Customer role accounts must be onboarded via Invite User rather than Create Internal User.")
            )
        return role

    def clean_company_name(self):
        return _clean_required_company_name(self.cleaned_data.get("company_name"))

    def clean_email(self):
        email = User.objects.normalize_email(self.cleaned_data["email"])
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(
                _("A user with this email address already exists.")
            )
        return email

    def clean(self):
        cleaned = super().clean()
        role = cleaned.get("role")
        countries = cleaned.get("countries")
        legal_entities = cleaned.get("legal_entities")
        if role and is_bu_role_group(role) and (not countries or not countries.exists()) and legal_entities:
            countries = self.fields["countries"].queryset.filter(
                legal_entity__in=legal_entities
            ).distinct()
            cleaned["countries"] = countries
        return cleaned


class ProfileUpdateForm(forms.Form):
    """Self-service profile contact update form for authenticated users."""

    first_name = forms.CharField(label=_("First name"), max_length=150, required=True)
    last_name = forms.CharField(label=_("Last name"), max_length=150, required=False)
    phone = forms.CharField(label=_("Phone number"), max_length=50, required=False)
    company_name = forms.CharField(
        label=_("Company name"),
        max_length=255,
        required=True,
        error_messages={"required": _("Please enter your company name.")},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(self)

    def clean_company_name(self):
        return _clean_required_company_name(self.cleaned_data.get("company_name"))


class CustomerPasswordChangeForm(forms.Form):
    """Self-service password change form verifying current password."""

    current_password = forms.CharField(
        label=_("Current password"),
        strip=False,
        required=True,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )
    new_password = forms.CharField(
        label=_("New password"),
        min_length=8,
        strip=False,
        required=True,
        widget=forms.PasswordInput(
            attrs={"autocomplete": "new-password", "placeholder": "Minimum 8 characters"}
        ),
    )
    confirm_password = forms.CharField(
        label=_("Confirm new password"),
        min_length=8,
        strip=False,
        required=True,
        widget=forms.PasswordInput(
            attrs={"autocomplete": "new-password", "placeholder": "Repeat new password"}
        ),
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        _apply_input_classes(self)

    def clean_current_password(self):
        current = self.cleaned_data["current_password"]
        if not self.user.check_password(current):
            raise forms.ValidationError(_("Current password is incorrect."))
        return current

    def clean(self):
        return _validate_password_confirmation(
            self,
            super().clean(),
            password_field="new_password",
            confirm_field="confirm_password",
            message=_("New password and confirmation do not match."),
        )


class PasswordResetRequestForm(forms.Form):
    """Request a password reset email from the login page."""

    email = forms.EmailField(
        label=_("Email address"),
        required=True,
        widget=forms.EmailInput(
            attrs={
                "id": "id_email",
                "autocomplete": "username",
                "spellcheck": "false",
                "enterkeyhint": "done",
                "placeholder": "user@company.com",
                "required": True,
            }
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(self)

    def clean_email(self):
        return User.objects.normalize_email(self.cleaned_data["email"]).strip()


class PasswordResetConfirmForm(forms.Form):
    """Set and confirm a new password from a valid password reset link."""

    new_password = forms.CharField(
        label=_("New password"),
        min_length=8,
        strip=False,
        required=True,
        widget=forms.PasswordInput(
            attrs={
                "id": "id_new_password",
                "autocomplete": "new-password",
                "minlength": "8",
                "enterkeyhint": "next",
                "placeholder": "Minimum 8 characters",
                "required": True,
            }
        ),
    )
    confirm_password = forms.CharField(
        label=_("Confirm new password"),
        min_length=8,
        strip=False,
        required=True,
        widget=forms.PasswordInput(
            attrs={
                "id": "id_confirm_password",
                "autocomplete": "new-password",
                "minlength": "8",
                "enterkeyhint": "done",
                "placeholder": "Repeat new password",
                "required": True,
            }
        ),
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        _apply_input_classes(
            self,
            extra_classes={"new_password": "pr-14", "confirm_password": "pr-14"},
        )

    def clean(self):
        return _validate_password_confirmation(
            self,
            super().clean(),
            password_field="new_password",
            confirm_field="confirm_password",
            message=_("New password and confirmation do not match."),
        )

    def save(self):
        self.user.set_password(self.cleaned_data["new_password"])
        self.user.updated_by = self.user
        self.user.save()
        return self.user


class LegalEntityForm(forms.Form):
    """Create or update a CANNA LegalEntity."""

    code = forms.CharField(
        label=_("Entity Code"),
        max_length=50,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., CANNA-CA"}),
    )
    name = forms.CharField(
        label=_("Legal Entity Name"),
        max_length=150,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., CANNA Canada Corp."}),
    )

    def __init__(self, *args, instance=None, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)
        _apply_input_classes(self)

    def clean_code(self):
        return _validate_unique_ci_value(
            LegalEntity,
            "code",
            self.cleaned_data["code"],
            self.instance,
            _("A legal entity with code '%(code)s' already exists."),
            uppercase=True,
        )

    def clean_name(self):
        return _validate_unique_ci_value(
            LegalEntity,
            "name",
            self.cleaned_data["name"],
            self.instance,
            _("A legal entity with name '%(name)s' already exists."),
        )


class CountryForm(forms.Form):
    """Create or update an operating Country and its governing LegalEntity."""

    code = forms.CharField(
        label=_("ISO-2 Code"),
        min_length=2,
        max_length=2,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., CA", "maxlength": "2"}),
    )
    name = forms.CharField(
        label=_("Country Name"),
        max_length=100,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., Canada"}),
    )
    legal_entity = forms.ModelChoiceField(
        label=_("Governing Legal Entity"),
        queryset=LegalEntity.objects.order_by("name"),
        required=True,
        empty_label=_("Select governing legal entity"),
    )

    def __init__(self, *args, instance=None, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)
        if self.instance is not None:
            self.fields["code"].required = False
            self.fields["code"].widget.attrs["readonly"] = True
        _apply_input_classes(self, extra_classes={"legal_entity": "bg-white"})

    def clean_code(self):
        if self.instance is not None:
            return self.instance.code
        code = self.cleaned_data["code"].strip().upper()
        if len(code) != 2 or not code.isalpha():
            raise forms.ValidationError(_("Enter a 2-letter ISO country code (e.g., CA)."))
        return _validate_unique_ci_value(
            Country,
            "code",
            code,
            None,
            _("Country code '%(code)s' already exists."),
            uppercase=True,
        )

    def clean_name(self):
        return _validate_unique_ci_value(
            Country,
            "name",
            self.cleaned_data["name"],
            self.instance,
            _("A country with name '%(name)s' already exists."),
        )


class GroupCreateForm(forms.Form):
    """Superuser-only form to create a new Django Group role template."""

    name = forms.CharField(
        label=_("Group Name"),
        max_length=150,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., Regional Auditor"}),
    )
    copy_from = forms.ModelChoiceField(
        label=_("Copy initial permissions from (optional)"),
        queryset=Group.objects.order_by("name"),
        required=False,
        empty_label=_("— Start with empty permissions —"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(self, extra_classes={"copy_from": "bg-white"})

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if Group.objects.filter(name__iexact=name).exists():
            raise forms.ValidationError(
                _("A group named '%(name)s' already exists."),
                params={"name": name},
            )
        return name

class _CountryScopedCatalogMasterForm(forms.Form):
    """Shared base form for ProductCategory and ProductPackaging master data."""

    model_cls = None
    entity_label = ""

    code = forms.CharField(label=_("Code"), max_length=50, required=True)
    name = forms.CharField(label=_("Name"), max_length=100, required=True)
    description = forms.CharField(
        label=_("Description"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    countries = forms.ModelMultipleChoiceField(
        label=_("Countries"),
        queryset=Country.objects.select_related("legal_entity").order_by("name"),
        required=True,
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": _("Select at least one country.")},
    )
    published_countries = forms.ModelMultipleChoiceField(
        label=_("Published Countries"),
        queryset=Country.objects.select_related("legal_entity").order_by("name"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, *args, instance=None, country_queryset=None, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)
        if country_queryset is not None:
            self.fields["countries"].queryset = country_queryset
        _apply_input_classes(self)

    def clean_code(self):
        return _validate_unique_upper_code(
            self.model_cls, "code", self.cleaned_data["code"], self.instance, self.entity_label
        )

    def clean_name(self):
        return self.cleaned_data["name"].strip()


class ProductCategoryForm(_CountryScopedCatalogMasterForm):
    """Create or update a ProductCategory scoped to operating countries."""

    model_cls = ProductCategory
    entity_label = _("Product category")


class ProductPackagingForm(_CountryScopedCatalogMasterForm):
    """Create or update a ProductPackaging variant scoped to operating countries."""

    model_cls = ProductPackaging
    entity_label = _("Packaging")


class ProductForm(forms.Form):
    """Create or update a Product catalog entry and its visibility."""

    name = forms.CharField(
        label=_("Product Name"),
        max_length=255,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., Terra Vega"}),
    )
    category = forms.ModelChoiceField(
        label=_("Category"),
        queryset=ProductCategory.objects.order_by("name"),
        required=True,
        empty_label=_("Select category"),
    )
    countries = forms.ModelMultipleChoiceField(
        label=_("Countries"),
        queryset=Country.objects.select_related("legal_entity").order_by("name"),
        required=True,
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": _("Select at least one country.")},
    )
    published_countries = forms.ModelMultipleChoiceField(
        label=_("Published Countries"),
        queryset=Country.objects.select_related("legal_entity").order_by("name"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    packaging = forms.ModelMultipleChoiceField(
        label=_("Packaging"),
        queryset=ProductPackaging.objects.order_by("name"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    description = forms.CharField(
        label=_("Description"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    usage_instructions = forms.CharField(
        label=_("Usage Instructions"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

    image = forms.ImageField(
        label=_("Product Image (.png, .jpg, .jpeg, .webp)"),
        required=False,
        widget=forms.FileInput(
            attrs={"accept": ".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp"}
        ),
    )

    def __init__(
        self,
        *args,
        instance=None,
        country_queryset=None,
        category_queryset=None,
        packaging_queryset=None,
        **kwargs,
    ):
        self.instance = instance
        super().__init__(*args, **kwargs)
        if country_queryset is not None:
            self.fields["countries"].queryset = country_queryset
            self.fields["published_countries"].queryset = country_queryset
        if category_queryset is not None:
            self.fields["category"].queryset = category_queryset
        if packaging_queryset is not None:
            self.fields["packaging"].queryset = packaging_queryset
        _apply_input_classes(
            self,
            extra_classes={"category": "bg-white"},
        )
        self.fields["image"].widget.attrs["class"] = (
            "absolute inset-0 w-full h-full opacity-0 cursor-pointer z-10"
        )
        self.fields["image"].widget.attrs["style"] = (
            "position: absolute; inset: 0; width: 100%; height: 100%; "
            "opacity: 0; cursor: pointer; z-index: 10;"
        )

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean_image(self):
        uploaded = self.cleaned_data.get("image")
        if uploaded and hasattr(uploaded, "name"):
            ext = Path(uploaded.name).suffix.lower()
            if ext and ext not in self.ALLOWED_IMAGE_EXTENSIONS:
                raise forms.ValidationError(
                    _("Only PNG, JPG, JPEG, and WebP images are allowed.")
                )
        return uploaded

    def clean(self):
        cleaned = super().clean()
        selected_countries = cleaned.get("countries")
        category = cleaned.get("category")
        packaging_list = cleaned.get("packaging")

        if not selected_countries:
            return cleaned

        selected_country_ids = set(selected_countries.values_list("pk", flat=True))
        published_countries = cleaned.get("published_countries")
        if published_countries is not None:
            cleaned["published_countries"] = published_countries.filter(
                pk__in=selected_country_ids
            )
        selected_names = {c.pk: f"{c.name} ({c.code})" for c in selected_countries}

        if category is not None:
            cat_country_ids = set(category.countries.values_list("pk", flat=True))
            missing_ids = selected_country_ids - cat_country_ids
            if missing_ids:
                missing_labels = ", ".join(
                    sorted(selected_names[pk] for pk in missing_ids if pk in selected_names)
                )
                self.add_error(
                    "category",
                    forms.ValidationError(
                        _(
                            "Category '%(category)s' is not enabled for: %(countries)s."
                        ),
                        params={"category": category.name, "countries": missing_labels},
                    ),
                )

        if packaging_list:
            invalid_pkgs = [
                pkg.name
                for pkg in packaging_list
                if not (set(pkg.countries.values_list("pk", flat=True)) & selected_country_ids)
            ]
            if invalid_pkgs:
                self.add_error(
                    "packaging",
                    forms.ValidationError(
                        _(
                            "Packaging %(pkgs)s do not share any Country selected for this product."
                        ),
                        params={"pkgs": ", ".join(invalid_pkgs)},
                    ),
                )

        return cleaned


class DocumentTypeForm(forms.Form):
    """Create or update a DocumentType and its 4 dynamic metadata tag booleans."""

    code = forms.CharField(
        label=_("Code"),
        max_length=20,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., SDS"}),
    )
    name = forms.CharField(
        label=_("Document Type Name"),
        max_length=100,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "e.g., Safety Data Sheet (SDS)"}),
    )
    description = forms.CharField(
        label=_("Description"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    has_batch_no = forms.BooleanField(label=_("Requires Batch No"), required=False)
    has_country = forms.BooleanField(label=_("Requires Country"), required=False)
    has_product = forms.BooleanField(label=_("Requires Product"), required=False)
    has_packaging = forms.BooleanField(label=_("Requires Packaging"), required=False)

    def __init__(self, *args, instance=None, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)
        _apply_input_classes(self)

    def clean_code(self):
        return _validate_unique_upper_code(
            DocumentType, "code", self.cleaned_data["code"], self.instance, _("Document type")
        )

    def clean_name(self):
        return self.cleaned_data["name"].strip()


_MAX_DOCUMENT_PDF_BYTES = 15 * 1024 * 1024
_PDF_MAGIC_HEADER = b"%PDF-"


def validate_pdf_upload(uploaded_file):
    """Validate .pdf extension, %PDF- magic header, non-empty payload, and 15 MB limit."""
    if uploaded_file is None:
        return None
    filename = (getattr(uploaded_file, "name", "") or "").strip()
    if not filename.lower().endswith(".pdf"):
        raise forms.ValidationError(
            _("Only PDF files (.pdf) are allowed. ZIP archives and other formats are not permitted.")
        )
    file_size = getattr(uploaded_file, "size", None)
    if file_size == 0:
        raise forms.ValidationError(_("The uploaded PDF file is empty."))
    if file_size is not None and file_size > _MAX_DOCUMENT_PDF_BYTES:
        raise forms.ValidationError(_("PDF file size must not exceed 15 MB."))

    try:
        if hasattr(uploaded_file, "seek"):
            uploaded_file.seek(0)
        header = uploaded_file.read(len(_PDF_MAGIC_HEADER))
    finally:
        if hasattr(uploaded_file, "seek"):
            uploaded_file.seek(0)

    if header != _PDF_MAGIC_HEADER:
        raise forms.ValidationError(
            _("Invalid PDF file: file must begin with a valid PDF header (%PDF-).")
        )
    return uploaded_file


class DocumentForm(forms.Form):
    """Upload or edit a regulatory Document with dynamic DocumentType tag validation."""

    doc_type = forms.ModelChoiceField(
        label=_("Document Type"),
        queryset=DocumentType.objects.order_by("name"),
        to_field_name="code",
        required=True,
        empty_label=_("Select document type"),
    )
    title = forms.CharField(
        label=_("Document Title"),
        max_length=255,
        required=True,
        widget=forms.TextInput(
            attrs={"placeholder": "e.g., Terra Vega — Safety Data Sheet (Canada)"}
        ),
    )
    product = forms.ModelChoiceField(
        label=_("Product"),
        queryset=Product.objects.filter(is_active=True).order_by("name"),
        required=False,
        empty_label=_("Select product"),
    )
    package = forms.ModelChoiceField(
        label=_("Packaging"),
        queryset=ProductPackaging.objects.order_by("name"),
        required=False,
        empty_label=_("Select packaging"),
    )
    country = forms.ModelChoiceField(
        label=_("Country"),
        queryset=Country.objects.select_related("legal_entity").order_by("name"),
        required=False,
        empty_label=_("Select country"),
    )
    batch_number = forms.CharField(
        label=_("Batch / Lot Number"),
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Batch Number"}),
    )
    file = forms.FileField(
        label=_("PDF File"),
        required=True,
        widget=forms.FileInput(attrs={"accept": ".pdf,application/pdf"}),
    )

    def __init__(
        self,
        *args,
        instance=None,
        product_queryset=None,
        package_queryset=None,
        country_queryset=None,
        doc_type_queryset=None,
        allow_status_edit=False,
        allow_replace_published=False,
        **kwargs,
    ):
        self.instance = instance
        self.allow_status_edit = allow_status_edit
        self.allow_replace_published = allow_replace_published
        self.conflicting_published_doc = None
        super().__init__(*args, **kwargs)
        if product_queryset is not None:
            self.fields["product"].queryset = product_queryset
        if package_queryset is not None:
            self.fields["package"].queryset = package_queryset
        if country_queryset is not None:
            self.fields["country"].queryset = country_queryset
        if doc_type_queryset is not None:
            self.fields["doc_type"].queryset = doc_type_queryset
        if self.instance is not None:
            self.fields["file"].required = False
            self.fields["file"].label = _("Replace PDF File (optional)")
            if self.allow_status_edit:
                self.fields["status"] = forms.ChoiceField(
                    label=_("Publish Status"),
                    choices=Document.Status.choices,
                    required=False,
                )
                self.fields["confirm_replace"] = forms.BooleanField(
                    label=_("Unpublish the existing active version and publish this document"),
                    required=False,
                )
        extra_classes = {
            "doc_type": "bg-white",
            "product": "bg-white",
            "package": "bg-white",
            "country": "bg-white",
        }
        if "status" in self.fields:
            extra_classes["status"] = "bg-white"
        _apply_input_classes(self, extra_classes=extra_classes)
        self.fields["file"].widget.attrs["class"] = (
            "absolute inset-0 w-full h-full opacity-0 cursor-pointer z-10"
        )
        self.fields["file"].widget.attrs["style"] = (
            "position: absolute; inset: 0; width: 100%; height: 100%; "
            "opacity: 0; cursor: pointer; z-index: 10;"
        )

    def clean_title(self):
        title = (self.cleaned_data.get("title") or "").strip()
        if not title:
            raise forms.ValidationError(_("Document title is required."))
        return title

    def clean_file(self):
        uploaded_file = self.cleaned_data.get("file")
        if not uploaded_file:
            if self.instance is None:
                raise forms.ValidationError(_("Please select a PDF file to upload."))
            return None
        return validate_pdf_upload(uploaded_file)

    def clean(self):
        cleaned = super().clean()
        doc_type = cleaned.get("doc_type")
        if doc_type is None:
            return cleaned

        if doc_type.has_product:
            if not cleaned.get("product"):
                self.add_error(
                    "product",
                    forms.ValidationError(
                        _("Product is required for %(code)s documents."),
                        params={"code": doc_type.code},
                    ),
                )
        else:
            cleaned["product"] = None

        if doc_type.has_packaging:
            if not cleaned.get("package"):
                self.add_error(
                    "package",
                    forms.ValidationError(
                        _("Packaging is required for %(code)s documents."),
                        params={"code": doc_type.code},
                    ),
                )
        else:
            cleaned["package"] = None

        if doc_type.has_country:
            if not cleaned.get("country"):
                self.add_error(
                    "country",
                    forms.ValidationError(
                        _("Country is required for %(code)s documents."),
                        params={"code": doc_type.code},
                    ),
                )
        else:
            cleaned["country"] = None

        if doc_type.has_batch_no:
            batch_no = (cleaned.get("batch_number") or "").strip()
            if not batch_no:
                self.add_error(
                    "batch_number",
                    forms.ValidationError(
                        _("Batch number is required for %(code)s documents."),
                        params={"code": doc_type.code},
                    ),
                )
            else:
                cleaned["batch_number"] = batch_no
        else:
            cleaned["batch_number"] = ""

        product = cleaned.get("product")
        package = cleaned.get("package")
        country = cleaned.get("country")

        if country is not None:
            if (
                product is not None
                and not product.countries.filter(pk=country.pk).exists()
            ):
                self.add_error(
                    "country",
                    forms.ValidationError(
                        _(
                            "Country %(country)s is not assigned to product '%(product)s'."
                        ),
                        params={
                            "country": country.name,
                            "product": product.name,
                        },
                    ),
                )
            if (
                package is not None
                and not package.countries.filter(pk=country.pk).exists()
            ):
                self.add_error(
                    "country",
                    forms.ValidationError(
                        _(
                            "Country %(country)s is not assigned to packaging '%(package)s'."
                        ),
                        params={
                            "country": country.name,
                            "package": package.name,
                        },
                    ),
                )
        elif product is not None and package is not None:
            prod_countries = set(product.countries.values_list("pk", flat=True))
            pkg_countries = set(package.countries.values_list("pk", flat=True))
            if not (prod_countries & pkg_countries):
                self.add_error(
                    "package",
                    forms.ValidationError(
                        _(
                            "Packaging '%(package)s' does not share any Country with product '%(product)s'."
                        ),
                        params={"package": package.name, "product": product.name},
                    ),
                )

        if self.instance is not None:
            if self.allow_status_edit:
                target_status = cleaned.get("status") or self.instance.status
            else:
                target_status = self.instance.status
            cleaned["status"] = target_status

            if (
                target_status == Document.Status.PUBLISHED
                and cleaned.get("product") is not None
                and cleaned.get("country") is not None
            ):
                conflict = (
                    Document.objects.filter(
                        status=Document.Status.PUBLISHED,
                        product=cleaned["product"],
                        country=cleaned["country"],
                        doc_type=doc_type,
                    )
                    .exclude(pk=self.instance.pk)
                    .first()
                )
                if conflict is not None:
                    self.conflicting_published_doc = conflict
                    should_replace = bool(
                        self.allow_replace_published or cleaned.get("confirm_replace")
                    )
                    if not should_replace:
                        raise forms.ValidationError(
                            _(
                                "Another published %(code)s document already exists for this product and country ('%(title)s'). Confirm replacement below to unpublish the previous version."
                            ),
                            params={"code": doc_type.code, "title": conflict.title},
                        )

        return cleaned


class BatchQccUploadForm(forms.Form):
    """Manual QCC PDF upload form (defaults to QCC and runs queue validation)."""

    file = forms.FileField(
        label=_("QCC Certificate PDF"),
        required=True,
        widget=forms.FileInput(attrs={"id": "id_qcc_pdf_file", "accept": ".pdf,application/pdf"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(
            self,
            extra_classes={
                "file": "file:mr-3 file:py-1.5 file:px-3 file:rounded file:border-0 file:text-xs file:font-semibold file:bg-teal-50 file:text-[#00685E]",
            },
        )

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        name = (uploaded.name or "").lower()
        if not name.endswith(".pdf"):
            raise forms.ValidationError(_("Only PDF (.pdf) files are allowed."))
        if uploaded.size > 25 * 1024 * 1024:
            raise forms.ValidationError(_("PDF file size must not exceed 25 MB."))
        header = uploaded.read(5)
        uploaded.seek(0)
        if header != b"%PDF-":
            raise forms.ValidationError(_("Uploaded file is not a valid PDF document."))
        return uploaded


class OutgoingMailConfigForm(forms.Form):
    """Form for outbound SMTP relay settings."""

    smtp_server = forms.CharField(
        label=_("SMTP Server"),
        max_length=50,
        required=True,
        widget=forms.TextInput(
            attrs={
                "id": "id_smtp_server",
                "placeholder": "smtp.canna-compliance.eu",
                "spellcheck": "false",
                "autocomplete": "off",
            }
        ),
    )
    smtp_port = forms.IntegerField(
        label=_("SMTP Port"),
        min_value=1,
        max_value=65535,
        required=True,
        widget=forms.NumberInput(
            attrs={
                "id": "id_smtp_port",
                "placeholder": "587",
                "inputmode": "numeric",
            }
        ),
    )
    admin_mailbox_email = forms.CharField(
        label=_("Username"),
        max_length=50,
        required=True,
        widget=forms.EmailInput(
            attrs={
                "id": "id_admin_mailbox_email",
                "placeholder": "compliance-admin@canna.com",
                "spellcheck": "false",
                "autocomplete": "off",
            }
        ),
    )
    admin_mailbox_password = forms.CharField(
        label=_("Password"),
        max_length=255,
        required=False,
        strip=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={
                "id": "id_admin_mailbox_password",
                "autocomplete": "new-password",
            },
        ),
    )

    def __init__(self, *args, has_smtp_pw=False, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(
            self,
            extra_classes={
                "smtp_server": "font-mono",
                "smtp_port": "font-mono tabular-nums",
            },
        )
        if has_smtp_pw:
            self.fields["admin_mailbox_password"].widget.attrs["placeholder"] = "••••••••••••"


class IncomingMailConfigForm(forms.Form):
    """Form for inbound IMAP QCC mailbox settings."""

    imap_url = forms.CharField(
        label=_("IMAP URL"),
        max_length=255,
        required=True,
        widget=forms.TextInput(
            attrs={
                "id": "id_imap_url",
                "placeholder": "imap.canna-compliance.eu:993",
                "spellcheck": "false",
                "autocomplete": "off",
            }
        ),
    )
    doc_fetching_email = forms.CharField(
        label=_("Username"),
        max_length=50,
        required=True,
        widget=forms.EmailInput(
            attrs={
                "id": "id_doc_fetching_email",
                "placeholder": "qcc@canna.com",
                "spellcheck": "false",
                "autocomplete": "off",
            }
        ),
    )
    doc_fetching_password = forms.CharField(
        label=_("Password"),
        max_length=255,
        required=False,
        strip=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={
                "id": "id_doc_fetching_password",
                "autocomplete": "new-password",
            },
        ),
    )

    def __init__(self, *args, has_imap_pw=False, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(
            self,
            extra_classes={
                "imap_url": "font-mono",
                "doc_fetching_email": "font-mono",
            },
        )
        if has_imap_pw:
            self.fields["doc_fetching_password"].widget.attrs["placeholder"] = "••••••••••••"

    def clean_imap_url(self):
        value = (self.cleaned_data.get("imap_url") or "").strip()
        if not value:
            return value
        if any(ch.isspace() for ch in value):
            raise forms.ValidationError(_("IMAP URL cannot contain spaces."))

        candidate = value if "://" in value else f"imap+ssl://{value}"
        try:
            parsed = urlsplit(candidate)
            host = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise forms.ValidationError(
                _(
                    "Invalid IMAP URL or port (%(error)s). Use host or host:port, "
                    "e.g. imap.canna-compliance.eu:993."
                ),
                params={"error": str(exc)},
            ) from exc

        if "@" in parsed.netloc:
            raise forms.ValidationError(
                _("Enter only the IMAP host and port (put credentials in the fields below).")
            )

        host_port = parsed.netloc.rsplit("@", 1)[-1]
        if not host or (
            ":" in host_port
            and not host_port.endswith("]")
            and not host_port.rsplit(":", 1)[1]
        ):
            raise forms.ValidationError(
                _(
                    "Enter a valid IMAP hostname and optional numeric port "
                    "(e.g. imap.canna-compliance.eu:993)."
                )
            )
        if port is not None and not (1 <= port <= 65535):
            raise forms.ValidationError(_("IMAP port must be between 1 and 65535."))
        return value


class ScheduleConfigForm(forms.Form):
    """Form for editing existing scheduled jobs (task target stays fixed)."""

    SCHEDULE_TYPE_CHOICES = (
        (Schedule.MINUTES, _("Every N Minutes")),
        (Schedule.HOURLY, _("Hourly")),
        (Schedule.DAILY, _("Daily")),
        (Schedule.WEEKLY, _("Weekly")),
        (Schedule.CRON, _("Custom Schedule (Cron)")),
        (Schedule.ONCE, _("Run Once")),
    )
    WEEKDAY_CHOICES = (
        ("0", _("Monday")),
        ("1", _("Tuesday")),
        ("2", _("Wednesday")),
        ("3", _("Thursday")),
        ("4", _("Friday")),
        ("5", _("Saturday")),
        ("6", _("Sunday")),
    )

    name = forms.CharField(
        label=_("Schedule Name"),
        max_length=100,
        required=True,
        widget=forms.TextInput(
            attrs={
                "id": "id_schedule_name",
                "placeholder": "e.g. QCC Email Poller",
            }
        ),
    )
    schedule_type = forms.ChoiceField(
        label=_("Frequency Type"),
        choices=SCHEDULE_TYPE_CHOICES,
        initial=Schedule.MINUTES,
        required=True,
        widget=forms.Select(attrs={"id": "id_schedule_type"}),
    )
    minutes = forms.IntegerField(
        label=_("Interval (Minutes)"),
        required=False,
        min_value=1,
        max_value=1440,
        initial=5,
        widget=forms.NumberInput(
            attrs={
                "id": "id_schedule_minutes",
                "min": "1",
                "max": "1440",
                "placeholder": "5",
            }
        ),
    )
    weekly_day = forms.ChoiceField(
        label=_("Day of Week"),
        choices=WEEKDAY_CHOICES,
        required=False,
        initial="0",
        widget=forms.Select(attrs={"id": "id_schedule_weekly_day"}),
    )
    run_time = forms.TimeField(
        label=_("Run Time (UTC)"),
        required=False,
        input_formats=["%H:%M", "%H:%M:%S"],
        widget=forms.TimeInput(
            format="%H:%M",
            attrs={
                "id": "id_schedule_run_time",
                "type": "time",
            },
        ),
    )
    cron = forms.CharField(
        label=_("Custom Schedule Pattern"),
        max_length=100,
        required=False,
        widget=forms.TextInput(
            attrs={
                "id": "id_schedule_cron",
                "placeholder": "*/5 * * * *",
                "spellcheck": "false",
            }
        ),
    )
    next_run = forms.DateTimeField(
        label=_("Next Execution Time (UTC)"),
        required=False,
        input_formats=[
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ],
        widget=forms.DateTimeInput(
            format="%Y-%m-%dT%H:%M",
            attrs={
                "id": "id_schedule_next_run",
                "type": "datetime-local",
            },
        ),
    )
    kwargs_text = forms.CharField(
        label=_("Optional Keyword Arguments (Python dict)"),
        required=False,
        widget=forms.TextInput(
            attrs={
                "id": "id_schedule_kwargs",
                "placeholder": "e.g. {'days': 30}",
                "spellcheck": "false",
            }
        ),
    )
    is_active = forms.BooleanField(
        label=_("Active (runs automatically on schedule)"),
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"id": "id_schedule_is_active"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(
            self,
            extra_classes={
                "cron": "font-mono",
                "kwargs_text": "font-mono",
                "next_run": "font-mono",
                "run_time": "font-mono",
            },
        )

    def clean_name(self):
        value = (self.cleaned_data.get("name") or "").strip()
        if not value:
            raise forms.ValidationError(_("Please enter a schedule name."))
        return value

    def clean_kwargs_text(self):
        raw = (self.cleaned_data.get("kwargs_text") or "").strip()
        if not raw:
            return ""
        try:
            parsed = ast.literal_eval(raw)
        except (SyntaxError, ValueError) as exc:
            raise forms.ValidationError(
                _("Enter a valid Python dictionary literal, e.g. {'days': 30}.")
            ) from exc
        if not isinstance(parsed, dict):
            raise forms.ValidationError(_("Keyword arguments must be a dictionary."))
        for k, v in parsed.items():
            if not isinstance(k, str) or not k.isidentifier():
                raise forms.ValidationError(
                    _("Dictionary keys must be valid Python identifiers.")
                )
            if not isinstance(v, (str, int, float, bool)):
                raise forms.ValidationError(
                    _("Dictionary values must be strings, numbers, or booleans.")
                )
        return repr(parsed)

    def clean(self):
        cleaned = super().clean()
        stype = cleaned.get("schedule_type")
        minutes = cleaned.get("minutes")
        run_time = cleaned.get("run_time")
        weekly_day = cleaned.get("weekly_day")
        cron_expr = (cleaned.get("cron") or "").strip()

        if stype == Schedule.MINUTES:
            if not minutes or minutes < 1:
                self.add_error(
                    "minutes",
                    _("Enter an interval in minutes (1–1440) for 'Every N Minutes'."),
                )
            cleaned["cron"] = ""
        elif stype == Schedule.DAILY:
            if run_time is None:
                self.add_error("run_time", _("Please select a daily run time."))
            cleaned["minutes"] = None
            cleaned["cron"] = ""
        elif stype == Schedule.WEEKLY:
            if weekly_day not in {str(i) for i in range(7)}:
                self.add_error("weekly_day", _("Please select a day of the week."))
            if run_time is None:
                self.add_error("run_time", _("Please select a weekly run time."))
            cleaned["minutes"] = None
            cleaned["cron"] = ""
        elif stype == Schedule.CRON:
            if not cron_expr:
                self.add_error(
                    "cron",
                    _("Enter a 5-field cron expression, e.g. */5 * * * *."),
                )
            else:
                try:
                    validate_cron(cron_expr)
                except (DjangoValidationError, ValueError, ImportError) as exc:
                    self.add_error("cron", str(exc))
            cleaned["cron"] = cron_expr
            cleaned["minutes"] = None
        else:
            cleaned["minutes"] = None
            cleaned["cron"] = ""

        return cleaned


class PortalSettingsForm(forms.ModelForm):
    """Form for configuring General Settings role-group mappings."""

    default_customer_group = forms.ModelChoiceField(
        label=_("Default LP User Role"),
        queryset=Group.objects.order_by("name"),
        required=True,
        empty_label=_("Select Default LP User Role"),
        error_messages={"required": _("Please select a default LP user role.")},
        help_text=_(
            "Role group used as the default customer role and single-country assignment target."
        ),
    )
    weekly_qcc_mail_groups = forms.ModelMultipleChoiceField(
        label=_("Weekly QCC Mail Groups"),
        queryset=Group.objects.order_by("name"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text=_(
            "Select one or more role groups to receive weekly QCC document summary emails."
        ),
    )
    weekly_other_doc_mail_groups = forms.ModelMultipleChoiceField(
        label=_("Weekly Other Document Mail Groups"),
        queryset=Group.objects.order_by("name"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text=_(
            "Select one or more role groups to receive weekly non-QCC document summary emails."
        ),
    )

    class Meta:
        model = PortalSettings
        fields = [
            "default_customer_group",
            "weekly_qcc_mail_groups",
            "weekly_other_doc_mail_groups",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _apply_input_classes(self)

