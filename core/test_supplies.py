from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import Company, Membership, Supply


class SupplyTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_superuser(username='admin')
        self.operator = users.create_user(username='operator')
        self.company = Company.objects.create(code='TECO', name='Teco')
        self.other = Company.objects.create(code='OTHER', name='Outra')
        Membership.objects.create(user=self.operator, company=self.company)
        self.url = reverse('records', args=['insumos'])

    def test_register_edit_and_scan_with_company_scope(self):
        self.client.force_login(self.admin)
        data = dict(company=self.company.pk, name='Embalagem', category='packaging',
                    unit='UN', gtin='4006381333931')
        self.assertRedirects(self.client.post(self.url, data), self.url)
        supply = Supply.objects.get()
        self.assertEqual(supply.gtin, '04006381333931')
        duplicate = self.client.post(self.url, data)
        self.assertTrue(duplicate.context['form'].errors)
        self.assertEqual(Supply.objects.count(), 1)
        edit = reverse('edit_supply', args=[supply.pk])
        self.assertRedirects(self.client.post(edit, dict(data, name='Bandeja')), self.url)
        Supply.objects.create(company=self.other, name='Outro insumo', category='other',
                              gtin=supply.gtin)
        self.client.force_login(self.operator)
        page = self.client.get(self.url, {'gtin': data['gtin']})
        self.assertContains(page, 'Bandeja')
        self.assertNotContains(page, 'Outro insumo')
        self.assertEqual(self.client.post(self.url, data).status_code, 403)

    def test_invalid_gtin_and_optional_gtin(self):
        self.client.force_login(self.admin)
        data = dict(company=self.company.pk, name='Farinha', category='ingredient',
                    unit='KG', gtin='4006381333930')
        self.assertContains(self.client.post(self.url, data), 'Código de barras inválido')
        data['gtin'] = ''
        self.assertRedirects(self.client.post(self.url, data), self.url)
        self.assertRedirects(self.client.post(self.url, dict(data, name='Açúcar')), self.url)
        self.assertEqual(Supply.objects.filter(gtin__isnull=True).count(), 2)
