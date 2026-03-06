# 🍷 Swirl Wine Enrichment Agent

**Automated wine data enrichment for Castro's Swirl wine list, powered by AI.**

When a new wine is entered in Toast POS, this agent automatically:
1. Detects it's a wine (not a spirit, beer, or bar charge)
2. Searches the web for that specific wine
3. Generates a clean title, description, tasting notes, and food pairings
4. Finds a bottle image
5. Pushes the enriched data back to Toast

---

## Architecture

```
Toast POS → Webhook → Swirl Agent → Claude AI + Web Search → Toast API
                         │
                         ├── /webhook/toast    (auto: listens for new items)
                         ├── /enrich           (manual: enrich by name)
                         └── /enrichments      (view: all enrichment results)
```

## Quick Start

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Configure environment
```bash
cp .env.example .env
# Edit .env and add your ANTHROPIC_API_KEY
```

### 3. Run the server
```bash
python server.py
```

### 4. Test with a wine name
```bash
curl -X POST http://localhost:8000/enrich \
  -H "Content-Type: application/json" \
  -d '{"name": "Domaine Fouassier, Sauvignon blanc Les Chasseignes 2022 Sancerre, Loire, France"}'
```

### 5. Check results
```bash
curl http://localhost:8000/enrichments
```

---

## Batch Enrichment (Backfill Existing Items)

To enrich your existing catalog from a Shopify or Toast CSV export:

```bash
python3 batch_enrich.py Shopify03052026.csv
```

This will:
- Auto-detect CSV format (Shopify or Toast column names)
- Filter to wine items missing descriptions
- Deduplicate BTG variants (Full Glass / Half Glass = same wine)
- Enrich each one via AI + web search
- Save results to `enriched_items.json` and `enrichments.jsonl`
- Checkpoint progress (resumes where it left off if interrupted)

---

## Deployment

### Railway / Render (Recommended)
1. Push code to a GitHub repo
2. Connect to Railway or Render
3. Set environment variables
4. Deploy — you get a public URL like `https://swirl-agent.up.railway.app`

### Configure Toast Webhook
In your Toast admin portal:
1. Go to **Integrations → Webhooks**
2. Add a new webhook pointing to `https://your-domain.com/webhook/toast`
3. Subscribe to **Menu Item Created** and **Menu Item Updated** events

---

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/webhook/toast` | POST | Receives Toast webhook events |
| `/enrich` | POST | Manual enrichment (single or batch) |
| `/enrichments` | GET | View all enrichment results |
| `/health` | GET | Health check |

---

## How It Decides What to Enrich

The agent uses category-based filtering from your Toast data:

**✅ Enriches:** Wine regions (California, Burgundy, Piedmont, etc.), Champagne, Sake, By the Glass items that look like wine

**⏭️ Skips:** Bourbon, Scotch, Gin, Vodka, Beer, Mezcal, Tequila, Bar charges, Non-Alcoholic, Wine Accessories, etc.

---

## Cost Estimate

Each wine enrichment uses 1-2 Claude API calls (description + optional image search).
- ~$0.01-0.03 per wine item
- Full backfill of ~270 wines ~ $3-8
- Ongoing: a few cents per new wine added
- Batch mode skips image search by default (can be added in a second pass)
