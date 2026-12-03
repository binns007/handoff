import json
import re
from datetime import date

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password

from . import services
from .models import DEFAULT_BRAND, Organization, Pack
from .services import ServiceError
from .utils import normalize_phone, phone_hint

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
    """The builder posts `items_json`. `pack` and `custom_items` still work for plain form posts."""
    items_json = forms.CharField(required=False, widget=forms.HiddenInput)
    pack = forms.ModelChoiceField(Pack.objects.none(), required=False, empty_label="Custom list (type your own)")
    custom_items = forms.CharField(required=False, label="Items to request", widget=forms.Textarea(attrs={"rows": 5}),
                                   help_text="One per line. Add | text for a typed answer, e.g. Best phone number | text")
    title = forms.CharField(max_length=160, required=False, label="Request title")
    recipient_name = forms.CharField(max_length=120, label="Who is it for?")
    recipient_email = forms.EmailField(required=False, label="Their email")
    recipient_phone = forms.CharField(required=False, max_length=20, label="Their mobile number")
    more_recipients = forms.CharField(required=False, label="More people", widget=forms.Textarea(attrs={"rows": 4}),
                                      help_text="One per line: Name, email or mobile number")
    due_at = forms.DateField(required=False, label="Due date", widget=forms.DateInput(attrs={"type": "date"}))
    message = forms.CharField(required=False, max_length=1000, label="Personal note",
                              widget=forms.Textarea(attrs={"rows": 2}))
    save_template = forms.BooleanField(required=False, label="Save this checklist as a template")

    def __init__(self, *args, org=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["pack"].queryset = services.available_packs(org) if org else Pack.objects.filter(org__isnull=True)
        self.extra_people = []

    def clean_items_json(self):
        raw = (self.cleaned_data.get("items_json") or "").strip()
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except ValueError:
            raise forms.ValidationError("Something went wrong with the checklist. Please try again.")
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise forms.ValidationError("Something went wrong with the checklist. Please try again.")
        return items

    def clean_recipient_phone(self):
        phone = normalize_phone(self.cleaned_data.get("recipient_phone", ""))
        if phone is None:
            raise forms.ValidationError(f"Enter a valid mobile number, {phone_hint()}.")
        return phone

    def clean_due_at(self):
        d = self.cleaned_data.get("due_at")
        if d and d < date.today():
            raise forms.ValidationError("The due date can't be in the past.")
        return d

    def clean_custom_items(self):
        return parse_custom_items(self.cleaned_data.get("custom_items"))

    def clean_more_recipients(self):
        people, problems = services.parse_recipients(self.cleaned_data.get("more_recipients"))
        if problems:
            raise forms.ValidationError(" ".join(problems[:3]))
        self.extra_people = people
        return self.cleaned_data.get("more_recipients", "")

    def clean(self):
        data = super().clean()
        if not (data.get("recipient_email") or data.get("recipient_phone")) and not self.errors.get("recipient_phone"):
            self.add_error("recipient_email", "Add an email address or a mobile number so we can send the link.")
        items = data.get("items_json") or data.get("custom_items") or []
        if not data.get("pack") and not items and "custom_items" not in self.errors and "items_json" not in self.errors:
            self.add_error("custom_items", "Pick a ready-made list or describe what you need.")
        data["items"] = items
        return data


class UploadForm(forms.Form):
    file = forms.FileField()


class TextAnswerForm(forms.Form):
    value = forms.CharField(max_length=2000, strip=True)


def _contrast_with_white(hex_color):
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    lum = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    return 1.05 / (lum + 0.05)


class OrgSettingsForm(forms.ModelForm):
    brand_color = forms.CharField(required=False, label="Brand colour", widget=forms.TextInput(attrs={"type": "color"}),
                                  help_text="Used on the page and emails your recipients see.")

    class Meta:
        model = Organization
        fields = ["webhook_url", "reminder_every_days", "max_reminders", "retention_days", "brand_color",
                  "ai_validation", "notify_on_complete"]
        labels = {"webhook_url": "Send completed packets to this URL", "reminder_every_days": "Remind every (days)",
                  "max_reminders": "Maximum reminders", "retention_days": "Delete finished requests after (days)",
                  "ai_validation": "Let AI read uploads to catch wrong documents",
                  "notify_on_complete": "Email me when a request is complete"}
        help_texts = {"ai_validation": "Only used when the server has an AI key. Files are sent to the AI provider for checking and never used for training."}

    def clean_webhook_url(self):
        url = self.cleaned_data["webhook_url"]
        if url and not services.safe_webhook_url(url):
            raise forms.ValidationError("Use a public https:// address.")
        return url

    def clean_reminder_every_days(self):
        v = self.cleaned_data["reminder_every_days"]
        if not 1 <= v <= 30:
            raise forms.ValidationError("Choose between 1 and 30 days.")
        return v

    def clean_max_reminders(self):
        v = self.cleaned_data["max_reminders"]
        if v > 10:
            raise forms.ValidationError("Up to 10 reminders.")
        return v

    def clean_retention_days(self):
        v = self.cleaned_data["retention_days"]
        if v < 30:
            raise forms.ValidationError("Keep records for at least 30 days.")
        return v

    def clean_brand_color(self):
        v = (self.cleaned_data.get("brand_color") or "").strip()
        if not v:
            return DEFAULT_BRAND
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
            raise forms.ValidationError("Choose a colour.")
        if _contrast_with_white(v) < 3.5:
            raise forms.ValidationError("That colour is too light for white text. Choose a darker one.")
        return v.upper()
