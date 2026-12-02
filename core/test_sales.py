import json
import uuid
from datetime import time,timedelta
from decimal import Decimal
from django.test import TestCase
from django.contrib.auth.models import User,Permission
from django.core.exceptions import PermissionDenied,ValidationError
from django.urls import reverse
from django.utils import timezone
from .models import Company,Client,Product,Price,Order,OrderItem,Receivable,Payment,Document,Membership
from .billing import configure_item
from .sales import balances_for_period_orders, link_receivable_orders, recognize_delivered_sales, record_external_invoice, remove_receivable_orders
from .management_services import balances,receive
from .statements import create_statement
from . import workflow


class SalesTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_superuser('gestor-vendas','','test-only')
        self.co=Company.objects.create(code='TECO',name='Empresa artificial',legal_name='Empresa artificial de teste',cnpj='00000000000000',address='Endereço artificial',phone='Contato artificial',operational_enabled=True)
        self.customer=Client.objects.create(company=self.co,name='Cliente artificial')
        self.day=timezone.localdate()-timedelta(days=1)
        self.product=Product.objects.create(company=self.co,name='Produto artificial 65g',unit='UN',unit_weight_g=65)
        Price.objects.create(company=self.co,client=self.customer,product=self.product,amount=Decimal('8.30'),billing_unit='KG',valid_from=self.day)
        self.client.force_login(self.user)

    def order(self,quantity=450,synthetic=False):
        order=Order.objects.create(company=self.co,client=self.customer,date=self.day,time=time(0),slot='Artificial',synthetic=synthetic,idempotency_key=str(uuid.uuid4()))
        configure_item(OrderItem(order=order,product=self.product,product_name=self.product.name,unit='UN',quantity=Decimal(quantity))).save()
        return order

    def recognize(self):
        return recognize_delivered_sales(self.user,self.customer,self.day,self.day,30,'Usuário confirmou as entregas artificiais.')

    def test_delivered_sales_feed_revenue_history_and_receivable_without_fiscal_document(self):
        order=self.order();self.order();account=self.recognize()
        self.assertEqual(account.amount,Decimal('485.56'));self.assertIsNone(account.due_on);self.assertEqual(account.terms_days,30)
        order.refresh_from_db();self.assertEqual(order.status,'ENTREGUE');self.assertIsNotNone(order.delivered_at)
        self.assertIsNone(order.issued_at);self.assertEqual(order.issued_snapshot,{})
        self.assertFalse(Document.objects.exists());self.assertFalse(Payment.objects.exists())
        response=self.client.get('/', {'start': self.day, 'end': self.day})
        self.assertEqual(response.context['revenue'],account.amount)
        self.assertEqual(response.context['open_total'],account.amount)
        self.assertEqual(response.context['awaiting_invoice_total'],account.amount)
        self.assertEqual(response.context['overdue_total'],0)
        self.assertEqual(response.context['sold_count'],2)

    def test_retries_are_idempotent_and_preserve_due_date(self):
        self.order();account=self.recognize();self.assertEqual(self.recognize().pk,account.pk)
        record_external_invoice(self.user,account,'NF-ARTIFICIAL-001',timezone.localdate())
        self.assertEqual(self.recognize().pk,account.pk)
        self.assertEqual(Receivable.objects.count(),1)
        account.refresh_from_db();self.assertEqual(account.due_on,timezone.localdate()+timedelta(days=30))

    def test_overlap_does_not_create_duplicate_receivable(self):
        self.order();self.recognize();self.order()
        with self.assertRaises(ValidationError):self.recognize()
        self.assertEqual(Receivable.objects.count(),1)

    def test_external_invoice_calculates_due_date_and_preserves_payment_balance(self):
        self.order();account=self.recognize()
        self.assertEqual(balances(self.user,timezone.localdate()+timedelta(days=500))[0].days_late,0)
        response=self.client.post(reverse('payment',args=[account.pk]),{'action':'external_invoice','number':'NF-ARTIFICIAL-002','issued_on':str(timezone.localdate())})
        self.assertEqual(response.status_code,302)
        account.refresh_from_db();self.assertEqual(account.due_on,timezone.localdate()+timedelta(days=30))
        self.assertEqual(self.client.get('/').context['awaiting_invoice_total'],0)
        receive(self.user,account,Decimal('42.78'),timezone.localdate(),'PAGAMENTO-ARTIFICIAL')
        self.assertEqual(balances(self.user)[0].balance,Decimal('200'))

    def test_external_invoice_rejects_future_and_conflicting_changes(self):
        self.order();account=self.recognize()
        with self.assertRaises(ValidationError):record_external_invoice(self.user,account,'NF-ART',timezone.localdate()+timedelta(days=1))
        first=record_external_invoice(self.user,account,'NF-ART',timezone.localdate())
        self.assertEqual(record_external_invoice(self.user,account,'NF-ART',timezone.localdate()).pk,first.pk)
        with self.assertRaises(ValidationError):record_external_invoice(self.user,account,'OUTRA',timezone.localdate())

    def test_missing_price_rolls_back_all_sales(self):
        order=self.order();Price.objects.all().update(superseded=True)
        with self.assertRaises(ValidationError):self.recognize()
        order.refresh_from_db();self.assertEqual(order.status,'PRE_LANCADO');self.assertFalse(Receivable.objects.exists())

    def test_test_orders_do_not_become_real_accounts(self):
        self.order(synthetic=True)
        with self.assertRaises(ValidationError):self.recognize()
        self.assertFalse(Receivable.objects.exists())

    def test_linked_orders_cannot_be_cancelled_without_financial_review(self):
        order=self.order();self.recognize()
        with self.assertRaises(ValidationError):workflow.cancel(self.user,order.pk,'Cancelamento artificial')
        order.refresh_from_db();self.assertEqual(order.status,'ENTREGUE')

    def test_confirmed_deliveries_can_be_included_in_statement_without_fake_receipt(self):
        order=self.order();account=self.recognize()
        workflow.release(self.user,order.pk)
        statement=create_statement(self.user,self.co,self.customer,self.day,self.day)
        self.assertEqual(statement.total,account.amount)
        order.refresh_from_db();self.assertIsNone(order.issued_at)

    def test_scope_and_confirmation_required(self):
        self.order()
        response=self.client.post(reverse('client_sales',args=[self.customer.pk]),{'start':str(self.day),'end':str(self.day),'terms_days':'30','evidence':'Confirmação artificial'})
        self.assertEqual(response.status_code,302);self.assertFalse(Receivable.objects.exists())
        user=User.objects.create_user('financeiro-outra')
        co=Company.objects.create(code='OUTRA',name='Outra artificial');Membership.objects.create(user=user,company=co)
        user.user_permissions.add(Permission.objects.get(codename='add_receivable'),Permission.objects.get(codename='confirm_delivery'))
        with self.assertRaises(PermissionDenied):recognize_delivered_sales(user,self.customer,self.day,self.day,30,'Confirmação artificial')

    def test_pending_due_accounts_render_in_finance_and_client_history(self):
        self.order();account=self.recognize()
        for url in ['/financeiro/',reverse('client_detail',args=[self.customer.pk]),reverse('payment',args=[account.pk])]:
            response=self.client.get(url);self.assertEqual(response.status_code,200);self.assertContains(response,'30 dias após emissão')

    def test_existing_account_links_selected_orders_without_new_debt(self):
        first, second = self.order(), self.order()
        account = Receivable.objects.create(company=self.co, client=self.customer, reference='Ajuste aprovado',
                                            issued_on=self.day, amount=Decimal('485.56'), terms_days=30)
        url = reverse('receivable_reconciliation', args=[account.pk]) + f'?start={self.day}&end={self.day}'
        self.assertContains(self.client.get(url), str(first.pk))
        payload = {'action': 'link', 'orders': [first.pk], 'evidence': 'Entrega de teste confirmada', 'confirm': 'on'}
        self.assertRedirects(self.client.post(url, payload), url)
        self.assertRedirects(self.client.post(url, payload), url)
        account.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(account.source_orders, [str(first.pk)])
        self.assertEqual(first.status, 'ENTREGUE')
        self.assertEqual(second.status, 'PRE_LANCADO')
        self.assertEqual(Receivable.objects.count(), 1)
        self.assertEqual(self.client.get('/', {'start': self.day, 'end': self.day}).context['revenue'], Decimal('242.78'))
        self.assertEqual(self.client.get('/').context['open_total'], Decimal('485.56'))
        self.assertFalse(Document.objects.exists())

    def test_link_rejects_over_balance_and_link_from_another_account(self):
        first, second = self.order(), self.order()
        account = Receivable.objects.create(company=self.co, client=self.customer, reference='Conta para um pedido',
                                            issued_on=self.day, amount=Decimal('242.78'))
        with self.assertRaises(ValidationError):
            link_receivable_orders(self.user, account, [first.pk, second.pk], 'Entrega de teste confirmada')
        account.refresh_from_db()
        self.assertEqual(account.source_orders, [])
        self.assertFalse(OrderItem.objects.exclude(unit_price_snapshot=None).exists())
        link_receivable_orders(self.user, account, [first.pk], 'Entrega de teste confirmada')
        another = Receivable.objects.create(company=self.co, client=self.customer, reference='Outra conta',
                                            issued_on=self.day, amount=Decimal('242.78'))
        with self.assertRaisesMessage(ValidationError, 'já pertence a outra conta'):
            link_receivable_orders(self.user, another, [first.pk], 'Entrega de teste confirmada')

    def test_removing_order_corrects_existing_account_and_revises_statement(self):
        first, second = self.order(), self.order()
        account = self.recognize()
        statement = create_statement(self.user, self.co, self.customer, self.day, self.day)
        url = reverse('receivable_reconciliation', args=[account.pk])
        response = self.client.post(url, {'action': 'remove', 'orders': [first.pk], 'confirm': 'on',
                                          'evidence': 'Retirar entrega indevida do fechamento de teste'})
        replacement = type(statement).objects.exclude(pk=statement.pk).get()
        self.assertRedirects(response, reverse('statement_detail', args=[replacement.pk]))
        account.refresh_from_db()
        first.refresh_from_db()
        statement.refresh_from_db()
        self.assertEqual(first.status, 'CANCELADO')
        self.assertEqual(statement.status, 'CANCELADO')
        self.assertTrue(statement.document.superseded)
        self.assertEqual(replacement.total, Decimal('242.78'))
        self.assertEqual(account.source_orders, [str(second.pk)])
        self.assertEqual(account.amount, replacement.total)
        self.assertEqual(Receivable.objects.count(), 1)
        self.assertEqual(self.client.get('/', {'start': self.day, 'end': self.day}).context['revenue'], replacement.total)

    def test_correction_preserves_invoiced_or_paid_accounts(self):
        order = self.order()
        account = self.recognize()
        record_external_invoice(self.user, account, 'NF-ART-003', timezone.localdate())
        with self.assertRaisesMessage(ValidationError, 'revisão fiscal ou dos recebimentos'):
            remove_receivable_orders(self.user, account, [order.pk], 'Motivo de teste para correção')
        order.refresh_from_db()
        self.assertEqual(order.status, 'ENTREGUE')

    def test_revising_historical_sales_reuses_accounts_and_preserves_total_due(self):
        first, second = self.order(), self.order()
        accounts = [Receivable.objects.create(company=self.co, client=self.customer, reference=f'Teste {index}',
                                             issued_on=self.day, amount=Decimal('242.78'), terms_days=30)
                    for index in (1, 2)]
        for order, account in zip((first, second), accounts):
            link_receivable_orders(self.user, account, [order.pk], 'Entrega de teste confirmada')
        previous = create_statement(self.user, self.co, self.customer, self.day, self.day)
        data = {'start': str(self.day), 'end': str(self.day), 'total': '485.56', 'orders': [], 'accounts': []}
        for order, account, price in zip((first, second), accounts, ('8.00', '8.6003')):
            data['orders'].append({'id': str(order.pk), 'date': str(self.day), 'items': [
                {'product': str(self.product.pk), 'quantity': '450', 'unit': 'KG', 'price': price, 'factor': '.065'},
            ]})
            data['accounts'].append({'id': str(account.pk), 'current_amount': '242.78', 'orders': [str(order.pk)]})
        url = reverse('client_sales_revision', args=[self.customer.pk])
        form = {'action': 'preview', 'revision': json.dumps(data), 'evidence': 'Fechamento aprovado no teste'}
        self.assertContains(self.client.post(url, form), 'Aplicar revisão')
        self.assertEqual(first.items.get().unit_price_snapshot, Decimal('8.30'))
        self.assertEqual(self.client.post(url, {**form, 'action': 'apply', 'confirm': 'on'}).status_code, 302)
        self.assertEqual(first.items.get().unit_price_snapshot, Decimal('8.00'))
        self.assertEqual(second.items.get().unit_price_snapshot, Decimal('8.6003'))
        previous.refresh_from_db()
        self.assertEqual(previous.status, 'CANCELADO')
        self.assertEqual(type(previous).objects.exclude(pk=previous.pk).get().total, Decimal('485.56'))
        first_account, second_account = [Receivable.objects.get(pk=row.pk) for row in accounts]
        self.assertEqual([first_account.amount, second_account.amount], [Decimal('234.00'), Decimal('251.56')])
        self.assertEqual(Receivable.objects.count(), 2)
        self.assertEqual([first_account.terms_days, second_account.terms_days], [30, 30])

    def test_period_balance_for_cross_period_account_and_partial_payment(self):
        first, second = self.order(), self.order()
        account = self.recognize()
        values = {str(first.pk): Decimal('242.78')}
        totals = balances_for_period_orders(balances(self.user), values)
        self.assertEqual(totals[self.customer.pk], [Decimal('242.78'), Decimal(0)])
        receive(self.user, account, Decimal('42.78'), timezone.localdate(), 'PAGAMENTO-ARTIFICIAL')
        totals = balances_for_period_orders(balances(self.user), values)
        self.assertEqual(totals[self.customer.pk], [Decimal('200.00'), Decimal('42.78')])
        values[str(second.pk)] = Decimal('242.78')
        totals = balances_for_period_orders(balances(self.user), values)
        self.assertEqual(totals[self.customer.pk], [Decimal('442.78'), Decimal(0)])

    def test_repricing_keeps_orders_and_updates_the_existing_receivable(self):
        order = self.order()
        account = self.recognize()
        old_statement = create_statement(self.user, self.co, self.customer, self.day, self.day)
        item = {'product': str(self.product.pk), 'quantity': '450', 'unit': 'KG', 'price': '9.00', 'factor': '.065'}
        revision = {'start': str(self.day), 'end': str(self.day), 'total': '263.25', 'previous_total': '242.78',
                    'orders': [{'id': str(order.pk), 'date': str(self.day), 'items': [item]}],
                    'accounts': [{'id': str(account.pk), 'current_amount': '242.78', 'orders': [str(order.pk)]}]}
        url = reverse('client_sales_revision', args=[self.customer.pk])

        def submit(action):
            return self.client.post(url, {'action': action, 'revision': json.dumps(revision), 'confirm': 'on',
                                          'evidence': 'Correção do preço aprovada no teste'})

        item['quantity'] = '451'
        self.assertContains(submit('apply'), 'preserve os produtos, as quantidades e as unidades')
        item['quantity'] = '450'
        self.assertContains(submit('preview'), 'R$ 263,25')
        account.refresh_from_db()
        self.assertEqual(account.amount, Decimal('242.78'))
        self.assertEqual(submit('apply').status_code, 302)
        account.refresh_from_db()
        old_statement.refresh_from_db()
        self.assertEqual(Receivable.objects.count(), 1)
        self.assertEqual(account.amount, Decimal('263.25'))
        self.assertEqual(account.terms_days, 30)
        self.assertEqual(account.source_orders, [str(order.pk)])
        self.assertEqual(order.items.get().quantity, Decimal('450'))
        self.assertEqual(order.items.get().unit_price_snapshot, Decimal('9.00'))
        self.assertEqual(old_statement.status, 'CANCELADO')
        self.assertEqual(type(old_statement).objects.exclude(pk=old_statement.pk).get().total, account.amount)
        dashboard = self.client.get('/', {'start': self.day, 'end': self.day})
        self.assertEqual(dashboard.context['period_open'], account.amount)
        self.assertEqual(dashboard.context['revenue'], account.amount)
