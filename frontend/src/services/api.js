import axios from "axios";

const TOKEN_KEY = "app_jwt";

const _viteApiBase = import.meta.env.VITE_API_BASE;
if (import.meta.env.PROD && !_viteApiBase) {
  // VITE_API_BASE is read only at build time (see frontend/.env.example). Falling back
  // silently here would mean every API call in this production build goes to
  // http://localhost:8000 on each VISITOR's own machine, not the server — rebuild with
  // VITE_API_BASE=https://<hostname> npm run build instead.
  // eslint-disable-next-line no-console
  console.error(
    "VITE_API_BASE was not set when this production build was built. API calls will " +
      "incorrectly target http://localhost:8000 on this browser's own machine. " +
      "Rebuild with VITE_API_BASE=https://<hostname> npm run build."
  );
}

export const API_BASE = _viteApiBase || "http://localhost:8000";

const api = axios.create({
  baseURL: API_BASE,
  withCredentials: true,
});

api.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY);
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

export const MICROSOFT_CONNECTION_LOST_EVENT = "microsoft-connection-lost";

const MS_DEPENDENT_PATH_PATTERNS = [
  /\/files(\?|$)/,
  /\/file-content(\?|$)/,
  /\/file-preview-pdf(\?|$)/,
  /\/runs(\/|\?|$)/,
  /\/scheduler(\/|\?|$)/,
  /\/accessibility-detail(\/|\?|$)/,
];

const isMicrosoftDependentRequest = (url) => {
  if (!url || typeof url !== "string") return false;
  return MS_DEPENDENT_PATH_PATTERNS.some((re) => re.test(url));
};

// Requests that legitimately return 401 for reasons other than "the session JWT
// expired" (a failed login attempt), so a 401 there must not force a logout.
const AUTH_EXEMPT_PATH_PATTERNS = [/\/auth\/login(\?|$)/, /\/auth\/dept\/[^/]+\/login(\?|$)/];

const isAuthExemptRequest = (url) => {
  if (!url || typeof url !== "string") return false;
  return AUTH_EXEMPT_PATH_PATTERNS.some((re) => re.test(url));
};

/**
 * Safely extract a human-readable error string from an axios/FastAPI error.
 *
 * FastAPI validation errors (HTTP 422) return `detail` as an array of objects
 * (e.g. `[{ type, loc, msg, ... }]`). Passing that directly into React state
 * and then rendering `{error}` throws "Objects are not valid as a React child"
 * and crashes the tree. Use this helper everywhere we surface API errors.
 */
export const extractApiErrorMessage = (error, fallback = "Request failed.") => {
  const data = error?.response?.data;
  const detail = data?.detail;
  if (typeof detail === "string" && detail.trim()) {
    return detail;
  }
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => {
        if (!item) return "";
        if (typeof item === "string") return item;
        if (typeof item !== "object") return String(item);
        const msg = typeof item.msg === "string" ? item.msg : "";
        const loc = Array.isArray(item.loc)
          ? item.loc.filter((p) => p !== "body" && p !== undefined && p !== null).join(".")
          : "";
        if (loc && msg) return `${loc}: ${msg}`;
        return msg || "";
      })
      .filter(Boolean);
    if (messages.length) return messages.join("; ");
  }
  if (detail && typeof detail === "object" && typeof detail.msg === "string") {
    return detail.msg;
  }
  const message = data?.message;
  if (typeof message === "string" && message.trim()) {
    return message;
  }
  if (typeof error?.message === "string" && error.message.trim()) {
    return error.message;
  }
  return fallback;
};

api.interceptors.response.use(
  (response) => response,
  (error) => {
    const status = error?.response?.status;
    const url = error?.config?.url || "";
    const detailText = extractApiErrorMessage(error, "");
    const looksLikeMsFailure =
      status === 401 || status === 502 ||
      (typeof detailText === "string" && /microsoft|onedrive|graph|token/i.test(detailText));
    // Only onedrive mode has a Microsoft connection to lose. In server mode (or before
    // GET /config has resolved) these same paths can only 401/502 for an expired session
    // or a real storage failure, never a disconnected Microsoft account.
    const isOnedrive = getCachedAppConfig()?.storage_backend === "onedrive";
    if (isOnedrive && looksLikeMsFailure && isMicrosoftDependentRequest(url) && typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent(MICROSOFT_CONNECTION_LOST_EVENT));
    } else if (status === 401 && !isAuthExemptRequest(url) && typeof window !== "undefined") {
      // Our own session JWT is invalid or expired: clear it and send the user back to login.
      localStorage.removeItem(TOKEN_KEY);
      if (window.location.pathname !== "/login") {
        window.location.href = "/login";
      }
    }
    return Promise.reject(error);
  }
);

export const setAppJwt = (token) => {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
};

export const getAppJwt = () => localStorage.getItem(TOKEN_KEY);

export const parseJwtPayload = (token) => {
  if (!token || typeof token !== "string") return null;
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    return null;
  }
};

export const DASHBOARD_SESSION_CACHE_PREFIXES = [
  "dashboard_runs_cache_v1",
  "dashboard_files_cache_v1",
  "dashboard_updated_at_cache_v1",
  "dashboard_run_files_by_id_cache_v1",
  "dashboard_folder_files_cache_v1",
];

export const getDeptCacheScope = () => {
  const payload = parseJwtPayload(getAppJwt());
  if (!payload) return "anonymous";
  if (payload.department_id != null) return String(payload.department_id);
  if (payload.role) return String(payload.role);
  return "anonymous";
};

export const dashboardScopedCacheKey = (baseKey) => `${baseKey}_${getDeptCacheScope()}`;

export const clearDashboardSessionCache = () => {
  if (typeof window === "undefined") return;
  const keysToRemove = [];
  for (let i = 0; i < window.sessionStorage.length; i += 1) {
    const key = window.sessionStorage.key(i);
    if (!key) continue;
    if (
      DASHBOARD_SESSION_CACHE_PREFIXES.some(
        (prefix) => key === prefix || key.startsWith(`${prefix}_`)
      )
    ) {
      keysToRemove.push(key);
    }
  }
  keysToRemove.forEach((key) => window.sessionStorage.removeItem(key));
};

export const loginApp = async (username, password) => {
  const response = await api.post("/auth/login", { username, password });
  return response.data;
};

/**
 * Public, unauthenticated config: which storage backend is active and the
 * browser-upload limits. Safe to call before login (e.g. to decide whether
 * to render the OneDrive "Connect" UI at all). Cached for the page's lifetime
 * (the backend is only one process/.env reload away from changing).
 */
let _appConfigPromise = null;
let _appConfigCache = null;

export const getAppConfig = async () => {
  if (!_appConfigPromise) {
    _appConfigPromise = api
      .get("/config")
      .then((response) => {
        _appConfigCache = response.data;
        return _appConfigCache;
      })
      .catch((err) => {
        _appConfigPromise = null;
        throw err;
      });
  }
  return _appConfigPromise;
};

/** Synchronous read of the last-fetched config, or null if GET /config hasn't resolved yet. */
export const getCachedAppConfig = () => _appConfigCache;

/** Browser upload into the department's intake folder (server storage mode only). */
export const uploadIntakeFile = async (file) => {
  const formData = new FormData();
  formData.append("file", file);
  const response = await api.post("/files/upload", formData, {
    headers: { "Content-Type": "multipart/form-data" },
  });
  return response.data;
};

export const getScheduler = async () => {
  const response = await api.get("/scheduler");
  return response.data;
};

/**
 * Open a Server-Sent Events stream of scheduler/pipeline lifecycle updates.
 *
 * The browser EventSource API cannot send custom headers, so the JWT is
 * passed as a query parameter. The backend also accepts a Bearer header for
 * non-browser callers.
 *
 * @param {{ onEvent: (payload: object) => void, onError?: (err: Event) => void }} options
 * @returns {() => void} disposer that closes the stream
 */
export const subscribeSchedulerEvents = ({ onEvent, onError } = {}) => {
  if (typeof window === "undefined" || typeof window.EventSource !== "function") {
    return () => {};
  }
  const token = getAppJwt();
  if (!token) {
    return () => {};
  }
  const url = `${API_BASE}/scheduler/events?token=${encodeURIComponent(token)}`;
  const source = new window.EventSource(url, { withCredentials: false });
  source.onmessage = (event) => {
    if (!event?.data) return;
    try {
      const payload = JSON.parse(event.data);
      onEvent?.(payload);
    } catch {
      // ignore malformed frames
    }
  };
  source.onerror = (err) => {
    onError?.(err);
    // EventSource auto-reconnects on transient errors; we don't close it here.
  };
  return () => {
    try {
      source.close();
    } catch {
      // ignore
    }
  };
};

export const updateScheduler = async ({ interval, schedule_enabled = true }) => {
  const response = await api.post("/scheduler/interval", { interval, schedule_enabled });
  return response.data;
};

export const runNow = async () => {
  const response = await api.post("/scheduler/run-now");
  return response.data;
};

export const getFiles = async (folder) => {
  const response = await api.get("/files", { params: { folder } });
  return response.data || [];
};

export const getFileContent = async (id) => {
  const response = await api.get("/file-content", { params: { id } });
  return response.data;
};

export const getFileContentArrayBuffer = async (id) => {
  const response = await api.get("/file-content", {
    params: { id },
    responseType: "arraybuffer",
  });
  return response.data;
};

export const revokeObjectUrl = (url) => {
  if (url && String(url).startsWith("blob:")) {
    URL.revokeObjectURL(url);
  }
};

export const fetchAuthenticatedFileBlobUrl = async (id) => {
  const response = await api.get("/file-content", {
    params: { id },
    responseType: "blob",
  });
  const contentType = response.headers["content-type"] || "application/octet-stream";
  const blob =
    response.data instanceof Blob ? response.data : new Blob([response.data], { type: contentType });
  return URL.createObjectURL(blob);
};

export const downloadAuthenticatedFile = async (id, filename = "download") => {
  const blobUrl = await fetchAuthenticatedFileBlobUrl(id);
  const anchor = document.createElement("a");
  anchor.href = blobUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  revokeObjectUrl(blobUrl);
};

export const openAuthenticatedFileInNewTab = async (id) => {
  const blobUrl = await fetchAuthenticatedFileBlobUrl(id);
  const opened = window.open(blobUrl, "_blank", "noopener,noreferrer");
  if (!opened) {
    revokeObjectUrl(blobUrl);
    throw new Error("Popup blocked. Allow popups for this site to open the file.");
  }
  window.setTimeout(() => revokeObjectUrl(blobUrl), 60_000);
};

export const fetchAuthenticatedPreviewPdfBlobUrl = async (id) => {
  const response = await api.get("/file-preview-pdf", {
    params: { id },
    responseType: "blob",
  });
  const blob =
    response.data instanceof Blob ? response.data : new Blob([response.data], { type: "application/pdf" });
  return URL.createObjectURL(blob);
};

export const getEmailGroup = async () => {
  const response = await api.get("/email-group");
  return response.data || [];
};

export const addEmailGroup = async (email) => {
  const response = await api.post("/email-group", { email });
  return response.data;
};

export const deleteEmailGroup = async (id) => {
  await api.delete(`/email-group/${encodeURIComponent(id)}`);
};

export const getRunFiles = async (runId) => {
  const response = await api.get(`/runs/${encodeURIComponent(runId)}/files`);
  return response.data || [];
};

/**
 * Atomic snapshot of the most recent runs + their files in one request.
 *
 * Backed by `GET /runs/recent-files?limit=N`. Used by the realtime dashboard
 * so we never fan-out N parallel `/runs/{id}/files` calls and never end up
 * showing a partial subset of files during a refresh.
 *
 * Response shape: `[{ run_id, run_metadata, files }]`, ordered newest-first.
 */
export const getRecentRunFiles = async ({ limit = 20 } = {}) => {
  const response = await api.get("/runs/recent-files", { params: { limit } });
  return Array.isArray(response.data) ? response.data : [];
};

/**
 * Paginated, files-free run history. Backed by `GET /runs/history`. The
 * runs/history page calls this when the user navigates pages; expansion of
 * a row still goes through `getRunFiles(runId)` lazily.
 *
 * Response shape: `{ items, total, page, page_size, total_pages }`.
 */
export const getRunsHistory = async ({ page = 1, pageSize = 20 } = {}) => {
  const response = await api.get("/runs/history", {
    params: { page, page_size: pageSize },
  });
  return (
    response.data || {
      items: [],
      total: 0,
      page,
      page_size: pageSize,
      total_pages: 1,
    }
  );
};

export const getAccessibilityDetail = async (pdfId, jsonId) => {
  const response = await api.get("/accessibility-detail", {
    params: { pdf_id: pdfId, json_id: jsonId },
  });
  return response.data;
};

export const downloadAccessibilityReportXlsx = async (pdfId, jsonId) => {
  const response = await api.get("/accessibility-detail/export", {
    params: { pdf_id: pdfId, json_id: jsonId },
    responseType: "blob",
  });
  return response.data;
};

export const normalizeRunFiles = (files) =>
  (Array.isArray(files) ? files : []).map((file) => ({
    name: file?.name || file?.file_name || "",
    status: file?.status || "FAILED",
    error: file?.error || file?.error_message || "",
    outputs: {
      pdf_url: file?.outputs?.pdf_url || null,
      json_url: file?.outputs?.json_url || null,
      xlsx_url: file?.outputs?.xlsx_url || null,
    },
    accessibility: {
      passed: Number(file?.accessibility?.passed || 0),
      failed: Number(file?.accessibility?.failed || 0),
      manual: Number(file?.accessibility?.manual || 0),
    },
    created_at: file?.created_at || "",
  }));

export const getSettings = async () => {
  const response = await api.get("/settings");
  return response.data;
};

export const saveSettings = async ({ eod_time, enabled }) => {
  const response = await api.post("/settings", { eod_time, enabled });
  return response.data;
};

export const getAdminDepartments = async () => {
  const response = await api.get("/admin/departments");
  return response.data || [];
};

export const createAdminDepartment = async (body) => {
  const response = await api.post("/admin/departments", body);
  return response.data;
};

export const deleteAdminDepartment = async (id) => {
  await api.delete(`/admin/departments/${encodeURIComponent(id)}`);
};

export const getAdminDepartment = async (id) => {
  const response = await api.get(`/admin/departments/${encodeURIComponent(id)}`);
  return response.data;
};

export const updateAdminDepartment = async (id, body) => {
  const response = await api.put(`/admin/departments/${encodeURIComponent(id)}`, body);
  return response.data;
};

export const getDepartmentMe = async () => {
  const response = await api.get("/departments/me");
  return response.data;
};

export const getDepartmentMicrosoftStatus = async () => {
  const response = await api.get("/departments/me/microsoft-status");
  return response.data;
};

export const updateDepartmentMe = async (body) => {
  const response = await api.put("/departments/me", body);
  return response.data;
};

/**
 * Begin Microsoft OAuth for a department from the admin panel. Requires the
 * super admin's Bearer token (the endpoint is authenticated), so this must be
 * called before opening the popup — the returned URL (Microsoft's own) is
 * what gets opened, not this one.
 */
export const startMicrosoftLoginForDept = async (departmentId) => {
  const response = await api.get(`/auth/dept/${encodeURIComponent(departmentId)}/login`);
  return response.data;
};

export const startMicrosoftLoginForMe = async () => {
  const response = await api.get("/auth/me/microsoft/login");
  return response.data;
};
