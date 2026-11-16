import { useEffect, useState } from "react";

import { getAppConfig } from "../services/api";

const FALLBACK_CONFIG = { storage_backend: "onedrive", max_upload_mb: 100, allowed_upload_extensions: [] };

/**
 * Fetches GET /config (cached, see services/api.js) and exposes which storage
 * backend is active, so components can hide OneDrive-only UI in server mode.
 * Falls back to "onedrive" (today's behaviour) while loading or on error, so
 * nothing OneDrive-specific disappears before the real value is known.
 */
export function useAppConfig() {
  const [config, setConfig] = useState(null);

  useEffect(() => {
    let cancelled = false;
    getAppConfig()
      .then((cfg) => {
        if (!cancelled) setConfig(cfg);
      })
      .catch(() => {
        if (!cancelled) setConfig(FALLBACK_CONFIG);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const resolved = config || FALLBACK_CONFIG;
  return {
    config: resolved,
    isServerMode: resolved.storage_backend === "server",
    loading: config === null,
  };
}
