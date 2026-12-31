import { apiFetch, esc, timeAgo, uploadWithProgress } from "./api.js?v=stage2.1.1";
import {
  avatarHtml,
  closeModal,
  ICONS,
  openAuthModal,
  openCommentsModal,
  openCreatePostModal,
  openCreateStoryFromPostModal,
  openEditPostModal,
  openEvidenceModal,
  openLightbox,
  openModal,
  openAppealModal,
  openReportModal,
  openShareCardModal,
  renderGroupedCategoryOptions,
  renderPostCard,
  showToast,
  splitCategoryHierarchy,
  SUBCATEGORY_PRESETS,
  verificationBadgeHtml,
  verificationLabelText,
} from "./components.js?v=stage2.1.1";

export function bindPostInteractions(container, state, reloadFn) {
  container.querySelectorAll("[data-lightbox]").forEach((img) => {
    img.onclick = () => openLightbox(img.dataset.lightbox, img);
    img.onkeydown = (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        ev.stopPropagation();
        openLightbox(img.dataset.lightbox, img);
      }
    };
  });

  container.querySelectorAll("[data-reveal-sensitive]").forEach((btn) => {
    btn.onclick = () => {
      const gate = btn.closest("[data-sensitive-gate]");
      if (gate) gate.remove();
    };
  });

  container.querySelectorAll("[data-hashtag]").forEach((el) => {
    el.onclick = () => {
      state.searchFilters.hashtag = el.dataset.hashtag;
      window.location.hash = `#search`;
    };
  });

  container.querySelectorAll("[data-loc-filter]").forEach((el) => {
    el.onclick = () => {
      state.selectedLocationId = el.dataset.locFilter;
      window.location.hash = `#nearby`;
    };
  });

  container.querySelectorAll("[data-cat-filter]").forEach((el) => {
    el.onclick = () => {
      state.searchFilters.category_id = el.dataset.catFilter;
      window.location.hash = `#search`;
    };
  });

  container.querySelectorAll("[data-like-post]").forEach((btn) => {
    btn.onclick = async () => {
      if (!state.user) return openAuthModal(state, reloadFn);
      const pid = btn.dataset.likePost;
      const isLiked = btn.classList.contains("liked");
      try {
        const res = await apiFetch(`/api/posts/${pid}/like`, { method: isLiked ? "DELETE" : "POST" });
        btn.classList.toggle("liked", res.liked);
        btn.innerHTML = `<span>${res.liked ? "&#9829;" : "&#9825;"}</span><span>${res.likes_count}</span>`;
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-save-post]").forEach((btn) => {
    btn.onclick = async () => {
      if (!state.user) return openAuthModal(state, reloadFn);
      const pid = btn.dataset.savePost;
      const isSaved = btn.classList.contains("saved");
      try {
        const res = await apiFetch(`/api/posts/${pid}/save`, { method: isSaved ? "DELETE" : "POST" });
        btn.classList.toggle("saved", res.saved);
        btn.textContent = res.saved ? "Saved" : "Save";
        showToast(res.saved ? "Saved to your private bookmarks." : "Removed from saved posts.");
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-share-post]").forEach((btn) => {
    btn.onclick = async () => {
      const pid = btn.dataset.sharePost;
      try {
        const res = await apiFetch(`/api/posts/${pid}/share`, { method: "POST" });
        btn.innerHTML = `<span>&#8599;</span><span>Share (${res.shares_count})</span>`;
        if (navigator.share) {
          try {
            await navigator.share({ title: "Prism Post Report", url: res.share_url });
            return;
          } catch {}
        }
        if (navigator.clipboard) {
          await navigator.clipboard.writeText(res.share_url);
          showToast("Post link copied to clipboard!", "success");
        } else {
          showToast(`Share URL: ${res.share_url}`);
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-open-comments]").forEach((btn) => {
    btn.onclick = () => openCommentsModal(btn.dataset.openComments, state, reloadFn);
  });

  container.querySelectorAll("[data-evidence-post]").forEach((btn) => {
    btn.onclick = () => openEvidenceModal(btn.dataset.evidencePost, state);
  });

  container.querySelectorAll("[data-report-post]").forEach((btn) => {
    btn.onclick = () => openReportModal("post", btn.dataset.reportPost, state, reloadFn);
  });

  container.querySelectorAll("[data-follow-author]").forEach((btn) => {
    btn.onclick = async () => {
      if (!state.user) return openAuthModal(state, reloadFn);
      const uid = btn.dataset.followAuthor;
      const isFollowing = btn.textContent.trim() === "Following";
      try {
        await apiFetch(`/api/users/${uid}/follow`, { method: isFollowing ? "DELETE" : "POST" });
        reloadFn();
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-delete-post]").forEach((btn) => {
    btn.onclick = async () => {
      if (!confirm("Delete this post permanently?")) return;
      try {
        await apiFetch(`/api/posts/${btn.dataset.deletePost}`, { method: "DELETE" });
        showToast("Post deleted.", "success");
        reloadFn();
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-edit-post]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const res = await apiFetch(`/api/posts/${btn.dataset.editPost}`);
        openEditPostModal(res.post, state, reloadFn);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-translate-post]").forEach((btn) => {
    btn.onclick = async () => {
      const card = btn.closest(".post-card");
      const capEl = card.querySelector("[data-post-caption]");
      const descEl = card.querySelector("[data-post-desc]");
      if (btn.dataset.translated === "1") {
        capEl.textContent = btn.dataset.origCap;
        if (descEl) descEl.textContent = btn.dataset.origDesc;
        btn.dataset.translated = "0";
        btn.textContent = `Translate (${(state.language || "en").toUpperCase()})`;
        return;
      }
      const targetLang = state.language || "hi";
      try {
        const res = await apiFetch("/api/translate", {
          method: "POST",
          body: { source_type: "post", source_id: btn.dataset.translatePost, target_language: targetLang },
        });
        capEl.textContent = res.translated_title;
        if (descEl && res.translated_body) descEl.textContent = res.translated_body;
        btn.dataset.translated = "1";
        btn.textContent = "Show Original";
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-share-card]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const res = await apiFetch(`/api/posts/${btn.dataset.shareCard}`);
        openShareCardModal(res.post);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });

  container.querySelectorAll("[data-start-story]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        const res = await apiFetch(`/api/posts/${btn.dataset.startStory}`);
        openCreateStoryFromPostModal(res.post, (sid) => {
          window.location.hash = `#stories/${sid}`;
        });
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });
}

export async function renderHomePage(container, state, refreshShell) {
  const feeds = [
    { id: "for_you", label: "For You" },
    { id: "following", label: "Following" },
    { id: "my_locations", label: "My Locations" },
    { id: "nearby", label: "Nearby" },
    { id: "latest", label: "Latest" },
    { id: "trending", label: "Trending" },
  ];
  const activeFeed = state.homeFeed || "for_you";
  const topPillars = (state.categories || []).filter((c) => !c.parent_id);

  container.innerHTML = `
    <div class="home-feed-header">
      <div class="home-feed-header-left">
        <h1 class="home-feed-title">Community Feed</h1>
        <label class="home-loc-switcher" title="Switch active coverage area">
          <span>Area:</span>
          <select id="home-location-select" class="home-loc-select" aria-label="Active coverage area">
            ${state.locations.map((l) => `<option value="${esc(l.id)}" ${l.id === state.selectedLocationId ? "selected" : ""}>${esc(l.name)}</option>`).join("")}
          </select>
        </label>
        <a href="#locations" class="text-xs" style="color:var(--brand-blue);font-weight:600;">My Areas</a>
      </div>
      <button class="btn btn-primary btn-sm" id="home-create-cta">+ Share an Update</button>
    </div>

    <div class="tab-bar" id="home-feed-tabs" style="margin-bottom:0.65rem;">
      ${feeds.map((f) => `<button class="tab-btn ${activeFeed === f.id ? "active" : ""}" data-feed="${f.id}">${f.label}</button>`).join("")}
    </div>

    <div class="chip-cloud home-topics-row mb-3">
      <span class="chip ${!state.homeCategoryId ? "active" : ""}" data-home-cat="">All Topics</span>
      ${topPillars.map((c) => `
        <span class="chip ${state.homeCategoryId === c.id ? "active" : ""}" data-home-cat="${esc(c.id)}">${esc(c.name)}</span>
      `).join("")}
    </div>

    <div id="home-feed-list"><div class="card text-sm text-muted">Loading community updates...</div></div>
    <div id="home-load-more" class="mt-3 text-center"></div>
  `;

  container.querySelector("#home-create-cta").onclick = () => openCreatePostModal(state, () => refreshShell());
  const homeLocSelect = container.querySelector("#home-location-select");
  if (homeLocSelect) {
    homeLocSelect.onchange = async (ev) => {
      state.selectedLocationId = ev.target.value;
      localStorage.setItem("prism_location_id", state.selectedLocationId);
      if (state.user) {
        apiFetch("/api/preferences", { method: "PUT", body: { selected_location_id: state.selectedLocationId } }).catch(() => {});
      }
      await refreshShell();
    };
  }
  container.querySelectorAll("[data-feed]").forEach((btn) => {
    btn.onclick = () => {
      state.homeFeed = btn.dataset.feed;
      renderHomePage(container, state, refreshShell);
    };
  });
  container.querySelectorAll("[data-home-cat]").forEach((chip) => {
    chip.onclick = () => {
      state.homeCategoryId = chip.dataset.homeCat;
      renderHomePage(container, state, refreshShell);
    };
  });

  let offset = 0;
  const listEl = container.querySelector("#home-feed-list");
  const moreEl = container.querySelector("#home-load-more");

  async function loadPage(append = false) {
    const params = new URLSearchParams({ feed: activeFeed, limit: "12", offset: String(offset) });
    if (activeFeed === "nearby") params.set("location_id", state.selectedLocationId);
    if (state.homeCategoryId) params.set("category_id", state.homeCategoryId);

    try {
      const data = await apiFetch(`/api/posts?${params.toString()}`);
      if (!append) listEl.innerHTML = "";
      if (!append && data.posts.length === 0) {
        listEl.innerHTML = `
          <div class="card text-center">
            <strong>No updates match this view yet.</strong>
            <p class="text-sm text-muted mt-1">Follow more reporters, locations, or publish the first report for this area.</p>
          </div>
        `;
      } else {
        listEl.insertAdjacentHTML("beforeend", data.posts.map((p) => renderPostCard(p, state)).join(""));
        bindPostInteractions(listEl, state, () => renderHomePage(container, state, refreshShell));
      }
      if (data.has_more) {
        moreEl.innerHTML = `<button class="btn btn-outline" id="load-more-btn">Load More Updates</button>`;
        moreEl.querySelector("#load-more-btn").onclick = () => {
          offset += 12;
          loadPage(true);
        };
      } else {
        moreEl.innerHTML = "";
      }
    } catch (err) {
      listEl.innerHTML = `<div class="card text-danger">${esc(err.message)}</div>`;
    }
  }
  await loadPage(false);
}

export async function renderExplorePage(container, state, options = {}) {
  container.innerHTML = `<div class="card text-sm text-muted">Loading Explore &amp; Live Pulse...</div>`;
  try {
    if (options.initialTab) {
      state.exploreTab = options.initialTab;
    }
    const activeMode = state.exploreTab || "trending";
    const locQuery = encodeURIComponent(state.selectedLocationId);
    const [exploreRes, pulseRes] = await Promise.allSettled([
      apiFetch(`/api/explore?location_id=${locQuery}`),
      apiFetch(`/api/pulse?location_id=${locQuery}`),
    ]);
    const data = exploreRes.status === "fulfilled" ? exploreRes.value : null;
    const pulse = pulseRes.status === "fulfilled" ? pulseRes.value : null;
    if (!data && !pulse) {
      throw exploreRes.reason || pulseRes.reason || new Error("Unable to load Explore.");
    }

    const spotlightSection = (title, posts) => `
      <div class="card mb-3">
        <h3 class="mt-0 mb-2" style="font-size:1rem;">${esc(title)}</h3>
        ${posts.length ? posts.map((p) => `
          <div class="rail-trend-item" data-open-post="${esc(p.id)}">
            <div class="flex-between">
              <strong class="text-sm">${esc(p.caption)}</strong>
              ${verificationBadgeHtml(p.verification_status)}
            </div>
            <span class="text-xs text-muted">${esc(p.location.label)} &middot; ${p.likes_count} likes &middot; ${p.comments_count} comments</span>
          </div>
        `).join("") : `<p class="text-xs text-muted">No reports yet for this area.</p>`}
      </div>
    `;

    const pulseCol = (title, items) => `
      <div class="card">
        <h3 style="margin:0 0 0.65rem;font-size:1rem;">${esc(title)}</h3>
        ${items.length ? items.map((p) => `
          <div class="rail-trend-item" data-open-post="${esc(p.id)}">
            <div class="flex-between gap-2">
              <span class="text-xs text-muted">${esc(p.location.label)} &middot; ${timeAgo(p.created_at)}</span>
              ${verificationBadgeHtml(p.verification_status)}
            </div>
            <strong class="text-sm">${esc(p.caption)}</strong>
          </div>
        `).join("") : `<p class="text-xs text-muted">No reports in this pulse yet.</p>`}
      </div>
    `;

    container.innerHTML = `
      <div class="card mb-3 flex-between flex-wrap">
        <div>
          <h2 style="margin:0 0 0.2rem;font-size:1.2rem;">Explore &amp; Live Pulse</h2>
          <p class="text-sm text-muted" style="margin:0;">Real-time trending stories, media, regional spotlights, and live community pulse across Mumbai, Palghar &amp; beyond.</p>
        </div>
        <div class="flex gap-2 flex-wrap">
          <a href="#stories" class="btn btn-outline btn-xs">Live Stories</a>
          <a href="#map" class="btn btn-primary btn-xs">Open Prism Map</a>
        </div>
      </div>

      <div class="tab-bar" id="explore-mode-tabs">
        <button class="tab-btn ${activeMode === "trending" ? "active" : ""}" data-emode="trending">Explore &amp; Trending</button>
        <button class="tab-btn ${activeMode === "pulse" ? "active" : ""}" data-emode="pulse">Prism Pulse (Live)</button>
      </div>

      <div id="explore-mode-body"></div>
    `;

    const modeBody = container.querySelector("#explore-mode-body");

    const bindExploreCommon = () => {
      modeBody.querySelectorAll("[data-tag-jump]").forEach((el) => {
        el.onclick = () => {
          state.searchFilters.hashtag = el.dataset.tagJump;
          window.location.hash = "#search";
        };
      });
      modeBody.querySelectorAll("[data-cat-jump]").forEach((el) => {
        el.onclick = () => {
          state.searchFilters.category_id = el.dataset.catJump;
          window.location.hash = "#search";
        };
      });
      modeBody.querySelectorAll("[data-loc-jump]").forEach((el) => {
        el.onclick = () => {
          state.selectedLocationId = el.dataset.locJump;
          window.location.hash = "#nearby";
        };
      });
      modeBody.querySelectorAll("[data-open-post]").forEach((el) => {
        el.onclick = () => openCommentsModal(el.dataset.openPost, state, () => renderExplorePage(container, state));
      });
    };

    const renderMode = (mode) => {
      state.exploreTab = mode;
      container.querySelectorAll("[data-emode]").forEach((b) => b.classList.toggle("active", b.dataset.emode === mode));

      if (mode === "pulse" && pulse) {
        modeBody.innerHTML = `
          ${(pulse.followed_updates || []).length ? `
            <div class="card mb-3">
              <div class="flex-between mb-2"><h3 style="margin:0;font-size:1rem;">Updates from Followed Locations</h3><a href="#locations" class="text-xs" style="color:var(--brand-blue)">Manage areas</a></div>
              <div class="grid-2">
                ${pulse.followed_updates.map((p) => `
                  <div class="rail-trend-item" data-open-post="${esc(p.id)}">
                    <div class="flex-between gap-2">
                      <span class="text-xs text-muted">${esc(p.location.label)} &middot; ${timeAgo(p.created_at)}</span>
                      ${verificationBadgeHtml(p.verification_status)}
                    </div>
                    <strong class="text-sm">${esc(p.caption)}</strong>
                  </div>
                `).join("")}
              </div>
            </div>
          ` : ""}

          <div class="grid-2 mb-3">
            ${pulseCol("Mumbai Pulse", pulse.mumbai_pulse || [])}
            ${pulseCol("Palghar District Pulse", pulse.palghar_pulse || [])}
            ${pulseCol("Nearby Pulse", pulse.nearby_pulse || [])}
            ${pulseCol("Global Pulse", pulse.global_pulse || [])}
          </div>

          <div class="grid-2 mb-3">
            <div class="card">
              <div class="flex-between mb-2"><h3 style="margin:0;font-size:1rem;">Developing Live Stories</h3><a href="#stories" class="text-xs" style="color:var(--brand-blue)">View all</a></div>
              ${(pulse.developing_stories || []).map((s) => `
                <div class="rail-trend-item" data-hash-nav="#stories/${esc(s.id)}">
                  <strong class="text-sm">${esc(s.title)}</strong>
                  <span class="text-xs text-muted">${esc(s.location_name)} &middot; ${s.updates_count} updates &middot; ${timeAgo(s.updated_at)}</span>
                </div>
              `).join("") || `<span class="text-xs text-muted">None yet.</span>`}
            </div>

            <div class="card">
              <div class="flex-between mb-2"><h3 style="margin:0;font-size:1rem;">Important Civic Issues</h3><a href="#civic" class="text-xs" style="color:var(--brand-blue)">Open Civic Watch</a></div>
              ${(pulse.civic_issues || []).map((ci) => `
                <div class="rail-trend-item" data-hash-nav="#civic/${esc(ci.id)}">
                  <strong class="text-sm">${esc(ci.title)}</strong>
                  <span class="text-xs text-muted">${esc(ci.location_name)} &middot; ${esc(ci.status.replace("_", " "))} &middot; ${ci.support_count} supporters</span>
                </div>
              `).join("") || `<span class="text-xs text-muted">None open.</span>`}
            </div>
          </div>

          <div class="grid-2">
            <div class="card">
              <div class="flex-between mb-2"><h3 style="margin:0;font-size:1rem;">Upcoming Events</h3><a href="#events" class="text-xs" style="color:var(--brand-blue)">Calendar</a></div>
              ${(pulse.upcoming_events || []).map((e) => `
                <div class="rail-trend-item" data-hash-nav="#events">
                  <strong class="text-sm">${esc(e.title)}</strong>
                  <span class="text-xs text-muted">${esc(e.location_name)} &middot; ${new Date(e.starts_at).toLocaleString()}</span>
                </div>
              `).join("") || `<span class="text-xs text-muted">No upcoming events.</span>`}
            </div>

            <div class="card">
              <h3 style="margin:0 0 0.65rem;font-size:1rem;">Trending Topics &amp; Locations</h3>
              <div class="chip-cloud mb-2">
                ${(pulse.trending_topics || []).map((t) => `<span class="chip" data-tag-jump="${esc(t.tag)}">#${esc(t.tag)} (${t.posts_count})</span>`).join("") || `<span class="text-xs text-muted">No topics yet.</span>`}
              </div>
              <div class="chip-cloud">
                ${(pulse.trending_locations || []).map((l) => `<span class="chip" data-loc-jump="${esc(l.id)}">${esc(l.name)} (${l.posts_count})</span>`).join("")}
              </div>
            </div>
          </div>
        `;
        bindExploreCommon();
        return;
      }

      if (!data) {
        modeBody.innerHTML = `<div class="card text-sm text-muted">Explore data is currently unavailable.</div>`;
        return;
      }

      modeBody.innerHTML = `
        <div class="grid-2 mb-3">
          <div class="card">
            <h3 style="margin:0 0 0.65rem;font-size:0.98rem;">Trending Hashtags</h3>
            <div class="chip-cloud">
              ${data.trending_hashtags.length ? data.trending_hashtags.map((h) => `
                <span class="chip" data-tag-jump="${esc(h.tag)}">#${esc(h.tag)} <small class="text-muted">(${h.posts_count})</small></span>
              `).join("") : `<span class="text-xs text-muted">No hashtags yet.</span>`}
            </div>
          </div>
          <div class="card">
            <h3 style="margin:0 0 0.65rem;font-size:0.98rem;">Trending Locations</h3>
            <div class="chip-cloud">
              ${data.trending_locations.map((l) => `
                <span class="chip" data-loc-jump="${esc(l.id)}">${esc(l.name)} <small class="text-muted">(${l.posts_count})</small></span>
              `).join("")}
            </div>
          </div>
        </div>

        ${(data.trending_categories || []).length ? `
          <div class="card mb-3">
            <h3 style="margin:0 0 0.65rem;font-size:0.98rem;">Active Categories</h3>
            <div class="chip-cloud">
              ${data.trending_categories.map((c) => `
                <span class="chip" data-cat-jump="${esc(c.id)}">${esc(c.name)} <small class="text-muted">(${c.posts_count})</small></span>
              `).join("")}
            </div>
          </div>
        ` : ""}

        <div class="grid-2 mb-3">
          ${spotlightSection("Trending in Mumbai", data.spotlights.mumbai)}
          ${spotlightSection("Trending in Palghar District", data.spotlights.palghar)}
          ${spotlightSection("Trending in Vasai-Virar", data.spotlights.vasai_virar)}
          ${spotlightSection("Trending Near You", data.spotlights.nearby)}
        </div>

        <div class="tab-bar" id="explore-tabs">
          <button class="tab-btn active" data-etab="trending">Trending Posts</button>
          <button class="tab-btn" data-etab="photos">Popular Photos</button>
          <button class="tab-btn" data-etab="videos">Popular Videos</button>
          <button class="tab-btn" data-etab="recent">Recently Published</button>
        </div>
        <div id="explore-feed"></div>
      `;

      const feedEl = modeBody.querySelector("#explore-feed");
      const renderTab = (key) => {
        const list = key === "photos" ? data.popular_photos : key === "videos" ? data.popular_videos : key === "recent" ? data.recent_posts : data.trending_posts;
        feedEl.innerHTML = list.length ? list.map((p) => renderPostCard(p, state)).join("") : `<div class="card text-sm text-muted">No matching posts yet.</div>`;
        bindPostInteractions(feedEl, state, () => renderExplorePage(container, state));
      };
      renderTab("trending");

      modeBody.querySelectorAll("[data-etab]").forEach((b) => {
        b.onclick = () => {
          modeBody.querySelectorAll("[data-etab]").forEach((x) => x.classList.toggle("active", x === b));
          renderTab(b.dataset.etab);
        };
      });
      bindExploreCommon();
    };

    container.querySelectorAll("[data-emode]").forEach((btn) => {
      btn.onclick = () => renderMode(btn.dataset.emode);
    });

    renderMode(activeMode);
  } catch (err) {
    container.innerHTML = `<div class="card text-danger">${esc(err.message)}</div>`;
  }
}

export async function renderNearbyPage(container, state, refreshShell) {
  const activeLoc = state.locations.find((l) => l.id === state.selectedLocationId) || state.locations[0];
  const primaryLocs = state.locations.filter((l) => l.is_primary_coverage);
  const globalLocs = state.locations.filter((l) => !l.is_primary_coverage);

  container.innerHTML = `
    <div class="card mb-3">
      <div class="flex-between flex-wrap">
        <div>
          <h2 style="margin:0;font-size:1.2rem;">Nearby: ${esc(activeLoc ? activeLoc.name : "Select Location")}</h2>
          <p class="text-xs text-muted" style="margin:0.2rem 0 0;">
            ${activeLoc?.district ? `${esc(activeLoc.district)} District, ` : ""}${esc(activeLoc?.state || "")} &middot; Event location is always independent of reporter home profiles.
          </p>
        </div>
        <div class="flex gap-2">
          <button class="btn btn-outline btn-sm" id="nearby-gps-btn">Detect My Area</button>
          ${activeLoc && state.user ? `
            <button class="btn ${activeLoc.is_following ? "btn-outline" : "btn-teal"} btn-sm" id="nearby-follow-loc">
              ${activeLoc.is_following ? "Following Area" : "Follow Area"}
            </button>
          ` : ""}
        </div>
      </div>

      <div class="mt-3">
        <input class="input" id="nearby-loc-search" placeholder="Search Mumbai, Vasai, Virar, Palghar, Boisar, Dahanu, Jawhar, Wada, global cities..." />
      </div>

      <div class="mt-3">
        <div class="text-xs fw-600 text-muted mb-1">MUMBAI &amp; PALGHAR DISTRICT COVERAGE</div>
        <div class="chip-cloud" id="nearby-primary-chips">
          ${primaryLocs.map((l) => `<span class="chip ${l.id === state.selectedLocationId ? "active" : ""}" data-pick-loc="${esc(l.id)}">${esc(l.name)}</span>`).join("")}
        </div>
        <div class="text-xs fw-600 text-muted mt-3 mb-1">EXPANDING REGIONS &amp; GLOBAL</div>
        <div class="chip-cloud" id="nearby-global-chips">
          ${globalLocs.map((l) => `<span class="chip ${l.id === state.selectedLocationId ? "active" : ""}" data-pick-loc="${esc(l.id)}">${esc(l.name)}</span>`).join("")}
        </div>
      </div>
    </div>

    <div id="nearby-posts-list"><div class="card text-sm text-muted">Loading nearby updates...</div></div>
  `;

  container.querySelector("#nearby-loc-search").oninput = (ev) => {
    const term = ev.target.value.trim().toLowerCase();
    container.querySelectorAll("[data-pick-loc]").forEach((c) => {
      c.classList.toggle("hidden", term && !c.textContent.toLowerCase().includes(term));
    });
  };

  container.querySelectorAll("[data-pick-loc]").forEach((c) => {
    c.onclick = async () => {
      state.selectedLocationId = c.dataset.pickLoc;
      localStorage.setItem("prism_location_id", state.selectedLocationId);
      if (state.user) {
        apiFetch("/api/preferences", { method: "PUT", body: { selected_location_id: state.selectedLocationId } }).catch(() => {});
      }
      refreshShell();
      renderNearbyPage(container, state, refreshShell);
    };
  });

  container.querySelector("#nearby-gps-btn").onclick = () => {
    if (!navigator.geolocation) return showToast("Geolocation is unavailable.", "error");
    navigator.geolocation.getCurrentPosition(
      async (pos) => {
        try {
          const res = await apiFetch(`/api/locations/nearest?lat=${pos.coords.latitude}&lng=${pos.coords.longitude}`);
          if (res.nearest) {
            state.selectedLocationId = res.nearest.id;
            localStorage.setItem("prism_location_id", state.selectedLocationId);
            showToast(`Switched to nearest supported area: ${res.nearest.name}`, "success");
            refreshShell();
            renderNearbyPage(container, state, refreshShell);
          }
        } catch (err) {
          showToast(err.message, "error");
        }
      },
      () => showToast("Location permission denied. Pick a location manually.", "error")
    );
  };

  const followBtn = container.querySelector("#nearby-follow-loc");
  if (followBtn && activeLoc) {
    followBtn.onclick = async () => {
      try {
        const res = await apiFetch(`/api/locations/${activeLoc.id}/follow`, {
          method: activeLoc.is_following ? "DELETE" : "POST",
        });
        activeLoc.is_following = res.following;
        renderNearbyPage(container, state, refreshShell);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  }

  const listEl = container.querySelector("#nearby-posts-list");
  try {
    const res = await apiFetch(`/api/posts?feed=nearby&location_id=${encodeURIComponent(state.selectedLocationId)}&limit=25`);
    if (res.posts.length === 0) {
      listEl.innerHTML = `<div class="card text-sm text-muted">No reports yet for ${esc(activeLoc?.name || "this location")}. Be the first citizen reporter to post an update!</div>`;
    } else {
      listEl.innerHTML = res.posts.map((p) => renderPostCard(p, state)).join("");
      bindPostInteractions(listEl, state, () => renderNearbyPage(container, state, refreshShell));
    }
  } catch (err) {
    listEl.innerHTML = `<div class="card text-danger">${esc(err.message)}</div>`;
  }
}

export async function renderCategoriesPage(container, state) {
  const res = await apiFetch("/api/categories");
  state.categories = res.categories;
  const { pillars, collectDescendants } = splitCategoryHierarchy(state.categories);

  const renderCategoryCard = (c, isChild = false) => `
    <div class="card" style="border-left:4px solid ${esc(c.color)};">
      <div class="flex-between">
        <strong style="font-size:${isChild ? "0.98rem" : "1.05rem"};">${esc(c.name)}</strong>
        ${state.user ? `
          <button class="btn ${c.is_following ? "btn-outline" : "btn-teal"} btn-xs" data-follow-cat="${esc(c.id)}" data-following="${c.is_following ? "1" : "0"}">
            ${c.is_following ? "Following" : "Follow"}
          </button>
        ` : ""}
      </div>
      <p class="text-sm text-secondary mt-1 mb-2">${esc(c.description)}</p>
      <div class="flex-between">
        <span class="text-xs text-muted">${c.posts_count} posts ${c.allow_anonymous ? "&middot; Anonymous eligible" : ""}</span>
        <button class="btn btn-outline btn-xs" data-browse-cat="${esc(c.id)}">Browse Posts</button>
      </div>
    </div>
  `;

  container.innerHTML = `
    <div class="card mb-3">
      <h2 style="margin:0 0 0.25rem;font-size:1.2rem;">News &amp; Community Categories</h2>
      <p class="text-sm text-muted" style="margin:0;">Five broad community pillars organize specialized local topics. Topics marked anonymous-eligible support confidential citizen reporting.</p>
    </div>
    ${pillars.map((pillar) => {
      const children = collectDescendants(pillar.id);
      return `
        <div class="card mb-3" style="border-top:3px solid ${esc(pillar.color)};">
          <div class="flex-between flex-wrap mb-2">
            <div>
              <span class="badge" style="background:${esc(pillar.color)}20;color:${esc(pillar.color)};">PILLAR</span>
              <strong style="font-size:1.08rem;margin-left:0.35rem;">${esc(pillar.name)}</strong>
              <p class="text-xs text-muted mt-1 mb-0">${esc(pillar.description)}</p>
            </div>
            <div class="flex gap-2">
              ${state.user ? `
                <button class="btn ${pillar.is_following ? "btn-outline" : "btn-teal"} btn-xs" data-follow-cat="${esc(pillar.id)}" data-following="${pillar.is_following ? "1" : "0"}">
                  ${pillar.is_following ? "Following" : "Follow Pillar"}
                </button>
              ` : ""}
              <button class="btn btn-outline btn-xs" data-browse-cat="${esc(pillar.id)}">Browse All ${esc(pillar.name)}</button>
            </div>
          </div>
          ${children.length ? `<div class="grid-2 mt-2">${children.map((ch) => renderCategoryCard(ch, true)).join("")}</div>` : renderCategoryCard(pillar, false)}
        </div>
      `;
    }).join("")}
  `;

  container.querySelectorAll("[data-follow-cat]").forEach((btn) => {
    btn.onclick = async () => {
      const cid = btn.dataset.followCat;
      const isF = btn.dataset.following === "1";
      try {
        await apiFetch(`/api/categories/${cid}/follow`, { method: isF ? "DELETE" : "POST" });
        renderCategoriesPage(container, state);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  });
  container.querySelectorAll("[data-browse-cat]").forEach((btn) => {
    btn.onclick = () => {
      state.searchFilters.category_id = btn.dataset.browseCat;
      window.location.hash = "#search";
    };
  });
}

export async function renderSearchPage(container, state) {
  const f = state.searchFilters;
  const uniqSorted = (vals) => [...new Set(vals.filter(Boolean))].sort((a, b) => a.localeCompare(b));
  const allCountries = uniqSorted(state.locations.map((l) => l.country));
  const childCats = state.categories.filter((c) => Boolean(c.parent_id));

  container.innerHTML = `
    <div class="card mb-3">
      <h2 style="margin:0 0 0.75rem;font-size:1.15rem;">Search Prism Post</h2>
      <form id="search-form">
        <div class="grid-3">
          <div class="form-group">
            <label class="form-label">Keywords, Captions, or Places</label>
            <input class="input" id="sf-q" value="${esc(f.q || "")}" placeholder="Search news, accounts, places..." />
          </div>
          <div class="form-group">
            <label class="form-label">Hashtag</label>
            <input class="input" id="sf-tag" value="${esc(f.hashtag || "")}" placeholder="e.g., Palghar or TrafficUpdate" />
          </div>
          <div class="form-group">
            <label class="form-label">Contributor</label>
            <input class="input" id="sf-contributor" value="${esc(f.contributor || "")}" placeholder="e.g., @ananya_palghar" />
          </div>
        </div>
        <div class="grid-4">
          <div class="form-group">
            <label class="form-label">Sort By</label>
            <select class="select" id="sf-sort">
              <option value="latest" ${f.feed === "latest" ? "selected" : ""}>Latest</option>
              <option value="trending" ${f.feed === "trending" ? "selected" : ""}>Most Popular</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">Post Type</label>
            <select class="select" id="sf-ptype">
              <option value="">All Types</option>
              <option value="text" ${f.post_type === "text" ? "selected" : ""}>Text Only</option>
              <option value="photo" ${f.post_type === "photo" ? "selected" : ""}>Photo</option>
              <option value="video" ${f.post_type === "video" ? "selected" : ""}>Video</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">Category / Pillar</label>
            <select class="select" id="sf-cat">
              ${renderGroupedCategoryOptions(state.categories || [], f.category_id, { includeAllLabel: "All Categories", includePillarOption: true })}
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">Subcategory</label>
            <select class="select" id="sf-subcat">
              <option value="">All Subcategories</option>
            </select>
          </div>
        </div>
        <div class="grid-4">
          <div class="form-group">
            <label class="form-label">Country</label>
            <select class="select" id="sf-country">
              <option value="">All Countries</option>
              ${allCountries.map((cn) => `<option value="${esc(cn)}" ${f.country === cn ? "selected" : ""}>${esc(cn)}</option>`).join("")}
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">State</label>
            <select class="select" id="sf-state">
              <option value="">All States</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">City / District</label>
            <select class="select" id="sf-city">
              <option value="">All Cities</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">Area / Locality</label>
            <select class="select" id="sf-loc">
              <option value="">All Areas</option>
            </select>
          </div>
        </div>
        <div class="grid-3">
          <div class="form-group">
            <label class="form-label">Verification Status</label>
            <select class="select" id="sf-verif">
              <option value="">Any Status</option>
              <option value="verified" ${f.verification_status === "verified" ? "selected" : ""}>Verified</option>
              <option value="community_submitted" ${f.verification_status === "community_submitted" ? "selected" : ""}>Pending Verification</option>
              <option value="under_review" ${f.verification_status === "under_review" ? "selected" : ""}>Under Review</option>
              <option value="disputed" ${f.verification_status === "disputed" ? "selected" : ""}>Disputed</option>
              <option value="corrected" ${f.verification_status === "corrected" ? "selected" : ""}>Corrected</option>
              <option value="false_misleading" ${f.verification_status === "false_misleading" ? "selected" : ""}>False / Misleading</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">From Date</label>
            <input class="input" type="date" id="sf-date" value="${esc(f.date_from || "")}" />
          </div>
          <div class="form-group">
            <label class="form-label">To Date</label>
            <input class="input" type="date" id="sf-date-to" value="${esc(f.date_to || "")}" />
          </div>
        </div>
        <div class="flex gap-2">
          <button class="btn btn-primary" type="submit">Search Everything</button>
          <button class="btn btn-outline" type="button" id="sf-reset">Clear Filters</button>
        </div>
      </form>
    </div>

    <div id="search-users-box" class="mb-3"></div>
    <div id="search-ecosystem-box" class="mb-3"></div>
    <div id="search-summary-bar" class="text-xs text-muted mb-2"></div>
    <div id="search-posts-box"></div>
    <div id="search-load-more" class="mt-3 text-center"></div>
  `;

  const selCountry = container.querySelector("#sf-country");
  const selState = container.querySelector("#sf-state");
  const selCity = container.querySelector("#sf-city");
  const selLoc = container.querySelector("#sf-loc");
  const selCat = container.querySelector("#sf-cat");
  const selSubcat = container.querySelector("#sf-subcat");

  function syncSubcategoryOptions(selectedVal) {
    const parentCat = selCat.value;
    const { byId, collectDescendants } = splitCategoryHierarchy(state.categories || []);
    const descCats = parentCat ? collectDescendants(parentCat) : childCats;
    const selectedObj = parentCat ? byId.get(parentCat) : null;
    const presetSources = parentCat
      ? [selectedObj, ...descCats].filter(Boolean)
      : (state.categories || []);

    const seen = new Set();
    const merged = [];
    for (const c of descCats) {
      if (c.slug && !seen.has(c.slug)) {
        seen.add(c.slug);
        merged.push({ val: c.slug, label: c.name });
      }
    }
    for (const srcCat of presetSources) {
      for (const p of SUBCATEGORY_PRESETS[srcCat.id] || []) {
        if (!seen.has(p.val)) {
          seen.add(p.val);
          merged.push(p);
        }
      }
    }
    selSubcat.innerHTML = `<option value="">All Subcategories</option>` +
      merged.map((o) => `<option value="${esc(o.val)}" ${selectedVal === o.val ? "selected" : ""}>${esc(o.label)}</option>`).join("");
  }

  function syncLocationCascade(desiredState, desiredCity, desiredLoc) {
    const cVal = selCountry.value;
    const byCountry = cVal ? state.locations.filter((l) => l.country === cVal) : state.locations;
    const states = uniqSorted(byCountry.map((l) => l.state));
    selState.innerHTML = `<option value="">All States</option>` +
      states.map((st) => `<option value="${esc(st)}" ${desiredState === st ? "selected" : ""}>${esc(st)}</option>`).join("");

    const sVal = selState.value;
    const byState = sVal ? byCountry.filter((l) => l.state === sVal) : byCountry;
    const cities = uniqSorted(byState.map((l) => l.district || (l.area_type === "city" ? l.name : "")));
    selCity.innerHTML = `<option value="">All Cities</option>` +
      cities.map((ct) => `<option value="${esc(ct)}" ${desiredCity === ct ? "selected" : ""}>${esc(ct)}</option>`).join("");

    const ctVal = selCity.value;
    const byCity = ctVal
      ? byState.filter((l) => l.district === ctVal || l.name === ctVal)
      : byState;
    selLoc.innerHTML = `<option value="">All Areas</option>` +
      byCity.map((l) => `<option value="${esc(l.id)}" ${desiredLoc === l.id ? "selected" : ""}>${esc(l.name)}</option>`).join("");
  }

  syncSubcategoryOptions(f.subcategory || "");
  syncLocationCascade(f.state || "", f.city || "", f.location_id || "");

  selCat.onchange = () => syncSubcategoryOptions("");
  selCountry.onchange = () => syncLocationCascade("", "", "");
  selState.onchange = () => syncLocationCascade(selState.value, "", "");
  selCity.onchange = () => syncLocationCascade(selState.value, selCity.value, "");

  let searchOffset = 0;
  const pageLimit = 20;

  async function runSearch(append = false) {
    if (!append) searchOffset = 0;
    const q = container.querySelector("#sf-q").value.trim();
    const tag = container.querySelector("#sf-tag").value.trim().replace(/^#/, "");
    const contributor = container.querySelector("#sf-contributor").value.trim().replace(/^@/, "");
    const sort = container.querySelector("#sf-sort").value;
    const post_type = container.querySelector("#sf-ptype").value;
    const country = selCountry.value;
    const st = selState.value;
    const city = selCity.value;
    const loc = selLoc.value;
    const cat = selCat.value;
    const subcat = selSubcat.value;
    const verif = container.querySelector("#sf-verif").value;
    const df = container.querySelector("#sf-date").value;
    const dt = container.querySelector("#sf-date-to").value;

    if (df && dt && df > dt) {
      showToast("From Date cannot be later than To Date.", "error");
      return;
    }

    state.searchFilters = {
      q,
      hashtag: tag,
      contributor,
      feed: sort,
      post_type,
      country,
      state: st,
      city,
      location_id: loc,
      category_id: cat,
      subcategory: subcat,
      verification_status: verif,
      date_from: df,
      date_to: dt,
    };

    const params = new URLSearchParams({ feed: sort, sort, limit: String(pageLimit), offset: String(searchOffset) });
    if (q) params.set("q", q);
    if (tag) params.set("hashtag", tag);
    if (contributor) params.set("contributor", contributor);
    if (post_type) params.set("post_type", post_type);
    if (country) params.set("country", country);
    if (st) params.set("state", st);
    if (city) params.set("city", city);
    if (loc) params.set("location_id", loc);
    if (cat) params.set("category_id", cat);
    if (subcat) params.set("subcategory", subcat);
    if (verif) params.set("verification_status", verif);
    if (df) params.set("date_from", df);
    if (dt) params.set("date_to", dt);

    const hasAnyFilter = Boolean(q || tag || contributor || post_type || country || st || city || loc || cat || subcat || verif || df || dt);
    const ecoParams = new URLSearchParams({ sort });
    if (q) ecoParams.set("q", q);
    if (country) ecoParams.set("country", country);
    if (st) ecoParams.set("state", st);
    if (city) ecoParams.set("city", city);
    if (loc) ecoParams.set("location_id", loc);
    if (cat) ecoParams.set("category_id", cat);
    if (subcat) ecoParams.set("subcategory", subcat);
    if (verif) ecoParams.set("verification_status", verif);
    if (post_type) ecoParams.set("post_type", post_type);
    if (df) ecoParams.set("date_from", df);
    if (dt) ecoParams.set("date_to", dt);

    const userQuery = contributor || q;
    const userParams = new URLSearchParams({ limit: "6" });
    if (userQuery) userParams.set("q", userQuery);
    if (country) userParams.set("country", country);
    if (st) userParams.set("state", st);
    if (city) userParams.set("city", city);
    if (loc) userParams.set("location_id", loc);
    const shouldFetchUsers = Boolean(userQuery || country || st || city || loc);

    const [postsRes, usersRes, ecoRes] = await Promise.all([
      apiFetch(`/api/posts?${params.toString()}`),
      append ? Promise.resolve(null) : (shouldFetchUsers ? apiFetch(`/api/users/search?${userParams.toString()}`) : Promise.resolve({ users: [] })),
      append ? Promise.resolve(null) : (hasAnyFilter ? apiFetch(`/api/search/all?${ecoParams.toString()}`) : Promise.resolve({ stories: [], civic_issues: [], groups: [], events: [] })),
    ]);

    if (!append && ecoRes) {
      const ecoBox = container.querySelector("#search-ecosystem-box");
      const ecoCount = (ecoRes.stories?.length || 0) + (ecoRes.civic_issues?.length || 0) + (ecoRes.groups?.length || 0) + (ecoRes.events?.length || 0);
      if (ecoCount > 0) {
        ecoBox.innerHTML = `
          <div class="card">
            <h3 style="margin:0 0 0.6rem;font-size:0.95rem;">Matching Stories, Civic Issues, Groups &amp; Approved Events</h3>
            <div class="chip-cloud">
              ${(ecoRes.stories || []).map((s) => `<a href="#stories/${esc(s.id)}" class="chip">Live Story: ${esc(s.title.slice(0, 42))}</a>`).join("")}
              ${(ecoRes.civic_issues || []).map((c) => `<a href="#civic/${esc(c.id)}" class="chip">Civic Watch: ${esc(c.title.slice(0, 42))}</a>`).join("")}
              ${(ecoRes.groups || []).map((g) => `<a href="#groups/${esc(g.id)}" class="chip">Group: ${esc(g.name)}</a>`).join("")}
              ${(ecoRes.events || []).map((e) => `<a href="#events" class="chip">Event: ${esc(e.title.slice(0, 42))}</a>`).join("")}
            </div>
          </div>
        `;
      } else {
        ecoBox.innerHTML = "";
      }
    }

    if (!append && usersRes) {
      const usersBox = container.querySelector("#search-users-box");
      if (usersRes.users.length > 0) {
        usersBox.innerHTML = `
          <div class="card">
            <h3 style="margin:0 0 0.6rem;font-size:0.95rem;">Matching Contributors &amp; Accounts</h3>
            <div class="grid-2">
              ${usersRes.users.map((u) => `
                <div class="flex-between card" style="padding:0.65rem;">
                  <a href="#profile/${esc(u.username)}" class="flex-center">
                    ${avatarHtml(u, "avatar-sm")}
                    <div>
                      <strong class="text-sm">${esc(u.display_name)}</strong>
                      <div class="text-xs text-muted">@${esc(u.username)} &middot; ${u.followers_count} followers</div>
                    </div>
                  </a>
                  <a href="#profile/${esc(u.username)}" class="btn btn-outline btn-xs">View</a>
                </div>
              `).join("")}
            </div>
          </div>
        `;
      } else {
        usersBox.innerHTML = "";
      }
    }

    const postsBox = container.querySelector("#search-posts-box");
    const summaryBar = container.querySelector("#search-summary-bar");
    const moreBox = container.querySelector("#search-load-more");

    if (!append) {
      postsBox.innerHTML = "";
    }
    if (!append && postsRes.posts.length === 0) {
      summaryBar.textContent = "0 matching posts";
      postsBox.innerHTML = `<div class="card text-sm text-muted">No matching posts found.</div>`;
    } else {
      postsBox.insertAdjacentHTML("beforeend", postsRes.posts.map((p) => renderPostCard(p, state)).join(""));
      bindPostInteractions(postsBox, state, () => runSearch(false));
      const shownCount = postsBox.querySelectorAll(".post-card").length;
      const totalCount = postsRes.total ?? shownCount;
      summaryBar.textContent = `Showing ${shownCount} of ${totalCount} matching post${totalCount === 1 ? "" : "s"}`;
    }

    if (postsRes.has_more) {
      moreBox.innerHTML = `<button class="btn btn-outline" id="search-more-btn">Load More Results</button>`;
      moreBox.querySelector("#search-more-btn").onclick = () => {
        searchOffset += pageLimit;
        runSearch(true);
      };
    } else {
      moreBox.innerHTML = "";
    }
  }

  container.querySelector("#search-form").onsubmit = (e) => {
    e.preventDefault();
    runSearch(false);
  };
  container.querySelector("#sf-reset").onclick = () => {
    state.searchFilters = {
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
    };
    renderSearchPage(container, state);
  };
  await runSearch(false);
}

export async function renderNotificationsPage(container, state, refreshShell) {
  if (!state.user) {
    container.innerHTML = `<div class="card"><strong>Sign in to view notifications.</strong></div>`;
    return;
  }
  const res = await apiFetch("/api/notifications");
  container.innerHTML = `
    <div class="card mb-3 flex-between">
      <div>
        <h2 style="margin:0;font-size:1.15rem;">Notifications</h2>
        <span class="text-xs text-muted">${res.unread_count} unread updates</span>
      </div>
      <button class="btn btn-outline btn-sm" id="notif-read-all">Mark All Read</button>
    </div>
    <div class="card">
      ${res.notifications.length ? res.notifications.map((n) => {
        const safeLink = n.link_url && /^#[A-Za-z0-9_/-]+$/.test(n.link_url) ? n.link_url : "";
        return `
        <div class="comment-item ${n.is_read ? "" : "fw-600"}" style="${n.is_read ? "opacity:0.78" : ""}">
          <div class="flex-between">
            <span class="badge">${esc(n.type.replace("_", " "))}</span>
            <span class="text-xs text-muted">${timeAgo(n.created_at)}</span>
          </div>
          <div class="text-sm mt-1">${esc(n.title)}</div>
          <div class="text-xs text-secondary">${esc(n.body)}</div>
          <div class="flex gap-2 flex-wrap mt-1">
            ${n.post_id ? `<button class="btn btn-ghost btn-xs" data-notif-post="${esc(n.post_id)}" data-notif-id="${esc(n.id)}">Open Post</button>` : ""}
            ${!n.post_id && safeLink ? `<button class="btn btn-ghost btn-xs" data-notif-nav="${esc(safeLink)}" data-notif-id="${esc(n.id)}">View Update</button>` : ""}
          </div>
        </div>
      `;
      }).join("") : `<p class="text-sm text-muted">No notifications yet.</p>`}
    </div>
  `;
  container.querySelector("#notif-read-all").onclick = async () => {
    await apiFetch("/api/notifications/read-all", { method: "POST" });
    await refreshShell();
    renderNotificationsPage(container, state, refreshShell);
  };
  container.querySelectorAll("[data-notif-post]").forEach((btn) => {
    btn.onclick = async () => {
      await apiFetch(`/api/notifications/${btn.dataset.notifId}/read`, { method: "POST" });
      await refreshShell();
      openCommentsModal(btn.dataset.notifPost, state, () => {});
    };
  });
  container.querySelectorAll("[data-notif-nav]").forEach((btn) => {
    btn.onclick = async () => {
      await apiFetch(`/api/notifications/${btn.dataset.notifId}/read`, { method: "POST" });
      await refreshShell();
      window.location.hash = btn.dataset.notifNav;
    };
  });
}

export async function renderMessagesPage(container, state, refreshShell) {
  if (!state.user) {
    container.innerHTML = `<div class="card"><strong>Sign in to send and read private messages.</strong></div>`;
    return;
  }
  const convRes = await apiFetch("/api/conversations");
  const convs = convRes.conversations;
  if (!state.activeConversationId && convs.length) {
    state.activeConversationId = convs[0].id;
  }

  container.innerHTML = `
    <div class="card mb-3 flex-between flex-wrap">
      <div>
        <h2 style="margin:0;font-size:1.15rem;">Private Messages</h2>
        <span class="text-xs text-muted">Direct conversations protected by your privacy &amp; block controls.</span>
      </div>
      <form id="new-chat-form" class="flex gap-2">
        <input class="input" id="new-chat-user" placeholder="Start chat with @username" style="width:210px;" required />
        <button class="btn btn-primary btn-sm" type="submit">Message</button>
      </form>
    </div>

    <div class="messages-layout">
      <div class="card" style="padding:0.65rem;">
        ${convs.length ? convs.map((c) => `
          <div class="conv-item ${c.id === state.activeConversationId ? "active" : ""}" data-conv-id="${esc(c.id)}">
            <div class="flex-between">
              <strong class="text-sm">${esc(c.peer_display_name)}</strong>
              ${c.unread_count ? `<span class="nav-badge">${c.unread_count}</span>` : ""}
            </div>
            <div class="text-xs text-muted">@${esc(c.peer_username)}</div>
            <div class="text-xs text-secondary mt-1" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(c.last_message || "No messages yet")}</div>
          </div>
        `).join("") : `<p class="text-xs text-muted">No conversations yet. Enter a username above to start one.</p>`}
      </div>

      <div class="card" id="chat-pane">
        <div class="text-sm text-muted">Select a conversation to view messages.</div>
      </div>
    </div>
  `;

  container.querySelector("#new-chat-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const uname = container.querySelector("#new-chat-user").value.trim().replace(/^@/, "");
    try {
      const res = await apiFetch("/api/conversations", { method: "POST", body: { username: uname } });
      state.activeConversationId = res.conversation_id;
      renderMessagesPage(container, state, refreshShell);
    } catch (err) {
      showToast(err.message, "error");
    }
  };

  container.querySelectorAll("[data-conv-id]").forEach((el) => {
    el.onclick = () => {
      state.activeConversationId = el.dataset.convId;
      renderMessagesPage(container, state, refreshShell);
    };
  });

  if (state.activeConversationId) {
    const activeConv = convs.find((c) => c.id === state.activeConversationId);
    const msgRes = await apiFetch(`/api/conversations/${state.activeConversationId}/messages`);
    refreshShell();
    const pane = container.querySelector("#chat-pane");
    pane.innerHTML = `
      <div class="flex-between mb-2">
        <div>
          <strong>${esc(activeConv?.peer_display_name || "Conversation")}</strong>
          ${activeConv ? `<span class="text-xs text-muted">@${esc(activeConv.peer_username)}</span>` : ""}
        </div>
        ${activeConv ? `
          <div class="flex gap-2">
            <button class="btn btn-outline btn-xs" id="msg-report-user">Report</button>
            <button class="btn btn-outline btn-xs text-danger" id="msg-block-user">Block</button>
          </div>
        ` : ""}
      </div>
      <div class="chat-scroll" id="chat-scroll">
        ${msgRes.messages.length ? msgRes.messages.map((m) => `
          <div class="chat-bubble ${m.sender_id === state.user.id ? "mine" : "theirs"}">
            <div>${esc(m.body)}</div>
            <div style="font-size:0.68rem;opacity:0.75;margin-top:2px;">${timeAgo(m.created_at)}</div>
          </div>
        `).join("") : `<div class="text-xs text-muted">Say hello!</div>`}
      </div>
      <form id="send-msg-form" class="flex gap-2 mt-2">
        <input class="input" id="msg-input" required maxlength="2000" placeholder="Write a private message..." />
        <button class="btn btn-primary" type="submit">Send</button>
      </form>
    `;
    const scrollEl = pane.querySelector("#chat-scroll");
    scrollEl.scrollTop = scrollEl.scrollHeight;

    pane.querySelector("#send-msg-form").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        await apiFetch(`/api/conversations/${state.activeConversationId}/messages`, {
          method: "POST",
          body: { body: pane.querySelector("#msg-input").value },
        });
        renderMessagesPage(container, state, refreshShell);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
    if (activeConv) {
      pane.querySelector("#msg-report-user").onclick = () => openReportModal("user", activeConv.peer_id, state);
      pane.querySelector("#msg-block-user").onclick = async () => {
        if (!confirm(`Block @${activeConv.peer_username}?`)) return;
        await apiFetch(`/api/users/${activeConv.peer_id}/block`, { method: "POST" });
        showToast("User blocked.", "success");
        state.activeConversationId = null;
        renderMessagesPage(container, state, refreshShell);
      };
    }
  }
}

export async function renderProfilePage(container, state, targetUsername, refreshShell) {
  const uname = targetUsername || state.user?.username;
  if (!uname) {
    container.innerHTML = `
      <div class="card text-center">
        <h2>Join Prism Post</h2>
        <p class="text-sm text-muted">Sign in or create an account to publish reports, follow local communities, save posts, and message reporters.</p>
        <button class="btn btn-primary" id="prof-signin-btn">Sign In / Register</button>
      </div>
    `;
    container.querySelector("#prof-signin-btn").onclick = () => openAuthModal(state, refreshShell);
    return;
  }

  const data = await apiFetch(`/api/users/${encodeURIComponent(uname)}`);
  const p = data.profile;
  const activeTab = state.profileTab || "posts";

  let savedPosts = [];
  let savedStories = [];
  let appealsData = null;
  if (p.is_self && activeTab === "saved") {
    const sRes = await apiFetch("/api/users/me/saved");
    savedPosts = sRes.posts;
  } else if (p.is_self && activeTab === "saved_stories") {
    const stRes = await apiFetch("/api/stories?saved=1");
    savedStories = stRes.stories;
  } else if (p.is_self && activeTab === "appeals") {
    appealsData = await apiFetch("/api/appeals");
  }

  const rep = p.reputation || {};
  const badges = p.badges || [];

  container.innerHTML = `
    <div class="card mb-3">
      <div class="flex-between flex-wrap">
        <div class="flex gap-3" style="align-items:center;">
          ${avatarHtml(p, "avatar-lg")}
          <div>
            <div class="flex-center flex-wrap">
              <h2 style="margin:0;font-size:1.3rem;">${esc(p.display_name)}</h2>
              ${p.is_verified_badge ? `<span style="color:var(--brand-blue)" title="Verified Reporter">${ICONS.checkBadge}</span>` : ""}
              <span class="badge">${esc(p.role)}</span>
              ${badges.map((b) => `<span class="badge badge-verified" title="${esc(b.reason || "Awarded by Editorial Admin")}">${esc(b.badge_label)}</span>`).join("")}
            </div>
            <div class="text-sm text-muted">@${esc(p.username)} ${p.location_label ? `&middot; ${esc(p.location_label)}` : ""}</div>
            <p class="text-sm mt-2 mb-2">${esc(p.bio || "Citizen reporter on Prism Post.")}</p>
            <div class="flex gap-3 text-sm flex-wrap">
              <span><strong>${p.posts_count}</strong> Posts</span>
              <a href="#" id="view-followers"><strong>${p.followers_count}</strong> Followers</a>
              <a href="#" id="view-following"><strong>${p.following_count}</strong> Following</a>
              <span title="Computed from verified posts, accepted evidence, and corrections (never likes/followers)"><strong>${rep.score || 0}</strong> Credibility Score</span>
            </div>
          </div>
        </div>
        <div class="flex gap-2 flex-wrap">
          ${p.is_self ? `
            <button class="btn btn-outline btn-sm" id="edit-profile-btn">Edit Profile</button>
            <button class="btn btn-outline btn-sm" id="privacy-prefs-btn">Language, Privacy &amp; Notifications</button>
            <button class="btn btn-ghost btn-sm text-danger" id="logout-btn">Sign Out</button>
          ` : state.user ? `
            <button class="btn ${p.is_following ? "btn-outline" : "btn-primary"} btn-sm" id="prof-follow-btn">${p.is_following ? "Following" : "Follow"}</button>
            <button class="btn btn-outline btn-sm" id="prof-msg-btn">Message</button>
            <button class="btn btn-outline btn-sm text-danger" id="prof-block-btn">${p.is_blocked ? "Unblock" : "Block"}</button>
            <button class="btn btn-ghost btn-sm" id="prof-report-btn">Report</button>
          ` : ""}
        </div>
      </div>
    </div>

    ${p.is_self ? `
      <div class="tab-bar">
        <button class="tab-btn ${activeTab === "posts" ? "active" : ""}" data-ptab="posts">Published Posts</button>
        <button class="tab-btn ${activeTab === "saved" ? "active" : ""}" data-ptab="saved">Saved Posts (Private)</button>
        <button class="tab-btn ${activeTab === "saved_stories" ? "active" : ""}" data-ptab="saved_stories">Saved Stories</button>
        <button class="tab-btn ${activeTab === "appeals" ? "active" : ""}" data-ptab="appeals">My Appeals &amp; Disputes</button>
      </div>
    ` : ""}

    <div id="profile-posts-list">
      ${activeTab === "appeals" && p.is_self ? `
        <div class="card mb-3">
          <h3 style="margin:0 0 0.35rem;font-size:1rem;">Submit a Moderation Appeal</h3>
          <p class="text-xs text-muted mb-2">Contest a flagged, disputed, rejected, or removed submission. Duplicate pending appeals are blocked automatically.</p>
          ${appealsData && appealsData.eligible_targets.length ? `
            <form id="profile-appeal-form">
              <div class="form-group">
                <label class="form-label" for="prof-appeal-target">Eligible Submission</label>
                <select class="select" id="prof-appeal-target" required>
                  ${appealsData.eligible_targets.map((t) => `<option value="${esc(t.target_type)}|${esc(t.target_id)}">[${esc(t.target_type.replace("_", " ").toUpperCase())} &middot; ${esc(t.status_label)}] ${esc(t.label)}</option>`).join("")}
                </select>
              </div>
              <div class="form-group">
                <label class="form-label" for="prof-appeal-reason">Appeal Reason (5–1500 chars)</label>
                <textarea class="textarea" id="prof-appeal-reason" required minlength="5" maxlength="1500" placeholder="Provide supporting facts or explanation for moderators..."></textarea>
              </div>
              <button class="btn btn-primary btn-sm" type="submit">Submit Appeal</button>
            </form>
          ` : `<div class="text-sm text-muted">No flagged or removed items currently awaiting an appeal.</div>`}
        </div>

        <div class="card">
          <h3 style="margin:0 0 0.65rem;font-size:1rem;">Submitted Appeals (${appealsData ? appealsData.appeals.length : 0})</h3>
          ${appealsData && appealsData.appeals.length ? appealsData.appeals.map((a) => `
            <div class="comment-item">
              <div class="flex-between flex-wrap">
                <div>
                  <span class="badge">${esc(a.target_type.replace("_", " "))}</span>
                  <strong class="text-sm">${esc(a.target_label || a.target_id)}</strong>
                </div>
                <span class="badge badge-${a.status === "approved" ? "verified" : a.status === "rejected" ? "disputed" : "under_review"}">${esc(a.status.toUpperCase())}</span>
              </div>
              <p class="text-sm mt-1 mb-1">${esc(a.reason)}</p>
              ${a.reviewer_notes ? `<div class="text-xs" style="color:var(--brand-violet);">Moderator note${a.reviewer_username ? ` (@${esc(a.reviewer_username)})` : ""}: ${esc(a.reviewer_notes)}</div>` : ""}
              <div class="text-xs text-muted mt-1">Submitted ${timeAgo(a.created_at)}</div>
            </div>
          `).join("") : `<div class="text-sm text-muted">You have not submitted any appeals yet.</div>`}
        </div>
      ` : activeTab === "saved_stories"
        ? (savedStories.length
            ? savedStories.map((st) => `<div class="card mb-2" style="cursor:pointer;" data-hash-nav="#stories/${esc(st.id)}"><strong>${esc(st.title)}</strong><div class="text-xs text-muted">${esc(st.location_name)} &middot; ${st.updates_count} updates</div></div>`).join("")
            : `<div class="card text-sm text-muted">No saved stories yet.</div>`)
        : ((activeTab === "saved" ? savedPosts : data.posts).length
            ? (activeTab === "saved" ? savedPosts : data.posts).map((post) => renderPostCard(post, state)).join("")
            : `<div class="card text-sm text-muted">No posts in this section yet.</div>`)
      }
    </div>
  `;

  if (activeTab === "appeals" && p.is_self) {
    const appForm = container.querySelector("#profile-appeal-form");
    if (appForm) {
      appForm.onsubmit = async (ev) => {
        ev.preventDefault();
        const rawTarget = container.querySelector("#prof-appeal-target").value;
        const [target_type, target_id] = rawTarget.split("|");
        const reason = container.querySelector("#prof-appeal-reason").value.trim();
        try {
          await apiFetch("/api/appeals", {
            method: "POST",
            body: { target_type, target_id, reason },
          });
          showToast("Appeal submitted for moderator review!", "success");
          renderProfilePage(container, state, uname, refreshShell);
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }
  } else {
    bindPostInteractions(container.querySelector("#profile-posts-list"), state, () => renderProfilePage(container, state, uname, refreshShell));
  }

  container.querySelectorAll("[data-ptab]").forEach((b) => {
    b.onclick = () => {
      state.profileTab = b.dataset.ptab;
      renderProfilePage(container, state, uname, refreshShell);
    };
  });

  const openUserList = async (kind) => {
    const res = await apiFetch(`/api/users/${p.id}/${kind}`);
    const m = openModal(`
      <div class="flex-between mb-3"><strong>${kind === "followers" ? "Followers" : "Following"}</strong><button class="btn btn-ghost btn-sm" id="ul-close">Close</button></div>
      ${res.users.length ? res.users.map((u) => `
        <div class="flex-between mb-2">
          <a href="#profile/${esc(u.username)}" class="flex-center" data-ul-link="${esc(u.username)}">
            ${avatarHtml(u, "avatar-sm")}
            <div><strong class="text-sm">${esc(u.display_name)}</strong><div class="text-xs text-muted">@${esc(u.username)}</div></div>
          </a>
        </div>
      `).join("") : `<p class="text-sm text-muted">None yet.</p>`}
    `);
    m.querySelector("#ul-close").onclick = closeModal;
    m.querySelectorAll("[data-ul-link]").forEach((a) => {
      a.onclick = () => closeModal();
    });
  };
  container.querySelector("#view-followers").onclick = (e) => { e.preventDefault(); openUserList("followers"); };
  container.querySelector("#view-following").onclick = (e) => { e.preventDefault(); openUserList("following"); };

  if (p.is_self) {
    container.querySelector("#logout-btn").onclick = async () => {
      await apiFetch("/api/auth/logout", { method: "POST" });
      state.user = null;
      await refreshShell();
      window.location.hash = "#home";
    };

    container.querySelector("#edit-profile-btn").onclick = () => {
      const locOpts = state.locations.map((l) => `<option value="${esc(l.id)}" ${l.id === p.location_id ? "selected" : ""}>${esc(l.name)}</option>`).join("");
      const m = openModal(`
        <div class="flex-between mb-3"><strong>Edit Profile</strong><button class="btn btn-ghost btn-sm" id="epf-close">Close</button></div>
        <form id="avatar-form" class="mb-3">
          <label class="form-label">Profile Picture</label>
          <div class="flex gap-2">
            <input class="input" type="file" name="avatar" accept="image/*" required />
            <button class="btn btn-outline btn-sm" type="submit">Upload</button>
          </div>
        </form>
        <form id="epf-form">
          <div class="form-group"><label class="form-label">Display Name</label><input class="input" name="display_name" required value="${esc(p.display_name)}" /></div>
          <div class="form-group"><label class="form-label">Bio</label><textarea class="textarea" name="bio">${esc(p.bio || "")}</textarea></div>
          <div class="form-group"><label class="form-label">Profile Location</label><select class="select" name="location_id">${locOpts}</select></div>
          <label class="flex-center text-sm mb-3"><input type="checkbox" name="show_location" ${p.show_location ? "checked" : ""} /> Show my profile location publicly</label>
          <button class="btn btn-primary" type="submit">Save Profile</button>
        </form>
      `);
      m.querySelector("#epf-close").onclick = closeModal;
      m.querySelector("#avatar-form").onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          await uploadWithProgress("/api/profile/avatar", new FormData(ev.target));
          showToast("Profile picture updated!", "success");
          closeModal();
          await refreshShell();
          renderProfilePage(container, state, uname, refreshShell);
        } catch (err) { showToast(err.message, "error"); }
      };
      m.querySelector("#epf-form").onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(ev.target);
        try {
          await apiFetch("/api/profile", {
            method: "PUT",
            body: {
              display_name: fd.get("display_name"),
              bio: fd.get("bio"),
              location_id: fd.get("location_id"),
              show_location: fd.get("show_location") === "on",
            },
          });
          closeModal();
          showToast("Profile updated!", "success");
          await refreshShell();
          renderProfilePage(container, state, uname, refreshShell);
        } catch (err) { showToast(err.message, "error"); }
      };
    };

    container.querySelector("#privacy-prefs-btn").onclick = () => {
      const pr = state.preferences || {};
      const m = openModal(`
        <div class="flex-between mb-3"><strong>Privacy &amp; Notification Settings</strong><button class="btn btn-ghost btn-sm" id="pr-close">Close</button></div>
        <form id="prefs-form">
          <div class="form-group">
            <label class="form-label">Preferred Language</label>
            <select class="select" name="preferred_language">
              <option value="en" ${(pr.preferred_language || "en") === "en" ? "selected" : ""}>English</option>
              <option value="hi" ${pr.preferred_language === "hi" ? "selected" : ""}>Hindi (हिन्दी)</option>
              <option value="mr" ${pr.preferred_language === "mr" ? "selected" : ""}>Marathi (मराठी)</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">Who can send you private messages?</label>
            <select class="select" name="allow_messages_from">
              <option value="everyone" ${pr.allow_messages_from === "everyone" ? "selected" : ""}>Everyone</option>
              <option value="following" ${pr.allow_messages_from === "following" ? "selected" : ""}>Only people I follow</option>
              <option value="nobody" ${pr.allow_messages_from === "nobody" ? "selected" : ""}>Nobody</option>
            </select>
          </div>
          <label class="flex-center text-sm mb-2"><input type="checkbox" name="show_sensitive_content" ${pr.show_sensitive_content ? "checked" : ""} /> Show sensitive media automatically</label>
          <label class="flex-center text-sm mb-2"><input type="checkbox" name="approximate_location_only" ${pr.approximate_location_only ? "checked" : ""} /> Default to approximate location</label>
          <hr style="border:none;border-top:1px solid var(--border-color);margin:0.75rem 0;" />
          <div class="text-xs fw-600 text-muted mb-2">NOTIFICATION PREFERENCES</div>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_likes" ${pr.notify_likes ? "checked" : ""} /> Likes</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_comments" ${pr.notify_comments ? "checked" : ""} /> Comments</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_replies" ${pr.notify_replies ? "checked" : ""} /> Replies</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_follows" ${pr.notify_follows ? "checked" : ""} /> New followers</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_location_updates" ${pr.notify_location_updates ? "checked" : ""} /> Followed location updates</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_category_updates" ${pr.notify_category_updates ? "checked" : ""} /> Followed category updates</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_story_updates" ${pr.notify_story_updates !== 0 ? "checked" : ""} /> Live Story updates</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_civic_updates" ${pr.notify_civic_updates !== 0 ? "checked" : ""} /> Civic Watch issue updates</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_group_activity" ${pr.notify_group_activity !== 0 ? "checked" : ""} /> Community group activity</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_poll_activity" ${pr.notify_poll_activity !== 0 ? "checked" : ""} /> Poll activity</label>
          <label class="flex-center text-sm mb-1"><input type="checkbox" name="notify_events" ${pr.notify_events !== 0 ? "checked" : ""} /> Upcoming events</label>
          <label class="flex-center text-sm mb-3"><input type="checkbox" name="notify_breaking_news" ${pr.notify_breaking_news ? "checked" : ""} /> Breaking news alerts</label>
          <button class="btn btn-primary" type="submit">Save Preferences</button>
        </form>
      `);
      m.querySelector("#pr-close").onclick = closeModal;
      m.querySelector("#prefs-form").onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(ev.target);
        const body = {
          preferred_language: fd.get("preferred_language"),
          allow_messages_from: fd.get("allow_messages_from"),
          show_sensitive_content: fd.get("show_sensitive_content") === "on",
          approximate_location_only: fd.get("approximate_location_only") === "on",
          notify_likes: fd.get("notify_likes") === "on",
          notify_comments: fd.get("notify_comments") === "on",
          notify_replies: fd.get("notify_replies") === "on",
          notify_follows: fd.get("notify_follows") === "on",
          notify_location_updates: fd.get("notify_location_updates") === "on",
          notify_category_updates: fd.get("notify_category_updates") === "on",
          notify_story_updates: fd.get("notify_story_updates") === "on",
          notify_civic_updates: fd.get("notify_civic_updates") === "on",
          notify_group_activity: fd.get("notify_group_activity") === "on",
          notify_poll_activity: fd.get("notify_poll_activity") === "on",
          notify_events: fd.get("notify_events") === "on",
          notify_breaking_news: fd.get("notify_breaking_news") === "on",
        };
        const res = await apiFetch("/api/preferences", { method: "PUT", body });
        state.preferences = res.preferences;
        state.language = res.preferences.preferred_language || "en";
        localStorage.setItem("prism_lang", state.language);
        closeModal();
        showToast("Settings saved!", "success");
        renderProfilePage(container, state, uname, refreshShell);
      };
    };
  } else if (state.user) {
    container.querySelector("#prof-follow-btn").onclick = async () => {
      await apiFetch(`/api/users/${p.id}/follow`, { method: p.is_following ? "DELETE" : "POST" });
      renderProfilePage(container, state, uname, refreshShell);
    };
    container.querySelector("#prof-msg-btn").onclick = async () => {
      try {
        const res = await apiFetch("/api/conversations", { method: "POST", body: { user_id: p.id } });
        state.activeConversationId = res.conversation_id;
        window.location.hash = "#messages";
      } catch (err) { showToast(err.message, "error"); }
    };
    container.querySelector("#prof-block-btn").onclick = async () => {
      await apiFetch(`/api/users/${p.id}/block`, { method: p.is_blocked ? "DELETE" : "POST" });
      renderProfilePage(container, state, uname, refreshShell);
    };
    container.querySelector("#prof-report-btn").onclick = () => openReportModal("user", p.id, state);
  }
}

export async function renderAdminPage(container, state) {
  if (!state.user || !["moderator", "admin"].includes(state.user.role)) {
    container.innerHTML = `<div class="card text-danger"><strong>403 Forbidden:</strong> Authorized moderators and administrators only.</div>`;
    return;
  }

  const isAdmin = state.user.role === "admin";
  const workspace = isAdmin ? (state.adminWorkspace || "moderator") : "moderator";
  state.adminWorkspace = workspace;

  const modTabs = ["posts", "reports", "evidence", "ecosystem", "appeals"];
  const adminTabs = ["coverage", "users", "settings", "backups"];
  const validTabs = workspace === "admin" && isAdmin ? adminTabs : modTabs;
  let activeTab = state.adminTab;
  if (!validTabs.includes(activeTab)) {
    activeTab = validTabs[0];
    state.adminTab = activeTab;
  }

  const overview = await apiFetch("/api/admin/overview");
  const s = overview.stats;
  const an = overview.analytics || { top_locations: [], top_categories: [] };

  container.innerHTML = `
    <div class="card mb-3">
      <div class="flex-between flex-wrap mb-2">
        <div>
          <h2 style="margin:0 0 0.2rem;font-size:1.25rem;">${workspace === "admin" ? "Admin Console" : "Moderator Queue"}</h2>
          <div class="text-xs text-muted">Role: <strong>${esc(state.user.role.toUpperCase())}</strong> &middot; Server-enforced permissions &amp; audit trail</div>
        </div>
        ${isAdmin ? `
          <div class="flex gap-2" id="admin-workspace-switch">
            <button type="button" class="btn ${workspace === "moderator" ? "btn-primary" : "btn-outline"} btn-sm" id="ws-mod-btn">Moderator Queue</button>
            <button type="button" class="btn ${workspace === "admin" ? "btn-primary" : "btn-outline"} btn-sm" id="ws-admin-btn">Admin Console</button>
          </div>
        ` : ""}
      </div>
      <div class="grid-4 mt-2">
        <div class="card" style="padding:0.75rem;"><div class="text-xs text-muted">Users / Posts</div><strong style="font-size:1.15rem;">${s.total_users} / ${s.total_posts}</strong></div>
        <div class="card" style="padding:0.75rem;"><div class="text-xs text-muted">Reports / Evidence</div><strong style="font-size:1.15rem;color:var(--danger);">${s.pending_reports} / ${s.pending_evidence || 0}</strong></div>
        <div class="card" style="padding:0.75rem;"><div class="text-xs text-muted">Stories / Civic / Events (${s.pending_events || 0} pending)</div><strong style="font-size:1.15rem;">${s.developing_stories || 0} / ${s.open_civic_issues || 0} / ${s.total_events || 0}</strong></div>
        <div class="card" style="padding:0.75rem;"><div class="text-xs text-muted">Pending Appeals / Backups</div><strong style="font-size:1.15rem;">${s.pending_appeals || 0} / ${esc(s.backup_health || "ok")}</strong></div>
      </div>
    </div>

    ${workspace === "moderator" ? `
      <div class="tab-bar">
        <button class="tab-btn ${activeTab === "posts" ? "active" : ""}" data-admtab="posts">Post Verification</button>
        <button class="tab-btn ${activeTab === "reports" ? "active" : ""}" data-admtab="reports">Reports (${s.pending_reports})</button>
        <button class="tab-btn ${activeTab === "evidence" ? "active" : ""}" data-admtab="evidence">Evidence &amp; Corrections (${s.pending_evidence || 0})</button>
        <button class="tab-btn ${activeTab === "ecosystem" ? "active" : ""}" data-admtab="ecosystem">Stories, Civic &amp; Events (${s.pending_events || 0})</button>
        <button class="tab-btn ${activeTab === "appeals" ? "active" : ""}" data-admtab="appeals">Appeals (${s.pending_appeals || 0})</button>
      </div>
    ` : `
      <div class="tab-bar">
        <button class="tab-btn ${activeTab === "coverage" ? "active" : ""}" data-admtab="coverage">Categories &amp; Locations</button>
        <button class="tab-btn ${activeTab === "users" ? "active" : ""}" data-admtab="users">Users &amp; Roles</button>
        <button class="tab-btn ${activeTab === "settings" ? "active" : ""}" data-admtab="settings">Settings &amp; Analytics</button>
        <button class="tab-btn ${activeTab === "backups" ? "active" : ""}" data-admtab="backups">Backups &amp; Audit</button>
      </div>
    `}

    <div id="admin-tab-body"><div class="card text-sm text-muted">Loading section...</div></div>
  `;

  if (isAdmin) {
    container.querySelector("#ws-mod-btn").onclick = () => {
      state.adminWorkspace = "moderator";
      state.adminTab = "posts";
      renderAdminPage(container, state);
    };
    container.querySelector("#ws-admin-btn").onclick = () => {
      state.adminWorkspace = "admin";
      state.adminTab = "coverage";
      renderAdminPage(container, state);
    };
  }

  container.querySelectorAll("[data-admtab]").forEach((b) => {
    b.onclick = () => {
      state.adminTab = b.dataset.admtab;
      renderAdminPage(container, state);
    };
  });

  const body = container.querySelector("#admin-tab-body");

  if (activeTab === "posts") {
    const statusQ = state.adminPostStatusFilter || "";
    const postsRes = await apiFetch(statusQ ? `/api/admin/posts?status=${encodeURIComponent(statusQ)}` : "/api/admin/posts");
    body.innerHTML = `
      <div class="card mb-3 flex-between flex-wrap">
        <strong class="text-sm">Post Verification Queue (${postsRes.posts.length})</strong>
        <select class="select select-compact" id="adm-post-status-filter" aria-label="Filter posts by verification status">
          <option value="" ${!statusQ ? "selected" : ""}>All Statuses</option>
          <option value="community_submitted" ${statusQ === "community_submitted" ? "selected" : ""}>Pending Verification</option>
          <option value="under_review" ${statusQ === "under_review" ? "selected" : ""}>Under Review</option>
          <option value="verified" ${statusQ === "verified" ? "selected" : ""}>Verified</option>
          <option value="disputed" ${statusQ === "disputed" ? "selected" : ""}>Disputed</option>
          <option value="corrected" ${statusQ === "corrected" ? "selected" : ""}>Corrected</option>
          <option value="false_misleading" ${statusQ === "false_misleading" ? "selected" : ""}>False / Misleading</option>
        </select>
      </div>
      ${postsRes.posts.map((p) => `
        <div class="card mb-2">
          <div class="flex-between flex-wrap mb-1">
            <div>
              <strong>${esc(p.caption)}</strong>
              <div class="text-xs text-muted">
                ${p.is_anonymous ? `Anonymous (Audit: @${esc(p.author.mod_attributed_username || "hidden")})` : `@${esc(p.author.username)}`}
                &middot; ${esc(p.location.label)} &middot; ${esc(p.category.name)}
              </div>
            </div>
            ${verificationBadgeHtml(p.verification_status)}
          </div>
          <div class="flex gap-2 flex-wrap mt-2">
            <input class="input" style="flex:1;min-width:190px;padding:0.3rem 0.55rem;font-size:0.8rem;" placeholder="Optional moderator notes sent to author..." data-post-notes="${esc(p.id)}" />
            <button class="btn btn-teal btn-xs" data-adm-verify="${esc(p.id)}" data-st="verified">Verify</button>
            <button class="btn btn-outline btn-xs" data-adm-verify="${esc(p.id)}" data-st="under_review">Under Review</button>
            <button class="btn btn-outline btn-xs" data-adm-verify="${esc(p.id)}" data-st="disputed">Disputed</button>
            <button class="btn btn-outline btn-xs" data-adm-verify="${esc(p.id)}" data-st="corrected">Corrected</button>
            <button class="btn btn-danger btn-xs" data-adm-verify="${esc(p.id)}" data-st="false_misleading">False / Misleading</button>
            <button class="btn btn-outline btn-xs" data-adm-verify="${esc(p.id)}" data-st="community_submitted">Pending Verification</button>
            <button class="btn ${p.is_breaking ? "btn-danger" : "btn-outline"} btn-xs" data-adm-breaking="${esc(p.id)}" data-val="${p.is_breaking ? "0" : "1"}">${p.is_breaking ? "Unset Breaking" : "Breaking"}</button>
            <button class="btn btn-outline btn-xs" data-adm-sens="${esc(p.id)}" data-val="${p.is_sensitive ? "0" : "1"}">${p.is_sensitive ? "Unblur" : "Blur Sensitive"}</button>
            <button class="btn btn-danger btn-xs" data-adm-remove="${esc(p.id)}" data-val="${p.visibility === "removed" ? "0" : "1"}">${p.visibility === "removed" ? "Restore" : "Remove"}</button>
          </div>
        </div>
      `).join("") || `<div class="card text-sm text-muted">No posts match this filter.</div>`}
    `;

    body.querySelector("#adm-post-status-filter").onchange = (ev) => {
      state.adminPostStatusFilter = ev.target.value;
      renderAdminPage(container, state);
    };
    body.querySelectorAll("[data-adm-verify]").forEach((b) => {
      b.onclick = async () => {
        const pid = b.dataset.admVerify;
        const notesEl = body.querySelector(`[data-post-notes="${pid}"]`);
        const notes = notesEl ? notesEl.value.trim() : "";
        await apiFetch(`/api/admin/posts/${pid}/verify`, { method: "POST", body: { verification_status: b.dataset.st, notes } });
        showToast(`Status updated to ${verificationLabelText(b.dataset.st)}`, "success");
        renderAdminPage(container, state);
      };
    });
    body.querySelectorAll("[data-adm-breaking]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/posts/${b.dataset.admBreaking}/breaking`, { method: "POST", body: { is_breaking: b.dataset.val === "1" } });
        renderAdminPage(container, state);
      };
    });
    body.querySelectorAll("[data-adm-sens]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/posts/${b.dataset.admSens}/sensitive`, { method: "POST", body: { is_sensitive: b.dataset.val === "1" } });
        renderAdminPage(container, state);
      };
    });
    body.querySelectorAll("[data-adm-remove]").forEach((b) => {
      b.onclick = async () => {
        const pid = b.dataset.admRemove;
        const notesEl = body.querySelector(`[data-post-notes="${pid}"]`);
        const reason = notesEl ? notesEl.value.trim() : "";
        await apiFetch(`/api/admin/posts/${pid}/remove`, { method: "POST", body: { removed: b.dataset.val === "1", reason } });
        renderAdminPage(container, state);
      };
    });
  } else if (activeTab === "evidence") {
    const evRes = await apiFetch("/api/admin/evidence");
    body.innerHTML = evRes.evidence.length ? evRes.evidence.map((e) => `
      <div class="card mb-2">
        <div class="flex-between flex-wrap">
          <div>
            <span class="badge">${esc((e.record_type || "evidence").toUpperCase())}</span>
            <span class="badge badge-${e.status === "pending" ? "under_review" : "verified"}">${esc(e.status)}</span>
            <strong class="text-sm">${esc(e.post_caption)}</strong>
            <div class="text-xs text-muted mt-1">By @${esc(e.submitter_username)}</div>
            <p class="text-sm mt-1 mb-0">${esc(e.evidence_text)}</p>
          </div>
          <div class="flex gap-2">
            <button class="btn btn-teal btn-xs" data-ev-rev="${esc(e.id)}" data-st="accepted">Accept</button>
            <button class="btn btn-outline btn-xs" data-ev-rev="${esc(e.id)}" data-st="rejected">Reject</button>
          </div>
        </div>
      </div>
    `).join("") : `<div class="card text-sm text-muted">No evidence or correction submissions yet.</div>`;
    body.querySelectorAll("[data-ev-rev]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/evidence/${b.dataset.evRev}/review`, { method: "POST", body: { status: b.dataset.st } });
        renderAdminPage(container, state);
      };
    });
  } else if (activeTab === "ecosystem") {
    const ecoRes = await apiFetch("/api/admin/ecosystem");
    const evtBadge = (st) => {
      if (st === "approved") return "verified";
      if (st === "rejected" || st === "removed") return "disputed";
      if (st === "changes_requested") return "community_submitted";
      return "under_review";
    };
    body.innerHTML = `
      <div class="card mb-3">
        <h3 style="margin:0 0 0.65rem;font-size:1rem;">Event Moderation Queue (${ecoRes.events.length})</h3>
        ${ecoRes.events.map((ev) => `
          <div class="comment-item">
            <div class="flex-between flex-wrap mb-1">
              <div>
                <strong>${esc(ev.title)}</strong>
                <span class="badge badge-${evtBadge(ev.moderation_status)}">${esc((ev.moderation_status || "pending").replace("_", " "))}</span>
                <div class="text-xs text-muted">By @${esc(ev.organizer_username || "user")} &middot; ${esc(ev.location_name)} &middot; ${new Date(ev.starts_at).toLocaleString()}</div>
              </div>
            </div>
            ${ev.description ? `<p class="text-xs text-secondary mt-1 mb-1">${esc(ev.description.slice(0, 180))}</p>` : ""}
            ${ev.moderation_notes ? `<div class="text-xs mb-1" style="color:var(--brand-violet);">Moderator note: ${esc(ev.moderation_notes)}</div>` : ""}
            <div class="flex gap-2 flex-wrap mt-1">
              <input class="input" style="flex:1;min-width:180px;padding:0.3rem 0.55rem;font-size:0.8rem;" placeholder="Optional moderator notes / requested changes..." data-evt-notes="${esc(ev.id)}" value="${esc(ev.moderation_notes || "")}" />
              <button class="btn btn-teal btn-xs" data-evt-mod="${esc(ev.id)}" data-st="approved">Approve</button>
              <button class="btn btn-outline btn-xs" data-evt-mod="${esc(ev.id)}" data-st="changes_requested">Request Changes</button>
              <button class="btn btn-outline btn-xs" data-evt-mod="${esc(ev.id)}" data-st="rejected">Reject</button>
              <button class="btn btn-danger btn-xs" data-evt-mod="${esc(ev.id)}" data-st="removed">Remove</button>
            </div>
          </div>
        `).join("") || `<span class="text-xs text-muted">No events submitted yet.</span>`}
      </div>
      <div class="grid-2">
        <div class="card">
          <h3 style="margin:0 0 0.65rem;font-size:1rem;">Live Stories (${ecoRes.stories.length})</h3>
          ${ecoRes.stories.map((st) => `
            <div class="flex-between mb-2">
              <div class="text-sm"><strong>${esc(st.title)}</strong><div class="text-xs text-muted">${esc(st.location_name)} &middot; ${esc(st.status)}</div></div>
              <div class="flex gap-1">
                <button class="btn btn-outline btn-xs" data-eco-act="story" data-id="${esc(st.id)}" data-body='{"status":"resolved"}'>Resolve</button>
                <button class="btn btn-danger btn-xs" data-eco-act="story" data-id="${esc(st.id)}" data-body='{"is_removed":true}'>Remove</button>
              </div>
            </div>
          `).join("") || `<span class="text-xs text-muted">None.</span>`}
        </div>
        <div class="card">
          <h3 style="margin:0 0 0.65rem;font-size:1rem;">Civic Watch Issues (${ecoRes.civic_issues.length})</h3>
          ${ecoRes.civic_issues.map((c) => `
            <div class="flex-between mb-2">
              <span class="text-xs">Civic: <strong>${esc(c.title)}</strong> (${esc(c.status)})</span>
              <a href="#civic/${esc(c.id)}" class="btn btn-outline btn-xs">Manage</a>
            </div>
          `).join("") || `<span class="text-xs text-muted">None.</span>`}
        </div>
      </div>
    `;
    body.querySelectorAll("[data-evt-mod]").forEach((b) => {
      b.onclick = async () => {
        const eid = b.dataset.evtMod;
        const notesInput = body.querySelector(`[data-evt-notes="${eid}"]`);
        const moderation_notes = notesInput ? notesInput.value.trim() : "";
        try {
          await apiFetch(`/api/admin/events/${eid}/moderate`, {
            method: "POST",
            body: { moderation_status: b.dataset.st, moderation_notes },
          });
          showToast(`Event marked ${b.dataset.st.replace("_", " ")}`, "success");
          renderAdminPage(container, state);
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    });
    body.querySelectorAll("[data-eco-act]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/ecosystem/${b.dataset.ecoAct}/${b.dataset.id}`, { method: "POST", body: JSON.parse(b.dataset.body) });
        renderAdminPage(container, state);
      };
    });
  } else if (activeTab === "appeals") {
    const ecoRes = await apiFetch("/api/admin/ecosystem");
    body.innerHTML = `
      <div class="card">
        <h3 style="margin:0 0 0.65rem;font-size:1rem;">Appeals Review Queue (${ecoRes.appeals.length})</h3>
        ${ecoRes.appeals.length ? ecoRes.appeals.map((a) => `
          <div class="comment-item">
            <div class="flex-between flex-wrap mb-1">
              <div>
                <span class="badge">${esc(a.target_type.replace("_", " "))}</span>
                <strong class="text-sm">@${esc(a.username)}</strong>
                <span class="text-xs text-muted">&middot; Target: ${esc(a.target_id)}</span>
              </div>
              <span class="badge badge-${a.status === "approved" ? "verified" : a.status === "rejected" ? "disputed" : "under_review"}">${esc(a.status.toUpperCase())}</span>
            </div>
            <p class="text-sm mt-1 mb-1">${esc(a.reason)}</p>
            ${a.reviewer_notes ? `<div class="text-xs mb-1" style="color:var(--brand-violet);">Previous notes: ${esc(a.reviewer_notes)}</div>` : ""}
            <div class="flex gap-2 flex-wrap mt-1">
              <input class="input" style="flex:1;min-width:190px;padding:0.3rem 0.55rem;font-size:0.8rem;" placeholder="Optional reviewer notes for appellant..." data-appeal-notes="${esc(a.id)}" value="${esc(a.reviewer_notes || "")}" />
              <button class="btn btn-teal btn-xs" data-app-rev="${esc(a.id)}" data-st="approved">Approve Appeal</button>
              <button class="btn btn-danger btn-xs" data-app-rev="${esc(a.id)}" data-st="rejected">Reject Appeal</button>
            </div>
          </div>
        `).join("") : `<p class="text-sm text-muted">No moderation appeals submitted yet.</p>`}
      </div>
    `;
    body.querySelectorAll("[data-app-rev]").forEach((b) => {
      b.onclick = async () => {
        const aid = b.dataset.appRev;
        const notesEl = body.querySelector(`[data-appeal-notes="${aid}"]`);
        const reviewer_notes = notesEl ? notesEl.value.trim() : "";
        await apiFetch(`/api/admin/ecosystem/appeal/${aid}`, {
          method: "POST",
          body: { status: b.dataset.st, reviewer_notes },
        });
        showToast(`Appeal ${b.dataset.st}. Appellant notified.`, "success");
        renderAdminPage(container, state);
      };
    });
  } else if (activeTab === "reports") {
    const reportsRes = await apiFetch("/api/admin/reports");
    body.innerHTML = reportsRes.reports.length ? reportsRes.reports.map((r) => `
      <div class="card mb-2">
        <div class="flex-between flex-wrap">
          <div>
            <span class="badge">${esc(r.target_type)}</span>
            <strong>${esc(r.reason)}</strong>
            <span class="badge badge-${r.status === "pending" ? "under_review" : "verified"}">${esc(r.status)}</span>
            <div class="text-xs text-muted mt-1">Reported by @${esc(r.reporter_username)} &middot; Target ID: ${esc(r.target_id)}</div>
            <p class="text-sm mt-1 mb-0">${esc(r.details)}</p>
          </div>
          <div class="flex gap-2">
            <button class="btn btn-teal btn-xs" data-rep-act="${esc(r.id)}" data-st="resolved">Resolve</button>
            <button class="btn btn-outline btn-xs" data-rep-act="${esc(r.id)}" data-st="dismissed">Dismiss</button>
          </div>
        </div>
      </div>
    `).join("") : `<div class="card text-sm text-muted">No reports in queue.</div>`;
    body.querySelectorAll("[data-rep-act]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/reports/${b.dataset.repAct}/review`, { method: "POST", body: { status: b.dataset.st } });
        renderAdminPage(container, state);
      };
    });
  } else if (activeTab === "settings" && isAdmin) {
    const setRes = await apiFetch("/api/admin/settings");
    const cfg = setRes.settings || {};
    body.innerHTML = `
      <div class="grid-2 mb-3">
        <div class="card">
          <h3 style="margin:0 0 0.6rem;font-size:1rem;">Most Active Locations</h3>
          ${an.top_locations.map((l) => `<div class="flex-between text-sm mb-1"><span>${esc(l.name)}</span><strong>${l.posts_count} posts</strong></div>`).join("")}
        </div>
        <div class="card">
          <h3 style="margin:0 0 0.6rem;font-size:1rem;">Most Active Categories</h3>
          ${an.top_categories.map((c) => `<div class="flex-between text-sm mb-1"><span>${esc(c.name)}</span><strong>${c.posts_count} posts</strong></div>`).join("")}
        </div>
      </div>
      <div class="card">
        <h3 style="margin:0 0 0.75rem;font-size:1rem;">Language &amp; AI Feature Configuration</h3>
        <form id="adm-settings-form">
          <label class="flex-center text-sm mb-2"><input type="checkbox" name="ai_enabled" ${cfg.ai_enabled === "1" ? "checked" : ""} /> Enable AI News Summaries &amp; Context Assistant</label>
          <label class="flex-center text-sm mb-2"><input type="checkbox" name="ai_auto_suggest_category" ${cfg.ai_auto_suggest_category === "1" ? "checked" : ""} /> Enable AI Category Suggestions</label>
          <label class="flex-center text-sm mb-2"><input type="checkbox" name="ai_duplicate_detection" ${cfg.ai_duplicate_detection === "1" ? "checked" : ""} /> Enable Duplicate Report Detection</label>
          <div class="form-group mt-2"><label class="form-label">Supported Languages (comma-separated)</label><input class="input" name="supported_languages" value="${esc(cfg.supported_languages || "en,hi,mr")}" /></div>
          <button class="btn btn-primary btn-sm" type="submit">Save Platform Settings</button>
        </form>
      </div>
    `;
    body.querySelector("#adm-settings-form").onsubmit = async (ev) => {
      ev.preventDefault();
      const fd = new FormData(ev.target);
      await apiFetch("/api/admin/settings", {
        method: "PUT",
        body: {
          settings: {
            ai_enabled: fd.get("ai_enabled") === "on" ? "1" : "0",
            ai_auto_suggest_category: fd.get("ai_auto_suggest_category") === "on" ? "1" : "0",
            ai_duplicate_detection: fd.get("ai_duplicate_detection") === "on" ? "1" : "0",
            supported_languages: fd.get("supported_languages"),
          },
        },
      });
      showToast("Platform settings saved!", "success");
    };
  } else if (activeTab === "users" && isAdmin) {
    const usersRes = await apiFetch("/api/admin/users");
    body.innerHTML = `
      <div class="card table-wrap">
        <table class="data-table">
          <thead><tr><th>User</th><th>Role</th><th>Status</th><th>Posts</th><th>Actions</th></tr></thead>
          <tbody>
            ${usersRes.users.map((u) => `
              <tr>
                <td><strong>${esc(u.display_name)}</strong><br><span class="text-xs text-muted">@${esc(u.username)} &middot; ${esc(u.email)}</span></td>
                <td>
                  <select class="select select-compact" data-u-role="${esc(u.id)}" aria-label="Role for ${esc(u.username)}">
                    <option value="user" ${u.role === "user" ? "selected" : ""}>user</option>
                    <option value="moderator" ${u.role === "moderator" ? "selected" : ""}>moderator</option>
                    <option value="admin" ${u.role === "admin" ? "selected" : ""}>admin</option>
                  </select>
                </td>
                <td>${u.is_banned ? "Banned" : u.is_suspended ? "Suspended" : "Active"} ${u.is_verified_badge ? "&middot; Verified" : ""}</td>
                <td>${u.posts_count}</td>
                <td>
                  <div class="flex gap-2 flex-wrap">
                    <button class="btn btn-outline btn-xs" data-u-susp="${esc(u.id)}" data-val="${u.is_suspended ? "0" : "1"}">${u.is_suspended ? "Unsuspend" : "Suspend"}</button>
                    <button class="btn btn-outline btn-xs" data-u-badge="${esc(u.id)}" data-val="${u.is_verified_badge ? "0" : "1"}">${u.is_verified_badge ? "Revoke Verified" : "Verify Account"}</button>
                    <button class="btn btn-teal btn-xs" data-u-repbadge="${esc(u.id)}" data-u-name="${esc(u.username)}">Grant Reporter Badge</button>
                    <button class="btn btn-danger btn-xs" data-u-ban="${esc(u.id)}" data-val="${u.is_banned ? "0" : "1"}">${u.is_banned ? "Unban" : "Ban"}</button>
                  </div>
                </td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    `;
    body.querySelectorAll("[data-u-role]").forEach((sel) => {
      sel.onchange = async () => {
        try {
          await apiFetch(`/api/admin/users/${sel.dataset.uRole}/role`, { method: "POST", body: { role: sel.value } });
          showToast(`Updated role to ${sel.value}`, "success");
          renderAdminPage(container, state);
        } catch (err) {
          showToast(err.message, "error");
          renderAdminPage(container, state);
        }
      };
    });
    body.querySelectorAll("[data-u-susp]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/users/${b.dataset.uSusp}/suspend`, { method: "POST", body: { suspended: b.dataset.val === "1" } });
        renderAdminPage(container, state);
      };
    });
    body.querySelectorAll("[data-u-badge]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/users/${b.dataset.uBadge}/badge`, { method: "POST", body: { verified_badge: b.dataset.val === "1" } });
        renderAdminPage(container, state);
      };
    });
    body.querySelectorAll("[data-u-repbadge]").forEach((b) => {
      b.onclick = () => {
        const targetId = b.dataset.uRepbadge;
        const targetUsername = b.dataset.uName || "contributor";
        const modal = openModal(`
          <div class="flex-between mb-3">
            <h3 id="repbadge-modal-title" style="margin:0;">Manage Reporter Badge</h3>
            <button type="button" class="btn btn-ghost btn-sm" id="repbadge-close-btn" aria-label="Close badge dialog">Close</button>
          </div>
          <p class="text-xs text-muted mb-3">Update reporter badge for <strong>@${esc(targetUsername)}</strong>.</p>
          <form id="admin-repbadge-form">
            <div class="form-group">
              <label class="form-label" for="repbadge-code">Badge</label>
              <select class="select" id="repbadge-code" name="badge_code">
                <option value="trusted_contributor" selected>Trusted Contributor</option>
                <option value="community_reporter">Community Reporter</option>
                <option value="local_contributor">Local Contributor</option>
                <option value="verified_journalist">Verified Journalist</option>
              </select>
            </div>
            <div class="form-group">
              <label class="form-label" for="repbadge-action">Action</label>
              <select class="select" id="repbadge-action" name="action">
                <option value="grant" selected>Grant / Activate</option>
                <option value="revoke">Revoke</option>
              </select>
            </div>
            <div class="form-group">
              <label class="form-label" for="repbadge-reason">Reason</label>
              <input class="input" id="repbadge-reason" name="reason" maxlength="200" value="Awarded by administrator" />
            </div>
            <div class="flex gap-2">
              <button class="btn btn-primary" type="submit">Save Badge</button>
              <button class="btn btn-outline" type="button" id="repbadge-cancel-btn">Cancel</button>
            </div>
          </form>
        `);
        if (!modal) return;
        modal.querySelector("#repbadge-close-btn").onclick = closeModal;
        modal.querySelector("#repbadge-cancel-btn").onclick = closeModal;
        modal.querySelector("#admin-repbadge-form").onsubmit = async (ev) => {
          ev.preventDefault();
          const submitBtn = modal.querySelector('button[type="submit"]');
          if (submitBtn) submitBtn.disabled = true;
          const fd = new FormData(ev.target);
          const grant = fd.get("action") !== "revoke";
          try {
            await apiFetch(`/api/admin/users/${targetId}/badges`, {
              method: "POST",
              body: {
                badge_code: String(fd.get("badge_code") || "trusted_contributor").trim(),
                grant,
                reason: String(fd.get("reason") || "").trim(),
              },
            });
            closeModal();
            showToast(grant ? "Reporter badge granted!" : "Reporter badge revoked.", "success");
            renderAdminPage(container, state);
          } catch (err) {
            if (submitBtn) submitBtn.disabled = false;
            showToast(err.message, "error");
          }
        };
      };
    });
    body.querySelectorAll("[data-u-ban]").forEach((b) => {
      b.onclick = async () => {
        await apiFetch(`/api/admin/users/${b.dataset.uBan}/ban`, { method: "POST", body: { banned: b.dataset.val === "1" } });
        renderAdminPage(container, state);
      };
    });
  } else if (activeTab === "coverage" && isAdmin) {
    const [catsRes, locsRes] = await Promise.all([apiFetch("/api/categories"), apiFetch("/api/locations")]);
    state.categories = catsRes.categories;
    state.locations = locsRes.locations;
    const { pillars, collectDescendants } = splitCategoryHierarchy(state.categories);

    body.innerHTML = `
      <div class="grid-2 mb-3">
        <div class="card">
          <h3 style="margin:0 0 0.75rem;font-size:1rem;">Add Coverage Location</h3>
          <form id="add-loc-form">
            <div class="form-group"><label class="form-label">Location Name</label><input class="input" name="name" required placeholder="e.g., Kelve Beach" /></div>
            <div class="grid-2">
              <div class="form-group"><label class="form-label">District</label><input class="input" name="district" value="Palghar" /></div>
              <div class="form-group"><label class="form-label">State</label><input class="input" name="state" value="Maharashtra" /></div>
            </div>
            <div class="grid-2">
              <div class="form-group"><label class="form-label">Country</label><input class="input" name="country" value="India" /></div>
              <div class="form-group"><label class="form-label">Type</label><select class="select" name="area_type"><option value="town">Town</option><option value="city">City</option><option value="area">Area</option><option value="taluka">Taluka</option></select></div>
            </div>
            <label class="flex-center text-sm mb-3"><input type="checkbox" name="is_primary_coverage" checked /> Priority Primary Coverage</label>
            <button class="btn btn-primary" type="submit">Add Location</button>
          </form>
        </div>

        <div class="card">
          <h3 style="margin:0 0 0.75rem;font-size:1rem;">Add Category / Subcategory</h3>
          <form id="add-cat-form">
            <div class="form-group">
              <label class="form-label">Parent Pillar / Category</label>
              <select class="select" name="parent_id">
                <option value="">Top-Level Pillar</option>
                ${state.categories.map((c) => `<option value="${esc(c.id)}" ${c.id === "cat-pillar-civic-issues" ? "selected" : ""}>${c.parent_id ? "↳ " : ""}${esc(c.name)}</option>`).join("")}
              </select>
            </div>
            <div class="form-group"><label class="form-label">Category Name</label><input class="input" name="name" required placeholder="e.g., Environment &amp; Heritage" /></div>
            <div class="form-group"><label class="form-label">Description</label><textarea class="textarea" name="description"></textarea></div>
            <div class="form-group"><label class="form-label">Accent Color</label><input class="input" type="color" name="color" value="#0d9488" /></div>
            <label class="flex-center text-sm mb-3"><input type="checkbox" name="allow_anonymous" /> Allow Anonymous Reporting</label>
            <button class="btn btn-teal" type="submit">Add Category</button>
          </form>
        </div>
      </div>

      <div class="card">
        <h3 style="margin:0 0 0.75rem;font-size:1rem;">Category Hierarchy (${state.categories.length})</h3>
        ${pillars.map((p) => {
          const kids = collectDescendants(p.id);
          return `
            <div class="comment-item">
              <div class="flex-between">
                <div><span class="badge" style="background:${esc(p.color)}20;color:${esc(p.color)};">PILLAR</span> <strong>${esc(p.name)}</strong> <span class="text-xs text-muted">(${esc(p.id)})</span></div>
                <button class="btn btn-ghost btn-xs" data-edit-cat="${esc(p.id)}">Edit</button>
              </div>
              ${kids.map((k) => `
                <div class="flex-between mt-1" style="padding-left:${(k.depth + 1) * 1}rem;">
                  <span class="text-sm">&rdsh; ${esc(k.name)} <span class="text-xs text-muted">(${esc(k.id)}${k.allow_anonymous ? " &middot; Anon eligible" : ""})</span></span>
                  <div class="flex-center gap-2">
                    <span class="text-xs text-muted">${k.posts_count} posts</span>
                    <button class="btn btn-ghost btn-xs" data-edit-cat="${esc(k.id)}">Edit</button>
                  </div>
                </div>
              `).join("")}
            </div>
          `;
        }).join("")}
      </div>
    `;
    body.querySelectorAll("[data-edit-cat]").forEach((btn) => {
      btn.onclick = () => {
        const cat = state.categories.find((c) => c.id === btn.dataset.editCat);
        if (!cat) return;
        const m = openModal(`
          <div class="flex-between mb-3"><strong>Edit Category</strong><button type="button" class="btn btn-ghost btn-sm" id="ec-close">Close</button></div>
          <form id="ec-form">
            <div class="form-group"><label class="form-label">Name</label><input class="input" name="name" value="${esc(cat.name)}" required maxlength="80" /></div>
            <div class="form-group">
              <label class="form-label">Parent Pillar / Category</label>
              <select class="select" name="parent_id">
                <option value="" ${!cat.parent_id ? "selected" : ""}>Top-Level Pillar</option>
                ${state.categories.filter((c) => c.id !== cat.id).map((c) => `<option value="${esc(c.id)}" ${c.id === cat.parent_id ? "selected" : ""}>${esc(c.name)}</option>`).join("")}
              </select>
            </div>
            <div class="form-group"><label class="form-label">Description</label><textarea class="textarea" name="description">${esc(cat.description || "")}</textarea></div>
            <div class="form-group"><label class="form-label">Color</label><input class="input" type="color" name="color" value="${esc(cat.color || "#2563eb")}" /></div>
            <label class="flex-center text-sm mb-2"><input type="checkbox" name="allow_anonymous" ${cat.allow_anonymous ? "checked" : ""} /> Allow Anonymous Reporting</label>
            <label class="flex-center text-sm mb-3"><input type="checkbox" name="is_active" ${cat.is_active !== 0 ? "checked" : ""} /> Active</label>
            <button class="btn btn-primary" type="submit">Save Category</button>
          </form>
        `);
        m.querySelector("#ec-close").onclick = closeModal;
        m.querySelector("#ec-form").onsubmit = async (ev) => {
          ev.preventDefault();
          const fd = new FormData(ev.target);
          try {
            await apiFetch(`/api/admin/categories/${cat.id}`, {
              method: "PUT",
              body: {
                name: fd.get("name"),
                parent_id: fd.get("parent_id") || null,
                description: fd.get("description"),
                color: fd.get("color"),
                allow_anonymous: fd.get("allow_anonymous") === "on",
                is_active: fd.get("is_active") === "on",
              },
            });
            closeModal();
            showToast("Category updated!", "success");
            renderAdminPage(container, state);
          } catch (err) {
            showToast(err.message, "error");
          }
        };
      };
    });
    body.querySelector("#add-loc-form").onsubmit = async (ev) => {
      ev.preventDefault();
      const fd = new FormData(ev.target);
      await apiFetch("/api/admin/locations", {
        method: "POST",
        body: {
          name: fd.get("name"),
          district: fd.get("district"),
          state: fd.get("state"),
          country: fd.get("country"),
          area_type: fd.get("area_type"),
          is_primary_coverage: fd.get("is_primary_coverage") === "on",
        },
      });
      showToast("Location added!", "success");
      renderAdminPage(container, state);
    };
    body.querySelector("#add-cat-form").onsubmit = async (ev) => {
      ev.preventDefault();
      const fd = new FormData(ev.target);
      try {
        await apiFetch("/api/admin/categories", {
          method: "POST",
          body: {
            parent_id: fd.get("parent_id") || null,
            name: fd.get("name"),
            description: fd.get("description"),
            color: fd.get("color"),
            allow_anonymous: fd.get("allow_anonymous") === "on",
          },
        });
        showToast("Category added!", "success");
        renderAdminPage(container, state);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  } else if (activeTab === "backups" && isAdmin) {
    const bkRes = await apiFetch("/api/admin/backups");
    const bh = bkRes.health || {};
    const lastBackupAt = bh.last_success_at || bh.last_attempt_at || bh.latest_backup_at || "";
    body.innerHTML = `
      <div class="card mb-3">
        <div class="flex-between flex-wrap mb-2">
          <div>
            <h3 style="margin:0;font-size:1rem;">Database Backups (${bh.backups_count || 0})</h3>
            <div class="text-xs text-muted">Status: <strong>${esc(bh.health || "unknown")}</strong> &middot; Last backup: ${lastBackupAt ? timeAgo(lastBackupAt) : "None yet"}</div>
          </div>
          <button class="btn btn-primary btn-sm" id="adm-create-backup-btn">+ Create Backup Now</button>
        </div>
        ${(bkRes.backups || []).slice(0, 8).map((b) => {
          const backupTs = b.modified_at || b.created_at || "";
          return `
          <div class="flex-between text-xs comment-item">
            <span><strong>${esc(b.filename)}</strong></span>
            <span class="text-muted">${(Number(b.size_bytes || 0) / 1024).toFixed(1)} KB${backupTs ? ` &middot; ${esc(backupTs)}` : ""}</span>
          </div>
        `;
        }).join("") || `<div class="text-xs text-muted">No backups recorded yet.</div>`}
      </div>

      <div class="card">
        <h3 style="margin:0 0 0.65rem;font-size:1rem;">Recent Moderation Audit Log</h3>
        ${overview.recent_actions.length ? overview.recent_actions.map((a) => `
          <div class="comment-item">
            <div class="flex-between text-xs text-muted">
              <span>@${esc(a.moderator_username)} &middot; <strong>${esc(a.action)}</strong> on ${esc(a.target_type)} (${esc(a.target_id)})</span>
              <span>${timeAgo(a.created_at)}</span>
            </div>
            ${a.reason ? `<div class="text-sm mt-1">${esc(a.reason)}</div>` : ""}
          </div>
        `).join("") : `<p class="text-sm text-muted">No moderation actions logged yet.</p>`}
      </div>
    `;
    body.querySelector("#adm-create-backup-btn").onclick = async () => {
      try {
        const res = await apiFetch("/api/admin/backup", { method: "POST" });
        showToast(`Backup created: ${res.filename}`, "success");
        renderAdminPage(container, state);
      } catch (err) {
        showToast(err.message, "error");
      }
    };
  }
}
