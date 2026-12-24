"""Thin HTTP client for the Bellhaven CRM Sandbox API."""

from __future__ import annotations

from typing import Any

import httpx

from src.config import CRM_API_TOKEN, CRM_BASE_URL


class CRMClientError(RuntimeError):
    """Raised when the CRM API returns an error or auth fails."""


class CRMClient:
    def __init__(
        self,
        base_url: str = CRM_BASE_URL,
        token: str = CRM_API_TOKEN,
        timeout: float = 20.0,
    ) -> None:
        if not token:
            raise CRMClientError("CRM_API_TOKEN is not set. Check your .env file.")
        self.base_url = base_url.rstrip("/")
        self.api_base = f"{self.base_url}/api/v1"
        self.token = token
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        self.timeout = timeout

    def _client(self) -> httpx.Client:
        return httpx.Client(headers=self.headers, timeout=self.timeout)

    def crm_browser_url(self, account_id: str | None = None) -> str:
        base = f"{self.base_url}/crm/{self.token}/accounts"
        return f"{base}/{account_id}" if account_id else base

    def me(self) -> dict[str, Any]:
        with self._client() as client:
            resp = client.get(f"{self.api_base}/me")
            resp.raise_for_status()
            return resp.json()

    def _paginate(self, path: str, page_size: int = 50) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page = 1
        with self._client() as client:
            while True:
                resp = client.get(
                    f"{self.api_base}{path}",
                    params={"page": page, "page_size": page_size},
                )
                resp.raise_for_status()
                payload = resp.json()
                rows = payload.get("data", [])
                results.extend(rows)
                total = payload.get("total", len(results))
                if not rows or len(results) >= total:
                    break
                page += 1
        return results

    def list_accounts(self) -> list[dict[str, Any]]:
        return self._paginate("/accounts")

    def list_contacts(self) -> list[dict[str, Any]]:
        return self._paginate("/contacts")

    def get_account(self, account_id: str) -> dict[str, Any]:
        with self._client() as client:
            resp = client.get(f"{self.api_base}/accounts/{account_id}")
            resp.raise_for_status()
            return resp.json()

    def create_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._client() as client:
            resp = client.post(f"{self.api_base}/accounts", json=payload)
            if resp.status_code >= 400:
                raise CRMClientError(
                    f"POST /accounts failed ({resp.status_code}): {resp.text}"
                )
            return resp.json()

    def update_account(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._client() as client:
            resp = client.patch(f"{self.api_base}/accounts/{account_id}", json=payload)
            if resp.status_code >= 400:
                raise CRMClientError(
                    f"PATCH /accounts/{account_id} failed ({resp.status_code}): {resp.text}"
                )
            return resp.json()
