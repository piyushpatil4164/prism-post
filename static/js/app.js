import { apiFetch, esc } from "./api.js?v=stage2.1.1";
import {
  avatarHtml,
  closeLightbox,
  closeModal,
  ICONS,
  openAuthModal,
  openCommentsModal,
  openCreatePostModal,
  showToast,
} from "./components.js?v=stage2.1.1";
import {
  renderAdminPage,
  renderCategoriesPage,
  renderExplorePage,
  renderHomePage,
  renderMessagesPage,
  renderNearbyPage,
  renderNotificationsPage,
  renderProfilePage,
  renderSearchPage,
} from "./pages.js?v=stage2.1.1";
import {
  renderCommunitiesPage,
  renderLiveStoriesPage,
  renderMyLocationsPage,
  renderPrismMapPage,
} from "./pages_ecosystem.js?v=stage2.1.1";

const state = {
  user: null,
  preferences: {},
  googleOAuthEnabled: false,
  locations: [],
  categories: [],
  selectedLocationId: localStorage.getItem("prism_location_id") || "loc-mumbai",
  language: localStorage.getItem("prism_lang") || "en",
  homeFeed: "for_you",
  homeCategoryId: "",
  searchFilters: {
    q: "",
    hashtag: "",
    contributor: "",
    feed: "latest",
    post_type: "",
    country: "",
    state: "",
    city: "",
    location_id: "",
    category_id: "",
    subcategory: "",
    verification_status: "",
    date_from: "",
    date_to: "",
  },
  activeConversationId: null,
  profileTab: "posts",
  adminTab: "posts",
  pendingDevVerifyToken: null,
  unreadNotifications: 0,
  unreadMessages: 0,
};

function applyTheme(theme) {
  let effective = theme;
  if (!effective || effective === "system") {
    effective = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  document.documentElement.setAttribute("data-theme", effective);
  localStorage.setItem("prism_theme", effective);
  const icon = effective === "dark" ? ICONS.sun : ICONS.moon;
  const label = effective === "dark" ? "Light" : "Dark";
  const dBtn = document.getElementById("desktop-theme-btn");
  const mBtn = document.getElementById("mobile-theme-btn");
  if (dBtn) dBtn.innerHTML = `${icon}<span>${label}</span>`;
  if (mBtn) mBtn.innerHTML = icon;
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme") || "light";
  const next = current === "dark" ? "light" : "dark";
  applyTheme(next);
  if (state.user) {
    apiFetch("/api/preferences", { method: "PUT", body: { theme: next } }).catch(() => {});
  }
}

function injectStaticIcons() {
  document.querySelectorAll("[data-icon]").forEach((el) => {
    const k = el.dataset.icon;
    if (ICONS[k]) el.innerHTML = ICONS[k];
  });
}

async function refreshSessionAndMeta() {
  const [meRes, locsRes, catsRes] = await Promise.all([
    apiFetch("/api/auth/me"),
    apiFetch("/api/locations"),
    apiFetch("/api/categories"),
  ]);
  state.user = meRes.user;
  state.preferences = meRes.preferences || {};
  state.googleOAuthEnabled = Boolean(meRes.google_oauth_enabled);
  state.unreadNotifications = meRes.unread_notifications || 0;
  state.unreadMessages = meRes.unread_messages || 0;
  state.locations = locsRes.locations || [];
  state.categories = catsRes.categories || [];

  if (state.preferences.selected_location_id && !localStorage.getItem("prism_location_id")) {
    state.selectedLocationId = state.preferences.selected_location_id;
  }
  if (state.preferences.theme && state.preferences.theme !== "system") {
    applyTheme(state.preferences.theme);
  }
  if (state.preferences.preferred_language) {
    state.language = state.preferences.preferred_language;
  }
  updateShellUI();
}

function updateShellUI() {
  const activeLoc = state.locations.find((l) => l.id === state.selectedLocationId);
  const locName = activeLoc ? activeLoc.name : "Mumbai";
  const sideLocBtn = document.getElementById("sidebar-location-btn");
  const railLocEl = document.getElementById("rail-active-location");
  if (sideLocBtn) sideLocBtn.textContent = locName;
  if (railLocEl) railLocEl.textContent = locName;

  const dLang = document.getElementById("desktop-lang-select");
  const mLang = document.getElementById("mobile-lang-select");
  if (dLang) dLang.value = state.language || "en";
  if (mLang) mLang.value = state.language || "en";

  const isMod = state.user && ["moderator", "admin"].includes(state.user.role);
  const adminLink = document.getElementById("side-admin-link");
  const mAdminLink = document.getElementById("mobile-admin-link");
  if (adminLink) adminLink.classList.toggle("hidden", !isMod);
  if (mAdminLink) mAdminLink.classList.toggle("hidden", !isMod);

  const updateBadge = (id, count) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = String(count);
    el.classList.toggle("hidden", !count);
  };
  updateBadge("side-notif-badge", state.unreadNotifications);
  updateBadge("mobile-notif-badge", state.unreadNotifications);
  updateBadge("side-msg-badge", state.unreadMessages);
  updateBadge("mobile-msg-badge", state.unreadMessages);

  // Sidebar & Mobile Drawer auth box
  const authBox = document.getElementById("sidebar-auth-box");
  if (authBox) {
    if (state.user) {
      authBox.innerHTML = `
        <a href="#profile" class="flex-center" style="padding:0.25rem 0;">
          ${avatarHtml(state.user, "avatar-sm")}
          <div style="min-width:0;">
            <div class="fw-600 text-sm" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(state.user.display_name)}</div>
            <div class="text-xs text-muted">@${esc(state.user.username)}</div>
          </div>
        </a>
      `;
    } else {
      authBox.innerHTML = `<button class="btn btn-outline" style="width:100%;justify-content:center;" id="sidebar-signin-btn">Sign In / Join</button>`;
      authBox.querySelector("#sidebar-signin-btn").onclick = () => openAuthModal(state, async () => {
        await refreshSessionAndMeta();
        route();
      });
    }
  }

  const mAuthBox = document.getElementById("mobile-drawer-auth");
  if (mAuthBox) {
    if (state.user) {
      mAuthBox.innerHTML = `
        <a href="#profile" class="flex-between" style="gap:0.5rem;">
          <div class="flex-center" style="min-width:0;">
            ${avatarHtml(state.user, "avatar-sm")}
            <div style="min-width:0;">
              <div class="fw-600 text-sm" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(state.user.display_name)}</div>
              <div class="text-xs text-muted">@${esc(state.user.username)} &middot; Area: ${esc(locName)}</div>
            </div>
          </div>
          <span class="btn btn-outline btn-xs">Profile</span>
        </a>
      `;
    } else {
      mAuthBox.innerHTML = `
        <div class="flex-between gap-2">
          <span class="text-xs text-muted">Area: <strong>${esc(locName)}</strong></span>
          <button class="btn btn-primary btn-xs" id="mobile-drawer-signin-btn">Sign In / Join</button>
        </div>
      `;
      mAuthBox.querySelector("#mobile-drawer-signin-btn").onclick = () => {
        closeMobileDrawer();
        openAuthModal(state, async () => {
          await refreshSessionAndMeta();
          route();
        });
      };
    }
  }

  // Email verification banner
  const vBanner = document.getElementById("verification-banner");
  if (vBanner) {
    if (state.user && !state.user.email_verified) {
      vBanner.classList.remove("hidden");
      vBanner.innerHTML = `
        <div class="text-sm">
          <strong>Verify your email (${esc(state.user.email)})</strong> to strengthen your citizen reporter credibility.
        </div>
        <div class="flex gap-2">
          ${state.pendingDevVerifyToken ? `<button class="btn btn-teal btn-xs" id="quick-verify-btn">Verify Now</button>` : ""}
          <button class="btn btn-outline btn-xs" id="resend-verify-btn">Resend Link</button>
        </div>
      `;
      const qBtn = vBanner.querySelector("#quick-verify-btn");
      if (qBtn) {
        qBtn.onclick = async () => {
          await apiFetch("/api/auth/verify-email", { method: "POST", body: { token: state.pendingDevVerifyToken } });
          state.pendingDevVerifyToken = null;
          showToast("Email verified!", "success");
          await refreshSessionAndMeta();
        };
      }
      vBanner.querySelector("#resend-verify-btn").onclick = async () => {
        const res = await apiFetch("/api/auth/resend-verification", { method: "POST" });
        if (res.dev_verification_token) {
          state.pendingDevVerifyToken = res.dev_verification_token;
          updateShellUI();
        }
        showToast(res.message, "success");
      };
    } else {
      vBanner.classList.add("hidden");
      vBanner.innerHTML = "";
    }
  }

  // Right rail categories
  const railCats = document.getElementById("rail-categories-list");
  if (railCats) {
    railCats.innerHTML = state.categories
      .map((c) => `<span class="chip" data-rail-cat="${esc(c.id)}">${esc(c.name)}</span>`)
      .join("");
    railCats.querySelectorAll("[data-rail-cat]").forEach((el) => {
      el.onclick = () => {
        state.searchFilters.category_id = el.dataset.railCat;
        window.location.hash = "#search";
      };
    });
  }
}

async function refreshRightRailTrending() {
  const box = document.getElementById("rail-trending-list");
  if (!box) return;
  try {
    const res = await apiFetch(`/api/explore?location_id=${encodeURIComponent(state.selectedLocationId)}`);
    const items = (res.trending_posts || []).slice(0, 4);
    box.innerHTML = items.length
      ? items
          .map(
            (p) => `
          <div class="rail-trend-item" data-rail-post="${esc(p.id)}">
            <span class="text-xs fw-600" style="color:var(--brand-teal);">${esc(p.location.label)}</span>
            <strong class="text-sm">${esc(p.caption)}</strong>
            <span class="text-xs text-muted">${p.likes_count} likes &middot; ${p.comments_count} comments</span>
          </div>`
          )
          .join("")
      : `<span class="text-xs text-muted">No trending posts yet.</span>`;
    box.querySelectorAll("[data-rail-post]").forEach((el) => {
      el.onclick = () => openCommentsModal(el.dataset.railPost, state, route);
    });
  } catch {
    box.innerHTML = `<span class="text-xs text-muted">Trending unavailable.</span>`;
  }
}

function closeMobileDrawer() {
  const drawer = document.getElementById("mobile-shortcuts-drawer");
  const btn = document.getElementById("mobile-menu-btn");
  if (drawer) drawer.classList.add("hidden");
  if (btn) btn.setAttribute("aria-expanded", "false");
}

function toggleMobileDrawer() {
  const drawer = document.getElementById("mobile-shortcuts-drawer");
  const btn = document.getElementById("mobile-menu-btn");
  if (!drawer) return;
  const willOpen = drawer.classList.contains("hidden");
  drawer.classList.toggle("hidden", !willOpen);
  if (btn) btn.setAttribute("aria-expanded", willOpen ? "true" : "false");
}

function resolveNavKey(section) {
  if (section === "post") return "home";
  if (section === "pulse") return "explore";
  if (["groups", "civic", "events", "polls"].includes(section)) return "communities";
  return section;
}

async function route() {
  const rawHash = window.location.hash || "#home";
  const segments = rawHash.replace(/^#/, "").split("/").filter(Boolean);
  const activeKey = segments[0] || "home";
  const param = segments[1] || null;
  const subParam = segments[2] || null;
  const navKey = resolveNavKey(activeKey);

  closeLightbox();
  closeModal();
  closeMobileDrawer();

  if (state._leafletMap && activeKey !== "map") {
    try {
      state._leafletMap.remove();
    } catch {
      /* ignore cleanup errors */
    }
    state._leafletMap = null;
  }

  document.querySelectorAll("[data-nav]").forEach((el) => {
    const isActive = el.dataset.nav === navKey;
    el.classList.toggle("active", isActive);
    if (isActive) {
      el.setAttribute("aria-current", "page");
    } else {
      el.removeAttribute("aria-current");
    }
  });
  document.querySelectorAll("[data-shortcut='pulse']").forEach((el) => {
    el.classList.toggle("active", activeKey === "pulse");
  });

  const container = document.getElementById("page-container");
  if (activeKey === "home") {
    await renderHomePage(container, state, refreshAndRoute);
  } else if (activeKey === "pulse") {
    await renderExplorePage(container, state, { initialTab: "pulse" });
  } else if (activeKey === "explore") {
    await renderExplorePage(container, state, { initialTab: param === "pulse" ? "pulse" : "trending" });
  } else if (activeKey === "map") {
    await renderPrismMapPage(container, state);
  } else if (activeKey === "communities") {
    await renderCommunitiesPage(container, state, param, subParam);
  } else if (activeKey === "stories") {
    await renderLiveStoriesPage(container, state, param);
  } else if (activeKey === "locations") {
    await renderMyLocationsPage(container, state, refreshAndRoute);
  } else if (activeKey === "civic") {
    await renderCommunitiesPage(container, state, "civic", param);
  } else if (activeKey === "groups") {
    await renderCommunitiesPage(container, state, "groups", param);
  } else if (activeKey === "events") {
    await renderCommunitiesPage(container, state, "events", null);
  } else if (activeKey === "polls") {
    await renderCommunitiesPage(container, state, "polls", null);
  } else if (activeKey === "nearby") {
    await renderNearbyPage(container, state, updateShellUI);
  } else if (activeKey === "categories") {
    await renderCategoriesPage(container, state);
  } else if (activeKey === "search") {
    await renderSearchPage(container, state);
  } else if (activeKey === "notifications") {
    await renderNotificationsPage(container, state, refreshSessionAndMeta);
  } else if (activeKey === "messages") {
    await renderMessagesPage(container, state, refreshSessionAndMeta);
  } else if (activeKey === "profile") {
    await renderProfilePage(container, state, param, refreshAndRoute);
  } else if (activeKey === "admin") {
    await renderAdminPage(container, state);
  } else if (activeKey === "post" && param) {
    await renderHomePage(container, state, refreshAndRoute);
    const opened = await openCommentsModal(param, state, route);
    if (!opened && window.location.hash !== "#home") {
      window.history.replaceState({}, "", "#home");
    }
  } else {
    document.querySelectorAll("[data-nav='home']").forEach((el) => {
      el.classList.add("active");
      el.setAttribute("aria-current", "page");
    });
    await renderHomePage(container, state, refreshAndRoute);
  }
}

async function refreshAndRoute() {
  await refreshSessionAndMeta();
  await refreshRightRailTrending();
  await route();
}

async function handleQueryTokens() {
  const params = new URLSearchParams(window.location.search);
  const vTok = params.get("verify_token");
  const rTok = params.get("reset_token");
  const authErr = params.get("auth_error");
  if (authErr) {
    const msg = authErr === "google_cancelled" ? "Google sign-in was cancelled." : "Google sign-in could not be completed.";
    showToast(msg, "error");
    window.history.replaceState({}, "", "/");
  }
  if (vTok) {
    try {
      await apiFetch("/api/auth/verify-email", { method: "POST", body: { token: vTok } });
      showToast("Email verified successfully!", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
    window.history.replaceState({}, "", "/");
  }
  if (rTok) {
    openAuthModal(state, refreshAndRoute, "forgot");
    setTimeout(() => {
      const inp = document.querySelector('#reset-form input[name="token"]');
      if (inp) inp.value = rTok;
    }, 50);
    window.history.replaceState({}, "", "/");
  }
}

async function init() {
  injectStaticIcons();
  applyTheme(localStorage.getItem("prism_theme") || "system");

  document.getElementById("desktop-theme-btn").onclick = toggleTheme;
  document.getElementById("mobile-theme-btn").onclick = toggleTheme;
  document.getElementById("sidebar-create-btn").onclick = () => openCreatePostModal(state, refreshAndRoute);
  document.getElementById("mobile-create-btn").onclick = () => openCreatePostModal(state, refreshAndRoute);
  document.getElementById("sidebar-location-btn").onclick = () => (window.location.hash = "#nearby");
  document.getElementById("rail-change-loc-btn").onclick = () => (window.location.hash = "#nearby");
  document.getElementById("mobile-search-btn").onclick = () => (window.location.hash = "#search");
  document.getElementById("mobile-notif-btn").onclick = () => (window.location.hash = "#notifications");
  document.getElementById("mobile-msg-btn").onclick = () => (window.location.hash = "#messages");
  const mobileMenuBtn = document.getElementById("mobile-menu-btn");
  if (mobileMenuBtn) {
    mobileMenuBtn.onclick = (ev) => {
      ev.stopPropagation();
      toggleMobileDrawer();
    };
  }
  document.addEventListener("click", (ev) => {
    const drawer = document.getElementById("mobile-shortcuts-drawer");
    if (drawer && !drawer.classList.contains("hidden")) {
      if (!drawer.contains(ev.target) && !ev.target.closest("#mobile-menu-btn")) {
        closeMobileDrawer();
      }
    }
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeMobileDrawer();
  });

  const setLang = (lang) => {
    state.language = lang;
    localStorage.setItem("prism_lang", lang);
    updateShellUI();
    if (state.user) {
      apiFetch("/api/preferences", { method: "PUT", body: { preferred_language: lang } }).catch(() => {});
    }
    route();
  };
  document.getElementById("desktop-lang-select").onchange = (ev) => setLang(ev.target.value);
  document.getElementById("mobile-lang-select").onchange = (ev) => setLang(ev.target.value);

  const quickSearch = document.getElementById("quick-search-input");
  if (quickSearch) {
    quickSearch.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        state.searchFilters.q = quickSearch.value.trim();
        window.location.hash = "#search";
      }
    });
  }

  window.addEventListener("hashchange", route);
  document.addEventListener("click", (ev) => {
    const navEl = ev.target.closest("[data-hash-nav]");
    if (navEl) {
      window.location.hash = navEl.dataset.hashNav;
    }
  });

  await handleQueryTokens();
  await refreshSessionAndMeta();
  await refreshRightRailTrending();
  await route();
}

init();
