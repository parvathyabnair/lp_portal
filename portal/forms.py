from django import forms
from django.contrib.auth import authenticate
from django.utils.translation import gettext_lazy as _
from .models import User, LPProfile, Country, BusinessUnit


class CustomerRegistrationForm(forms.ModelForm):
    company_name = forms.CharField(
        max_length=255,
        required=True,
        label=_("Company / Facility Name"),
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. GreenGro Licensed Producers"}),
    )
    country = forms.ModelChoiceField(
        queryset=Country.objects.all(),
        required=True,
        label=_("Operating Country"),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    business_unit = forms.ModelChoiceField(
        queryset=BusinessUnit.objects.all(),
        required=True,
        label=_("CANNA Business Unit"),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    phone = forms.CharField(
        max_length=50,
        required=False,
        label=_("Phone Number"),
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "+31 20 1234567"}),
    )
    first_name = forms.CharField(
        max_length=150,
        required=True,
        label=_("First Name"),
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "First name"}),
    )
    last_name = forms.CharField(
        max_length=150,
        required=True,
        label=_("Last Name"),
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Last name"}),
    )
    password = forms.CharField(
        label=_("Password"),
        widget=forms.PasswordInput(attrs={"class": "form-control", "placeholder": "Enter password"}),
    )
    confirm_password = forms.CharField(
        label=_("Confirm Password"),
        widget=forms.PasswordInput(attrs={"class": "form-control", "placeholder": "Confirm password"}),
    )

    class Meta:
        model = User
        fields = ["email", "first_name", "last_name", "business_unit"]
        widgets = {
            "email": forms.EmailInput(attrs={"class": "form-control", "placeholder": "name@company.com"}),
        }

    def clean_email(self):
        email = self.cleaned_data.get("email", "").lower().strip()
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError(_("An account with this email address already exists."))
        return email

    def clean(self):
        cleaned_data = super().clean()
        pwd = cleaned_data.get("password")
        confirm = cleaned_data.get("confirm_password")
        if pwd and confirm and pwd != confirm:
            self.add_error("confirm_password", _("Passwords do not match."))
        if pwd and len(pwd) < 8:
            self.add_error("password", _("Password must be at least 8 characters long."))
        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.role = User.Role.LP_USER
        user.status = User.AccountStatus.PENDING_APPROVAL
        country = self.cleaned_data.get("country")
        user.country = country
        if country and country.legal_entity:
            user.legal_entity = country.legal_entity
        user.set_password(self.cleaned_data["password"])
        if commit:
            user.save()
            LPProfile.objects.create(
                user=user,
                company_name=self.cleaned_data["company_name"],
                country=country,
                phone=self.cleaned_data.get("phone", ""),
            )
        return user


class PortalLoginForm(forms.Form):
    email = forms.EmailField(
        label=_("Corporate Email"),
        widget=forms.EmailInput(attrs={"class": "form-control", "placeholder": "name@company.com", "autofocus": True}),
    )
    password = forms.CharField(
        label=_("Password"),
        widget=forms.PasswordInput(attrs={"class": "form-control", "placeholder": "••••••••"}),
    )

    def __init__(self, request=None, *args, **kwargs):
        self.request = request
        self.user_cache = None
        super().__init__(*args, **kwargs)

    def clean(self):
        email = self.cleaned_data.get("email", "").lower().strip()
        password = self.cleaned_data.get("password")

        if email and password:
            self.user_cache = authenticate(self.request, email=email, password=password)
            if self.user_cache is None:
                # Check if user exists to give accurate, friendly feedback
                user_match = User.objects.filter(email=email).first()
                if user_match and user_match.check_password(password):
                    # Password is valid, but status might block them
                    self.user_cache = user_match
                else:
                    raise forms.ValidationError(_("Invalid email or password."))

            # Status validation
            if self.user_cache.status == User.AccountStatus.PENDING_APPROVAL:
                raise forms.ValidationError(
                    _("Your account is currently PENDING APPROVAL by a Business Unit manager. You will be notified once activated.")
                )
            elif self.user_cache.status == User.AccountStatus.DEACTIVATED:
                raise forms.ValidationError(
                    _("Your account has been deactivated. Please contact CANNA Corporate or your BU manager.")
                )
            elif self.user_cache.status == User.AccountStatus.REJECTED:
                reason = ""
                if hasattr(self.user_cache, "lp_profile") and self.user_cache.lp_profile.rejection_reason:
                    reason = f" Reason: {self.user_cache.lp_profile.rejection_reason}"
                raise forms.ValidationError(
                    _(f"Your account registration was not approved.{reason}")
                )

        return self.cleaned_data

    def get_user(self):
        return self.user_cache


class RejectionForm(forms.Form):
    reason = forms.CharField(
        label=_("Reason for Rejection"),
        required=True,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Explain to the applicant why the account could not be approved...",
            }
        ),
    )

