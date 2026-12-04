// src/api/client.js
const ENV = import.meta.env || {};
const API_BASE = (ENV.VITE_API_BASE || "").replace(/\/$/, "");

function apiMediaUrl(value) {
  if (!value || /^(https?:|blob:|data:)/i.test(value)) return value;
  return `${API_BASE}${value.startsWith("/") ? value : `/${value}`}`;
}

/**
 * AI captions are stored bilingual as "français / english"; the UI shows the
 * French part. Returns "" when the photo has not been enriched.
 */
export function aiCaptionFr(photo) {
  const value = String(photo?.ai_caption || "").trim();
  return value.split(" / ")[0].trim();
}

function normalizePhotos(payload) {
  return {
    ...payload,
    results: (payload?.results || []).map((photo) => ({
      ...photo,
      url: apiMediaUrl(photo.url),
      aiCaption: aiCaptionFr(photo),
      aiTags: photo.ai_tags || [],
    })),
    images: (payload?.images || []).map((photo) => ({
      ...photo,
      url: apiMediaUrl(photo.url),
    })),
  };
}

function normalizePhoto(photo) {
  return {
    ...photo,
    url: apiMediaUrl(photo.url),
    name: photo.original_filename || photo.name || "Image",
    dimensions:
      photo.width && photo.height ? `${photo.width} × ${photo.height}` : undefined,
    size:
      Number.isFinite(photo.byte_size) && photo.byte_size >= 0
        ? `${(photo.byte_size / 1024 / 1024).toFixed(2)} MB`
        : undefined,
    format: photo.content_type,
    library: photo.library_name,
    shooting: photo.shooting_name,
    description: photo.caption,
    aiCaption: aiCaptionFr(photo),
    aiTags: photo.ai_tags || [],
    enrichmentStatus: photo.enrichment_status || null,
  };
}

/** -----------------------------
 * Auth
 * ----------------------------- */
function authHeaders() {
  const token = localStorage.getItem("mpx_token");
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** -----------------------------
 * Helpers (timeout + request)
 * - gère JSON / text / blob
 * - gère FormData (ne met pas Content-Type)
 * - gère erreurs proprement
 * ----------------------------- */
async function fetchWithTimeout(url, options = {}, timeoutMs = 30000) {
  const ctrl = new AbortController();
  const id = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: ctrl.signal });
  } finally {
    clearTimeout(id);
  }
}

async function readError(res) {
  // essaie json -> sinon text
  const ct = res.headers.get("content-type") || "";
  try {
    if (ct.includes("application/json")) {
      const j = await res.json();
      return j?.detail || j?.message || JSON.stringify(j);
    }
    return await res.text();
  } catch {
    return `HTTP ${res.status}`;
  }
}

async function request(
  path,
  {
    method = "GET",
    headers = {},
    body,
    timeoutMs = 30000,
    responseType = "json", // "json" | "blob" | "text"
  } = {}
) {
  const url = `${API_BASE}${path}`;

  const isFormData = body instanceof FormData;
  const mergedHeaders = {
    ...authHeaders(),
    ...headers,
  };

  // Important: si FormData, ne PAS forcer Content-Type
  if (!isFormData && body && typeof body === "object" && !(body instanceof Blob)) {
    mergedHeaders["Content-Type"] = mergedHeaders["Content-Type"] || "application/json";
  }

  const payload =
    !body
      ? undefined
      : isFormData
      ? body
      : mergedHeaders["Content-Type"]?.includes("application/json")
      ? JSON.stringify(body)
      : body;

  const res = await fetchWithTimeout(
    url,
    {
      method,
      headers: mergedHeaders,
      body: payload,
    },
    timeoutMs
  );

  if (!res.ok) {
    const msg = await readError(res);
    throw new Error(msg);
  }

  if (responseType === "blob") return await res.blob();
  if (responseType === "text") return await res.text();

  // json par défaut
  // certains endpoints peuvent renvoyer 204 No Content
  if (res.status === 204) return null;
  return await res.json();
}

/** =========================================================
 * SEARCH
 * ========================================================= */
export async function searchImages({
  mode,
  query,
  imageFiles,
  libraryId,
  shootingId,
  referenceLogic = "rrf",
  limit,
  useVlm = false,
}) {
  const formData = new FormData();
  formData.append("mode", mode);
  formData.append("query", query || "");
  formData.append("reference_logic", referenceLogic);
  if (libraryId) formData.append("library_id", libraryId);
  if (shootingId) formData.append("shooting_id", shootingId);
  if (Number.isInteger(limit)) formData.append("limit", String(limit));
  formData.append("use_vlm", String(useVlm));

  if (imageFiles?.length) {
    imageFiles.forEach((file) => formData.append("images", file));
  }

  const response = await request("/api/v1/search", {
    method: "POST",
    body: formData,
    timeoutMs: 240000,
  });
  return normalizePhotos(response);
}

export async function uploadImages(files, { libraryId } = {}) {
  const formData = new FormData();
  (files || []).forEach((f) => formData.append("files", f));
  if (libraryId) {
    formData.append("library_id", libraryId);
  }

  const response = await request("/api/v1/photos/upload", {
    method: "POST",
    body: formData,
    timeoutMs: 600000, // upload peut être long
  });
  return normalizePhotos(response);
}

/** =========================================================
 * LIBRARIES / PHOTOS / INDEXING
 * ========================================================= */
export async function listLibraries() {
  return await request("/api/v1/libraries", { method: "GET", timeoutMs: 30000 });
}

export async function createLibrary(payload) {
  return await request("/api/v1/libraries", {
    method: "POST",
    body: payload,
    timeoutMs: 30000,
  });
}

export async function deleteLibrary(libraryId) {
  return await request(`/api/v1/libraries/${encodeURIComponent(libraryId)}`, {
    method: "DELETE",
    timeoutMs: 30000,
  });
}

export async function assignPhotosToLibrary(photoIds, libraryId) {
  return await request("/api/v1/photos/assign", {
    method: "POST",
    body: {
      photo_ids: photoIds,
      library_id: libraryId || null,
    },
    timeoutMs: 60000,
  });
}

export async function deletePhoto(photoId) {
  return await request(`/api/v1/photos/${encodeURIComponent(photoId)}`, {
    method: "DELETE",
    timeoutMs: 60000,
  });
}

export async function clearLibraryPhotos(libraryId) {
  return await request(
    `/api/v1/libraries/${encodeURIComponent(libraryId)}/photos`,
    {
      method: "DELETE",
      timeoutMs: 60000,
    }
  );
}

export async function clearUnassignedPhotos() {
  return await request("/api/v1/photos/unassigned", {
    method: "DELETE",
    timeoutMs: 60000,
  });
}

export async function listPhotos({
  libraryId,
  shootingId,
  status,
  limit = 500,
  offset = 0,
} = {}) {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  if (libraryId) params.set("library_id", libraryId);
  if (shootingId) params.set("shooting_id", shootingId);
  if (status) params.set("status", status);
  const response = await request(`/api/v1/photos?${params.toString()}`, {
    method: "GET",
    timeoutMs: 30000,
  });
  return {
    ...response,
    photos: (response?.photos || []).map(normalizePhoto),
  };
}

export async function getIndexStatus() {
  return await request("/api/v1/index/status", {
    method: "GET",
    timeoutMs: 30000,
  });
}

export async function filterPhotos(filters) {
  const response = await request("/api/v1/photos/filter", {
    method: "POST",
    body: filters,
    timeoutMs: 30000,
  });
  return {
    ...response,
    photos: (response?.photos || []).map(normalizePhoto),
  };
}

export async function askAssistant(message, mode = "techniques", history = []) {
  return await request("/api/v1/assistant", {
    method: "POST",
    body: { message, mode, history },
    timeoutMs: 300000,
  });
}

/**
 * Grounded question answering over the photo library (multimodal RAG).
 * Citations point to retrieved photos only; found=false means abstention.
 */
export async function askPhotos(question, { libraryId, maxPhotos } = {}) {
  const body = { question };
  if (libraryId) body.library_id = libraryId;
  if (maxPhotos) body.max_photos = maxPhotos;
  const response = await request("/api/v1/ask", {
    method: "POST",
    body,
    timeoutMs: 300000,
  });
  return {
    ...response,
    citations: (response?.citations || []).map((citation) => ({
      ...citation,
      url: apiMediaUrl(citation.url),
    })),
  };
}

const EVENT_SEPARATOR = "\n\n";

function withMediaUrls(items) {
  return (items || []).map((item) => ({ ...item, url: apiMediaUrl(item.url) }));
}

/**
 * Two-speed ask (Server-Sent Events): `onRetrieval` receives the evidence
 * photos as soon as they are found (~1 s), the promise resolves with the
 * written answer (~30 s with a local model on CPU).
 */
export async function askPhotosStream(question, { libraryId, maxPhotos, onRetrieval } = {}) {
  const body = { question };
  if (libraryId) body.library_id = libraryId;
  if (maxPhotos) body.max_photos = maxPhotos;
  const response = await fetch(`${API_BASE}/api/v1/ask/stream`, {
    method: "POST",
    headers: { ...authHeaders(), "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify(body),
  });
  if (!response.ok || !response.body) {
    throw new Error(`Assistant indisponible (HTTP ${response.status})`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let answer = null;
  for (;;) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
    let boundary = buffer.indexOf(EVENT_SEPARATOR);
    while (boundary !== -1) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      const event = /^event: (.*)$/m.exec(block)?.[1];
      const data = JSON.parse(/^data: (.*)$/m.exec(block)?.[1] || "{}");
      if (event === "retrieval") {
        onRetrieval?.({ ...data, photos: withMediaUrls(data.photos) });
      } else if (event === "answer") {
        answer = { ...data, citations: withMediaUrls(data.citations) };
      } else if (event === "error") {
        throw new Error(typeof data.detail === "string" ? data.detail : "Assistant indisponible");
      }
      boundary = buffer.indexOf(EVENT_SEPARATOR);
    }
    if (done) break;
  }
  if (!answer) throw new Error("Réponse incomplète de l'assistant");
  return answer;
}

/** =========================================================
 * RATING / FEEDBACK
 * ========================================================= */
export async function submitRatingComment({ featureName, rating, comment }) {
  const payload = {
    feature: featureName,
    rating,
    comment,
  };

  return await request("/ratings", {
    method: "POST",
    body: payload,
    timeoutMs: 30000,
  });
}

/** =========================================================
 * SHOOTINGS
 * ========================================================= */
export async function listShootings() {
  return await request("/api/v1/shootings", { method: "GET", timeoutMs: 30000 });
}

export async function createShooting(payload) {
  return await request("/api/v1/shootings", { method: "POST", body: payload, timeoutMs: 30000 });
}

export async function deleteShooting(shootingId) {
  return await request(`/api/v1/shootings/${shootingId}`, { method: "DELETE", timeoutMs: 30000 });
}

export async function assignPhotosToShooting(photoIds, shootingId) {
  return await request(`/api/v1/shootings/${encodeURIComponent(shootingId)}/photos`, {
    method: "POST",
    body: { photo_ids: photoIds },
    timeoutMs: 60000,
  });
}

/** =========================================================
 * CLUSTERING
 * ========================================================= */
export async function runClustering(shootingId, params = {}) {
  return await request(`/shootings/${shootingId}/cluster/run`, {
    method: "POST",
    body: params,
    timeoutMs: 60000,
  });
}

export async function getJob(jobId) {
  return await request(`/api/v1/jobs/${jobId}`, { method: "GET", timeoutMs: 30000 });
}

export async function getClusterResult(shootingId) {
  return await request(`/shootings/${shootingId}/cluster/result`, {
    method: "GET",
    timeoutMs: 60000,
  });
}

export async function updateCluster(shootingId, clusterId, payload) {
  return await request(`/shootings/${shootingId}/cluster/${clusterId}`, {
    method: "PATCH",
    body: payload,
    timeoutMs: 30000,
  });
}

/** Exports (JSON/CSV/ZIP etc.) */
export async function exportClusters(shootingId, format = "json", clusterId = null) {
  const path =
    clusterId == null
      ? `/shootings/${shootingId}/cluster/export?format=${format}`
      : `/shootings/${shootingId}/cluster/${clusterId}/export?format=${format}`;

  return await request(path, {
    method: "GET",
    responseType: "blob",
    timeoutMs: 60000,
  });
}
