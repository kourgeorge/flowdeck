# PayPal Billing Integration - Super Simple Guide

## Why PayPal?

- ✅ **15-minute setup** - Fastest integration
- ✅ **Safe crediting** - Orders are tracked in the `payment_orders` table
- ✅ **Most users have accounts** - Higher conversion
- ✅ **Simple API** - Just redirect to PayPal
- ✅ **Works globally** - 200+ countries

## How It Works

```
User clicks "Buy 500 tokens" 
    ↓
Backend creates PayPal payment link
    ↓
User redirected to PayPal
    ↓
User pays with PayPal account or card
    ↓
PayPal redirects back to your site
    ↓
Backend verifies payment and credits tokens
    ↓
Done!
```

## Quick Setup (15 minutes)

### Step 1: Get PayPal Credentials (5 min)

1. Go to https://developer.paypal.com/
2. Log in (or create account)
3. Go to "My Apps & Credentials"
4. Under "Sandbox", create a new app
5. Copy your **Client ID** and **Secret**

### Step 2: Backend Setup (5 min)

#### 2.1 Install PayPal SDK

`paypalrestsdk` is already listed in `pyproject.toml`. From the repo root, run:

```bash
uv sync
```

#### 2.2 Add Environment Variables

Add to `backend/.env`:
```bash
# PayPal Sandbox (for testing)
PAYPAL_MODE=sandbox
PAYPAL_CLIENT_ID=your_sandbox_client_id
PAYPAL_CLIENT_SECRET=your_sandbox_secret

# For production, change to:
# PAYPAL_MODE=live
# PAYPAL_CLIENT_ID=your_live_client_id
# PAYPAL_CLIENT_SECRET=your_live_secret

FRONTEND_URL=http://localhost:3003
```

#### 2.3 Payment Service (already in the repo)

The payment code lives in [`backend/services/paypal_service.py`](../backend/services/paypal_service.py). Read it instead of copying code from a guide. The money logic has several safety checks that are easy to get wrong.

How a purchase works:

1. **Create.** `create_payment` asks PayPal for a payment. Once PayPal gives back an approval link, it saves a row in the `payment_orders` table (status `created`). The payment's `custom` field holds the user's `auth_subject`, the package and the token count.
2. **Pay.** The user approves the payment on PayPal and comes back to `/payment/success`.
3. **Execute.** The frontend calls `POST /api/payments/execute`. `_order_from_payment` loads the payment from PayPal and checks that the signed-in user, the package and the USD amount all match the saved order. A mismatch is refused.
4. **Credit.** `_credit_captured_payment` needs exactly one sale on the payment, and that sale must be `completed`. It sets the order to `captured`, then adds the tokens once, using the ledger key `paypal:{payment.id}`. The order becomes `credited`. A repeat call cannot credit twice.
5. **Reconcile.** `reconcile_payments` runs every 2 minutes (see `backend/main.py`). It re-checks orders still in `created` or `captured` and credits those PayPal has settled. It never starts a sale itself. A `created` order older than 30 days becomes `expired`.

Order status: `created` -> `captured` -> `credited` (or `expired`). If a step fails, the reason is saved in `payment_orders.error_message`.

What the execute endpoint answers:

| Answer | Meaning | What the client does |
|---|---|---|
| 200 | Tokens credited | Show the new balance |
| 202 `{"status": "pending"}` | The user paid, but PayPal has not settled the sale yet (for example a fraud review). Tokens are not credited yet | Tell the user it is pending. `reconcile_payments` credits it later |
| 503 with `Retry-After` | The capture call failed or timed out and PayPal did not apply it. The user was not charged | Call execute again |

Set `PAYPAL_TIMEOUT_SECONDS` in `backend/.env` to change how long to wait for PayPal (default 30).


#### 2.4 API Endpoints (already in the repo)

The routes are in [`backend/routers/payments.py`](../backend/routers/payments.py):

- `POST /api/payments/create` - start a payment, returns `approval_url`
- `POST /api/payments/execute?payment_id=...&PayerID=...` - finish it (answers above)
- `GET /api/payments/packages` - list token packages

All of them use the signed-in user, never an id sent by the browser.

#### 2.5 Router Registration (already in the repo)

[`backend/main.py`](../backend/main.py) already imports the payments router (~line 40) and registers it with `app.include_router(payments_router)` (~line 435). You do not need to add anything.

### Step 3: Frontend (already in the repo)

All the frontend files exist. Read them instead of pasting code from a guide. Pasting old code over them would remove safety checks.

- [`frontend/src/services/paymentApi.ts`](../frontend/src/services/paymentApi.ts) - calls the three payment endpoints. It sends the signed-in user's token (stored under the `flowdeck_token` key) and takes the API base URL from `./api`.
- [`frontend/src/components/TokenPurchase.tsx`](../frontend/src/components/TokenPurchase.tsx) - lists the packages and sends the user to PayPal. It is shown on the profile page by [`ProfileOverviewTab.tsx`](../frontend/src/components/profile/ProfileOverviewTab.tsx).
- [`frontend/src/pages/PaymentSuccessPage.tsx`](../frontend/src/pages/PaymentSuccessPage.tsx) - where PayPal sends the user back. It follows the answer table above:
  - **503:** it waits for the `Retry-After` time (about lines 52-62) and calls execute again.
  - **202 pending:** it shows a "pending" message instead of "tokens added" (about line 72), then keeps checking the balance for a while.
  - **200:** it shows the success message and refreshes the balance.
- [`frontend/src/pages/PaymentCancelPage.tsx`](../frontend/src/pages/PaymentCancelPage.tsx) - shown when the user cancels on PayPal.
- [`frontend/src/App.tsx`](../frontend/src/App.tsx) - already has the routes `/payment/success` and `/payment/cancel`.

If you build your own client, treat 202 as "not credited yet" and 503 as "try again". Never treat every 2xx as success.

## Testing (5 minutes)

### Test with PayPal Sandbox

1. Start your servers:
```bash
# Terminal 1 - Backend
cd backend
python run.py

# Terminal 2 - Frontend
cd frontend
npm run dev
```

2. Go to http://localhost:3003/profile

3. Click "Pay with PayPal" on any package

4. You'll be redirected to PayPal Sandbox

5. Use these test credentials:
   - **Email**: sb-buyer@personal.example.com (or create your own in PayPal Developer Dashboard)
   - **Password**: (provided in PayPal Developer Dashboard)

6. Complete the payment

7. You'll be redirected back and tokens will be credited!

## Production Deployment

### Switch to Live Mode

1. Get live credentials from https://developer.paypal.com/
2. Update `backend/.env`:
```bash
PAYPAL_MODE=live
PAYPAL_CLIENT_ID=your_live_client_id
PAYPAL_CLIENT_SECRET=your_live_secret
```

3. Test with a real payment (small amount)
4. Monitor PayPal dashboard for transactions

## Advantages of This Approach

✅ **Every order is recorded** - `payment_orders` tracks it until tokens are credited
✅ **No webhooks** - Simpler than Stripe
✅ **15-minute setup** - Fastest integration
✅ **High conversion** - Most users have PayPal
✅ **Global support** - Works in 200+ countries
✅ **Mobile-friendly** - PayPal app integration

## Troubleshooting

### "Payment creation failed"
- Check PayPal credentials in `.env`
- Verify you're using sandbox mode for testing
- Check backend logs for detailed error

### "Payment execution failed"
- Check that payment_id and PayerID are in URL
- Verify user is logged in
- Check backend logs

### "Tokens not credited"
- A 202 "pending" answer is normal when PayPal has not settled the sale yet. Wait: `reconcile_payments` runs every 2 minutes and credits it once PayPal marks the sale completed.
- Look at the row in `payment_orders`: `status` (`created`, `captured`, `credited`, `expired`) and `error_message` (why the last attempt failed).
- A 503 means the capture did not reach PayPal. Call execute again.
- If PayPal is slow, raise `PAYPAL_TIMEOUT_SECONDS` (default 30).
- Check that the ledger has a `purchase` row with key `paypal:<payment id>`.

## Next Steps

Once working:
1. Add email receipts
2. Add payment logging (optional)
3. Add admin dashboard to see revenue
4. Consider adding more payment methods

## Resources

- [PayPal Developer Docs](https://developer.paypal.com/docs/)
- [PayPal REST API](https://developer.paypal.com/docs/api/overview/)
- [PayPal Sandbox Testing](https://developer.paypal.com/docs/api-basics/sandbox/)