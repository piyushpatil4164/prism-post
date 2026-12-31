import { apiFetch, esc, timeAgo, uploadWithProgress } from "./api.js?v=stage2.1.1";

export const ICONS = {
  home: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/></svg>`,
  compass: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/></svg>`,
  "map-pin": `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>`,
  grid: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>`,
  search: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>`,
  bell: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>`,
  message: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>`,
  user: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>`,
  shield: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>`,
  plus: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2.4"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
  sun: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>`,
  moon: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>`,
  activity: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>`,
  map: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><polygon points="1 6 1 22 8 18 16 22 23 18 23 2 16 6 8 2 1 6"/><line x1="8" y1="2" x2="8" y2="18"/><line x1="16" y1="6" x2="16" y2="22"/></svg>`,
  radio: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="2"/><path d="M16.24 7.76a6 6 0 0 1 0 8.49m-8.48-.01a6 6 0 0 1 0-8.49m11.31-2.82a10 10 0 0 1 0 14.14m-14.14 0a10 10 0 0 1 0-14.14"/></svg>`,
  bookmark: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`,
  wrench: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>`,
  users: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>`,
  calendar: `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>`,
  menu: `<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>`,
  checkBadge: `<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M12 2l2.4 2.1 3.1-.3.8 3 2.7 1.6-1 3 1 3-2.7 1.6-.8 3-3.1-.3L12 22l-2.4-2.1-3.1.3-.8-3-2.7-1.6 1-3-1-3 2.7-1.6.8-3 3.1.3L12 2zm-1.1 13.2l5-5-1.2-1.2-3.8 3.8-1.9-1.9-1.2 1.2 3.1 3.1z"/></svg>`,
};

export function showToast(message, type = "info") {
  const root = document.getElementById("toast-root");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  root.appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

let _lastModalTrigger = null;
let _lastLightboxTrigger = null;

function _isModalVisible(el) {
  return Boolean(el && !el.classList.contains("hidden"));
}

function _onModalKeyDown(ev) {
  if (ev.key !== "Escape") return;
  if (_isModalVisible(document.getElementById("lightbox-root"))) return;
  const root = document.getElementById("modal-root");
  if (_isModalVisible(root)) {
    ev.preventDefault();
    closeModal();
  }
}

function _onLightboxKeyDown(ev) {
  if (ev.key !== "Escape") return;
  const root = document.getElementById("lightbox-root");
  if (_isModalVisible(root)) {
    ev.preventDefault();
    closeLightbox();
  }
}

function _focusFirstModalElement(box) {
  if (!box) return;
  const selectors = [
    "[autofocus]:not([disabled])",
    "input:not([type='hidden']):not([disabled]), select:not([disabled]), textarea:not([disabled])",
    "button:not([disabled]), a[href]",
  ];
  for (const sel of selectors) {
    const candidate = box.querySelector(sel);
    if (candidate instanceof HTMLElement && candidate.offsetParent !== null) {
      candidate.focus();
      return;
    }
  }
  box.focus();
}

export function openModal(html, wide = false) {
  const root = document.getElementById("modal-root");
  if (!root) return null;
  if (root.classList.contains("hidden")) {
    _lastModalTrigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }

  root.setAttribute("role", "dialog");
  root.setAttribute("aria-modal", "true");
  root.innerHTML = `<div class="modal-box ${wide ? "modal-wide" : ""}" tabindex="-1">${html}</div>`;
  const box = root.querySelector(".modal-box");

  const heading = box && box.querySelector("h1, h2, h3, h4, [data-modal-title], strong");
  if (heading) {
    if (!heading.id) heading.id = "prism-modal-title";
    root.setAttribute("aria-labelledby", heading.id);
    root.removeAttribute("aria-label");
  } else {
    root.removeAttribute("aria-labelledby");
    root.setAttribute("aria-label", "Dialog");
  }

  root.classList.remove("hidden");
  root.onclick = (ev) => {
    if (ev.target === root) closeModal();
  };
  document.removeEventListener("keydown", _onModalKeyDown);
  document.addEventListener("keydown", _onModalKeyDown);
  _focusFirstModalElement(box);
  return box;
}

export function closeModal() {
  const root = document.getElementById("modal-root");
  document.removeEventListener("keydown", _onModalKeyDown);
  if (root) {
    root.classList.add("hidden");
    root.innerHTML = "";
    root.removeAttribute("aria-labelledby");
    root.removeAttribute("aria-label");
    root.onclick = null;
  }
  const trigger = _lastModalTrigger;
  _lastModalTrigger = null;
  if (trigger && trigger.isConnected) {
    trigger.focus();
  }
}

export function closeLightbox() {
  const root = document.getElementById("lightbox-root");
  document.removeEventListener("keydown", _onLightboxKeyDown);
  if (root) {
    root.classList.add("hidden");
    root.innerHTML = "";
    root.onclick = null;
  }
  const trigger = _lastLightboxTrigger;
  _lastLightboxTrigger = null;
  if (trigger && trigger.isConnected) {
    trigger.focus();
  }
}

export function openLightbox(src, triggerEl = null) {
  const root = document.getElementById("lightbox-root");
  if (!root) return;
  if (root.classList.contains("hidden")) {
    const fallback = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    _lastLightboxTrigger = triggerEl instanceof HTMLElement ? triggerEl : fallback;
  }
  root.setAttribute("role", "dialog");
  root.setAttribute("aria-modal", "true");
  root.setAttribute("aria-label", "Image viewer");
  root.innerHTML = `
    <button class="lightbox-close" type="button" aria-label="Close viewer">&times;</button>
    <img src="${esc(src)}" alt="Full size media preview" />
  `;
  root.classList.remove("hidden");
  root.onclick = (ev) => {
    if (ev.target === root || ev.target.classList.contains("lightbox-close")) {
      closeLightbox();
    }
  };
  document.removeEventListener("keydown", _onLightboxKeyDown);
  document.addEventListener("keydown", _onLightboxKeyDown);
  const closeBtn = root.querySelector(".lightbox-close");
  if (closeBtn instanceof HTMLElement) {
    requestAnimationFrame(() => {
      if (closeBtn.isConnected && _isModalVisible(root)) closeBtn.focus();
    });
  }
}

export function avatarHtml(user, sizeClass = "") {
  if (!user || user.is_anonymous) {
    return `<div class="avatar ${sizeClass}" style="background:#334155;">?</div>`;
  }
  if (user.avatar_url) {
    return `<img class="avatar ${sizeClass}" src="${esc(user.avatar_url)}" alt="${esc(user.display_name || user.username)}" />`;
  }
  const initials = (user.display_name || user.username || "P").slice(0, 2).toUpperCase();
  return `<div class="avatar ${sizeClass}">${esc(initials)}</div>`;
}

export const SUBCATEGORY_PRESETS = {
  "cat-issues": [
    { val: "damaged_roads", label: "Damaged Roads" },
    { val: "water_supply", label: "Water Supply" },
    { val: "electricity", label: "Electricity" },
    { val: "garbage", label: "Garbage" },
    { val: "drainage", label: "Drainage" },
    { val: "streetlights", label: "Streetlights" },
    { val: "infrastructure", label: "Public Infrastructure" },
  ],
  "cat-traffic": [
    { val: "highway_delay", label: "Highway Delay" },
    { val: "road_closure", label: "Road Closure" },
    { val: "rail_transit", label: "Rail & Public Transit" },
    { val: "accident", label: "Accident" },
  ],
  "cat-weather": [
    { val: "heavy_rain", label: "Heavy Rainfall" },
    { val: "flooding", label: "Flooding / Waterlogging" },
    { val: "high_tide", label: "High Tide Advisory" },
    { val: "storm_alert", label: "Storm Alert" },
  ],
  "cat-safety": [
    { val: "emergency_alert", label: "Emergency Alert" },
    { val: "hazard", label: "Public Hazard" },
    { val: "civic_safety", label: "Neighborhood Safety" },
  ],
};

export function splitCategoryHierarchy(categories = []) {
  const active = categories.filter((c) => c && c.id);
  const pillars = active.filter((c) => !c.parent_id);
  const byId = new Map(active.map((c) => [c.id, c]));

  const collectDescendants = (parentId, depth = 0, seen = new Set()) => {
    const out = [];
    for (const c of active) {
      if (c.parent_id === parentId && !seen.has(c.id)) {
        seen.add(c.id);
        out.push({ ...c, depth });
        out.push(...collectDescendants(c.id, depth + 1, seen));
      }
    }
    return out;
  };

  const findRootPillarId = (catId) => {
    let curr = byId.get(catId);
    const seen = new Set();
    while (curr && curr.parent_id && byId.has(curr.parent_id) && !seen.has(curr.id)) {
      seen.add(curr.id);
      curr = byId.get(curr.parent_id);
    }
    return curr ? curr.id : (pillars[0]?.id || "");
  };

  return { pillars, byId, collectDescendants, findRootPillarId };
}

export function renderGroupedCategoryOptions(categories = [], selectedId = "", { includeAllLabel = "", includePillarOption = true, fallbackCategoryId = "" } = {}) {
  const { pillars, collectDescendants } = splitCategoryHierarchy(categories);
  const resolvedSelected = selectedId || fallbackCategoryId || "";
  let html = includeAllLabel ? `<option value="">${esc(includeAllLabel)}</option>` : "";
  if (pillars.length === 0) {
    return html + categories.map((c) => `<option value="${esc(c.id)}" ${c.id === resolvedSelected ? "selected" : ""}>${esc(c.name)}</option>`).join("");
  }
  for (const p of pillars) {
    const kids = collectDescendants(p.id);
    if (kids.length === 0) {
      html += `<option value="${esc(p.id)}" ${p.id === resolvedSelected ? "selected" : ""}>${esc(p.name)}</option>`;
      continue;
    }
    html += `<optgroup label="${esc(p.name)}">`;
    if (includePillarOption) {
      html += `<option value="${esc(p.id)}" ${p.id === resolvedSelected ? "selected" : ""}>All ${esc(p.name)}</option>`;
    }
    for (const ch of kids) {
      const prefix = ch.depth > 0 ? "↳ ".repeat(Math.min(ch.depth, 2)) : "";
      html += `<option value="${esc(ch.id)}" ${ch.id === resolvedSelected ? "selected" : ""}>${prefix}${esc(ch.name)}</option>`;
    }
    html += `</optgroup>`;
  }
  return html;
}

export function verificationLabelText(status) {
  if (status === "verified") return "Verified";
  if (status === "under_review") return "Under Review";
  if (status === "disputed") return "Disputed";
  if (status === "corrected") return "Corrected";
  if (status === "false_misleading") return "False / Misleading";
  return "Pending Verification";
}

export function verificationBadgeHtml(status) {
  if (status === "verified") {
    return `<span class="badge badge-verified" title="Reviewed and confirmed by Prism Post moderation">${ICONS.checkBadge} Verified</span>`;
  }
  if (status === "under_review") {
    return `<span class="badge badge-under_review" title="Flagged or actively being reviewed by moderators">Under Review</span>`;
  }
  if (status === "disputed") {
    return `<span class="badge badge-disputed" title="Disputed by community evidence or moderator review">Disputed</span>`;
  }
  if (status === "corrected") {
    return `<span class="badge badge-corrected" title="Updated with an approved community or editorial correction">Corrected</span>`;
  }
  if (status === "false_misleading") {
    return `<span class="badge badge-false_misleading" title="Marked false or misleading after moderator verification">False / Misleading</span>`;
  }
  return `<span class="badge badge-community_submitted" title="Submitted by a community member; pending moderator verification">Pending Verification</span>`;
}

function linkifyText(rawText) {
  const escaped = esc(rawText || "");
  return escaped.replace(/#([A-Za-z0-9_]{2,40})/g, `<span class="hashtag-link" data-hashtag="$1">#$1</span>`);
}

export function renderPostCard(post, state, options = {}) {
  const author = post.author || {};
  const isAnon = Boolean(post.is_anonymous);
  const showSensitive = state.preferences?.show_sensitive_content;
  const mediaList = post.media || [];
  const gridClass = mediaList.length === 1 ? "count-1" : mediaList.length === 2 ? "count-2" : "count-multi";

  let mediaHtml = "";
  if (mediaList.length > 0) {
    const itemsHtml = mediaList
      .map((m) => {
        if (m.media_type === "video") {
          return `<video class="post-video" src="${esc(m.url)}" controls preload="metadata"></video>`;
        }
        return `<img class="post-media-item" src="${esc(m.url)}" alt="${esc(post.caption)}" loading="lazy" tabindex="0" role="button" data-lightbox="${esc(m.url)}" />`;
      })
      .join("");
    mediaHtml = `
      <div class="post-media-wrap">
        ${post.is_sensitive && !showSensitive ? `
          <div class="sensitive-overlay" data-sensitive-gate>
            <strong>Sensitive Content Warning</strong>
            <span class="text-xs">Moderators marked this media as potentially sensitive.</span>
            <button class="btn btn-outline btn-sm" style="color:#fff;border-color:rgba(255,255,255,0.4)" data-reveal-sensitive>Show Media</button>
          </div>
        ` : ""}
        <div class="post-media-grid ${gridClass}">${itemsHtml}</div>
      </div>
    `;
  }

  return `
    <article class="post-card" data-post-id="${esc(post.id)}">
      <div class="post-header">
        <div class="post-author-wrap">
          ${avatarHtml(author)}
          <div>
            <div class="flex-center">
              ${isAnon
                ? `<strong class="text-sm">Anonymous Citizen Reporter</strong>`
                : `<a href="#profile/${esc(author.username)}" class="text-sm fw-600" data-profile-link="${esc(author.username)}">${esc(author.display_name || author.username)}</a>
                   ${author.is_verified_badge ? `<span style="color:var(--brand-blue)" title="Verified Reporter">${ICONS.checkBadge}</span>` : ""}
                   <span class="text-xs text-muted">@${esc(author.username)}</span>`
              }
            </div>
            <div class="post-meta-line">
              <span>${timeAgo(post.created_at)}</span>
              <span>&middot;</span>
              <span class="badge badge-loc" style="cursor:pointer" data-loc-filter="${esc(post.location.id)}">${esc(post.location.label || post.location.name)}${post.location.is_approximate ? " (Approx.)" : ""}</span>
            </div>
          </div>
        </div>
        <div class="flex-center">
          ${!isAnon && !post.is_owner && state.user ? `
            <button class="btn ${post.is_following_author ? "btn-outline" : "btn-teal"} btn-xs" data-follow-author="${esc(author.id)}">
              ${post.is_following_author ? "Following" : "Follow"}
            </button>
          ` : ""}
          ${post.is_owner ? `
            <button class="btn btn-ghost btn-xs" data-edit-post="${esc(post.id)}">Edit</button>
            <button class="btn btn-ghost btn-xs text-danger" data-delete-post="${esc(post.id)}">Delete</button>
          ` : ""}
        </div>
      </div>

      <div class="post-badges-row">
        ${post.is_breaking ? `<span class="badge badge-breaking">BREAKING NEWS</span>` : ""}
        ${verificationBadgeHtml(post.verification_status)}
        <span class="badge" style="background:${esc(post.category.color)}20;color:${esc(post.category.color)};cursor:pointer" data-cat-filter="${esc(post.category.id)}">${esc(post.category.name)}</span>
        ${isAnon ? `<span class="badge badge-anon">Anonymous Report</span>` : ""}
        ${options.showModAttribution && author.mod_attributed_username ? `<span class="badge badge-under_review">Mod Audit: @${esc(author.mod_attributed_username)}</span>` : ""}
      </div>

      <div class="post-body">
        <h2 class="post-caption" data-post-caption>${esc(post.caption)}</h2>
        ${post.description ? `<p class="post-desc" data-post-desc>${linkifyText(post.description)}</p>` : ""}
        <div class="flex gap-2 mt-2 flex-wrap">
          <button class="btn btn-ghost btn-xs" data-translate-post="${esc(post.id)}" data-orig-cap="${esc(post.caption)}" data-orig-desc="${esc(post.description || "")}">
            Translate (${esc((state.language || "en").toUpperCase())})
          </button>
          <button class="btn btn-ghost btn-xs" data-share-card="${esc(post.id)}">News Card</button>
          ${post.story_id
            ? `<a href="#stories/${esc(post.story_id)}" class="btn btn-ghost btn-xs" style="color:var(--brand-violet);">View Live Story</a>`
            : (state.user ? `<button class="btn btn-ghost btn-xs" data-start-story="${esc(post.id)}">+ Live Story</button>` : "")}
        </div>
      </div>

      ${mediaHtml}

      <div class="post-actions">
        <div class="post-actions-left">
          <button class="action-btn ${post.is_liked ? "liked" : ""}" data-like-post="${esc(post.id)}">
            <span>${post.is_liked ? "&#9829;" : "&#9825;"}</span>
            <span>${post.likes_count}</span>
          </button>
          <button class="action-btn" data-open-comments="${esc(post.id)}">
            <span>&#128172;</span>
            <span>${post.comments_count}</span>
          </button>
          <button class="action-btn" data-share-post="${esc(post.id)}">
            <span>&#8599;</span>
            <span>Share (${post.shares_count})</span>
          </button>
        </div>
        <div class="post-actions-right">
          <button class="action-btn ${post.is_saved ? "saved" : ""}" data-save-post="${esc(post.id)}" title="Save privately">
            ${post.is_saved ? "Saved" : "Save"}
          </button>
          <button class="action-btn" data-evidence-post="${esc(post.id)}" title="Supporting evidence (${post.evidence_count})">
            Evidence (${post.evidence_count})
          </button>
          <button class="action-btn text-muted" data-report-post="${esc(post.id)}">Report</button>
        </div>
      </div>
    </article>
  `;
}

export function openAuthModal(state, onSuccess, initialTab = "login") {
  const locOptions = (state.locations || [])
    .map((l) => `<option value="${esc(l.id)}" ${l.id === "loc-mumbai" ? "selected" : ""}>${esc(l.name)}${l.district ? ` (${esc(l.district)})` : ""}</option>`)
    .join("");

  const modal = openModal(`
    <div class="flex-between mb-3">
      <div class="flex-center">
        <img src="/static/assets/logo-mark.svg" width="32" height="32" alt="Prism Post" />
        <div>
          <strong style="font-size:1.05rem;">Prism Post</strong>
          <div class="text-xs text-muted">The World Through Your Lens.</div>
        </div>
      </div>
      <button class="btn btn-ghost btn-sm" id="auth-close-btn">Close</button>
    </div>

    <div class="tab-bar" id="auth-tabs">
      <button class="tab-btn ${initialTab === "login" ? "active" : ""}" data-atab="login">Sign In</button>
      <button class="tab-btn ${initialTab === "register" ? "active" : ""}" data-atab="register">Create Account</button>
      <button class="tab-btn ${initialTab === "forgot" ? "active" : ""}" data-atab="forgot">Forgot Password</button>
    </div>

    <div id="auth-panel-login" class="${initialTab === "login" ? "" : "hidden"}">
      <form id="login-form">
        <div class="form-group">
          <label class="form-label">Email or Username</label>
          <input class="input" name="identifier" required placeholder="you@example.com or username" />
        </div>
        <div class="form-group">
          <label class="form-label">Password</label>
          <input class="input" name="password" type="password" required placeholder="Your password" />
        </div>
        <button class="btn btn-primary" style="width:100%;justify-content:center;" type="submit">Sign In</button>
      </form>
      <div class="mt-3">
        <button class="btn btn-outline" id="google-login-btn" style="width:100%;justify-content:center;">
          Continue with Google
        </button>
        <p class="text-xs text-muted mt-2" id="google-oauth-hint"></p>
      </div>
    </div>

    <div id="auth-panel-register" class="${initialTab === "register" ? "" : "hidden"}">
      <form id="register-form">
        <div class="grid-2">
          <div class="form-group">
            <label class="form-label">Username</label>
            <input class="input" name="username" required pattern="[A-Za-z0-9_]{3,28}" placeholder="citizen_reporter" />
          </div>
          <div class="form-group">
            <label class="form-label">Display Name</label>
            <input class="input" name="display_name" required placeholder="Your Name" />
          </div>
        </div>
        <div class="form-group">
          <label class="form-label">Email Address</label>
          <input class="input" name="email" type="email" required placeholder="you@example.com" />
        </div>
        <div class="form-group">
          <label class="form-label">Password (min 8 chars, letters + numbers)</label>
          <input class="input" name="password" type="password" required minlength="8" />
        </div>
        <div class="form-group">
          <label class="form-label">Home / Preferred News Area (Optional)</label>
          <select class="select" name="location_id">${locOptions}</select>
        </div>
        <button class="btn btn-primary" style="width:100%;justify-content:center;" type="submit">Create Prism Post Account</button>
      </form>
    </div>

    <div id="auth-panel-forgot" class="${initialTab === "forgot" ? "" : "hidden"}">
      <form id="forgot-form">
        <div class="form-group">
          <label class="form-label">Account Email</label>
          <input class="input" name="email" type="email" required placeholder="you@example.com" />
        </div>
        <button class="btn btn-primary" style="width:100%;justify-content:center;" type="submit">Request Password Reset</button>
      </form>
      <div id="forgot-result" class="mt-3 text-sm"></div>
      <hr style="border:none;border-top:1px solid var(--border-color);margin:1rem 0;" />
      <form id="reset-form">
        <div class="form-group">
          <label class="form-label">Reset Token</label>
          <input class="input" name="token" required placeholder="Paste reset token" />
        </div>
        <div class="form-group">
          <label class="form-label">New Password</label>
          <input class="input" name="password" type="password" required minlength="8" />
        </div>
        <button class="btn btn-teal" style="width:100%;justify-content:center;" type="submit">Reset Password</button>
      </form>
    </div>
  `);

  modal.querySelector("#auth-close-btn").onclick = closeModal;
  modal.querySelectorAll("[data-atab]").forEach((btn) => {
    btn.onclick = () => {
      const tab = btn.dataset.atab;
      modal.querySelectorAll("[data-atab]").forEach((b) => b.classList.toggle("active", b.dataset.atab === tab));
      ["login", "register", "forgot"].forEach((p) => {
        modal.querySelector(`#auth-panel-${p}`).classList.toggle("hidden", p !== tab);
      });
    };
  });

  const hint = modal.querySelector("#google-oauth-hint");
  if (!state.googleOAuthEnabled) {
    hint.textContent = "Google OAuth activates once GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are configured in .env.";
  }

  modal.querySelector("#google-login-btn").onclick = async () => {
    if (!state.googleOAuthEnabled) {
      showToast("Google OAuth is not configured on this server. Use email/password or configure .env.", "error");
      return;
    }
    window.location.href = "/api/auth/google";
  };

  modal.querySelector("#login-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      const data = await apiFetch("/api/auth/login", {
        method: "POST",
        body: { identifier: fd.get("identifier"), password: fd.get("password") },
      });
      closeModal();
      showToast(`Welcome back, ${data.user.display_name}!`, "success");
      await onSuccess(data);
    } catch (err) {
      showToast(err.message, "error");
    }
  };

  modal.querySelector("#register-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      const data = await apiFetch("/api/auth/register", {
        method: "POST",
        body: {
          username: fd.get("username"),
          display_name: fd.get("display_name"),
          email: fd.get("email"),
          password: fd.get("password"),
          location_id: fd.get("location_id"),
        },
      });
      closeModal();
      if (data.dev_verification_token) {
        state.pendingDevVerifyToken = data.dev_verification_token;
      }
      showToast("Account created! Verify your email from the top banner.", "success");
      await onSuccess(data);
    } catch (err) {
      showToast(err.message, "error");
    }
  };

  modal.querySelector("#forgot-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      const res = await apiFetch("/api/auth/forgot-password", {
        method: "POST",
        body: { email: fd.get("email") },
      });
      const box = modal.querySelector("#forgot-result");
      box.innerHTML = `<div class="card">${esc(res.message)}${res.dev_reset_token ? `<br><small>Local reset token: <code>${esc(res.dev_reset_token)}</code></small>` : ""}</div>`;
      if (res.dev_reset_token) {
        modal.querySelector('#reset-form input[name="token"]').value = res.dev_reset_token;
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  };

  modal.querySelector("#reset-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      await apiFetch("/api/auth/reset-password", {
        method: "POST",
        body: { token: fd.get("token"), password: fd.get("password") },
      });
      showToast("Password updated! Please sign in.", "success");
      modal.querySelector('[data-atab="login"]').click();
    } catch (err) {
      showToast(err.message, "error");
    }
  };
}

function _bindHierarchicalCategoryPicker({
  categories,
  pillarSel,
  catSel,
  subSel,
  subCustomInput,
  initialCategoryId = "",
  initialSubcategory = "",
  onCategoryChange = null,
}) {
  const { pillars, byId, collectDescendants, findRootPillarId } = splitCategoryHierarchy(categories);
  const defaultLeaf = categories.find((c) => Boolean(c.parent_id)) || pillars[0];
  const seedCatId = (initialCategoryId && byId.has(initialCategoryId)) ? initialCategoryId : (defaultLeaf?.id || "");
  const initialPillarId = findRootPillarId(seedCatId);

  pillarSel.innerHTML = pillars
    .map((p) => `<option value="${esc(p.id)}" ${p.id === initialPillarId ? "selected" : ""}>${esc(p.name)} (Pillar)</option>`)
    .join("");

  const syncSubcategoryPicker = (catId, desiredSubcat = "") => {
    if (!subSel) return;
    const childSlugs = collectDescendants(catId).map((c) => ({ val: c.slug, label: c.name }));
    const presets = SUBCATEGORY_PRESETS[catId] || [];
    const seen = new Set();
    const opts = [];
    for (const item of [...presets, ...childSlugs]) {
      if (!seen.has(item.val)) {
        seen.add(item.val);
        opts.push(item);
      }
    }
    const cleanDesired = (desiredSubcat || "").trim();
    const matchesKnown = cleanDesired && seen.has(cleanDesired);
    subSel.innerHTML =
      `<option value="">None / General</option>` +
      opts.map((o) => `<option value="${esc(o.val)}" ${o.val === cleanDesired ? "selected" : ""}>${esc(o.label)}</option>`).join("") +
      `<option value="__custom__" ${cleanDesired && !matchesKnown ? "selected" : ""}>Custom topic...</option>`;

    if (subCustomInput) {
      const showCustom = Boolean(cleanDesired && !matchesKnown);
      subCustomInput.classList.toggle("hidden", !showCustom);
      subCustomInput.value = showCustom ? cleanDesired : "";
    }
  };

  const syncChildCategories = (pillarId, desiredCatId = "", desiredSubcat = "") => {
    const pillar = byId.get(pillarId);
    const kids = collectDescendants(pillarId);
    const choices = kids.length ? kids : (pillar ? [pillar] : []);
    const pickId = choices.some((c) => c.id === desiredCatId) ? desiredCatId : (choices[0]?.id || "");
    catSel.innerHTML = choices
      .map((c) => {
        const prefix = c.depth > 0 ? "↳ ".repeat(Math.min(c.depth, 2)) : "";
        return `<option value="${esc(c.id)}" data-anon="${c.allow_anonymous ? "1" : "0"}" ${c.id === pickId ? "selected" : ""}>${prefix}${esc(c.name)}${c.allow_anonymous ? " (Anon eligible)" : ""}</option>`;
      })
      .join("");
    syncSubcategoryPicker(pickId, desiredSubcat);
    if (onCategoryChange) onCategoryChange(pickId);
  };

  pillarSel.onchange = () => syncChildCategories(pillarSel.value, "", "");
  catSel.onchange = () => {
    syncSubcategoryPicker(catSel.value, "");
    if (onCategoryChange) onCategoryChange(catSel.value);
  };
  if (subSel && subCustomInput) {
    subSel.onchange = () => {
      const isCustom = subSel.value === "__custom__";
      subCustomInput.classList.toggle("hidden", !isCustom);
      if (isCustom) subCustomInput.focus();
      else subCustomInput.value = "";
    };
  }

  syncChildCategories(initialPillarId, seedCatId, initialSubcategory);
  return {
    selectCategory: (catId, subcat = "") => {
      const nextPillar = findRootPillarId(catId);
      pillarSel.value = nextPillar;
      syncChildCategories(nextPillar, catId, subcat);
    },
    readSubcategory: () => {
      if (!subSel) return "";
      if (subSel.value === "__custom__") return (subCustomInput?.value || "").trim();
      return (subSel.value || "").trim();
    },
  };
}

export function openCreatePostModal(state, onCreated) {
  if (!state.user) {
    openAuthModal(state, async () => { await onCreated(); });
    return;
  }

  const locOptions = (state.locations || [])
    .map((l) => `<option value="${esc(l.id)}" ${l.id === state.selectedLocationId ? "selected" : ""}>${esc(l.name)}${l.district ? ` — ${esc(l.district)}` : ""}</option>`)
    .join("");

  const modal = openModal(`
    <div class="flex-between mb-3">
      <div>
        <h2 style="margin:0;font-size:1.15rem;">Publish Community Update</h2>
        <div class="text-xs text-muted">Share photos, videos, and real-world events responsibly.</div>
      </div>
      <button class="btn btn-ghost btn-sm" id="cp-close">Close</button>
    </div>

    <form id="create-post-form">
      <div class="form-group">
        <label class="form-label">Photos or Videos (up to 6 files: JPEG, PNG, WebP, GIF, MP4, WebM, MOV)</label>
        <input class="input" type="file" id="cp-media" name="media" multiple accept="image/jpeg,image/png,image/webp,image/gif,video/mp4,video/webm,video/quicktime" />
        <div id="cp-media-preview" class="chip-cloud mt-2"></div>
      </div>

      <div class="form-group">
        <div class="flex-between mb-1">
          <label class="form-label" style="margin:0;">Headline / Caption (required, max 280 chars)</label>
          <button type="button" class="btn btn-ghost btn-xs" id="cp-ai-suggest-btn">AI Suggest Category</button>
        </div>
        <input class="input" name="caption" id="cp-caption" required maxlength="280" placeholder="What is happening right now?" />
      </div>

      <div id="cp-duplicate-box" class="card mb-3 hidden" style="border-color:#d97706;background:var(--status-review-bg);color:var(--status-review-fg);padding:0.75rem;"></div>

      <div class="form-group">
        <label class="form-label">Full Description &amp; Hashtags</label>
        <textarea class="textarea" name="description" id="cp-description" maxlength="4000" placeholder="Add context, details, landmarks, and #hashtags..."></textarea>
      </div>

      <div class="grid-3">
        <div class="form-group">
          <label class="form-label" for="cp-pillar">Pillar (Top Group)</label>
          <select class="select" id="cp-pillar"></select>
        </div>
        <div class="form-group">
          <label class="form-label" for="cp-category">Category</label>
          <select class="select" name="category_id" id="cp-category" required></select>
        </div>
        <div class="form-group">
          <label class="form-label" for="cp-subcategory">Subcategory (Optional)</label>
          <select class="select" id="cp-subcategory"></select>
          <input class="input mt-1 hidden" id="cp-subcategory-custom" maxlength="80" placeholder="Enter custom subcategory" />
        </div>
      </div>

      <div class="grid-2">
        <div class="form-group">
          <label class="form-label">Event Location (distinct from profile)</label>
          <div class="flex gap-2">
            <select class="select" name="location_id" id="cp-location" required>${locOptions}</select>
            <button type="button" class="btn btn-outline btn-sm" id="cp-gps-btn" title="Detect nearest area">GPS</button>
          </div>
        </div>
        <div class="form-group">
          <label class="form-label">Post Language</label>
          <select class="select" name="language" id="cp-lang">
            <option value="en" ${(state.language || "en") === "en" ? "selected" : ""}>English</option>
            <option value="hi" ${state.language === "hi" ? "selected" : ""}>Hindi (हिन्दी)</option>
            <option value="mr" ${state.language === "mr" ? "selected" : ""}>Marathi (मराठी)</option>
          </select>
        </div>
      </div>

      <div class="grid-2">
        <div class="form-group">
          <label class="form-label">Specific Landmark / Area Note</label>
          <input class="input" name="location_label" id="cp-loc-label" placeholder="e.g., Near Vasai Station West" />
        </div>
        <div class="form-group">
          <label class="form-label">Visibility</label>
          <select class="select" name="visibility" id="cp-visibility">
            <option value="public">Public (Everyone)</option>
            <option value="followers">Followers Only</option>
          </select>
        </div>
      </div>

      <div class="card mb-3" style="background:var(--bg-elevated);padding:0.85rem;">
        <label class="flex-center text-sm" style="cursor:pointer;">
          <input type="checkbox" name="is_approximate_location" id="cp-approx" />
          <span>Use approximate location only (recommended for privacy)</span>
        </label>
        <label class="flex-center text-sm mt-2" style="cursor:pointer;">
          <input type="checkbox" name="is_sensitive" id="cp-sensitive" />
          <span>Mark media as sensitive (blur until clicked)</span>
        </label>
        <div id="cp-anon-wrap" class="mt-2">
          <label class="flex-center text-sm" style="cursor:pointer;">
            <input type="checkbox" name="is_anonymous" id="cp-anon" />
            <span><strong>Publish Anonymously</strong> (available only for Public Issues, Public Safety, Traffic &amp; Transport)</span>
          </label>
          <div class="text-xs text-muted mt-1" id="cp-anon-note">
            Your public username will be hidden, while authorized moderators retain audit access strictly to prevent harassment or false accusations.
          </div>
        </div>
      </div>

      <div id="cp-preview-box" class="card mb-3 hidden"></div>

      <div id="cp-progress-wrap" class="hidden mb-3">
        <div class="flex-between text-xs mb-1"><span>Uploading media...</span><span id="cp-progress-pct">0%</span></div>
        <div class="progress-bar"><div class="progress-fill" id="cp-progress-fill"></div></div>
      </div>

      <div class="flex-between">
        <button type="button" class="btn btn-outline" id="cp-preview-btn">Preview Post</button>
        <button type="submit" class="btn btn-primary" id="cp-submit-btn">Publish Report</button>
      </div>
    </form>
  `, true);

  modal.querySelector("#cp-close").onclick = closeModal;

  const pillarSel = modal.querySelector("#cp-pillar");
  const catSel = modal.querySelector("#cp-category");
  const subSel = modal.querySelector("#cp-subcategory");
  const subCustom = modal.querySelector("#cp-subcategory-custom");
  const anonChk = modal.querySelector("#cp-anon");
  const anonWrap = modal.querySelector("#cp-anon-wrap");
  const updateAnonEligibility = () => {
    const opt = catSel.options[catSel.selectedIndex];
    const allowed = opt && opt.dataset.anon === "1";
    anonChk.disabled = !allowed;
    if (!allowed) anonChk.checked = false;
    anonWrap.style.opacity = allowed ? "1" : "0.55";
  };
  const catPicker = _bindHierarchicalCategoryPicker({
    categories: state.categories || [],
    pillarSel,
    catSel,
    subSel,
    subCustomInput: subCustom,
    onCategoryChange: updateAnonEligibility,
  });

  const checkDupeAndSuggest = async () => {
    const cap = modal.querySelector("#cp-caption").value.trim();
    const desc = modal.querySelector("#cp-description").value.trim();
    if (cap.length < 8) return;
    try {
      const dupe = await apiFetch("/api/ai/check-duplicate", {
        method: "POST",
        body: { caption: cap, description: desc, location_id: modal.querySelector("#cp-location").value, category_id: catSel.value },
      });
      const dBox = modal.querySelector("#cp-duplicate-box");
      if (dupe.potential_duplicates.length || dupe.matching_stories.length) {
        dBox.classList.remove("hidden");
        dBox.innerHTML = `
          <strong class="text-xs">Possible Related / Duplicate Reports Detected:</strong>
          <ul style="margin:0.35rem 0 0 1.1rem;padding:0;font-size:0.78rem;">
            ${dupe.matching_stories.map((s) => `<li>Live Story: <strong>${esc(s.title)}</strong> (${s.updates_count} updates)</li>`).join("")}
            ${dupe.potential_duplicates.map((p) => `<li>${esc(p.caption)} (${esc(p.location_name)})</li>`).join("")}
          </ul>
        `;
      } else {
        dBox.classList.add("hidden");
      }
    } catch {}
  };
  modal.querySelector("#cp-caption").addEventListener("blur", checkDupeAndSuggest);
  modal.querySelector("#cp-ai-suggest-btn").onclick = async () => {
    const cap = modal.querySelector("#cp-caption").value.trim();
    const desc = modal.querySelector("#cp-description").value.trim();
    if (!cap) return showToast("Enter a headline first so AI can suggest a category.", "error");
    try {
      const res = await apiFetch("/api/ai/suggest-category", { method: "POST", body: { caption: cap, description: desc } });
      catPicker.selectCategory(res.suggested_category_id);
      showToast(`Suggested category: ${res.suggested_category_name} (${res.confidence} confidence)`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  };

  let detectedLat = "";
  let detectedLng = "";
  modal.querySelector("#cp-gps-btn").onclick = () => {
    if (!navigator.geolocation) {
      showToast("Geolocation is not supported in your browser.", "error");
      return;
    }
    navigator.geolocation.getCurrentPosition(
      async (pos) => {
        try {
          detectedLat = String(pos.coords.latitude);
          detectedLng = String(pos.coords.longitude);
          const data = await apiFetch(`/api/locations/nearest?lat=${detectedLat}&lng=${detectedLng}`);
          if (data.nearest) {
            modal.querySelector("#cp-location").value = data.nearest.id;
            showToast(`Detected area: ${data.nearest.name} (~${data.nearest.distance_km} km)`, "success");
          }
        } catch (err) {
          showToast(err.message, "error");
        }
      },
      () => showToast("Location permission declined. Select location manually.", "error")
    );
  };

  modal.querySelector("#cp-media").onchange = (ev) => {
    const box = modal.querySelector("#cp-media-preview");
    box.innerHTML = "";
    [...ev.target.files].slice(0, 6).forEach((f) => {
      const chip = document.createElement("span");
      chip.className = "chip";
      chip.textContent = `${f.name} (${(f.size / 1024 / 1024).toFixed(2)} MB)`;
      box.appendChild(chip);
    });
  };

  modal.querySelector("#cp-preview-btn").onclick = () => {
    const box = modal.querySelector("#cp-preview-box");
    const cap = modal.querySelector("#cp-caption").value.trim();
    const desc = modal.querySelector("#cp-description").value.trim();
    const catText = catSel.options[catSel.selectedIndex]?.text || "";
    const locSel = modal.querySelector("#cp-location");
    const locText = modal.querySelector("#cp-loc-label").value.trim() || locSel.options[locSel.selectedIndex]?.text || "";
    box.classList.remove("hidden");
    box.innerHTML = `
      <div class="text-xs text-muted mb-1">POST PREVIEW &middot; ${anonChk.checked ? "Anonymous Citizen Reporter" : `@${esc(state.user.username)}`}</div>
      <div class="flex gap-2 mb-2"><span class="badge badge-community_submitted">Pending Verification</span><span class="badge badge-loc">${esc(locText)}</span><span class="badge">${esc(catText)}</span></div>
      <strong>${esc(cap || "(No headline yet)")}</strong>
      <p class="text-sm text-secondary mt-1">${esc(desc)}</p>
    `;
  };

  modal.querySelector("#create-post-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const submitBtn = modal.querySelector("#cp-submit-btn");
    const progWrap = modal.querySelector("#cp-progress-wrap");
    const progFill = modal.querySelector("#cp-progress-fill");
    const progPct = modal.querySelector("#cp-progress-pct");

    const fd = new FormData();
    fd.append("caption", modal.querySelector("#cp-caption").value);
    fd.append("description", modal.querySelector("#cp-description").value);
    fd.append("category_id", catSel.value);
    const chosenSubcat = catPicker.readSubcategory();
    if (chosenSubcat) fd.append("subcategory", chosenSubcat);
    fd.append("location_id", modal.querySelector("#cp-location").value);
    fd.append("location_label", modal.querySelector("#cp-loc-label").value);
    fd.append("visibility", modal.querySelector("#cp-visibility").value);
    fd.append("is_approximate_location", modal.querySelector("#cp-approx").checked ? "1" : "0");
    fd.append("is_sensitive", modal.querySelector("#cp-sensitive").checked ? "1" : "0");
    fd.append("is_anonymous", anonChk.checked ? "1" : "0");
    fd.append("language", modal.querySelector("#cp-lang").value);
    if (detectedLat && detectedLng && !modal.querySelector("#cp-approx").checked) {
      fd.append("latitude", detectedLat);
      fd.append("longitude", detectedLng);
    }
    const files = modal.querySelector("#cp-media").files;
    for (let i = 0; i < Math.min(files.length, 6); i++) {
      fd.append("media", files[i]);
    }

    submitBtn.disabled = true;
    progWrap.classList.remove("hidden");
    try {
      await uploadWithProgress("/api/posts", fd, (pct) => {
        progFill.style.width = `${pct}%`;
        progPct.textContent = `${pct}%`;
      });
      closeModal();
      showToast("Your report is live on Prism Post!", "success");
      await onCreated();
    } catch (err) {
      showToast(err.message, "error");
      submitBtn.disabled = false;
      progWrap.classList.add("hidden");
    }
  };
}

export async function openCommentsModal(postId, state, onChanged) {
  const modal = openModal(`<div class="text-sm text-muted">Loading comments...</div>`, true);
  async function load() {
    const [postRes, cmtRes] = await Promise.all([
      apiFetch(`/api/posts/${postId}`),
      apiFetch(`/api/posts/${postId}/comments`),
    ]);
    const post = postRes.post;
    const renderComment = (c, isReply = false) => `
      <div class="comment-item">
        <div class="flex-between">
          <div class="flex-center">
            ${avatarHtml({ username: c.author_username, display_name: c.author_display_name, avatar_url: c.author_avatar_url }, "avatar-sm")}
            <strong class="text-sm">${esc(c.author_display_name)}</strong>
            <span class="text-xs text-muted">@${esc(c.author_username)} &middot; ${timeAgo(c.created_at)}</span>
          </div>
          <div class="flex-center">
            ${!isReply && state.user ? `<button class="btn btn-ghost btn-xs" data-reply-to="${esc(c.id)}" data-reply-name="${esc(c.author_username)}">Reply</button>` : ""}
            ${state.user && (state.user.id === c.author_id || ["moderator", "admin"].includes(state.user.role))
              ? `<button class="btn btn-ghost btn-xs text-danger" data-del-cmt="${esc(c.id)}">Delete</button>` : ""}
          </div>
        </div>
        <div class="text-sm mt-1">${esc(c.body)}</div>
        ${(c.replies || []).length ? `<div class="comment-replies">${c.replies.map((r) => renderComment(r, true)).join("")}</div>` : ""}
      </div>
    `;

    modal.innerHTML = `
      <div class="flex-between mb-3">
        <div>
          <strong style="font-size:1.02rem;">Discussion</strong>
          <div class="text-xs text-muted">${esc(post.caption)}</div>
        </div>
        <button class="btn btn-ghost btn-sm" id="cmt-close">Close</button>
      </div>
      <div id="cmt-list" style="max-height:340px;overflow-y:auto;margin-bottom:1rem;">
        ${cmtRes.comments.length ? cmtRes.comments.map((c) => renderComment(c)).join("") : `<p class="text-sm text-muted">No comments yet. Start the discussion!</p>`}
      </div>
      ${state.user ? `
        <form id="cmt-form">
          <div id="reply-indicator" class="text-xs text-muted mb-1 hidden"></div>
          <input type="hidden" name="parent_comment_id" id="cmt-parent-id" />
          <div class="flex gap-2">
            <input class="input" name="body" id="cmt-body" required maxlength="1000" placeholder="Add a constructive comment..." />
            <button class="btn btn-primary" type="submit">Post</button>
          </div>
        </form>
      ` : `<p class="text-sm text-muted">Sign in to comment or reply.</p>`}
    `;

    modal.querySelector("#cmt-close").onclick = closeModal;
    modal.querySelectorAll("[data-reply-to]").forEach((btn) => {
      btn.onclick = () => {
        modal.querySelector("#cmt-parent-id").value = btn.dataset.replyTo;
        const ind = modal.querySelector("#reply-indicator");
        ind.classList.remove("hidden");
        ind.innerHTML = `Replying to @${esc(btn.dataset.replyName)} <a href="#" id="cancel-reply" style="color:var(--brand-blue)">(Cancel)</a>`;
        ind.querySelector("#cancel-reply").onclick = (e) => {
          e.preventDefault();
          modal.querySelector("#cmt-parent-id").value = "";
          ind.classList.add("hidden");
        };
        modal.querySelector("#cmt-body").focus();
      };
    });
    modal.querySelectorAll("[data-del-cmt]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiFetch(`/api/comments/${btn.dataset.delCmt}`, { method: "DELETE" });
          await load();
          if (onChanged) onChanged();
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    });
    const form = modal.querySelector("#cmt-form");
    if (form) {
      form.onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          await apiFetch(`/api/posts/${postId}/comments`, {
            method: "POST",
            body: {
              body: modal.querySelector("#cmt-body").value,
              parent_comment_id: modal.querySelector("#cmt-parent-id").value || null,
            },
          });
          await load();
          if (onChanged) onChanged();
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }
  }
  try {
    await load();
    return true;
  } catch (err) {
    closeModal();
    showToast((err && err.message) || "Post not found or unavailable.", "error");
    return false;
  }
}

export async function openEvidenceModal(postId, state) {
  const modal = openModal(`<div class="text-sm text-muted">Loading verification evidence...</div>`);
  async function load() {
    const res = await apiFetch(`/api/posts/${postId}/evidence`);
    modal.innerHTML = `
      <div class="flex-between mb-3">
        <div>
          <strong>Verification &amp; Supporting Evidence</strong>
          <div class="text-xs text-muted">Help moderators verify this community report.</div>
        </div>
        <button class="btn btn-ghost btn-sm" id="ev-close">Close</button>
      </div>
      <div class="mb-3" style="max-height:240px;overflow-y:auto;">
        ${res.evidence.length ? res.evidence.map((e) => `
          <div class="card mb-2" style="padding:0.75rem;">
            <div class="flex-between text-xs text-muted">
              <span><strong>${esc((e.record_type || "evidence").toUpperCase())}</strong> by @${esc(e.submitter_username)}</span>
              <span class="badge">${esc(e.status)}</span>
            </div>
            <p class="text-sm mt-1 mb-1">${esc(e.evidence_text)}</p>
            ${e.media_url ? (e.media_type === "video"
              ? `<video src="${esc(e.media_url)}" controls style="max-height:160px;border-radius:8px;margin:4px 0;"></video>`
              : `<img src="${esc(e.media_url)}" alt="Supporting evidence" style="max-height:160px;border-radius:8px;margin:4px 0;" />`) : ""}
            ${e.evidence_url ? `<a href="${esc(e.evidence_url)}" target="_blank" rel="noopener" class="text-xs" style="color:var(--brand-blue)">Reference link</a>` : ""}
            ${e.reviewer_notes ? `<div class="text-xs text-muted mt-1">Reviewer note: ${esc(e.reviewer_notes)}</div>` : ""}
          </div>
        `).join("") : `<p class="text-sm text-muted">No supporting evidence or corrections submitted yet.</p>`}
      </div>
      ${state.user ? `
        <form id="ev-form">
          <div class="form-group">
            <label class="form-label">Submission Type</label>
            <select class="select" name="record_type">
              <option value="evidence">Supporting Evidence</option>
              <option value="correction">Submit Factual Correction</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">Context / Witness Details / Correction</label>
            <textarea class="textarea" name="evidence_text" required placeholder="Describe corroborating details, official notices, or factual corrections..."></textarea>
          </div>
          <div class="grid-2">
            <div class="form-group">
              <label class="form-label">Supporting Photo or Video (Optional)</label>
              <input class="input" type="file" name="media" accept="image/*,video/*" />
            </div>
            <div class="form-group">
              <label class="form-label">Source URL (Optional)</label>
              <input class="input" name="evidence_url" type="url" placeholder="https://..." />
            </div>
          </div>
          <button class="btn btn-primary" type="submit">Submit for Moderator Review</button>
        </form>
      ` : `<p class="text-sm text-muted">Sign in to submit supporting evidence or corrections.</p>`}
    `;
    modal.querySelector("#ev-close").onclick = closeModal;
    const form = modal.querySelector("#ev-form");
    if (form) {
      form.onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(form);
        try {
          await uploadWithProgress(`/api/posts/${postId}/evidence`, fd);
          showToast("Submitted for moderator review!", "success");
          await load();
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }
  }
  try {
    await load();
    return true;
  } catch (err) {
    closeModal();
    showToast((err && err.message) || "Post not found or unavailable.", "error");
    return false;
  }
}

export function openReportModal(targetType, targetId, state, onReported) {
  if (!state.user) {
    openAuthModal(state, () => {});
    return;
  }
  const modal = openModal(`
    <div class="flex-between mb-3">
      <strong>Report ${esc(targetType)}</strong>
      <button class="btn btn-ghost btn-sm" id="rep-close">Close</button>
    </div>
    <form id="rep-form">
      <div class="form-group">
        <label class="form-label">Reason</label>
        <select class="select" name="reason" required>
          <option value="misleading">Fake or Misleading Information</option>
          <option value="dangerous_misinfo">Dangerous Misinformation</option>
          <option value="harassment">Harassment</option>
          <option value="hate_speech">Hate Speech</option>
          <option value="privacy_violation">Privacy Violation (Private Info)</option>
          <option value="spam">Spam</option>
          <option value="inappropriate">Inappropriate Content</option>
          <option value="other">Other</option>
        </select>
      </div>
      <div class="form-group">
        <label class="form-label">Additional Details</label>
        <textarea class="textarea" name="details" placeholder="Explain why this violates community safety or accuracy standards..."></textarea>
      </div>
      <button class="btn btn-danger" type="submit">Submit Report</button>
    </form>
  `);
  modal.querySelector("#rep-close").onclick = closeModal;
  modal.querySelector("#rep-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      await apiFetch("/api/reports", {
        method: "POST",
        body: { target_type: targetType, target_id: targetId, reason: fd.get("reason"), details: fd.get("details") },
      });
      closeModal();
      showToast("Report submitted to Prism Post moderators.", "success");
      if (onReported) onReported();
    } catch (err) {
      showToast(err.message, "error");
    }
  };
}

export function openAppealModal(targetType, targetId, targetLabel, state, onSubmitted) {
  if (!state.user) {
    openAuthModal(state, () => {});
    return null;
  }
  const modal = openModal(`
    <div class="flex-between mb-3">
      <strong>Submit Moderation Appeal</strong>
      <button type="button" class="btn btn-ghost btn-sm" id="app-close">Close</button>
    </div>
    <p class="text-xs text-muted mb-2">
      Request a moderator review for <strong>${esc(targetType.replace("_", " "))}</strong>: ${esc(targetLabel || targetId)}
    </p>
    <form id="app-modal-form">
      <div class="form-group">
        <label class="form-label" for="app-reason-input">Appeal Explanation (5–1500 chars)</label>
        <textarea class="textarea" id="app-reason-input" name="reason" required minlength="5" maxlength="1500" placeholder="Explain what context or correction supports restoring or re-verifying this submission..."></textarea>
      </div>
      <div class="flex gap-2">
        <button class="btn btn-primary" type="submit">Submit Appeal</button>
        <button class="btn btn-outline" type="button" id="app-cancel">Cancel</button>
      </div>
    </form>
  `);
  if (!modal) return null;
  modal.querySelector("#app-close").onclick = closeModal;
  modal.querySelector("#app-cancel").onclick = closeModal;
  modal.querySelector("#app-modal-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const reason = modal.querySelector("#app-reason-input").value.trim();
    try {
      await apiFetch("/api/appeals", {
        method: "POST",
        body: { target_type: targetType, target_id: targetId, reason },
      });
      closeModal();
      showToast("Moderation appeal submitted for review.", "success");
      if (onSubmitted) await onSubmitted();
    } catch (err) {
      showToast(err.message, "error");
    }
  };
  return modal;
}

export function openEditPostModal(post, state, onSaved) {
  const locOptions = (state.locations || [])
    .map((l) => `<option value="${esc(l.id)}" ${l.id === post.location.id ? "selected" : ""}>${esc(l.name)}</option>`)
    .join("");

  const modal = openModal(`
    <div class="flex-between mb-3">
      <strong>Edit Post</strong>
      <button class="btn btn-ghost btn-sm" id="ep-close">Close</button>
    </div>
    <form id="ep-form">
      <div class="form-group">
        <label class="form-label">Headline / Caption</label>
        <input class="input" name="caption" required maxlength="280" value="${esc(post.caption)}" />
      </div>
      <div class="form-group">
        <label class="form-label">Description</label>
        <textarea class="textarea" name="description" maxlength="4000">${esc(post.description || "")}</textarea>
      </div>
      <div class="grid-3">
        <div class="form-group">
          <label class="form-label" for="ep-pillar">Pillar (Top Group)</label>
          <select class="select" id="ep-pillar"></select>
        </div>
        <div class="form-group">
          <label class="form-label" for="ep-category">Category</label>
          <select class="select" name="category_id" id="ep-category"></select>
        </div>
        <div class="form-group">
          <label class="form-label" for="ep-subcategory">Subcategory</label>
          <select class="select" id="ep-subcategory"></select>
          <input class="input mt-1 hidden" id="ep-subcategory-custom" maxlength="80" placeholder="Custom subcategory" />
        </div>
      </div>
      <div class="grid-2">
        <div class="form-group">
          <label class="form-label">Event Location</label>
          <select class="select" name="location_id">${locOptions}</select>
        </div>
        <div class="form-group">
          <label class="form-label">Location Label</label>
          <input class="input" name="location_label" value="${esc(post.location.label || "")}" />
        </div>
      </div>
      <button class="btn btn-primary" type="submit">Save Changes</button>
    </form>
  `);
  const catPicker = _bindHierarchicalCategoryPicker({
    categories: state.categories || [],
    pillarSel: modal.querySelector("#ep-pillar"),
    catSel: modal.querySelector("#ep-category"),
    subSel: modal.querySelector("#ep-subcategory"),
    subCustomInput: modal.querySelector("#ep-subcategory-custom"),
    initialCategoryId: post.category?.id || "",
    initialSubcategory: post.subcategory || post.category?.subcategory || "",
  });
  modal.querySelector("#ep-close").onclick = closeModal;
  modal.querySelector("#ep-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      await apiFetch(`/api/posts/${post.id}`, {
        method: "PUT",
        body: {
          caption: fd.get("caption"),
          description: fd.get("description"),
          category_id: fd.get("category_id"),
          subcategory: catPicker.readSubcategory(),
          location_id: fd.get("location_id"),
          location_label: fd.get("location_label"),
        },
      });
      closeModal();
      showToast("Post updated.", "success");
      onSaved();
    } catch (err) {
      showToast(err.message, "error");
    }
  };
}

export async function openShareCardModal(post) {
  const modal = openModal(`
    <div class="flex-between mb-3">
      <div>
        <strong>Shareable Prism Post News Card</strong>
        <div class="text-xs text-muted">No private author data is included on exported cards.</div>
      </div>
      <button class="btn btn-ghost btn-sm" id="sc-close">Close</button>
    </div>
    <canvas id="share-card-canvas" width="900" height="540" style="width:100%;border-radius:12px;border:1px solid var(--border-color);"></canvas>
    <div class="flex-between mt-3">
      <button class="btn btn-outline btn-sm" id="sc-copy-link">Copy Post Link</button>
      <button class="btn btn-primary" id="sc-download">Download News Card (PNG)</button>
    </div>
  `, true);
  modal.querySelector("#sc-close").onclick = closeModal;

  const canvas = modal.querySelector("#share-card-canvas");
  const ctx = canvas.getContext("2d");

  // Background gradient
  const grad = ctx.createLinearGradient(0, 0, 900, 540);
  grad.addColorStop(0, "#0f172a");
  grad.addColorStop(0.55, "#1e1b4b");
  grad.addColorStop(1, "#134e4a");
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, 900, 540);

  // Draw optional first image on right side
  const firstImg = (post.media || []).find((m) => m.media_type === "image");
  const drawRest = () => {
    // Top branding pill
    ctx.fillStyle = "#2563eb";
    ctx.fillRect(42, 38, 12, 42);
    ctx.fillStyle = "#ffffff";
    ctx.font = "800 24px Inter, sans-serif";
    ctx.fillText("PRISM POST", 66, 62);
    ctx.fillStyle = "#2dd4bf";
    ctx.font = "600 13px Inter, sans-serif";
    ctx.fillText("THE WORLD THROUGH YOUR LENS", 66, 80);

    // Verification & category pills
    const rawStatus = post.verification_status || "community_submitted";
    const statusText = verificationLabelText(rawStatus).toUpperCase();
    ctx.fillStyle = rawStatus === "verified" ? "#16a34a" : (rawStatus === "false_misleading" || rawStatus === "disputed") ? "#dc2626" : "#4f46e5";
    ctx.fillRect(42, 112, 210, 28);
    ctx.fillStyle = "#ffffff";
    ctx.font = "700 13px Inter, sans-serif";
    ctx.fillText(statusText, 54, 131);

    ctx.fillStyle = "#0d9488";
    ctx.fillText((post.category?.name || "").toUpperCase(), 268, 131);

    // Headline wrapped
    const maxW = firstImg ? 470 : 810;
    ctx.fillStyle = "#f8fafc";
    ctx.font = "800 30px Inter, sans-serif";
    const words = (post.caption || "").split(" ");
    let line = "";
    let y = 195;
    for (const w of words) {
      const test = line ? `${line} ${w}` : w;
      if (ctx.measureText(test).width > maxW) {
        ctx.fillText(line, 42, y);
        line = w;
        y += 38;
        if (y > 395) break;
      } else {
        line = test;
      }
    }
    if (line && y <= 405) ctx.fillText(line, 42, y);

    // Footer metadata
    ctx.fillStyle = "#cbd5e1";
    ctx.font = "600 16px Inter, sans-serif";
    const pubDate = new Date(post.created_at).toLocaleDateString();
    ctx.fillText(`Location: ${post.location?.label || post.location?.name || ""}`, 42, 455);
    ctx.fillText(`Published: ${pubDate}`, 42, 482);
    ctx.fillStyle = "#94a3b8";
    ctx.font = "500 13px Inter, sans-serif";
    ctx.fillText(`${window.location.origin}/#post/${post.id}`, 42, 510);
  };

  if (firstImg) {
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      ctx.save();
      ctx.beginPath();
      ctx.roundRect(540, 105, 320, 320, 18);
      ctx.clip();
      ctx.drawImage(img, 540, 105, 320, 320);
      ctx.restore();
      drawRest();
    };
    img.onerror = drawRest;
    img.src = firstImg.url;
  } else {
    drawRest();
  }

  modal.querySelector("#sc-download").onclick = () => {
    const link = document.createElement("a");
    link.download = `prism-post-${post.id.slice(0, 8)}.png`;
    link.href = canvas.toDataURL("image/png");
    link.click();
  };
  modal.querySelector("#sc-copy-link").onclick = async () => {
    const url = `${window.location.origin}/#post/${post.id}`;
    if (navigator.clipboard) await navigator.clipboard.writeText(url);
    showToast("Post link copied!", "success");
  };
}

export function openCreateStoryFromPostModal(post, onCreated) {
  const modal = openModal(`
    <div class="flex-between mb-3">
      <strong>Start Developing Live Story</strong>
      <button class="btn btn-ghost btn-sm" id="cs-close">Close</button>
    </div>
    <p class="text-xs text-muted">Group ongoing community updates, photos, videos, and official notices into one chronological story.</p>
    <form id="cs-form">
      <div class="form-group">
        <label class="form-label">Story Title</label>
        <input class="input" name="title" required maxlength="200" value="${esc(post.caption)}" />
      </div>
      <div class="form-group">
        <label class="form-label">Story Overview</label>
        <textarea class="textarea" name="summary">${esc(post.description || "")}</textarea>
      </div>
      <button class="btn btn-primary" type="submit">Launch Live Story</button>
    </form>
  `);
  modal.querySelector("#cs-close").onclick = closeModal;
  modal.querySelector("#cs-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      const res = await apiFetch("/api/stories", {
        method: "POST",
        body: { title: fd.get("title"), summary: fd.get("summary"), post_id: post.id, force_create: false },
      });
      closeModal();
      showToast("Live Story created!", "success");
      if (onCreated) onCreated(res.story_id);
    } catch (err) {
      if (err.status === 409 && err.data?.matching_stories?.length) {
        const existingId = err.data.matching_stories[0].id;
        if (confirm(`${err.data.message}\n\nOpen existing story instead?`)) {
          closeModal();
          window.location.hash = `#stories/${existingId}`;
        }
      } else {
        showToast(err.message, "error");
      }
    }
  };
}
