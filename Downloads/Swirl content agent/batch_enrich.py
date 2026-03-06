"""
Batch Enrichment Script
========================
Reads a Shopify product export CSV and enriches items
that are missing descriptions.

Supports both Shopify CSV format (Title, Body (HTML), Type, Tags)
and Toast CSV format (name, description, category).

Usage:
    python batch_enrich.py Shopify03052026.csv

Output:
    enriched_items.json  - Full enrichment results
    enrichments.jsonl    - Append-only log
    enrichment_checkpoint.json - Resume state (auto-saved after each item)
"""

import asyncio
import csv
import json
import sys
import os
import logging
from datetime import datetime
from pathlib import Path

from enrichment_agent import WineEnrichmentAgent

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("swirl.batch")


# ── Column mapping ──────────────────────────────────────────
# Auto-detect CSV format and normalize to internal field names

def normalize_row(row: dict) -> dict:
    """Map Shopify or Toast CSV columns to a common internal format."""
    # Detect format by checking for Shopify-specific columns
    if "Title" in row or "Body (HTML)" in row:
        # Shopify CSV format
        return {
            "name": row.get("Title", "").strip(),
            "description": row.get("Body (HTML)", "").strip(),
            "category": row.get("Type", "").strip(),
            "tags": row.get("Tags", "").strip(),
            "handle": row.get("Handle", "").strip(),
            "item_id": row.get("Handle", "").strip(),
            "image_url": row.get("Image Src", "").strip(),
            "vendor": row.get("Vendor", "").strip(),
            "sku": row.get("Variant SKU", "").strip(),
            "status": row.get("Status", "").strip(),
        }
    else:
        # Toast CSV format (original)
        return {
            "name": row.get("name", "").strip(),
            "description": row.get("description", "").strip(),
            "category": row.get("category", "").strip(),
            "tags": row.get("category", "").strip(),  # Toast uses category
            "handle": row.get("item id", "").strip(),
            "item_id": row.get("item id", "").strip(),
            "image_url": row.get("image url", "").strip(),
            "vendor": "",
            "sku": "",
            "status": "active",
        }


# ── Category filtering ──────────────────────────────────────
# These are non-wine product types/tags that should be SKIPPED.
# Uses both Shopify "Type" field AND individual tags for broad matching.

SKIP_TYPES = {
    # Shopify Type values
    "Whiskey", "Gin", "Vodka", "Rum", "Agave", "Brandy",
    "Liqueur", "Beer/Cider", "Bitters/Mixers", "Sake", "Shochu",
    "Non-Alcoholic", "Ready-to-Drink Cocktails", "Absinthe",
    "Aromatized Wine",
}

SKIP_TAGS = {
    # More granular Toast/tag categories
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
}

SKIP_NAME_KEYWORDS = {"fee", "charge", "gift card", "merchandise", "food"}


def is_wine_item(row: dict) -> bool:
    """Determine if a product is a wine (should be enriched) vs spirit/beer/other."""
    category = row.get("category", "")
    name = row.get("name", "")
    tags_str = row.get("tags", "")

    # Skip by Type
    if category in SKIP_TYPES:
        return False

    # Skip by individual tags
    if tags_str:
        item_tags = {t.strip() for t in tags_str.split(",")}
        if item_tags & SKIP_TAGS:
            return False

    # Skip by name keywords
    if any(kw in name.lower() for kw in SKIP_NAME_KEYWORDS):
        return False

    # Skip non-active products
    if row.get("status", "active") != "active":
        return False

    return True


def needs_enrichment(row: dict) -> bool:
    """Check if a product needs a description."""
    desc = row.get("description", "").strip()
    # Strip HTML tags to check for actual content
    import re
    clean = re.sub(r'<[^>]+>', '', desc).replace('&nbsp;', '').strip()
    return not bool(clean)


def deduplicate_wines(rows: list) -> list:
    """
    Deduplicate BTG items — e.g., "Wine X (Full Glass)" and "Wine X (Half Glass)"
    are the same wine. We only enrich once.
    """
    seen = {}
    for row in rows:
        name = row["name"]
        # Normalize by removing glass/bottle suffixes
        base_name = name
        for suffix in ["(Full Glass)", "(Half Glass)", "(Glass)", "(Bottle)"]:
            base_name = base_name.replace(suffix, "").strip()

        if base_name not in seen:
            seen[base_name] = row
            seen[base_name]["_base_name"] = base_name

    return list(seen.values())


# ── Checkpoint/resume support ────────────────────────────────

CHECKPOINT_FILE = "enrichment_checkpoint.json"


def load_checkpoint() -> set:
    """Load set of already-processed item handles/IDs."""
    if Path(CHECKPOINT_FILE).exists():
        with open(CHECKPOINT_FILE, "r") as f:
            data = json.load(f)
            return set(data.get("completed_ids", []))
    return set()


def save_checkpoint(completed_ids: set):
    """Save checkpoint after each successful enrichment."""
    with open(CHECKPOINT_FILE, "w") as f:
        json.dump({
            "last_updated": datetime.utcnow().isoformat(),
            "completed_count": len(completed_ids),
            "completed_ids": list(completed_ids),
        }, f)


# ── Main batch logic ─────────────────────────────────────────

async def main(csv_path: str):
    if not os.getenv("ANTHROPIC_API_KEY"):
        print("Set ANTHROPIC_API_KEY environment variable first")
        print("   export ANTHROPIC_API_KEY=sk-ant-...")
        sys.exit(1)

    # Read CSV and normalize columns
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        raw_rows = list(reader)

    all_rows = [normalize_row(r) for r in raw_rows]
    log.info(f"Loaded {len(all_rows)} items from CSV")

    # Filter to wines needing enrichment
    wine_rows = [r for r in all_rows if is_wine_item(r)]
    non_wine = len(all_rows) - len(wine_rows)
    needs_work = [r for r in wine_rows if needs_enrichment(r)]
    already_has = len(wine_rows) - len(needs_work)
    deduped = deduplicate_wines(needs_work)

    log.info(f"  {len(wine_rows)} wine items (skipped {non_wine} non-wine)")
    log.info(f"  {already_has} already have descriptions")
    log.info(f"  {len(needs_work)} need enrichment")
    log.info(f"  {len(deduped)} unique wines after dedup")

    # Load checkpoint for resume support
    completed_ids = load_checkpoint()
    if completed_ids:
        log.info(f"  Resuming — {len(completed_ids)} already completed in previous run")

    agent = WineEnrichmentAgent()
    results = []
    errors = []
    skipped_resume = 0

    for i, row in enumerate(deduped):
        name = row.get("_base_name", row["name"])
        item_id = row["item_id"]

        # Skip if already completed in a previous run
        if item_id in completed_ids:
            skipped_resume += 1
            continue

        log.info(f"[{i+1}/{len(deduped)}] {name}")

        try:
            enriched = await agent.enrich(name, skip_image=True)

            if enriched:
                enriched["item_id"] = item_id
                enriched["original_name"] = row["name"]
                enriched["category"] = row["category"]
                enriched["handle"] = row.get("handle", "")
                results.append(enriched)

                # Append to JSONL log
                record = {"timestamp": datetime.utcnow().isoformat(), **enriched}
                with open("enrichments.jsonl", "a") as f:
                    f.write(json.dumps(record) + "\n")

                # Save checkpoint
                completed_ids.add(item_id)
                save_checkpoint(completed_ids)

                log.info(f"  -> {enriched['title']}")
            else:
                errors.append({"name": name, "item_id": item_id, "error": "No data returned"})
                log.warning(f"  No data returned")

        except Exception as e:
            errors.append({"name": name, "item_id": item_id, "error": str(e)})
            log.error(f"  Error: {e}")
            # After an error (likely rate limit), wait extra long before next attempt
            log.info(f"  Cooling down 60s after error...")
            await asyncio.sleep(60)
            continue

        # Rate limit: 12 seconds between items (1 API call per item with web search)
        # Web search calls use ~3-5k input tokens; limit is 30k tokens/min
        if i < len(deduped) - 1:
            await asyncio.sleep(12)

    # Save results
    output_path = "enriched_items.json"
    with open(output_path, "w") as f:
        json.dump({
            "generated": datetime.utcnow().isoformat(),
            "csv_source": csv_path,
            "total_in_csv": len(all_rows),
            "wines_identified": len(wine_rows),
            "needed_enrichment": len(needs_work),
            "unique_after_dedup": len(deduped),
            "skipped_resume": skipped_resume,
            "successful": len(results),
            "errors": len(errors),
            "items": results,
            "error_log": errors,
        }, f, indent=2)

    log.info(f"\n{'='*60}")
    log.info(f"Done! {len(results)} wines enriched, {len(errors)} errors")
    log.info(f"Results saved to {output_path}")
    log.info(f"Log appended to enrichments.jsonl")
    if skipped_resume:
        log.info(f"Skipped {skipped_resume} items (already completed in previous run)")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python batch_enrich.py <shopify-export.csv>")
        sys.exit(1)

    asyncio.run(main(sys.argv[1]))
