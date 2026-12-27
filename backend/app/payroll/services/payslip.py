
from decimal import Decimal
from io import BytesIO
import logging

from django.template.loader import render_to_string
from django.http import HttpResponse
from django.utils.text import slugify
from rest_framework import status

from xhtml2pdf import pisa

from common.branding import (
    get_organization_branding,
    load_organization_logo,
)

from ..models import PayrollSettings

logger = logging.getLogger(__name__)


ONES = [
    "", "One", "Two", "Three", "Four", "Five",
    "Six", "Seven", "Eight", "Nine",
]

TEENS = [
    "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen",
    "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen",
]

TENS = [
    "", "", "Twenty", "Thirty", "Forty",
    "Fifty", "Sixty", "Seventy", "Eighty", "Ninety",
]



def format_minutes(minutes):
    """80 -> "1 h 20 min", 45 -> "45 min", 0 -> "0 min"."""
    minutes = int(minutes or 0)
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} h {rest} min"
    if hours:
        return f"{hours} h"
    return f"{rest} min"

def _two_digit_words(number):
    if number < 10:
        return ONES[number]

    if number < 20:
        return TEENS[number - 10]

    return TENS[number // 10] + (
        " " + ONES[number % 10] if number % 10 else ""
    )


def _three_digit_words(number):
    parts = []

    if number >= 100:
        parts.append(ONES[number // 100] + " Hundred")
        number %= 100

    if number:
        parts.append(_two_digit_words(number))

    return " ".join(parts)


def amount_to_words(amount):
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))

    rupees = int(amount)
    paise = int((amount - Decimal(rupees)) * 100)

    if rupees == 0:
        words = "Zero"
    else:
        parts = []

        crore = rupees // 10000000
        rupees %= 10000000

        lakh = rupees // 100000
        rupees %= 100000

        thousand = rupees // 1000
        rupees %= 1000

        if crore:
            parts.append(_three_digit_words(crore) + " Crore")

        if lakh:
            parts.append(_three_digit_words(lakh) + " Lakh")

        if thousand:
            parts.append(_three_digit_words(thousand) + " Thousand")

        if rupees:
            parts.append(_three_digit_words(rupees))

        words = " ".join(parts)

    result = f"Rupees {words}"

    if paise:
        result += f" and {_two_digit_words(paise)} Paise"

    return result + " Only"


def format_amount(value):
    value = Decimal(str(value or 0))
    return f"{value:,.2f}"


def generate_payslip_pdf(payroll_record):
    """Batch 65: one-page payslip (payslip_view.build_context + templates/payslip.html)."""
    from .payslip_view import build_context
    html = render_to_string("payslip.html", build_context(payroll_record))
    pdf_buffer = BytesIO()
    pdf_status = pisa.CreatePDF(html, dest=pdf_buffer, encoding="utf-8")
    if pdf_status.err:
        raise RuntimeError("Unable to generate payslip PDF.")
    return pdf_buffer.getvalue()


def download_payslip_response(view, payroll_record):
    try:
        pdf_bytes = generate_payslip_pdf(payroll_record)
    except Exception:
        logger.exception(
            "Payslip PDF generation failed for payroll record %s.",
            payroll_record.id,
        )
        return view.failure(
            "Unable to generate payslip PDF.",
            http_status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    employee = payroll_record.employee
    employee_name = " ".join(
        part for part in [
            employee.first_name,
            employee.middle_name,
            employee.last_name,
        ]
        if part
    )

    payroll_month = payroll_record.payroll_run.period_start.strftime("%B_%Y")
    filename = (
        f"{slugify(employee_name) or 'employee'}_"
        f"{payroll_month}_Payslip.pdf"
    )

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Content-Length"] = len(pdf_bytes)

    return response
