from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Client, Company, Document, Order, Product, Recurrence


class OrderEntryTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser('operadora', password='test-only'))
        self.company = Company.objects.create(name='Teco de teste', code='TECO', operational_enabled=True)
        self.customer = Client.objects.create(company=self.company, name='Cliente artificial', recurring_weekdays=[1, 3, 5])
        self.product = Product.objects.create(company=self.company, name='Pão artificial')
        self.delivery = timezone.localdate() + timedelta(days=1)
        self.url = reverse('new_order')

    def payload(self):
        return {
            'company': self.company.pk, 'client': self.customer.pk, 'key': uuid4(),
            'date': self.delivery, 'time': '06:30', 'shift': 'NOTURNO', 'slot': '1ª entrega',
            'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '0',
            'form-0-product': self.product.pk, 'form-0-quantity': '25',
        }

    def test_both_production_screens_open_order_on_selected_date(self):
        link = f'{self.url}?date={self.delivery}'
        for name in ('daily', 'production_actual'):
            with self.subTest(name=name):
                self.assertContains(self.client.get(f"{reverse(name)}?date={self.delivery}"), f'href="{link}"')
        response = self.client.get(link)
        self.assertContains(response, '2. Produtos e quantidades')
        self.assertContains(response, 'Salvar e lançar outro')
        self.assertContains(response, 'name="form-TOTAL_FORMS" value="1"')
        self.assertContains(response, 'type="time" name="time"')
        self.assertEqual(response.context['form']['date'].value(), self.delivery)
        self.assertFalse(response.context['form']['repeat_weekly'].value())
        self.assertEqual(response.context['client_schedules'][str(self.customer.pk)]['company'], str(self.company.pk))

    def test_save_another_preserves_date_and_does_not_issue_orders_or_create_recurrence(self):
        data = dict(self.payload(), save_action='another')
        response = self.client.post(self.url, data)
        self.assertRedirects(response, f'{self.url}?date={self.delivery}', fetch_redirect_response=False)
        order = Order.objects.get()
        self.assertEqual(order.status, 'PRE_LANCADO')
        self.assertEqual(order.date, self.delivery)
        self.assertEqual(order.items.get().quantity, 25)
        self.assertFalse(Recurrence.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertEqual(Order.objects.count(), 1)

    def test_invalid_detail_is_visible_and_items_are_kept(self):
        response = self.client.post(self.url, dict(self.payload(), slot='x' * 61))
        self.assertContains(response, '<details class="card order-details" open>', html=False)
        self.assertContains(response, 'O pedido não foi salvo.')
        self.assertEqual(response.context['items'][0]['product'].value(), str(self.product.pk))
        self.assertFalse(Order.objects.exists())
