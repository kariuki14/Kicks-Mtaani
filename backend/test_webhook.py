from standardwebhooks import Webhook
import hmac
import hashlib

secret = 'whsec_test'
payload = b'{"test": "data"}'
timestamp = '1234567890'
signed_content = f'{timestamp}.{payload.decode()}'.encode()
signature = hmac.new(secret.encode(), signed_content, hashlib.sha256).hexdigest()
svix_signature = f'v1,{signature}'

wh = Webhook(secret)
try:
    result = wh.verify(payload, {
        'svix-id': 'msg_test',
        'svix-timestamp': timestamp,
        'svix-signature': svix_signature,
    })
    print('Verification successful:', result)
except Exception as e:
    print('Verification failed:', e)
