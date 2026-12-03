export const API_URL = process.env.NEXT_PUBLIC_API_URL || "";

const AUTH_CHANNEL_NAME = "grak_auth_channel";
let activeRefreshPromise = null;

function _isRefreshOrLogoutUrl(url) {
  return (
    typeof url === "string" &&
    (url.includes("/auth/refresh") || url.includes("/auth/logout"))
  );
}

export function notifyAuthChannel(type) {
  if (typeof window === "undefined") return;
  try {
    if (typeof BroadcastChannel !== "undefined") {
      const ch = new BroadcastChannel(AUTH_CHANNEL_NAME);
      ch.postMessage({ type, ts: Date.now() });
      ch.close();
    }
  } catch {
    // BroadcastChannel unsupported or closed
  }
}

export function parseJwt(token) {
  try {
    if (!token || typeof token !== "string") return null;
    const parts = token.split(".");
    if (parts.length < 2) return null;
    const base64Url = parts[1];
    const base64 = base64Url.replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
    const jsonPayload = decodeURIComponent(
      atob(padded)
        .split("")
        .map((c) => "%" + ("00" + c.charCodeAt(0).toString(16)).slice(-2))
        .join(""),
    );
    return JSON.parse(jsonPayload);
  } catch {
    return null;
  }
}

export function isTokenFresh(token, bufferMs = 60000) {
  const decoded = parseJwt(token);
  if (!decoded || typeof decoded.exp !== "number") return false;
  return decoded.exp * 1000 - Date.now() >= bufferMs;
}

async function _withCrossTabLock(fn) {
  if (
    typeof navigator !== "undefined" &&
    navigator.locks &&
    typeof navigator.locks.request === "function"
  ) {
    return navigator.locks.request("grak_auth_refresh", fn);
  }
  return fn();
}

function _clearStoredSession(dispatchLogoutEvent = true) {
  if (typeof window === "undefined") return;
  localStorage.removeItem("access_token");
  localStorage.removeItem("has_logged_in");
  if (dispatchLogoutEvent) {
    window.dispatchEvent(new Event("auth-logout"));
    notifyAuthChannel("logout");
  }
}

/**
 * Refresh the short-lived access token using the HttpOnly refresh_token cookie.
 * Uses single-flight deduplication in-tab and Web Locks across browser tabs.
 */
export async function refreshAccessToken({ force = false, silent = false } = {}) {
  if (activeRefreshPromise) {
    return activeRefreshPromise;
  }

  activeRefreshPromise = _withCrossTabLock(async () => {
    // Re-check localStorage inside the lock: another tab may have just refreshed
    if (!force && typeof window !== "undefined") {
      const latestToken = localStorage.getItem("access_token");
      if (latestToken && isTokenFresh(latestToken, 60000)) {
        return latestToken;
      }
    }

    const refreshResponse = await fetch("/api/auth/refresh", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
    });

    if (refreshResponse.ok) {
      let data = null;
      try {
        data = await refreshResponse.json();
      } catch {
        data = null;
      }
      const newToken = data?.data?.access_token;
      if (!newToken) {
        if (!silent) _clearStoredSession(true);
        const err = new Error("invalid_token");
        err.isAuthError = true;
        throw err;
      }

      if (typeof window !== "undefined") {
        localStorage.setItem("access_token", newToken);
        localStorage.setItem("has_logged_in", "true");
        notifyAuthChannel("token-refreshed");
      }
      return newToken;
    }

    if (refreshResponse.status === 401 || refreshResponse.status === 403) {
      if (!silent) {
        _clearStoredSession(true);
      } else if (typeof window !== "undefined") {
        localStorage.removeItem("access_token");
        localStorage.removeItem("has_logged_in");
      }
      const err = new Error("invalid_token");
      err.isAuthError = true;
      throw err;
    }

    const err = new Error(`server_error_${refreshResponse.status}`);
    err.status = refreshResponse.status;
    throw err;
  }).finally(() => {
    activeRefreshPromise = null;
  });

  return activeRefreshPromise;
}

export async function fetchWithAuth(url, options = {}) {
  let token = null;
  let hasLoggedIn = false;
  if (typeof window !== "undefined") {
    token = localStorage.getItem("access_token");
    hasLoggedIn = localStorage.getItem("has_logged_in") === "true";
  }

  const isAuthBypass = _isRefreshOrLogoutUrl(url);

  // 1. Proactive Silent Refresh if missing (when previously logged in), malformed, or expiring soon
  if (!isAuthBypass) {
    const needsRefresh =
      (!token && hasLoggedIn) || (token && !isTokenFresh(token, 60000));

    if (needsRefresh) {
      token = await refreshAccessToken({ force: !token || !isTokenFresh(token, 60000) });
    }
  }

  const buildHeaders = (authToken) => {
    const h = new Headers(options.headers || {});
    if (authToken) {
      h.set("Authorization", `Bearer ${authToken}`);
    }
    return h;
  };

  let response = await fetch(url, {
    ...options,
    credentials: "include",
    headers: buildHeaders(token),
  });

  // 2. Lazy 401 Silent Refresh + Single Transparent Retry
  if (response.status === 401 && !isAuthBypass) {
    const newAccessToken = await refreshAccessToken({ force: true });
    response = await fetch(url, {
      ...options,
      credentials: "include",
      headers: buildHeaders(newAccessToken),
    });
  }

  return response;
}

export function resetAuthClientState() {
  activeRefreshPromise = null;
}

if (typeof window !== "undefined") {
  window.fetchWithAuth = fetchWithAuth;
}
