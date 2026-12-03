"""Industry packs: ready-made requirement lists. Seeded idempotently after every migrate.

Item keys: label, help, kind (default "document"), required (default True), rules.
Useful rules: doc_type (what the AI looks for), always_review, expiry, keywords_any, options (for "choice"),
format (pan, aadhaar, ifsc, gstin, phone, email, pincode, number).
"""
HOW_HEARD = ["LinkedIn", "Naukri", "Referral", "Company website", "Job fair or campus", "Other"]
NOTICE = ["Immediately", "15 days", "30 days", "60 days", "90 days"]

PACKS = [
    {"slug": "candidate-onboarding-india", "name": "Candidate onboarding", "industry": "Hiring and HR (India)",
     "description": "PAN, Aadhaar, resume, bank proof and a couple of quick questions for a new hire.",
     "items": [
         {"label": "PAN card", "help": "A clear photo or PDF of your PAN card.",
          "rules": {"doc_type": "PAN card", "always_review": True}},
         {"label": "Aadhaar card", "help": "A masked copy is fine (first 8 digits hidden).",
          "rules": {"doc_type": "Aadhaar card", "always_review": True}},
         {"label": "Latest resume", "help": "PDF preferred.", "rules": {"doc_type": "resume or CV"}},
         {"label": "Cancelled cheque or passbook page", "help": "Shows your name, account number and IFSC.",
          "rules": {"doc_type": "cancelled cheque or bank passbook first page", "always_review": True}},
         {"label": "How did you hear about this role?", "kind": "choice", "rules": {"options": HOW_HEARD}},
         {"label": "Notice period", "kind": "choice", "rules": {"options": NOTICE}},
     ]},
    {"slug": "kyc-india", "name": "KYC documents", "industry": "Finance and KYC (India)",
     "description": "PAN, Aadhaar, a photo and address proof.",
     "items": [
         {"label": "PAN card", "help": "A clear photo or PDF of your PAN card.",
          "rules": {"doc_type": "PAN card", "always_review": True}},
         {"label": "Aadhaar card", "help": "A masked copy is fine (first 8 digits hidden).",
          "rules": {"doc_type": "Aadhaar card", "always_review": True}},
         {"label": "Passport-size photo", "help": "Face clearly visible, plain background.",
          "rules": {"doc_type": "passport-size photograph of a person", "always_review": True}},
         {"label": "Address proof", "help": "Utility bill, bank statement or rent agreement from the last 3 months.",
          "rules": {"doc_type": "proof of address", "always_review": True}},
         {"label": "Mobile number", "kind": "text", "rules": {"format": "phone"}},
     ]},
    {"slug": "vendor-onboarding-gst", "name": "Vendor onboarding (GST)", "industry": "Procurement (India)",
     "description": "Business PAN, GST certificate, bank proof and GSTIN for a new vendor.",
     "items": [
         {"label": "Business PAN card", "rules": {"doc_type": "PAN card", "always_review": True}},
         {"label": "GST registration certificate", "help": "The GST REG-06 certificate.",
          "rules": {"doc_type": "GST registration certificate", "keywords_any": ["Goods and Services Tax", "GSTIN"]}},
         {"label": "Cancelled cheque", "rules": {"doc_type": "cancelled cheque", "always_review": True}},
         {"label": "GSTIN", "help": "15 characters, e.g. 22AAAAA0000A1Z5.", "kind": "text", "rules": {"format": "gstin"}},
         {"label": "Udyam (MSME) certificate", "required": False, "rules": {"doc_type": "Udyam registration certificate"}},
     ]},
    {"slug": "subcontractor-onboarding", "name": "Subcontractor onboarding", "industry": "Construction and trades",
     "description": "Tax form, proof of insurance and license for a new subcontractor.",
     "items": [
         {"label": "Form W-9", "help": "The signed W-9 for your business.", "rules": {
             "doc_type": "IRS Form W-9", "keywords_any": ["Form W-9", "Request for Taxpayer Identification Number"]}},
         {"label": "Certificate of insurance", "help": "A current certificate showing your liability coverage.", "rules": {
             "doc_type": "certificate of liability insurance",
             "keywords_any": ["certificate of liability insurance", "certificate of insurance", "ACORD"], "expiry": True}},
         {"label": "Contractor license", "help": "A photo or PDF of your state or local license.",
          "rules": {"doc_type": "contractor license", "always_review": True}},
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
            "name": spec["name"], "industry": spec["industry"], "description": spec["description"], "org": None})
        pack.items.all().delete()
        PackItem.objects.bulk_create([
            PackItem(pack=pack, label=i["label"], help_text=i.get("help", ""), kind=i.get("kind", "document"),
                     required=i.get("required", True), rules=i.get("rules", {}), order=n)
            for n, i in enumerate(spec["items"])])
