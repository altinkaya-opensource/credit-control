# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import timedelta

from odoo import Command, fields
from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, new_test_user, tagged
from odoo.tools.misc import format_date


@tagged("post_install", "-at_install")
class TestOverdueRisk(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.date = fields.Date.today() - timedelta(days=10)
        cls.env.company.invoice_unpaid_margin = 0
        cls.receivable = cls.env["account.account"].create(
            {
                "name": "Risk receivable",
                "code": "RISKR",
                "account_type": "asset_receivable",
                "reconcile": True,
            }
        )
        cls.income = cls.env["account.account"].create(
            {"name": "Risk income", "code": "RISKI", "account_type": "income"}
        )
        cls.partner = cls.env["res.partner"].create(
            {
                "name": "Overdue risk test",
                "property_account_receivable_id": cls.receivable.id,
            }
        )
        journal = cls.env["account.journal"]
        cls.journal = journal.search(
            [("code", "=", "ADVR")], limit=1
        ) or journal.create(
            {"name": "Carry forward", "code": "ADVR", "type": "general"}
        )

    def _entry(self, balance, **values):
        """Post an entry and return its receivable item."""
        move = self.env["account.move"].create(
            {
                "journal_id": self.journal.id,
                "date": self.date,
                "line_ids": [
                    Command.create(
                        {
                            "account_id": self.receivable.id,
                            "partner_id": self.partner.id,
                            "balance": balance,
                            **values,
                        }
                    ),
                    Command.create({"account_id": self.income.id, "balance": -balance}),
                ],
            }
        )
        move.action_post()
        return move.line_ids.filtered(lambda line: line.account_id == self.receivable)

    def _reverse(self, entry):
        """Reopen a balance without reconciling the two halves of the transfer."""
        reversal = entry.move_id._reverse_moves([{"date": self.date}])
        reversal.action_post()
        return reversal.line_ids.filtered(
            lambda line: line.account_id == self.receivable
        )

    def _invoice(self, amount, days=0, draft=False, **values):
        """Create a source document with a known payment-term maturity."""
        move = self.env["account.move"].create(
            {
                "move_type": "out_invoice" if amount > 0 else "out_refund",
                "partner_id": self.partner.id,
                "invoice_date": self.date,
                "invoice_payment_term_id": False,
                "invoice_date_due": self.date + timedelta(days=days),
                **values,
                "invoice_line_ids": [
                    Command.create(
                        {
                            "name": "Risk item",
                            "price_unit": abs(amount),
                            "tax_ids": [Command.clear()],
                            "account_id": self.income.id,
                        }
                    )
                ],
            }
        )
        # Synthetic tax-free lines do not meet local e-invoicing rules.
        if not draft:
            move.with_context(check_exception=False)._post()
        return move.line_ids.filtered(lambda line: line.account_id == self.receivable)

    def _action(self, field="risk_invoice_unpaid"):
        return self.partner.with_context(open_risk_field=field).open_risk_pivot_info()

    def test_currency_and_neutral_items(self):
        currency = self.env["res.currency"].create(
            {"name": "XRF", "symbol": "XRF", "rounding": 0.0001}
        )
        self.partner.write(
            {"credit_currency": "manual", "manual_credit_currency_id": currency.id}
        )
        debit = self._entry(100, currency_id=currency.id, amount_currency=10.0001)
        credit = self._entry(-50, currency_id=currency.id, amount_currency=-5)
        zero = self._entry(-1, currency_id=currency.id, amount_currency=0)
        pair = self._entry(50, currency_id=currency.id, amount_currency=5)
        reverse = self._reverse(pair)
        future = self._entry(20, date_maturity=fields.Date.today())
        action = self._action()
        self.assertEqual(action["view_mode"], "tree,form")
        self.assertTrue(action["context"]["search_default_net_risk"])
        all_lines = self.env["account.move.line"].search(action["domain"])
        self.assertNotIn(future, all_lines)
        neutral = all_lines.browse(action["context"]["risk_neutral_ids"])
        self.assertEqual(neutral, zero | pair | reverse)
        self.assertEqual(all_lines - neutral, debit | credit)
        self.assertAlmostEqual(sum(all_lines.mapped("risk_residual")), 5.0001)
        self.assertAlmostEqual(self.partner.risk_invoice_unpaid, 5.0001)
        self.assertFalse(credit.risk_source_documents)
        self.assertEqual(debit.risk_date, debit.date)
        self.partner.manual_credit_currency_id = self.env.company.currency_id
        self.assertEqual(sum(all_lines.mapped("risk_residual")), 49)
        self.assertNotIn(zero.id, all_lines._risk_neutral_ids())

    def test_combined_transfer_and_direct_invoice(self):
        first = self._invoice(10)
        second = self._invoice(20, days=15)
        self.assertEqual(first.action_open_risk_invoices()["res_id"], first.move_id.id)
        closing = self._entry(-30)
        transfer = self._reverse(closing)
        (first | second | closing).reconcile()
        self.assertEqual(transfer._risk_invoice_lines(), first | second)
        self.assertIn(
            format_date(self.env, second.date_maturity), transfer.risk_source_documents
        )
        action = transfer.action_open_risk_invoices()
        self.assertEqual(
            self.env["account.move"].search(action["domain"]), (first | second).move_id
        )
        self.assertEqual(transfer.risk_residual, 30)

    def test_split_transfer_keeps_each_maturity_separate(self):
        first = self._invoice(10)
        later = self._invoice(20, days=15)
        closing = self._entry(-30)
        (first | later | closing).reconcile()
        lines = [
            Command.create(
                {
                    "account_id": self.receivable.id,
                    "partner_id": self.partner.id,
                    "date_maturity": term.date_maturity,
                    "balance": -term.balance,
                }
            )
            for term in first | later
        ]
        lines.append(Command.create({"account_id": self.income.id, "balance": 30}))
        reversal = closing.move_id._reverse_moves(
            [{"date": self.date, "line_ids": lines}]
        )
        reversal.action_post()
        overdue = self.env["account.move.line"].search(self._action()["domain"])
        self.assertEqual(overdue.risk_residual, 10)
        self.assertEqual(overdue._risk_invoice_lines(), first)

    def test_chained_credit_note(self):
        refund = self._invoice(-10)
        closing = self._entry(10)
        transfer = self._reverse(closing)
        (closing | refund).reconcile()
        next_closing = self._entry(10)
        reopened = self._reverse(next_closing)
        (next_closing | transfer).reconcile()
        self.assertEqual(
            reopened.action_open_risk_invoices()["res_id"], refund.move_id.id
        )
        self.assertEqual(reopened.risk_residual, -10)

    def test_original_side_and_unrelated_credit(self):
        """Only an explicit reversal can connect an open entry to an invoice."""
        refund = self._invoice(-15)
        original = self._entry(-15)
        closing = self._reverse(original)
        (closing | refund).reconcile()
        unrelated = self._entry(15, name=refund.move_id.name)
        self.assertEqual(original._risk_invoice_lines(), refund)
        self.assertFalse(unrelated.risk_source_documents)
        self.assertFalse((unrelated | original)._risk_neutral_ids())

    def test_not_yet_due_keeps_today_and_future_only(self):
        self._invoice(30)
        due_today = self._invoice(10, days=10)
        credit = self._invoice(-4, days=12)
        self._invoice(20, draft=True)
        action = self._action("risk_invoice_open")
        self.assertEqual(action["view_mode"], "tree,form")
        lines = self.env["account.move.line"].search(action["domain"])
        self.assertEqual(lines, due_today | credit)
        self.assertEqual(sum(lines.mapped("risk_residual")), 6)
        self.assertEqual(self.partner.risk_invoice_open, 6)
        self.assertEqual(
            credit.action_open_risk_invoices()["res_id"], credit.move_id.id
        )

    def test_draft_uses_company_residual_and_links_unnumbered_invoice(self):
        currency = self.env["res.currency"].create(
            {"name": "XRD", "symbol": "XRD", "rounding": 0.0001}
        )
        for day, rate in [(self.date, 0.1), (fields.Date.today(), 0.2)]:
            self.env["res.currency.rate"].create(
                {
                    "currency_id": currency.id,
                    "name": day - timedelta(days=1),
                    "rate": rate,
                }
            )
        self.partner.write(
            {"credit_currency": "manual", "manual_credit_currency_id": currency.id}
        )
        line = self._invoice(
            10, draft=True, currency_id=currency.id, invoice_origin="SO-test"
        )
        self._invoice(50)
        action = self._action("risk_invoice_draft")
        self.assertEqual(action["view_mode"], "tree,form")
        self.assertEqual(self.env["account.move.line"].search(action["domain"]), line)
        self.assertAlmostEqual(line.risk_residual, self.partner.risk_invoice_draft)
        self.assertNotEqual(line.risk_residual, line.amount_residual_currency)
        self.assertIn("SO-test", line.risk_source_documents)
        self.assertEqual(line.action_open_risk_invoices()["res_id"], line.move_id.id)

    def test_accounting_access(self):
        line = self._entry(15)
        reader = new_test_user(
            self.env,
            login="RiskRead42",
            context={"no_reset_password": True},
            groups="base.group_user,account.group_account_readonly,"
            "account_financial_risk.group_account_financial_risk_user",
        )
        other = new_test_user(
            self.env, login="RiskNone42", context={"no_reset_password": True}
        )
        self.partner = self.partner.with_user(reader)
        self.assertIn(
            line,
            self.env["account.move.line"]
            .with_user(reader)
            .search(self._action()["domain"]),
        )
        self.partner = self.partner.with_user(other)
        with self.assertRaises(AccessError):
            self._action()
        with self.assertRaises(AccessError):
            line.with_user(other).action_open_risk_invoices()
