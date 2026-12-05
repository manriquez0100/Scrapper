"""One-time catalog price transformation; original supplier costs stay unchanged."""
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import re

RULE_VERSION = 'ending-nine-00-29-v1'


def amount(value):
    try:
        if isinstance(value, bool): return Decimal(0)
        if '-' in str(value): return Decimal(0)
        result = Decimal(re.sub(r'[^0-9.]', '', str(value)))
        return result if result.is_finite() and result > 0 else Decimal(0)
    except (InvalidOperation, ValueError):
        return Decimal(0)


def marketing_price(value, cost=0):
    original = amount(value)
    whole = int(original.to_integral_value(rounding=ROUND_FLOOR))
    if whole < 1: return 0
    if whole < 10: return whole
    candidate = whole // 100 * 100 - 1 if whole % 100 <= 29 else (whole - 9) // 10 * 10 + 9
    candidate = max(9, candidate)
    # Never introduce a loss or erase a positive profit to force a suffix.
    if amount(cost) >= candidate:
        return whole if Decimal(whole) > amount(cost) else float(original)
    return candidate


def pricing_fields(book):
    original = amount(book.get('price') or book.get('precio'))
    if not original: return {}
    if book.get('pricingRuleVersion') == RULE_VERSION:
        return {'price': float(original), 'priceText': f'$ {original:,.0f}'}
    price = marketing_price(original, book.get('totalCostMXN') or book.get('total_cost_mxn'))
    return {'price': price, 'priceText': f'$ {price:,.0f}',
            'priceBeforeMarketing': float(original), 'pricingRuleVersion': RULE_VERSION}
