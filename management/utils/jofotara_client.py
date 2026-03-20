import hashlib
import base64
import frappe
import requests
from typing import Dict, Any, Optional


class JoFotaraDisabled(Exception):
    """Raised when e-invoicing is disabled via config."""


class JoFotaraRequestError(Exception):
    """Raised when a network/HTTP error occurs while calling JoFotara."""


class JoFotaraClient:
    def __init__(self):
        self.enabled = bool(frappe.conf.get("einvoicing_enabled"))

        self.base_url = frappe.conf.get("jofotara_base_url")
        self.client_id = frappe.conf.get("jofotara_client_id")
        self.secret_key = frappe.conf.get("jofotara_secret_key")

        # Optional safety switch: if true, do not make any network calls
        self.dry_run = bool(frappe.conf.get("jofotara_dry_run"))

        # Timeouts (seconds)
        self.connect_timeout = int(frappe.conf.get("jofotara_connect_timeout") or 5)
        self.read_timeout = int(frappe.conf.get("jofotara_read_timeout") or 30)

        if self.enabled:
            if not all([self.base_url, self.client_id, self.secret_key]):
                raise ValueError("JoFotara enabled but configuration is incomplete")

    def is_enabled(self) -> bool:
        return self.enabled

    def _headers(self) -> Dict[str, str]:
        return {
            "Client-Id": self.client_id,
            "Secret-Key": self.secret_key,
            "Content-Type": "application/json",
        }

    def _encode_invoice(self, xml_content: str) -> str:
        return base64.b64encode(xml_content.encode("utf-8")).decode("utf-8")

    def _endpoint(self) -> str:
        base = (self.base_url or "").rstrip("/")
        return f"{base}/core/invoices/"

    def submit_invoice(self, xml_content: str, *, request_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Submit invoice to JoFotara.

        Security:
          - Will NOT send anything if e-invoicing is disabled.
          - Supports dry-run mode (no network).
          - Never logs secrets or invoice payload.
        """
        if not self.enabled:
            raise JoFotaraDisabled("E-invoicing is disabled (einvoicing_enabled = false)")

        encoded = self._encode_invoice(xml_content)
        payload = {"invoice": encoded}
        url = self._endpoint()

        # Fingerprint for auditing without exposing invoice content
        payload_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()

        # ✅ Dry-run: do not call JoFotara at all
        if self.dry_run:
            return {
                "mode": "dry_run",
                "request_id": request_id or "-",
                "endpoint": url,
                "payload_hash": payload_hash,
                "invoice_b64_length": len(encoded),
            }

        try:
            resp = requests.post(
                url,
                headers=self._headers(),
                json=payload,
                timeout=(self.connect_timeout, self.read_timeout),
            )
        except requests.RequestException as e:
            # Never log payload/headers (secrets)
            frappe.log_error(
                title="JoFotara Request Failed",
                message=f"Network error calling JoFotara. request_id={request_id or '-'} error={repr(e)}",
            )
            raise JoFotaraRequestError("Network error while calling JoFotara") from e

        # Try parsing response JSON (without leaking sensitive data)
        try:
            data = resp.json()
        except Exception:
            data = {"raw_text": (resp.text or "")[:500]}

        if not resp.ok:
            frappe.log_error(
                title="JoFotara HTTP Error",
                message=(
                    f"HTTP {resp.status_code} from JoFotara. request_id={request_id or '-'} "
                    f"payload_hash={payload_hash} response_preview={str(data)[:500]}"
                ),
            )
            raise JoFotaraRequestError(f"JoFotara returned HTTP {resp.status_code}")

        # Attach payload_hash for internal correlation (optional)
        if isinstance(data, dict):
            data.setdefault("_meta", {})
            if isinstance(data["_meta"], dict):
                data["_meta"].update({"request_id": request_id or "-", "payload_hash": payload_hash})

        return data
