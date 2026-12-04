import React from "react";
import { CheckCircle, XCircle } from "lucide-react";

export default function UploadResultModal({ result, onClose }) {
  if (!result) {
    return null;
  }

  if (result.results) {
    const { results } = result;
    const successCount = results.filter((item) => item.ok).length;
    const allOk = successCount === results.length;

    return (
      <div
        className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
        onClick={onClose}
        role="presentation"
      >
        <div
          className="w-full max-w-sm rounded-2xl bg-white p-6 text-center shadow-xl"
          onClick={(event) => event.stopPropagation()}
          role="presentation"
        >
          <div
            className={`mx-auto mb-4 flex h-14 w-14 items-center justify-center rounded-full ${
              allOk ? "bg-emerald-50 text-emerald-600" : "bg-red-50 text-red-600"
            }`}
          >
            {allOk ? <CheckCircle size={28} aria-hidden /> : <XCircle size={28} aria-hidden />}
          </div>
          <h3 className="text-lg font-semibold text-gray-900">
            {allOk ? "Upload successful" : `${successCount} of ${results.length} uploaded`}
          </h3>
          <ul className="mt-3 max-h-56 divide-y divide-gray-100 overflow-auto rounded-lg border border-gray-100 text-left">
            {results.map((item, index) => (
              <li key={`${item.filename}-${index}`} className="flex items-start gap-2 px-3 py-2">
                {item.ok ? (
                  <CheckCircle size={14} className="mt-0.5 shrink-0 text-emerald-600" aria-hidden />
                ) : (
                  <XCircle size={14} className="mt-0.5 shrink-0 text-red-600" aria-hidden />
                )}
                <div className="min-w-0">
                  <p className="truncate text-xs font-medium text-gray-700" title={item.filename}>
                    {item.filename}
                  </p>
                  {!item.ok && <p className="text-xs text-red-600">{item.message}</p>}
                </div>
              </li>
            ))}
          </ul>
          <button
            type="button"
            onClick={onClose}
            className={`mt-5 w-full rounded-lg px-4 py-2 text-sm font-medium text-white transition-colors ${
              allOk ? "bg-emerald-600 hover:bg-emerald-700" : "bg-gray-800 hover:bg-gray-900"
            }`}
          >
            {allOk ? "Done" : "Close"}
          </button>
        </div>
      </div>
    );
  }

  const isSuccess = result.ok;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      onClick={onClose}
      role="presentation"
    >
      <div
        className="w-full max-w-sm rounded-2xl bg-white p-6 text-center shadow-xl"
        onClick={(event) => event.stopPropagation()}
        role="presentation"
      >
        <div
          className={`mx-auto mb-4 flex h-14 w-14 items-center justify-center rounded-full ${
            isSuccess ? "bg-emerald-50 text-emerald-600" : "bg-red-50 text-red-600"
          }`}
        >
          {isSuccess ? <CheckCircle size={28} aria-hidden /> : <XCircle size={28} aria-hidden />}
        </div>
        <h3 className="text-lg font-semibold text-gray-900">
          {isSuccess ? "Upload successful" : "Upload failed"}
        </h3>
        <p className={`mt-2 text-sm ${isSuccess ? "text-gray-600" : "text-red-600"}`}>{result.message}</p>
        {result.filename && <p className="mt-1 truncate text-xs text-gray-400" title={result.filename}>{result.filename}</p>}
        <button
          type="button"
          onClick={onClose}
          className={`mt-5 w-full rounded-lg px-4 py-2 text-sm font-medium text-white transition-colors ${
            isSuccess ? "bg-emerald-600 hover:bg-emerald-700" : "bg-gray-800 hover:bg-gray-900"
          }`}
        >
          {isSuccess ? "Done" : "Close"}
        </button>
      </div>
    </div>
  );
}
