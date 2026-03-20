import frappe
from frappe.utils import now_datetime
from management.utils.jofotara_client import JoFotaraClient, JoFotaraDisabled, JoFotaraRequestError

DOCTYPE_LOG = "JoFotara Invoice Log"


def get_or_create_log(sales_invoice: str, uuid: str, payload_hash: str) -> frappe.model.document.Document:
    existing = frappe.db.get_all(
        DOCTYPE_LOG,
        filters={"sales_invoice": sales_invoice, "uuid": uuid},
        fields=["name"],
        limit=1,
    )
    if existing:
        return frappe.get_doc(DOCTYPE_LOG, existing[0].name)

    doc = frappe.get_doc({
        "doctype": DOCTYPE_LOG,
        "sales_invoice": sales_invoice,
        "uuid": uuid,
        "payload_hash": payload_hash,
        "status": "Queued",
        "attempts": 0,
    })
    doc.insert(ignore_permissions=True)
    return doc


def send_invoice_to_jofotara(
    *,
    sales_invoice: str,
    uuid: str,
    xml_content: str,
    request_id: str | None = None,
) -> dict:
    """
    Safe send wrapper:
    - Idempotent on (sales_invoice + uuid)
    - Does NOT increment attempts for dry-run
    """

    client = JoFotaraClient()

    # Use client's encoding, then hash the encoded payload for correlation
    encoded = client._encode_invoice(xml_content)
    payload_hash = frappe.utils.sha256_hash(encoded)

    log = get_or_create_log(
        sales_invoice=sales_invoice,
        uuid=uuid,
        payload_hash=payload_hash,
    )

    # 🚫 Already accepted → STOP
    if log.status == "Accepted":
        return {"status": "skipped", "reason": "already_accepted", "log": log.name}

    # Always store endpoint/request_id for traceability (even in dry-run)
    log.request_id = request_id
    log.endpoint = client._endpoint()
    log.payload_hash = payload_hash  # keep in sync
    log.save(ignore_permissions=True)

    # ✅ If dry-run: call client (it will return dry_run dict) BUT do not bump attempts/status
    if client.dry_run:
        response = client.submit_invoice(xml_content, request_id=request_id)
        log.response_preview = frappe.as_json(response)
        log.save(ignore_permissions=True)
        return response

    # Real send: bump attempts and set last_attempt_at
    log.attempts = (log.attempts or 0) + 1
    log.last_attempt_at = now_datetime()
    log.save(ignore_permissions=True)

    try:
        response = client.submit_invoice(xml_content, request_id=request_id)

        # If it returned dry_run for any reason, don't change status
        if isinstance(response, dict) and response.get("mode") == "dry_run":
            log.response_preview = frappe.as_json(response)
            log.save(ignore_permissions=True)
            return response

        log.status = "Sent"
        log.response_preview = frappe.as_json(response)
        log.save(ignore_permissions=True)
        return response

    except JoFotaraDisabled:
        log.status = "Failed"
        log.last_error = "E-invoicing disabled"
        log.save(ignore_permissions=True)
        raise

    except JoFotaraRequestError as e:
        log.status = "Failed"
        log.last_error = str(e)
        log.save(ignore_permissions=True)
        raise
