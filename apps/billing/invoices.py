"""GST invoice helpers. Prices are GST-inclusive; tax is split out for the invoice."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.files.base import ContentFile
from django.template.loader import render_to_string

CENT = Decimal("0.01")


def compute_gst(total: Decimal, customer_gstin: str = "") -> dict[str, Decimal]:
    rate = Decimal(settings.GST_RATE_PERCENT)
    taxable = (total * 100 / (100 + rate)).quantize(CENT, ROUND_HALF_UP)
    tax = total - taxable
    customer_state = customer_gstin[:2] if customer_gstin else settings.COMPANY_STATE_CODE
    if customer_state == settings.COMPANY_STATE_CODE:
        half = (tax / 2).quantize(CENT, ROUND_HALF_UP)
        return {"amount_taxable": taxable, "cgst": half, "sgst": tax - half, "igst": Decimal("0")}
    return {"amount_taxable": taxable, "cgst": Decimal("0"), "sgst": Decimal("0"), "igst": tax}


def render_invoice_pdf(invoice) -> bytes:
    from weasyprint import HTML

    html = render_to_string(
        "billing/invoice_pdf.html",
        {
            "invoice": invoice,
            "company": {
                "name": settings.COMPANY_LEGAL_NAME,
                "address": settings.COMPANY_ADDRESS,
                "gstin": settings.COMPANY_GSTIN,
                "state_code": settings.COMPANY_STATE_CODE,
            },
            "gst_rate": settings.GST_RATE_PERCENT,
            "half_rate": Decimal(settings.GST_RATE_PERCENT) / 2,
        },
    )
    return HTML(string=html, base_url=settings.SITE_URL).write_pdf()


def attach_pdf(invoice) -> None:
    pdf = render_invoice_pdf(invoice)
    invoice.pdf.save(f"{invoice.number}.pdf", ContentFile(pdf), save=True)
