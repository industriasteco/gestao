import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Sum, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from .models import *
from .forms import (ClientForm, ProductForm, InlinePriceForm, PriceAmountForm, ClientRoutineForm, ReceivableForm, PaymentForm,
                    StockItemForm, StockMovementForm, WorkbookForm, RecurrenceForm,DeliveredSalesForm,ExternalInvoiceForm,
                    ReceivableOrdersForm, SalesRevisionForm)
from .services import companies, authorize, prices_on
from .management_services import balances, receive, move_stock, set_current_price
from .workflow import event
from .client_setup import save_client_edit,save_recurring_items
from .operations import production_orders
from .catalog import products_for_user,catalog_company_ids,visible_prices,product_catalog_label,price_scope_label


def admin_only(user):
    if not user.is_superuser:
        raise PermissionDenied


def range_dates(request):
    today=timezone.localdate()
    try:
        start=date.fromisoformat(request.GET.get('start',today.replace(day=1).isoformat()))
        end=date.fromisoformat(request.GET.get('end',today.isoformat()))
        if start>end:raise ValueError
    except ValueError:
        raise ValidationError('Confira o período: a data inicial deve ser anterior à final.')
    return start,end


@login_required
def dashboard(request):
    from .sales import balances_for_period_orders

    if not request.user.has_perm('core.view_receivable'):raise PermissionDenied
    scope=companies(request.user)
    try:start,end=range_dates(request)
    except ValidationError as exc:
        messages.error(request,'; '.join(exc.messages));return redirect('dashboard')
    if request.GET.get('company'):
        scope=scope.filter(pk=request.GET['company'])
    orders=production_orders(request.user).filter(company__in=scope,date__range=(start,end)).exclude(status='CANCELADO')
    # Indicadores comerciais excluem exemplos e pedidos ainda não emitidos.
    sold=orders.filter(synthetic=False,status__in=['EMITIDO','ENTREGUE','LIBERADO_FECHAMENTO','FECHADO'])
    items=OrderItem.objects.filter(order__in=sold)
    revenue=Decimal(0); by_company=defaultdict(Decimal); by_client=defaultdict(Decimal)
    by_order = defaultdict(Decimal)
    unpriced=items.filter(unit_price_snapshot__isnull=True).count()
    for item in items.select_related('order__company','order__client'):
        if item.unit_price_snapshot is None:continue
        from .billing import subtotal
        value=subtotal(item,item.unit_price_snapshot)
        revenue+=value;by_company[item.order.company.name]+=value;by_client[(item.order.client_id,item.order.client.name)]+=value
        by_order[str(item.order_id)] += value
    top_products=list(items.values('product__name','unit').annotate(quantity=Sum('quantity')).order_by('-quantity')[:8])
    for row in top_products:
        maximum=max((x['quantity'] for x in top_products if x['unit']==row['unit']),default=1)
        row['percent']=round(row['quantity']/maximum*100)
    scope_ids=set(scope.values_list('pk',flat=True))
    pending_invoices=Receivable.objects.filter(company__in=scope,voided=False,external_invoice_date__isnull=True).exclude(source_orders=[])
    accounts=[r for r in balances(request.user) if r.company_id in scope_ids]
    period_balances = balances_for_period_orders(accounts, by_order)
    period_open = sum((amount for amount, _ in period_balances.values()), Decimal(0))
    period_unallocated = sum((difference for _, difference in period_balances.values()), Decimal(0))
    reconciliation = [(client_id, name, sales, *period_balances[client_id])
                      for (client_id, name), sales in sorted(by_client.items(), key=lambda row: row[0][1].casefold())]
    overdue=sorted([r for r in accounts if r.balance>0 and r.days_late], key=lambda r:(-r.days_late,-r.balance))
    debtors={r.client_id for r in overdue}
    stock=StockItem.objects.filter(company__in=scope).annotate(balance=Sum('movements__quantity'))
    low_stock=[r for r in stock if (r.balance or Decimal(0))<=r.minimum]
    obligations=[]
    if request.user.has_perm('core.view_payable'):
        from .payables_services import payable_balances
        obligations=[row for row in payable_balances(request.user) if row.company_id in scope_ids and not row.synthetic and row.balance>0]
    obligations.sort(key=lambda row:(-row.days_late,row.due_on))
    payable_total=sum((row.balance for row in obligations),Decimal(0))
    payable_late=sum((row.balance for row in obligations if row.days_late),Decimal(0))
    context=dict(start=start,end=end,all_companies=companies(request.user),selected_company=request.GET.get('company',''),
        payable_total=payable_total,payable_late=payable_late,obligations=obligations[:8],
        revenue=revenue,by_company=sorted(by_company.items()),top_clients=sorted(by_client.items(),key=lambda x:-x[1])[:8],
        period_open=period_open, period_open_max=period_open + period_unallocated, reconciliation=reconciliation,
        awaiting_invoice_total=pending_invoices.aggregate(value=Sum('amount'))['value'] or Decimal(0),awaiting_invoice_count=pending_invoices.count(),
        top_products=top_products,overdue=overdue[:10],overdue_total=sum((r.balance for r in overdue),Decimal(0)),
        overdue_clients=len(debtors),open_total=sum((r.balance for r in accounts if r.balance>0),Decimal(0)),
        low_stock=low_stock,order_count=orders.count(),sold_count=sold.count(),unpriced=unpriced,
        clients=Client.objects.filter(company__in=scope,active=True).count(),
        rules=Recurrence.objects.filter(company__in=scope,active=True).count(),
        units=list(items.values('unit').annotate(quantity=Sum('quantity'))),
        test_orders=orders.filter(synthetic=True).count(),
        missing_costs=Product.objects.filter(company_id__in=catalog_company_ids(scope),active=True,production_cost__isnull=True).count(),
        costed_loss=sum((r.losses*r.cost_snapshot for r in ProductionRecord.objects.filter(company__in=scope,date__range=(start,end),cost_snapshot__isnull=False)),Decimal(0)),
        uncosted_production=ProductionRecord.objects.filter(company__in=scope,date__range=(start,end),cost_snapshot__isnull=True).count(),
        produced=ProductionRecord.objects.filter(company__in=scope,date__range=(start,end)).values('unit').annotate(quantity=Sum('quantity'),losses=Sum('losses')),
        pending_bags=DeliveryManifest.objects.filter(company__in=scope).filter(Q(cash_bag__isnull=True)|Q(cash_bag__status='DIVERGENTE')).count())
    return render(request,'core/dashboard.html',context)


def client_routine_pending(user,client):
    if not user.is_superuser:return Candidate.objects.none()
    rows=Candidate.objects.filter(category='ROTINA_A_CONFERIR',raw__client=' '.join(client.name.upper().split()))
    return rows.filter(batch__created_at__gte=client.company.routines_reset_at) if client.company.routines_reset_at else rows


@login_required
def client_detail(request,pk):
    client=get_object_or_404(Client,pk=pk,company__in=companies(request.user))
    edit=ClientForm(instance=client,user=request.user)
    price=InlinePriceForm(company=client.company)
    routine=ClientRoutineForm(company=client.company,initial={'weekdays':client.recurring_weekdays})
    if request.method=='POST':
        admin_only(request.user)
        if request.POST.get('action')=='edit':
            source_id = client.company_id
            data = request.POST
            if 'company' not in data:
                data = data.copy()
                data['company'] = str(source_id)
            edit = ClientForm(data, instance=client, user=request.user)
            if edit.is_valid():
                try:
                    moved, moved_orders = save_client_edit(request.user, edit, source_id)
                except ValidationError as exc:
                    edit.add_error('company', exc)
                else:
                    message = 'Empresa e dados do cliente atualizados.' if moved else 'Dados e dias recorrentes do cliente atualizados.'
                    if moved_orders:
                        message += ' Os pedidos em aberto acompanharam a correção.'
                    messages.success(request, message)
                    return redirect('client_detail', pk=pk)
            client.refresh_from_db()
        elif request.POST.get('action')=='routine':
            routine=ClientRoutineForm(request.POST,company=client.company)
            if routine.is_valid():
                try:
                    data=routine.cleaned_data
                    with transaction.atomic():
                        save_recurring_items(request.user,client,[{'product':data['product'],'quantity':data['quantity']}],data['slot'],data['time'],data['shift'],data['notes'],weekdays=data['weekdays'])
                        if data['amount'] is not None:set_current_price(request.user,client.company,data['product'],data['amount'],client)
                    messages.success(request,'Produto e quantidade salvos somente nos dias selecionados. Pedidos já preparados permanecem como estavam.');return redirect('client_detail',pk=pk)
                except ValidationError as exc:routine.add_error(None,exc)
        else:
            price=InlinePriceForm(request.POST,company=client.company)
            if price.is_valid():
                try:
                    set_current_price(request.user,client.company,price.cleaned_data['product'],price.cleaned_data['amount'],client,billing_unit=price.cleaned_data.get('billing_unit'),billing_factor=price.cleaned_data.get('billing_factor'),effective_on=price.cleaned_data.get('effective_on'))
                    messages.success(request,'Preço negociado salvo com histórico.');return redirect('client_detail',pk=pk)
                except ValidationError as exc:price.add_error(None,exc)
    accounts=[r for r in balances(request.user) if r.client_id==client.pk] if request.user.has_perm('core.view_receivable') else []
    overdue=[r for r in accounts if r.days_late]
    status='Inadimplente' if overdue else ('Adimplente' if accounts else 'Sem histórico financeiro')
    reports=[]
    if request.user.has_perm('core.view_clientstatement'):
        from .client_reports import report_prefix
        reports=list(Document.objects.filter(company=client.company,kind='RELATORIO_PEDIDOS_CLIENTE',key__startswith=report_prefix(client)).order_by('-created_at')[:20])
        for doc in reports:
            parts=doc.key.split(':');doc.report_start=parts[2];doc.report_end=parts[3]
    return render(request,'core/client_detail.html',dict(client=client,edit=edit,price_form=price,routine_form=routine,
        status=status,accounts=accounts,pending=client_routine_pending(request.user,client),prices=prices_on(timezone.localdate()).filter(client=client).select_related('product').order_by('product__name'),
        price_history=Price.objects.filter(client=client).select_related('product').order_by('-valid_from','product__name'),today=timezone.localdate(),
        rules=Recurrence.objects.filter(client=client,archived=False).select_related('product').order_by('product__name','time'),
        orders=Order.objects.filter(client=client).order_by('-date')[:20],client_reports=reports,
        sales_form=DeliveredSalesForm(initial={'start':timezone.localdate().replace(day=1),'end':timezone.localdate()}),
        events=Audit.objects.filter(Q(entity=str(client.pk))|Q(entity__in=[str(pk) for pk in Price.objects.filter(client=client).values_list('id',flat=True)])).order_by('-at')[:30]))


@login_required
def product_detail(request,pk):
    product=get_object_or_404(products_for_user(request.user),pk=pk)
    current=prices_on(timezone.localdate()).filter(company=product.company,product=product,client__isnull=True)
    sale=current.first().amount if current.count()==1 else None
    form=ProductForm(request.POST or None,instance=product,user=request.user,initial={'amount':sale})
    form.fields['company'].disabled=True
    if request.method=='POST':
        admin_only(request.user)
        if form.is_valid():
            try:
                with transaction.atomic():
                    product=form.save()
                    if form.cleaned_data.get('amount') is not None:
                        set_current_price(request.user,product.company,product,form.cleaned_data['amount'])
                    event(request.user,product,'EDITAR_PRODUTO')
                messages.success(request,'Produto e preço salvos.');return redirect('product_detail',pk=pk)
            except ValidationError as exc:form.add_error(None,exc)
    profit=sale-product.production_cost if sale is not None and product.production_cost is not None else None
    margin=(profit/sale*100) if profit is not None and sale else None
    return render(request,'core/product_detail.html',dict(product=product,catalog_label=product_catalog_label(product),form=form,sale=sale,profit=profit,margin=margin,
        prices=visible_prices(request.user).filter(product=product).select_related('client','company').order_by('-valid_from'),today=timezone.localdate()))


@login_required
def price_edit(request,pk):
    admin_only(request.user)
    price=get_object_or_404(Price.objects.select_related('company','product','client'),pk=pk,company__in=companies(request.user))
    current=prices_on(timezone.localdate()).filter(company=price.company,product=price.product,client=price.client)
    amount=current.get().amount if current.count()==1 else None
    condition=current.get() if current.count()==1 else None
    form=PriceAmountForm(request.POST or None,initial={'amount':amount,'billing_unit':condition.billing_unit or 'PRODUCT' if condition else '',
        'billing_factor':condition.billing_factor if condition else None,'effective_on':condition.valid_from if condition and condition.amount==0 else None})
    if request.method=='POST' and form.is_valid():
        try:
            set_current_price(request.user,price.company,price.product,form.cleaned_data['amount'],price.client,billing_unit=form.cleaned_data.get('billing_unit'),billing_factor=form.cleaned_data.get('billing_factor'),effective_on=form.cleaned_data.get('effective_on'))
            messages.success(request,'Preço atualizado. O novo valor fica ativo até você alterá-lo novamente.')
            return redirect('records',kind='precos')
        except ValidationError as exc:form.add_error(None,exc)
    return render(request,'core/price_edit.html',{'price':price,'scope_label':price_scope_label(price),'amount':amount,'form':form})


@login_required
def finance(request):
    if not request.user.has_perm('core.view_receivable'):raise PermissionDenied
    form=ReceivableForm(request.POST or None,user=request.user,initial={'issued_on':timezone.localdate()})
    if request.method=='POST':
        if not request.user.has_perm('core.add_receivable'):raise PermissionDenied
        if form.is_valid():
            with transaction.atomic():
                obj=form.save();event(request.user,obj,'CADASTRAR_RECEBIVEL',after={'amount':str(obj.amount),'due_on':str(obj.due_on)})
            messages.success(request,'Conta registrada. Nenhuma mensagem de cobrança enviada.');return redirect('finance')
    rows=sorted(balances(request.user),key=lambda r:(-r.days_late,r.due_on or date.max))
    return render(request,'core/finance.html',dict(form=form,rows=rows))


@login_required
def payment(request,pk):
    if not request.user.has_perm('core.view_receivable'):raise PermissionDenied
    row=get_object_or_404(Receivable,pk=pk,company__in=companies(request.user))
    form=PaymentForm(request.POST or None,initial={'date':timezone.localdate(),'reference':uuid.uuid4()})
    invoice_form=ExternalInvoiceForm(request.POST if request.method=='POST' and request.POST.get('action')=='external_invoice' else None)
    if request.method=='POST':
        if not request.user.has_perm('core.change_receivable'):raise PermissionDenied
        if request.POST.get('action')=='external_invoice':
            if invoice_form.is_valid():
                from .sales import record_external_invoice
                try:
                    record_external_invoice(request.user,row,invoice_form.cleaned_data['number'],invoice_form.cleaned_data['issued_on'])
                    messages.success(request,'Nota externa registrada e vencimento calculado pelo prazo combinado.');return redirect('payment',pk=pk)
                except ValidationError as exc:invoice_form.add_error(None,exc)
            form=PaymentForm(initial={'date':timezone.localdate(),'reference':uuid.uuid4()})
        elif form.is_valid():
            try:
                receive(request.user,row,form.cleaned_data['amount'],form.cleaned_data['date'],str(form.cleaned_data['reference']))
                messages.success(request,'Recebimento registrado. Saldo e situação do cliente atualizados.');return redirect('finance')
            except ValidationError as exc:form.add_error(None,exc)
    row.balance=row.amount-(row.payments.aggregate(total=Sum('amount'))['total'] or Decimal(0))
    return render(request,'core/payment.html',dict(row=row,form=form,invoice_form=invoice_form,payments=row.payments.order_by('-date')))


@login_required
@require_http_methods(['GET', 'POST'])
def receivable_reconciliation(request, pk):
    from .sales import link_receivable_orders, order_sale_amount, receivable_orders, remove_receivable_orders

    if not request.user.has_perms(('core.view_receivable', 'core.change_receivable')):
        raise PermissionDenied
    account = get_object_or_404(Receivable, pk=pk, company__in=companies(request.user), voided=False)
    can_link = request.user.has_perm('core.confirm_delivery')
    can_remove = request.user.has_perms(('core.check_production', 'core.cancel_issued'))
    if not (can_link or can_remove):
        raise PermissionDenied
    can_remove = can_remove and not (account.external_invoice_number or account.external_invoice_date or account.payments.exists())
    try:
        start, end = range_dates(request)
    except ValidationError as exc:
        messages.error(request, exc.message)
        return redirect('receivable_reconciliation', pk=pk)

    linked_ids = account.source_orders
    elsewhere = Receivable.objects.filter(company=account.company, voided=False).exclude(pk=pk)
    used_ids = {order_id for ids in elsewhere.values_list('source_orders', flat=True) for order_id in ids}
    orders = receivable_orders(account).order_by('date', 'pk').prefetch_related('items__product__company')
    linked = list(orders.filter(pk__in=linked_ids))
    candidates = list(orders.filter(date__range=(start, end)).exclude(pk__in=used_ids | set(linked_ids))) if can_link else []
    for order in linked + candidates:
        try:
            order.sale_amount = order_sale_amount(order)
        except ValidationError:
            order.sale_amount = None
    linked_total = sum((order.sale_amount or Decimal(0) for order in linked), Decimal(0))
    shown_candidates = [order for order in candidates if order.sale_amount is not None]
    action = request.POST.get('action')
    link_form = ReceivableOrdersForm(request.POST if action == 'link' else None, orders=shown_candidates + linked)
    remove_form = ReceivableOrdersForm(request.POST if action == 'remove' else None, orders=linked)
    if request.method == 'POST':
        if action == 'link' and can_link and link_form.is_valid():
            values = link_form.cleaned_data
            try:
                link_receivable_orders(request.user, account, values['orders'], values['evidence'])
            except ValidationError as exc:
                link_form.add_error(None, exc)
            else:
                messages.success(request, 'Pedidos vinculados e vendas registradas na conta existente.')
                return redirect(request.get_full_path())
        elif action == 'remove' and can_remove and remove_form.is_valid():
            values = remove_form.cleaned_data
            try:
                account, replacements = remove_receivable_orders(request.user, account, values['orders'], values['evidence'])
            except ValidationError as exc:
                remove_form.add_error(None, exc)
            else:
                messages.success(request, 'Pedidos retirados e conta corrigida. O histórico foi preservado.')
                if len(replacements) == 1:
                    return redirect('statement_detail', pk=replacements[0])
                if account.voided:
                    return redirect('finance')
                return redirect('payment', pk=pk)
        elif action not in ('link', 'remove') or (action == 'link' and not can_link) or (action == 'remove' and not can_remove):
            raise PermissionDenied
    return render(request, 'core/receivable_reconciliation.html', {
        'account': account, 'start': start, 'end': end, 'linked': linked, 'candidates': candidates,
        'linked_total': linked_total, 'unlinked_amount': account.amount - linked_total,
        'can_link': can_link, 'can_remove': can_remove, 'link_form': link_form, 'remove_form': remove_form,
    })


@login_required
def client_sales(request,pk):
    if request.method!='POST':return HttpResponse(status=405)
    client=get_object_or_404(Client.objects.select_related('company'),pk=pk,company__in=companies(request.user))
    form=DeliveredSalesForm(request.POST)
    if form.is_valid():
        from .sales import recognize_delivered_sales
        try:
            values=form.cleaned_data
            account=recognize_delivered_sales(request.user,client,values['start'],values['end'],values['terms_days'],values['evidence'])
            messages.success(request,'Entregas registradas nas vendas e no histórico. Conta a receber criada, aguardando nota externa para calcular o vencimento.')
            return redirect('payment',pk=account.pk)
        except ValidationError as exc:messages.error(request,'; '.join(exc.messages))
    else:messages.error(request,'Confira o período, prazo e confirmação das entregas.')
    return redirect('client_detail',pk=pk)


@login_required
@require_http_methods(['GET', 'POST'])
def client_sales_revision(request, pk):
    from .sales_revision import revise_sales

    admin_only(request.user)
    client = get_object_or_404(Client.objects.select_related('company'), pk=pk, company__in=companies(request.user))
    form = SalesRevisionForm(request.POST if request.method == 'POST' else None)
    result = None
    if form.is_bound and form.is_valid():
        apply = request.POST.get('action') == 'apply'
        if apply and request.POST.get('confirm') != 'on':
            form.add_error(None, 'Confirme a revisão após conferir as contas e o valor do fechamento.')
        else:
            try:
                result = revise_sales(request.user, client, form.cleaned_data['revision'], form.cleaned_data['evidence'], apply=apply)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                if apply:
                    messages.success(request, 'Fechamento revisado e conciliado com as contas existentes.')
                    return redirect('statement_detail', pk=result['statement'].pk)
    return render(request, 'core/sales_revision.html', {'client': client, 'form': form, 'result': result})


@login_required
def stock(request):
    item_form=StockItemForm(user=request.user)
    move_form=StockMovementForm(user=request.user,initial={'date':timezone.localdate(),'key':uuid.uuid4()})
    if request.method=='POST':
        admin_only(request.user)
        if request.POST.get('action')=='item':
            item_form=StockItemForm(request.POST,user=request.user)
            if item_form.is_valid():
                obj=item_form.save();event(request.user,obj,'CADASTRAR_ESTOQUE');return redirect('stock')
        else:
            move_form=StockMovementForm(request.POST,user=request.user)
            if move_form.is_valid():
                try:
                    data=move_form.cleaned_data;move_stock(request.user,data['item'],data['quantity'],data['date'],data['reason'],data['key'])
                    messages.success(request,'Movimento registrado.');return redirect('stock')
                except ValidationError as exc:move_form.add_error(None,exc)
    rows=list(StockItem.objects.filter(company__in=companies(request.user)).select_related('company').annotate(balance=Sum('movements__quantity')))
    for row in rows:row.balance=row.balance or Decimal(0);row.low=row.balance<=row.minimum
    return render(request,'core/stock.html',dict(rows=rows,item_form=item_form,move_form=move_form,
        movements=StockMovement.objects.filter(item__company__in=companies(request.user)).select_related('item','actor').order_by('-date','-id')[:50]))


@login_required
def routines_import(request):
    admin_only(request.user)
    form=WorkbookForm(request.POST or None,request.FILES or None,user=request.user,initial={'start':timezone.localdate()})
    if request.method=='POST' and form.is_valid():
        from .excel_import import import_workbook
        try:
            values=form.cleaned_data
            batch,created,analysis=import_workbook(request.user,values['company'],values['file'].read(),values['file'].name,values['start'])
            messages.success(request,'Cadastros e rotinas preparados. Nenhum pedido antigo importado.' if created else 'Planilha já processada. Nenhum cadastro duplicado.')
            return redirect('routines')
        except ValidationError as exc:form.add_error(None,exc)
    return render(request,'core/routines_import.html',{'form':form})


@login_required
def routines(request):
    rows=Recurrence.objects.filter(company__in=companies(request.user),archived=False).select_related('client','product','company').order_by('client__name','product__name')
    query=request.GET.get('q','').strip()
    if query:rows=rows.filter(Q(client__name__icontains=query)|Q(product__name__icontains=query))
    pending=Candidate.objects.filter(category__in=['ROTINA_A_CONFERIR','ITEM_A_CONFERIR']) if request.user.is_superuser else Candidate.objects.none()
    reset_dates=list(companies(request.user).exclude(routines_reset_at=None).values_list('routines_reset_at',flat=True))
    if reset_dates:pending=pending.filter(batch__created_at__gte=min(reset_dates))
    return render(request,'core/routines.html',{'rows':rows,'pending':pending,'q':query})


@login_required
def routine_detail(request,pk):
    row=get_object_or_404(Recurrence,pk=pk,company__in=companies(request.user),archived=False)
    form=RecurrenceForm(request.POST or None,instance=row,user=request.user)
    for name in ('company','client','product'):form.fields[name].disabled=True
    if request.method=='POST':
        admin_only(request.user)
        if request.POST.get('action')=='toggle':
            with transaction.atomic():
                row=Recurrence.objects.select_for_update().get(pk=pk)
                row.active=not row.active;row.save(update_fields=['active']);event(request.user,row,'ALTERAR_ROTINA',after={'active':row.active})
            return redirect('routines')
        if form.is_valid():
            with transaction.atomic():
                Company.objects.select_for_update().get(pk=row.company_id)
                obj=form.save(commit=False)
                # Mudanças valem para novas datas: pedidos já preparados são preservados.
                obj.save();event(request.user,obj,'EDITAR_ROTINA',after={k:str(v) for k,v in form.cleaned_data.items()})
            messages.success(request,'Rotina atualizada para os próximos preparos. Pedidos existentes foram preservados.');return redirect('routines')
    return render(request,'core/routine_detail.html',{'form':form,'row':row})


@login_required
def home(request):
    if 'date' in request.GET:
        from .views import daily
        return daily(request)
    if not request.user.has_perm('core.view_receivable'):
        if request.user.has_perm('core.view_commercialproposal'):
            from .proposal_views import proposals
            return proposals(request)
        from .logistics_views import manifests,production_actual
        if request.user.has_perm('core.add_productionrecord'):return production_actual(request)
        if request.user.has_perm('core.view_deliverymanifest'):return manifests(request)
        from .views import daily
        return daily(request)
    return dashboard(request)

@login_required
def company_detail(request,pk):
    company=get_object_or_404(Company,pk=pk,pk__in=companies(request.user).values('pk'))
    from .forms import CompanyForm
    form=CompanyForm(request.POST or None,instance=company,user=request.user)
    form.fields['code'].disabled=True
    if request.method=='POST':
        admin_only(request.user)
        if form.is_valid():
            with transaction.atomic():
                obj=form.save();event(request.user,obj,'EDITAR_EMPRESA',after={name:str(value) for name,value in form.cleaned_data.items() if name in form.changed_data})
            messages.success(request,'Dados da empresa atualizados. Documentos já emitidos foram preservados.');return redirect('company_detail',pk=pk)
    return render(request,'core/company_detail.html',{'company':company,'form':form})
