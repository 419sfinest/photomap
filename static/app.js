(() => {
  const fileInput = document.getElementById("file-input");
  const dropzone = document.querySelector(".dropzone");
  const statusEl = document.getElementById("status");
  const uploadLog = document.getElementById("upload-log");
  const iphoneTip = document.getElementById("iphone-tip");
  const progressWrap = document.getElementById("progress-wrap");
  const progressBar = document.getElementById("progress-bar");
  const progressLabel = document.getElementById("progress-label");
  const gpsList = document.getElementById("gps-list");
  const noGpsList = document.getElementById("nogps-list");
  const gpsEmpty = document.getElementById("gps-empty");
  const noGpsEmpty = document.getElementById("nogps-empty");
  const hint = document.getElementById("map-hint");
  const cameraBtn = document.getElementById("camera-btn");
  const cameraInput = document.getElementById("camera-input");
  const cameraStatus = document.getElementById("camera-status");

  const map = L.map("map", { scrollWheelZoom: true }).setView([39.8, -98.5], 4);
  window.__photomapMap = map;
  const BASEMAP_KEY = "photomap.basemap";
  const osmLayer = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
  });
  const satelliteLayer = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    {
      maxZoom: 19,
      maxNativeZoom: 19,
      attribution: "Tiles &copy; Esri &mdash; Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community",
    }
  );

  function readBasemapPref() {
    try {
      return localStorage.getItem(BASEMAP_KEY) === "satellite" ? "satellite" : "map";
    } catch (err) {
      return "map";
    }
  }

  function writeBasemapPref(value) {
    try {
      localStorage.setItem(BASEMAP_KEY, value);
    } catch (err) {
      /* private mode / blocked storage */
    }
  }

  const initialBasemap = readBasemapPref();
  (initialBasemap === "satellite" ? satelliteLayer : osmLayer).addTo(map);

  const LayerToggle = L.Control.extend({
    options: { position: "topright" },
    onAdd(mapRef) {
      const wrap = L.DomUtil.create("div", "leaflet-control layer-toggle");
      const btn = L.DomUtil.create("button", "layer-toggle-btn", wrap);
      btn.type = "button";

      const isSatellite = () => mapRef.hasLayer(satelliteLayer);

      const syncLabel = () => {
        const sat = isSatellite();
        btn.textContent = sat ? "Map" : "Satellite";
        btn.title = sat ? "Switch to street map" : "Switch to satellite imagery";
        btn.setAttribute("aria-label", btn.title);
        btn.setAttribute("aria-pressed", sat ? "true" : "false");
      };

      L.DomEvent.disableClickPropagation(wrap);
      L.DomEvent.disableScrollPropagation(wrap);
      L.DomEvent.on(btn, "click", (ev) => {
        L.DomEvent.preventDefault(ev);
        if (isSatellite()) {
          mapRef.removeLayer(satelliteLayer);
          mapRef.addLayer(osmLayer);
          writeBasemapPref("map");
        } else {
          mapRef.removeLayer(osmLayer);
          mapRef.addLayer(satelliteLayer);
          writeBasemapPref("satellite");
        }
        syncLabel();
      });
      syncLabel();
      return wrap;
    },
  });
  new LayerToggle().addTo(map);

  const markers = L.layerGroup().addTo(map);
  const markerById = new Map();
  const photosById = new Map();
  const NOTES_MAX = 1000;


  function setStatus(message, kind) {
    statusEl.textContent = message || "";
    statusEl.className = "status" + (kind ? " " + kind : "");
  }

  function reportClientError(message) {
    const text = "failed: " + (message || "unexpected error");
    setStatus(text, "err");
    setCameraStatus(text);
  }

  window.addEventListener("error", (event) => {
    if (event.target && event.target !== window) return;
    reportClientError(event.message || "script error");
  });
  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    reportClientError((reason && (reason.message || String(reason))) || "unhandled error");
  });

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatTimestamp(ts) {
    if (!ts) return "No timestamp";
    const m = String(ts).match(/^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
    if (!m) return ts;
    return `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}${m[6] ? ":" + m[6] : ""}`;
  }

  function thumbUrl(id) {
    return `/api/photos/${id}/image?size=thumb`;
  }

  function isoWithOffset(date) {
    const d = date || new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const offsetMin = -d.getTimezoneOffset();
    const sign = offsetMin >= 0 ? "+" : "-";
    const abs = Math.abs(offsetMin);
    return (
      `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
      `T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}` +
      `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`
    );
  }

  function deviceGpsLabel(photo) {
    if (!photo || photo.location_source !== "device") return "";
    const acc = photo.device_accuracy;
    if (acc == null || acc === "" || Number.isNaN(Number(acc)) || Number(acc) < 0) {
      return "GPS from device";
    }
    const n = Number(acc);
    const meters = n >= 10 || Math.abs(n - Math.round(n)) < 0.05 ? String(Math.round(n)) : n.toFixed(1);
    return `GPS from device +/- ${meters} m`;
  }

  function setCameraStatus(message) {
    if (!cameraStatus) return;
    cameraStatus.textContent = message || "";
  }

  const GEO_WAIT_MS = 10000;
  let locPromise = null;
  let cameraBusy = false;

  function settleWithin(promise, ms, fallback) {
    return new Promise((resolve) => {
      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(value);
      };
      const timer = setTimeout(() => finish(fallback), ms);
      Promise.resolve(promise).then(
        (value) => finish(value),
        () => finish(fallback)
      );
    });
  }

  function showLocationResult(result) {
    if (cameraBusy) return;
    if (result && result.ok) {
      const meters = Math.round(result.accuracy);
      const label = Number.isFinite(meters) ? `Location +/- ${meters} m` : "Location ready";
      setCameraStatus(label);
      setStatus(label);
    } else {
      const reason = (result && result.error) || "unavailable";
      setCameraStatus(`Location unavailable: ${reason}`);
      setStatus(`Location unavailable: ${reason}`, "warn");
    }
  }

  function requestLocation() {
    setCameraStatus("Getting location...");
    setStatus("Getting location...");
    const fallback = { ok: false, error: "timed out" };
    if (!navigator.geolocation) {
      const result = { ok: false, error: "geolocation not supported" };
      showLocationResult(result);
      locPromise = Promise.resolve(result);
      return locPromise;
    }
    if (!window.isSecureContext && !/^(localhost|127\.0\.0\.1)$/i.test(location.hostname)) {
      const result = { ok: false, error: "needs HTTPS" };
      showLocationResult(result);
      locPromise = Promise.resolve(result);
      return locPromise;
    }
    const raw = new Promise((resolve) => {
      try {
        navigator.geolocation.getCurrentPosition(
          (pos) => {
            resolve({
              ok: true,
              lat: pos.coords.latitude,
              lon: pos.coords.longitude,
              accuracy: pos.coords.accuracy,
            });
          },
          (err) => {
            let reason = "unavailable";
            if (err) {
              if (err.code === 1) reason = "permission denied";
              else if (err.code === 2) reason = "position unavailable";
              else if (err.code === 3) reason = "timed out";
              else if (err.message) reason = err.message;
            }
            resolve({ ok: false, error: reason });
          },
          { enableHighAccuracy: true, timeout: GEO_WAIT_MS, maximumAge: 0 }
        );
      } catch (err) {
        resolve({ ok: false, error: (err && err.message) || "unavailable" });
      }
    });
    // Hard cap: iOS can ignore the native timeout when the page is backgrounded
    // by the camera, or never invoke the callback if the prompt is dismissed.
    locPromise = settleWithin(raw, GEO_WAIT_MS, fallback).then((result) => {
      showLocationResult(result);
      return result;
    });
    return locPromise;
  }

  function cameraFormFields(loc) {
    const fields = { source: "camera", captured_at: isoWithOffset(new Date()) };
    if (loc && loc.ok) {
      fields.device_lat = String(loc.lat);
      fields.device_lon = String(loc.lon);
      if (loc.accuracy != null && !Number.isNaN(Number(loc.accuracy))) {
        fields.device_accuracy = String(loc.accuracy);
      }
    }
    return fields;
  }

  async function handleCameraFiles(fileList) {
    if (!fileList || !fileList.length || cameraBusy) return;
    const files = Array.from(fileList);
    cameraBusy = true;
    setCameraStatus("Uploading...");
    setStatus(`Uploading ${files[0].name || "photo"}...`);
    try {
      const loc = await settleWithin(
        locPromise || Promise.resolve({ ok: false, error: "unavailable" }),
        GEO_WAIT_MS,
        { ok: false, error: "timed out" }
      );
      if (loc && loc.ok) {
        const meters = Math.round(loc.accuracy);
        if (Number.isFinite(meters)) setCameraStatus(`Location +/- ${meters} m · Uploading...`);
      } else {
        setCameraStatus(`Location unavailable: ${(loc && loc.error) || "unavailable"} · Uploading...`);
      }
      await uploadFiles(files, cameraFormFields(loc));
      const last = (document.getElementById("status") || {}).textContent || "";
      if (last) setCameraStatus(last);
    } catch (err) {
      const reason = (err && err.message) || String(err) || "upload failed";
      setStatus("failed: " + reason, "err");
      setCameraStatus("failed: " + reason);
    } finally {
      cameraBusy = false;
      try {
        cameraInput.value = "";
      } catch (e) {
        /* ignore */
      }
    }
  }

  function showLocationTip(show) {
    iphoneTip.hidden = !show;
  }

  function notesEditorHtml(photo) {
    return `
      <div class="notes-block">
        <label class="notes-label" for="notes-${photo.id}">Notes</label>
        <textarea class="notes-input" id="notes-${photo.id}" data-id="${photo.id}" rows="3" maxlength="${NOTES_MAX}" placeholder="Station, pipe spec, observations…">${escapeHtml(photo.notes || "")}</textarea>
        <div class="notes-actions">
          <button type="button" class="btn-save-note" data-id="${photo.id}">Save</button>
          <span class="notes-status" data-id="${photo.id}" hidden>Saved</span>
        </div>
      </div>`;
  }

  async function saveNotes(id, textarea, statusEl) {
    const text = (textarea.value || "").slice(0, NOTES_MAX);
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.textContent = "Saving…";
    }
    try {
      const res = await fetch(`/api/photos/${id}/notes`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ notes: text }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (statusEl) statusEl.textContent = data.error || "Save failed";
        return;
      }
      textarea.value = data.notes || "";
      const cached = photosById.get(id);
      if (cached) cached.notes = data.notes || "";
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.textContent = "Saved";
        setTimeout(() => {
          if (statusEl.textContent === "Saved") statusEl.hidden = true;
        }, 2000);
      }
    } catch (err) {
      if (statusEl) statusEl.textContent = "Save failed";
    }
  }

  function bindNoteEditors(root) {
    if (!root) return;
    root.querySelectorAll("textarea.notes-input").forEach((ta) => {
      if (ta.dataset.bound) return;
      ta.dataset.bound = "1";
      const id = ta.dataset.id;
      const block = ta.closest(".notes-block") || ta.parentElement;
      const status = block.querySelector(`.notes-status[data-id="${id}"]`);
      const saveBtn = block.querySelector(`.btn-save-note[data-id="${id}"]`);
      block.addEventListener("click", (e) => e.stopPropagation());
      ta.addEventListener("blur", () => saveNotes(id, ta, status));
      ta.addEventListener("input", () => {
        if (status) status.hidden = true;
      });
      if (saveBtn) {
        saveBtn.addEventListener("mousedown", (e) => e.preventDefault());
        saveBtn.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          saveNotes(id, ta, status);
        });
      }
    });
  }

  function renderLists(photos) {
    photos.forEach((p) => photosById.set(p.id, p));
    const withGps = photos.filter((p) => p.has_gps);
    const noGps = photos.filter((p) => !p.has_gps);
    document.getElementById("count-total").textContent = photos.length;
    document.getElementById("count-gps").textContent = withGps.length;
    document.getElementById("count-nogps").textContent = noGps.length;
    showLocationTip(noGps.length > 0);

    gpsList.innerHTML = withGps
      .map(
        (p) => `
      <li>
        <button type="button" class="row" data-id="${p.id}">
          <img src="${thumbUrl(p.id)}" alt="">
          <div class="meta">
            <strong>${escapeHtml(p.filename)}</strong>
            <div>${escapeHtml(formatTimestamp(p.timestamp))}</div>
            <div class="coords">${p.lat.toFixed(6)}, ${p.lon.toFixed(6)}</div>
            ${deviceGpsLabel(p) ? `<div class="coords">${escapeHtml(deviceGpsLabel(p))}</div>` : ""}
          </div>
        </button>
        ${notesEditorHtml(p)}
      </li>`
      )
      .join("");
    noGpsList.innerHTML = noGps
      .map(
        (p) => `
      <li>
        <div class="row">
          <img src="${thumbUrl(p.id)}" alt="">
          <div class="meta">
            <strong>${escapeHtml(p.filename)}</strong>
            <div>${escapeHtml(formatTimestamp(p.timestamp))}</div>
            <div class="coords">${escapeHtml(p.gps_note ? "no GPS (" + p.gps_note + ")" : "no GPS")}</div>
          </div>
        </div>
        ${notesEditorHtml(p)}
      </li>`
      )
      .join("");
    gpsEmpty.hidden = withGps.length > 0;
    noGpsEmpty.hidden = noGps.length > 0;

    gpsList.querySelectorAll("button.row").forEach((btn) => {
      btn.addEventListener("click", () => focusPhoto(btn.dataset.id));
    });
    bindNoteEditors(gpsList);
    bindNoteEditors(noGpsList);
  }

  function popupHtml(photo) {
    const current = photosById.get(photo.id) || photo;
    return `
      <div class="popup">
        <img src="${thumbUrl(current.id)}" alt="${escapeHtml(current.filename)}">
        <strong>${escapeHtml(current.filename)}</strong>
        <div>${escapeHtml(formatTimestamp(current.timestamp))}</div>
        <div class="coords">${current.lat.toFixed(6)}, ${current.lon.toFixed(6)}</div>
        ${deviceGpsLabel(current) ? `<div class="coords">${escapeHtml(deviceGpsLabel(current))}</div>` : ""}
        ${notesEditorHtml(current)}
      </div>`;
  }

  function renderMap(photos) {
    photos.forEach((p) => photosById.set(p.id, p));
    markers.clearLayers();
    markerById.clear();
    const withGps = photos.filter((p) => p.has_gps);
    const bounds = [];
    withGps.forEach((photo) => {
      const marker = L.marker([photo.lat, photo.lon]);
      marker.bindPopup(popupHtml(photo), { maxWidth: 280, minWidth: 220 });
      marker.on("popupopen", (ev) => bindNoteEditors(ev.popup.getElement()));
      marker.addTo(markers);
      markerById.set(photo.id, marker);
      bounds.push([photo.lat, photo.lon]);
    });
    if (bounds.length === 1) {
      map.setView(bounds[0], 17);
    } else if (bounds.length > 1) {
      map.fitBounds(bounds, { padding: [40, 40], maxZoom: 18 });
    }
    hint.classList.toggle("hidden", withGps.length > 0);
    setTimeout(() => map.invalidateSize(), 50);
  }

  function focusPhoto(id) {
    const marker = markerById.get(id);
    if (!marker) return;
    const latlng = marker.getLatLng();
    map.setView(latlng, Math.max(map.getZoom(), 17));
    marker.openPopup();
  }

  function logLine(html, kind) {
    const li = document.createElement("li");
    if (kind) li.className = kind;
    li.innerHTML = html;
    uploadLog.appendChild(li);
  }

  function parseUploadResponse(xhr) {
    let data = null;
    try {
      data = JSON.parse(xhr.responseText);
    } catch (err) {
      data = null;
    }
    if (xhr.status === 413) {
      return { ok: false, error: (data && data.error) || "File too large for this server.", data };
    }
    if (xhr.status >= 400) {
      return { ok: false, error: (data && data.error) || `Upload failed (HTTP ${xhr.status}).`, data };
    }
    if (!data) {
      return { ok: false, error: "Upload failed: unexpected response.", data: null };
    }
    return { ok: true, data };
  }

  function uploadOne(file, index, total, extraFields) {
    return new Promise((resolve) => {
      const form = new FormData();
      form.append("photos", file, file.name);
      if (extraFields) {
        Object.keys(extraFields).forEach((key) => {
          const value = extraFields[key];
          if (value != null && value !== "") form.append(key, String(value));
        });
      }
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/upload");
      xhr.timeout = 120000;
      progressBar.style.width = "0%";
      progressLabel.textContent = `Sending ${index}/${total} · ${file.name}`;
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable) {
          const pct = Math.round((ev.loaded / ev.total) * 100);
          progressBar.style.width = pct + "%";
          if (pct >= 100) {
            progressLabel.textContent = `Processing ${index}/${total} · ${file.name}…`;
          }
        }
      };
      xhr.onload = () => resolve(parseUploadResponse(xhr));
      xhr.ontimeout = () =>
        resolve({
          ok: false,
          error: "Timed out waiting for the server. Check your connection and retry this photo.",
          data: null,
        });
      xhr.onabort = () =>
        resolve({ ok: false, error: "Upload aborted. Retry when you have a better signal.", data: null });
      xhr.onerror = () =>
        resolve({
          ok: false,
          error: "Network error. Check coverage (cell signal / Wi-Fi) and retry this photo.",
          data: null,
        });
      xhr.send(form);
    });
  }

  async function uploadFiles(fileList, extraFields) {
    if (!fileList || !fileList.length) return;
    const files = Array.from(fileList);
    uploadLog.innerHTML = "";
    progressWrap.hidden = false;
    progressBar.style.width = "0%";
    setStatus(`Uploading 0/${files.length}…`);

    let added = 0;
    let noGpsAdded = 0;
    let dups = 0;
    let failed = 0;
    let lastPhotos = null;

    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      const n = i + 1;
      setStatus(`Uploading ${n}/${files.length} · ${file.name}…`);
      const result = await uploadOne(file, n, files.length, extraFields);
      if (result.ok && result.data) {
        lastPhotos = result.data.photos || lastPhotos;
        if (lastPhotos) {
          renderLists(lastPhotos);
          renderMap(lastPhotos);
        }
        if (result.data.duplicates_skipped) {
          dups += result.data.duplicates_skipped;
          const reason = (result.data.duplicates[0] && result.data.duplicates[0].reason) || "duplicate";
          logLine(`<strong>${escapeHtml(file.name)}</strong> — skipped (${escapeHtml(reason)})`, "warn");
        } else if (result.data.errors && result.data.errors.length) {
          failed += result.data.errors.length;
          const err = result.data.errors[0];
          logLine(
            `<strong>${escapeHtml(err.filename || file.name)}</strong> — failed: ${escapeHtml(err.error || "could not be read")}`,
            "err"
          );
        } else if (result.data.added && result.data.added.length) {
          added += result.data.added.length;
          const photo = result.data.added[0];
          if (photo.has_gps) {
            logLine(`<strong>${escapeHtml(file.name)}</strong> — added with GPS`, "ok");
          } else {
            noGpsAdded += 1;
            const note = photo.gps_note ? ` (${photo.gps_note})` : "";
            logLine(`<strong>${escapeHtml(file.name)}</strong> — added, no location${escapeHtml(note)}`, "warn");
          }
        } else {
          logLine(`<strong>${escapeHtml(file.name)}</strong> — no change`, "warn");
        }
      } else {
        failed += 1;
        logLine(`<strong>${escapeHtml(file.name)}</strong> — failed: ${escapeHtml(result.error)}`, "err");
      }
    }

    progressWrap.hidden = true;
    progressLabel.textContent = "";
    fileInput.value = "";

    const parts = [`Finished ${files.length} file${files.length === 1 ? "" : "s"}: added ${added}.`];
    if (dups) parts.push(`Skipped ${dups} duplicate${dups === 1 ? "" : "s"}.`);
    if (failed) parts.push(`${failed} failed.`);
    if (noGpsAdded) {
      parts.push(
        `${noGpsAdded} ha${noGpsAdded === 1 ? "s" : "ve"} no location — on iPhone: Settings > Privacy > Location Services > Camera, and turn Location on in the photo picker (or share via Files/AirDrop).`
      );
    }
    const kind = failed ? "err" : noGpsAdded || dups ? "warn" : "ok";
    setStatus(parts.join(" "), kind);
    showLocationTip(noGpsAdded > 0 || (lastPhotos && lastPhotos.some((p) => !p.has_gps)));
  }

  async function loadPhotos() {
    const res = await fetch("/api/photos");
    const data = await res.json();
    renderLists(data.photos || []);
    renderMap(data.photos || []);
    return data;
  }

  ["dragenter", "dragover"].forEach((evt) => {
    dropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
  });
  ["dragleave", "drop"].forEach((evt) => {
    dropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      if (evt === "drop" || e.target === dropzone) dropzone.classList.remove("dragover");
    });
  });
  dropzone.addEventListener("drop", (e) => {
    if (e.dataTransfer?.files?.length) uploadFiles(e.dataTransfer.files);
  });
  fileInput.addEventListener("change", () => uploadFiles(fileInput.files));

  if (cameraBtn && cameraInput) {
    cameraBtn.addEventListener("click", () => {
      // Start geolocation inside the user gesture, then open the camera
      // synchronously — iOS will block input.click() if we await first.
      requestLocation();
      cameraInput.value = "";
      cameraInput.click();
    });
    const onCameraChosen = () => handleCameraFiles(cameraInput.files);
    cameraInput.addEventListener("change", onCameraChosen);
    cameraInput.addEventListener("input", onCameraChosen);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && cameraInput.files && cameraInput.files.length) {
        handleCameraFiles(cameraInput.files);
      }
    });
  }

  document.getElementById("btn-clear").addEventListener("click", async () => {
    if (!confirm("Clear all photos in this session?")) return;
    const res = await fetch("/api/clear", { method: "POST" });
    if (!res.ok) {
      setStatus("Could not clear session.", "err");
      return;
    }
    uploadLog.innerHTML = "";
    showLocationTip(false);
    await loadPhotos();
    map.setView([39.8, -98.5], 4);
    setStatus("Session cleared.", "ok");
  });

  loadPhotos().catch((err) => setStatus("Could not load photos: " + err, "err"));
  const refreshMapSize = () => map.invalidateSize();
  window.addEventListener("resize", refreshMapSize);
  window.addEventListener("orientationchange", () => setTimeout(refreshMapSize, 250));
  if (window.visualViewport) {
    visualViewport.addEventListener("resize", refreshMapSize);
  }
  setTimeout(refreshMapSize, 50);
})();
