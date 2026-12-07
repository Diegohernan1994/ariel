import hashlib
import hmac
import json
import os
import tempfile
import unittest

from orders_service import (
    OrdersService,
    map_17track_status,
    normalize_ar_whatsapp_phone,
    verify_17track_signature,
    verify_mp_signature,
)


class OrdersServiceTests(unittest.TestCase):
    def test_phone_normalization(self):
        self.assertEqual(normalize_ar_whatsapp_phone("+54 9 351 555-0192"), "5493515550192")
        self.assertEqual(normalize_ar_whatsapp_phone("3515550192"), "5493515550192")
        self.assertEqual(normalize_ar_whatsapp_phone("0351 555 0192"), "5493515550192")

    def test_mp_and_17track_signatures(self):
        secret = "test_secret_123"
        manifest = "id:998877;request-id:req-1;ts:1700000000;"
        sig = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
        self.assertTrue(verify_mp_signature(f"ts=1700000000,v1={sig}", "req-1", "998877", secret))
        self.assertFalse(verify_mp_signature("ts=1700000000,v1=bad", "req-1", "998877", secret))

        body = b'{"data":{"number":"000123"}}'
        t17_sig = hashlib.sha256((body.decode() + "/" + secret).encode()).hexdigest()
        self.assertTrue(verify_17track_signature(body, t17_sig, secret))
        self.assertFalse(verify_17track_signature(body, "wrong", secret))
        self.assertEqual(map_17track_status("OutForDelivery"), "near_delivery")
        self.assertEqual(map_17track_status("Delivered"), "delivered")

    def test_four_account_rotation_and_lifecycle(self):
        tg_messages = []
        with tempfile.TemporaryDirectory() as tmp:
            svc = OrdersService(tmp, public_panel_url="https://ariel.gdtwo.com", telegram_notifier=tg_messages.append)
            # Desactivar mp_2 para verificar que salta 1 -> 3 -> 4 -> 1
            svc.toggle_mp_account("mp_2", False)
            chosen = [svc.select_next_mp_account()["id"] for _ in range(4)]
            self.assertEqual(chosen, ["mp_1", "mp_3", "mp_4", "mp_1"])

            catalog = [{"id": "almohada-soft", "nombre": "Almohada Soft", "precio": 30000, "stock": True}]
            cfg = {"transferDiscountPercent": 15, "freeShippingThreshold": 120000}

            res = svc.create_order(
                {
                    "customerName": "Laura",
                    "customerPhone": "351 555 1234",
                    "shippingCity": "Córdoba",
                    "shippingAddress": "Av Colón 100",
                    "shippingMethod": "Correo Argentino",
                    "shippingCost": 5000,
                    "paymentMethod": "transferencia",
                    "items": [{"id": "almohada-soft", "qty": 2}],
                },
                catalog,
                cfg,
            )
            order = res["order"]
            self.assertEqual(order["orderNumber"], "MW-1001")
            # 60000 - 15% (9000) + 5000 = 56000
            self.assertEqual(order["total"], 56000)
            self.assertEqual(order["status"], "pending_transfer")

            paid = svc.confirm_payment("MW-1001", source="test")
            self.assertEqual(paid["status"], "paid")

            shipped = svc.attach_tracking("MW-1001", "Correo Argentino", tracking_code="AR123456789")
            self.assertEqual(shipped["status"], "shipped")

            # Simular webhook 17TRACK: OutForDelivery y luego Delivered (y verificar no duplicación)
            wh_near = json.dumps({
                "data": {
                    "number": "AR123456789",
                    "track_info": {
                        "latest_status": {"status": "OutForDelivery"},
                        "latest_event": {"description": "En poder del cartero"},
                    },
                }
            }).encode("utf-8")
            r1 = svc.handle_17track_webhook({}, wh_near)
            self.assertEqual(r1["statusApplied"], "near_delivery")

            wh_deliv = json.dumps({
                "data": {
                    "number": "AR123456789",
                    "track_info": {
                        "latest_status": {"status": "Delivered"},
                        "latest_event": {"description": "Entregado a titular"},
                    },
                }
            }).encode("utf-8")
            r2 = svc.handle_17track_webhook({}, wh_deliv)
            self.assertEqual(r2["statusApplied"], "delivered")
            count_before = len(tg_messages)
            svc.handle_17track_webhook({}, wh_deliv)
            self.assertEqual(len(tg_messages), count_before)

            # Probar Contrareembolso: solo seña de envío hoy, saldo de productos al recibir
            cod_res = svc.create_order(
                {
                    "customerName": "Sofía",
                    "customerPhone": "351 444 9999",
                    "shippingCity": "Rosario",
                    "shippingAddress": "Bv Oroño 500",
                    "shippingMethod": "Correo Argentino",
                    "shippingCost": 9500,
                    "paymentMethod": "contrareembolso",
                    "items": [{"id": "almohada-soft", "qty": 1}],
                },
                catalog,
                cfg,
            )
            self.assertEqual(cod_res["order"]["depositAmount"], 9500)
            self.assertEqual(cod_res["order"]["codBalance"], 30000)
            self.assertEqual(cod_res["order"]["mpAccountId"], "mp_3")


if __name__ == "__main__":
    unittest.main()
