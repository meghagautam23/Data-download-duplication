const BACKEND_BASE_URL = "http://127.0.0.1:5000";
const STORAGE_ALERTS_KEY = "pendingDuplicateAlerts";
const NOTIFICATION_PREFIX = "duplicate-alert-";

function getBasename(filePath) {
  if (!filePath || typeof filePath !== "string") {
    return "unknown";
  }
  const parts = filePath.split(/[\\/]/);
  return parts[parts.length - 1] || "unknown";
}

function logInfo(message, payload) {
  if (payload !== undefined) {
    console.log(`[DuplicateAlert] ${message}`, payload);
  } else {
    console.log(`[DuplicateAlert] ${message}`);
  }
}

function logError(message, payload) {
  if (payload !== undefined) {
    console.error(`[DuplicateAlert] ${message}`, payload);
  } else {
    console.error(`[DuplicateAlert] ${message}`);
  }
}

async function backendRequest(path, method = "GET", body = null) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);

  try {
    const response = await fetch(`${BACKEND_BASE_URL}${path}`, {
      method,
      headers: {
        "Content-Type": "application/json",
      },
      body: body ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    });

    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || `HTTP ${response.status}`);
    }

    return data;
  } finally {
    clearTimeout(timeout);
  }
}

function storageGet(key) {
  return new Promise((resolve) => {
    chrome.storage.local.get([key], (result) => resolve(result[key]));
  });
}

function storageSet(obj) {
  return new Promise((resolve) => {
    chrome.storage.local.set(obj, () => resolve());
  });
}

function withDownload(downloadId) {
  return new Promise((resolve) => {
    chrome.downloads.search({ id: downloadId }, (items) => {
      resolve(items && items.length ? items[0] : null);
    });
  });
}

function tryPauseDownload(downloadId) {
  return new Promise((resolve) => {
    chrome.downloads.pause(downloadId, () => {
      resolve(chrome.runtime.lastError ? false : true);
    });
  });
}

function cancelDownload(downloadId) {
  return new Promise((resolve) => {
    chrome.downloads.cancel(downloadId, () => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, error: chrome.runtime.lastError.message });
        return;
      }
      resolve({ ok: true });
    });
  });
}

function removeDownloadedFile(downloadId) {
  return new Promise((resolve) => {
    chrome.downloads.removeFile(downloadId, () => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, error: chrome.runtime.lastError.message });
        return;
      }
      resolve({ ok: true });
    });
  });
}

function eraseDownloadHistory(downloadId) {
  return new Promise((resolve) => {
    chrome.downloads.erase({ id: downloadId }, () => resolve());
  });
}

async function enqueueDuplicateAlert(alert) {
  const existing = (await storageGet(STORAGE_ALERTS_KEY)) || [];
  existing.push(alert);
  await storageSet({ [STORAGE_ALERTS_KEY]: existing });
}

async function dequeueDuplicateAlert(downloadId) {
  const existing = (await storageGet(STORAGE_ALERTS_KEY)) || [];
  const updated = existing.filter((item) => item.downloadId !== downloadId);
  await storageSet({ [STORAGE_ALERTS_KEY]: updated });
}

async function showDuplicatePopup() {
  chrome.windows.create({
    url: chrome.runtime.getURL("popup.html"),
    type: "popup",
    width: 420,
    height: 430,
  });
}

function showNotification(title, message, notificationId) {
  chrome.notifications.create(notificationId, {
    type: "basic",
    iconUrl: "icons/icon128.png",
    title,
    message,
    priority: 2,
  });
}

async function handleCompletedDownload(downloadId) {
  const item = await withDownload(downloadId);
  if (!item) {
    logError("Download item not found", { downloadId });
    return;
  }

  const filePath = item.filename;
  if (!filePath) {
    logError("Download has no filename/path", { downloadId });
    return;
  }

  const payload = {
    download_id: item.id,
    filename: getBasename(filePath),
    file_path: filePath,
    url: item.finalUrl || item.url,
    original_url: item.url,
    mime: item.mime,
    start_time: item.startTime,
    end_time: new Date().toISOString(),
    danger: item.danger,
  };

  try {
    const result = await backendRequest("/api/v1/downloads/analyze", "POST", payload);

    if (result.duplicate) {
      await tryPauseDownload(downloadId);

      const duplicateOf = result.duplicate_of || {};
      const alert = {
        downloadId,
        recordId: result.record.id,
        filename: result.record.filename,
        filesize: result.record.filesize,
        sha256: result.record.sha256,
        currentPath: filePath,
        currentUrl: payload.url,
        originalFilename: duplicateOf.filename || "unknown",
        originalTimestamp: duplicateOf.timestamp || "unknown",
      };

      await enqueueDuplicateAlert(alert);

      showNotification(
        "Duplicate Download Detected",
        `${alert.filename} matches an existing file hash. Review action in popup.`,
        `${NOTIFICATION_PREFIX}${downloadId}`
      );

      await showDuplicatePopup();
      logInfo("Duplicate detected and queued", alert);
    } else {
      logInfo("Unique file stored", { filename: result.record.filename, sha256: result.record.sha256 });
    }
  } catch (error) {
    logError("Failed to analyze completed download", { error: error.message, downloadId, filePath });

    showNotification(
      "Duplicate Check Error",
      `Could not analyze ${getBasename(filePath)}.`,
      `${NOTIFICATION_PREFIX}error-${downloadId}`
    );
  }
}

async function handleInterruptedDownload(downloadId, errorCode) {
  const item = await withDownload(downloadId);
  if (!item) {
    return;
  }

  const payload = {
    download_id: item.id,
    filename: getBasename(item.filename),
    file_path: item.filename,
    url: item.finalUrl || item.url,
    filesize: item.fileSize,
    error: errorCode || "unknown",
  };

  try {
    await backendRequest("/api/v1/downloads/interrupted", "POST", payload);
    logInfo("Interrupted download logged", payload);
  } catch (error) {
    logError("Failed to log interrupted download", { error: error.message, downloadId });
  }
}

chrome.downloads.onChanged.addListener((delta) => {
  if (delta.state && delta.state.current === "complete") {
    handleCompletedDownload(delta.id);
    return;
  }

  if (delta.state && delta.state.current === "interrupted") {
    const errorCode = delta.error ? delta.error.current : "unknown";
    handleInterruptedDownload(delta.id, errorCode);
  }
});

chrome.notifications.onClicked.addListener((notificationId) => {
  if (notificationId.startsWith(NOTIFICATION_PREFIX)) {
    showDuplicatePopup();
  }
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.type !== "resolve_duplicate") {
    return;
  }

  (async () => {
    const { decision, downloadId, recordId } = message;

    if (!["keep", "delete"].includes(decision)) {
      sendResponse({ ok: false, error: "Invalid decision" });
      return;
    }

    try {
      if (decision === "delete") {
        const item = await withDownload(downloadId);

        if (item && item.state === "in_progress") {
          await cancelDownload(downloadId);
        } else {
          const removed = await removeDownloadedFile(downloadId);
          if (!removed.ok) {
            throw new Error(removed.error || "Unable to remove duplicate file");
          }
          await eraseDownloadHistory(downloadId);
        }
      }

      await backendRequest("/api/v1/downloads/decision", "POST", {
        record_id: recordId,
        decision,
      });

      await dequeueDuplicateAlert(downloadId);
      sendResponse({ ok: true });
    } catch (error) {
      logError("Failed to resolve duplicate", { error: error.message, downloadId, decision });
      sendResponse({ ok: false, error: error.message });
    }
  })();

  return true;
});
