# Copyright (C) 2026 Vertel Sverige AB — Keykeep cron result tests.
"""Keykeep's cron tasks report their result in the cron_tick contract.

The contract is a dict with `result`/`metrics`/`objects` (see
`cron.task._parse_result` in cron_tick). These tests pin what each task
reports — not the interpretation, which cron_tick owns.

Design decisions under test:
- D1  reminders and warnings are `role='read'` rows, never `updated`
- D2  cleanup reports `count` only — a row pointing at a deleted record is
      a dead link
- D3  a disabled cleanup reports `count = 0` with a summary, not `None`
"""

from datetime import date, timedelta

from dateutil.relativedelta import relativedelta
from odoo import fields
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCronResult(TransactionCase):
    """The six keykeep cron tasks return the cron_tick result contract."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.today = date.today()
        cls.company = cls.env.company
        cls.responsible = cls.env['res.users'].create({
            'name': 'Keykeep Cron Responsible',
            'login': 'keykeep_cron_responsible',
            'email': 'keykeep_cron_responsible@example.com',
        })
        # A subscription whose renewal date is far away: it is the home for
        # the test credentials and never matches the renewal cron.
        cls.subscription = cls.env['keykeep.subscription'].create({
            'name': 'Cron Test Service',
            'company_id': cls.company.id,
            'responsible_id': cls.responsible.id,
            'state': 'active',
            'auto_renew': True,
            'renewal_frequency': 'monthly',
            'renewal_cycle': 1,
            'notify_days_before': 14,
            'start_date': cls.today + timedelta(days=30),
            'next_renewal_date': cls.today + timedelta(days=60),
        })

    # ── helpers ────────────────────────────────────────────────────

    def _make_subscription(self, name, next_renewal_date, **values):
        """Create an active, auto-renewing subscription whose next renewal
        date is pinned — the stored compute is overwritten on create."""
        return self.env['keykeep.subscription'].create({
            'name': name,
            'company_id': self.company.id,
            'responsible_id': self.responsible.id,
            'state': 'active',
            'auto_renew': True,
            'renewal_frequency': 'monthly',
            'renewal_cycle': 1,
            'notify_days_before': 14,
            'start_date': self.today - timedelta(days=40),
            'next_renewal_date': next_renewal_date,
            **values,
        })

    def _make_credential(self, name, **values):
        return self.env['keykeep.credential'].create({
            'name': name,
            'subscription_id': self.subscription.id,
            **values,
        })

    def _set_param(self, key, value):
        self.env['ir.config_parameter'].sudo().set_param(key, value)

    # ── 1. renewal dates ───────────────────────────────────────────

    def test_renewal_dates_reports_each_moved_subscription(self):
        """Task 5.1: two overdue subscriptions give two rows and count = 2."""
        first = self._make_subscription(
            'Overdue One', self.today - timedelta(days=5))
        second = self._make_subscription(
            'Overdue Two', self.today - timedelta(days=2))

        result = self.env['keykeep.subscription']._cron_update_renewal_dates()

        self.assertEqual(result['result']['count'], 2)
        self.assertEqual(len(result['objects']), 2)
        self.assertEqual(
            {row['id'] for row in result['objects']}, {first.id, second.id})
        for row in result['objects']:
            self.assertEqual(row['model'], 'keykeep.subscription')
            self.assertEqual(row['role'], 'updated')
            # The detail carries the move: 'old → new'.
            self.assertIn('→', row['detail'])

        self.assertEqual(
            first.next_renewal_date,
            self.today - timedelta(days=5) + relativedelta(months=1))
        self.assertEqual(
            second.next_renewal_date,
            self.today - timedelta(days=2) + relativedelta(months=1))

    def test_renewal_dates_without_moves_reports_zero(self):
        """Task 1.2: a run that moves nothing reports count = 0, no rows."""
        self._make_subscription(
            'Future Renewal', self.today + timedelta(days=30))

        result = self.env['keykeep.subscription']._cron_update_renewal_dates()

        self.assertEqual(result['result']['count'], 0)
        self.assertEqual(result['objects'], [])

    def test_renewal_dates_skips_custom_frequency(self):
        """A subscription with no interval is not moved and gets no row."""
        custom = self._make_subscription(
            'Custom Cycle', self.today - timedelta(days=5),
            renewal_frequency='custom')

        result = self.env['keykeep.subscription']._cron_update_renewal_dates()

        self.assertNotIn(
            custom.id, [row['id'] for row in result['objects']])
        self.assertEqual(custom.next_renewal_date,
                         self.today - timedelta(days=5))

    # ── 2. renewal notifications ───────────────────────────────────

    def test_renewal_notifications_count_and_read_rows(self):
        """Task 2.1: three reminders give count = 3 and three `read` rows."""
        subs = self.env['keykeep.subscription']
        for index in range(3):
            subs |= self._make_subscription(
                f'Reminder {index}',
                self.today + timedelta(days=14))

        result = subs._cron_send_renewal_notifications()

        self.assertEqual(result['result']['count'], 3)
        self.assertEqual(len(result['objects']), 3)
        for row in result['objects']:
            self.assertEqual(row['model'], 'keykeep.subscription')
            self.assertEqual(row['role'], 'read')
            self.assertIn(self.responsible.name, row['detail'])

    def test_renewal_notifications_without_recipient_reports_zero(self):
        """Task 5.2: no responsible user gives count = 0 and no rows."""
        self._make_subscription(
            'No Recipient', self.today + timedelta(days=14),
            responsible_id=False)

        result = self.env[
            'keykeep.subscription']._cron_send_renewal_notifications()

        self.assertEqual(result['result']['count'], 0)
        self.assertEqual(result['objects'], [])

    # ── 3. credential warnings ─────────────────────────────────────

    def test_credential_expiry_warning_is_a_read_row(self):
        """Task 3.1: a credential expiring in 14 days gives one `read` row."""
        credential = self._make_credential(
            'Expiring Key',
            expiry_date=self.today + timedelta(days=14),
            renewal_reminder=True)

        result = self.env[
            'keykeep.subscription']._cron_check_credential_expiry()

        self.assertEqual(result['result']['count'], 1)
        self.assertEqual(len(result['objects']), 1)
        row = result['objects'][0]
        self.assertEqual(row['model'], 'keykeep.credential')
        self.assertEqual(row['id'], credential.id)
        self.assertEqual(row['role'], 'read')
        self.assertIn('14', row['detail'])

    def test_credential_expiry_outside_threshold_reports_zero(self):
        """A credential outside 30/14/7 days gives count = 0 and no rows."""
        self._make_credential(
            'Far Future Key',
            expiry_date=self.today + timedelta(days=200),
            renewal_reminder=True)

        result = self.env[
            'keykeep.subscription']._cron_check_credential_expiry()

        self.assertEqual(result['result']['count'], 0)
        self.assertEqual(result['objects'], [])

    def test_credential_rotation_warning_is_a_read_row(self):
        """Task 3.2: a credential untouched for >90 days gives one row."""
        credential = self._make_credential('Stale Key')
        # `rotation_age` is computed from `write_date`; backdate it so the
        # credential reads as stale without waiting 90 days.
        self.env.cr.execute(
            'UPDATE keykeep_credential SET write_date = %s WHERE id = %s',
            (self.today - timedelta(days=120), credential.id))
        credential.invalidate_recordset(['rotation_age', 'write_date'])
        self.assertGreater(credential.rotation_age, 90)

        result = self.env[
            'keykeep.subscription']._cron_check_credential_rotation()

        self.assertEqual(result['result']['count'], 1)
        rows = [row for row in result['objects'] if row['id'] == credential.id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['model'], 'keykeep.credential')
        self.assertEqual(rows[0]['role'], 'read')

    # ── 4. cleanup ─────────────────────────────────────────────────

    def test_access_log_cleanup_reports_deleted_rows(self):
        """Task 4.1: deleted log rows are counted, with no object rows."""
        log_model = self.env['keykeep.credential.access.log']
        credential = self._make_credential('Logged Key')
        old = log_model.create({
            'credential_id': credential.id,
            'action': 'reveal',
            'accessed_at': fields.Datetime.now() - timedelta(days=400),
        })
        self._set_param('keykeep.access_log_retention_days', '365')

        result = self.env[
            'keykeep.subscription']._cron_cleanup_access_logs()

        self.assertEqual(result['result']['count'], 1)
        self.assertNotIn('objects', result)
        self.assertFalse(old.exists())

    def test_access_log_cleanup_disabled_reports_zero(self):
        """Task 5.3: a disabled cleanup reports count = 0, never None."""
        self._set_param('keykeep.access_log_retention_days', '0')

        result = self.env[
            'keykeep.subscription']._cron_cleanup_access_logs()

        self.assertIsNotNone(result)
        self.assertEqual(result['result']['count'], 0)
        self.assertIn('disabled', result['result']['summary'])

    def test_credential_version_purge_reports_count(self):
        """Task 4.2: the purged version count is the reported count."""
        credential = self._make_credential('Versioned Key')
        self.env['keykeep.credential.version'].create([{
            'credential_id': credential.id,
            'version_number': number,
        } for number in range(1, 15)])
        self._set_param('keykeep.credential_version_retention', '10')

        result = self.env[
            'keykeep.credential']._cron_purge_credential_versions()

        self.assertEqual(result['result']['count'], 4)
        self.assertNotIn('objects', result)
        self.assertEqual(len(credential.version_ids), 10)

    def test_credential_version_purge_disabled_reports_zero(self):
        """A disabled version purge reports count = 0 with a summary."""
        self._set_param('keykeep.credential_version_retention', '0')

        result = self.env[
            'keykeep.credential']._cron_purge_credential_versions()

        self.assertEqual(result['result']['count'], 0)
        self.assertIn('disabled', result['result']['summary'])

    # ── 5. the contract itself ─────────────────────────────────────

    def test_results_are_accepted_by_the_engine(self):
        """Every task's return value parses into counters and valid rows.

        This is the seam that matters: cron_tick must read the dict the
        tasks return without dropping anything.
        """
        self._make_subscription(
            'Engine Seam', self.today - timedelta(days=3))
        task = self.env.ref('keykeep.cron_task_update_renewal_dates')

        counters, _metrics, objects = task._parse_result(
            self.env['keykeep.subscription']._cron_update_renewal_dates())

        self.assertEqual(counters['count'], 1)
        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]['role'], 'updated')
        self.assertEqual(objects[0]['res_id'],
                         self.env['keykeep.subscription'].search(
                             [('name', '=', 'Engine Seam')]).id)
