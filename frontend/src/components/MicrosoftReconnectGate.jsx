import React, { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, LogOut, Plug, RefreshCw } from "lucide-react";

import {
  extractApiErrorMessage,
  getDepartmentMicrosoftStatus,
  startMicrosoftLoginForMe,
} from "../services/api";

const POPUP_FEATURES = "width=520,height=700,menubar=no,toolbar=no,scrollbars=yes,resizable=yes";

const REASON_COPY = {
  missing: {
    title: "Microsoft sign-in required",
    body:
      "This department is not connected to Microsoft OneDrive yet. Sign in with a Microsoft account that has access to the department's OneDrive folders to continue.",
  },
  expired: {
    title: "Microsoft session expired",
    body:
      "Your department's Microsoft session has expired. Sign in again to reconnect OneDrive and continue using the dashboard.",
  },
};

export default function MicrosoftReconnectGate({
  reason = "expired",
  connectedEmail = null,
  onReconnected,
  onLogout,
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const popupRef = useRef(null);
  const pollRef = useRef(null);
  const copy = REASON_COPY[reason] || REASON_COPY.expired;

  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      window.clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  useEffect(() => () => stopPolling(), [stopPolling]);

  const recheckStatus = useCallback(async () => {
    try {
      const status = await getDepartmentMicrosoftStatus();
      if (status?.connected) {
        stopPolling();
        if (popupRef.current && !popupRef.current.closed) {
          try {
            popupRef.current.close();
          } catch {
            // Ignore — cross-origin or already closed.
          }
        }
        popupRef.current = null;
        if (typeof onReconnected === "function") onReconnected(status);
      }
      return status;
    } catch {
      return null;
    }
  }, [onReconnected, stopPolling]);

  const handleConnect = useCallback(async () => {
    setError("");
    setBusy(true);
    try {
      const { redirect_url: redirectUrl } = await startMicrosoftLoginForMe();
      if (!redirectUrl) throw new Error("No Microsoft sign-in URL returned.");
      const popup = window.open(redirectUrl, "microsoft_dept_oauth", POPUP_FEATURES);
      if (!popup) {
        window.location.href = redirectUrl;
        return;
      }
      popupRef.current = popup;
      stopPolling();
      pollRef.current = window.setInterval(async () => {
        if (popup.closed) {
          stopPolling();
          popupRef.current = null;
          await recheckStatus();
          return;
        }
        await recheckStatus();
      }, 1500);
    } catch (err) {
      setError(extractApiErrorMessage(err, "Could not start Microsoft sign-in."));
    } finally {
      setBusy(false);
    }
  }, [recheckStatus, stopPolling]);

  return (
    <div className="min-h-screen flex items-center justify-center bg-slate-950 px-4">
      <div className="w-full max-w-md rounded-2xl bg-white shadow-xl border border-slate-200 p-8">
        <div className="flex items-start gap-3 mb-4">
          <div className="rounded-lg bg-amber-50 p-2 text-amber-700 border border-amber-100">
            <AlertTriangle size={20} aria-hidden />
          </div>
          <div>
            <h1 className="text-lg font-semibold text-slate-900">{copy.title}</h1>
            <p className="text-sm text-slate-500 mt-0.5">OneDrive access is required to use the dashboard.</p>
          </div>
        </div>

        <p className="text-sm text-slate-700 leading-relaxed">{copy.body}</p>

        {connectedEmail ? (
          <p className="mt-3 text-xs text-slate-500">
            Last connected as <span className="font-mono text-slate-700">{connectedEmail}</span>
          </p>
        ) : null}

        {error ? (
          <div className="mt-4 text-sm text-red-600 bg-red-50 border border-red-100 rounded-lg px-3 py-2">
            {error}
          </div>
        ) : null}

        <div className="mt-6 flex flex-col gap-2">
          <button
            type="button"
            onClick={handleConnect}
            disabled={busy}
            className="inline-flex items-center justify-center gap-2 w-full py-2.5 rounded-lg bg-indigo-600 text-white text-sm font-medium hover:bg-indigo-700 disabled:opacity-60"
          >
            <Plug size={16} aria-hidden />
            {busy ? "Opening Microsoft…" : "Connect Microsoft"}
          </button>
          <button
            type="button"
            onClick={recheckStatus}
            className="inline-flex items-center justify-center gap-2 w-full py-2 rounded-lg bg-white text-slate-700 border border-slate-300 text-sm font-medium hover:bg-slate-50"
          >
            <RefreshCw size={14} aria-hidden />
            I've already signed in — check again
          </button>
          {typeof onLogout === "function" ? (
            <button
              type="button"
              onClick={onLogout}
              className="inline-flex items-center justify-center gap-2 w-full py-2 rounded-lg bg-white text-slate-500 border border-transparent text-xs hover:text-slate-700"
            >
              <LogOut size={14} aria-hidden />
              Sign out
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
