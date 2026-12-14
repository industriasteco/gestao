from decimal import Decimal
from django.utils import timezone
from django import forms
from django.core.exceptions import ValidationError
from .models import *
from .services import companies
from .catalog import products_for_user,available_products,product_available

WEEKDAYS=[(1,'Segunda'),(2,'Terça'),(3,'Quarta'),(4,'Quinta'),(5,'Sexta'),(6,'Sábado'),(7,'Domingo')]

def billing_unit_field():
    return forms.ChoiceField(label='Unidade do faturamento / preço', required=False,
        choices=[('', 'Usar condição já cadastrada'), ('PRODUCT', 'Unidade do produto'), ('KG', 'Quilograma (KG)')],
        help_text='Em kg, informe o preço por kg e o fator em kg por unidade, ou use o peso cadastrado no produto.')

def billing_factor_field():
    return forms.DecimalField(label='Fator de conversão (kg por unidade)',required=False,min_value=Decimal('.000001'),max_digits=15,decimal_places=6,
        help_text='Ex.: 35 g = 0,035 kg; 65 g = 0,065 kg. Em branco, usa o peso do produto. Para aplicar o fator, selecione faturamento em KG.')

def price_effective_field():
    return forms.DateField(label='Aplicar o preço a partir de (opcional)',required=False,widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}),
        help_text='Para pedidos antigos ainda sem preço, informe a primeira data do período. Pedidos com valor já confirmado preservam o histórico.')

class ScopedForm(forms.ModelForm):
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.user=user
        for name,field in self.fields.items():
            if name=='company':field.queryset=companies(user)
            elif name=='product':field.queryset=products_for_user(user)
            elif name in ('client','supplier'):field.queryset=field.queryset.filter(company__in=companies(user))
        for field in self.fields.values():
            if isinstance(field,forms.DateField):field.widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'})
    def clean(self):
        data=super().clean();co=data.get('company')
        for field in ('client','product','supplier'):
            linked=data.get(field)
            if linked and co:
                valid=product_available(linked,co) if field=='product' else linked.company_id==co.pk
                if not valid:raise ValidationError('Selecione cadastros disponíveis para a empresa.')
        return data

class CompanyForm(ScopedForm):
    class Meta:
        model=Company;fields=['code','name','legal_name','cnpj','address','phone','email','fiscal_system']
        labels={'code':'Código','name':'Nome da empresa','legal_name':'Razão social','cnpj':'CNPJ (somente confirmado)','address':'Endereço da emissora','phone':'Telefone da emissora','email':'E-mail da emissora','fiscal_system':'Sistema fiscal atual (Imagem, Multicomp ou outro)'}

class ClientForm(ScopedForm):
    recurring_weekdays=forms.TypedMultipleChoiceField(label='Dias recorrentes de pedido',choices=WEEKDAYS,coerce=int,required=False,widget=forms.CheckboxSelectMultiple(attrs={'class':'weekday-options'}),help_text='Dias gerais para repetir o primeiro pedido. Na ficha do cliente, você pode escolher dias próprios para cada produto. Alterar estes dias mantém as rotinas com dias próprios e os pedidos já preparados.')
    class Meta:
        model=Client;fields=['company','name','recurring_weekdays','legal_name','tax_id','email','phone','address','notes','requires_purchase_order']
        widgets={'address':forms.Textarea(attrs={'rows':3}),'notes':forms.Textarea(attrs={'rows':3})}
        labels={'company':'Empresa','name':'Nome do cliente','legal_name':'Razão social','tax_id':'CPF / CNPJ confirmado (somente números)','email':'E-mail para fechamento','phone':'Telefone / WhatsApp','requires_purchase_order':'Exigir ordem de compra antes de emitir para este cliente','address':'Endereço','notes':'Observações'}

class ProductForm(ScopedForm):
    amount=forms.DecimalField(label='Valor de venda padrão (R$)', required=False, min_value=0, max_digits=15, decimal_places=4)
    production_cost=forms.DecimalField(label='Custo de produção por unidade (R$)',required=False,min_value=0,max_digits=15,decimal_places=4)
    class Meta:
        model=Product;fields=['company','name','unit','unit_weight_g','production_cost']
        help_texts={'company':'Os produtos da TECO e da NONA ficam disponíveis nas duas empresas automaticamente.', 'unit_weight_g':'Ex.: 35 g por pão. A quantidade de produção permanece em UN; o faturamento pode ser em kg por cliente.'}
        labels={'company':'Empresa do cadastro','name':'Nome do produto','unit':'Unidade de produção (UN, KG...)','unit_weight_g':'Peso por unidade (g)','production_cost':'Custo de produção por unidade (R$)'}

class PriceForm(ScopedForm):
    billing_unit=billing_unit_field()
    billing_factor=billing_factor_field()
    effective_on=price_effective_field()
    amount=forms.DecimalField(label='Preço de venda atual (R$)',min_value=0,max_digits=15,decimal_places=4)
    class Meta:
        model=Price;fields=['company','client','product','amount']
        labels={'company':'Empresa','client':'Cliente (vazio = preço padrão)','product':'Produto','amount':'Preço de venda atual (R$)'}

class PriceAmountForm(forms.Form):
    billing_unit=billing_unit_field()
    billing_factor=billing_factor_field()
    effective_on=price_effective_field()
    amount=forms.DecimalField(label='Preço de venda atual (R$)',min_value=0,max_digits=15,decimal_places=4)

class RecurrenceForm(ScopedForm):
    weekdays=forms.TypedMultipleChoiceField(label='Dias de entrega deste produto',choices=WEEKDAYS,coerce=int,widget=forms.CheckboxSelectMultiple(attrs={'class':'weekday-options'}),help_text='Ao alterar os dias aqui, este produto passa a ter dias próprios, independentes dos dias gerais do cliente.')
    def save(self,commit=True):
        rule=super().save(commit=False)
        if self.instance._state.adding or 'weekdays' in self.changed_data:rule.follow_client_days=False
        if commit:rule.save()
        return rule
    class Meta:
        model=Recurrence;fields=['company','client','product','quantity','slot','time','shift','weekdays','auto_prepare','valid_from','valid_until','notes']
        labels={'company':'Empresa','client':'Cliente','product':'Produto','quantity':'Quantidade padrão','slot':'Identificação da entrega','time':'Horário','shift':'Turno','auto_prepare':'Preparar automaticamente ao abrir a produção da data','valid_from':'Início','valid_until':'Fim','notes':'Instruções de preparo e entrega'}

class ProductionInfoForm(forms.ModelForm):
    reason=forms.CharField(label='Motivo do ajuste',min_length=3)
    class Meta:
        model=Order;fields=['purchase_order','shift','baker','separator','driver','notes']
        help_texts={'purchase_order':'Referência enviada pelo cliente; é diferente do número da notinha.'}
        labels={'purchase_order':'Ordem de compra do cliente (número / referência)','shift':'Turno','baker':'Padeiro responsável','separator':'Responsável pela separação','driver':'Motorista','notes':'Observações'}

class MonthForm(forms.Form):
    company=forms.ModelChoiceField(queryset=Company.objects.none(),label='Empresa')
    client=forms.ModelChoiceField(queryset=Client.objects.none(),label='Cliente')
    month=forms.DateField(label='Mês (selecione dia 1)',widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['company'].queryset=companies(user)
        self.fields['client'].queryset=Client.objects.filter(company__in=companies(user))

class ManualOrderForm(ScopedForm):
    key=forms.UUIDField(widget=forms.HiddenInput)
    repeat_weekly=forms.BooleanField(required=False,label='Repetir este pedido nos dias recorrentes do cliente',help_text='Usa os produtos e quantidades deste pedido como rotina semanal. Outros pedidos e documentos já preparados ficam preservados.')
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        scope=self.fields['company'].queryset
        if scope.filter(operational_enabled=True).exists():self.fields['company'].queryset=scope.filter(operational_enabled=True)
        self.fields['client'].queryset=self.fields['client'].queryset.filter(company__in=self.fields['company'].queryset).order_by('name')
        self.fields['time'].widget=forms.TimeInput(format='%H:%M',attrs={'type':'time'})
        self.fields['notes'].widget.attrs['rows']=2
    def clean(self):
        data=super().clean()
        if data.get('repeat_weekly'):
            if data.get('client') and not data['client'].recurring_weekdays:self.add_error('repeat_weekly','Marque os dias recorrentes no cadastro do cliente.')
            if not data.get('shift'):self.add_error('shift','Escolha o turno da produção recorrente.')
        return data
    class Meta:
        model=Order;fields=['company','client','repeat_weekly','purchase_order','date','time','slot','shift','baker','driver','notes']
        help_texts={'purchase_order':'Informe o número ou referência da OC enviada pelo cliente, se disponível.'}
        labels={'company':'Empresa','client':'Cliente','purchase_order':'Ordem de compra do cliente (número / referência)','date':'Data da entrega','time':'Horário da entrega','slot':'Identificação da entrega','shift':'Turno da produção','baker':'Padeiro','driver':'Motorista','notes':'Instruções de preparo ou entrega (opcional)'}

class ManualItemForm(forms.Form):
    product=forms.ModelChoiceField(queryset=Product.objects.none(),label='Produto')
    quantity=forms.DecimalField(label='Quantidade',min_value=0,max_digits=15,decimal_places=3)
    billing_unit=billing_unit_field()
    client_price=forms.DecimalField(label='Preço por unidade do faturamento (R$, opcional)',required=False,min_value=0,max_digits=15,decimal_places=4,help_text='Este preço fica cadastrado para o cliente a partir da data da entrega, na unidade de faturamento escolhida. Em branco, mantém a condição já configurada.')
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['product'].queryset=products_for_user(user).filter(active=True).order_by('name')
        if not user.is_superuser:self.fields.pop('client_price')

class ClientPriceItemForm(forms.Form):
    billing_unit=billing_unit_field()
    billing_factor=billing_factor_field()
    product=forms.ModelChoiceField(queryset=Product.objects.none(),label='Produto')
    amount=forms.DecimalField(label='Preço para este cliente (R$)',min_value=0,max_digits=15,decimal_places=4)
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['product'].queryset=products_for_user(user).filter(active=True).order_by('name')

class ClientPricesBaseFormSet(forms.BaseFormSet):
    def clean(self):
        if any(self.errors):return
        seen=set()
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):continue
            product=form.cleaned_data['product']
            if product.pk in seen:raise ValidationError('Informe apenas um preço por produto.')
            seen.add(product.pk)

def client_price_forms(user,data=None,prefix='client_prices'):
    if data is not None and not any(key.startswith(prefix+'-') for key in data):
        data=data.copy();data[prefix+'-TOTAL_FORMS']='0';data[prefix+'-INITIAL_FORMS']='0'
    ItemSet=forms.formset_factory(ClientPriceItemForm,formset=ClientPricesBaseFormSet,extra=2,max_num=50,validate_max=True,can_delete=True)
    return ItemSet(data,prefix=prefix,form_kwargs={'user':user})

class ClientRoutineForm(forms.Form):
    product=forms.ModelChoiceField(queryset=Product.objects.none(),label='Produto')
    quantity=forms.DecimalField(label='Quantidade por entrega',min_value=Decimal('.001'),max_digits=15,decimal_places=3)
    weekdays=forms.TypedMultipleChoiceField(label='Dias em que este produto será entregue',choices=WEEKDAYS,coerce=int,widget=forms.CheckboxSelectMultiple(attrs={'class':'weekday-options'}),help_text='Marque somente os dias deste produto. Para outra quantidade em outro dia, salve uma nova linha com esse dia e quantidade.')
    amount=forms.DecimalField(label='Preço para este cliente (R$, opcional)',required=False,min_value=0,max_digits=15,decimal_places=4)
    slot=forms.CharField(label='Identificação da entrega',max_length=60,initial='Pedido fixo')
    time=forms.TimeField(label='Horário da entrega',widget=forms.TimeInput(format='%H:%M',attrs={'type':'time'}))
    shift=forms.ChoiceField(label='Turno da produção',choices=[('','Selecione'),('NOTURNO','Noturno'),('DIURNO','Diurno')])
    notes=forms.CharField(label='Instruções para este pedido recorrente',required=False,max_length=2000,widget=forms.Textarea(attrs={'rows':3}))
    def __init__(self,*args,company,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['product'].queryset=available_products(company).filter(active=True).order_by('name')

class InlinePriceForm(forms.Form):
    billing_unit=billing_unit_field()
    billing_factor=billing_factor_field()
    effective_on=price_effective_field()
    product = forms.ModelChoiceField(queryset=Product.objects.none(), label='Produto')
    amount = forms.DecimalField(label='Valor negociado (R$)', min_value=0, max_digits=15, decimal_places=4)
    def __init__(self, *args, company, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['product'].queryset = available_products(company).filter(active=True)

class ReceivableForm(ScopedForm):
    class Meta:
        model=Receivable
        fields=['company','client','reference','issued_on','due_on','terms_days','amount','notes']
        labels={'company':'Empresa','client':'Cliente','reference':'Número / referência única','issued_on':'Data do lançamento','due_on':'Vencimento confirmado (se houver)','terms_days':'Prazo após a emissão da nota (dias)','amount':'Valor confirmado (R$)','notes':'Observações'}

class DeliveredSalesForm(forms.Form):
    start=forms.DateField(label='Pedidos de',widget=forms.DateInput(attrs={'type':'date'}))
    end=forms.DateField(label='Até',widget=forms.DateInput(attrs={'type':'date'}))
    terms_days=forms.IntegerField(label='Prazo após emissão da nota (dias)',min_value=0,max_value=3650,initial=30)
    evidence=forms.CharField(label='Confirmação / referência das entregas',min_length=5,max_length=2000)
    confirm=forms.BooleanField(label='Confirmo que os pedidos do período já foram entregues e devem gerar conta a receber.')

class ReceivableOrdersForm(forms.Form):
    orders = forms.MultipleChoiceField(label='Pedidos', widget=forms.CheckboxSelectMultiple)
    evidence = forms.CharField(label='Evidência ou motivo', min_length=5, max_length=2000)
    confirm = forms.BooleanField(label='Confirmo a operação nos pedidos selecionados')

    def __init__(self, *args, orders, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['orders'].choices = [(str(order.pk), str(order.pk)) for order in orders]

class SalesRevisionForm(forms.Form):
    revision = forms.JSONField(label='Dados da revisão (JSON)', widget=forms.Textarea(attrs={'rows': 9}))
    evidence = forms.CharField(label='Referência do fechamento aprovado', min_length=5, max_length=2000)

    def clean_revision(self):
        if len(self.data.get('revision', '')) > 300_000:
            raise forms.ValidationError('O arquivo deve conter apenas o período e o cliente selecionados.')
        return self.cleaned_data['revision']

class ExternalInvoiceForm(forms.Form):
    number=forms.CharField(label='Número / série da nota no sistema externo',max_length=50)
    issued_on=forms.DateField(label='Data de emissão da nota externa',widget=forms.DateInput(attrs={'type':'date'}))

class PaymentForm(forms.Form):
    amount=forms.DecimalField(label='Valor recebido (R$)', min_value=Decimal('0.01'), max_digits=15, decimal_places=2)
    date=forms.DateField(label='Data do recebimento', widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    reference=forms.UUIDField(widget=forms.HiddenInput)

class StockItemForm(ScopedForm):
    class Meta:
        model=StockItem; fields=['company','name','unit','minimum']
        labels={'company':'Empresa','name':'Insumo ou produto','unit':'Unidade','minimum':'Estoque mínimo'}

class StockMovementForm(forms.Form):
    item=forms.ModelChoiceField(queryset=StockItem.objects.none(), label='Item de estoque')
    quantity=forms.DecimalField(label='Quantidade (+ entrada / − saída)', max_digits=15, decimal_places=3)
    date=forms.DateField(label='Data', widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    reason=forms.CharField(label='Motivo', max_length=250)
    key=forms.UUIDField(widget=forms.HiddenInput)
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['item'].queryset=StockItem.objects.filter(company__in=companies(user))

class WorkbookForm(forms.Form):
    company=forms.ModelChoiceField(queryset=Company.objects.none(), label='Empresa dos clientes')
    file=forms.FileField(label='Planilha de rotinas (.xlsm ou .xlsx)')
    start=forms.DateField(label='Iniciar rotinas a partir de', widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    confirm=forms.BooleanField(label='Cadastrar clientes, produtos e rotinas estáveis. Não importar pedidos nem valores antigos.')
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['company'].queryset=companies(user)
    def clean_file(self):
        file=self.cleaned_data['file']
        if not file.name.lower().endswith(('.xlsm','.xlsx')) or file.size>12*1024*1024:
            raise ValidationError('Selecione uma planilha XLSM/XLSX de até 12 MB.')
        return file

class ProductionRecordForm(ScopedForm):
    planned_for=forms.DateField(label='Produção para os pedidos / entregas de',required=False,help_text='Pode ser amanhã quando o lote foi produzido hoje à noite. Em branco, usa a data de produção.')
    class Meta:
        model=ProductionRecord
        fields=['company','product','date','planned_for','shift','batch','quantity','losses','baker','notes']
        labels={'company':'Empresa','product':'Produto','date':'Data em que foi realmente produzido','shift':'Turno','batch':'Identificação do lote','quantity':'Quantidade total produzida','losses':'Quantidade perdida (parte do total)','baker':'Padeiro responsável','notes':'Observações / motivo das perdas'}
    def clean(self):
        data=super().clean()
        if data.get('date') and data['date']>timezone.localdate():self.add_error('date','Registre somente a produção já realizada.')
        if data.get('quantity') is not None and data['quantity']<=0:self.add_error('quantity','Informe uma quantidade positiva.')
        if data.get('losses') and not data.get('notes'):self.add_error('notes','Descreva as perdas para conferência.')
        return data

class DriverForm(ScopedForm):
    class Meta:
        model=Driver;fields=['company','name','phone','vehicle','active']
        labels={'company':'Empresa','name':'Nome do motorista','phone':'Telefone','vehicle':'Veículo / placa','active':'Ativo'}

class DeliveryRouteForm(ScopedForm):
    class Meta:
        model=DeliveryRoute;fields=['company','name','driver','notes','active']
        labels={'company':'Empresa','name':'Nome da rota','driver':'Motorista responsável','notes':'Instruções da rota','active':'Ativa'}
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,user=user,**kwargs)
        self.fields['driver'].queryset=Driver.objects.filter(company__in=companies(user),active=True)
    def clean(self):
        data=super().clean()
        if data.get('driver') and data.get('company') and data['driver'].company_id!=data['company'].pk:
            self.add_error('driver','Selecione um motorista da mesma empresa.')
        return data

class RouteStopForm(forms.ModelForm):
    sequence=forms.IntegerField(label='Ordem da parada (1, 2, 3...)',min_value=1)
    class Meta:
        model=RouteStop;fields=['client','sequence','instructions']
        labels={'client':'Cliente','sequence':'Ordem da parada (1, 2, 3...)','instructions':'Instruções de entrega'}
    def __init__(self,*args,route,**kwargs):
        super().__init__(*args,**kwargs)
        self.instance.route=route
        self.fields['client'].queryset=Client.objects.filter(company=route.company,active=True)

class ManifestForm(forms.Form):
    route=forms.ModelChoiceField(queryset=DeliveryRoute.objects.none(),label='Rota')
    date=forms.DateField(label='Dia das entregas',widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['route'].queryset=DeliveryRoute.objects.filter(company__in=companies(user),active=True,driver__active=True)

class ManifestLineForm(forms.ModelForm):
    class Meta:
        model=ManifestLine;fields=['delivery_status','payment_method','reported_amount','receivable','evidence']
        labels={'delivery_status':'Situação da entrega','payment_method':'Forma de pagamento informada','reported_amount':'Valor em dinheiro informado pelo motorista (R$)','receivable':'Conta a receber vinculada (opcional)','evidence':'Observação / comprovante da entrega e pagamento'}
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['receivable'].queryset=Receivable.objects.filter(company=self.instance.manifest.company,client=self.instance.order.client,voided=False)
        self.fields['receivable'].help_text='Somente pedidos reais podem baixar contas. Pedidos de homologação apenas simulam o malote.'

class CashBagForm(forms.Form):
    reference=forms.CharField(label='Número / identificação do malote',max_length=100)
    counted=forms.DecimalField(label='Dinheiro contado pela empresa (R$)',min_value=0,max_digits=15,decimal_places=2)
    notes=forms.CharField(label='Observação da conferência (obrigatória se houver diferença)',required=False,widget=forms.Textarea)

class StatementForm(forms.Form):
    purchase_order=forms.CharField(label='Ordem de compra do cliente para este fechamento (opcional)',max_length=50,required=False,help_text='Preenche a referência dos pedidos que ainda não tenham OC. As OCs já registradas são preservadas.')
    company=forms.ModelChoiceField(queryset=Company.objects.none(),label='Empresa fornecedora')
    client=forms.ModelChoiceField(queryset=Client.objects.none(),label='Cliente')
    start=forms.DateField(label='Início do período',widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    end=forms.DateField(label='Fim do período',widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['company'].queryset=companies(user)
        self.fields['client'].queryset=Client.objects.filter(company__in=companies(user))
    def clean(self):
        data=super().clean()
        if data.get('company') and data.get('client') and data['client'].company_id!=data['company'].pk:raise ValidationError('Selecione cliente e empresa compatíveis.')
        if data.get('start') and data.get('end'):
            if data['end']<data['start']:raise ValidationError('O fim do período deve ser igual ou posterior ao início.')
            if data['end']>timezone.localdate():raise ValidationError('Fechamentos só podem incluir períodos já realizados.')
        return data

class ShiftResponsiblesForm(forms.Form):
    night=forms.CharField(label='Padeiro noturno',max_length=100,required=False)
    daytime=forms.CharField(label='Padeiro diurno',max_length=100,required=False)
    separator=forms.CharField(label='Responsável pela separação',max_length=100,required=False)

class SupplierForm(ScopedForm):
    class Meta:
        model=Supplier
        fields=['company','name','trade_name','tax_id','email','phone','address','notes','active']
        labels={'company':'Empresa compradora','name':'Razão social / nome do fornecedor','trade_name':'Nome fantasia','tax_id':'CPF / CNPJ (somente números)','email':'E-mail','phone':'Telefone','address':'Endereço','notes':'Observações','active':'Ativo'}
    def clean_tax_id(self):
        import re
        tax_id=self.cleaned_data.get('tax_id','').strip()
        if tax_id and not re.fullmatch(r'(?:\d{11}|\d{14})',tax_id):raise ValidationError('Informe 11 dígitos de CPF ou 14 de CNPJ, ou deixe pendente.')
        return tax_id

class PayableForm(ScopedForm):
    class Meta:
        model=Payable
        fields=['company','supplier','reference','issued_on','due_on','amount','notes','synthetic']
        labels={'company':'Empresa','supplier':'Fornecedor','reference':'Número / referência única','issued_on':'Emissão','due_on':'Vencimento','amount':'Valor a pagar (R$)','notes':'Observações','synthetic':'Conta de teste (fora dos totais reais)'}
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,user=user,**kwargs)
        self.fields['supplier'].queryset=Supplier.objects.filter(company__in=companies(user),active=True)
    def clean(self):
        data=super().clean()
        if data.get('issued_on') and data['issued_on']>timezone.localdate():self.add_error('issued_on','A data de emissão está no futuro.')
        return data

class InvoiceUploadForm(forms.Form):
    company=forms.ModelChoiceField(queryset=Company.objects.none(),label='Empresa destinatária da nota')
    file=forms.FileField(label='XML completo da NF-e (até 5 MB)')
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['company'].queryset=companies(user)
    def clean_file(self):
        file=self.cleaned_data['file']
        if not file.name.lower().endswith('.xml') or file.size>5*1024*1024:raise ValidationError('Selecione um arquivo XML de até 5 MB.')
        return file

class InvoiceInstallmentForm(forms.Form):
    reference=forms.CharField(label='Parcela / referência',max_length=60)
    due_on=forms.DateField(label='Vencimento',widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    amount=forms.DecimalField(label='Valor da parcela (R$)',min_value=Decimal('.01'),max_digits=15,decimal_places=2)

class DisbursementForm(forms.Form):
    amount=forms.DecimalField(label='Valor pago (R$)',min_value=Decimal('.01'),max_digits=15,decimal_places=2)
    date=forms.DateField(label='Data do pagamento',widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    method=forms.ChoiceField(label='Forma de pagamento',choices=Disbursement._meta.get_field('method').choices)
    evidence=forms.CharField(label='Referência do comprovante / observação',min_length=3,widget=forms.Textarea)
    reference=forms.UUIDField(widget=forms.HiddenInput)

class PayableFilterForm(forms.Form):
    company=forms.ModelChoiceField(queryset=Company.objects.none(),required=False,label='Empresa')
    status=forms.ChoiceField(label='Situação',required=False,choices=[('','Todas'),('open','Em aberto'),('overdue','Vencidas'),('paid','Quitadas')])
    q=forms.CharField(label='Fornecedor ou referência',required=False,max_length=200)
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['company'].queryset=companies(user)

class ProposalProfileForm(forms.ModelForm):
    class Meta:
        model=ProposalProfile
        widgets={'address':forms.Textarea(attrs={'rows':3})}
        fields=['display_name','subtitle','legal_name','tax_id','address','phone','email','responsible']
        labels={'display_name':'Nome da empresa no cabeçalho','subtitle':'Subtítulo (ex.: PADARIA)','legal_name':'Razão social para propostas','tax_id':'CNPJ para propostas (somente números)','address':'Endereço para propostas','phone':'Telefone para propostas','email':'E-mail para propostas','responsible':'Responsável padrão pela proposta'}

class CommercialProposalForm(ScopedForm):
    key=forms.UUIDField(widget=forms.HiddenInput)
    customer_name=forms.CharField(label='Nome / razão social do destinatário',max_length=200,required=False,help_text='Se escolher um cliente cadastrado e deixar em branco, usaremos os dados dele.')
    responsible=forms.CharField(label='Responsável pela proposta',max_length=200,required=False,help_text='Em branco, usa o responsável do cabeçalho da empresa.')
    valid_days=forms.IntegerField(label='Validade do orçamento (dias)',min_value=1,max_value=3650,initial=60)
    class Meta:
        model=CommercialProposal
        widgets={'summary':forms.Textarea(attrs={'rows':3}),'customer_address':forms.Textarea(attrs={'rows':3}),'included_items':forms.Textarea(attrs={'rows':5}),'conditions':forms.Textarea(attrs={'rows':3}),'notes':forms.Textarea(attrs={'rows':3})}
        fields=['company','client','title','summary','issued_on','valid_days','customer_name','customer_tax_id','customer_address','included_items','conditions','notes','responsible']
        labels={'company':'Empresa proponente / marca','client':'Cliente cadastrado (opcional)','title':'Tipo de serviço / evento','summary':'Resumo do serviço ou produto oferecido','issued_on':'Data da proposta','customer_tax_id':'CPF / CNPJ do destinatário (somente números)','customer_address':'Endereço do destinatário','included_items':'Cardápio / itens inclusos (um por linha)','conditions':'Detalhes do valor / condições de pagamento','notes':'Observações'}
    def clean(self):
        data=super().clean()
        from .proposal_services import prepare_values
        if data.get('company'):
            try:data=prepare_values(data)
            except ValidationError as exc:self.add_error(None,exc)
        if not data.get('customer_name'):self.add_error('customer_name','Informe o destinatário ou selecione um cliente cadastrado.')
        if not data.get('responsible'):self.add_error('responsible','Informe o responsável ou configure o responsável padrão no cabeçalho da empresa.')
        return data

class ProposalItemForm(forms.Form):
    product=forms.ModelChoiceField(queryset=Product.objects.none(),label='Produto do catálogo (opcional)',required=False)
    description=forms.CharField(label='Descrição do serviço / produto',max_length=500,required=False)
    quantity=forms.DecimalField(label='Quantidade',min_value=Decimal('.001'),max_digits=15,decimal_places=3,initial=1)
    unit=forms.CharField(label='Unidade (se não usar o catálogo)',max_length=20,required=False)
    unit_price=forms.DecimalField(label='Valor unitário (R$)',min_value=0,max_digits=15,decimal_places=4,required=False,help_text='Se escolher um produto e deixar em branco, usamos o preço vigente cadastrado.')
    def __init__(self,*args,user,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields['product'].queryset=products_for_user(user).filter(active=True).order_by('company__code','name')
    def clean(self):
        data=super().clean()
        if not data.get('product') and not data.get('description'):self.add_error('description','Descreva o serviço/produto ou selecione um item do catálogo.')
        return data


class SupplyForm(ScopedForm):
    class Meta:
        model = Supply
        fields = ['company', 'name', 'category', 'unit', 'gtin']
        labels = {'company': 'Empresa'}
        widgets = {'gtin': forms.TextInput(attrs={'inputmode': 'numeric', 'autocomplete': 'off'})}
        help_texts = {'gtin': 'Escaneie ou digite o código. Deixe vazio se o insumo não tiver código.'}
