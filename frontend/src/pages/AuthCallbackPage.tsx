import { useEffect, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { consumePostAuthRedirect, profileApi, setStoredAuth } from '../services/authApi';

export default function AuthCallbackPage() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;

    const completeAuth = async () => {
      // The token arrives in the URL fragment so it is never sent to servers or logs.
      const hashParams = new URLSearchParams(window.location.hash.replace(/^#/, ''));
      const token = hashParams.get('token');
      const email = hashParams.get('email');
      const userId = hashParams.get('user_id');
      const isNew = hashParams.get('is_new') === '1';
      const errorParam = searchParams.get('error');
      // window.location.replace below overwrites this history entry, so the token
      // does not stay in history. (Not cleared earlier: StrictMode runs this twice.)

      if (errorParam) {
        setError(errorParam === 'server_error'
          ? 'Sign in failed because of a server problem. Please try again.'
          : 'Sign in failed. Please try again.');
        setTimeout(() => {
          navigate('/');
        }, 3000);
        return;
      }

      if (!(token && email && userId)) {
        setError('Invalid authentication response');
        setTimeout(() => {
          navigate('/');
        }, 3000);
        return;
      }

      try {
        setStoredAuth(token, email, parseInt(userId, 10));
        const profile = await profileApi.getMe();
        if (cancelled) return;

        setStoredAuth(
          token,
          profile.email,
          profile.user_id,
          profile.is_admin,
          profile.has_completed_investor_profile,
        );

        const fallbackTarget = consumePostAuthRedirect() ?? '/dashboard';
        const target = isNew && profile.has_completed_investor_profile === false
          ? '/profile#investor-profile'
          : fallbackTarget;
        window.location.replace(target);
      } catch {
        if (cancelled) return;
        const fallbackTarget = consumePostAuthRedirect() ?? '/dashboard';
        window.location.replace(fallbackTarget);
      }
    };

    completeAuth();

    return () => {
      cancelled = true;
    };
  }, [searchParams, navigate]);

  if (error) {
    return (
      <div className="min-h-screen bg-gray-900 flex items-center justify-center px-4">
        <div className="bg-gray-800 border border-red-500 rounded-lg p-6 max-w-md w-full">
          <h2 className="text-xl font-semibold text-red-400 mb-2">Authentication Error</h2>
          <p className="text-gray-300 mb-4">{error}</p>
          <p className="text-sm text-gray-400">Redirecting to home page...</p>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-gray-900 flex items-center justify-center px-4">
      <div className="bg-gray-800 border border-gray-700 rounded-lg p-6 max-w-md w-full">
        <div className="flex items-center justify-center mb-4">
          <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-blue-500"></div>
        </div>
        <h2 className="text-xl font-semibold text-white text-center mb-2">
          Completing sign in...
        </h2>
        <p className="text-gray-400 text-center text-sm">
          Please wait while we complete your authentication.
        </p>
      </div>
    </div>
  );
}

// Made with Bob
