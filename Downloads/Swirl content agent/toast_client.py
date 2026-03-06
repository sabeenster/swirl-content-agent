"""
Toast POS API Client
====================
Handles authentication and menu item updates for Toast POS.

Toast API docs: https://doc.toasttab.com/openapi/
"""

import os
import logging
import httpx

log = logging.getLogger("swirl.toast")

TOAST_API_BASE = "https://ws-api.toasttab.com"


class ToastClient:
    def __init__(self):
        self.client_id = os.getenv("TOAST_CLIENT_ID", "")
        self.client_secret = os.getenv("TOAST_CLIENT_SECRET", "")
        self.restaurant_id = os.getenv("TOAST_RESTAURANT_ID", "")
        self.access_token = None
        self._token_expires_at = 0
        self.http = httpx.AsyncClient(timeout=30.0)

    async def _authenticate(self):
        """Get an access token from Toast's OAuth endpoint with caching."""
        import time
        # Reuse valid token
        if self.access_token and time.time() < self._token_expires_at:
            return

        if not self.client_id or not self.client_secret:
            log.warning("Toast credentials not configured, skipping auth")
            return

        try:
            response = await self.http.post(
                f"{TOAST_API_BASE}/authentication/v1/authentication/login",
                json={
                    "clientId": self.client_id,
                    "clientSecret": self.client_secret,
                    "userAccessType": "TOAST_MACHINE_CLIENT",
                },
            )
            response.raise_for_status()
            data = response.json()
            self.access_token = data["token"]["accessToken"]
            # Cache token for 11 hours (Toast tokens last 12h)
            self._token_expires_at = time.time() + (11 * 3600)
            log.info("Toast authentication successful")
        except httpx.HTTPStatusError as e:
            log.error(f"Toast auth failed: {e.response.status_code} - {e.response.text[:200]}")
            raise

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Toast-Restaurant-External-ID": self.restaurant_id,
            "Content-Type": "application/json",
        }

    async def update_menu_item(self, item_id: str, enriched: dict):
        """
        Update a Toast menu item with enriched wine data.

        Maps enriched fields to Toast's menu item schema:
        - description → item description
        - image_url → item image
        """
        if not self.access_token:
            await self._authenticate()

        if not self.access_token:
            log.warning("No Toast token, cannot update item")
            return

        # Toast menu item update payload
        # See: https://doc.toasttab.com/openapi/menus/operation/menusUpdate/
        update_payload = {}

        if enriched.get("description"):
            # Combine description + tasting notes for Toast's description field
            full_description = enriched["description"]
            if enriched.get("tasting_notes"):
                full_description += f"\n\nTasting Notes: {enriched['tasting_notes']}"
            if enriched.get("food_pairings"):
                full_description += f"\n\nPairs well with: {enriched['food_pairings']}"
            update_payload["description"] = full_description

        if enriched.get("image_url"):
            update_payload["imageUrl"] = enriched["image_url"]

        if enriched.get("title"):
            # Optionally update the display name to the cleaned version
            # Uncomment if you want the agent to rename items:
            # update_payload["name"] = enriched["title"]
            pass

        if not update_payload:
            log.info(f"Nothing to update for item {item_id}")
            return

        try:
            response = await self.http.patch(
                f"{TOAST_API_BASE}/menus/v2/menuItems/{item_id}",
                headers=self._headers(),
                json=update_payload,
            )
            response.raise_for_status()
            log.info(f"✅ Toast item {item_id} updated successfully")
        except httpx.HTTPStatusError as e:
            log.error(f"Toast API error updating {item_id}: {e.response.status_code} - {e.response.text}")
            raise

    async def get_menu_item(self, item_id: str) -> dict:
        """Fetch a single menu item from Toast."""
        if not self.access_token:
            await self._authenticate()

        response = await self.http.get(
            f"{TOAST_API_BASE}/menus/v2/menuItems/{item_id}",
            headers=self._headers(),
        )
        response.raise_for_status()
        return response.json()
