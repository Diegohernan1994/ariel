import io
import os
import tempfile
import unittest
from PIL import Image

from customers_service import CustomersService
from orders_service import OrdersService


class CustomersServiceTests(unittest.TestCase):
    def test_register_login_profile_claims_and_delete(self):
        tg_alerts = []
        with tempfile.TemporaryDirectory() as tmp:
            orders = OrdersService(tmp, public_panel_url="https://ariel.gdtwo.com")
            custs = CustomersService(tmp, public_panel_url="https://ariel.gdtwo.com", telegram_notifier=tg_alerts.append)

            reg = custs.register({
                "email": "Laura@Ejemplo.com",
                "password": "secreto123",
                "fullName": "Laura Martínez",
                "phone": "351 555 1234",
                "city": "Córdoba",
                "address": "Av Colón 1450",
            })
            self.assertEqual(reg["customer"]["email"], "laura@ejemplo.com")
            token = reg["token"]
            self.assertIsNotNone(custs.get_customer_by_token(token))

            # Login con contraseña correcta e incorrecta
            with self.assertRaises(ValueError):
                custs.login("laura@ejemplo.com", "malaclave")
            log = custs.login("laura@ejemplo.com", "secreto123")
            self.assertEqual(log["customer"]["id"], reg["customer"]["id"])

            # Modificar datos personales
            upd = custs.update_profile(reg["customer"]["id"], {
                "fullName": "Laura M. Gómez",
                "dni": "35111222",
                "city": "Villa Carlos Paz",
            })
            self.assertEqual(upd["fullName"], "Laura M. Gómez")
            self.assertEqual(upd["dni"], "35111222")

            # Crear pedido y verificar que aparece en seguimiento del cliente
            catalog = [{"id": "almohada-soft", "nombre": "Almohada Soft", "precio": 29900, "stock": True}]
            orders.create_order(
                {
                    "customerName": "Laura M. Gómez",
                    "customerEmail": "laura@ejemplo.com",
                    "customerPhone": "351 555 1234",
                    "shippingCity": "Villa Carlos Paz",
                    "shippingAddress": "Av Colón 1450",
                    "shippingMethod": "Correo Argentino",
                    "paymentMethod": "mercadopago",
                    "items": [{"id": "almohada-soft", "qty": 1}],
                },
                catalog,
                {"transferDiscountPercent": 15, "freeShippingThreshold": 120000},
            )
            my_orders = custs.list_customer_orders(upd, orders)
            self.assertEqual(len(my_orders), 1)
            self.assertEqual(my_orders[0]["orderNumber"], "MW-1001")

            # Enviar reclamo con foto de producto fallado
            img_buf = io.BytesIO()
            Image.new("RGB", (800, 600), color=(200, 120, 140)).save(img_buf, format="JPEG")
            claim = custs.create_claim(
                upd,
                "MW-1001",
                "Producto con falla de fábrica",
                "La costura vino descocida en un borde",
                [("falla.jpg", img_buf.getvalue())],
            )
            self.assertEqual(len(claim["images"]), 1)
            self.assertTrue(claim["images"][0].startswith("https://ariel.gdtwo.com/api/public/claim-images/"))
            self.assertEqual(len(tg_alerts), 1)

            # Actualizar respuesta del dueño
            resolved = custs.update_claim(claim["id"], "resolved", "Enviamos reemplazo sin cargo")
            self.assertEqual(resolved["status"], "resolved")
            self.assertEqual(resolved["adminNote"], "Enviamos reemplazo sin cargo")

            # Eliminar cuenta requiere contraseña correcta
            with self.assertRaises(ValueError):
                custs.delete_account(upd["id"], "incorrecta")
            custs.delete_account(upd["id"], "secreto123")
            self.assertIsNone(custs.get_customer_by_token(token))


if __name__ == "__main__":
    unittest.main()
