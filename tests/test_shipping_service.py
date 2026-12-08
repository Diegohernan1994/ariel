import tempfile
import unittest

from orders_service import OrdersService
from shipping_service import (
    classify_ar_zone,
    consolidate_cart_parcel,
    is_cordoba_capital_zip,
    quote_shipping_options,
)


class ShippingServiceTests(unittest.TestCase):
    def test_zone_and_cordoba_capital(self):
        self.assertTrue(is_cordoba_capital_zip("5000"))
        self.assertTrue(is_cordoba_capital_zip("5016"))
        self.assertFalse(is_cordoba_capital_zip("1425"))
        self.assertEqual(classify_ar_zone("5000"), 1)
        self.assertEqual(classify_ar_zone("1425"), 2)
        self.assertEqual(classify_ar_zone("9410"), 3)

    def test_parcel_consolidation_and_quotes(self):
        catalog = [
            {"id": "almohada-soft", "categoria": "Almohadas Viscoelásticas", "precio": 29900},
            {"id": "pack-cama-lista", "categoria": "Combos / Packs Ahorro", "precio": 139000},
        ]
        parcel = consolidate_cart_parcel([{"id": "almohada-soft", "qty": 1}], catalog)
        self.assertGreater(parcel["billableKg"], 1.0)

        # Córdoba Capital prioriza PedidosYa primero y luego Correo Argentino
        q_cba = quote_shipping_options({}, "5000", [{"id": "almohada-soft", "qty": 1}], catalog)
        ids_cba = [o["id"] for o in q_cba["options"]]
        self.assertEqual(ids_cba, ["pedidosya-cordoba", "correo-domicilio", "correo-sucursal"])
        self.assertFalse(q_cba["freeShippingApplied"])

        # Buenos Aires NO muestra PedidosYa
        q_ba = quote_shipping_options({}, "1425", [{"id": "almohada-soft", "qty": 1}], catalog)
        ids_ba = [o["id"] for o in q_ba["options"]]
        self.assertEqual(ids_ba, ["correo-domicilio", "correo-sucursal"])

        # Compra >= 120000 aplica envio gratis
        q_free = quote_shipping_options({}, "9410", [{"id": "pack-cama-lista", "qty": 1}], catalog)
        self.assertTrue(q_free["freeShippingApplied"])
        self.assertTrue(all(o["price"] == 0 for o in q_free["options"]))

    def test_create_order_uses_server_shipping_quote(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = OrdersService(tmp, public_panel_url="https://ariel.gdtwo.com")
            catalog = [{"id": "almohada-soft", "nombre": "Almohada Soft", "categoria": "Almohadas Viscoelásticas", "precio": 29900, "stock": True}]
            res = svc.create_order(
                {
                    "customerName": "Ana",
                    "customerPhone": "351 555 0000",
                    "shippingCity": "CABA",
                    "shippingAddress": "Cabildo 2000",
                    "shippingZip": "1425",
                    "shippingMethodId": "correo-sucursal",
                    "shippingCost": 1,  # intento de manipular costo desde cliente
                    "paymentMethod": "mercadopago",
                    "items": [{"id": "almohada-soft", "qty": 1}],
                },
                catalog,
                {"transferDiscountPercent": 15, "freeShippingThreshold": 120000},
            )
            # Servidor recalcula el envío real a sucursal Zona 2 (<= 5 kg: 16800)
            self.assertGreater(res["order"]["shippingCost"], 10000)
            self.assertEqual(res["order"]["total"], 29900 + res["order"]["shippingCost"])


if __name__ == "__main__":
    unittest.main()
