"""
Swirl Wine Enrichment Agent for Castro
=======================================
Webhook server that listens for new Toast inventory items,
identifies wines, and enriches them with AI-generated descriptions,
tasting notes, and bottle images.

Usage:
    python3 server.py

Environment variables:
    ANTHROPIC_API_KEY   - Your Anthropic API key
    TOAST_CLIENT_ID     - Toast API client ID
    TOAST_CLIENT_SECRET - Toast API client secret
    TOAST_RESTAURANT_ID - Your Toast restaurant GUID
    PORT                - Server port (default: 8000)
    WEBHOOK_SECRET      - Optional shared secret for webhook verification
"""

import os
import json
import logging
import hashlib
import hmac
from datetime import datetime

from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from fastapi.responses import JSONResponse
import uvicorn

from enrichment_agent import WineEnrichmentAgent
from toast_client import ToastClient

# ── Logging ──────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("swirl_agent.log"),
    ],
)
log = logging.getLogger("swirl")

# ── App ──────────────────────────────────────────────────────────────
app = FastAPI(title="Swirl Wine Enrichment Agent", version="1.1.0")

agent = WineEnrichmentAgent()
toast = ToastClient()

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# ── Category filtering ──────────────────────────────────────────────
# Non-wine product types/tags to SKIP (matches both Toast and Shopify taxonomy)
SKIP_TYPES = {
    # Shopify Type values
    "Whiskey", "Gin", "Vodka", "Rum", "Agave", "Brandy",
    "Liqueur", "Beer/Cider", "Bitters/Mixers", "Sake", "Shochu",
    "Non-Alcoholic", "Ready-to-Drink Cocktails", "Absinthe",
    "Aromatized Wine",
}

SKIP_TAGS = {
    # Granular Toast/tag categories
    "Bourbon", "Scotch", "Rye Whiskey", "American Whiskey",
    "Irish Whiskey", "Japanese Whiskey", "World Whiskey",
    "Tequila", "Mezcal",
    "Cognac", "Armagnac", "Apple Brandy/Calvados",
    "Herbal Liqueur", "Fruit Liqueur", "Citrus Liqueur",
    "Chocolate Liqueur", "Anise Liqueur", "Nut Liqueur",
    "Bitter Apertif", "Bitters",
    "Vermouth",
    "Beer", "Cider", "IPA",
    "Mixers",
    "Bar charges",
    "Wine Accessories",
    # Legacy Toast categories
    "Agave", "Americano",
}

SKIP_NAME_KEYWORDS = {"fee", "charge", "gift card", "merchandise", "food"}

# Wine region categories (positive match for Toast webhook events)
WINE_CATEGORIES = {
    "Abruzzo", "Alsace", "Alto-Adige", "Argentina", "Australia", "Austria",
    "Basilicata", "Beaujolais", "Bordeaux", "Burgundy", "By the glass",
    "California", "Campania", "Champagne", "Chili", "Germany", "Greece",
    "Hungary", "Israel", "Lebanon", "Loire Valley", "New Zealand", "Oregon",
    "Piedmont", "Portugal", "Puglia", "Rhone Valley", "Sardinia", "Sicily",
    "South Africa", "Spain", "Tuscany", "Umbria", "Veneto", "Washington",
    "Sparkling",
    # Shopify Type values that are wine regions
    "France", "Italy", "America",
}


def should_enrich(item):
    """Decide if a Toast/Shopify item should be enriched as a wine."""
    category = item.get("category", "")
    name = item.get("name", "")
    tags_str = item.get("tags", "")

    # Skip by category/type
    if category in SKIP_TYPES or category in SKIP_TAGS:
        return False

    # Skip by individual tags (for Shopify items with comma-separated tags)
    if tags_str:
        item_tags = {t.strip() for t in tags_str.split(",")}
        if item_tags & (SKIP_TYPES | SKIP_TAGS):
            return False

    # Skip items that are clearly not wine
    if any(kw in name.lower() for kw in SKIP_NAME_KEYWORDS):
        return False

    # Enrich if it's a known wine category
    if category in WINE_CATEGORIES:
        return True

    # Fallback: check if the name looks like a wine
    wine_signals = ["cabernet", "chardonnay", "pinot", "merlot", "sauvignon",
                    "syrah", "shiraz", "riesling", "malbec", "grenache",
                    "nebbiolo", "sangiovese", "tempranillo", "zinfandel",
                    "brut", "rosé", "rose", "blanc", "noir", "cru",
                    "vineyard", "winery", "estate", "reserve", "vintage"]
    name_lower = name.lower()
    return any(signal in name_lower for signal in wine_signals)


async def process_new_item(item):
    """Background task: enrich a single wine item and push back to Toast."""
    item_id = item.get("item_id", "unknown")
    name = item.get("name", "unknown")

    log.info(f"Processing: {name}")

    try:
        # Step 1: AI enrichment (search + generate)
        enriched = await agent.enrich(name)

        if not enriched:
            log.warning(f"  No enrichment data for: {name}")
            return

        log.info(f"  Title: {enriched['title']}")
        log.info(f"  Description: {enriched['description'][:80]}...")
        log.info(f"  Image: {'found' if enriched.get('image_url') else 'not found'}")

        # Step 2: Push enriched data back to Toast
        if os.getenv("TOAST_CLIENT_ID"):
            await toast.update_menu_item(item_id, enriched)
            log.info(f"  Updated Toast item: {item_id}")
        else:
            log.info(f"  [DEV MODE] Would update Toast. Enriched data:")
            log.info(json.dumps(enriched, indent=2))

        # Step 3: Save to local enrichment log
        save_enrichment(item_id, name, enriched)

    except Exception as e:
        log.error(f"  Error enriching {name}: {e}", exc_info=True)


def save_enrichment(item_id, original_name, enriched):
    """Append enrichment results to a local JSON log."""
    log_path = "enrichments.jsonl"
    record = {
        "timestamp": datetime.utcnow().isoformat(),
        "item_id": item_id,
        "original_name": original_name,
        **enriched,
    }
    with open(log_path, "a") as f:
        f.write(json.dumps(record) + "\n")


# ── Webhook Endpoints ────────────────────────────────────────────────

@app.post("/webhook/toast")
async def toast_webhook(request: Request, background_tasks: BackgroundTasks):
    """
    Receives Toast webhook events for menu item changes.
    Toast sends POST requests when items are created or updated.
    """
    body = await request.body()

    # Verify webhook signature if configured
    if WEBHOOK_SECRET:
        signature = request.headers.get("Toast-Signature", "")
        expected = hmac.new(
            WEBHOOK_SECRET.encode(), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise HTTPException(status_code=401, detail="Invalid signature")

    payload = json.loads(body)
    event_type = payload.get("eventType", "")

    log.info(f"Webhook received: {event_type}")

    # Handle menu item creation/update events
    if event_type in ("MENU_ITEM_CREATED", "MENU_ITEM_UPDATED"):
        item = {
            "item_id": payload.get("itemId", ""),
            "name": payload.get("itemName", ""),
            "category": payload.get("category", ""),
        }

        if should_enrich(item):
            log.info(f"  Queuing enrichment for: {item['name']}")
            background_tasks.add_task(process_new_item, item)
        else:
            log.info(f"  Skipping non-wine item: {item['name']}")

    return JSONResponse({"status": "ok"})


@app.post("/enrich")
async def manual_enrich(request: Request, background_tasks: BackgroundTasks):
    """
    Manual enrichment endpoint for testing or batch processing.

    POST /enrich
    Body: {"name": "Domaine Fouassier, Sauvignon Blanc 2022 Sancerre"}

    Or batch:
    Body: {"items": [{"name": "...", "item_id": "..."}, ...]}
    """
    payload = await request.json()

    # Single item
    if "name" in payload:
        item = {
            "item_id": payload.get("item_id", "manual"),
            "name": payload["name"],
            "category": payload.get("category", ""),
        }
        background_tasks.add_task(process_new_item, item)
        return {"status": "queued", "name": item["name"]}

    # Batch
    if "items" in payload:
        queued = []
        for item_data in payload["items"]:
            item = {
                "item_id": item_data.get("item_id", "manual"),
                "name": item_data["name"],
                "category": item_data.get("category", ""),
            }
            if should_enrich(item):
                background_tasks.add_task(process_new_item, item)
                queued.append(item["name"])
        return {"status": "queued", "count": len(queued), "items": queued}

    raise HTTPException(status_code=400, detail="Provide 'name' or 'items'")


@app.get("/enrichments")
async def list_enrichments():
    """View all enrichment results."""
    results = []
    log_path = "enrichments.jsonl"
    if os.path.exists(log_path):
        with open(log_path) as f:
            for line in f:
                if line.strip():
                    results.append(json.loads(line))
    return {"count": len(results), "enrichments": results}


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "agent": "Swirl Wine Enrichment Agent",
        "timestamp": datetime.utcnow().isoformat(),
        "toast_connected": bool(os.getenv("TOAST_CLIENT_ID")),
    }


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    log.info(f"Swirl Wine Enrichment Agent starting on port {port}")
    uvicorn.run(app, host="0.0.0.0", port=port)
