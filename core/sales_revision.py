"""Revisão de vendas históricas com contas a receber já lançadas."""
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .billing import conversion, snapshot, subtotal, validate_quantity
from .catalog import available_products
from .models import Company, Document, Order, OrderItem, Receivable, StatementLine
from .services import authorize
from .statements import create_statement, statement_action
from .workflow import event


def parse_revision(data):
    try:
        start = date.fromisoformat(data['start'])
        end = date.fromisoformat(data['end'])
        total = Decimal(data['total'])
        previous_total = Decimal(data['previous_total']) if 'previous_total' in data else total
        order_rows = {
            UUID(row['id']): (date.fromisoformat(row['date']), [
                (UUID(line['product']), Decimal(line['quantity']), line['unit'], Decimal(line['factor']), Decimal(line['price']))
                for line in row['items']
            ]) for row in data['orders']
        }
        accounts = {
            UUID(row['id']): (Decimal(row['current_amount']), {UUID(order_id) for order_id in row['orders']})
            for row in data['accounts']
        }
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation) as exc:
        raise ValidationError('Confira as datas, os pedidos, os preços e as contas no arquivo da revisão.') from exc
    if (not timedelta(0) <= end - start <= timedelta(days=30) or end > timezone.localdate()
            or not total.is_finite() or total <= 0 or not previous_total.is_finite() or previous_total <= 0
            or not order_rows or not accounts
            or len(accounts) != len(data['accounts']) or len(order_rows) != len(data['orders'])):
        raise ValidationError('Informe um período já realizado, pedidos e contas únicas, e o total aprovado.')
    assigned = [pk for _, ids in accounts.values() for pk in ids]
    if len(assigned) != len(order_rows) or set(assigned) != set(order_rows):
        raise ValidationError('Cada pedido deve pertencer a uma única conta da revisão.')
    return start, end, total, previous_total, order_rows, accounts


def line_values(items, *, include_price=True):
    values = ((item.product_id, item.product_name, item.quantity, item.unit, item.billed_unit,
               item.billing_factor, item.unit_price_snapshot) for item in items)
    return Counter(row if include_price else row[:-1] for row in values)


@transaction.atomic
def revise_sales(user, client, data, evidence, *, apply=False):
    if len(evidence.strip()) < 5:
        raise ValidationError('Informe a referência do fechamento aprovado.')
    for permission in ('change_receivable', 'confirm_delivery', 'cancel_issued', 'change_clientstatement', 'add_clientstatement'):
        authorize(user, client.company, f'core.{permission}')
    company = Company.objects.select_for_update().get(pk=client.company_id)
    if not client.active or not company.active or not company.operational_enabled:
        raise ValidationError('Empresa e cliente devem estar ativos.')
    start, end, total, previous_total, order_rows, account_rows = parse_revision(data)
    repricing = previous_total != total
    order_ids = set(order_rows)
    account_ids = set(account_rows)
    orders = list(Order.objects.select_for_update().filter(company=company, client=client, synthetic=False,
                  date__range=(start, end)).exclude(status='CANCELADO').filter(
                      Q(pk__in=order_ids) | Q(status__in=('EMITIDO', 'ENTREGUE', 'LIBERADO_FECHAMENTO', 'FECHADO')),
                  ).prefetch_related('items').order_by('date', 'pk'))
    if {order.pk for order in orders} != order_ids:
        raise ValidationError('A revisão deve incluir todos os pedidos faturados do cliente no período.')
    if any(order.status not in ('ENTREGUE', 'LIBERADO_FECHAMENTO') or order.date != order_rows[order.pk][0]
           or not order.delivered_at or order.issued_snapshot or order.issued_at or order.commercial_number for order in orders):
        raise ValidationError('Confira as datas e confirmações. Pedidos com comprovante emitido exigem revisão própria.')
    if Document.objects.filter(order__in=orders, superseded=False).exists():
        raise ValidationError('Há comprovantes vinculados aos pedidos desta revisão.')

    accounts = list(Receivable.objects.select_for_update().filter(company=company, client=client, voided=False).order_by('pk'))
    selected = [row for row in accounts if row.pk in account_ids]
    if {row.pk for row in selected} != account_ids or sum(row.amount for row in selected) != previous_total:
        raise ValidationError('O total anterior deve coincidir com o valor das contas existentes selecionadas.')
    keys = set(map(str, order_ids))
    for row in accounts:
        if row.pk in account_ids:
            if (row.amount != account_rows[row.pk][0] or not account_rows[row.pk][1] or set(row.source_orders) - keys
                    or row.external_invoice_date or row.external_invoice_number or row.payments.exists() or row.due_on):
                raise ValidationError('Há contas alteradas, com outros pedidos, vencimento confirmado, nota fiscal ou recebimento.')
            if repricing and set(row.source_orders) != set(map(str, account_rows[row.pk][1])):
                raise ValidationError('A revisão dos preços deve preservar os pedidos de cada conta a receber.')
        elif keys.intersection(row.source_orders):
            raise ValidationError('Há pedidos vinculados a contas fora da revisão.')

    statement_lines = (StatementLine.objects.filter(order__in=orders, active=True).select_related('statement').order_by('statement_id'))
    statements = {line.statement_id: line.statement for line in statement_lines}
    if any(row.status != 'RASCUNHO' for row in statements.values()) or StatementLine.objects.filter(
            statement_id__in=statements, active=True).exclude(order_id__in=order_ids).exists():
        raise ValidationError('A revisão só pode substituir demonstrativos ainda não enviados e inteiramente incluídos no arquivo.')
    purchase_orders = {row.purchase_order for row in statements.values() if row.purchase_order}
    purchase_orders.update(order.purchase_order for order in orders if order.purchase_order)
    if len(purchase_orders) > 1:
        raise ValidationError('Há mais de uma ordem de compra. Confira os demonstrativos antes da revisão.')

    product_ids = {line[0] for _, lines in order_rows.values() for line in lines}
    products = available_products(company).filter(active=True).in_bulk(product_ids)
    prepared = {}
    order_totals = {}
    previous_order_totals = {}
    for order in orders:
        items = []
        for product_id, quantity, unit, factor, price in order_rows[order.pk][1]:
            if (product_id not in products or not quantity.is_finite() or quantity <= 0
                    or not price.is_finite() or price <= 0 or not factor.is_finite() or factor <= 0):
                raise ValidationError('Confira o produto, a quantidade, o preço e a conversão dos pedidos.')
            product = products[product_id]
            values = conversion(product, unit, factor if unit == 'KG' and product.unit == 'UN' else None)
            if factor != values['billing_factor']:
                raise ValidationError('O fator de conversão é incompatível com a unidade do produto.')
            item = OrderItem(order=order, product=product, product_name=product.name, unit=product.unit,
                             quantity=quantity, unit_price_snapshot=price, **values)
            validate_quantity(item)
            item.full_clean()
            items.append(item)
        if not items:
            raise ValidationError('Todos os pedidos precisam ter itens para faturamento.')
        if repricing:
            previous_items = list(order.items.all())
            if line_values(previous_items, include_price=False) != line_values(items, include_price=False):
                raise ValidationError('Na revisão dos preços, preserve os produtos, as quantidades e as unidades dos pedidos.')
            if any(item.unit_price_snapshot is None for item in previous_items):
                raise ValidationError('A revisão dos preços exige os valores anteriores gravados nos pedidos.')
            previous_order_totals[order.pk] = sum(subtotal(item, item.unit_price_snapshot) for item in previous_items)
        prepared[order.pk] = items
        order_totals[order.pk] = sum(subtotal(item, item.unit_price_snapshot) for item in items)
    if sum(order_totals.values()) != total:
        raise ValidationError('A soma dos itens precisa coincidir com o total aprovado.')
    if repricing and any(sum(previous_order_totals[pk] for pk in account_rows[row.pk][1]) != row.amount for row in selected):
        raise ValidationError('Concilie os valores anteriores dos pedidos e das contas antes de revisar os preços.')
    totals = {row.pk: sum(order_totals[pk] for pk in account_rows[row.pk][1]) for row in selected}
    result = {'total': total, 'previous_total': previous_total, 'order_count': len(orders),
              'accounts': [(row.reference, row.amount, totals[row.pk]) for row in selected]}
    if not apply:
        return result

    changed_orders = [order for order in orders if line_values(order.items.all()) != line_values(prepared[order.pk])]
    changed_accounts = [row for row in selected if row.amount != totals[row.pk]
                        or set(row.source_orders) != set(map(str, account_rows[row.pk][1]))]
    if not changed_orders and not changed_accounts and len(statements) == 1:
        existing = next(iter(statements.values()))
        if (existing.start, existing.end, existing.total) == (start, end, total) and existing.lines.filter(active=True).count() == len(orders):
            result['statement'] = existing
            return result
    for statement in statements.values():
        statement_action(user, statement, 'cancel', evidence)
    for order in changed_orders:
        before = [dict(id=str(item.pk), product_id=str(item.product_id), **snapshot(item, item.unit_price_snapshot))
                  if item.unit_price_snapshot is not None else {
                      'id': str(item.pk), 'product_id': str(item.product_id), 'name': item.product_name,
                      'ordered_quantity': str(item.quantity), 'ordered_unit': item.unit,
                      'unit': item.billed_unit, 'billing_factor': str(item.billing_factor), 'price': None,
                  } for item in order.items.all()]
        OrderItem.objects.filter(order=order).delete()
        revised = OrderItem.objects.bulk_create(prepared[order.pk])
        event(user, order, 'REVISAR_ITENS_FECHAMENTO', {'items': before}, {
            'items': [dict(id=str(item.pk), product_id=str(item.product_id), **snapshot(item, item.unit_price_snapshot)) for item in revised],
        }, evidence)
    for row in changed_accounts:
        before = {'amount': str(row.amount), 'orders': row.source_orders}
        row.amount = totals[row.pk]
        row.source_orders = sorted(map(str, account_rows[row.pk][1]))
        row.full_clean()
        row.save(update_fields=['amount', 'source_orders'])
        event(user, row, 'REVISAR_CONCILIACAO_FECHAMENTO', before,
              {'amount': str(row.amount), 'orders': row.source_orders}, evidence)
    result['statement'] = create_statement(user, company, client, start, end, next(iter(purchase_orders), ''), order_ids=order_ids)
    return result
