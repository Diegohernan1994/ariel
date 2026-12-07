import io
import os
import tempfile
import unittest
import zipfile
from PIL import Image

from catalog_tools import (
    parse_ars_int,
    parse_bulk_csv_or_tsv,
    parse_bulk_xlsx,
    save_product_image,
    upsert_bulk_products,
)


class CatalogToolsTests(unittest.TestCase):
    def test_parse_ars_int(self):
        self.assertEqual(parse_ars_int("$34.900"), 34900)
        self.assertEqual(parse_ars_int("34.900,50"), 34900)
        self.assertEqual(parse_ars_int("49900"), 49900)
        self.assertEqual(parse_ars_int(29900), 29900)

    def test_save_product_image_converts_to_webp(self):
        buf = io.BytesIO()
        Image.new("RGB", (2000, 1200), color=(232, 75, 138)).save(buf, format="PNG")
        with tempfile.TemporaryDirectory() as tmp:
            res = save_product_image(tmp, "Foto Almohada.png", buf.getvalue(), public_base_url="https://ariel.gdtwo.com")
            self.assertTrue(res["filename"].endswith(".webp"))
            self.assertTrue(res["url"].startswith("https://ariel.gdtwo.com/api/public/product-images/"))
            saved_path = os.path.join(tmp, res["filename"])
            self.assertTrue(os.path.isfile(saved_path))
            with Image.open(saved_path) as out_img:
                self.assertLessEqual(max(out_img.size), 1400)

    def test_parse_csv_semicolon_and_upsert(self):
        csv_text = (
            "nombre;categoria;precio;plazas;stock;descripcion\n"
            "Almohada King;Almohadas Viscoelásticas;$42.900;80 x 40 cm;si;Extra larga\n"
            "Frazada Polar;Covers, Mantas y Frazadas;38900;2 Plazas;no;Abrigo liviano\n"
        )
        items = parse_bulk_csv_or_tsv(csv_text)
        self.assertEqual(len(items), 2)
        res = upsert_bulk_products([], items)
        self.assertEqual(res["created"], 2)
        self.assertEqual(res["updated"], 0)
        self.assertEqual(res["catalog"][0]["precio"], 42900)
        self.assertFalse(res["catalog"][1]["stock"])

        # Reimportar actualizando precio de Almohada King
        res2 = upsert_bulk_products(res["catalog"], [{"nombre": "Almohada King", "precio": 45000}])
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["updated"], 1)
        self.assertEqual(res2["catalog"][0]["precio"], 45000)

    def test_parse_xlsx_native(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<si><t>nombre</t></si><si><t>precio</t></si><si><t>categoria</t></si>"
                "<si><t>Sabanas King 400 Hilos</t></si><si><t>Sábanas</t></si>"
                "</sst>",
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>'
                '<row r="2"><c r="A2" t="s"><v>3</v></c><c r="B2"><v>89900</v></c><c r="C2" t="s"><v>4</v></c></row>'
                "</sheetData></worksheet>",
            )
        items = parse_bulk_xlsx(buf.getvalue())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["nombre"], "Sabanas King 400 Hilos")
        self.assertEqual(items[0]["precio"], "89900")
        self.assertEqual(items[0]["categoria"], "Sábanas")


if __name__ == "__main__":
    unittest.main()
