const STORAGE_ALERTS_KEY = "pendingDuplicateAlerts";
const BACKEND_DASHBOARD_URL = "http://127.0.0.1:5000/dashboard";

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/\"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) {
    return "Unknown size";
  }

  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unitIndex = 0;

  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }

  return `${value.toFixed(unitIndex === 0 ? 0 : 2)} ${units[unitIndex]}`;
}

function byId(id) {
  return document.getElementById(id);
}

function getAlerts() {
  return new Promise((resolve) => {
    chrome.storage.local.get([STORAGE_ALERTS_KEY], (result) => {
      resolve(result[STORAGE_ALERTS_KEY] || []);
    });
  });
}

function setStatus(message, isError = false) {
  const status = byId("status");
  status.textContent = message;
  status.className = isError ? "status error" : "status";
}

function renderNoAlerts() {
  byId("content").innerHTML = `
    <div class="empty">No pending duplicate alerts.</div>
  `;
  byId("keepBtn").disabled = true;
  byId("deleteBtn").disabled = true;
}

function renderAlert(alert) {
  const filename = escapeHtml(alert.filename || "Unknown");
  const filesize = escapeHtml(formatBytes(alert.filesize));
  const hashPreview = escapeHtml(`${(alert.sha256 || "").slice(0, 16)}...`);
  const originalFilename = escapeHtml(alert.originalFilename || "Unknown");
  const originalTimestamp = escapeHtml(alert.originalTimestamp || "Unknown");

  byId("content").innerHTML = `
    <p class="title">Duplicate file detected by SHA256 hash</p>
    <div class="card-row"><span>Current file</span><strong>${filename}</strong></div>
    <div class="card-row"><span>Size</span><strong>${filesize}</strong></div>
    <div class="card-row"><span>Hash</span><code>${hashPreview}</code></div>
    <div class="card-row"><span>First seen as</span><strong>${originalFilename}</strong></div>
    <div class="card-row"><span>First seen time</span><strong>${originalTimestamp}</strong></div>
  `;
  byId("keepBtn").disabled = false;
  byId("deleteBtn").disabled = false;
}

async function sendDecision(decision, alert) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(
      {
        type: "resolve_duplicate",
        decision,
        downloadId: alert.downloadId,
        recordId: alert.recordId,
      },
      (response) => {
        if (chrome.runtime.lastError) {
          resolve({ ok: false, error: chrome.runtime.lastError.message });
          return;
        }
        resolve(response || { ok: false, error: "No response from background" });
      }
    );
  });
}

async function refreshView() {
  const alerts = await getAlerts();
  if (!alerts.length) {
    renderNoAlerts();
    setStatus("No action needed.");
    return null;
  }

  const current = alerts[0];
  renderAlert(current);
  setStatus("Choose an action for this duplicate download.");
  return current;
}

document.addEventListener("DOMContentLoaded", async () => {
  let currentAlert = await refreshView();

  byId("keepBtn").addEventListener("click", async () => {
    if (!currentAlert) {
      return;
    }

    byId("keepBtn").disabled = true;
    byId("deleteBtn").disabled = true;
    setStatus("Keeping duplicate file...");

    const result = await sendDecision("keep", currentAlert);
    if (!result.ok) {
      setStatus(`Failed: ${result.error || "Unknown error"}`, true);
    }

    currentAlert = await refreshView();
  });

  byId("deleteBtn").addEventListener("click", async () => {
    if (!currentAlert) {
      return;
    }

    byId("keepBtn").disabled = true;
    byId("deleteBtn").disabled = true;
    setStatus("Removing duplicate file...");

    const result = await sendDecision("delete", currentAlert);
    if (!result.ok) {
      setStatus(`Failed: ${result.error || "Unknown error"}`, true);
    }

    currentAlert = await refreshView();
  });

  byId("dashboardBtn").addEventListener("click", () => {
    chrome.tabs.create({ url: BACKEND_DASHBOARD_URL });
  });
});
