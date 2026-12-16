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
// Two kinds of 503, told apart by the body's "status"; both are retried (the
// backend credits a payment once however often /execute runs):
// - "retry": PayPal did not apply the capture, so the buyer is not charged and
//   only another /execute can finish it.
// - "confirming": the capture was sent but the re-check failed, so the buyer
//   may already be charged. Never tell them "not charged" or to pay again.
const CAPTURE_RETRY_ATTEMPTS = 3;
const CAPTURE_RETRY_DEFAULT_DELAY_MS = 5_000;
const CAPTURE_RETRY_FAILED_MESSAGE =
  "We still couldn't confirm your payment with PayPal, and you have not been charged for it. " +
  'Please try the purchase again in a few minutes, or contact support if the problem continues.';
const CONFIRMING_FALLBACK_MESSAGE =
  "We're confirming your payment with PayPal. If it went through, your tokens will be added shortly.";
const CONFIRMING_DONT_PAY_AGAIN =
  'Please do not pay again. Check your balance in a few minutes, and contact support if the tokens never arrive.';
const NOT_FOUND_FALLBACK_MESSAGE = 'This PayPal payment could not be found. Please start a new purchase.';
const PENDING_TIMEOUT_MESSAGE =
  'Your payment was received, but the tokens have not arrived yet. ' +
  'They are usually added within a few minutes; if they are still missing later, please contact support.';

export default function PaymentSuccessPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [processing, setProcessing] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const [retrying, setRetrying] = useState<string | null>(null);
  // Set on 404: the payment is gone, so offer a fresh purchase, not support.
  const [buyAgain, setBuyAgain] = useState(false);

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

    const wait = (ms: number) =>
      new Promise<void>((resolve) => {
        timer = setTimeout(resolve, ms);
      });

    // Once any 503 said "confirming", a later "retry" 503 cannot prove the
    // buyer was not charged, so the final message stays on the safe side.
    let confirmingDetail: string | null = null;

    const executeWithRetry = async () => {
      for (let retries = 0; ; retries += 1) {
        try {
          return await paymentApi.executePayment(paymentId, payerId);
        } catch (err: any) {
          const response = err?.response;
          if (response?.status === 503 && response.data?.status === 'confirming') {
            confirmingDetail = response.data?.detail || CONFIRMING_FALLBACK_MESSAGE;
          }
          if (response?.status !== 503 || retries >= CAPTURE_RETRY_ATTEMPTS || cancelled) throw err;
          setRetrying(response.data?.detail || null);
          const retryAfter = Number(response.headers?.['retry-after']);
          await wait(retryAfter > 0 ? retryAfter * 1000 : CAPTURE_RETRY_DEFAULT_DELAY_MS);
          if (cancelled) throw err;
        }
      }
    };

    // Execute the payment
    executeWithRetry()
      .then(async (data) => {
        if (cancelled) return;
        setRetrying(null);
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
      .catch((err: any) => {
        if (cancelled) return;
        setRetrying(null);
        const status = err?.response?.status;
        if (status === 503 && confirmingDetail) {
          setError(`${confirmingDetail} ${CONFIRMING_DONT_PAY_AGAIN}`);
        } else if (status === 503) {
          setError(CAPTURE_RETRY_FAILED_MESSAGE);
        } else if (status === 404) {
          setError(err.response.data?.detail || NOT_FOUND_FALLBACK_MESSAGE);
          setBuyAgain(true);
        } else {
          setError(FAILURE_MESSAGE);
        }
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
          <p className="text-gray-400">{retrying || 'Please wait while we confirm your payment.'}</p>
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
            {/* Token packages are sold on the profile page. */}
            {buyAgain ? 'Buy Tokens Again' : 'Back to Profile'}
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
