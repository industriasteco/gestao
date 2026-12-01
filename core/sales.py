"""Vendas entregues, recebíveis e registro da nota emitida no sistema externo."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .models import Company, Order, Receivable, StatementLine
from .services import authorize
from .billing import configure_item,item_price,subtotal
from .workflow import event


def balances_for_period_orders(accounts, order_values):
    """Returns the known balance and any unallocated part of cross-period payments."""
    by_client = defaultdict(lambda: [Decimal(0), Decimal(0)])
    used = set()
    for account in sorted(accounts, key=lambda row: (row.issued_on, row.pk)):
        ids = set(account.source_orders).intersection(order_values).difference(used)
        used.update(ids)
        amount = min(account.amount, sum((order_values[pk] for pk in ids), Decimal(0)))
        paid = account.amount - account.balance
        minimum = max(Decimal(0), amount - paid)
        maximum = min(amount, account.balance)
        by_client[account.client_id][0] += minimum
        by_client[account.client_id][1] += maximum - minimum
    return by_client


def order_sale_amount(order, *, freeze=False):
    amount = Decimal(0)
    for item in order.items.all():
        if item.quantity <= 0:
            continue
        price = item.unit_price_snapshot
        if price is None:
            if not item.billing_unit:
                configure_item(item)
            price = item_price(item)
            if freeze:
                item.unit_price_snapshot = price
                item.full_clean()
                item.save(update_fields=['unit_price_snapshot', 'billing_unit', 'billing_factor'])
        amount += subtotal(item, price)
    if amount <= 0:
        raise ValidationError('Pedido sem valor positivo confirmado.')
    return amount


@transaction.atomic
def recognize_delivered_sales(user,client,start,end,terms_days,evidence):
    authorize(user,client.company,'core.add_receivable')
    authorize(user,client.company,'core.confirm_delivery')
    Company.objects.select_for_update().get(pk=client.company_id)
    if not client.company.operational_enabled or not client.company.active or not client.active:raise ValidationError('Empresa ou cliente não está ativo para operação.')
    if start>end or end>timezone.localdate():raise ValidationError('Selecione um período realizado válido.')
    if terms_days is None or not 0<=terms_days<=3650:raise ValidationError('Informe o prazo após a emissão da nota, de 0 a 3650 dias.')
    if len(evidence.strip())<5:raise ValidationError('Registre a confirmação das entregas.')
    orders=list(Order.objects.select_for_update().filter(company=client.company,client=client,date__range=(start,end),synthetic=False).exclude(status='CANCELADO').order_by('date','pk').prefetch_related('items__product__company'))
    if not orders:raise ValidationError('Nenhum pedido real neste período.')
    ids=sorted(str(order.pk) for order in orders)
    overlaps=Q(pk__in=[])
    for pk in ids:overlaps|=Q(source_orders__contains=[pk])
    linked=list(Receivable.objects.select_for_update().filter(company=client.company,voided=False).filter(overlaps))
    if linked:
        if len(linked)==1 and sorted(linked[0].source_orders)==ids:return linked[0]
        raise ValidationError('Há pedidos já vinculados a outra conta a receber. Confira as referências para evitar cobrança duplicada.')
    total=Decimal(0)
    for order in orders:
        amount=order_sale_amount(order, freeze=True)
        before={'status':order.status,'delivered_at':str(order.delivered_at)}
        if order.status in ('PRE_LANCADO','CONFERIDO','EMITIDO'):order.status='ENTREGUE'
        if not order.delivered_at:order.delivered_at=timezone.now()
        order.delivery_evidence=evidence.strip();order.save(update_fields=['status','delivered_at','delivery_evidence'])
        event(user,order,'RECONHECER_VENDA_ENTREGUE',before,{'status':order.status,'amount':str(amount),'external_invoice_issued':False},evidence)
        total+=amount
    row=Receivable(company=client.company,client=client,reference=f'Pedidos {client.name[:60]} {start:%d/%m/%Y} a {end:%d/%m/%Y}',
        issued_on=timezone.localdate(),due_on=None,terms_days=terms_days,amount=total,source_orders=ids,
        notes=f'Entregas confirmadas de {start:%d/%m/%Y} a {end:%d/%m/%Y}. Prazo: {terms_days} dias após a emissão da nota no sistema externo. Vencimento aguardando emissão. '+evidence.strip())
    row.full_clean();row.save()
    event(user,client,'REGISTRAR_VENDAS_E_RECEBIVEL',after={'receivable':str(row.pk),'orders':ids,'amount':str(total),'terms_days':terms_days,'due_on':None},reason=evidence)
    return row


def receivable_orders(account):
    return Order.objects.filter(
        company_id=account.company_id, client_id=account.client_id,
        date__lte=timezone.localdate(), synthetic=False,
    ).exclude(status='CANCELADO')


@transaction.atomic
def link_receivable_orders(user, account, order_ids, evidence):
    authorize(user, account.company, 'core.change_receivable')
    authorize(user, account.company, 'core.confirm_delivery')
    company = Company.objects.select_for_update().get(pk=account.company_id)
    account = Receivable.objects.select_for_update().select_related('client').get(pk=account.pk, company=company)
    if account.voided or not company.active or not company.operational_enabled or not account.client.active:
        raise ValidationError('A conta, empresa e cliente precisam estar ativos para conciliar.')
    evidence = evidence.strip()
    selected = set(map(str, order_ids))
    if not selected or len(evidence) < 5:
        raise ValidationError('Selecione os pedidos e informe a evidência das entregas.')

    previous = set(account.source_orders)
    added = selected - previous
    if not added:
        return account

    all_ids = previous | added
    orders = list(receivable_orders(account).select_for_update().filter(pk__in=all_ids)
                  .order_by('date', 'pk').prefetch_related('items__product__company'))
    if {str(order.pk) for order in orders} != all_ids:
        raise ValidationError('Há pedidos inválidos para esta conta. Confira o cliente, a empresa e as datas.')
    overlap = Q(pk__in=[])
    for pk in added:
        overlap |= Q(source_orders__contains=[pk])
    if Receivable.objects.filter(company=company, voided=False).exclude(pk=account.pk).filter(overlap).exists():
        raise ValidationError('Um dos pedidos selecionados já pertence a outra conta a receber.')

    amounts = {str(order.pk): order_sale_amount(order, freeze=str(order.pk) in added) for order in orders}
    total = sum(amounts.values(), Decimal(0))
    if total > account.amount:
        raise ValidationError('O total dos pedidos excede o valor original da conta. Revise a seleção e os preços.')

    for order in orders:
        pk = str(order.pk)
        if pk not in added:
            continue
        before = {'status': order.status, 'delivered_at': str(order.delivered_at)}
        if order.status in ('PRE_LANCADO', 'CONFERIDO', 'EMITIDO'):
            order.status = 'ENTREGUE'
        order.delivered_at = order.delivered_at or timezone.now()
        order.delivery_evidence = order.delivery_evidence or evidence
        order.save(update_fields=['status', 'delivered_at', 'delivery_evidence'])
        event(user, order, 'VINCULAR_VENDA_ENTREGUE', before, {
            'status': order.status, 'receivable': str(account.pk), 'amount': str(amounts[pk]),
        }, evidence)

    account.source_orders = [str(order.pk) for order in orders]
    account.save(update_fields=['source_orders'])
    event(user, account, 'CONCILIAR_PEDIDOS_RECEBIVEL', {'orders': sorted(previous)}, {
        'orders': account.source_orders, 'total_linked': str(total), 'unlinked_amount': str(account.amount - total),
    }, evidence)
    return account


@transaction.atomic
def remove_receivable_orders(user, account, order_ids, reason):
    from .statements import create_statement, statement_action
    from .workflow import cancel

    for permission in ('change_receivable', 'check_production', 'cancel_issued'):
        authorize(user, account.company, f'core.{permission}')
    company = Company.objects.select_for_update().get(pk=account.company_id)
    account = Receivable.objects.select_for_update().select_related('client').get(pk=account.pk, company=company)
    reason = reason.strip()
    selected = set(map(str, order_ids))
    if not selected or len(reason) < 5:
        raise ValidationError('Selecione os pedidos e informe o motivo da correção.')
    if account.voided or account.external_invoice_number or account.external_invoice_date or account.payments.exists():
        raise ValidationError('A conta exige revisão fiscal ou dos recebimentos antes desta correção.')
    if not selected.issubset(account.source_orders):
        raise ValidationError('A seleção inclui pedidos que não pertencem a esta conta.')

    orders = list(receivable_orders(account).select_for_update().filter(pk__in=selected)
                  .order_by('date', 'pk').prefetch_related('items__product__company'))
    if {str(order.pk) for order in orders} != selected:
        raise ValidationError('Confira os pedidos vinculados antes de corrigir a conta.')
    if any(item.quantity > 0 and item.unit_price_snapshot is None for order in orders for item in order.items.all()):
        raise ValidationError('A correção exige os valores históricos gravados nos pedidos.')
    removed_value = sum((order_sale_amount(order) for order in orders), Decimal(0))
    new_amount = account.amount - removed_value
    remaining = [pk for pk in account.source_orders if pk not in selected]
    if new_amount < 0 or (new_amount == 0 and remaining):
        raise ValidationError('Os valores dos pedidos e da conta precisam ser conciliados antes da correção.')

    statements = {line.statement_id: line.statement for line in StatementLine.objects.filter(order__in=orders, active=True)
                  .select_related('statement').order_by('statement_id')}
    statement_orders = {}
    for statement in statements.values():
        statement_orders[statement.pk] = set(StatementLine.objects.filter(statement=statement, active=True)
                                             .exclude(order_id__in=selected).values_list('order_id', flat=True))
        statement_action(user, statement, 'cancel', reason)

    before = {'orders': account.source_orders, 'amount': str(account.amount)}
    account.source_orders = remaining
    if new_amount:
        account.amount = new_amount
    else:
        account.voided = True
    account.save(update_fields=['source_orders', 'amount', 'voided'])
    for order in orders:
        cancel(user, order.pk, reason)

    replacements = []
    for statement in statements.values():
        if statement_orders[statement.pk]:
            replacement = create_statement(user, company, account.client, statement.start, statement.end,
                                           statement.purchase_order, order_ids=statement_orders[statement.pk])
            replacements.append(str(replacement.pk))

    event(user, account, 'RETIRAR_PEDIDOS_RECEBIVEL', before, {
        'orders': remaining, 'amount': str(new_amount), 'voided': account.voided,
        'removed_amount': str(removed_value), 'replacement_statements': replacements,
    }, reason)
    return account, replacements


@transaction.atomic
def record_external_invoice(user,receivable,number,issued_on):
    authorize(user,receivable.company,'core.change_receivable')
    row=Receivable.objects.select_for_update().get(pk=receivable.pk)
    number=number.strip()
    if row.voided or not number or len(number)>50 or issued_on>timezone.localdate():raise ValidationError('Confira o número e a data da nota já emitida no sistema externo.')
    if row.external_invoice_number:
        if row.external_invoice_number==number and row.external_invoice_date==issued_on:return row
        raise ValidationError('A nota desta conta já foi registrada. Preserve o histórico e solicite a correção.')
    row.external_invoice_number=number;row.external_invoice_date=issued_on
    if row.terms_days is not None:row.due_on=issued_on+timedelta(days=row.terms_days)
    row.full_clean();row.save(update_fields=['external_invoice_number','external_invoice_date','due_on'])
    event(user,row,'REGISTRAR_NOTA_EXTERNA',after={'number':number,'issued_on':str(issued_on),'due_on':str(row.due_on)},reason='Número e data informados pelo operador; emissão realizada no sistema fiscal externo.')
    return row
