from datetime import date

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password

from .models import Organization, Pack
from .services import ServiceError
from .utils import normalize_phone

User = get_user_model()


def parse_custom_items(text):
    """One item per line. 'Label' = document, 'Label | text' = typed answer."""
    items = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        label, _, kind = line.partition("|")
        kind = kind.strip().lower() or "document"
        if kind not in ("document", "text"):
            raise forms.ValidationError(f"Line \"{line}\": use 'document' or 'text' after the |.")
        items.append({"label": label.strip(), "kind": kind})
    return items


class SignupForm(forms.Form):
    org_name = forms.CharField(label="Business name", max_length=120)
    email = forms.EmailField(label="Work email")
    password = forms.CharField(widget=forms.PasswordInput, label="Password")

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(username=email).exists():
            raise forms.ValidationError("An account with this email already exists. Try signing in.")
        return email

    def clean(self):
        data = super().clean()
        if data.get("password") and data.get("email"):
            validate_password(data["password"], User(username=data["email"], email=data["email"]))
        return data


class RequestForm(forms.Form):
    pack = forms.ModelChoiceField(Pack.objects.all(), required=False, empty_label="Custom list (type your own)")
    custom_items = forms.CharField(required=False, label="Items to request", widget=forms.Textarea(attrs={"rows": 5}),
                                   help_text="One per line. Add | text for a typed answer, e.g. Best phone number | text")
    title = forms.CharField(max_length=160, label="Request title")
    recipient_name = forms.CharField(max_length=120, label="Who is it for?")
    recipient_email = forms.EmailField(required=False, label="Their email")
    recipient_phone = forms.CharField(required=False, max_length=20, label="Their mobile number")
    due_at = forms.DateField(required=False, label="Due date", widget=forms.DateInput(attrs={"type": "date"}))
    message = forms.CharField(required=False, max_length=1000, label="Personal note",
                              widget=forms.Textarea(attrs={"rows": 2}))

    def clean_recipient_phone(self):
        raw = self.cleaned_data.get("recipient_phone", "")
        phone = normalize_phone(raw)
        if phone is None:
            raise forms.ValidationError("Enter a valid US mobile number, like 555 123 4567.")
        return phone

    def clean_due_at(self):
        d = self.cleaned_data.get("due_at")
        if d and d < date.today():
            raise forms.ValidationError("The due date can't be in the past.")
        return d

    def clean_custom_items(self):
        return parse_custom_items(self.cleaned_data.get("custom_items"))

    def clean(self):
        data = super().clean()
        if not (data.get("recipient_email") or data.get("recipient_phone")) and not self.errors.get("recipient_phone"):
            self.add_error("recipient_email", "Add an email address or a mobile number so we can send the link.")
        if not data.get("pack") and not data.get("custom_items") and "custom_items" not in self.errors:
            self.add_error("custom_items", "Pick a ready-made list or type at least one item.")
        return data


class UploadForm(forms.Form):
    file = forms.FileField()


class TextAnswerForm(forms.Form):
    value = forms.CharField(max_length=500, strip=True)


class OrgSettingsForm(forms.ModelForm):
    class Meta:
        model = Organization
        fields = ["webhook_url", "reminder_every_days", "max_reminders", "retention_days"]
        labels = {"webhook_url": "Send completed packets to this URL", "reminder_every_days": "Remind every (days)",
                  "max_reminders": "Maximum reminders", "retention_days": "Delete finished requests after (days)"}

    def clean_webhook_url(self):
        from .services import safe_webhook_url
        url = self.cleaned_data["webhook_url"]
        if url and not safe_webhook_url(url):
            raise forms.ValidationError("Use a public https:// address.")
        return url

    def clean_reminder_every_days(self):
        v = self.cleaned_data["reminder_every_days"]
        if not 1 <= v <= 30:
            raise forms.ValidationError("Choose between 1 and 30 days.")
        return v

    def clean_retention_days(self):
        v = self.cleaned_data["retention_days"]
        if v < 30:
            raise forms.ValidationError("Keep records for at least 30 days.")
        return v
