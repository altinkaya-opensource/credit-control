# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import timedelta

from odoo import Command, fields
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSaleRiskLines(TransactionCase):
    def test_partial_invoice_and_risk_currency(self):
        """Only the uninvoiced portion contributes, in the commercial partner's currency."""
        currency = self.env["res.currency"].create(
            {"name": "XRS", "symbol": "XRS", "rounding": 0.0001}
        )
        self.env["res.currency.rate"].create(
            {
                "name": fields.Date.today() - timedelta(days=1),
                "currency_id": currency.id,
                "rate": 0.5,
            }
        )
        partner = self.env["res.partner"].create(
            {
                "name": "Sale risk customer",
                "credit_currency": "manual",
                "manual_credit_currency_id": currency.id,
            }
        )
        product = self.env["product.product"].create(
            {
                "name": "Risk test service",
                "type": "service",
                "invoice_policy": "order",
                "taxes_id": [Command.clear()],
            }
        )
        prices = self.env["product.pricelist"].create(
            {"name": "Risk prices", "currency_id": self.env.company.currency_id.id}
        )
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "pricelist_id": prices.id,
                "state": "sale",
                "order_line": [
                    Command.create(
                        {
                            "product_id": product.id,
                            "product_uom_qty": qty,
                            "price_unit": 100,
                            "tax_id": [Command.clear()],
                        }
                    )
                    for qty in (3, 1)
                ],
            }
        )
        partial, unbilled = order.order_line
        invoice = self.env["account.move"].create(
            {
                "move_type": "out_invoice",
                "partner_id": partner.id,
                "invoice_line_ids": [
                    Command.create(partial._prepare_invoice_line(quantity=1))
                ],
            }
        )
        action = partner.with_context(
            open_risk_field="risk_sale_order"
        ).open_risk_pivot_info()
        self.assertEqual(action["view_mode"], "tree,form")
        self.assertTrue(action["context"]["search_default_net_risk"])
        lines = self.env[action["res_model"]].search(action["domain"])
        self.assertEqual(lines, order.order_line)
        self.assertEqual(partial.risk_residual, 100)
        self.assertEqual(unbilled.risk_residual, 50)
        self.assertEqual(sum(lines.mapped("risk_residual")), partner.risk_sale_order)
        self.assertEqual(partial.action_open_risk_invoices()["res_id"], invoice.id)
        self.assertFalse(unbilled.risk_invoice_ids)
