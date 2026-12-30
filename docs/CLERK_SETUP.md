# Clerk setup

Customer sign-in and registration use Clerk. Existing customer rows are linked to Clerk the first time the customer signs in with the same verified email address; order and review ownership stays in the existing database.

## Clerk dashboard

1. Create a Clerk application and add the production domain plus local development origins.
2. Under **User & authentication**, enable email sign-up, email sign-in, verification at sign-up, and **Email verification link** for both sign-up and sign-in.
3. Add the site URLs as allowed origins/redirects: `https://kicksmtaanike.live`, `https://www.kicksmtaanike.live`, `http://localhost:5500`, and `http://127.0.0.1:5500`.
4. Copy the publishable key into `window.KICKS_CLERK_PUBLISHABLE_KEY` in `docs/clerk-config.js`.
5. Set these server-side values in `backend/.env` and the production backend environment. Never put the Clerk secret key in `docs/` or commit it.

```dotenv
CLERK_SECRET_KEY=sk_...
CLERK_JWKS_URL=https://<your-clerk-frontend-api>/.well-known/jwks.json
CLERK_ISSUER=https://<your-clerk-frontend-api>
CLERK_AUTHORIZED_PARTIES=https://kicksmtaanike.live,https://www.kicksmtaanike.live,http://localhost:5500,http://127.0.0.1:5500
```

Use the exact Frontend API URL and issuer shown by the Clerk instance. Add any custom production domain only if it is an allowed site origin.

## Database

Run the normal Alembic upgrade before starting the backend. The migration adds a Clerk user ID and makes the password hash optional. Customer password login and public password registration are retired; the password JWT endpoint remains available to manually provisioned admins.
