import { useEffect, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { paymentApi } from '../services/paymentApi';
import { profileApi } from '../services/authApi';

// PayPal can hold a sale (fraud review, eCheck); the backend answers 202 and its
// reconcile job credits the tokens a few minutes later. Re-check the balance for
// a while before suggesting support, so the buyer doesn't pay twice or dispute.
const PENDING_CHECK_INTERVAL_MS = 20_000;
const PENDING_CHECK_ATTEMPTS = 9; // ~3 minutes
const PENDING_MESSAGE = 'Payment received; your tokens will be added within a few minutes.';
const FAILURE_MESSAGE = 'Failed to process payment. Please contact support.';
const PENDING_TIMEOUT_MESSAGE =
  'Your payment was received, but the tokens have not arrived yet. ' +
  'They are usually added within a few minutes; if they are still missing later, please contact support.';

export default function PaymentSuccessPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [processing, setProcessing] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const paymentId = searchParams.get('paymentId');
    const payerId = searchParams.get('PayerID');

    if (!paymentId || !payerId) {
      setError('Missing payment information');
      setProcessing(false);
      return;
    }

    // Execute the payment
    paymentApi
      .executePayment(paymentId, payerId)
      .then(async (data) => {
        if (cancelled) return;
        if (data?.status === 'pending') {
          setPending(data.detail || PENDING_MESSAGE);
          setProcessing(false);
          // Baseline taken now; the reconcile job runs every 2 minutes, so it
          // cannot realistically have credited the order already.
          let baseline: number | null = null;
          try {
            baseline = (await profileApi.getMe()).token_balance;
          } catch {
            baseline = null;
          }
          let attempts = 0;
          const check = async () => {
            if (cancelled) return;
            attempts += 1;
            try {
              const balance = (await profileApi.getMe()).token_balance;
              if (baseline === null) {
                baseline = balance;
              } else if (balance > baseline) {
                if (!cancelled) setPending(null);
                return;
              }
            } catch {
              // A failed balance check is not a failed payment; try again.
            }
            if (cancelled) return;
            if (attempts >= PENDING_CHECK_ATTEMPTS) {
              setPending(null);
              setError(PENDING_TIMEOUT_MESSAGE);
              return;
            }
            timer = setTimeout(check, PENDING_CHECK_INTERVAL_MS);
          };
          timer = setTimeout(check, PENDING_CHECK_INTERVAL_MS);
          return;
        }
        setProcessing(false);
        
        // Redirect to profile after 2 seconds (page will reload and show new balance)
        setTimeout(() => {
          navigate('/profile');
          window.location.reload(); // Reload to get updated token balance
        }, 2000);
      })
      .catch(() => {
        if (cancelled) return;
        setError(FAILURE_MESSAGE);
        setProcessing(false);
      });

    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [searchParams, navigate]);

  if (processing) {
    return (
      <div className="min-h-screen flex items-center justify-center p-8">
        <div className="max-w-md text-center">
          <div className="text-6xl mb-4">⏳</div>
          <h1 className="text-2xl font-bold text-white mb-2">Processing Payment...</h1>
          <p className="text-gray-400">Please wait while we confirm your payment.</p>
        </div>
      </div>
    );
  }

  if (pending) {
    return (
      <div className="min-h-screen flex items-center justify-center p-8">
        <div className="max-w-md text-center">
          <div className="text-6xl mb-4">⏳</div>
          <h1 className="text-2xl font-bold text-white mb-2">Payment Received</h1>
          <p className="text-gray-400 mb-2">{pending}</p>
          <p className="text-gray-500 text-sm mb-6">This page checks your balance automatically.</p>
          <button
            onClick={() => navigate('/profile')}
            className="px-6 py-3 bg-blue-600 hover:bg-blue-700 text-white rounded-lg font-medium"
          >
            Go to Profile
          </button>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="min-h-screen flex items-center justify-center p-8">
        <div className="max-w-md text-center">
          <div className="text-6xl mb-4">❌</div>
          <h1 className="text-2xl font-bold text-white mb-2">Payment Error</h1>
          <p className="text-gray-400 mb-6">{error}</p>
          <button
            onClick={() => navigate('/profile')}
            className="px-6 py-3 bg-blue-600 hover:bg-blue-700 text-white rounded-lg font-medium"
          >
            Back to Profile
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-screen flex items-center justify-center p-8">
      <div className="max-w-md text-center">
        <div className="text-6xl mb-4">✅</div>
        <h1 className="text-2xl font-bold text-white mb-2">Payment Successful!</h1>
        <p className="text-gray-400 mb-6">
          Your tokens have been added to your account.
        </p>
        <button
          onClick={() => navigate('/profile')}
          className="px-6 py-3 bg-blue-600 hover:bg-blue-700 text-white rounded-lg font-medium"
        >
          Go to Profile
        </button>
      </div>
    </div>
  );
}

// Made with Bob
