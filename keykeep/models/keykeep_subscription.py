# Copyright 2026 Vertel Sverige AB
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import logging
from datetime import date, timedelta

from dateutil.relativedelta import relativedelta
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

# `Markup`/`escape` live in markupsafe, not in odoo.tools (Odoo imports them
# the same way in ir_qweb and ir_module). A wrong import here breaks the whole
# registry load — it is module-level, so every model fails.
from markupsafe import Markup, escape

_logger = logging.getLogger(__name__)


class KeykeepSubscription(models.Model):
    _name = "keykeep.subscription"
    _description = "Keykeep Subscription"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "next_renewal_date asc, name asc"

    # === Basic Information ===
    name = fields.Char(required=True, string="Service Name", tracking=True)
    logo = fields.Binary(string="Logo", attachment=True)
    company_id = fields.Many2one(
        comodel_name="res.company",
        string="Company",
        default=lambda self: self.env.company,
        required=True,
    )
    partner_id = fields.Many2one(
        comodel_name="res.partner",
        string="Supplier",
        domain="[('company_id', 'in', [company_id, False])]",
        tracking=True,
    )
    responsible_id = fields.Many2one(
        comodel_name="res.users",
        string="Responsible",
        default=lambda self: self.env.user,
        tracking=True,
    )
    category_id = fields.Many2one(
        comodel_name="keykeep.category",
        string="Category",
        tracking=True,
    )
    
    billing_model = fields.Selection(
        selection=[
            ("prepaid", "Prepaid"),
            ("postpaid", "Postpaid"),
            ("unknown", "Unknown"),
        ],
        string="Billing Model",
        default="unknown",
        index=True,
        help="prepaid = credits/top-up  postpaid = invoice i afterwards ",)

    state = fields.Selection(
        selection=[
            ("active", "Active"),
            ("cancelled", "Cancelled"),
            ("expired", "Expired"),
        ],
        default="active",
        tracking=True,
    )
    url = fields.Char(string="Service URL")
    notes = fields.Html(string="Notes")

    @api.model
    def default_get(self, fields_list):
        """When created from a supplier (partner_id via context), default the
        Service URL from the partner's website if not explicitly provided.
        Also set Start Date to today when creating a new subscription."""
        res = super().default_get(fields_list)
        partner_id = self.env.context.get("default_partner_id")
        if partner_id and not res.get("url"):
            partner = self.env["res.partner"].browse(partner_id)
            if partner.website:
                res["url"] = partner.website
        if not res.get("start_date"):
            res["start_date"] = fields.Date.context_today(self)
        return res

    # === Financial Info ===
    cost_amount = fields.Monetary(currency_field="currency_id", string="Cost", tracking=True)
    currency_id = fields.Many2one(
        comodel_name="res.currency",
        string="Currency",
        default=lambda self: self.env.company.currency_id,
        required=True,
    )
    payment_method_id = fields.Many2one(
        comodel_name="keykeep.payment.method",
        string="Payment Method",
    )

    # === Renewal Info ===
    start_date = fields.Date(string="Start Date", tracking=True)
    next_renewal_date = fields.Date(
        compute="_compute_next_renewal_date",
        store=True,
        readonly=False,
        string="Next Renewal",
        tracking=True,
    )
    cancellation_date = fields.Date(string="Cancellation Date", tracking=True)
    renewal_frequency = fields.Selection(
        selection=[
            ("monthly", "Monthly"),
            ("quarterly", "Quarterly"),
            ("yearly", "Yearly"),
            ("custom", "Custom"),
        ],
        default="monthly",
        required=True,
    )
    renewal_cycle = fields.Integer(
        default=1,
        string="Renewal Cycle",
        help="Number of frequency units between renewals (e.g. 3 for quarterly means every 3 months).",
    )
    auto_renew = fields.Boolean(default=True, string="Auto Renew")
    notify_days_before = fields.Integer(
        default=14,
        string="Notify Days Before",
        help="Send notification this many days before the next renewal date.",
    )

    # === Replacement ===
    replacement_subscription_id = fields.Many2one(
        comodel_name="keykeep.subscription",
        string="Replacement Service",
        help="Service that replaced this subscription.",
    )

    # === Related Records ===
    credential_ids = fields.One2many(
        comodel_name="keykeep.credential",
        inverse_name="subscription_id",
        string="Credentials & API Keys",
    )
    credential_count = fields.Integer(compute="_compute_credential_count")
    invoice_ids = fields.Many2many(
        comodel_name="account.move",
        relation="keykeep_subscription_account_move_rel",
        column1="subscription_id",
        column2="move_id",
        string="Linked Invoices",
        domain="[('move_type', '=', 'in_invoice'), ('partner_id', '=', partner_id)]",
        copy=False,
    )
    invoice_count = fields.Integer(compute="_compute_invoice_count", string='')
    # ~ journal_entry_ids = fields.Many2many(
        # ~ comodel_name="account.move",
        # ~ relation="keykeep_subscription_account_move_entry_rel",
        # ~ column1="subscription_id",
        # ~ column2="move_id",
        # ~ string="Journal Entries",
        # ~ domain="[('move_type', '=', 'entry')]",
        # ~ copy=False,
    # ~ )
    cost_forecast_ids = fields.One2many(
        comodel_name="keykeep.cost.forecast",
        inverse_name="subscription_id",
        string="Cost Forecasts",
    )

    # ── Top-ups (event journal) ────────────────────────────────────────
    topup_ids = fields.One2many(
        comodel_name="keykeep.topup",
        inverse_name="subscription_id",
        string="Top-ups",
    )
    topup_count = fields.Integer(
        string="Top-ups",
        compute="_compute_topup_count",
    )
    forecast_count = fields.Integer(
        string="Forecast",
        compute="_compute_forecast_count",
    )
    monthly_forecast_amount = fields.Monetary(
        string="Monthly Forecast",
        currency_field="company_currency_id",
        compute="_compute_monthly_forecast_amount",
        store=True,
        help="Monthly cost in the company currency: next forecast row when "
             "available, otherwise cost_amount converted to the company currency.",
    )
    company_currency_id = fields.Many2one(
        comodel_name="res.currency",
        string="Company Currency",
        related="company_id.currency_id",
    )

    @api.depends("cost_forecast_ids", "cost_forecast_ids.forecast_date",
                 "cost_forecast_ids.forecast_amount", "cost_amount",
                 "currency_id", "company_id")
    def _compute_monthly_forecast_amount(self):
        """Monthly cost in the company currency (stored, usable in pivot).

        Primary: next forecast row (forecast_date >= today) converted to the
        company currency. Fallback: cost_amount converted to the company
        currency.
        """
        today = fields.Date.today()
        for rec in self:
            company_cur = rec.company_id.currency_id
            if not company_cur:
                rec.monthly_forecast_amount = 0.0
                continue
            # Next forecast row (from today onwards)
            nxt = rec.cost_forecast_ids.filtered(
                lambda f: f.forecast_date >= today
            )[:1]
            if nxt:
                amount = nxt.forecast_amount or 0.0
                amount = nxt.currency_id._convert(
                    amount, company_cur, rec.company_id, today)
                rec.monthly_forecast_amount = amount
                continue
            # Fallback: cost_amount converted to the company currency
            base = rec.cost_amount or 0.0
            rec.monthly_forecast_amount = rec.currency_id._convert(
                base, company_cur, rec.company_id, today)

    @api.depends("topup_ids", "topup_ids.state", "topup_ids.amount")
    def _compute_topup_count(self):
        for rec in self:
            rec.topup_count = len(rec.topup_ids)

    @api.depends("cost_forecast_ids")
    def _compute_forecast_count(self):
        for rec in self:
            rec.forecast_count = len(rec.cost_forecast_ids)

    def action_view_topups(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Top-ups",
            "res_model": "keykeep.topup",
            "domain": [("subscription_id", "=", self.id)],
            "view_mode": "list,form",
            "context": {"default_subscription_id": self.id},
        }

    def action_view_forecast(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Cost Forecast",
            "res_model": "keykeep.cost.forecast",
            "domain": [("subscription_id", "=", self.id)],
            "view_mode": "list,form",
            "context": {"default_subscription_id": self.id},
        }

    def action_add_topup(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Record Top-up",
            "res_model": "keykeep.topup.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_subscription_id": self.id},
        }
    active = fields.Boolean(default=True)

    # === Computed Display Fields (Kanban) ===
    days_until_renewal = fields.Integer(
        compute="_compute_days_until_renewal",
        string="Days Until Renewal",
    )
    kanban_state = fields.Selection(
        selection=[
            ("ok", "OK"),
            ("warning", "Expiring Soon"),
            ("critical", "Overdue"),
            ("inactive", "Inactive"),
        ],
        compute="_compute_kanban_state",
        store=True,
        string="Status",
    )

    # === Renewal semaphore (green/yellow/red) ===
    # Green = ok; Yellow = within notify window; Red = overdue/expired/inactive.
    # Extended by bifrost_keykeep to also consider budget days/burn rate.
    renewal_semaphore = fields.Selection(
        selection=[
            ("green", "Green"),
            ("yellow", "Yellow"),
            ("red", "Red"),
        ],
        compute="_compute_renewal_semaphore",
        store=True,
        index=True,
        string="Renewal Semaphore",
        help="green = ok; yellow = within notify window; red = overdue/expired/inactive.",
    )

    @api.depends("state", "active", "next_renewal_date", "notify_days_before")
    def _compute_renewal_semaphore(self):
        today = date.today()
        for rec in self:
            if rec.state != "active" or not rec.active:
                rec.renewal_semaphore = "red"
                continue
            if rec.next_renewal_date and rec.next_renewal_date < today:
                rec.renewal_semaphore = "red"
                continue
            if rec.next_renewal_date and \
                    (rec.next_renewal_date - today).days <= rec.notify_days_before:
                rec.renewal_semaphore = "yellow"
                continue
            rec.renewal_semaphore = "green"

    

    contract_type = fields.Selection(
        selection=[
            ("subscription", "Subscription"),
            ("top_up", "Top-up"),
            ("subscription_plus_topup", "Subscription + Top-up"),
        ],
        string="Contract Type",
        default="subscription",
        help="Renewal type",
    )

    # ══════════════════════════════════════════════════════════════════
    # Balance & Forecast — owned by keykeep (base module).
    #
    # The fields are normally updated by bifrost_keykeep (balance check,
    # cron, forecast runs), but keykeep owns the definitions so they exist
    # even without the bifrost bridge. The onchange computes
    # burn/days/projected when the user changes last_balance or
    # burn_rate_day in the form.
    # ══════════════════════════════════════════════════════════════════

    last_forecast_recommendation = fields.Text(
        string="Last Forecast Recommendation",
        readonly=True,
        help="Latest recommendation generated from the consumption forecast.",
    )
    budget_limit = fields.Float(
        string="Budget Limit (USD)",
        digits=(16, 4),
        help="Provider budget ceiling in USD (bifrost governance max_limit).",
    )
    last_balance = fields.Monetary(
        string="Balance",
        currency_field="balance_currency",
        help="Last known credit balance of the provider (USD or provider currency).",
    )
    balance_currency = fields.Many2one(
        "res.currency",
        string="Balance Currency",
        help="Currency of last_balance (defaults to USD).",
    )
    last_balance_checked_at = fields.Datetime(
        string="Date",
        help="When the balance was last read (API or manual).",
    )
    balance_source = fields.Selection(
        selection=[
            ("deepseek_balance", "DeepSeek /user/balance"),
            ("openrouter_credits", "OpenRouter /api/v1/credits"),
            ("manual", "Manual"),
            ("none", "None"),
        ],
        string="Balance Source",
        default="none",
        help="How the provider's actual credit balance is read.",
    )
    burn_rate_day = fields.Monetary(
        string="Burn Rate (day)",
        currency_field="balance_currency",
        help="Rolling average daily cost (manually editable; recomputes Remaining days and Forecasted Date).",
    )
    days_until_empty = fields.Float(
        string="Remaining days",
        digits=(16, 1),
        readonly=True,
        help="(budget_limit − current_usage) / burn_rate_day (mirrored).",
    )
    projected_empty_date = fields.Date(
        string="Forecasted Date",
        readonly=True,
        help="Today + days_until_empty (mirrored).",
    )
    budget_warning_threshold = fields.Float(
        string="Warning Threshold (%)",
        default=20.0,
        help="Warn when remaining balance drops below this % of the budget.",
    )
    budget_critical_threshold = fields.Float(
        string="Critical Threshold (%)",
        default=10.0,
        help="Flag critical when remaining balance drops below this % of the budget.",
    )
    abnormal_spike_multiplier = fields.Float(
        string="Abnormal Spike Multiplier",
        default=3.0,
        help="Multiplier over rolling average flagged as abnormal consumption.",
    )
    abnormal_window = fields.Integer(
        string="Abnormal Window (days)",
        default=7,
        help="Look-back window for abnormal consumption detection.",
    )
    tripwire_enabled = fields.Boolean(
        string="Tripwire Enabled",
        default=True,
        help="Hard tripwire that auto-excludes a provider on critical thresholds.",
    )
    auto_exclude_on_critical = fields.Boolean(
        string="Auto-exclude on Critical",
        default=False,
        help="Automatically exclude the provider when the tripwire trips.",
    )

    @api.onchange("last_balance")
    def _onchange_last_balance(self):
        """When last_balance changes, recompute burn rate (from provider
        snapshots when available), days until empty and projected empty date,
        and stamp the checked-at timestamp."""
        from datetime import timedelta
        for rec in self:
            partner = rec.partner_id
            if not partner:
                rec.last_balance_checked_at = fields.Datetime.now()
                continue
            # Ask the provider for its burn-rate forecast (snapshot-based)
            if hasattr(partner, "_compute_burn_forecast"):
                partner._compute_burn_forecast()
                if partner.burn_rate_day > 0:
                    rec.burn_rate_day = partner.burn_rate_day
                rec.days_until_empty = partner.days_until_empty
                rec.projected_empty_date = partner.projected_empty_date
            elif rec.burn_rate_day and rec.last_balance:
                days = rec.last_balance / rec.burn_rate_day
                rec.days_until_empty = round(days, 1)
                rec.projected_empty_date = fields.Date.today() + timedelta(days=days)
            rec.last_balance_checked_at = fields.Datetime.now()

    @api.onchange("burn_rate_day")
    def _onchange_burn_rate_day(self):
        """When burn_rate_day changes, recompute days_until_empty and
        projected_empty_date from the current last_balance."""
        from datetime import timedelta
        for rec in self:
            if rec.burn_rate_day and rec.last_balance:
                days = rec.last_balance / rec.burn_rate_day
                rec.days_until_empty = round(days, 1)
                rec.projected_empty_date = fields.Date.today() + timedelta(days=days)
            else:
                rec.days_until_empty = False
                rec.projected_empty_date = False



    @api.depends("start_date", "renewal_frequency", "renewal_cycle")
    def _compute_next_renewal_date(self):
        """Compute next_renewal_date from start_date + frequency + cycle.
        Recomputes whenever frequency/cycle/start_date change."""
        for rec in self:
            if rec.start_date:
                freq_map = {
                    "monthly": relativedelta(months=rec.renewal_cycle),
                    "quarterly": relativedelta(months=3 * rec.renewal_cycle),
                    "yearly": relativedelta(years=rec.renewal_cycle),
                    "custom": None,
                }
                delta = freq_map.get(rec.renewal_frequency)
                if delta:
                    rec.next_renewal_date = rec.start_date + delta

    @api.onchange("renewal_frequency", "renewal_cycle", "start_date")
    def _onchange_renewal_frequency(self):
        """When renewal frequency/cycle/start changes, set next renewal from
        the frequency (next_renewal_date is a stored compute — assign directly
        so the form reflects it immediately)."""
        for rec in self:
            if not rec.start_date or not rec.renewal_frequency:
                continue
            freq_map = {
                "monthly": relativedelta(months=rec.renewal_cycle or 1),
                "quarterly": relativedelta(months=3 * (rec.renewal_cycle or 1)),
                "yearly": relativedelta(years=rec.renewal_cycle or 1),
                "custom": None,
            }
            delta = freq_map.get(rec.renewal_frequency)
            if delta:
                rec.next_renewal_date = rec.start_date + delta

    @api.depends("next_renewal_date")
    def _compute_days_until_renewal(self):
        today = date.today()
        for rec in self:
            if rec.next_renewal_date and rec.state == "active":
                rec.days_until_renewal = (rec.next_renewal_date - today).days
            else:
                rec.days_until_renewal = 0

    @api.depends("next_renewal_date", "state", "active", "credential_ids", "credential_ids.expiry_date", "credential_ids.rotation_age")
    def _compute_kanban_state(self):
        today = date.today()
        for rec in self:
            if rec.state != "active" or not rec.active:
                rec.kanban_state = "inactive"
                continue
            # Check renewal status
            if rec.next_renewal_date and rec.next_renewal_date < today:
                rec.kanban_state = "critical"
                continue
            # Check credential health: any expired credentials → critical
            expired_creds = rec.credential_ids.filtered(
                lambda c: c.expiry_date and c.expiry_date < today
            )
            if expired_creds:
                rec.kanban_state = "critical"
                continue
            # Check renewal warning
            if rec.next_renewal_date and (rec.next_renewal_date - today).days <= rec.notify_days_before:
                rec.kanban_state = "warning"
                continue
            # Check credential health: any expiring within notify_days_before
            expiring_creds = rec.credential_ids.filtered(
                lambda c: c.expiry_date and 0 <= (c.expiry_date - today).days <= rec.notify_days_before
            )
            if expiring_creds:
                rec.kanban_state = "warning"
                continue
            rec.kanban_state = "ok"

    @api.depends("credential_ids")
    def _compute_credential_count(self):
        for rec in self:
            rec.credential_count = len(rec.credential_ids)

    @api.depends("invoice_ids")
    def _compute_invoice_count(self):
        for rec in self:
            rec.invoice_count = len(rec.invoice_ids)

    # --- Actions ---

    def action_view_invoices(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Linked Invoices"),
            "res_model": "account.move",
            "view_mode": "list,form",
            "domain": [("id", "in", self.invoice_ids.ids)],
            "context": {"create": False},
        }

    def action_view_credentials(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Credentials"),
            "res_model": "keykeep.credential",
            "view_mode": "list,form",
            "domain": [("subscription_id", "=", self.id)],
        }

    def action_fetch_logo(self):
        """Auto-fetch logo via web_fetch_logo (logo.dev -> icon.horse ->
        Google favicon -> HTML scraping) based on URL domain."""
        self.ensure_one()
        if not self.url:
            raise ValidationError(_("Set a URL first to auto-fetch the logo."))
        try:
            from odoo.addons.web_fetch_logo.models.logo_fetcher import fetch_logo_b64
        except ImportError:
            raise ValidationError(
                _("The web_fetch_logo module is not installed."))
        logo_b64 = fetch_logo_b64(self.url)
        if not logo_b64:
            raise ValidationError(
                _("Could not fetch logo from %s. Try uploading manually.") % self.url)
        self.write({"logo": logo_b64})

    # --- Cron: Update renewal dates ---

    @api.model
    def _cron_update_renewal_dates(self):
        """Daily cron: advance next_renewal_date for auto-renew subscriptions
        where the date has passed.

        Returns the cron_tick result contract: one `updated` object row per
        subscription that actually moved, so a run that advanced nothing is
        distinguishable from one that advanced twelve.
        """
        today = date.today()
        subs = self.search([("auto_renew", "=", True), ("next_renewal_date", "<=", today), ("state", "=", "active")])
        objects = []
        for sub in subs:
            freq_map = {
                "monthly": relativedelta(months=sub.renewal_cycle),
                "quarterly": relativedelta(months=3 * sub.renewal_cycle),
                "yearly": relativedelta(years=sub.renewal_cycle),
                "custom": None,
            }
            delta = freq_map.get(sub.renewal_frequency)
            if delta:
                # Read the old date before mutating — the detail carries both.
                before = sub.next_renewal_date
                sub.next_renewal_date = before + delta
                objects.append({
                    "model": "keykeep.subscription",
                    "id": sub.id,
                    "role": "updated",
                    "detail": f"{before} → {sub.next_renewal_date}",
                })
        _logger.info("Keykeep: Updated renewal dates for %d subscriptions.", len(objects))
        return {
            "result": {
                "count": len(objects),
                "summary": f"{len(objects)} renewal date(s) advanced",
            },
            "objects": objects,
        }

    # --- Cron: Send notifications ---

    def _renewal_reminder_already_sent(self, notify_date):
        """Has a renewal reminder for this renewal already been posted?

        The cron must be idempotent: it is retried by the scheduler (a slow
        run is retried, a crashed worker is restarted, a manual trigger can
        be fired) and a non-idempotent reminder turns every retry into a new
        message. Once, a single reminder loop produced 34 840 messages on
        these subscriptions — 33 592 of them exact duplicates — because
        nothing stopped it from re-posting the same reminder.

        The marker is the RENEWAL DATE, because that is what the message
        body contains (`... is due for renewal on 2026-11-23`). Matching on
        the notify date instead would never find the message it is looking
        for — the notify date is not in the body.

        The reminder for 2026-11-23 is due on 2026-11-09 and must be posted
        exactly once for that renewal, however many times the cron runs.
        """
        self.ensure_one()
        if not self.next_renewal_date:
            return False
        # The body is HTML: `Renewal Reminder</strong>: <name>` — the tag sits
        # between the label and the name, so a single contiguous marker never
        # matches. `ilike` terms are ANDed, so matching label and renewal date
        # as SEPARATE terms is both correct and resistant to markup changes.
        return bool(self.env["mail.message"].sudo().search_count([
            ("model", "=", self._name),
            ("res_id", "=", self.id),
            ("body", "ilike", "Renewal Reminder"),
            ("body", "ilike", fields.Date.to_string(self.next_renewal_date)),
        ]))

    def _credential_notice_already_sent(self, cred, kind, period=None):
        """Has a credential notice of `kind` for `cred` already been posted?

        Same idempotency argument as `_renewal_reminder_already_sent`: the
        crons are retried by the scheduler, and without this check every
        retry posts the notice again.

        `period` narrows the check to a window (the rotation warning uses
        the month), because "not rotated for 200 days" stays true forever
        and would otherwise be reported once and never again.
        """
        self.ensure_one()
        marker = "%s: '%s'" % (kind, cred.name or "")
        domain = [
            ("model", "=", self._name),
            ("res_id", "=", self.id),
            ("body", "ilike", marker),
        ]
        if period:
            domain.append(("body", "ilike", period))
        return bool(
            self.env["mail.message"].sudo().search_count(domain))

    @api.model
    def _cron_send_renewal_notifications(self):
        """Daily cron: notify responsible users about upcoming renewals.

        Idempotent per (subscription, renewal date) — see
        `_renewal_reminder_already_sent`. A reminder that has already been
        posted for this renewal is never posted again, so a retried or
        re-triggered run cannot flood the chatter.

        Returns the cron_tick result contract. The reminder posts in the
        chatter and changes nothing on the subscription, so each row is
        `role='read'` with the recipient in `detail` (design D1).
        """
        today = date.today()
        subs = self.search([
            ("state", "=", "active"),
            ("next_renewal_date", "!=", False),
            ("responsible_id", "!=", False),
        ])
        sent = 0
        objects = []
        for sub in subs:
            if not sub.notify_days_before:
                continue
            notify_date = sub.next_renewal_date - timedelta(days=sub.notify_days_before)
            if notify_date != today:
                continue
            if sub._renewal_reminder_already_sent(notify_date):
                continue
            body = Markup(
                "<p>⏰ <strong>Renewal Reminder</strong>: %(name)s is due for "
                "renewal on %(date)s.<br/>Cost: %(amount)s %(currency)s</p>"
            ) % {
                "name": escape(sub.name),
                "date": fields.Date.to_string(sub.next_renewal_date),
                "amount": sub.cost_amount,
                "currency": escape(sub.currency_id.name or ""),
            }
            sub.message_post(
                body=body,
                partner_ids=sub.responsible_id.partner_id.ids,
                message_type="comment",
                subtype_xmlid="mail.mt_note",
            )
            sent += 1
            objects.append({
                "model": "keykeep.subscription",
                "id": sub.id,
                "role": "read",
                "detail": "renewal reminder sent to %s"
                          % (sub.responsible_id.name or ""),
            })
        _logger.info(
            "Keykeep: Sent %d renewal reminders (of %d candidates).",
            sent, len(subs))
        return {
            "result": {
                "count": sent,
                "summary": "%d renewal reminder(s) sent" % sent,
            },
            "objects": objects,
        }

    # --- Cron: Credential expiry warnings ---

    @api.model
    def _cron_check_credential_expiry(self):
        """Daily cron: warn about credentials expiring within 30, 14, or 7 days.

        Returns the cron_tick result contract: `count` is the number of
        warnings posted, one `read` row per credential with the days left.
        """
        today = date.today()
        thresholds = [30, 14, 7]
        creds = self.env["keykeep.credential"].search([
            ("expiry_date", "!=", False),
            ("renewal_reminder", "=", True),
        ])
        sent = 0
        objects = []
        for cred in creds:
            days_left = (cred.expiry_date - today).days
            if days_left not in thresholds:
                continue
            sub = cred.subscription_id
            # A credential without a subscription has nowhere to post; the
            # old code called message_post() on an empty recordset, which
            # raises and aborts the whole cron for every later credential.
            if not sub:
                continue
            if sub._credential_notice_already_sent(cred, "Credential Expiry"):
                continue
            sub.message_post(
                body=Markup(
                    "<p>⚠️ <strong>Credential Expiry</strong>: '%(cred)s' "
                    "(%(type)s) for %(sub)s expires in %(days)d days on "
                    "%(date)s.</p>"
                ) % {
                    "cred": escape(cred.name),
                    "type": escape(dict(cred._fields["credential_type"].selection).get(cred.credential_type) or ""),
                    "sub": escape(sub.name),
                    "days": days_left,
                    "date": fields.Date.to_string(cred.expiry_date),
                },
                partner_ids=sub.responsible_id.partner_id.ids,
                message_type="comment",
                subtype_xmlid="mail.mt_note",
            )
            sent += 1
            objects.append({
                "model": "keykeep.credential",
                "id": cred.id,
                "role": "read",
                "detail": "expires in %d day(s) on %s"
                          % (days_left, fields.Date.to_string(cred.expiry_date)),
            })
        _logger.info(
            "Keykeep: Sent %d credential expiry warnings.", sent)
        return {
            "result": {
                "count": sent,
                "summary": "%d credential expiry warning(s) sent" % sent,
            },
            "objects": objects,
        }

    # --- Cron: Credential rotation health ---

    @api.model
    def _cron_check_credential_rotation(self):
        """Daily cron: warn about credentials not rotated for >90 days.

        Idempotent per (credential, month): a credential that has been stale
        for 200 days must not produce a new message every single day.

        Returns the cron_tick result contract: `count` is the number of
        rotation warnings posted, one `read` row per credential.
        """
        today = date.today()
        creds = self.env["keykeep.credential"].search([])
        sent = 0
        objects = []
        for cred in creds:
            if not cred.rotation_age or cred.rotation_age <= 90:
                continue
            sub = cred.subscription_id
            if not sub:
                continue
            if sub._credential_notice_already_sent(
                    cred, "Rotation Needed", period=today.strftime("%Y-%m")):
                continue
            sub.message_post(
                body=Markup(
                    "<p>🔄 <strong>Rotation Needed</strong>: '%(cred)s' "
                    "(%(type)s) for %(sub)s has not been rotated for "
                    "%(days)d days.</p>"
                ) % {
                    "cred": escape(cred.name),
                    "type": escape(dict(cred._fields["credential_type"].selection).get(cred.credential_type) or ""),
                    "sub": escape(sub.name),
                    "days": cred.rotation_age,
                },
                partner_ids=sub.responsible_id.partner_id.ids,
                message_type="comment",
                subtype_xmlid="mail.mt_note",
            )
            sent += 1
            objects.append({
                "model": "keykeep.credential",
                "id": cred.id,
                "role": "read",
                "detail": "not rotated for %d day(s)" % cred.rotation_age,
            })
        _logger.info(
            "Keykeep: Sent %d credential rotation warnings.", sent)
        return {
            "result": {
                "count": sent,
                "summary": "%d credential rotation warning(s) sent" % sent,
            },
            "objects": objects,
        }

    # --- Cron: Access log cleanup ---

    @api.model
    def _cron_cleanup_access_logs(self):
        """Daily cron: delete access log entries older than retention period.

        Returns the cron_tick result contract with `count` = rows deleted and
        no object rows: the rows are gone, so a row pointing at one would be
        a dead link (design D2). A disabled cleanup reports `count = 0` with
        a summary saying so — not `None` (design D3).
        """
        retention_days = int(
            self.env["ir.config_parameter"].sudo().get_param(
                "keykeep.access_log_retention_days", "730"
            )
        )
        if retention_days <= 0:
            _logger.info("Keykeep: Access log cleanup disabled (retention 0).")
            return {
                "result": {
                    "count": 0,
                    "summary": "cleanup disabled (retention 0)",
                },
            }
        cutoff = fields.Datetime.now() - timedelta(days=retention_days)
        logs = self.env["keykeep.credential.access.log"].search([
            ("accessed_at", "<", cutoff),
        ])
        count = len(logs)
        logs.unlink()
        _logger.info("Keykeep: Cleaned up %d access log entries older than %d days.", count, retention_days)
        return {
            "result": {
                "count": count,
                "summary": (
                    f"{count} access log row(s) older than "
                    f"{retention_days} days deleted"
                ),
            },
        }

    # --- Constraints ---

    @api.constrains("renewal_frequency", "renewal_cycle")
    def _check_renewal_cycle(self):
        for rec in self:
            if rec.renewal_frequency == "custom" and rec.renewal_cycle <= 0:
                raise ValidationError(_("Renewal cycle must be positive."))


    # ── Add API key / Add Credential (same as on the provider form) ─

    def action_add_api_key(self):
        """Open the wizard to register a provider API key in Keykeep."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'bifrost.provider.api.key.wizard',
            'name': 'Add Provider API Key',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_provider_id': self.partner_id.id},
        }

    def action_add_credential(self):
        """Open the wizard to register login credentials / email-link."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'bifrost.provider.credential.wizard',
            'name': 'Add Provider Credential',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_provider_id': self.partner_id.id},
        }
