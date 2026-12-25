"""Customer corrections must not turn a customer name into product or price facts."""

from app.business.quote_fallback import extract, explicit_customer_name


def test_customer_name_boundaries_and_quoted_value():
    draft = {'draft_type': 'quotation', 'quotation_data': {'lines': []}, 'quotation_hints': {}}
    message = ('87 và PK Mô Phỏng\nBệnh Viện\n07/01/2027\nThanh toán ngay\n'
               'Bao tay\nSố lượng 4')
    facts = extract(message, draft, {})
    assert facts['customer_query'] == '87 và PK Mô Phỏng'
    assert facts['pricelist_query'] == 'Bệnh Viện'
    assert facts['validity_date'] == '2027-01-07'
    assert facts['payment_term_query'] == 'Thanh toán ngay'
    assert facts['line_updates'] == [
        {'line_index': 1, 'product_query': 'Bao tay', 'quantity': 4}]
    assert explicit_customer_name('Tên khách hàng: " 87 và PK Mô Phỏng"') == '87 và PK Mô Phỏng'
