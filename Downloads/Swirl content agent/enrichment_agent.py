"""
Wine Enrichment Agent
=====================
Takes a raw wine name from Toast POS / Shopify and returns enriched data:
- Clean title
- Description (2-3 sentences, wine-list style)
- Tasting notes
- Bottle image URL

Uses Anthropic Claude API with web search to find accurate wine information.
Includes validation to prevent mismatched descriptions.
"""

import os
import json
import re
import logging
import asyncio
import httpx

log = logging.getLogger("swirl.agent")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"


class WineEnrichmentAgent:
    def __init__(self):
        self.client = httpx.AsyncClient(timeout=90.0)

    async def _api_call_with_retry(self, payload, max_retries=7):
        """Make an Anthropic API call with automatic retry on 429/529 rate limits."""
        for attempt in range(max_retries):
            try:
                response = await self.client.post(
                    ANTHROPIC_API_URL,
                    headers={
                        "x-api-key": ANTHROPIC_API_KEY,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json=payload,
                )
            except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout) as e:
                wait = 10 * (attempt + 1)
                log.warning(f"  Connection error: {e}, waiting {wait}s (attempt {attempt+1}/{max_retries})")
                await asyncio.sleep(wait)
                continue

            if response.status_code in (429, 529):
                # Parse retry-after, default to escalating waits
                try:
                    retry_after = int(response.headers.get("retry-after", "60"))
                except (ValueError, TypeError):
                    retry_after = 60
                wait = max(retry_after, 30 * (attempt + 1))
                log.warning(f"  Rate limited ({response.status_code}), waiting {wait}s (attempt {attempt+1}/{max_retries})")
                await asyncio.sleep(wait)
                continue

            if response.status_code >= 500:
                wait = 15 * (attempt + 1)
                log.warning(f"  Server error ({response.status_code}), waiting {wait}s (attempt {attempt+1}/{max_retries})")
                await asyncio.sleep(wait)
                continue

            response.raise_for_status()
            return response.json()
        raise Exception(f"Failed after {max_retries} retries (last status: {response.status_code})")

    async def enrich(self, raw_name, skip_image=False):
        """
        Main enrichment pipeline:
        1. Use Claude + web search to find wine details
        2. Validate the result matches the input product
        3. Use a second search to find bottle image (unless skip_image=True)
        4. Return structured data
        """
        if not raw_name or len(raw_name.strip()) < 3:
            log.warning(f"Skipping empty/too-short name: '{raw_name}'")
            return None

        # Step 1: Get wine details via Claude with web search
        wine_data = await self._search_and_describe(raw_name)
        if not wine_data:
            return None

        # Step 2: Validate — does the description actually match this wine?
        if not self._validate_match(raw_name, wine_data):
            log.warning(f"MISMATCH detected for '{raw_name}' — description doesn't match, skipping")
            return None

        # Step 3: Find bottle image (skippable for batch runs to reduce API calls)
        if skip_image:
            wine_data["image_url"] = ""
        else:
            image_url = await self._find_bottle_image(raw_name, wine_data.get("producer", ""))
            wine_data["image_url"] = image_url

        return wine_data

    def _validate_match(self, raw_name: str, wine_data: dict) -> bool:
        """
        Validate that the enriched data actually describes the requested wine.
        Catches cases where Claude searched for the wrong wine or hallucinated.
        """
        name_lower = raw_name.lower()
        title_lower = wine_data.get("title", "").lower()
        desc_lower = wine_data.get("description", "").lower()

        # Extract key words from the original name (producer, varietal, region, vintage)
        # At least some of these should appear in the generated title or description
        name_words = set(re.findall(r'[a-z]{3,}', name_lower))

        # Remove very common words that don't help with matching
        stop_words = {
            "the", "and", "for", "from", "with", "that", "this", "wine",
            "blend", "reserve", "gran", "grand", "cru", "single", "old",
            "new", "year", "full", "half", "glass", "bottle", "red", "white",
        }
        name_words -= stop_words

        # Check if at least 2 significant words from the product name
        # appear in the title or description
        title_words = set(re.findall(r'[a-z]{3,}', title_lower))
        desc_words = set(re.findall(r'[a-z]{3,}', desc_lower))
        all_result_words = title_words | desc_words

        overlap = name_words & all_result_words
        overlap_pct = len(overlap) / max(len(name_words), 1)

        if overlap_pct < 0.15:
            log.warning(
                f"  Low match ({overlap_pct:.0%}): name words={name_words}, "
                f"overlap={overlap}"
            )
            return False

        # Cross-category check: if input is clearly a spirit, output shouldn't
        # describe a wine (and vice versa)
        spirit_terms = {"bourbon", "whiskey", "whisky", "scotch", "mezcal",
                        "tequila", "vodka", "gin", "rum", "cognac"}
        wine_terms = {"vineyard", "vintage", "winery", "appellation", "terroir",
                      "tannin", "tannins", "sommelier"}

        name_is_spirit = bool(name_words & spirit_terms)
        desc_is_wine = bool(desc_words & wine_terms)
        name_is_wine = bool(name_words & wine_terms) or any(
            w in name_lower for w in ["pinot", "cabernet", "chardonnay", "merlot",
                                       "sauvignon", "riesling", "sangiovese"]
        )
        desc_is_spirit = bool(desc_words & spirit_terms) or any(
            w in desc_lower for w in ["distillery", "distilled", "barrel proof",
                                       "pot still", "single malt", "blended malt"]
        )

        if name_is_spirit and desc_is_wine and not name_is_wine:
            log.warning(f"  Category mismatch: product is a spirit but description is about wine")
            return False

        if name_is_wine and desc_is_spirit and not name_is_spirit:
            log.warning(f"  Category mismatch: product is a wine but description is about a spirit")
            return False

        return True

    async def _search_and_describe(self, raw_name: str):
        """Use Claude with web search to find wine details and generate descriptions."""

        prompt = f"""You are a wine data enrichment agent for a restaurant wine list app called Swirl.

I need you to research this wine and return structured data:

RAW PRODUCT NAME: "{raw_name}"

IMPORTANT: Research THIS EXACT wine/product. Do NOT substitute a different wine or product.
If you cannot find this specific product, return {{"title": "", "error": "not found"}} instead of guessing.

Please search the web to find information about this specific wine, then return a JSON object with:

1. "title" - A clean, properly formatted wine name for a wine list. Format: Producer, "Cuvée Name" Varietal Vintage, Appellation. Remove any "(Full Glass)" or "(Half Glass)" suffixes. Keep it elegant but informative.

2. "producer" - Just the producer/winery name

3. "varietal" - The grape variety or blend

4. "vintage" - The vintage year (or "NV" for non-vintage)

5. "region" - The wine region and country

6. "appellation" - The specific appellation (e.g., "Sancerre", "Napa Valley")

7. "description" - A compelling 2-3 sentence description suitable for an upscale wine list. Mention the producer's story or the wine's character. Write in a warm, knowledgeable tone — like a great sommelier would describe it to a guest. Do NOT use generic filler.

8. "tasting_notes" - Specific tasting notes as a single string. Include aromas, flavors, texture, and finish. Be specific (e.g., "Meyer lemon, wet stone, white peach" not just "citrus fruits"). 3-4 sentences.

9. "food_pairings" - 3-4 specific food pairing suggestions as a comma-separated string.

10. "rating_info" - Any professional ratings you find (e.g., "92 pts Wine Spectator"). Empty string if none found.

Return ONLY valid JSON, no markdown code fences, no explanation. If you cannot find this specific wine, return {{"title": "", "error": "not found"}}."""

        try:
            data = await self._api_call_with_retry({
                "model": "claude-sonnet-4-20250514",
                "max_tokens": 1500,
                "tools": [
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                    }
                ],
                "messages": [
                    {"role": "user", "content": prompt}
                ],
            })

            # Extract text from response (may have multiple content blocks due to tool use)
            text_parts = []
            for block in data.get("content", []):
                if block.get("type") == "text":
                    text_parts.append(block["text"])

            full_text = "\n".join(text_parts).strip()

            # Parse JSON from response
            result = self._parse_json_response(full_text)

            # Check if Claude said "not found"
            if result and result.get("error") == "not found":
                log.info(f"  Claude could not find this specific wine")
                return None

            # Check if title is empty (another "not found" signal)
            if result and not result.get("title", "").strip():
                log.info(f"  Claude returned empty title — product not found")
                return None

            return result

        except httpx.HTTPStatusError as e:
            log.error(f"Claude API HTTP error: {e.response.status_code} - {e.response.text[:200]}")
            return None
        except Exception as e:
            log.error(f"Claude API error: {e}", exc_info=True)
            return None

    async def _find_bottle_image(self, raw_name: str, producer: str) -> str:
        """Search for a bottle image URL using Claude with web search."""

        prompt = f"""Find a product image URL for this wine bottle:

Wine: "{raw_name}"
Producer: "{producer}"

Search for this wine on Vivino, Wine.com, Wine-Searcher, or the producer's website.

Return ONLY a direct image URL (ending in .jpg, .png, or .webp) of the wine bottle.
If you find multiple, pick the cleanest product shot.
If you cannot find an exact match, return "none".

Return ONLY the URL or "none", nothing else."""

        try:
            data = await self._api_call_with_retry({
                "model": "claude-sonnet-4-20250514",
                "max_tokens": 500,
                "tools": [
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                    }
                ],
                "messages": [
                    {"role": "user", "content": prompt}
                ],
            })

            text_parts = []
            for block in data.get("content", []):
                if block.get("type") == "text":
                    text_parts.append(block["text"])

            full_text = "\n".join(text_parts).strip()

            # Extract URL if present
            url_match = re.search(r'https?://\S+\.(?:jpg|jpeg|png|webp)\S*', full_text, re.IGNORECASE)
            if url_match:
                url = url_match.group(0).rstrip('.,;)"\'')
                return url

            return ""

        except Exception as e:
            log.error(f"Image search error: {e}", exc_info=True)
            return ""

    def _parse_json_response(self, text: str):
        """Robustly parse JSON from Claude's response."""
        # Try direct parse
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Try extracting JSON from markdown code block
        json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
        if json_match:
            try:
                return json.loads(json_match.group(1))
            except json.JSONDecodeError:
                pass

        # Try finding first { to last }
        start = text.find('{')
        end = text.rfind('}')
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass

        log.warning(f"Could not parse JSON from response: {text[:200]}...")
        return None
