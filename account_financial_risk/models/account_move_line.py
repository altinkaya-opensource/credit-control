# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from collections import defaultdict

from odoo import _, api, fields, models
from odoo.tools.misc import format_date


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    risk_currency_id = fields.Many2one(
        related="partner_id.risk_currency_id", compute_sudo=False
    )
    risk_date = fields.Date(
        string="Risk date",
        compute="_compute_risk_date",
        help="The entry date is used when the journal item has no due date.",
    )
    # Keep conversions unrounded until the list total, as in the partner's read_group.
    risk_residual = fields.Float(
        string="Risk contribution", compute="_compute_risk_residual"
    )
    risk_source_documents = fields.Text(
        string="Linked invoices and credit notes (due date)",
        compute="_compute_risk_source_documents",
    )

    @api.depends("date", "date_maturity")
    def _compute_risk_date(self):
        """Mirror the risk domain's fallback for entries with no maturity."""
        for line in self:
            line.risk_date = line.date_maturity or line.date

    @api.depends(
        "risk_currency_id",
        "parent_state",
        "account_id",
        "currency_id",
        "amount_residual",
        "amount_residual_currency",
    )
    def _compute_risk_residual(self):
        """Apply the partner's currency choice to each signed residual."""
        for line in self:
            if not line.partner_id or not line.currency_id or not line.account_id:
                line.risk_residual = 0.0
                continue
            if line.parent_state in ("draft", "proforma", "proforma2"):
                line.risk_residual = line.partner_id._company_amount_in_risk_currency(
                    line.amount_residual, line.company_id
                )
                continue
            line.risk_residual = line.partner_id._get_amount_in_risk_currency(
                {
                    "currency_id": line.currency_id.ids,
                    "amount_residual": line.amount_residual,
                    "amount_residual_currency": line.amount_residual_currency,
                },
                line.account_id,
            )

    def _risk_neutral_ids(self):
        """Hide only exact zeros and explicit, one-to-one offsetting reversals."""
        by_move = defaultdict(list)
        neutral = set()
        for line in self:
            if not line.risk_residual:
                neutral.add(line.id)
            elif line.move_id.move_type == "entry":
                by_move[line.move_id].append(line)
        for line in self:
            if line.id in neutral:
                continue
            for original in by_move.get(line.move_id.reversed_entry_id, ()):
                if (
                    original.id not in neutral
                    and original.account_id == line.account_id
                    and original.currency_id == line.currency_id
                    and original.risk_residual == -line.risk_residual
                ):
                    neutral.update((original.id, line.id))
                    break
        return list(neutral)

    def _risk_transfer_sources(self):
        """Follow the other half of a carry-forward to its actual reconciliations."""
        self.ensure_one()
        moves = self.move_id.reversed_entry_id or self.move_id.reversal_move_id
        peers = moves.line_ids.filtered(
            lambda line: line.parent_state == "posted"
            and line.partner_id == self.partner_id
            and line.account_id == self.account_id
            and line.currency_id == self.currency_id
        )
        # A reconciliation can reduce the TRY balance without touching the USD.
        in_currency = self.currency_id == self.risk_currency_id
        if (self.amount_currency or self.balance) > 0:
            amount_field = "credit_amount_currency" if in_currency else "amount"
            sources = peers.matched_debit_ids.filtered(amount_field).debit_move_id
        else:
            amount_field = "debit_amount_currency" if in_currency else "amount"
            sources = peers.matched_credit_ids.filtered(amount_field).credit_move_id
        # A single closing entry can reopen several instalments with distinct dates.
        siblings = self.move_id.line_ids.filtered(
            lambda line: line.account_id == self.account_id
            and line.partner_id == self.partner_id
            and line.currency_id == self.currency_id
        )
        if self.date_maturity and len(siblings) > 1:
            sources = sources.filtered(
                lambda line: line.risk_date == self.date_maturity
            )
        return sources.filtered(lambda line: line.partner_id == self.partner_id)

    def _risk_invoice_lines(self):
        """Resolve direct terms and chained ADVRs without guessing from references."""
        self.ensure_one()
        terms = visited = self.browse()
        pending = self
        while pending:
            visited |= pending
            terms |= pending.filtered(lambda line: line.move_id.is_sale_document())
            transfers = pending.filtered(
                lambda line: line.move_id.move_type == "entry"
                and line.journal_id.code == "ADVR"
            )
            pending = self.browse()
            for transfer in transfers:
                pending |= transfer._risk_transfer_sources()
            pending -= visited
        return terms

    @api.depends_context("lang")
    @api.depends(
        "move_id.name",
        "move_id.invoice_origin",
        "risk_date",
        "matched_debit_ids",
        "matched_credit_ids",
    )
    def _compute_risk_source_documents(self):
        """Show the original term dates even when a transfer has no maturity."""
        for line in self:
            documents = []
            for term in line._risk_invoice_lines():
                move = term.move_id
                name = move.name
                if not name or name == "/":
                    name = _("Draft #%s", move.id)
                    if move.invoice_origin:
                        name = f"{name} · {move.invoice_origin}"
                documents.append(f"{name} ({format_date(self.env, term.risk_date)})")
            line.risk_source_documents = ", ".join(documents) or False

    def action_open_risk_invoices(self):
        """Open the linked document or all invoices behind a combined transfer."""
        self.ensure_one()
        return self._risk_invoice_lines().move_id._risk_invoice_action()
