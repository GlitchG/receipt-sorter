import os
import json
import shutil
import base64
import re
from datetime import datetime
from pathlib import Path

import pdfplumber
import requests
from flask import Flask, request, jsonify, render_template
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024

CONFIG_PATH = Path(__file__).parent / "config.json"
UPLOAD_TEMP = Path(__file__).parent / "tmp_uploads"
LOG_PATH = Path(__file__).parent / "filing_log.json"
UPLOAD_TEMP.mkdir(exist_ok=True)


def load_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)

def save_config(cfg):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)

def append_log(entry: dict):
    log = []
    if LOG_PATH.exists():
        try:
            log = json.loads(LOG_PATH.read_text())
        except Exception:
            log = []
    log.insert(0, entry)
    log = log[:200]  # keep last 200
    LOG_PATH.write_text(json.dumps(log, indent=2))

def get_quarter(date_str: str) -> str:
    try:
        month = int(date_str.replace("/","_").split("_")[1])
        return f"T{(month - 1) // 3 + 1}"
    except Exception:
        return f"T{(datetime.today().month - 1) // 3 + 1}"

def get_year(date_str: str) -> str:
    try:
        return date_str.replace("/","_").split("_")[2]
    except Exception:
        return str(datetime.today().year)


# ── Ollama ────────────────────────────────────────────────────────────────────

def ollama_chat(prompt: str, image_b64: str | None = None, model: str = None) -> str:
    cfg = load_config()
    ollama_url = cfg.get("ollama_url", "http://localhost:11434")
    model = model or cfg.get("ollama_model", "llava")
    payload = {"model": model, "stream": False}
    if image_b64:
        payload["messages"] = [{"role": "user", "content": prompt, "images": [image_b64]}]
    else:
        payload["messages"] = [{"role": "user", "content": prompt}]
    resp = requests.post(f"{ollama_url}/api/chat", json=payload, timeout=120)
    resp.raise_for_status()
    return resp.json()["message"]["content"]

def extract_text_from_pdf(path: Path) -> str:
    parts = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages[:3]:
            t = page.extract_text()
            if t:
                parts.append(t)
    return "\n".join(parts)[:4000]

def image_to_b64(path: Path) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()

# ── Classification prompt ─────────────────────────────────────────────────────

CLASSIFY_PROMPT = """You are a document classifier for a Portuguese freelancer (Trabalhador Independente, Recibos Verdes).
Analyse this document and respond ONLY with a valid JSON object — no preamble, no markdown, no extra text.

Categories:
{categories}

Document type detection — identify the document_type from:
- subscription: recurring digital service (SaaS, cloud, streaming)
- software_purchase: one-time software licence
- hardware: physical tech product (keyboard, monitor, phone, laptop, accessories)
- office_supplies: physical office or work materials
- internet_bill: internet or phone monthly bill
- advertising_spend: Google Ads, Meta Ads, ad platform invoices
- professional_service: consultant, designer, accountant, legal
- product_receipt: physical product purchase (Amazon, store, etc.)
- grocery: supermarket, food shop (Continente, Pingo Doce, Lidl, etc.)
- restaurant_cafe: eating out, cafe, takeaway
- pharmacy: farmácia, health products, medicines
- fuel: petrol/gasoline station
- transport: Uber, taxi, bus, train, parking
- travel: flight, hotel, accommodation booking
- gym_sport: gym membership, sports equipment, running gear
- utility_bill: electricity, water, gas, condominium
- rent: housing rent payment
- bank_charge: bank fee, transfer cost
- insurance_payment: insurance premium
- government_fee: IMT, IUC, AT fees, notary, registration
- medical: clinic, doctor, hospital, lab test
- tax_document: IRS, IVA declaration, recibo verde, AT document
- client_invoice: invoice you issued to a client
- other: anything else

Deductibility rules (Portuguese freelancer):
- is_deductible = true for: subscription, software_purchase, hardware (work tools), internet_bill,
  advertising_spend, professional_service, office_supplies, transport (partial), gym_sport (partial)
- is_deductible = false for: grocery, restaurant_cafe, personal products, rent (unless home office declared)

Category routing rules:
- Deductible_Invoice → deductible business expenses
- Work_Invoices → invoices you issued to clients
- Tax_IRS / Tax_IVA → tax documents
- Health → pharmacy + medical
- Accomodation_Documents → rent + utility_bill
- Finance → bank_charge, bank statements
- Insurance → insurance_payment
- Personal → grocery, restaurant, personal shopping

Extract these fields:
- vendor: short snake_case vendor name (e.g. "anthropic", "amazon", "pingo_doce", "vodafone_pt")
- date: DD_MM_YYYY from document. If missing use today: {today}
- amount: total with currency (e.g. "€18.00", "$49.99")
- document_type: from list above
- category: best matching category key
- is_deductible: true/false
- description: 2-5 word snake_case description (e.g. "claude_pro_subscription", "usb_hub_purchase", "grocery_shop", "electricity_bill")
- confidence: 0.0-1.0
- reason: one sentence explaining category and deductibility

Respond ONLY with JSON — example:
{{
  "vendor": "amazon",
  "date": "15_03_2026",
  "amount": "€67.90",
  "document_type": "hardware",
  "category": "Deductible_Invoice",
  "is_deductible": true,
  "description": "mechanical_keyboard_purchase",
  "confidence": 0.91,
  "reason": "Work hardware (keyboard) — deductible as freelancer equipment for IRS/IVA."
}}
"""


def classify_receipt(file_path: Path) -> dict:
    cfg = load_config()
    categories = cfg["folders"]
    today = datetime.today().strftime("%d_%m_%Y")
    prompt = CLASSIFY_PROMPT.format(
        categories="\n".join(f"- {k}: {v['description']}" for k, v in categories.items()),
        today=today,
    )
    ext = file_path.suffix.lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        raw = ollama_chat(prompt, image_b64=image_to_b64(file_path))
    elif ext == ".pdf":
        text = extract_text_from_pdf(file_path)
        note = "(Scanned PDF — minimal text)" if len(text.strip()) < 50 else ""
        raw = ollama_chat(f"{prompt}\n\nDOCUMENT TEXT:\n{text}\n{note}")
    else:
        raise ValueError(f"Unsupported file type: {ext}")
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        raise ValueError(f"No JSON in Ollama response: {raw[:300]}")
    return json.loads(m.group())

def build_filename(vendor: str, description: str, date: str, ext: str) -> str:
    clean = lambda s: re.sub(r"[^\w]", "_", s.lower()).strip("_")
    return f"{clean(vendor)}_{clean(description)}_{clean(date)}{ext}"

def resolve_destinations(category: str, date_str: str, cfg: dict) -> list[dict]:
    destinations = []
    folders = cfg.get("folders", {})
    tax_cfg = cfg.get("tax_routing", {})
    primary = folders.get(category, {}).get("path")
    if primary:
        destinations.append({"label": category, "path": primary, "action": "move"})
    if category == "Deductible_Invoice":
        year = get_year(date_str)
        quarter = get_quarter(date_str)
        irs_base = tax_cfg.get("irs_deductible_base", "")
        if irs_base:
            irs_path = irs_base.replace("{year}", year)
            if irs_path != primary:
                destinations.append({"label": f"IRS_{year}/Deductible_Invoice", "path": irs_path, "action": "copy"})
        iva_base = tax_cfg.get("iva_quarter_base", "")
        if iva_base:
            iva_path = iva_base.replace("{year}", year).replace("{quarter}", quarter)
            destinations.append({"label": f"IVA_{year}/{quarter}", "path": iva_path, "action": "copy"})
    return destinations


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/config", methods=["GET"])
def get_config_route():
    return jsonify(load_config())

@app.route("/api/config", methods=["POST"])
def update_config_route():
    save_config(request.json)
    return jsonify({"ok": True})

@app.route("/api/analyse", methods=["POST"])
def analyse():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    f = request.files["file"]
    orig_name = secure_filename(f.filename)
    ext = Path(orig_name).suffix.lower()
    tmp_path = UPLOAD_TEMP / orig_name
    f.save(tmp_path)
    try:
        result = classify_receipt(tmp_path)
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        return jsonify({"error": str(e)}), 500

    cfg = load_config()
    category = result.get("category", "Personal")
    date_str = result.get("date", datetime.today().strftime("%d_%m_%Y"))
    destinations = resolve_destinations(category, date_str, cfg)
    suggested_name = build_filename(
        result.get("vendor", "unknown"),
        result.get("description", "receipt"),
        date_str, ext,
    )
    return jsonify({
        "original_name": orig_name,
        "tmp_path": str(tmp_path),
        "suggested_name": suggested_name,
        "category": category,
        "destinations": destinations,
        "vendor": result.get("vendor"),
        "date": date_str,
        "amount": result.get("amount"),
        "document_type": result.get("document_type"),
        "is_deductible": result.get("is_deductible", False),
        "confidence": result.get("confidence"),
        "reason": result.get("reason"),
        "available_categories": list(cfg["folders"].keys()),
    })

@app.route("/api/move", methods=["POST"])
def move_file():
    data = request.json
    tmp_path = Path(data["tmp_path"])
    category = data["category"]
    final_name = data["final_name"]
    date_str = data.get("date", datetime.today().strftime("%d_%m_%Y"))
    cfg = load_config()
    destinations = resolve_destinations(category, date_str, cfg)
    if not destinations:
        return jsonify({"error": f"No destinations for: {category}"}), 400

    moved = []
    source_for_copy = None
    for i, dest in enumerate(destinations):
        dest_dir = Path(dest["path"])
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / final_name
        counter = 1
        while dest_path.exists():
            stem = Path(final_name).stem
            sfx = Path(final_name).suffix
            dest_path = dest_dir / f"{stem}_{counter}{sfx}"
            counter += 1
        if i == 0:
            shutil.move(str(tmp_path), str(dest_path))
            source_for_copy = dest_path
        else:
            shutil.copy2(str(source_for_copy), str(dest_path))
        moved.append({"label": dest["label"], "final_path": str(dest_path), "action": dest["action"]})

    append_log({
        "timestamp": datetime.now().isoformat(),
        "original_name": data.get("original_name", final_name),
        "final_name": final_name,
        "category": category,
        "vendor": data.get("vendor"),
        "amount": data.get("amount"),
        "destinations": [m["label"] for m in moved],
    })
    return jsonify({"ok": True, "moved": moved})

@app.route("/api/move_batch", methods=["POST"])
def move_batch():
    items = request.json.get("items", [])
    results = []
    for item in items:
        try:
            r = move_file_logic(item)
            results.append({"ok": True, "original_name": item.get("original_name"), **r})
        except Exception as e:
            results.append({"ok": False, "original_name": item.get("original_name"), "error": str(e)})
    return jsonify({"results": results})

def move_file_logic(data: dict) -> dict:
    tmp_path = Path(data["tmp_path"])
    category = data["category"]
    final_name = data["final_name"]
    date_str = data.get("date", datetime.today().strftime("%d_%m_%Y"))
    cfg = load_config()
    destinations = resolve_destinations(category, date_str, cfg)
    if not destinations:
        raise ValueError(f"No destinations for: {category}")
    moved = []
    source_for_copy = None
    for i, dest in enumerate(destinations):
        dest_dir = Path(dest["path"])
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / final_name
        counter = 1
        while dest_path.exists():
            stem = Path(final_name).stem
            sfx = Path(final_name).suffix
            dest_path = dest_dir / f"{stem}_{counter}{sfx}"
            counter += 1
        if i == 0:
            shutil.move(str(tmp_path), str(dest_path))
            source_for_copy = dest_path
        else:
            shutil.copy2(str(source_for_copy), str(dest_path))
        moved.append({"label": dest["label"], "final_path": str(dest_path)})
    append_log({
        "timestamp": datetime.now().isoformat(),
        "original_name": data.get("original_name", final_name),
        "final_name": final_name,
        "category": category,
        "vendor": data.get("vendor"),
        "amount": data.get("amount"),
        "destinations": [m["label"] for m in moved],
    })
    return {"moved": moved}

@app.route("/api/discard", methods=["POST"])
def discard():
    p = Path(request.json.get("tmp_path", ""))
    if p.exists():
        p.unlink()
    return jsonify({"ok": True})

@app.route("/api/log", methods=["GET"])
def get_log():
    if LOG_PATH.exists():
        return jsonify(json.loads(LOG_PATH.read_text()))
    return jsonify([])

@app.route("/api/models", methods=["GET"])
def list_models():
    cfg = load_config()
    try:
        resp = requests.get(f"{cfg.get('ollama_url','http://localhost:11434')}/api/tags", timeout=5)
        return jsonify({"models": [m["name"] for m in resp.json().get("models", [])]})
    except Exception as e:
        return jsonify({"models": [], "error": str(e)})

if __name__ == "__main__":
    app.run(debug=True, port=5055)
