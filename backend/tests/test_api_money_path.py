"""API tests for the image-upload and order/payment money paths.

Runs against a throwaway SQLite database via FastAPI's TestClient.
Requires the test-only client dependency:
    pip install -r requirements-dev.txt
"""
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
# Plain mkdtemp (no TemporaryDirectory auto-cleanup): on Windows the engine's
# open connections would block deletion at interpreter shutdown. The engine
# is disposed in tearDownClass; the temp dir is left for the OS to reclaim.
_TMPDIR = tempfile.mkdtemp()

os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMPDIR) / 'test.db'}"
os.environ.setdefault("JWT_SECRET_KEY", "t" * 64)
os.environ["ADMIN_API_KEY"] = "test-admin-key-" + "k" * 40
for _key in ("CLOUDINARY_URL", "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"):
    # Empty strings (not removal): load_dotenv() during app import must not
    # re-add real credentials from backend/.env into the test process.
    os.environ[_key] = ""

sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.auth import create_access_token  # noqa: E402
from app.client_ip import get_client_ip  # noqa: E402
from app.models import Product, User  # noqa: E402

Base.metadata.create_all(engine)

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402

ADMIN_HEADERS = {"X-API-Key": os.environ["ADMIN_API_KEY"]}
JPEG_BYTES = bytes.fromhex("ffd8ffe000104a4649460001010100480048000000") + b"\x00" * 64
UPLOADS_DIR = BACKEND_DIR / "app" / "uploads"


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.uploaded_files = []

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        engine.dispose()
        for path in cls.uploaded_files:
            Path(path).unlink(missing_ok=True)

    def make_product(self, stock=2, price=1000):
        db = SessionLocal()
        try:
            product = Product(
                name=f"Test Shoe {uuid.uuid4().hex[:6]}",
                category="Shoes",
                price=price,
                in_stock=stock > 0,
                stock_quantity=stock,
            )
            db.add(product)
            db.commit()
            db.refresh(product)
            return product.id
        finally:
            db.close()

    def stock_of(self, product_id):
        db = SessionLocal()
        try:
            return db.query(Product).filter(Product.id == product_id).one().stock_quantity
        finally:
            db.close()

    def make_customer(self):
        email = f"buyer-{uuid.uuid4().hex[:8]}@example.com"
        db = SessionLocal()
        try:
            user = User(email=email, role="customer", is_active=True)
            db.add(user)
            db.commit()
            db.refresh(user)
            token = create_access_token(
                {"sub": email, "role": "customer", "user_id": user.id}
            )
            return {"Authorization": f"Bearer {token}"}
        finally:
            db.close()

    def place_order(self, headers, product_id, quantity=1):
        return self.client.post(
            "/api/orders",
            headers=headers,
            json={
                "customer_name": "Test Buyer",
                "phone": "+254700000000",
                "delivery_address": "Nakuru CBD",
                "items": [{"product_id": product_id, "quantity": quantity}],
            },
        )


class ImageUploadTests(ApiTestCase):
    def upload(self, product_id, filename, data, content_type, headers=ADMIN_HEADERS):
        return self.client.post(
            f"/api/products/{product_id}/upload-image",
            headers=headers,
            files={"file": (filename, data, content_type)},
        )

    def test_valid_jpeg_uploads_and_is_served(self):
        product_id = self.make_product()
        res = self.upload(product_id, "shoe.jpg", JPEG_BYTES, "image/jpeg")
        self.assertEqual(res.status_code, 200, res.text)
        image_url = res.json()["image_url"]
        self.assertTrue(image_url.startswith("/uploads/"), image_url)
        self.assertTrue(image_url.endswith(".jpg"), image_url)
        self.uploaded_files.append(UPLOADS_DIR / Path(image_url).name)

        served = self.client.get(image_url)
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.content[:3], b"\xff\xd8\xff")

    def test_image_jpg_alias_is_accepted(self):
        product_id = self.make_product()
        res = self.upload(product_id, "shoe.jpg", JPEG_BYTES, "image/jpg")
        self.assertEqual(res.status_code, 200, res.text)
        self.uploaded_files.append(UPLOADS_DIR / Path(res.json()["image_url"]).name)

    def test_extension_comes_from_detected_type_not_filename(self):
        product_id = self.make_product()
        res = self.upload(product_id, "shoe.png", JPEG_BYTES, "image/png")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["image_url"].endswith(".jpg"), res.json()["image_url"])
        self.uploaded_files.append(UPLOADS_DIR / Path(res.json()["image_url"]).name)

    def test_upload_requires_admin_auth(self):
        product_id = self.make_product()
        res = self.upload(product_id, "shoe.jpg", JPEG_BYTES, "image/jpeg", headers={})
        self.assertEqual(res.status_code, 401)

    def test_non_image_content_is_rejected(self):
        product_id = self.make_product()
        res = self.upload(product_id, "shoe.jpg", b"not an image at all........", "image/jpeg")
        self.assertEqual(res.status_code, 400)

    def test_replacing_image_removes_previous_file(self):
        product_id = self.make_product()
        first = self.upload(product_id, "a.jpg", JPEG_BYTES, "image/jpeg").json()["image_url"]
        second = self.upload(product_id, "b.jpg", JPEG_BYTES, "image/jpeg").json()["image_url"]
        self.assertNotEqual(first, second)
        self.assertFalse((UPLOADS_DIR / Path(first).name).exists())
        self.uploaded_files.append(UPLOADS_DIR / Path(second).name)


class OrderPaymentTests(ApiTestCase):
    def test_order_reserves_stock_and_payment_confirms_once(self):
        product_id = self.make_product(stock=2)
        headers = self.make_customer()

        res = self.place_order(headers, product_id, quantity=1)
        self.assertEqual(res.status_code, 201, res.text)
        order_id = res.json()["id"]
        self.assertEqual(self.stock_of(product_id), 1)

        confirm = self.client.post(
            f"/api/admin/orders/{order_id}/confirm-payment",
            headers=ADMIN_HEADERS,
            json={"reference": "QK12ABC345"},
        )
        self.assertEqual(confirm.status_code, 200, confirm.text)
        self.assertEqual(confirm.json()["payment_status"], "paid")

        # A duplicate M-Pesa reference must not confirm a second order.
        second = self.place_order(headers, product_id, quantity=1)
        self.assertEqual(second.status_code, 201, second.text)
        duplicate = self.client.post(
            f"/api/admin/orders/{second.json()['id']}/confirm-payment",
            headers=ADMIN_HEADERS,
            json={"reference": "QK12ABC345"},
        )
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

    def test_oversell_is_rejected(self):
        product_id = self.make_product(stock=1)
        headers = self.make_customer()
        res = self.place_order(headers, product_id, quantity=2)
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(self.stock_of(product_id), 1)

    def test_cancel_releases_reserved_stock(self):
        product_id = self.make_product(stock=1)
        headers = self.make_customer()
        order = self.place_order(headers, product_id, quantity=1)
        self.assertEqual(order.status_code, 201, order.text)
        self.assertEqual(self.stock_of(product_id), 0)

        res = self.client.post(f"/api/orders/{order.json()['id']}/cancel", headers=headers)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.stock_of(product_id), 1)

    def test_customer_registration_uses_clerk(self):
        response = self.client.post(
            "/api/auth/register",
            json={
                "email": "buyer@example.com",
                "password": "password123",
                "consent_to_terms_and_privacy": True,
            },
        )
        self.assertEqual(response.status_code, 410, response.text)
        self.assertIn("Clerk", response.json()["detail"])

    def test_unverified_mpesa_webhook_is_not_registered(self):
        response = self.client.post(
            "/api/mpesa/webhook",
            json={"Body": {"stkpush": {"ResultCode": 0, "PhoneNumber": "+254700000000"}}},
        )
        self.assertEqual(response.status_code, 404, response.text)


class AdminLockoutTests(ApiTestCase):
    def setUp(self):
        from app.auth import _reset_admin_lockout_state

        _reset_admin_lockout_state()

    def tearDown(self):
        from app.auth import _reset_admin_lockout_state

        _reset_admin_lockout_state()

    def test_repeated_bad_admin_keys_trigger_lockout(self):
        for _ in range(10):
            res = self.client.get("/api/admin/summary", headers={"X-API-Key": "wrong-key"})
            self.assertEqual(res.status_code, 401, res.text)
        locked = self.client.get("/api/admin/summary", headers=ADMIN_HEADERS)
        self.assertEqual(locked.status_code, 429, locked.text)

    def test_successful_auth_clears_failure_count(self):
        for _ in range(9):
            self.client.get("/api/admin/summary", headers={"X-API-Key": "wrong-key"})
        ok = self.client.get("/api/admin/summary", headers=ADMIN_HEADERS)
        self.assertEqual(ok.status_code, 200, ok.text)


class HealthDetailsTests(ApiTestCase):
    def test_health_details_reports_database_and_cloudinary_state(self):
        res = self.client.get("/api/health/details")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["database"], "ok")
        # Tests pin Cloudinary env vars empty, so this must be False here.
        self.assertFalse(body["cloudinary_configured"])


class ClientIpTests(unittest.TestCase):
    def test_cloudflare_client_ip_is_used_instead_of_forwarded_for(self):
        from starlette.requests import Request

        request = Request(
            {
                "type": "http",
                "headers": [
                    (b"cf-connecting-ip", b"203.0.113.42"),
                    (b"x-forwarded-for", b"198.51.100.99"),
                ],
                "client": ("10.0.0.5", 12345),
            }
        )
        self.assertEqual(get_client_ip(request), "203.0.113.42")

    def test_forwarded_for_is_ignored_without_cloudflare_client_ip(self):
        from starlette.requests import Request

        request = Request(
            {
                "type": "http",
                "headers": [(b"x-forwarded-for", b"198.51.100.99")],
                "client": ("10.0.0.5", 12345),
            }
        )
        self.assertEqual(get_client_ip(request), "10.0.0.5")


if __name__ == "__main__":
    unittest.main()
