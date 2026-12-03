"""Checklist items: cleaning and the offline plain-English parser.

`clean_item` is the one gate every item passes through (UI, API, AI, templates).
`heuristic_checklist` turns a sentence like
    "Need his Pan card, adhar and ask him how did he knew about this role"
into items without any API key. The AI builder (core/ai.py) is better at odd phrasing and falls back to this.
"""
import re

from .models import ALL_KINDS, CHOICE, DATE, DOCUMENT, FILE_KINDS, LONGTEXT, SIGNATURE, TEXT, YESNO
from .validation import FORMATS

RULE_KEYS = {"doc_type", "always_review", "expiry", "keywords_any", "keywords_all", "min_pages", "options",
             "format", "not_future", "not_past", "auto_approve"}
MAX_ITEMS = 30
NOTICE = ["Immediately", "15 days", "30 days", "60 days", "90 days"]


def sanitize_rules(rules, kind, allow_pattern=False):
    out = {}
    for key, val in (rules or {}).items():
        if key in RULE_KEYS or (allow_pattern and key in ("pattern", "pattern_message")):
            out[key] = val
    for key in ("always_review", "expiry", "not_future", "not_past", "auto_approve"):
        if key in out:
            out[key] = bool(out[key])
    if "doc_type" in out:
        out["doc_type"] = str(out["doc_type"]).strip()[:100]
        if not out["doc_type"] or kind != DOCUMENT:
            out.pop("doc_type")
    if "pattern" in out:
        out["pattern"] = str(out["pattern"])[:200]
    if "format" in out and (out["format"] not in FORMATS or kind not in (TEXT, LONGTEXT)):
        out.pop("format")
    if "options" in out:
        seen, opts = set(), []
        for o in out["options"] if isinstance(out["options"], list) else []:
            o = str(o).strip()[:80]
            if o and o.lower() not in seen:
                seen.add(o.lower())
                opts.append(o)
        out["options"] = opts[:12]
        if kind != CHOICE:
            out.pop("options")
    for key in ("keywords_any", "keywords_all"):
        if key in out:
            out[key] = [str(k)[:60] for k in (out[key] if isinstance(out[key], list) else [])][:10]
            if not out[key]:
                out.pop(key)
    if "min_pages" in out:
        try:
            out["min_pages"] = max(1, min(int(out["min_pages"]), 50))
        except (TypeError, ValueError):
            out.pop("min_pages")
    return out


def clean_item(raw, order=0, strict=True, allow_pattern=False):
    """Validate one item. strict=True raises ValueError with a message safe to show; strict=False repairs it."""
    label = (raw.get("label") or "").strip()
    if not label or len(label) > 120:
        if strict or not label:
            raise ValueError("Each item needs a name of up to 120 characters.")
        label = label[:120]
    kind = raw.get("kind") or DOCUMENT
    if kind not in ALL_KINDS:
        if strict:
            raise ValueError(f"Unknown item type: {kind}")
        kind = DOCUMENT
    rules = sanitize_rules(raw.get("rules"), kind, allow_pattern)
    if kind == CHOICE and len(rules.get("options", [])) < 2:
        if strict:
            raise ValueError(f"\"{label}\" needs at least two options to pick from.")
        kind, rules = TEXT, {k: v for k, v in rules.items() if k != "options"}
    return dict(label=label, help_text=(raw.get("help_text") or "")[:300], kind=kind,
                required=bool(raw.get("required", True)), rules=rules, order=order)


def clean_items(items, strict=True, allow_pattern=False):
    out = [clean_item(i, n, strict, allow_pattern) for n, i in enumerate(items or [])]
    if not out:
        raise ValueError("Add at least one item to request.")
    if len(out) > MAX_ITEMS:
        raise ValueError(f"A request can have up to {MAX_ITEMS} items.")
    if not any(i["required"] for i in out):
        for i in out:
            i["required"] = True
    return out


def pack_items(pack):
    return [dict(label=p.label, help_text=p.help_text, kind=p.kind, required=p.required, rules=p.rules)
            for p in pack.items.all()]


def suggest_title(items):
    kinds = {i["kind"] in FILE_KINDS for i in items}
    if kinds == {True}:
        return "Documents we need"
    if kinds == {False}:
        return "A few quick questions"
    return "Documents and details we need"


# ---------------- Offline parser ----------------
def _doc(names, label, doc_type, help_text="", review=False, **rules):
    r = {"doc_type": doc_type, **rules}
    if review:
        r["always_review"] = True
    return {"names": names, "label": label, "help": help_text, "rules": r}


DOCS = [
    _doc(["pan card", "pancard", "pan", "permanent account number card"], "PAN card", "PAN card",
         "A clear photo or PDF of your PAN card.", True),
    _doc(["aadhaar card", "aadhar card", "adhar card", "adhaar card", "aadhaar", "aadhar", "adhar", "adhaar", "uid card"],
         "Aadhaar card", "Aadhaar card", "A masked copy is fine (first 8 digits hidden).", True),
    _doc(["passport"], "Passport", "passport", "The page with your photo and details.", True),
    _doc(["driving licence", "driving license", "driver's license", "drivers license", "dl"], "Driving licence",
         "driving licence", "Front side, clearly visible.", True),
    _doc(["voter id", "voter card", "epic card"], "Voter ID", "voter ID card", "", True),
    _doc(["resume", "cv", "curriculum vitae"], "Latest resume", "resume or CV", "PDF preferred."),
    _doc(["passport size photo", "passport size photograph", "passport photo", "photograph", "photo", "selfie"],
         "Photo", "photograph of a person", "Face clearly visible, plain background.", True),
    _doc(["cancelled cheque", "canceled cheque", "cancelled check", "cheque leaf", "cheque", "passbook"],
         "Cancelled cheque or passbook page", "cancelled cheque or bank passbook first page",
         "Shows your name, account number and IFSC.", True),
    _doc(["bank statement", "bank statements"], "Bank statement", "bank statement", "The last 3 months."),
    _doc(["salary slip", "salary slips", "payslip", "payslips", "pay slip", "pay slips", "pay stub", "pay stubs"],
         "Recent salary slips", "salary slip", "The last 3 months."),
    _doc(["offer letter"], "Offer letter", "offer letter"),
    _doc(["relieving letter", "experience letter", "experience certificate", "relieving certificate"],
         "Relieving or experience letter", "relieving or experience letter"),
    _doc(["degree certificate", "degree", "graduation certificate"], "Degree certificate", "degree certificate"),
    _doc(["10th marksheet", "10th certificate", "tenth marksheet"], "10th marksheet", "10th standard marksheet"),
    _doc(["12th marksheet", "12th certificate", "twelfth marksheet"], "12th marksheet", "12th standard marksheet"),
    _doc(["marksheet", "marksheets", "mark sheet"], "Marksheets", "academic marksheet"),
    _doc(["form 16", "form16"], "Form 16", "Form 16 (income tax)"),
    _doc(["itr", "income tax return", "tax return"], "Income tax return", "income tax return"),
    _doc(["gst certificate", "gst registration certificate", "gst registration"], "GST registration certificate",
         "GST registration certificate", "", False, keywords_any=["Goods and Services Tax", "GSTIN"]),
    _doc(["udyam certificate", "msme certificate", "udyam"], "Udyam (MSME) certificate", "Udyam registration certificate"),
    _doc(["address proof", "proof of address"], "Address proof", "proof of address",
         "Utility bill, bank statement or rent agreement from the last 3 months.", True),
    _doc(["proof of income", "income proof"], "Proof of income", "proof of income"),
    _doc(["w-9", "w9", "form w-9"], "Form W-9", "IRS Form W-9", "The signed W-9 for your business.", False,
         keywords_any=["Form W-9", "Request for Taxpayer Identification Number"]),
    _doc(["w-4", "w4", "form w-4"], "Form W-4", "IRS Form W-4", "", False,
         keywords_any=["Form W-4", "Employee's Withholding Certificate"]),
    _doc(["certificate of insurance", "insurance certificate", "coi", "insurance"], "Certificate of insurance",
         "certificate of insurance", "A current certificate showing your coverage.", False, expiry=True),
    _doc(["contractor license", "contractor licence", "trade license", "trade licence"], "Contractor license",
         "contractor license", "", True),
    _doc(["id proof", "photo id", "government id", "id card", "id"], "Photo ID", "government-issued photo ID", "", True),
    _doc(["signature", "signed copy"], "Signature", "", "", False),
]


def _info(pattern, label, kind=TEXT, help_text="", **rules):
    return (re.compile(pattern, re.I), label, kind, help_text, rules)


INFO = [
    _info(r"\bpan (card )?(number|no\b\.?)", "PAN number", TEXT, "10 characters, like ABCDE1234F.", format="pan"),
    _info(r"\b(aadhaar|aadhar|adhar|adhaar)( card)? (number|no\b\.?)", "Aadhaar number", TEXT, "12 digits.", format="aadhaar"),
    _info(r"\bifsc\b", "IFSC code", TEXT, "", format="ifsc"),
    _info(r"\bgstin\b|\bgst (number|no\b\.?)", "GSTIN", TEXT, "15 characters.", format="gstin"),
    _info(r"\b(date of birth|dob|birth ?date|birthday)\b", "Date of birth", DATE, "", not_future=True),
    _info(r"\b(pin ?code|postal code)\b", "PIN code", TEXT, "", format="pincode"),
    _info(r"\bnotice period\b", "Notice period", CHOICE, "", options=NOTICE),
    _info(r"\bemergency contact", "Emergency contact name and phone", TEXT),
    _info(r"\b(mobile|phone|contact|whatsapp)( number| no\b\.?)?$|\b(mobile|phone|whatsapp) (number|no\b\.?)", "Mobile number", TEXT, "", format="phone"),
    _info(r"\be-?mail( id| address)?\b", "Email address", TEXT, "", format="email"),
    _info(r"\baddress\b(?! proof)", "Current address", LONGTEXT),
    _info(r"\bexpected (ctc|salary)\b", "Expected CTC", TEXT),
    _info(r"\b(current )?(ctc|salary)\b", "Current CTC", TEXT),
    _info(r"\b(total |work )?experience\b", "Total experience", TEXT),
    _info(r"\blinkedin\b", "LinkedIn profile link", TEXT),
    _info(r"^(his |her |their |your )?(full )?name$", "Full name", TEXT),
]

YES_NO_START = re.compile(r"^(do|does|did|are|is|was|were|can|could|will|would|have|has|should)\b", re.I)
NOISE = {"hi", "hello", "hey", "please", "thanks", "thank you", "ok", "okay", "yes", "no", "sure", "kindly"}
QUESTION_START = re.compile(r"^(how|why|what|when|where|which|who|whom|whose|do|does|did|is|are|was|were|can|could|will|would|have|has)\b", re.I)
ASK_PREFIX = re.compile(
    r"^(?:please\s+)?(?:also\s+)?(?:and\s+)?(?:ask|asking|check|find out|know|confirm)(?:\s+(?:him|her|them|the \w+))?\s*(for|about|if|whether|to tell(?: me| us)?)?\s*", re.I)
FILLER = re.compile(
    r"^(?:(?:i|we)\s+)?(?:(?:also|please|kindly|just)\s+)*(?:need(?:s|ed)?|want(?:s)?|require(?:s|d)?|get|collect|send|request|share|"
    r"upload|attach|have|collect from (?:him|her|them))\b\s*(?:(?:his|her|their|your|the|a|an|some|copy of|scan of|copies of)\s+)*", re.I)
PRONOUNS = [(r"\bhimself\b|\bherself\b|\bthemselves\b", "yourself"), (r"\b(he's|she's|they're)\b", "you're"),
            (r"\b(he|she|they)\b", "you"), (r"\b(his|her|their)\b", "your"), (r"\b(him|them)\b", "you")]
BASE = {"knew": "know", "came": "come", "heard": "hear", "found": "find", "got": "get", "went": "go", "left": "leave",
        "saw": "see", "took": "take", "joined": "join", "applied": "apply", "learned": "learn", "learnt": "learn",
        "started": "start", "finished": "finish", "decided": "decide", "reached": "reach", "landed": "land",
        "discovered": "discover", "noticed": "notice", "came across": "come across"}
AGREE = [(r"\bis you\b", "are you"), (r"\bdoes you\b", "do you"), (r"\bhas you\b", "have you"),
         (r"\bwas you\b", "were you"), (r"\byou is\b", "you are"), (r"\byou has\b", "you have"),
         (r"\byou was\b", "you were"), (r"\byou does\b", "you do"), (r"\byou lives\b", "you live"),
         (r"\byou works\b", "you work"), (r"\byou knows\b", "you know")]
YN_START = [(r"^you (has|have)\b", "Do you have"), (r"^you (is|are)\b", "Are you"), (r"^you can\b", "Can you"),
            (r"^you will\b", "Will you"), (r"^you (was|were)\b", "Were you"), (r"^you (does|do)\b", "Do you"),
            (r"^you would\b", "Would you"), (r"^you could\b", "Could you")]


def to_question(clause):
    """'ask him how did he knew about this role' -> 'How did you hear about this role?'"""
    s = clause.strip().strip(".,;:!?").strip()
    had_ask = bool(ASK_PREFIX.match(s))
    prefix = ASK_PREFIX.match(s)
    ask_kind = (prefix.group(1) or "").lower() if prefix else ""
    s = ASK_PREFIX.sub("", s).strip()
    if not s:
        return ""
    for pat, rep in PRONOUNS:
        s = re.sub(pat, rep, s, flags=re.I)
    for pat, rep in AGREE:
        s = re.sub(pat, rep, s, flags=re.I)
    s = re.sub(r"\b(did|do|does|didn't|can|will|would|should|could) you (\w+(?: across)?)",
               lambda m: f"{m.group(1)} you {BASE.get(m.group(2).lower(), m.group(2))}", s, flags=re.I)
    s = re.sub(r"^(why|when|where|how) you (\w+)\b",
               lambda m: f"{m.group(1)} did you {BASE[m.group(2).lower()]}" if m.group(2).lower() in BASE else m.group(0), s, flags=re.I)
    s = re.sub(r"\b(how|where)( did| do)? you (know|find out|come to know) about\b", lambda m: f"{m.group(1)}{m.group(2) or ''} you hear about", s, flags=re.I)
    if had_ask and ask_kind in ("for", "about") and not QUESTION_START.match(s):
        s = f"what is {s}" if ask_kind == "for" else f"tell us about {s}"
    elif had_ask and ask_kind in ("if", "whether"):
        for pat, rep in YN_START:
            m = re.match(pat, s, flags=re.I)
            if m:
                s = rep + s[m.end():]
                break
    elif had_ask and not QUESTION_START.match(s) and ask_kind.startswith("to tell"):
        s = f"please tell us {s}"
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    s = s[0].upper() + s[1:]
    return s[:119] + "?" if s.endswith("?") is False and len(s) < 119 else s[:120]


def _split(text):
    parts = re.split(r"[;\n]|[.!](?:\s|$)|,|\band\b|\balso\b|\bplus\b|&|\+|\bthen\b", text, flags=re.I)
    return [p.strip(" \t-:") for p in parts if p and p.strip(" \t-:")]


def _find_docs(clause):
    low = " " + clause.lower() + " "
    claimed, hits = [], []
    names = sorted(((n, d) for d in DOCS for n in d["names"]), key=lambda x: -len(x[0]))
    for name, doc in names:
        for m in re.finditer(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", low):
            span = (m.start(), m.end())
            if any(span[0] < c[1] and c[0] < span[1] for c in claimed):
                continue
            claimed.append(span)
            hits.append((m.start(), doc))
    hits.sort(key=lambda h: h[0])
    out, seen = [], set()
    for _, doc in hits:
        if doc["label"] not in seen:
            seen.add(doc["label"])
            out.append(doc)
    return out


def _title_case(s):
    s = re.sub(r"\s+", " ", s).strip()
    return (s[:1].upper() + s[1:])[:120]


def heuristic_checklist(text):
    items, seen = [], set()

    def add(label, kind=DOCUMENT, help_text="", rules=None, required=True):
        key = label.lower()
        if key in seen or not label:
            return
        seen.add(key)
        items.append(dict(label=label, help_text=help_text, kind=kind, required=required, rules=rules or {}))

    for clause in _split(text or ""):
        optional = bool(re.search(r"\b(optional|if available|not mandatory)\b", clause, re.I))
        clause = re.sub(r"\((?:optional)\)|\boptional(?:ly)?\b", "", clause, flags=re.I).strip()
        core = FILLER.sub("", clause).strip()
        core = re.sub(r"^(?:(?:his|her|their|your|the|a|an)\s+)+", "", core, flags=re.I)
        probe = ASK_PREFIX.sub("", core).strip() or core
        info = next((i for i in INFO if i[0].search(core) or i[0].search(probe)), None)
        asked = bool(ASK_PREFIX.match(core)) or bool(QUESTION_START.match(core))
        if info and not (asked and QUESTION_START.match(probe) and len(probe.split()) > 5):
            _, label, kind, help_text, rules = info
            add(label, kind, help_text, dict(rules), not optional)
            continue
        if asked:
            q = to_question(core)
            if q:  # "Do you have a driving licence?" is a one-tap Yes/No, not a text box
                add(q, YESNO if YES_NO_START.match(q) else TEXT, "", {}, not optional)
            continue
        docs = _find_docs(core)
        if docs:
            for d in docs:
                kind = SIGNATURE if d["label"] == "Signature" else DOCUMENT
                add(d["label"], kind, d["help"], dict(d["rules"]) if kind == DOCUMENT else {}, not optional)
            continue
        label = _title_case(core)
        if len(label) >= 3 and label.lower() not in NOISE:
            add(label, DOCUMENT, "", {"doc_type": label.lower()}, not optional)
    return {"title": suggest_title(items) if items else "", "items": items[:MAX_ITEMS], "source": "offline"}
