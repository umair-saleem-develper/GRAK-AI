'use client';
import { createContext, useContext, useState, useEffect, useRef, useCallback } from 'react';
import { useRouter, usePathname } from 'next/navigation';
import { useQueryClient } from '@tanstack/react-query';
import {
  fetchWithAuth,
  isTokenFresh,
  notifyAuthChannel,
  refreshAccessToken,
} from '../lib/apiClient';

const AuthContext = createContext();
const AUTH_CHANNEL_NAME = 'grak_auth_channel';
const AUTH_PUBLIC_PATHS = new Set([
  '/login',
  '/register',
  '/email-password',
  '/phone-login',
  '/forgot-password',
  '/reset-password',
  '/verify-email',
]);

export function AuthProvider({ children }) {
  const [session, setSession] = useState(null);
  const [status, setStatus] = useState('initializing'); // 'initializing' | 'authenticated' | 'unauthenticated' | 'offline'
  const statusRef = useRef('initializing');
  const mountedRef = useRef(true);
  const offlineTimerRef = useRef(null);
  const router = useRouter();
  const pathname = usePathname();
  const pathnameRef = useRef(pathname);
  const queryClient = useQueryClient();

  useEffect(() => {
    pathnameRef.current = pathname;
  }, [pathname]);

  const updateStatus = useCallback((nextStatus) => {
    statusRef.current = nextStatus;
    if (mountedRef.current) {
      setStatus(nextStatus);
    }
  }, []);

  const clearOfflineTimer = useCallback(() => {
    if (offlineTimerRef.current) {
      clearTimeout(offlineTimerRef.current);
      offlineTimerRef.current = null;
    }
  }, []);

  const logout = useCallback(
    async (callApi = true) => {
      clearOfflineTimer();
      if (typeof window !== 'undefined') {
        localStorage.removeItem('access_token');
        localStorage.removeItem('has_logged_in');
        try {
          sessionStorage.clear();
        } catch {
          // Ignore storage errors
        }
        notifyAuthChannel('logout');
      }

      if (mountedRef.current) {
        setSession(null);
        updateStatus('unauthenticated');
      }
      queryClient.clear();

      if (callApi) {
        fetch('/api/auth/logout', {
          method: 'POST',
          credentials: 'include',
        }).catch((err) => {
          console.error('Logout API failed', err);
        });
      }

      if (!AUTH_PUBLIC_PATHS.has(pathnameRef.current)) {
        router.replace('/login');
      }
    },
    [clearOfflineTimer, queryClient, router, updateStatus],
  );

  const handleOffline = useCallback(
    (retryFn) => {
      if (statusRef.current !== 'offline') {
        console.log('[DEBUG] AuthContext: Transitioning to offline state');
        updateStatus('offline');
        if (mountedRef.current) {
          setSession(
            (prev) =>
              prev || {
                access_token:
                  typeof window !== 'undefined' ? localStorage.getItem('access_token') : null,
                user: {},
                offline: true,
              },
          );
        }
      }

      clearOfflineTimer();
      const pollBackend = async () => {
        if (!mountedRef.current) return;
        try {
          const res = await fetch('/ping');
          const data = await res.json();
          if (data.status === 'ok') {
            console.log('[DEBUG] AuthContext: Backend is back online. Restoring session...');
            retryFn();
            return;
          }
        } catch {
          // Still offline
        }
        if (mountedRef.current) {
          offlineTimerRef.current = setTimeout(pollBackend, 3000);
        }
      };

      offlineTimerRef.current = setTimeout(pollBackend, 3000);
    },
    [clearOfflineTimer, updateStatus],
  );

  const fetchUser = useCallback(async () => {
    try {
      const res = await fetchWithAuth('/api/auth/me');
      if (!mountedRef.current) return;

      if (res.ok) {
        const data = await res.json();
        setSession({
          access_token:
            typeof window !== 'undefined' ? localStorage.getItem('access_token') : null,
          user: data.data,
        });
        if (typeof window !== 'undefined') {
          localStorage.setItem('has_logged_in', 'true');
        }
        updateStatus('authenticated');
      } else if (res.status === 401 || res.status === 403) {
        console.warn('Session expired or invalid. Redirecting to login.');
        await logout(false);
      } else {
        handleOffline(() => fetchUser());
      }
    } catch (error) {
      if (!mountedRef.current) return;
      if (error.message === 'invalid_token' || error.isAuthError) {
        await logout(false);
      } else {
        handleOffline(() => fetchUser());
      }
    }
  }, [handleOffline, logout, updateStatus]);

  useEffect(() => {
    mountedRef.current = true;

    const bootstrapSession = async () => {
      const token =
        typeof window !== 'undefined' ? localStorage.getItem('access_token') : null;
      const hasLoggedIn =
        typeof window !== 'undefined' && localStorage.getItem('has_logged_in') === 'true';

      if (token || hasLoggedIn) {
        await fetchUser();
        return;
      }

      // Even if localStorage was cleared (e.g., returning after days), check silently
      // whether a valid 30-day HttpOnly refresh cookie still exists before flashing /login.
      try {
        await refreshAccessToken({ force: true, silent: true });
        if (mountedRef.current) {
          await fetchUser();
        }
      } catch {
        if (mountedRef.current) {
          setSession(null);
          updateStatus('unauthenticated');
        }
      }
    };

    bootstrapSession();

    const handleStorageChange = (e) => {
      if (e.key === 'has_logged_in' && !e.newValue) {
        logout(false);
      } else if (e.key === 'has_logged_in' && e.newValue) {
        fetchUser();
      } else if (e.key === 'access_token' && e.newValue && mountedRef.current) {
        setSession((prev) => (prev ? { ...prev, access_token: e.newValue } : prev));
      }
    };

    const handleAuthLogout = () => {
      logout(false);
    };

    const handleVisibilityChange = async () => {
      if (typeof document === 'undefined' || document.visibilityState !== 'visible') {
        return;
      }
      const token = localStorage.getItem('access_token');
      const hasLoggedIn = localStorage.getItem('has_logged_in') === 'true';
      if (!token && !hasLoggedIn) return;

      if (!token || !isTokenFresh(token, 60000)) {
        try {
          const freshToken = await refreshAccessToken({ force: !token || !isTokenFresh(token, 60000) });
          if (mountedRef.current) {
            setSession((prev) =>
              prev ? { ...prev, access_token: freshToken, offline: false } : prev,
            );
            if (statusRef.current !== 'authenticated') {
              await fetchUser();
            }
          }
        } catch (err) {
          if ((err.message === 'invalid_token' || err.isAuthError) && mountedRef.current) {
            await logout(false);
          }
        }
      }
    };

    let broadcast = null;
    if (typeof window !== 'undefined' && typeof BroadcastChannel !== 'undefined') {
      try {
        broadcast = new BroadcastChannel(AUTH_CHANNEL_NAME);
        broadcast.onmessage = (event) => {
          const msgType = event?.data?.type;
          if (msgType === 'logout') {
            logout(false);
          } else if (msgType === 'login') {
            fetchUser();
          } else if (msgType === 'token-refreshed' && mountedRef.current) {
            const fresh = localStorage.getItem('access_token');
            if (fresh) {
              setSession((prev) => (prev ? { ...prev, access_token: fresh } : prev));
            }
          }
        };
      } catch {
        broadcast = null;
      }
    }

    window.addEventListener('storage', handleStorageChange);
    window.addEventListener('auth-logout', handleAuthLogout);
    document.addEventListener('visibilitychange', handleVisibilityChange);

    return () => {
      mountedRef.current = false;
      clearOfflineTimer();
      window.removeEventListener('storage', handleStorageChange);
      window.removeEventListener('auth-logout', handleAuthLogout);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      if (broadcast) {
        broadcast.close();
      }
    };
  }, [clearOfflineTimer, fetchUser, logout, updateStatus]);

  const login = async (access_token) => {
    if (typeof window !== 'undefined') {
      localStorage.setItem('access_token', access_token);
      localStorage.setItem('has_logged_in', 'true');
      notifyAuthChannel('login');
    }
    updateStatus('initializing');
    await fetchUser();
  };

  const logoutAll = async () => {
    try {
      await fetchWithAuth('/api/auth/logout-all', { method: 'POST' });
    } catch (err) {
      console.error('Logout all API failed', err);
    }
    await logout(false);
  };

  const loading = status === 'initializing';

  return (
    <AuthContext.Provider value={{ session, setSession, loading, status, login, logout, logoutAll }}>
      {children}
      {status === 'offline' && (
        <div className="fixed bottom-6 right-6 z-[9999] bg-neutral-900/90 backdrop-blur-md border border-neutral-800 text-white px-5 py-3 rounded-2xl shadow-2xl flex items-center gap-3 animate-in slide-in-from-bottom-5 fade-in duration-300">
          <div className="w-4 h-4 rounded-full border-2 border-white/20 border-t-purple-500 animate-spin" />
          <span className="text-sm font-medium">Reconnecting to server...</span>
        </div>
      )}
    </AuthContext.Provider>
  );
}

export const useAuth = () => useContext(AuthContext);
