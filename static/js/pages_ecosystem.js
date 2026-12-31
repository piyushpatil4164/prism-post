import { apiFetch, esc, timeAgo, uploadWithProgress } from "./api.js?v=stage2.1.1";
import {
  avatarHtml,
  closeModal,
  openAuthModal,
  openCommentsModal,
  openModal,
  openAppealModal,
  openReportModal,
  renderGroupedCategoryOptions,
  renderPostCard,
  showToast,
  verificationBadgeHtml,
} from "./components.js?v=stage2.1.1";
import { bindPostInteractions, renderExplorePage } from "./pages.js?v=stage2.1.1";

/* ---------------- 1. PRISM MAP ---------------- */

function _destroyLeafletMap(state) {
  if (state && state._leafletMap) {
    try {
      state._leafletMap.remove();
    } catch {
      /* ignore cleanup errors */
    }
    state._leafletMap = null;
  }
}

function _buildMapMarkerSvg(post) {
  const color = esc(post.category?.color || "#2563eb");
  if (post.is_breaking) {
    return `<svg viewBox="0 0 28 28" width="26" height="26" aria-hidden="true"><polygon points="14,3 26,24 2,24" fill="#dc2626" stroke="#ffffff" stroke-width="2.2"/></svg>`;
  }
  if (post.verification_status === "verified") {
    return `<svg viewBox="0 0 26 26" width="22" height="22" aria-hidden="true"><rect x="4" y="4" width="18" height="18" rx="4" fill="${color}" stroke="#ffffff" stroke-width="2.2"/></svg>`;
  }
  return `<svg viewBox="0 0 26 26" width="22" height="22" aria-hidden="true"><circle cx="13" cy="13" r="9" fill="${color}" stroke="#ffffff" stroke-width="2.2"/></svg>`;
}

function _mapCategoryOptions(categories, selectedId) {
  if (typeof renderGroupedCategoryOptions === "function") {
    return renderGroupedCategoryOptions(categories, selectedId, { includeAllLabel: "All Categories", includePillarOption: true });
  }
  return `<option value="">All Categories</option>` +
    (categories || []).map((c) => `<option value="${esc(c.id)}" ${selectedId === c.id ? "selected" : ""}>${esc(c.name)}</option>`).join("");
}

export async function renderPrismMapPage(container, state) {
  _destroyLeafletMap(state);

  const filters = state.mapFilters || {
    category_id: "",
    location_id: "",
    q: "",
    hours: "",
    verification_status: "",
    post_type: "",
    view: "map",
    region: "mmr",
  };
  state.mapFilters = filters;

  container.innerHTML = `
    <div class="card mb-3">
      <div class="flex-between flex-wrap mb-2">
        <div>
          <h2 style="margin:0;font-size:1.2rem;">Prism Map — Interactive News Map</h2>
          <p class="text-xs text-muted" style="margin:0.15rem 0 0;">Real-world community reports plotted by event location (private user locations are never exposed).</p>
        </div>
        <div class="flex gap-2">
          <button class="btn ${filters.region === "mmr" ? "btn-primary" : "btn-outline"} btn-xs" id="map-reg-mmr">Mumbai &amp; Palghar</button>
          <button class="btn ${filters.region === "global" ? "btn-primary" : "btn-outline"} btn-xs" id="map-reg-global">Global View</button>
          <button class="btn btn-outline btn-xs" id="map-toggle-view">${filters.view === "map" ? "List View" : "Map View"}</button>
        </div>
      </div>

      <div class="grid-4">
        <input class="input" id="map-q" value="${esc(filters.q)}" placeholder="Search location or event..." aria-label="Search location or event" />
        <select class="select" id="map-cat" aria-label="Filter by category">
          ${_mapCategoryOptions(state.categories || [], filters.category_id)}
        </select>
        <select class="select" id="map-loc" aria-label="Filter by area">
          <option value="">All Areas</option>
          ${state.locations.map((l) => `<option value="${esc(l.id)}" ${filters.location_id === l.id ? "selected" : ""}>${esc(l.name)}</option>`).join("")}
        </select>
        <select class="select" id="map-hours" aria-label="Filter by time">
          <option value="">Any Time</option>
          <option value="6" ${filters.hours === "6" ? "selected" : ""}>Last 6 hours</option>
          <option value="24" ${filters.hours === "24" ? "selected" : ""}>Last 24 hours</option>
          <option value="72" ${filters.hours === "72" ? "selected" : ""}>Last 3 days</option>
          <option value="168" ${filters.hours === "168" ? "selected" : ""}>Last 7 days</option>
        </select>
      </div>
      <div class="grid-2 mt-2">
        <select class="select" id="map-verif" aria-label="Filter by verification status">
          <option value="">Any Verification Status</option>
          <option value="verified" ${filters.verification_status === "verified" ? "selected" : ""}>Verified</option>
          <option value="community_submitted" ${filters.verification_status === "community_submitted" ? "selected" : ""}>Pending Verification</option>
          <option value="under_review" ${filters.verification_status === "under_review" ? "selected" : ""}>Under Review</option>
          <option value="disputed" ${filters.verification_status === "disputed" ? "selected" : ""}>Disputed</option>
          <option value="corrected" ${filters.verification_status === "corrected" ? "selected" : ""}>Corrected</option>
          <option value="false_misleading" ${filters.verification_status === "false_misleading" ? "selected" : ""}>False / Misleading</option>
        </select>
        <select class="select" id="map-ptype" aria-label="Filter by media type">
          <option value="">All Media Types</option>
          <option value="text" ${filters.post_type === "text" ? "selected" : ""}>Text</option>
          <option value="photo" ${filters.post_type === "photo" ? "selected" : ""}>Photo</option>
          <option value="video" ${filters.post_type === "video" ? "selected" : ""}>Video</option>
        </select>
      </div>
    </div>

    <div id="map-stage-wrap"></div>
    <div id="map-preview-card" class="mt-3"></div>
  `;

  const applyAndReload = () => {
    filters.q = container.querySelector("#map-q").value.trim();
    filters.category_id = container.querySelector("#map-cat").value;
    filters.location_id = container.querySelector("#map-loc").value;
    filters.hours = container.querySelector("#map-hours").value;
    filters.verification_status = container.querySelector("#map-verif").value;
    filters.post_type = container.querySelector("#map-ptype").value;
    renderPrismMapPage(container, state);
  };
  container.querySelector("#map-cat").onchange = applyAndReload;
  container.querySelector("#map-loc").onchange = applyAndReload;
  container.querySelector("#map-hours").onchange = applyAndReload;
  container.querySelector("#map-verif").onchange = applyAndReload;
  container.querySelector("#map-ptype").onchange = applyAndReload;
  container.querySelector("#map-q").addEventListener("keydown", (e) => { if (e.key === "Enter") applyAndReload(); });
  container.querySelector("#map-reg-mmr").onclick = () => { filters.region = "mmr"; renderPrismMapPage(container, state); };
  container.querySelector("#map-reg-global").onclick = () => { filters.region = "global"; renderPrismMapPage(container, state); };
  container.querySelector("#map-toggle-view").onclick = () => { filters.view = filters.view === "map" ? "list" : "map"; renderPrismMapPage(container, state); };

  const params = new URLSearchParams();
  if (filters.category_id) params.set("category_id", filters.category_id);
  if (filters.location_id) params.set("location_id", filters.location_id);
  if (filters.q) params.set("q", filters.q);
  if (filters.hours) params.set("hours", filters.hours);
  if (filters.verification_status) params.set("verification_status", filters.verification_status);
  if (filters.post_type) params.set("post_type", filters.post_type);

  const stageWrap = container.querySelector("#map-stage-wrap");
  const previewBox = container.querySelector("#map-preview-card");

  let posts = [];
  try {
    const res = await apiFetch(`/api/map/posts?${params.toString()}`);
    posts = res.posts || [];
  } catch (err) {
    stageWrap.innerHTML = `<div class="card text-danger">${esc(err.message)}</div>`;
    return;
  }

  if (filters.view === "list") {
    previewBox.innerHTML = "";
    stageWrap.innerHTML = posts.length
      ? posts.map((p) => renderPostCard(p, state)).join("")
      : `<div class="card text-sm text-muted">No reports match these map filters.</div>`;
    bindPostInteractions(stageWrap, state, () => renderPrismMapPage(container, state));
    return;
  }

  // Coordinate bounds: Mumbai & Palghar District vs Global
  const bounds = filters.region === "mmr"
    ? { minLat: 18.88, maxLat: 20.22, minLng: 72.62, maxLng: 73.45 }
    : { minLat: -55, maxLat: 68, minLng: -130, maxLng: 155 };

  const visiblePosts = posts.filter((p) => {
    const lat = p.location?.latitude;
    const lng = p.location?.longitude;
    if (lat == null || lng == null) return false;
    if (filters.region === "mmr") {
      return lat >= bounds.minLat - 0.1 && lat <= bounds.maxLat + 0.1 && lng >= bounds.minLng - 0.1 && lng <= bounds.maxLng + 0.1;
    }
    return true;
  });

  const showPreview = (post) => {
    previewBox.innerHTML = `
      <div class="card">
        <div class="flex-between flex-wrap mb-2">
          <div class="flex-center">
            ${verificationBadgeHtml(post.verification_status)}
            <span class="badge badge-loc">${esc(post.location.label)}</span>
            <span class="badge" style="background:${esc(post.category.color)}20;color:${esc(post.category.color)}">${esc(post.category.name)}</span>
          </div>
          <span class="text-xs text-muted">${timeAgo(post.created_at)}</span>
        </div>
        <h3 style="margin:0 0 0.35rem;font-size:1.05rem;">${esc(post.caption)}</h3>
        <p class="text-sm text-secondary mb-2">${esc(post.description || "")}</p>
        <div class="flex-between">
          <span class="text-xs text-muted">${post.is_anonymous ? "Anonymous Citizen Reporter" : `@${esc(post.author.username)}`} &middot; ${post.likes_count} likes &middot; ${post.comments_count} comments</span>
          <button class="btn btn-primary btn-sm" id="map-open-full">Open Full Post &amp; Discussion</button>
        </div>
      </div>
    `;
    previewBox.querySelector("#map-open-full").onclick = () => openCommentsModal(post.id, state, () => renderPrismMapPage(container, state));
  };

  const bindNearbyButton = () => {
    const nearbyBtn = stageWrap.querySelector("#map-nearby-btn");
    if (!nearbyBtn) return;
    nearbyBtn.onclick = () => {
      if (!navigator.geolocation) return showToast("Geolocation not supported.", "error");
      navigator.geolocation.getCurrentPosition(
        async (pos) => {
          try {
            const near = await apiFetch(`/api/locations/nearest?lat=${pos.coords.latitude}&lng=${pos.coords.longitude}`);
            if (near.nearest) {
              filters.location_id = near.nearest.id;
              showToast(`Showing reports near ${near.nearest.name}`, "success");
              renderPrismMapPage(container, state);
            }
          } catch (err) {
            showToast(err.message, "error");
          }
        },
        () => showToast("Location permission denied.", "error")
      );
    };
  };

  const renderSvgFallback = (fallbackReason = "") => {
    _destroyLeafletMap(state);
    const project = (lat, lng) => {
      const x = ((lng - bounds.minLng) / (bounds.maxLng - bounds.minLng)) * 780 + 60;
      const y = 400 - ((lat - bounds.minLat) / (bounds.maxLat - bounds.minLat)) * 340 - 30;
      return { x: Math.max(24, Math.min(876, x)), y: Math.max(24, Math.min(406, y)) };
    };

    const landmarks = filters.region === "mmr"
      ? state.locations.filter((l) => l.is_primary_coverage && l.latitude && l.longitude)
      : state.locations.filter((l) => l.latitude && l.longitude && !l.parent_id);

    const seenCoord = {};
    const pinsSvg = visiblePosts.map((p) => {
      const base = project(p.location.latitude, p.location.longitude);
      const key = `${Math.round(base.x / 6)}:${Math.round(base.y / 6)}`;
      const idx = (seenCoord[key] = (seenCoord[key] || 0) + 1) - 1;
      const angle = idx * 1.4;
      const px = base.x + Math.cos(angle) * (idx * 9);
      const py = base.y + Math.sin(angle) * (idx * 9);
      const color = p.category?.color || "#2563eb";
      const shape = p.is_breaking
        ? `<polygon points="${px},${py - 13} ${px + 11},${py + 8} ${px - 11},${py + 8}" fill="#dc2626" stroke="#fff" stroke-width="2"/>`
        : p.verification_status === "verified"
        ? `<rect x="${px - 8}" y="${py - 8}" width="16" height="16" rx="4" fill="${esc(color)}" stroke="#fff" stroke-width="2"/>`
        : `<circle cx="${px}" cy="${py}" r="9" fill="${esc(color)}" stroke="#fff" stroke-width="2"/>`;
      return `
        <g class="map-pin-group" data-map-post="${esc(p.id)}">
          ${shape}
          <title>${esc(p.caption)} (${esc(p.location.label)})</title>
        </g>
      `;
    }).join("");

    const landmarksSvg = landmarks.map((l) => {
      const pt = project(l.latitude, l.longitude);
      return `
        <g opacity="0.72">
          <circle cx="${pt.x}" cy="${pt.y}" r="2.5" fill="var(--text-muted)" />
          <text x="${pt.x + 5}" y="${pt.y + 3}" font-size="10" font-weight="600" fill="var(--text-secondary)">${esc(l.name.replace(", Mumbai", ""))}</text>
        </g>
      `;
    }).join("");

    stageWrap.innerHTML = `
      <div class="prism-map-stage" data-map-engine="svg-fallback">
        <svg class="prism-map-svg" viewBox="0 0 900 430" id="prism-map-svg" role="img" aria-label="Prism Map offline schematic view">
          <defs>
            <pattern id="mapGrid" width="45" height="45" patternUnits="userSpaceOnUse">
              <path d="M 45 0 L 0 0 0 45" fill="none" stroke="var(--border-color)" stroke-width="0.7" opacity="0.6"/>
            </pattern>
          </defs>
          <rect width="900" height="430" fill="url(#mapGrid)" />
          ${filters.region === "mmr" ? `<path d="M 0,430 L 0,0 L 235,0 C 225,110 210,205 245,305 C 265,360 225,405 190,430 Z" fill="rgba(37, 99, 235, 0.08)" />` : ""}
          <g id="map-viewport">
            ${landmarksSvg}
            ${pinsSvg}
          </g>
        </svg>
        <div class="map-controls">
          <button class="btn btn-outline btn-xs" id="map-nearby-btn" style="background:var(--bg-surface);">Nearby Reports</button>
        </div>
        <div class="map-legend">
          <strong>${visiblePosts.length} mapped reports</strong> &middot; Circle: Community &middot; Square: Verified &middot; Triangle: Breaking${fallbackReason ? ` &middot; <span class="text-muted">${esc(fallbackReason)}</span>` : ""}
        </div>
      </div>
    `;

    bindNearbyButton();
    stageWrap.querySelectorAll("[data-map-post]").forEach((pin) => {
      pin.onclick = () => {
        const p = visiblePosts.find((x) => x.id === pin.dataset.mapPost);
        if (p) showPreview(p);
      };
    });
  };

  const renderLeafletOsmMap = () => {
    if (typeof window.L === "undefined") {
      renderSvgFallback("Schematic map view");
      return;
    }

    stageWrap.innerHTML = `
      <div class="prism-map-stage" data-map-engine="leaflet-osm">
        <div id="prism-leaflet-map" class="prism-leaflet-canvas"></div>
        <div class="map-controls">
          <button class="btn btn-outline btn-xs" id="map-nearby-btn" style="background:var(--bg-surface);">Nearby Reports</button>
        </div>
        <div class="map-legend">
          <strong>${visiblePosts.length} mapped reports</strong> &middot; Circle: Community &middot; Square: Verified &middot; Triangle: Breaking
        </div>
      </div>
    `;

    const mapEl = stageWrap.querySelector("#prism-leaflet-map");
    let map;
    try {
      map = window.L.map(mapEl, { zoomControl: true, attributionControl: true });
      state._leafletMap = map;
    } catch {
      renderSvgFallback("Map initialization fallback");
      return;
    }

    const selectedLoc = filters.location_id
      ? state.locations.find((l) => l.id === filters.location_id && l.latitude != null && l.longitude != null)
      : null;

    if (selectedLoc) {
      map.setView([selectedLoc.latitude, selectedLoc.longitude], 13);
    } else if (filters.region === "mmr") {
      map.setView([19.48, 72.83], 10);
    } else {
      map.setView([20, 12], 2);
    }

    let tilesLoaded = 0;
    let tileErrors = 0;
    let fallbackTriggered = false;

    const tileLayer = window.L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors',
    });

    tileLayer.on("tileload", () => {
      tilesLoaded += 1;
    });

    tileLayer.on("tileerror", () => {
      tileErrors += 1;
      if (!fallbackTriggered && tilesLoaded === 0 && tileErrors >= 2 && state._leafletMap === map) {
        fallbackTriggered = true;
        renderSvgFallback("OpenStreetMap tiles unavailable — schematic fallback active");
      }
    });

    tileLayer.addTo(map);
    bindNearbyButton();

    const seenGeo = {};
    visiblePosts.forEach((post) => {
      const baseLat = Number(post.location.latitude);
      const baseLng = Number(post.location.longitude);
      const key = `${baseLat.toFixed(3)}:${baseLng.toFixed(3)}`;
      const idx = (seenGeo[key] = (seenGeo[key] || 0) + 1) - 1;
      const angle = idx * 1.4;
      const spread = idx === 0 ? 0 : 0.0022 * Math.ceil(idx / 2);
      const lat = baseLat + Math.sin(angle) * spread;
      const lng = baseLng + Math.cos(angle) * spread;

      const icon = window.L.divIcon({
        className: "prism-map-divicon",
        html: _buildMapMarkerSvg(post),
        iconSize: [24, 24],
        iconAnchor: [12, 12],
        popupAnchor: [0, -10],
      });

      const marker = window.L.marker([lat, lng], {
        icon,
        title: `${post.caption} (${post.location.label})`,
        alt: post.caption,
      }).addTo(map);

      const popupHtml = `
        <div class="prism-map-popup">
          <div class="flex-center flex-wrap" style="gap:0.25rem;">
            ${verificationBadgeHtml(post.verification_status)}
            <span class="badge badge-loc">${esc(post.location.label)}</span>
          </div>
          <h4>${esc(post.caption)}</h4>
          <p>${esc((post.description || "").slice(0, 140))}</p>
          <div class="flex-between" style="gap:0.4rem;">
            <span class="text-xs text-muted">${post.is_anonymous ? "Anonymous" : `@${esc(post.author.username)}`}</span>
            <button type="button" class="btn btn-primary btn-xs" data-popup-open="${esc(post.id)}">Open Post</button>
          </div>
        </div>
      `;

      marker.bindPopup(popupHtml);
      marker.on("click", () => showPreview(post));
      marker.on("popupopen", (ev) => {
        const popupEl = ev.popup && ev.popup.getElement ? ev.popup.getElement() : null;
        const openBtn = popupEl ? popupEl.querySelector("[data-popup-open]") : null;
        if (openBtn) {
          openBtn.onclick = () => openCommentsModal(post.id, state, () => renderPrismMapPage(container, state));
        }
      });
    });
  };

  renderLeafletOsmMap();

  if (visiblePosts.length) {
    showPreview(visiblePosts[0]);
  } else {
    previewBox.innerHTML = `<div class="card text-sm text-muted">No mapped reports match the selected filters.</div>`;
  }
}

/* ---------------- 2. MY LOCATIONS ---------------- */

export async function renderMyLocationsPage(container, state, refreshShell) {
  if (!state.user) {
    container.innerHTML = `
      <div class="card text-center">
        <h2>My Locations</h2>
        <p class="text-sm text-muted">Sign in to follow multiple neighborhoods or cities (Mumbai, Palghar, Vasai, Virar, Boisar, Dahanu) and get local alerts.</p>
        <button class="btn btn-primary" id="ml-signin">Sign In / Join</button>
      </div>
    `;
    container.querySelector("#ml-signin").onclick = () => openAuthModal(state, refreshShell);
    return;
  }

  const [followedRes, postsRes, locsRes] = await Promise.all([
    apiFetch("/api/locations/following"),
    apiFetch("/api/posts?feed=my_locations&limit=20"),
    apiFetch("/api/locations"),
  ]);
  state.locations = locsRes.locations || state.locations;
  const followedIds = new Set((followedRes.locations || []).map((l) => l.id));

  container.innerHTML = `
    <div class="card mb-3">
      <h2 style="margin:0 0 0.25rem;font-size:1.2rem;">My Locations</h2>
      <p class="text-sm text-muted" style="margin:0;">Follow multiple coverage areas to customize your Home feed and receive local updates.</p>

      <div class="mt-3">
        <div class="text-xs fw-600 text-muted mb-2">YOUR FOLLOWED LOCATIONS (${followedRes.locations.length})</div>
        <div class="chip-cloud">
          ${followedRes.locations.length
            ? followedRes.locations.map((l) => `
              <span class="chip active">
                ${esc(l.name)} (${l.posts_count})
                <button class="btn btn-ghost btn-xs" style="padding:0 4px;" data-unfollow-loc="${esc(l.id)}" title="Unfollow">&times;</button>
              </span>
            `).join("")
            : `<span class="text-xs text-muted">You aren't following any locations yet. Select areas below!</span>`}
        </div>
      </div>

      <div class="mt-3">
        <div class="text-xs fw-600 text-muted mb-2">ADD LOCATIONS TO FOLLOW</div>
        <div class="chip-cloud">
          ${state.locations.filter((l) => !followedIds.has(l.id)).map((l) => `
            <span class="chip" data-follow-loc="${esc(l.id)}">+ ${esc(l.name)}</span>
          `).join("")}
        </div>
      </div>
    </div>

    <h3 class="mb-2" style="font-size:1rem;">Updates from My Locations</h3>
    <div id="my-locs-feed">
      ${postsRes.posts.length
        ? postsRes.posts.map((p) => renderPostCard(p, state)).join("")
        : `<div class="card text-sm text-muted">Follow one or more locations above to see updates here.</div>`}
    </div>
  `;

  container.querySelectorAll("[data-follow-loc]").forEach((el) => {
    el.onclick = async () => {
      await apiFetch(`/api/locations/${el.dataset.followLoc}/follow`, { method: "POST" });
      renderMyLocationsPage(container, state, refreshShell);
    };
  });
  container.querySelectorAll("[data-unfollow-loc]").forEach((el) => {
    el.onclick = async () => {
      await apiFetch(`/api/locations/${el.dataset.unfollowLoc}/follow`, { method: "DELETE" });
      renderMyLocationsPage(container, state, refreshShell);
    };
  });
  bindPostInteractions(container.querySelector("#my-locs-feed"), state, () => renderMyLocationsPage(container, state, refreshShell));
}

/* ---------------- 3. LIVE STORIES (DEVELOPING NEWS) ---------------- */

export async function renderLiveStoriesPage(container, state, storyIdParam = null) {
  if (storyIdParam) {
    const res = await apiFetch(`/api/stories/${encodeURIComponent(storyIdParam)}`);
    const st = res.story;
    const updates = res.updates || [];

    container.innerHTML = `
      <div class="card mb-3">
        <div class="flex-between flex-wrap mb-2">
          <a href="#stories" class="btn btn-outline btn-xs">&larr; All Live Stories</a>
          <div class="flex gap-2">
            ${state.user ? `
              <button class="btn ${st.is_following ? "btn-outline" : "btn-teal"} btn-xs" id="st-follow-btn">${st.is_following ? "Following Story" : "Follow Story"} (${st.followers_count})</button>
              <button class="btn ${st.is_saved ? "btn-outline" : "btn-ghost"} btn-xs" id="st-save-btn">${st.is_saved ? "Saved" : "Save Story"}</button>
            ` : ""}
          </div>
        </div>
        <div class="flex gap-2 mb-2 flex-wrap">
          <span class="badge badge-breaking">${esc(st.status.toUpperCase())}</span>
          <span class="badge badge-loc">${esc(st.location_name)}</span>
          <span class="badge" style="background:${esc(st.category_color)}20;color:${esc(st.category_color)}">${esc(st.category_name)}</span>
        </div>
        <h2 style="margin:0 0 0.35rem;font-size:1.25rem;">${esc(st.title)}</h2>
        <p class="text-sm text-secondary mb-3">${esc(st.summary)}</p>

        <div class="flex gap-2 flex-wrap">
          <button class="btn btn-primary btn-sm" id="st-ai-summary-btn">AI News Summary</button>
          <button class="btn btn-outline btn-sm" id="st-ai-ask-btn">Ask AI Context Assistant</button>
        </div>
        <div id="st-ai-output" class="card mt-3 hidden" style="background:var(--bg-elevated);"></div>
      </div>

      <div class="card mb-3">
        <h3 style="margin:0 0 0.85rem;font-size:1rem;">Chronological Timeline (${updates.length} updates)</h3>
        ${updates.length ? updates.map((u) => `
          <div class="timeline-item">
            <div class="flex-between flex-wrap">
              <div class="flex-center">
                <span class="badge">${esc(u.update_type.toUpperCase())}</span>
                ${verificationBadgeHtml(u.verification_status)}
                <strong class="text-sm">@${esc(u.contributor_username)}</strong>
              </div>
              <span class="text-xs text-muted">${new Date(u.created_at).toLocaleString()}</span>
            </div>
            <div class="fw-600 mt-1">${esc(u.headline)}</div>
            <p class="text-sm text-secondary mt-1 mb-1">${esc(u.body)}</p>
            ${u.media_url ? (u.media_type === "video"
              ? `<video src="${esc(u.media_url)}" controls style="max-height:240px;border-radius:8px;margin-top:6px;"></video>`
              : `<img src="${esc(u.media_url)}" alt="${esc(u.headline)}" style="max-height:240px;border-radius:8px;margin-top:6px;" />`) : ""}
            ${u.post_id ? `<a href="#post/${esc(u.post_id)}" class="text-xs" style="color:var(--brand-blue);">View original post</a>` : ""}
          </div>
        `).join("") : `<p class="text-sm text-muted">No updates added yet.</p>`}
      </div>

      ${state.user ? `
        <div class="card">
          <h3 style="margin:0 0 0.75rem;font-size:1rem;">Add Update to Developing Story</h3>
          <form id="st-add-update-form">
            <div class="grid-2">
              <div class="form-group">
                <label class="form-label">Update Type</label>
                <select class="select" name="update_type">
                  <option value="report">Community Report</option>
                  <option value="photo">Photo Update</option>
                  <option value="video">Video Update</option>
                  <option value="traffic">Traffic Information</option>
                  <option value="observation">Community Observation</option>
                  ${["moderator", "admin"].includes(state.user.role) ? `<option value="official">Official Announcement</option>` : ""}
                </select>
              </div>
              <div class="form-group">
                <label class="form-label">Attach Photo or Video (Optional)</label>
                <input class="input" type="file" name="media" accept="image/*,video/*" />
              </div>
            </div>
            <div class="form-group"><label class="form-label">Update Headline</label><input class="input" name="headline" required maxlength="240" /></div>
            <div class="form-group"><label class="form-label">Details</label><textarea class="textarea" name="body" required></textarea></div>
            <button class="btn btn-primary" type="submit">Publish Update</button>
          </form>
        </div>
      ` : `<div class="card text-sm text-muted">Sign in to contribute updates or follow this developing story.</div>`}
    `;

    const followBtn = container.querySelector("#st-follow-btn");
    if (followBtn) {
      followBtn.onclick = async () => {
        await apiFetch(`/api/stories/${st.id}/follow`, { method: st.is_following ? "DELETE" : "POST" });
        renderLiveStoriesPage(container, state, st.id);
      };
    }
    const saveBtn = container.querySelector("#st-save-btn");
    if (saveBtn) {
      saveBtn.onclick = async () => {
        await apiFetch(`/api/stories/${st.id}/save`, { method: st.is_saved ? "DELETE" : "POST" });
        renderLiveStoriesPage(container, state, st.id);
      };
    }

    const aiBox = container.querySelector("#st-ai-output");
    container.querySelector("#st-ai-summary-btn").onclick = async () => {
      aiBox.classList.remove("hidden");
      aiBox.innerHTML = `<span class="text-xs text-muted">Generating AI summary from story updates...</span>`;
      try {
        const sRes = await apiFetch(`/api/stories/${st.id}/ai-summary`, { method: "POST", body: { language: state.language || "en" } });
        aiBox.innerHTML = `
          <div class="flex-between mb-1"><strong class="text-sm">AI News Summary (${esc(sRes.provider)})</strong></div>
          <p class="text-sm" style="white-space:pre-wrap;">${esc(sRes.summary)}</p>
          <div class="text-xs text-muted mb-2">${esc(sRes.ai_disclaimer)}</div>
          <div class="chip-cloud">${(sRes.source_links || []).map((l) => `<a href="${esc(l.url)}" class="chip">${esc(l.headline.slice(0, 36))}</a>`).join("")}</div>
        `;
      } catch (err) {
        aiBox.innerHTML = `<span class="text-xs text-muted">${esc(err.message)}</span>`;
        showToast(err.message, "error");
      }
    };
    container.querySelector("#st-ai-ask-btn").onclick = () => {
      const m = openModal(`
        <div class="flex-between mb-3">
          <h3 id="st-ask-modal-title" style="margin:0;">Ask AI Context Assistant</h3>
          <button type="button" class="btn btn-ghost btn-sm" id="st-ask-close" aria-label="Close assistant dialog">Close</button>
        </div>
        <p class="text-xs text-muted mb-3">Ask a question about this developing story (max 500 characters). Answers are grounded strictly in submitted updates.</p>
        <form id="st-ask-form" novalidate>
          <div class="form-group">
            <label class="form-label" for="st-ask-question">Your Question</label>
            <textarea class="textarea" id="st-ask-question" name="question" required maxlength="500" placeholder="What do submitted updates say about current conditions?"></textarea>
          </div>
          <div id="st-ask-error" class="text-xs text-danger mb-2 hidden" role="alert"></div>
          <div class="flex gap-2">
            <button class="btn btn-primary" type="submit" id="st-ask-submit">Ask Assistant</button>
            <button class="btn btn-outline" type="button" id="st-ask-cancel">Cancel</button>
          </div>
        </form>
      `);
      if (!m) return;
      const qInput = m.querySelector("#st-ask-question");
      const errBox = m.querySelector("#st-ask-error");
      const submitBtn = m.querySelector("#st-ask-submit");
      m.querySelector("#st-ask-close").onclick = closeModal;
      m.querySelector("#st-ask-cancel").onclick = closeModal;
      m.querySelector("#st-ask-form").onsubmit = async (ev) => {
        ev.preventDefault();
        const q = (qInput.value || "").trim();
        errBox.classList.add("hidden");
        errBox.textContent = "";
        if (!q) {
          errBox.textContent = "Please enter a question.";
          errBox.classList.remove("hidden");
          qInput.focus();
          return;
        }
        if (q.length > 500) {
          errBox.textContent = "Question must be at most 500 characters.";
          errBox.classList.remove("hidden");
          qInput.focus();
          return;
        }
        submitBtn.disabled = true;
        closeModal();
        aiBox.classList.remove("hidden");
        aiBox.innerHTML = `<span class="text-xs text-muted">Analyzing story updates...</span>`;
        try {
          const aRes = await apiFetch(`/api/stories/${st.id}/ai-ask`, { method: "POST", body: { question: q } });
          aiBox.innerHTML = `
            <strong class="text-sm">AI Context Assistant (${esc(aRes.provider)})</strong>
            <p class="text-sm mt-1">${esc(aRes.answer)}</p>
            <div class="text-xs text-muted">Grounded in ${aRes.citations.length} submitted story update(s).</div>
          `;
        } catch (err) {
          aiBox.innerHTML = `<span class="text-xs text-muted">${esc(err.message)}</span>`;
          showToast(err.message, "error");
        }
      };
    };

    const form = container.querySelector("#st-add-update-form");
    if (form) {
      form.onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          await uploadWithProgress(`/api/stories/${st.id}/updates`, new FormData(form));
          showToast("Story update published!", "success");
          renderLiveStoriesPage(container, state, st.id);
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }
    return;
  }

  const res = await apiFetch("/api/stories");
  container.innerHTML = `
    <div class="card mb-3 flex-between flex-wrap">
      <div>
        <h2 style="margin:0;font-size:1.2rem;">Live Stories — Developing News</h2>
        <p class="text-sm text-muted" style="margin:0.2rem 0 0;">Follow ongoing events with chronological updates, media, and per-update verification labels.</p>
      </div>
      ${state.user ? `<button class="btn btn-primary btn-sm" id="new-story-btn">+ Start Live Story</button>` : ""}
    </div>
    <div id="stories-list">
      ${res.stories.length ? res.stories.map((s) => `
        <div class="card mb-3" style="cursor:pointer;" data-open-story="${esc(s.id)}">
          <div class="flex-between flex-wrap mb-1">
            <div class="flex gap-2">
              <span class="badge badge-breaking">${esc(s.status.toUpperCase())}</span>
              <span class="badge badge-loc">${esc(s.location_name)}</span>
              <span class="badge" style="background:${esc(s.category_color)}20;color:${esc(s.category_color)}">${esc(s.category_name)}</span>
            </div>
            <span class="text-xs text-muted">${timeAgo(s.updated_at)}</span>
          </div>
          <h3 style="margin:0.25rem 0;font-size:1.06rem;">${esc(s.title)}</h3>
          <p class="text-sm text-secondary mb-2">${esc(s.summary)}</p>
          <div class="text-xs text-muted">${s.updates_count} updates &middot; ${s.followers_count} followers</div>
        </div>
      `).join("") : `<div class="card text-sm text-muted">No active Live Stories yet.</div>`}
    </div>
  `;

  container.querySelectorAll("[data-open-story]").forEach((el) => {
    el.onclick = () => { window.location.hash = `#stories/${el.dataset.openStory}`; };
  });
  const newBtn = container.querySelector("#new-story-btn");
  if (newBtn) {
    newBtn.onclick = () => {
      const m = openModal(`
        <div class="flex-between mb-3"><strong>Start a Live Story</strong><button class="btn btn-ghost btn-sm" id="ns-close">Close</button></div>
        <form id="ns-form">
          <div class="form-group"><label class="form-label">Story Headline</label><input class="input" name="title" required maxlength="200" placeholder="e.g., Heavy Rainfall in Mumbai" /></div>
          <div class="form-group"><label class="form-label">Summary</label><textarea class="textarea" name="summary" required></textarea></div>
          <div class="grid-2">
            <div class="form-group"><label class="form-label">Category</label><select class="select" name="category_id">${renderGroupedCategoryOptions(state.categories || [], "", { includePillarOption: false, fallbackCategoryId: "cat-traffic" })}</select></div>
            <div class="form-group"><label class="form-label">Location</label><select class="select" name="location_id">${state.locations.map((l) => `<option value="${esc(l.id)}">${esc(l.name)}</option>`).join("")}</select></div>
          </div>
          <button class="btn btn-primary" type="submit">Create Live Story</button>
        </form>
      `);
      m.querySelector("#ns-close").onclick = closeModal;
      m.querySelector("#ns-form").onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(ev.target);
        try {
          const out = await apiFetch("/api/stories", {
            method: "POST",
            body: { title: fd.get("title"), summary: fd.get("summary"), category_id: fd.get("category_id"), location_id: fd.get("location_id") },
          });
          closeModal();
          window.location.hash = `#stories/${out.story_id}`;
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    };
  }
}

/* ---------------- 4. PRISM PULSE (CONSOLIDATED IN EXPLORE) ---------------- */

export async function renderPrismPulsePage(container, state) {
  return renderExplorePage(container, state, { initialTab: "pulse" });
}

/* ---------------- 5. CIVIC WATCH ---------------- */

const CIVIC_STAGES = [
  { id: "reported", label: "1. Reported" },
  { id: "community_supported", label: "2. Community Supported" },
  { id: "under_review", label: "3. Under Review" },
  { id: "response_received", label: "4. Response Received" },
  { id: "in_progress", label: "5. In Progress" },
  { id: "resolved", label: "6. Resolved" },
];

export async function renderCivicWatchPage(container, state, issueIdParam = null) {
  if (issueIdParam) {
    const res = await apiFetch(`/api/civic-issues/${encodeURIComponent(issueIdParam)}`);
    const ci = res.issue;
    const stageIdx = CIVIC_STAGES.findIndex((s) => s.id === ci.status);

    container.innerHTML = `
      <div class="card mb-3">
        <div class="flex-between mb-2">
          <a href="#civic" class="btn btn-outline btn-xs">&larr; All Civic Issues</a>
          <div class="flex gap-2">
            ${state.user ? `
              <button class="btn ${ci.is_supported ? "btn-teal" : "btn-outline"} btn-xs" id="cw-support-btn">Support Issue (${ci.support_count})</button>
              <button class="btn ${ci.is_following ? "btn-outline" : "btn-ghost"} btn-xs" id="cw-follow-btn">${ci.is_following ? "Following" : "Follow Updates"}</button>
            ` : ""}
          </div>
        </div>
        <span class="badge badge-loc">${esc(ci.location_label || ci.location_name)}</span>
        <span class="badge">${esc(ci.issue_type.replace("_", " "))}</span>
        <h2 style="margin:0.45rem 0 0.25rem;font-size:1.25rem;">${esc(ci.title)}</h2>
        <p class="text-sm text-secondary">${esc(ci.description)}</p>
        ${ci.media_url ? (ci.media_type === "video"
          ? `<video src="${esc(ci.media_url)}" controls style="max-height:280px;border-radius:10px;margin:0.5rem 0;"></video>`
          : `<img src="${esc(ci.media_url)}" alt="${esc(ci.title)}" style="max-height:280px;border-radius:10px;margin:0.5rem 0;" />`) : ""}

        <div class="stage-track">
          ${CIVIC_STAGES.map((s, idx) => `<span class="stage-step ${idx < stageIdx ? "done" : idx === stageIdx ? "active" : ""}">${s.label}</span>`).join("")}
        </div>
        <div class="text-xs text-muted mt-2">Note: Community support reflects citizen concern and does NOT indicate official acknowledgment until an authentic response is recorded below.</div>
      </div>

      ${ci.official_response ? `
        <div class="card mb-3" style="border-left:4px solid var(--brand-teal);">
          <strong class="text-sm" style="color:var(--brand-teal);">Authentic Official Response</strong>
          ${ci.official_responder ? `<div class="text-xs text-muted">From: ${esc(ci.official_responder)} &middot; ${timeAgo(ci.official_responded_at)}</div>` : ""}
          <p class="text-sm mt-1 mb-0">${esc(ci.official_response)}</p>
        </div>
      ` : ""}

      <div class="card mb-3">
        <h3 style="margin:0 0 0.75rem;font-size:1rem;">Updates &amp; Supporting Evidence (${res.updates.length})</h3>
        ${res.updates.map((u) => `
          <div class="comment-item">
            <div class="flex-between text-xs text-muted">
              <span><strong>${esc(u.update_kind.replace("_", " ").toUpperCase())}</strong> by @${esc(u.author_username)}</span>
              <span>${timeAgo(u.created_at)}</span>
            </div>
            <p class="text-sm mt-1 mb-1">${esc(u.body)}</p>
            ${u.evidence_url ? `<a href="${esc(u.evidence_url)}" target="_blank" rel="noopener" class="text-xs" style="color:var(--brand-blue);">Evidence link</a>` : ""}
          </div>
        `).join("") || `<p class="text-sm text-muted">No follow-up updates yet.</p>`}

        ${state.user ? `
          <form id="cw-update-form" class="mt-3">
            <div class="grid-2">
              <div class="form-group"><label class="form-label">Update Type</label><select class="select" name="update_kind"><option value="community_update">Community Update</option><option value="evidence">Supporting Evidence</option></select></div>
              <div class="form-group"><label class="form-label">Reference URL (Optional)</label><input class="input" name="evidence_url" type="url" placeholder="https://..." /></div>
            </div>
            <div class="form-group"><label class="form-label">Update / Observation</label><textarea class="textarea" name="body" required></textarea></div>
            <button class="btn btn-primary btn-sm" type="submit">Add Update</button>
          </form>
        ` : ""}
      </div>

      ${state.user && ["moderator", "admin"].includes(state.user.role) ? `
        <div class="card">
          <h3 style="margin:0 0 0.75rem;font-size:1rem;">Moderator / Official Status Update</h3>
          <form id="cw-official-form">
            <div class="grid-2">
              <div class="form-group">
                <label class="form-label">Stage</label>
                <select class="select" name="status">
                  ${CIVIC_STAGES.map((s) => `<option value="${s.id}" ${s.id === ci.status ? "selected" : ""}>${s.label}</option>`).join("")}
                </select>
              </div>
              <div class="form-group"><label class="form-label">Official Authority / Desk Name</label><input class="input" name="official_responder" value="${esc(ci.official_responder)}" placeholder="e.g., VVMC Public Works Dept." /></div>
            </div>
            <div class="form-group"><label class="form-label">Authentic Official Response (leave blank if none received)</label><textarea class="textarea" name="official_response">${esc(ci.official_response)}</textarea></div>
            <button class="btn btn-teal btn-sm" type="submit">Save Status &amp; Response</button>
          </form>
        </div>
      ` : ""}
    `;

    const supBtn = container.querySelector("#cw-support-btn");
    if (supBtn) {
      supBtn.onclick = async () => {
        await apiFetch(`/api/civic-issues/${ci.id}/support`, { method: ci.is_supported ? "DELETE" : "POST" });
        renderCivicWatchPage(container, state, ci.id);
      };
    }
    const folBtn = container.querySelector("#cw-follow-btn");
    if (folBtn) {
      folBtn.onclick = async () => {
        await apiFetch(`/api/civic-issues/${ci.id}/follow`, { method: ci.is_following ? "DELETE" : "POST" });
        renderCivicWatchPage(container, state, ci.id);
      };
    }
    const uForm = container.querySelector("#cw-update-form");
    if (uForm) {
      uForm.onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(uForm);
        await apiFetch(`/api/civic-issues/${ci.id}/updates`, {
          method: "POST",
          body: { update_kind: fd.get("update_kind"), evidence_url: fd.get("evidence_url"), body: fd.get("body") },
        });
        renderCivicWatchPage(container, state, ci.id);
      };
    }
    const oForm = container.querySelector("#cw-official-form");
    if (oForm) {
      oForm.onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(oForm);
        await apiFetch(`/api/civic-issues/${ci.id}/official-response`, {
          method: "POST",
          body: { status: fd.get("status"), official_responder: fd.get("official_responder"), official_response: fd.get("official_response") },
        });
        showToast("Civic Watch status updated!", "success");
        renderCivicWatchPage(container, state, ci.id);
      };
    }
    return;
  }

  const res = await apiFetch("/api/civic-issues");
  container.innerHTML = `
    <div class="card mb-3 flex-between flex-wrap">
      <div>
        <h2 style="margin:0;font-size:1.2rem;">Civic Watch — Public Issue Tracker</h2>
        <p class="text-sm text-muted" style="margin:0.2rem 0 0;">Report and track roads, water, electricity, garbage, drainage, streetlights, and infrastructure issues.</p>
      </div>
      ${state.user ? `<button class="btn btn-primary btn-sm" id="cw-new-btn">+ Report Public Issue</button>` : ""}
    </div>

    <div id="cw-list">
      ${res.issues.map((ci) => `
        <div class="card mb-3" style="cursor:pointer;" data-hash-nav="#civic/${esc(ci.id)}">
          <div class="flex-between flex-wrap mb-1">
            <div class="flex gap-2">
              <span class="badge">${esc(ci.issue_type.replace("_", " "))}</span>
              <span class="badge badge-loc">${esc(ci.location_label || ci.location_name)}</span>
              <span class="badge badge-community_submitted">${esc(ci.status.replace("_", " "))}</span>
            </div>
            <span class="text-xs text-muted">${ci.support_count} supporters</span>
          </div>
          <h3 style="margin:0.25rem 0;font-size:1.05rem;">${esc(ci.title)}</h3>
          <p class="text-sm text-secondary mb-0">${esc(ci.description)}</p>
        </div>
      `).join("") || `<div class="card text-sm text-muted">No civic issues reported yet.</div>`}
    </div>
  `;

  const newBtn = container.querySelector("#cw-new-btn");
  if (newBtn) {
    newBtn.onclick = () => {
      const m = openModal(`
        <div class="flex-between mb-3"><strong>Report a Public Issue</strong><button class="btn btn-ghost btn-sm" id="cwn-close">Close</button></div>
        <form id="cwn-form">
          <div class="form-group"><label class="form-label">Issue Title</label><input class="input" name="title" required maxlength="200" placeholder="e.g., Water supply outage in Virar East" /></div>
          <div class="grid-2">
            <div class="form-group">
              <label class="form-label">Issue Type</label>
              <select class="select" name="issue_type">
                <option value="damaged_roads">Damaged Roads</option>
                <option value="water_supply">Water Supply</option>
                <option value="electricity">Electricity Interruption</option>
                <option value="garbage">Garbage Accumulation</option>
                <option value="drainage">Drainage Problem</option>
                <option value="streetlights">Broken Streetlights</option>
                <option value="infrastructure">Public Infrastructure</option>
                <option value="other">Other</option>
              </select>
            </div>
            <div class="form-group"><label class="form-label">Location</label><select class="select" name="location_id">${state.locations.map((l) => `<option value="${esc(l.id)}" ${l.id === state.selectedLocationId ? "selected" : ""}>${esc(l.name)}</option>`).join("")}</select></div>
          </div>
          <div class="form-group"><label class="form-label">Landmark / Street Note</label><input class="input" name="location_label" placeholder="Near Station Road" /></div>
          <div class="form-group"><label class="form-label">Description</label><textarea class="textarea" name="description" required></textarea></div>
          <div class="form-group"><label class="form-label">Photo or Video (Optional)</label><input class="input" type="file" name="media" accept="image/*,video/*" /></div>
          <button class="btn btn-primary" type="submit">Submit Civic Issue</button>
        </form>
      `);
      m.querySelector("#cwn-close").onclick = closeModal;
      m.querySelector("#cwn-form").onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          const out = await uploadWithProgress("/api/civic-issues", new FormData(ev.target));
          closeModal();
          showToast("Civic issue reported!", "success");
          window.location.hash = `#civic/${out.issue_id}`;
        } catch (err) { showToast(err.message, "error"); }
      };
    };
  }
}

/* ---------------- 6. COMMUNITY GROUPS ---------------- */

export async function renderGroupsPage(container, state, groupIdParam = null) {
  if (groupIdParam) {
    const res = await apiFetch(`/api/groups/${encodeURIComponent(groupIdParam)}`);
    const g = res.group;
    const mem = res.my_membership;
    const isGrpMod = mem && mem.status === "active" && ["admin", "moderator"].includes(mem.role);

    container.innerHTML = `
      <div class="card mb-3">
        <div class="flex-between flex-wrap mb-2">
          <a href="#groups" class="btn btn-outline btn-xs">&larr; All Community Groups</a>
          <div class="flex gap-2">
            ${state.user ? (mem && mem.status === "active"
              ? `<button class="btn btn-outline btn-xs" id="grp-leave-btn">Leave Group</button>`
              : mem && mem.status === "pending"
              ? `<span class="badge badge-under_review">Membership Pending</span>`
              : `<button class="btn btn-primary btn-xs" id="grp-join-btn">${g.privacy === "private" ? "Request to Join" : "Join Group"}</button>`) : ""}
          </div>
        </div>
        <div class="flex gap-2 mb-1">
          <span class="badge">${esc(g.privacy.toUpperCase())}</span>
          ${g.location_name ? `<span class="badge badge-loc">${esc(g.location_name)}</span>` : ""}
        </div>
        <h2 style="margin:0.2rem 0;font-size:1.25rem;">${esc(g.name)}</h2>
        <p class="text-sm text-secondary mb-1">${esc(g.description)}</p>
        <div class="text-xs text-muted">${g.members_count} active members</div>
      </div>

      ${res.restricted ? `<div class="card text-sm text-muted">This is a private community group. Join and await admin approval to view discussions and members.</div>` : `
        ${mem && mem.status === "active" ? `
          <div class="card mb-3">
            <h3 style="margin:0 0 0.65rem;font-size:1rem;">Post in ${esc(g.name)}</h3>
            <form id="grp-post-form">
              <div class="grid-2">
                <div class="form-group">
                  <label class="form-label">Type</label>
                  <select class="select" name="post_type">
                    <option value="discussion">Discussion</option>
                    <option value="post">Community Update</option>
                    ${isGrpMod ? `<option value="announcement">Pinned Announcement</option>` : ""}
                  </select>
                </div>
                <div class="form-group"><label class="form-label">Title</label><input class="input" name="title" required maxlength="200" /></div>
              </div>
              <div class="form-group"><textarea class="textarea" name="body" required placeholder="Share an update or start a neighborhood discussion..."></textarea></div>
              <button class="btn btn-primary btn-sm" type="submit">Publish to Group</button>
            </form>
          </div>
        ` : ""}

        <div class="grid-2">
          <div>
            <h3 class="mb-2" style="font-size:1rem;">Discussions &amp; Announcements</h3>
            ${res.posts.map((gp) => `
              <div class="card mb-2">
                <div class="flex-between">
                  <span class="badge">${esc(gp.post_type.toUpperCase())}</span>
                  ${(state.user && (state.user.id === gp.author_id || isGrpMod || ["moderator", "admin"].includes(state.user.role)))
                    ? `<button class="btn btn-ghost btn-xs text-danger" data-del-gp="${esc(gp.id)}">Remove</button>` : ""}
                </div>
                <strong class="text-sm mt-1" style="display:block;">${esc(gp.title)}</strong>
                <div class="text-xs text-muted">@${esc(gp.author_username)} &middot; ${timeAgo(gp.created_at)}</div>
                <p class="text-sm mt-1">${esc(gp.body)}</p>
                ${(gp.replies || []).map((r) => `<div class="comment-replies text-xs mb-1"><strong>@${esc(r.author_username)}:</strong> ${esc(r.body)}</div>`).join("")}
                ${mem && mem.status === "active" ? `
                  <form class="flex gap-2 mt-2" data-gp-reply="${esc(gp.id)}">
                    <input class="input" name="body" placeholder="Reply..." required style="padding:0.35rem 0.6rem;font-size:0.82rem;" />
                    <button class="btn btn-outline btn-xs" type="submit">Reply</button>
                  </form>
                ` : ""}
              </div>
            `).join("") || `<div class="card text-sm text-muted">No discussions yet.</div>`}
          </div>

          <div>
            <h3 class="mb-2" style="font-size:1rem;">Members (${res.members.length})</h3>
            <div class="card">
              ${res.members.map((m) => `
                <div class="flex-between mb-2">
                  <div>
                    <strong class="text-sm">${esc(m.display_name)}</strong>
                    <span class="text-xs text-muted">@${esc(m.username)} &middot; ${esc(m.role)} (${esc(m.status)})</span>
                  </div>
                  ${isGrpMod && m.user_id !== state.user.id ? `
                    <div class="flex gap-1">
                      ${m.status === "pending" ? `<button class="btn btn-teal btn-xs" data-gm-act="approve" data-gm-uid="${esc(m.user_id)}">Approve</button>` : ""}
                      <button class="btn btn-outline btn-xs text-danger" data-gm-act="ban" data-gm-uid="${esc(m.user_id)}">Ban</button>
                    </div>
                  ` : ""}
                </div>
              `).join("")}
            </div>
          </div>
        </div>
      `}
    `;

    const jBtn = container.querySelector("#grp-join-btn");
    if (jBtn) jBtn.onclick = async () => { await apiFetch(`/api/groups/${g.id}/join`, { method: "POST" }); renderGroupsPage(container, state, g.id); };
    const lBtn = container.querySelector("#grp-leave-btn");
    if (lBtn) lBtn.onclick = async () => { await apiFetch(`/api/groups/${g.id}/leave`, { method: "POST" }); renderGroupsPage(container, state, g.id); };

    const gpForm = container.querySelector("#grp-post-form");
    if (gpForm) {
      gpForm.onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(gpForm);
        await apiFetch(`/api/groups/${g.id}/posts`, {
          method: "POST",
          body: { post_type: fd.get("post_type"), title: fd.get("title"), body: fd.get("body"), is_pinned: fd.get("post_type") === "announcement" },
        });
        renderGroupsPage(container, state, g.id);
      };
    }
    container.querySelectorAll("[data-gp-reply]").forEach((f) => {
      f.onsubmit = async (ev) => {
        ev.preventDefault();
        await apiFetch(`/api/group-posts/${f.dataset.gpReply}/replies`, { method: "POST", body: { body: new FormData(f).get("body") } });
        renderGroupsPage(container, state, g.id);
      };
    });
    container.querySelectorAll("[data-del-gp]").forEach((b) => {
      b.onclick = async () => { await apiFetch(`/api/group-posts/${b.dataset.delGp}`, { method: "DELETE" }); renderGroupsPage(container, state, g.id); };
    });
    container.querySelectorAll("[data-gm-act]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/groups/${g.id}/members/${b.dataset.gmUid}/manage`, { method: "POST", body: { action: b.dataset.gmAct } });
        renderGroupsPage(container, state, g.id);
      };
    });
    return;
  }

  const res = await apiFetch("/api/groups");
  container.innerHTML = `
    <div class="card mb-3 flex-between flex-wrap">
      <div>
        <h2 style="margin:0;font-size:1.2rem;">Community Groups</h2>
        <p class="text-sm text-muted" style="margin:0.2rem 0 0;">Join location-based and interest-based neighborhoods across Mumbai, Palghar &amp; beyond.</p>
      </div>
      ${state.user ? `<button class="btn btn-primary btn-sm" id="new-grp-btn">+ Create Group</button>` : ""}
    </div>
    <div class="grid-2">
      ${res.groups.map((g) => `
        <div class="card" style="cursor:pointer;" data-hash-nav="#groups/${esc(g.id)}">
          <div class="flex-between mb-1">
            <strong>${esc(g.name)}</strong>
            <span class="badge">${esc(g.privacy)}</span>
          </div>
          <p class="text-sm text-secondary mb-2">${esc(g.description)}</p>
          <div class="text-xs text-muted">${g.members_count} members ${g.location_name ? `&middot; ${esc(g.location_name)}` : ""}</div>
        </div>
      `).join("")}
    </div>
  `;

  const nBtn = container.querySelector("#new-grp-btn");
  if (nBtn) {
    nBtn.onclick = () => {
      const m = openModal(`
        <div class="flex-between mb-3"><strong>Create Community Group</strong><button class="btn btn-ghost btn-sm" id="ng-close">Close</button></div>
        <form id="ng-form">
          <div class="form-group"><label class="form-label">Group Name</label><input class="input" name="name" required maxlength="80" /></div>
          <div class="form-group"><label class="form-label">Description</label><textarea class="textarea" name="description" required></textarea></div>
          <div class="grid-2">
            <div class="form-group"><label class="form-label">Privacy</label><select class="select" name="privacy"><option value="public">Public</option><option value="private">Private (Approval Required)</option></select></div>
            <div class="form-group"><label class="form-label">Location</label><select class="select" name="location_id"><option value="">General</option>${state.locations.map((l) => `<option value="${esc(l.id)}">${esc(l.name)}</option>`).join("")}</select></div>
          </div>
          <button class="btn btn-primary" type="submit">Create Group</button>
        </form>
      `);
      m.querySelector("#ng-close").onclick = closeModal;
      m.querySelector("#ng-form").onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(ev.target);
        try {
          const out = await apiFetch("/api/groups", {
            method: "POST",
            body: { name: fd.get("name"), description: fd.get("description"), privacy: fd.get("privacy"), location_id: fd.get("location_id") || null },
          });
          closeModal();
          window.location.hash = `#groups/${out.group_id}`;
        } catch (err) { showToast(err.message, "error"); }
      };
    };
  }
}

/* ---------------- 7. EVENTS AROUND YOU & COMMUNITY POLLS ---------------- */

export async function renderEventsAndPollsPage(container, state) {
  const [evRes, pollRes] = await Promise.all([apiFetch("/api/events"), apiFetch("/api/polls")]);
  const activeTab = state.epTab || "events";

  container.innerHTML = `
    <div class="tab-bar">
      <button class="tab-btn ${activeTab === "events" ? "active" : ""}" data-eptab="events">Events Around You (${evRes.events.length})</button>
      <button class="tab-btn ${activeTab === "polls" ? "active" : ""}" data-eptab="polls">Community Polls (${pollRes.polls.length})</button>
    </div>
    <div id="ep-body"></div>
  `;
  container.querySelectorAll("[data-eptab]").forEach((b) => {
    b.onclick = () => {
      const targetSub = b.dataset.eptab;
      state.epTab = targetSub;
      const targetHash = targetSub === "polls" ? "#polls" : "#events";
      if (window.location.hash !== targetHash) {
        window.location.hash = targetHash;
      } else {
        renderEventsAndPollsPage(container, state);
      }
    };
  });

  const body = container.querySelector("#ep-body");
  if (activeTab === "events") {
    const myEvents = (evRes.my_events || []).filter((e) => e.moderation_status !== "approved");
    const statusBadge = (st) => {
      if (st === "approved") return `<span class="badge badge-verified">Approved</span>`;
      if (st === "changes_requested") return `<span class="badge badge-community_submitted">Changes Requested</span>`;
      if (st === "rejected") return `<span class="badge badge-disputed">Rejected</span>`;
      return `<span class="badge badge-under_review">Pending Approval</span>`;
    };
    const openEventFormModal = (existingEvt = null) => {
      const canDirect = Boolean(state.user && (state.user.is_trusted_contributor || ["moderator", "admin"].includes(state.user.role)));
      const startsVal = existingEvt?.starts_at ? existingEvt.starts_at.slice(0, 16) : "";
      const m = openModal(`
        <div class="flex-between mb-3">
          <strong>${existingEvt ? "Edit & Resubmit Event" : "Create Local Event"}</strong>
          <button class="btn btn-ghost btn-sm" id="ne-close">Close</button>
        </div>
        <p class="text-xs text-muted mb-2">${canDirect
          ? "Trusted contributors and moderators can publish events directly."
          : "Submitted events require moderator approval before becoming publicly visible."}</p>
        <form id="ne-form">
          <div class="form-group"><label class="form-label">Event Title</label><input class="input" name="title" value="${esc(existingEvt?.title || "")}" required maxlength="200" /></div>
          <div class="grid-2">
            <div class="form-group"><label class="form-label">Category</label><select class="select" name="category_id">${renderGroupedCategoryOptions(state.categories || [], existingEvt?.category_id || "cat-events", { includePillarOption: false, fallbackCategoryId: "cat-events" })}</select></div>
            <div class="form-group"><label class="form-label">Location</label><select class="select" name="location_id">${state.locations.map((l) => `<option value="${esc(l.id)}" ${l.id === existingEvt?.location_id ? "selected" : ""}>${esc(l.name)}</option>`).join("")}</select></div>
          </div>
          <div class="grid-2">
            <div class="form-group"><label class="form-label">Venue / Address</label><input class="input" name="location_label" value="${esc(existingEvt?.location_label || "")}" /></div>
            <div class="form-group"><label class="form-label">Date &amp; Time</label><input class="input" type="datetime-local" name="starts_at" value="${esc(startsVal)}" required /></div>
          </div>
          <div class="form-group"><label class="form-label">Description</label><textarea class="textarea" name="description" required>${esc(existingEvt?.description || "")}</textarea></div>
          <div class="form-group"><label class="form-label">Event Photo (Optional)</label><input class="input" type="file" name="media" accept="image/*" /></div>
          <button class="btn btn-primary" type="submit">${existingEvt ? "Save & Resubmit" : (canDirect ? "Publish Event" : "Submit Event for Approval")}</button>
        </form>
      `);
      m.querySelector("#ne-close").onclick = closeModal;
      m.querySelector("#ne-form").onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          const url = existingEvt ? `/api/events/${existingEvt.id}` : "/api/events";
          const method = existingEvt ? "PUT" : "POST";
          const res = await uploadWithProgress(url, new FormData(ev.target), null, method);
          closeModal();
          showToast(
            res?.moderation_status === "approved"
              ? "Event published to Events Around You!"
              : "Event submitted for moderator approval!",
            "success"
          );
          renderEventsAndPollsPage(container, state);
        } catch (err) { showToast(err.message, "error"); }
      };
    };

    body.innerHTML = `
      <div class="card mb-3 flex-between flex-wrap">
        <div>
          <h2 style="margin:0;font-size:1.15rem;">Events Around You</h2>
          <p class="text-xs text-muted" style="margin:0.15rem 0 0;">Festivals, cultural programs, sports tournaments, concerts, and local gatherings.</p>
        </div>
        ${state.user ? `<button class="btn btn-primary btn-sm" id="new-evt-btn">+ Add Event</button>` : ""}
      </div>
      ${myEvents.length ? `
        <div class="card mb-3">
          <h3 style="margin:0 0 0.6rem;font-size:0.98rem;">Your Event Submissions</h3>
          ${myEvents.map((me) => `
            <div class="comment-item">
              <div class="flex-between flex-wrap">
                <div>
                  <strong>${esc(me.title)}</strong>
                  ${statusBadge(me.moderation_status)}
                  <div class="text-xs text-muted">${esc(me.location_label || me.location_name)} &middot; ${new Date(me.starts_at).toLocaleString()}</div>
                  ${me.moderation_notes ? `<div class="text-xs mt-1" style="color:var(--brand-violet);">Moderator note: ${esc(me.moderation_notes)}</div>` : ""}
                </div>
                <div class="flex gap-2">
                  ${["pending", "changes_requested"].includes(me.moderation_status) ? `<button class="btn btn-outline btn-xs" data-evt-edit="${esc(me.id)}">Edit &amp; Resubmit</button>` : ""}
                  ${["changes_requested", "rejected"].includes(me.moderation_status) ? `<button class="btn btn-ghost btn-xs" data-evt-appeal="${esc(me.id)}" data-evt-title="${esc(me.title)}">Appeal</button>` : ""}
                </div>
              </div>
            </div>
          `).join("")}
        </div>
      ` : ""}
      <div class="grid-2">
        ${evRes.events.map((e) => `
          <div class="card">
            ${e.media_url ? `<img src="${esc(e.media_url)}" alt="${esc(e.title)}" style="width:100%;height:170px;object-fit:cover;border-radius:10px;margin-bottom:0.65rem;" />` : ""}
            <div class="flex-between mb-1 flex-wrap">
              <span class="badge badge-loc">${esc(e.location_label || e.location_name)}</span>
              <div class="flex gap-1">
                <span class="badge badge-verified">Approved</span>
                <span class="badge" style="background:${esc(e.category_color)}20;color:${esc(e.category_color)}">${esc(e.category_name)}</span>
              </div>
            </div>
            <h3 style="margin:0.2rem 0;font-size:1.02rem;">${esc(e.title)}</h3>
            <div class="text-xs fw-600 mb-1" style="color:var(--brand-violet);">${new Date(e.starts_at).toLocaleString()}</div>
            <p class="text-sm text-secondary mb-2">${esc(e.description)}</p>
            <div class="flex-between">
              <span class="text-xs text-muted">${e.interested_count} interested</span>
              <div class="flex gap-2">
                <button class="btn ${e.is_interested ? "btn-teal" : "btn-outline"} btn-xs" data-evt-int="${esc(e.id)}" data-val="${e.is_interested ? "1" : "0"}">${e.is_interested ? "Interested ✓" : "Interested"}</button>
                <button class="btn btn-ghost btn-xs" data-evt-share="${esc(e.id)}">Share</button>
              </div>
            </div>
          </div>
        `).join("") || `<div class="card text-sm text-muted">No upcoming approved events yet.</div>`}
      </div>
    `;
    body.querySelectorAll("[data-evt-edit]").forEach((b) => {
      b.onclick = () => {
        const targetEvt = (evRes.my_events || []).find((x) => x.id === b.dataset.evtEdit);
        if (targetEvt) openEventFormModal(targetEvt);
      };
    });
    body.querySelectorAll("[data-evt-appeal]").forEach((b) => {
      b.onclick = () => {
        openAppealModal("event", b.dataset.evtAppeal, b.dataset.evtTitle || "Event", state, () => renderEventsAndPollsPage(container, state));
      };
    });
    body.querySelectorAll("[data-evt-int]").forEach((b) => {
      b.onclick = async () => {
        if (!state.user) return openAuthModal(state, () => renderEventsAndPollsPage(container, state));
        await apiFetch(`/api/events/${b.dataset.evtInt}/interested`, { method: b.dataset.val === "1" ? "DELETE" : "POST" });
        renderEventsAndPollsPage(container, state);
      };
    });
    body.querySelectorAll("[data-evt-share]").forEach((b) => {
      b.onclick = async () => {
        const url = `${window.location.origin}/#events`;
        if (navigator.clipboard) await navigator.clipboard.writeText(url);
        showToast("Event link copied!", "success");
      };
    });
    const neBtn = body.querySelector("#new-evt-btn");
    if (neBtn) {
      neBtn.onclick = () => openEventFormModal(null);
    }
  } else {
    body.innerHTML = `
      <div class="card mb-3 flex-between flex-wrap">
        <div>
          <h2 style="margin:0;font-size:1.15rem;">Community Polls</h2>
          <p class="text-xs text-muted" style="margin:0.15rem 0 0;">One vote per user. Poll results reflect participant opinions and are distinct from verified public facts.</p>
        </div>
        ${state.user ? `<button class="btn btn-primary btn-sm" id="new-poll-btn">+ Create Poll</button>` : ""}
      </div>
      ${pollRes.polls.map((p) => {
        const total = Math.max(p.total_votes, 1);
        return `
          <div class="card mb-3">
            <div class="flex-between mb-1">
              <span class="badge badge-community_submitted">Community Poll</span>
              <span class="text-xs text-muted">${p.location_name ? esc(p.location_name) : "General"} &middot; ${p.total_votes} votes</span>
            </div>
            <h3 style="margin:0.25rem 0;font-size:1.05rem;">${esc(p.question)}</h3>
            ${p.description ? `<p class="text-xs text-secondary mb-2">${esc(p.description)}</p>` : ""}
            <div>
              ${p.options.map((opt) => {
                const pct = p.total_votes ? Math.round((opt.votes_count / total) * 100) : 0;
                const sel = p.my_vote_option_id === opt.id;
                return `
                  <button class="poll-option-btn ${sel ? "selected" : ""}" data-vote-poll="${esc(p.id)}" data-vote-opt="${esc(opt.id)}">
                    <div class="poll-fill" style="width:${pct}%"></div>
                    <span>${esc(opt.label)} ${sel ? "(Your vote)" : ""}</span>
                    <span>${pct}% (${opt.votes_count})</span>
                  </button>
                `;
              }).join("")}
            </div>
            <div class="flex-between text-xs text-muted mt-1">
              <span>Closes: ${new Date(p.expires_at).toLocaleDateString()}</span>
              <button class="btn btn-ghost btn-xs" data-share-poll="${esc(p.id)}">Share Poll</button>
            </div>
          </div>
        `;
      }).join("")}
    `;

    body.querySelectorAll("[data-vote-poll]").forEach((b) => {
      b.onclick = async () => {
        if (!state.user) return openAuthModal(state, () => renderEventsAndPollsPage(container, state));
        try {
          await apiFetch(`/api/polls/${b.dataset.votePoll}/vote`, { method: "POST", body: { option_id: b.dataset.voteOpt } });
          showToast("Vote recorded!", "success");
          renderEventsAndPollsPage(container, state);
        } catch (err) { showToast(err.message, "error"); }
      };
    });
    body.querySelectorAll("[data-share-poll]").forEach((b) => {
      b.onclick = async () => {
        if (navigator.clipboard) await navigator.clipboard.writeText(`${window.location.origin}/#polls`);
        showToast("Poll link copied!", "success");
      };
    });

    const npBtn = body.querySelector("#new-poll-btn");
    if (npBtn) {
      npBtn.onclick = () => {
        const m = openModal(`
          <div class="flex-between mb-3"><strong>Create Community Poll</strong><button class="btn btn-ghost btn-sm" id="np-close">Close</button></div>
          <form id="np-form">
            <div class="form-group"><label class="form-label">Question</label><input class="input" name="question" required maxlength="220" placeholder="e.g., Is the road near your area still damaged?" /></div>
            <div class="form-group"><label class="form-label">Options (one per line, 2 to 6 options)</label><textarea class="textarea" name="options" required placeholder="Yes, needs urgent repair\nPartially repaired\nFully repaired"></textarea></div>
            <div class="grid-2">
              <div class="form-group"><label class="form-label">Location (Optional)</label><select class="select" name="location_id"><option value="">General</option>${state.locations.map((l) => `<option value="${esc(l.id)}">${esc(l.name)}</option>`).join("")}</select></div>
              <div class="form-group"><label class="form-label">Duration (Days)</label><input class="input" type="number" name="duration_days" value="7" min="1" max="30" /></div>
            </div>
            <button class="btn btn-primary" type="submit">Publish Poll</button>
          </form>
        `);
        m.querySelector("#np-close").onclick = closeModal;
        m.querySelector("#np-form").onsubmit = async (ev) => {
          ev.preventDefault();
          const fd = new FormData(ev.target);
          const opts = String(fd.get("options")).split("\n").map((s) => s.trim()).filter(Boolean);
          try {
            await apiFetch("/api/polls", {
              method: "POST",
              body: { question: fd.get("question"), options: opts, location_id: fd.get("location_id") || null, duration_days: Number(fd.get("duration_days") || 7) },
            });
            closeModal();
            showToast("Poll published!", "success");
            renderEventsAndPollsPage(container, state);
          } catch (err) { showToast(err.message, "error"); }
        };
      };
    }
  }
}

/* ---------------- 8. COMMUNITIES HUB ---------------- */

export async function renderCommunitiesPage(container, state, sectionParam = null, itemIdParam = null) {
  let activeSection = sectionParam;
  if (activeSection === "polls") {
    state.epTab = "polls";
    activeSection = "events";
  } else if (activeSection === "events") {
    state.epTab = "events";
  } else if (!["groups", "civic", "events"].includes(activeSection)) {
    activeSection = state.communitiesTab || "groups";
  }
  state.communitiesTab = activeSection;

  container.innerHTML = `
    <div class="card mb-3 communities-hub-bar">
      <div class="flex-between flex-wrap mb-2">
        <div>
          <h2 style="margin:0;font-size:1.2rem;">Communities</h2>
          <p class="text-xs text-muted" style="margin:0.15rem 0 0;">Local neighborhood groups, Civic Watch issue tracker, community events &amp; polls.</p>
        </div>
      </div>
      <div class="tab-bar mb-0" id="communities-tabs">
        <button class="tab-btn ${activeSection === "groups" ? "active" : ""}" data-comm-tab="groups">Groups</button>
        <button class="tab-btn ${activeSection === "civic" ? "active" : ""}" data-comm-tab="civic">Civic Watch</button>
        <button class="tab-btn ${activeSection === "events" ? "active" : ""}" data-comm-tab="events">Events &amp; Polls</button>
      </div>
    </div>
    <div id="communities-subview"><div class="card text-sm text-muted">Loading community section...</div></div>
  `;

  container.querySelectorAll("[data-comm-tab]").forEach((btn) => {
    btn.onclick = () => {
      const targetTab = btn.dataset.commTab;
      if (targetTab === "groups") {
        window.location.hash = "#groups";
      } else if (targetTab === "civic") {
        window.location.hash = "#civic";
      } else {
        state.epTab = "events";
        window.location.hash = "#events";
      }
    };
  });

  const subview = container.querySelector("#communities-subview");
  if (activeSection === "civic") {
    await renderCivicWatchPage(subview, state, itemIdParam || null);
  } else if (activeSection === "events") {
    await renderEventsAndPollsPage(subview, state);
  } else {
    await renderGroupsPage(subview, state, itemIdParam || null);
  }
}
