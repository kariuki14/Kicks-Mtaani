import os
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8001/api")
API_KEY = os.getenv("ADMIN_API_KEY")
if not BASE_URL or not API_KEY:
    raise ValueError("Set BASE_URL and ADMIN_API_KEY first")
print("Target:", BASE_URL)

# Files already committed in backend/app/uploads (baked into the Docker image)
images = {
    1: "825b530677f94b5f91f8599986628acf.jpeg",
    2: "53dea08111ef462fb0f964d3876f59e4.jpeg",
    3: "9175f960c9f4476ebebb1433dc94085c.jpeg",
    4: "2881c9d69bbd469cb8ea4df8a9679789.jpeg",
    5: "0e88b3b5bd1644d39789296a3ebb1cac.jpeg",
    6: "ec565761a3a64cf0a8f1e23a98d69fe7.jpeg",
}

for product_id, filename in images.items():
    res = requests.put(
        f"{BASE_URL}/products/{product_id}",
        json={"image_url": f"/uploads/{filename}"},
        headers={"X-API-Key": API_KEY},
        timeout=90,
    )
    if res.ok:
        print(f"✅ Product {product_id} -> /uploads/{filename}")
    else:
        print(f"❌ Product {product_id}: {res.status_code} {res.text}")