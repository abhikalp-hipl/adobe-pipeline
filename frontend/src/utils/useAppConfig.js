import { useEffect, useState } from "react";

import { getAppConfig } from "../services/api";

/**
 * Fetches GET /config (cached, see services/api.js) and exposes which storage
 * backend is active. Both isServerMode and isOnedriveMode are false until the
 * backend is actually known (while loading, or if the fetch fails) — so
 * mode-specific UI (the Microsoft "Connect" button, the upload button, ...)
 * defaults to hidden rather than guessing, and nothing flashes briefly before
 * disappearing.
 */
export function useAppConfig() {
  const [config, setConfig] = useState(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getAppConfig()
      .then((cfg) => {
        if (!cancelled) setConfig(cfg);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const backend = config?.storage_backend;
  return {
    config: config || { storage_backend: null, max_upload_mb: 100, allowed_upload_extensions: [] },
    isServerMode: backend === "server",
    isOnedriveMode: backend === "onedrive",
    loading: config === null && !failed,
  };
}
