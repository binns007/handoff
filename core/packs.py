"""Industry packs: ready-made requirement lists. Seeded idempotently after every migrate."""
PDF_IMG = ["pdf", "jpg", "png"]

PACKS = [
    {"slug": "subcontractor-onboarding", "name": "Subcontractor onboarding", "industry": "Construction and trades",
     "description": "Tax form, proof of insurance and license for a new subcontractor.",
     "items": [
         {"label": "Form W-9", "help": "The signed W-9 for your business.", "rules": {
             "keywords_any": ["Form W-9", "Request for Taxpayer Identification Number"]}},
         {"label": "Certificate of insurance", "help": "A current certificate showing your liability coverage.", "rules": {
             "keywords_any": ["certificate of liability insurance", "certificate of insurance", "ACORD"], "expiry": True}},
         {"label": "Contractor license", "help": "A photo or PDF of your state or local license.", "rules": {"always_review": True}},
     ]},
    {"slug": "tax-documents", "name": "Tax documents", "industry": "Accounting and bookkeeping",
     "description": "The usual documents a client sends at tax time.",
     "items": [
         {"label": "W-2 and 1099 forms", "help": "Every W-2 and 1099 you received this year.", "rules": {}},
         {"label": "Last year's tax return", "help": "The full return as filed.", "rules": {}},
         {"label": "Photo ID", "help": "A clear photo of the front of your driver's license.", "rules": {"always_review": True}},
     ]},
    {"slug": "tenant-application", "name": "Tenant application", "industry": "Property management",
     "description": "ID, income proof and renter's insurance for a rental application.",
     "items": [
         {"label": "Photo ID", "help": "A clear photo of the front of your driver's license.", "rules": {"always_review": True}},
         {"label": "Proof of income", "help": "Recent pay stubs or an offer letter.", "rules": {}},
         {"label": "Renter's insurance", "help": "Your current policy declarations page.", "rules": {
             "keywords_any": ["renter", "declarations", "insurance"], "expiry": True}},
         {"label": "Best phone number", "help": "We only use it for this application.", "kind": "text", "rules": {}},
     ]},
    {"slug": "employee-onboarding", "name": "New hire paperwork", "industry": "Staffing and HR",
     "description": "Tax withholding, identity documents and an emergency contact.",
     "items": [
         {"label": "Form W-4", "help": "Your completed W-4.", "rules": {
             "keywords_any": ["Form W-4", "Employee's Withholding Certificate"]}},
         {"label": "I-9 identity documents", "help": "A photo of the documents you chose from the I-9 lists.", "rules": {"always_review": True}},
         {"label": "Emergency contact name and phone", "help": "Who should we call?", "kind": "text", "rules": {}},
     ]},
]


def seed_packs():
    from .models import Pack, PackItem
    for spec in PACKS:
        pack, _ = Pack.objects.update_or_create(slug=spec["slug"], defaults={
            "name": spec["name"], "industry": spec["industry"], "description": spec["description"]})
        pack.items.all().delete()
        PackItem.objects.bulk_create([
            PackItem(pack=pack, label=i["label"], help_text=i.get("help", ""), kind=i.get("kind", "document"),
                     required=i.get("required", True), rules=i.get("rules", {}), order=n)
            for n, i in enumerate(spec["items"])])
