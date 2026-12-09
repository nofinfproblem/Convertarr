// Convertarr v10: poll live status, update pill + Now Encoding,
// keep Dashboard and Needs Attention live without manual reloads.
(function () {
  function fmtMB(v) { return v == null ? "" : Number(v).toLocaleString(undefined, {maximumFractionDigits: 1}) + " MB"; }
  function fmtEta(total) {
    if (total == null || total <= 0) return "TBD";
    total = Math.round(total);
    var h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    return h > 0 ? h + ":" + pad(m) + ":" + pad(s) : m + ":" + pad(s);
  }
  // ETA countdown: the server sends eta_seconds each poll; between
  // polls a 1s ticker counts it down locally. "TBD" until HandBrake
  // reports an estimable ETA.
  var etaBase = null, etaAt = 0;
  function tickEta() {
    var el = document.getElementById("eta-countdown");
    if (!el) return;
    if (window.__encPaused) { el.textContent = "Paused"; return; }
    // Patch 15: a label ETA ("Building file" at 100%,
    // "checking…") holds — the ticker must never overwrite
    // it with TBD (the Dec 8 TBD/decoding flip).
    var label = el.getAttribute("data-label");
    if (label) { el.textContent = label; return; }
    if (etaBase == null) { el.textContent = "TBD"; return; }
    var remaining = etaBase - (Date.now() - etaAt) / 1000;
    el.textContent = remaining > 0 ? fmtEta(remaining) : "TBD";
  }
  setInterval(tickEta, 1000);

  // Patch 10: compliance progress-bar timer, mirroring the
  // encoder's pattern (Dec 2026). The server sends
  // elapsed_seconds/eta_seconds each poll; between polls a 1s
  // ticker counts elapsed up and remaining down locally.
  // Remaining stays "TBD" until a rate is estimable. Both reset
  // when the next check starts (the poll re-bases them).
  var compEtaBase = null, compElapsedBase = 0, compTimerAt = 0;
  function tickCompEta() {
    var el = document.getElementById("compliance-eta");
    if (!el) return;
    var dt = (Date.now() - compTimerAt) / 1000;
    var elapsed = compElapsedBase + dt;
    var remaining = compEtaBase == null ? null : compEtaBase - dt;
    el.textContent = "elapsed " + fmtEta(elapsed > 0 ? elapsed : 0.1) +
      " · remaining " + (remaining != null && remaining > 0 ? fmtEta(remaining) : "TBD");
  }
  setInterval(tickCompEta, 1000);

  function bindConfirms(root) {
    (root || document).querySelectorAll("form[data-confirm]").forEach(function (f) {
      if (f.__confirmBound) return;
      f.__confirmBound = true;
      f.addEventListener("submit", function (e) {
        if (!window.confirm(f.getAttribute("data-confirm"))) e.preventDefault();
      });
    });
  }
  function syncSelected() {
    var btn = document.getElementById("apply-selected-btn");
    if (!btn) return;
    var n = 0;
    document.querySelectorAll("input.attn-check").forEach(function (b) { if (b.checked) n++; });
    btn.textContent = "Apply Selected Fixes (" + n + ")";
    btn.disabled = n === 0;
  }
  function bindChecks(root) {
    (root || document).querySelectorAll("input.attn-check").forEach(function (b) {
      if (b.__checkBound) return;
      b.__checkBound = true;
      b.addEventListener("change", syncSelected);
    });
    syncSelected();
  }

  function poll() {
    fetch("/api/status", {headers: {"Accept": "application/json"}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (s) {
        if (!s) return;
        var pill = document.getElementById("status-pill");
        if (pill) {
          pill.textContent = "";
          var dot = document.createElement("span"); dot.className = "dot";
          pill.appendChild(dot);
          pill.appendChild(document.createTextNode(s.pill));
          pill.className = "pill " + (s.pill === "Encoding" ? "green" : s.pill === "Paused" ? "amber" : s.pill === "Stopped" ? "red" : "grey");
        }
        var badge = document.getElementById("attention-badge");
        if (badge) {
          badge.textContent = s.counts.needs_attention;
          badge.style.display = s.counts.needs_attention ? "" : "none";
        }
        // Now Encoding badge derives from the same state as the header pill.
        // Patch 7: a suspended encode reads Paused (amber), never Idle.
        var encBadge = document.getElementById("now-encoding-badge");
        var isPaused = s.pill === "Paused" || (s.now_encoding && s.now_encoding.paused);
        window.__encPaused = !!isPaused;
        var encPhase = (s.now_encoding && s.now_encoding.phase) || "";
        if (encBadge) {
          // Patch 8: Decoding/Placing are live phases, never Idle.
          encBadge.textContent = isPaused ? "Paused" : (encPhase || (s.now_encoding ? "Encoding" : "Idle"));
          encBadge.className = "pill " + (isPaused ? "amber" : (s.now_encoding ? "green" : "grey"));
        }
        // Dashboard attention card: keep count + preview rows live. The card
        // is server-rendered, so when the total moves, swap in a fresh card
        // from a re-fetched Dashboard (forms + CSRF stay correct).
        var attnCount = document.getElementById("attention-count");
        if (attnCount) {
          var shown = parseInt(attnCount.textContent, 10);
          if (!isNaN(shown) && shown !== s.counts.needs_attention && !window.__attnRefreshing) {
            window.__attnRefreshing = true;
            fetch("/", {headers: {"Accept": "text/html"}})
              .then(function (r) { return r.ok ? r.text() : null; })
              .then(function (htmlText) {
                if (!htmlText) return;
                var doc = new DOMParser().parseFromString(htmlText, "text/html");
                var fresh = doc.getElementById("attention-card");
                var current = document.getElementById("attention-card");
                if (fresh && current) {
                  current.replaceWith(fresh);
                  bindConfirms(fresh);
                }
              })
              .catch(function () { /* next poll retries */ })
              .finally(function () { window.__attnRefreshing = false; });
          }
        }
        // Needs Attention page: swap the whole card in place when the
        // total moves (encoder progress, closes from another tab), so
        // the page never shows stale rows until navigation.
        var mainCard = document.getElementById("attention-main-card");
        if (mainCard) {
          var shownMain = mainCard.getAttribute("data-total");
          var anyChecked = false;
          mainCard.querySelectorAll("input.attn-check").forEach(function (b) { if (b.checked) anyChecked = true; });
          if (shownMain !== null && parseInt(shownMain, 10) !== s.counts.needs_attention
              && !anyChecked && !window.__attnPageRefreshing) {
            window.__attnPageRefreshing = true;
            fetch("/attention", {headers: {"Accept": "text/html"}})
              .then(function (r) { return r.ok ? r.text() : null; })
              .then(function (htmlText) {
                if (!htmlText) return;
                var doc = new DOMParser().parseFromString(htmlText, "text/html");
                var fresh = doc.getElementById("attention-main-card");
                var current = document.getElementById("attention-main-card");
                if (fresh && current) {
                  current.replaceWith(fresh);
                  bindConfirms(fresh);
                  bindChecks(fresh);
                }
              })
              .catch(function () { /* next poll retries */ })
              .finally(function () { window.__attnPageRefreshing = false; });
          }
        }
        var enc = document.getElementById("now-encoding-body");
        if (enc && s.now_encoding) {
          var p = s.now_encoding.progress;
          // Patch 12: stale progress (frozen percent or stale
          // stamp >60s) reads as "checking…", never as a live
          // percent with a looping ETA (Dec 8 break).
          var staleSeconds = s.now_encoding.stale_seconds || null;
          var reportingDelayed = !!s.now_encoding.reporting_delayed;
          // Patch 13: percent unchanged but reporting alive
          // (fresh heartbeat) reads "encoding…", distinct
          // from reporting-dead "checking…".
          var percentStalled = !!s.now_encoding.percent_stalled;
          etaBase = (s.now_encoding.eta_seconds != null) ? s.now_encoding.eta_seconds : null;
          etaAt = Date.now();
          // Patch 14: the server holds the ETA counting down
          // between samples — only paused or reporting-dead
          // (stale stamp) drops it. Percent-unchanged with a
          // live heartbeat keeps the countdown.
          if (isPaused || staleSeconds) { etaBase = null; }
          enc.innerHTML = "";
          var row = document.createElement("div"); row.className = "row";
          var thumb = document.createElement("div"); thumb.className = "thumb";
          var kind = (s.now_encoding.arr_kind || "").toLowerCase();
          var itemId = s.now_encoding.series_id || s.now_encoding.movie_id;
          if ((kind === "sonarr" || kind === "radarr") && itemId) {
            var img = document.createElement("img");
            img.src = "/poster/" + kind + "/" + itemId;
            img.alt = ""; img.loading = "lazy";
            thumb.appendChild(img);
          } else {
            thumb.textContent = (s.now_encoding.name || "CV").replace(/[^A-Za-z ]/g, " ").split(/\s+/).filter(Boolean).slice(0, 2).map(function (w) { return w[0].toUpperCase(); }).join("") || "CV";
          }
          var main = document.createElement("div"); main.className = "row-main";
          var name = document.createElement("div"); name.className = "fname";
          name.textContent = s.now_encoding.name;
          var meta = document.createElement("div"); meta.className = "meta";
          meta.textContent = (p != null ? p.toFixed(1) + "% · " : "") + fmtMB(s.now_encoding.size_mb) + " · started " + (s.now_encoding.started_at || "");
          var etaSpan = document.createElement("span");
          etaSpan.className = "eta"; etaSpan.id = "eta-countdown";
          etaSpan.style.float = "right";
          etaSpan.textContent = isPaused ? "Paused" : (staleSeconds ? "checking…" : (encPhase || fmtEta(etaBase)));
          // Patch 15: labels hold through the 1s ticker.
          etaSpan.setAttribute("data-label",
            isPaused ? "Paused" : (staleSeconds ? "checking…" : (encPhase || "")));
          meta.appendChild(etaSpan);
          var barWrap = document.createElement("div"); barWrap.className = "progress";
          var bar = document.createElement("div"); bar.style.width = (p != null ? Math.min(100, p) : 0) + "%";
          barWrap.appendChild(bar);
          main.appendChild(name); main.appendChild(meta); main.appendChild(barWrap);
          if (reportingDelayed && !isPaused && !encPhase) {
            var dnote2 = document.createElement("div"); dnote2.className = "meta";
            dnote2.textContent = "Progress reporting delayed — the encode is still running (HandBrake is active). The percent will catch up.";
            main.appendChild(dnote2);
          } else if (staleSeconds && !isPaused && !encPhase) {
            var snote = document.createElement("div"); snote.className = "meta";
            snote.textContent = "No progress reported for " + Math.max(1, Math.floor(staleSeconds / 60)) + "m — checking… The stall watchdog kills and retries a hung encode automatically.";
            main.appendChild(snote);
          } else if (percentStalled && !isPaused && !encPhase) {
            var enote = document.createElement("div"); enote.className = "meta";
            enote.textContent = "Encoding — the percent updates as HandBrake reports.";
            main.appendChild(enote);
          } else if (isPaused) {
            var note = document.createElement("div"); note.className = "meta";
            note.textContent = "Paused — the encode is suspended in place. Resume continues it at this percent; nothing is lost.";
            main.appendChild(note);
          } else if (encPhase === "Building file") {
            // Patch 15: one stable note through decode check
            // and placement — "Building file", that's it.
            var dnote = document.createElement("div"); dnote.className = "meta";
            dnote.textContent = "Building file — the encode is done; Convertarr is verifying and placing the new file. The original is untouched until verification passes.";
            main.appendChild(dnote);
          }
          row.appendChild(thumb); row.appendChild(main);
          enc.appendChild(row);
        } else if (enc && !s.now_encoding) {
          etaBase = null;
          enc.innerHTML = "";
          var idle = document.createElement("div"); idle.className = "meta";
          idle.textContent = isPaused
            ? "Paused — the encoder is holding. Resume to continue; queued files wait in Up Next."
            : "Nothing is encoding right now. " + (s.encoder && s.encoder.running ? "The encoder is running and watching for new files." : "The encoder is stopped — start it from the header or the tray menu.");
          enc.appendChild(idle);
        }
        // Patch 7: Up Next refreshes live on the same poll — a file
        // joining the queue mid-encode appears within seconds, no
        // manual refresh (Dec 7 defect).
        var upBody = document.getElementById("up-next-body");
        if (upBody && s.up_next) {
          // Patch 11: the signature carries poster identity, so a
          // row first rendered before its series/movie resolved
          // re-renders with the poster once identity lands (Dec 8:
          // One Piece sat on initials in Up Next).
          var sig = s.up_next.map(function (u) {
            return u.path + "|" + (u.decided ? "1" : "0") + "|" +
              (u.arr_kind || "") + ":" + (u.series_id || u.movie_id || "");
          }).join(";") + "#" + (s.up_next_overflow || 0);
          if (upBody.getAttribute("data-sig") !== sig) {
            upBody.setAttribute("data-sig", sig);
            upBody.innerHTML = "";
            if (!s.up_next.length) {
              var empty = document.createElement("div"); empty.className = "row";
              var em = document.createElement("div"); em.className = "row-main";
              var emeta = document.createElement("div"); emeta.className = "meta";
              emeta.textContent = "Queue is empty.";
              em.appendChild(emeta); empty.appendChild(em); upBody.appendChild(empty);
            }
            s.up_next.forEach(function (u) {
              var row = document.createElement("div"); row.className = "row";
              var thumb = document.createElement("div"); thumb.className = "thumb";
              var kind = (u.arr_kind || "").toLowerCase();
              var itemId = u.series_id || u.movie_id;
              if ((kind === "sonarr" || kind === "radarr") && itemId) {
                var img = document.createElement("img");
                img.src = "/poster/" + kind + "/" + itemId;
                img.alt = ""; img.loading = "lazy";
                img.onerror = function () {
                  thumb.textContent = (u.name || "CV").replace(/[^A-Za-z ]/g, " ").split(/\s+/).filter(Boolean).slice(0, 2).map(function (w) { return w[0].toUpperCase(); }).join("") || "CV";
                };
                thumb.appendChild(img);
              } else {
                thumb.textContent = (u.name || "CV").replace(/[^A-Za-z ]/g, " ").split(/\s+/).filter(Boolean).slice(0, 2).map(function (w) { return w[0].toUpperCase(); }).join("") || "CV";
              }
              var main = document.createElement("div"); main.className = "row-main";
              var name = document.createElement("div"); name.className = "fname";
              name.textContent = u.name || "";
              if (u.requested) {
                var tag = document.createElement("span"); tag.className = "tag violet";
                tag.textContent = "Requested"; name.appendChild(document.createTextNode(" ")); name.appendChild(tag);
              }
              var meta = document.createElement("div"); meta.className = "meta";
              meta.textContent = (u.priority ? "Priority queue · " : "Standard queue · ") +
                (u.decided ? "Decision recorded · queued · " : "") + fmtMB(u.size_mb);
              main.appendChild(name); main.appendChild(meta);
              row.appendChild(thumb); row.appendChild(main);
              upBody.appendChild(row);
            });
            // Patch 7 amendment: Up Next shows up to 10; anything
            // beyond is named "+N more queued", never dropped.
            if (s.up_next_overflow) {
              var orow = document.createElement("div"); orow.className = "row";
              var omain = document.createElement("div"); omain.className = "row-main";
              var ometa = document.createElement("div"); ometa.className = "meta";
              ometa.textContent = "+" + s.up_next_overflow + " more queued";
              omain.appendChild(ometa); orow.appendChild(omain);
              upBody.appendChild(orow);
            }
          }
        }
        var snapLine = document.getElementById("queue-snapshot-line");
        if (snapLine && s.queue_snapshot) {
          snapLine.textContent = "Queue snapshot " + (s.queue_snapshot.updated_local || "") +
            " · " + s.queue_snapshot.count + " file(s)" +
            (s.queue_snapshot.overflow ? " · +" + s.queue_snapshot.overflow + " more queued" : "");
        }
        // Patch 9: Dashboard compliance progress bar (Dec 2026).
        // Between Now Encoding and Needs Attention; visible only
        // while a check runs; names the check; resets to zero when
        // the next check starts (check id or sequence change).
        var compCard = document.getElementById("compliance-progress-card");
        if (compCard && s.compliance) {
          var comp = s.compliance;
          if (!comp.running) {
            compEtaBase = null; compElapsedBase = 0;
            compCard.style.display = "none";
            compCard.setAttribute("data-check", "");
            compCard.setAttribute("data-sequence", "");
            compCard.innerHTML = "";
          } else {
            var newCheck = compCard.getAttribute("data-check") !== comp.running ||
              compCard.getAttribute("data-sequence") !== String(comp.sequence || "");
            if (newCheck || !document.getElementById("compliance-progress-bar")) {
              // (Re)build at zero so the reset is visible, then the
              // width below applies this poll's percent.
              compCard.innerHTML = "";
              var head = document.createElement("div"); head.className = "card-head";
              var h3 = document.createElement("h3");
              h3.textContent = (comp.run_all && comp.n)
                ? "Compliance check " + comp.n + " of " + (comp.total_checks || 8) + " running"
                : "Compliance check running";
              var pctPill = document.createElement("span");
              pctPill.className = "pill green"; pctPill.id = "compliance-progress-pct";
              pctPill.textContent = comp.indeterminate ? "…" : "0%";
              head.appendChild(h3); head.appendChild(pctPill);
              var body = document.createElement("div"); body.className = "card-body";
              var title = document.createElement("div"); title.className = "fname";
              title.id = "compliance-progress-title"; title.textContent = comp.title || comp.running;
              var barWrap = document.createElement("div"); barWrap.id = "compliance-progress-bar";
              var prog = document.createElement("div");
              prog.className = "progress" + (comp.indeterminate ? " indeterminate" : "");
              var fill = document.createElement("div"); fill.style.width = "0%";
              prog.appendChild(fill); barWrap.appendChild(prog);
              var meta = document.createElement("div"); meta.className = "meta";
              meta.id = "compliance-progress-meta";
              var why = document.createElement("div"); why.className = "meta";
              why.id = "compliance-progress-why";
              var paused = document.createElement("div"); paused.className = "meta";
              paused.id = "compliance-progress-paused";
              var note = document.createElement("div"); note.className = "meta";
              note.textContent = "Checks run in the background — encoding continues. The bar resets for each check and disappears when the run finishes.";
              body.appendChild(title); body.appendChild(barWrap);
              body.appendChild(meta); body.appendChild(why);
              body.appendChild(paused); body.appendChild(note);
              compCard.appendChild(head); compCard.appendChild(body);
              compCard.setAttribute("data-check", comp.running);
              compCard.setAttribute("data-sequence", String(comp.sequence || ""));
            }
            compCard.style.display = "";
            // Re-base the timer each poll; a new check arrives
            // with fresh elapsed/eta, so the timer resets with
            // the bar (Patch 10).
            compElapsedBase = comp.elapsed_seconds != null ? comp.elapsed_seconds
              : (comp.started_at ? Math.max(0, Date.now() / 1000 - comp.started_at) : 0);
            compEtaBase = comp.eta_seconds != null ? comp.eta_seconds : null;
            compTimerAt = Date.now();
            var fillEl = compCard.querySelector("#compliance-progress-bar .progress > div");
            var progEl = compCard.querySelector("#compliance-progress-bar .progress");
            var pctEl = document.getElementById("compliance-progress-pct");
            var metaEl = document.getElementById("compliance-progress-meta");
            var titleEl = document.getElementById("compliance-progress-title");
            if (titleEl) titleEl.textContent = comp.title || comp.running;
            // Patch 11: plain-language "what this check is looking
            // for" under the bar, plus the honest paused state
            // while probing yields to the encoder.
            var whyEl = document.getElementById("compliance-progress-why");
            if (whyEl) whyEl.textContent = comp.why ? "Looking for: " + comp.why : "";
            var pausedEl = document.getElementById("compliance-progress-paused");
            if (pausedEl) pausedEl.textContent = comp.paused
              ? "Paused — the encoder has priority right now; probing resumes when it is free." : "";
            if (comp.indeterminate) {
              if (progEl) progEl.className = "progress indeterminate";
              if (pctEl) pctEl.textContent = "…";
              if (metaEl) metaEl.textContent = (comp.title || comp.running) +
                " — working… this check does not report a file total, so the bar runs until it finishes.";
            } else {
              if (progEl) progEl.className = "progress";
              var pct = Math.min(100, comp.percent || 0);
              if (fillEl) fillEl.style.width = pct + "%";
              if (pctEl) pctEl.textContent = Math.round(pct) + "%";
              if (metaEl) metaEl.textContent = (comp.title || comp.running) + " — " +
                (comp.done || 0).toLocaleString() + " / " + (comp.total || 0).toLocaleString() +
                " checked" + (comp.current ? " · " + comp.current : "");
            }
            if (metaEl) {
              var etaSpan = document.createElement("span");
              etaSpan.className = "eta"; etaSpan.id = "compliance-eta";
              etaSpan.style.float = "right";
              metaEl.appendChild(etaSpan);
              tickCompEta();
            }
          }
        }
        // Patch 7: compliance progress + section refresh on completion.
        var compSection = document.getElementById("compliance-section");
        if (compSection && s.compliance) {
          var prog = s.compliance.progress || {};
          compSection.querySelectorAll("[data-compliance-progress]").forEach(function (el) {
            if (el.getAttribute("data-compliance-progress") === prog.check) {
              el.textContent = (prog.done || 0).toLocaleString() + " / " + (prog.total || 0).toLocaleString() +
                " checked" + (prog.current ? " · " + prog.current : "");
              var bar = el.parentNode ? el.parentNode.querySelector(".progress > div") : null;
              if (bar && prog.total) bar.style.width = Math.min(100, 100 * prog.done / prog.total) + "%";
            }
          });
          var wasRunning = compSection.getAttribute("data-running") || "";
          var nowRunning = s.compliance.running || "";
          if (wasRunning !== nowRunning && !window.__compRefreshing) {
            window.__compRefreshing = true;
            fetch("/config?section=Compliance", {headers: {"Accept": "text/html"}})
              .then(function (r) { return r.ok ? r.text() : null; })
              .then(function (htmlText) {
                if (!htmlText) return;
                var doc = new DOMParser().parseFromString(htmlText, "text/html");
                var fresh = doc.getElementById("compliance-section");
                var current = document.getElementById("compliance-section");
                if (fresh && current) { current.replaceWith(fresh); bindConfirms(fresh); }
              })
              .catch(function () { /* next poll retries */ })
              .finally(function () { window.__compRefreshing = false; });
          }
        }
      })
      .catch(function () { /* next poll retries */ });
  }
  // Live Logs tail: on the Logs page the three log panes refresh
  // on the same 5s cadence for every signed-in session — Demo
  // Mode viewers watch the same live tail as the admin (view-only
  // never means stale). A pane pinned to the bottom stays pinned;
  // a pane scrolled up to read history is left alone.
  function setLogText(el, lines) {
    if (!el) return;
    var text = (lines || []).join("\n");
    if (el.textContent === text) return;
    var pinned = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
    el.textContent = text;
    if (pinned) el.scrollTop = el.scrollHeight;
  }
  function pollLogs() {
    fetch("/api/logs", {headers: {"Accept": "application/json"}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        setLogText(document.getElementById("log-encoder"), d.encoder);
        setLogText(document.getElementById("log-handbrake"), d.handbrake);
        var actions = document.getElementById("log-actions");
        if (actions) {
          setLogText(actions, (d.actions && d.actions.length) ? d.actions : ["No app actions recorded yet."]);
        }
      })
      .catch(function () { /* next poll retries */ });
  }
  if (document.getElementById("status-pill")) {
    poll();
    setInterval(poll, 5000);
  }
  if (document.getElementById("log-encoder")) {
    pollLogs();
    setInterval(pollLogs, 5000);
  }
  bindConfirms(document);
  bindChecks(document);
  // Patch 15 (Dec 2026): mobile sidebar. Below the
  // breakpoint the sidebar hides off-canvas; the hamburger
  // slides it in as an overlay (scrim behind it), and a nav
  // tap, a scrim tap, or Escape closes it. On desktop the
  // hamburger is display:none and this binding is inert.
  var sidebarToggle = document.getElementById("sidebar-toggle");
  var sidebarEl = document.getElementById("app-sidebar");
  var sidebarScrim = document.getElementById("sidebar-scrim");
  function setSidebar(open) {
    if (!sidebarEl) return;
    sidebarEl.classList.toggle("open", open);
    if (sidebarScrim) sidebarScrim.classList.toggle("open", open);
    if (sidebarToggle) {
      sidebarToggle.setAttribute("aria-expanded", open ? "true" : "false");
      sidebarToggle.setAttribute("aria-label", open ? "Close navigation" : "Open navigation");
    }
  }
  if (sidebarToggle && sidebarEl) {
    sidebarToggle.addEventListener("click", function () {
      setSidebar(!sidebarEl.classList.contains("open"));
    });
    if (sidebarScrim) {
      sidebarScrim.addEventListener("click", function () { setSidebar(false); });
    }
    sidebarEl.querySelectorAll("a").forEach(function (a) {
      a.addEventListener("click", function () { setSidebar(false); });
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") setSidebar(false);
    });
  }
  // Config → Mode: "Convert only" reveals the Output Folder field.
  var modeSelect = document.getElementById("mode-select");
  var modeOutput = document.getElementById("mode-output-folder");
  var modeOutputInput = document.getElementById("mode-output-input");
  function syncMode() {
    if (!modeSelect || !modeOutput) return;
    var convertOnly = modeSelect.value === "Converted";
    modeOutput.style.display = convertOnly ? "" : "none";
    if (modeOutputInput) modeOutputInput.required = convertOnly;
  }
  if (modeSelect) {
    modeSelect.addEventListener("change", syncMode);
    syncMode();
  }
  // Config → Connections → Ombi: copy token.
  var copyBtn = document.getElementById("ombi-copy");
  if (copyBtn) {
    copyBtn.addEventListener("click", function () {
      var field = document.getElementById("ombi-token");
      if (!field) return;
      field.select();
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(field.value);
      } else {
        document.execCommand("copy");
      }
      copyBtn.textContent = "Copied";
      setTimeout(function () { copyBtn.textContent = "Copy token"; }, 1500);
    });
  }
})();
