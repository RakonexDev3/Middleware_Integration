import json
import requests
import frappe

from frappe.utils import now_datetime


def sync_sales_order(doc, method=None):
    if not frappe.db.get_single_value(
        "Middleware External Settings", "enable_oms_order_sync"
    ):
        return

    sync_log = frappe.get_doc({
        "doctype": "Middleware Sync Log",
        "event": "push",
        "document_type": "Sales Order",
        "document": doc.name,
        "sync_type": "Single Document",
        "process_type": "Outgoing",
        "status": "Pending",
        "retry_count": 0,
    })

    sync_log.insert(ignore_permissions=True)

    frappe.enqueue(
        "middleware.apis.oms_sync.send_sales_order_to_oms",
        queue="default",
        enqueue_after_commit=True,
        sales_order=doc.name,
        sync_log_name=sync_log.name,
    )


def send_sales_order_to_oms(sales_order, sync_log_name):
    try:
        settings = frappe.get_single("Middleware External Settings")

        if not settings.order_sync_endpoint:
            raise Exception("OMS Order Sync Endpoint is not configured.")

        so = frappe.get_doc("Sales Order", sales_order)
        payload = build_oms_payload(so)

        sync_log = frappe.get_doc("Middleware Sync Log", sync_log_name)
        sync_log.request_payload = json.dumps(payload, indent=2, default=str)

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        endpoint = settings.order_sync_endpoint
        token = settings.get_password("order_sync_token")

        if token:
            headers["Authorization"] = f"Bearer {token}"

        response = requests.post(
            endpoint,
            json=payload,
            headers=headers,
            timeout=30,
        )

        response.raise_for_status()

        sync_log.status = "Success"
        sync_log.sync_time = now_datetime()
        sync_log.response_message = response.text
        sync_log.save(ignore_permissions=True)

        frappe.db.commit()

        return {
            "success": True,
            "sales_order": sales_order,
            "response": response.text,
        }

    except Exception:
        error_message = frappe.get_traceback()
        frappe.db.rollback()

        sync_log = frappe.get_doc("Middleware Sync Log", sync_log_name)
        sync_log.request_payload = json.dumps(payload, indent=2, default=str)
        sync_log.status = "Failed"
        sync_log.sync_time = now_datetime()
        sync_log.response_message = error_message
        sync_log.save(ignore_permissions=True)
        frappe.db.commit()

        frappe.log_error(
            title=f"OMS Sync Failed: {sales_order}",
            message=error_message,
        )

        return {
            "success": False,
            "sales_order": sales_order,
            "error": error_message,
        }


def build_oms_payload(so):
    phone = so.get("custom_contact_phone")

    address = ", ".join(filter(None, [
        so.get("address_line_1"),
        so.get("address_line_2"),
        so.get("city"),
        so.get("zone"),
        so.get("country"),
    ]))

    item_list = [
            {
                "line_item_id": item.line_item_id,
                "product_id": item.external_product_id,
                "product_code": item.item_code,
                "barcode": item.barcode,
                "product_name": item.item_name,
                "image": item.image_url,
                "quantity": item.qty,
                "unit_price": item.rate,
                "status": "cancelled" if so.docstatus == 2 else "active",
                "is_installable": bool(item.is_installable),
                "installation_type": item.installation_type,
                "installation_level": item.installation_level,
                "product_tags": item.product_tags,
                "gift_wrap": item.gift_wrap,
                "gift_message": item.gift_message,
            }
            for item in so.items
        ]

    if so.amended_from:
        amended_so = frappe.get_doc("Sales Order", so.amended_from)

        if amended_so.docstatus == 2:
                existing_item_codes = {
                    item.get("product_code") for item in item_list
                }

                for item in amended_so.items:
                    if item.item_code not in existing_item_codes:
                        item_list.append({
                            "line_item_id": item.line_item_id,
                            "product_id": item.external_product_id,
                            "product_code": item.item_code,
                            "barcode": item.barcode,
                            "product_name": item.item_name,
                            "image": item.image_url,
                            "quantity": item.qty,
                            "unit_price": item.rate,
                            "status": "cancelled",
                            "is_installable": bool(item.is_installable),
                            "installation_type": item.installation_type,
                            "installation_level": item.installation_level,
                            "product_tags": item.product_tags,
                            "gift_wrap": item.gift_wrap,
                            "gift_message": item.gift_message,
                        })

                        existing_item_codes.add(item.item_code)


    return {
        "order_number": so.sales_channel_order_ref,
        "sales_channel_order_id": so.sales_channel_order_id,
        "erp_order_id": so.name,
        "transaction_date": str(so.transaction_date),
        "status": so.sales_channel_order_status,
        "erp_status": so.status,
        "currency": so.currency,
        "total_amount": so.grand_total,
        "paid_amount": so.advance_paid,
        "total_outstanding": so.grand_total - so.advance_paid,
        "payment_method": so.payment_method,
        "payment_status": so.payment_status,
        "notes": so.notes,
        "customer": {
            "name": so.customer_name,
            "phone": phone,
            "address": address
        },
        "items": item_list
    }


@frappe.whitelist(methods=["POST"])
def update_sales_order_status(order_number, source_order_status, sync_source):

    request_payload = {
        "order_number": order_number,
        "oms_order_status": source_order_status,
        "sync_source": sync_source
    }

    sync_log = frappe.get_doc({
        "doctype": "Middleware Sync Log",
        "event": "update",
        "status": "Pending",
        "document_type": "Sales Order",
        "sync_type": "Single Document",
        "process_type": "Incoming",
        "request_payload": json.dumps(request_payload, indent=2),
        "retry_count": 0
    })

    sync_log.insert(ignore_permissions=True)
    frappe.db.commit()

    try:
        sales_order = frappe.db.get_value(
            "Sales Order",
            {
                "sales_channel_order_ref": order_number,
                "docstatus": 1
            },
            "name",
            order_by="creation desc"
        )

        if not sales_order:
            frappe.throw(f"No submitted Sales Order found against {order_number}.")

        so_doc = frappe.get_doc("Sales Order", sales_order)

        so_doc.oms_order_status = source_order_status
        so_doc.last_sync_source = sync_source

        so_doc.save()

        response = {
            "success": True,
            "sales_order": so_doc.name,
            "source_order_status": so_doc.oms_order_status,
            "sync_source": so_doc.last_sync_source,
            "message": "Sales Order status updated successfully."
        }

        sync_log.document = so_doc.name
        sync_log.status = "Success"
        sync_log.sync_time = now_datetime()
        sync_log.response_message = json.dumps(response, indent=2)
        sync_log.save(ignore_permissions=True)

        frappe.db.commit()

        return response

    except Exception:
        error_message = frappe.get_traceback()
        frappe.db.rollback()

        sync_log.status = "Failed"
        sync_log.request_payload = json.dumps(request_payload, indent=2, default=str)
        sync_log.sync_time = now_datetime()
        sync_log.response_message = error_message
        sync_log.save(ignore_permissions=True)

        frappe.db.commit()
        raise


def sync_order_status_to_mw(doc, method=None):
    if not frappe.db.get_single_value(
        "Middleware External Settings", "enable_mw_order_sync"
    ):
        return

    if (doc.last_sync_source or "").upper() != "OMS":
        return

    sync_log = frappe.get_doc({
        "doctype": "Middleware Sync Log",
        "event": "update",
        "document_type": "Sales Order",
        "document": doc.name,
        "sync_type": "Single Document",
        "process_type": "Outgoing",
        "status": "Pending",
        "retry_count": 0,
    })

    sync_log.insert(ignore_permissions=True)

    frappe.enqueue(
        "middleware.apis.oms_sync.send_order_status_to_mw",
        queue="default",
        enqueue_after_commit=True,
        sales_order=doc.name,
        sync_log_name=sync_log.name,
    )


def send_order_status_to_mw(sales_order, sync_log_name):
    response = None
    payload = {}

    try:
        settings = frappe.get_single("Middleware External Settings")
        so = frappe.get_doc("Sales Order", sales_order)
        sync_log = frappe.get_doc("Middleware Sync Log", sync_log_name)

        if not settings.mw_order_sync_endpoint:
            raise Exception("MW Order Status Sync Endpoint is not configured.")

        payload = {
            "order": {
                "id": so.sales_channel_order_id,
                "erp_order_id": so.name,
                "order_number": so.sales_channel_order_ref,
                "po_no": so.sales_channel_order_ref,
                "sales_channel": so.sales_channel,
                "order_date": str(so.transaction_date) if so.transaction_date else None,
                "delivery_date": str(so.delivery_date) if so.delivery_date else None,
                "oms_status": so.oms_order_status,
                "erp_status": so.status,
                "notes": so.notes,
            }
        }

        sync_log.request_payload = json.dumps(payload, indent=2, default=str)
        sync_log.save(ignore_permissions=True)

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        token = settings.get_password("mw_order_sync_token", raise_exception=False)

        if token:
            headers["Authorization"] = f"Bearer {token}"

        response = requests.post(
            settings.mw_order_sync_endpoint,
            json=payload,
            headers=headers,
            timeout=30,
        )

        response.raise_for_status()

        sync_log.status = "Success"
        sync_log.sync_time = now_datetime()
        sync_log.response_message = response.text
        sync_log.save(ignore_permissions=True)

    except Exception:
        error_message = frappe.get_traceback()

        sync_log = frappe.get_doc("Middleware Sync Log", sync_log_name)
        sync_log.request_payload = json.dumps(payload, indent=2, default=str)
        sync_log.status = "Failed"
        sync_log.sync_time = now_datetime()
        sync_log.response_message = (
            f"{response.status_code}: {response.text}\n\n{error_message}"
            if response is not None
            else error_message
        )
        sync_log.save(ignore_permissions=True)

        frappe.log_error(
            title=f"MW Order Status Sync Failed: {sales_order}",
            message=error_message,
        )