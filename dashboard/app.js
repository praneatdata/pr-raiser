// PR Raiser dashboard: polls /api/dashboard (names and counts only) and redraws.
// DOM is built with textContent / CSSOM only: names come from Slack, and the CSP
// allows no inline styles or scripts.
(() => {
  "use strict";

  const API = "/api/dashboard";
  const POLL_MS = 10000;
  const SVGNS = "http://www.w3.org/2000/svg";
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const $ = (sel, root = document) => root.querySelector(sel);

  const state = { data: null, period: "month", fetchedAt: 0, failing: false, counts: new Map(), drawn: false };

  // --- helpers ------------------------------------------------------------------------

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function svg(tag, attrs) {
    const e = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    return e;
  }

  const rtf = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
  function ago(iso) {
    if (!iso) return null;
    const s = (Date.parse(iso) - Date.now()) / 1000;
    const a = Math.abs(s);
    if (a < 45) return "just now";
    if (a < 3600) return rtf.format(Math.round(s / 60), "minute");
    if (a < 86400) return rtf.format(Math.round(s / 3600), "hour");
    return rtf.format(Math.round(s / 86400), "day");
  }
  const istTime = new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false,
  });
  const istDay = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata", day: "numeric", month: "long" });
  const monthLong = (ym) => new Date(`${ym}-15T00:00:00Z`).toLocaleString("en-GB", { month: "long", timeZone: "UTC" });

  function duration(hours) {
    if (hours == null) return null;
    if (hours < 1) return [String(Math.max(1, Math.round(hours * 60))), "min"];
    if (hours < 48) return [trim(hours.toFixed(1)), "h"];
    return [trim((hours / 24).toFixed(1)), "days"];
  }
  const trim = (s) => s.replace(/\.0$/, "");
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

  const TINTS = ["#cfe0e8", "#d3e5dd", "#e1deea", "#e7e1d2", "#d8e3ea", "#dbe7e1"];
  function initials(name) {
    if (/^Teammate /.test(name)) return name.slice(-2);
    return name.split(/\s+/).filter(Boolean).map((w) => w[0]).join("").slice(0, 2).toUpperCase() || "?";
  }
  function avatar(person) {
    const wrap = el("span", "avatar");
    const fill = () => {
      wrap.textContent = initials(person.name || "?");
      wrap.style.background = TINTS[parseInt((person.id || "0").slice(0, 6), 16) % TINTS.length];
    };
    if (person.avatar) {
      const img = new Image();
      img.alt = "";
      img.decoding = "async";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => { img.remove(); fill(); }, { once: true });
      img.src = person.avatar;
      wrap.append(img);
    } else {
      fill();
    }
    return wrap;
  }

  // --- the channel --------------------------------------------------------------------

  const STAGES = [["raised", "Raised"], ["uat", "UAT"], ["staging", "Staging"], ["live", "Live"]];

  function channelPath(counts) {
    const mid = 50, max = Math.max(1, ...counts);
    const t = counts.map((c) => 8 + (72 * c) / max);
    const xs = [0, 333, 667, 1000], flat = 70;
    const top = [], bottom = [];
    xs.forEach((x, i) => {
      const a = Math.max(0, x - flat), b = Math.min(1000, x + flat);
      top.push([a, mid - t[i] / 2], [b, mid - t[i] / 2]);
      bottom.push([a, mid + t[i] / 2], [b, mid + t[i] / 2]);
    });
    // Points come in pairs per stage: a flat run, then an S-curve to the next stage.
    const edge = (pts, first) => pts.map(([x, y], i) => {
      if (i === 0) return `${first}${x} ${y}`;
      const [px, py] = pts[i - 1];
      return i % 2 === 1 ? `L${x} ${y}` : `C${(px + x) / 2} ${py} ${(px + x) / 2} ${y} ${x} ${y}`;
    }).join(" ");
    return { d: `${edge(top, "M")} ${edge(bottom.reverse(), "L")} Z`, t, max };
  }

  function renderFlow(pipeline) {
    const stagesBox = $(".stages");
    const foot = $(".flow-foot");
    const s = pipeline.available ? pipeline.stages : { raised: 0, uat: 0, staging: 0, live: 0, failed: 0 };
    const counts = STAGES.map(([k]) => s[k] || 0);

    stagesBox.replaceChildren(...STAGES.map(([k, label], i) => {
      const item = el("div", `stage${k === "live" ? " is-live" : ""}`);
      item.style.left = `${(i * 100) / 3}%`;
      item.append(el("span", "stage-count", pipeline.available ? String(s[k]) : "–"), el("span", "stage-name", label));
      return item;
    }));

    const { d, t, max } = channelPath(counts);
    $(".band").setAttribute("d", d);
    const leak = $(".leak");
    if (s.failed > 0) {
      const y0 = 50 + t[0] / 2 - 2;
      leak.setAttribute("d", `M150 ${y0} C190 ${y0 + 22} 230 112 310 114`);
      leak.setAttribute("stroke-width", String(2 + (6 * s.failed) / max));
    } else {
      leak.setAttribute("d", "");
    }

    foot.replaceChildren();
    if (!pipeline.available) {
      foot.textContent = "Pipeline history is recorded only on the self-hosted bot.";
    } else if (!pipeline.since) {
      foot.textContent = "Pipeline history starts with the next build reported in Slack.";
    } else {
      if (s.failed) foot.append(el("span", "failed", `${plural(s.failed, "build or deploy", "builds or deploys")} failed`));
      const since = Date.parse(pipeline.since);
      if (Date.now() - since < pipeline.window_days * 86400000) {
        foot.append(el("span", null, `Recording since ${istDay.format(since)}`));
      }
    }
    if (!state.drawn) {
      state.drawn = true;
      requestAnimationFrame(() => $(".flow").classList.add("ready"));
    }
  }

  // --- ranking ------------------------------------------------------------------------

  function renderBoard() {
    const d = state.data;
    if (!d) return;
    const board = $(".board");
    const list = d.ranking[state.period] || [];
    const max = list.length ? list[0].count : 1;
    const animate = board.children.length > 0 && !reduceMotion.matches;

    const before = new Map();
    for (const row of board.children) before.set(row.dataset.id, row.getBoundingClientRect().top);
    const existing = new Map([...board.children].map((r) => [r.dataset.id, r]));

    if (!list.length) {
      board.replaceChildren(el("li", "empty", state.period === "month"
        ? "No PRs raised yet this month. Paste a compare link in Slack to start the board."
        : "No PRs raised yet."));
    } else {
      const rows = list.map((p) => {
        let row = existing.get(p.id);
        if (!row || row.classList.contains("empty")) {
          row = el("li", "row");
          row.dataset.id = p.id;
          row.append(el("span", "rank"), avatar(p), el("span", "name"), el("span", "bar"), el("span", "count"));
          row.querySelector(".bar").append(el("span"));
        }
        row.dataset.rank = String(p.rank);
        row.querySelector(".rank").textContent = String(p.rank);
        row.querySelector(".name").textContent = p.name;
        row.querySelector(".count").textContent = String(p.count);
        row.querySelector(".bar > span").style.setProperty("--w", `${Math.max(2, (100 * p.count) / max)}%`);
        row.setAttribute("aria-label", `${p.rank}. ${p.name}, ${plural(p.count, "PR", "PRs")}`);
        const key = `${state.period}:${p.id}`;
        const prev = state.counts.get(key);
        if (prev != null && p.count > prev) {
          row.classList.remove("bumped");
          void row.offsetWidth;
          row.classList.add("bumped");
        }
        state.counts.set(key, p.count);
        return row;
      });
      board.replaceChildren(...rows);
    }

    if (animate) {
      for (const row of board.children) {
        const was = before.get(row.dataset.id);
        if (was == null) continue;
        const dy = was - row.getBoundingClientRect().top;
        if (Math.abs(dy) > 1) {
          row.animate([{ transform: `translateY(${dy}px)` }, { transform: "none" }],
            { duration: 450, easing: "cubic-bezier(0.22, 0.8, 0.2, 1)" });
        }
      }
    }

    const r = d.ranking;
    $(".rank-period").textContent = state.period === "month" ? d.month.label : "all time";
    $(".board-total").textContent = state.period === "month"
      ? `${plural(r.month_total, "PR", "PRs")} raised in ${d.month.label.split(" ")[0]}`
      : `${plural(r.all_time_total, "PR", "PRs")} raised through PR Raiser`;
  }

  function renderHistory(history, current) {
    const max = Math.max(1, ...history.map((m) => m.prs));
    $(".months").replaceChildren(...history.map((m) => {
      const item = el("div", `month${m.month === current ? " is-now" : ""}`);
      item.setAttribute("role", "img");
      item.setAttribute("aria-label", `${monthLong(m.month)}: ${plural(m.prs, "PR", "PRs")}`);
      const bar = el("span", "month-bar");
      bar.style.setProperty("--h", `${Math.round((80 * m.prs) / max)}px`);
      item.append(el("span", "month-val", m.prs ? String(m.prs) : ""), bar, el("span", "month-name", m.label));
      return item;
    }));
  }

  // --- delivery -----------------------------------------------------------------------

  function metric(label, value, unit, hint, bad) {
    const box = el("div", `metric${bad ? " is-bad" : ""}`);
    const dd = el("dd");
    dd.append(el("span", "val", value ?? "–"));
    if (value != null && unit) dd.append(el("span", "unit", unit));
    dd.append(el("span", "hint", hint));
    box.append(el("dt", null, label), dd);
    return box;
  }

  function renderDelivery(p) {
    const box = $(".metrics");
    if (!p.available) {
      box.replaceChildren(metric("Deploys to Live", null, null, "Recorded only on the self-hosted bot"));
      $(".spark").replaceChildren();
      return;
    }
    const k = p.dora;
    const lead = duration(k.lead_time_hours);
    const restore = duration(k.restore_hours);
    const cfr = k.change_failure_rate;
    box.replaceChildren(
      metric("Deploys to Live", String(k.deploys_per_week), "a week", `Average over ${p.window_days} days`),
      metric("Lead time", lead && lead[0], lead && lead[1],
        lead ? `Median of ${k.lead_samples}, raised to Live` : "Shows once a PR raised here goes live"),
      metric("Change failure rate", cfr == null ? null : `${Math.round(cfr * 100)}%`, null,
        cfr == null ? "Shows once builds are reported" : "Builds and deploys that failed", cfr != null && cfr >= 0.3),
      metric("Time to restore", restore && restore[0], restore && restore[1],
        restore ? "Median, failure to next good deploy" : "No failures to recover from"),
    );

    const days = p.daily || [];
    const max = Math.max(1, ...days.map((x) => Math.max(x.raised, x.deploys)));
    const w = 300 / Math.max(1, days.length);
    const nodes = [svg("line", { x1: 0, x2: 300, y1: 63.5, y2: 63.5, stroke: "#d5dfdb", "stroke-width": 1 })];
    days.forEach((x, i) => {
      const h1 = (54 * x.raised) / max, h2 = (54 * x.deploys) / max;
      if (x.raised) nodes.push(svg("rect", { x: i * w + 1, y: 63 - h1, width: w * 0.36, height: h1, rx: 1, fill: "#9dbbd0" }));
      if (x.deploys) nodes.push(svg("rect", { x: i * w + 1 + w * 0.4, y: 63 - h2, width: w * 0.36, height: h2, rx: 1, fill: "#3f7f76" }));
      if (x.failures) nodes.push(svg("circle", { cx: i * w + w * 0.4, cy: 5, r: 2.4, fill: "#b9707d" }));
    });
    $(".spark").replaceChildren(...nodes);
  }

  // --- health and feed ----------------------------------------------------------------

  function services(h) {
    const store = h.bot.store;
    return [
      { name: "Slack", state: h.slack.status,
        detail: h.slack.last_event_at ? `Last event ${ago(h.slack.last_event_at)}` : "No events since the bot last started" },
      { name: "GitHub", state: h.github.status,
        detail: `${h.github.tokens_ok} of ${plural(h.github.tokens, "token", "tokens")} valid, ${plural(h.github.repos_visible, "repo", "repos")} visible` },
      { name: "Database", state: store === "postgres" && h.bot.db_ms != null ? "ok" : store ? "ok" : "degraded",
        detail: store === "postgres" ? (h.bot.db_ms != null ? `Postgres, ${h.bot.db_ms} ms round trip` : "Postgres")
          : store === "upstash" ? "Upstash" : "No store configured" },
      { name: "Monthly leaderboard post", state: "ok",
        detail: `${h.leaderboard.last_posted ? `Last posted for ${monthLong(h.leaderboard.last_posted)}, next` : "Next"} on ${istDay.format(Date.parse(h.leaderboard.next_run))}` },
    ];
  }

  function renderHealth(h) {
    $(".services").replaceChildren(...services(h).map((s) => {
      const li = el("li", "service");
      const dot = el("span", "dot");
      dot.dataset.state = s.state;
      li.append(dot, el("span", "svc-name", s.name), el("span", "svc-detail", s.detail));
      return li;
    }));
    $(".build").textContent = h.bot.version
      ? `Running version ${h.bot.version} since ${istTime.format(Date.parse(h.bot.up_since))} IST`
      : "";
  }

  const RANK = { ok: 0, unknown: 1, degraded: 2, down: 3 };
  function renderPulse() {
    const dot = $(".pulse .dot"), text = $(".pulse-text");
    if (state.failing || !state.data) {
      dot.dataset.state = state.failing ? "down" : "unknown";
      text.textContent = state.failing ? "Can't reach PR Raiser. Retrying every 10 seconds" : "Connecting to PR Raiser";
      return;
    }
    const worst = services(state.data.health).reduce((a, b) => (RANK[b.state] > RANK[a.state] ? b : a));
    dot.dataset.state = worst.state === "unknown" ? "ok" : worst.state;
    text.textContent = worst.state === "down" ? `${worst.name} is down`
      : worst.state === "degraded" ? `${worst.name} needs attention` : "All systems normal";
  }

  function renderUpdated() {
    const out = $(".updated");
    if (!state.fetchedAt) { out.textContent = ""; return; }
    const s = Math.round((Date.now() - state.fetchedAt) / 1000);
    out.textContent = s < 2 ? "updated now" : `updated ${s} s ago`;
  }

  function renderFeed(feed) {
    const list = $(".events");
    if (!feed.length) {
      list.replaceChildren(el("li", "empty", "Nothing yet. New PRs and deploys appear here as they happen."));
      return;
    }
    list.replaceChildren(...feed.map((f) => {
      const li = el("li", "event");
      li.dataset.tone = f.tone;
      const face = f.who ? avatar({ name: f.who, avatar: f.avatar, id: f.id }) : el("span", "avatar glyph", "");
      const line = el("span");
      // "Asha raised a PR", "Asha's PR went live", or "A PR went live" when nobody raised it here.
      if (f.who) line.append(el("span", "who", f.kind === "raised" ? f.who : `${f.who}'s PR`), ` ${f.what}`);
      else line.textContent = `A PR ${f.what}`;
      const time = el("time", null, ago(f.at));
      time.dateTime = f.at;
      time.title = `${istTime.format(Date.parse(f.at))} IST`;
      li.append(face, line, time);
      return li;
    }));
  }

  // --- loop ---------------------------------------------------------------------------

  function render() {
    const d = state.data;
    renderFlow(d.pipeline);
    renderBoard();
    renderHistory(d.history, d.month.key);
    renderDelivery(d.pipeline);
    renderHealth(d.health);
    renderFeed(d.feed);
    renderPulse();
    renderUpdated();
  }

  async function refresh() {
    try {
      const r = await fetch(API, { cache: "no-store", headers: { accept: "application/json" } });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      state.data = await r.json();
      state.fetchedAt = Date.now();
      state.failing = false;
      render();
    } catch {
      state.failing = true;
      renderPulse();
    }
  }

  let timer = 0;
  async function tick() {
    if (document.visibilityState === "visible") await refresh();
    timer = window.setTimeout(tick, POLL_MS);
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && Date.now() - state.fetchedAt > POLL_MS) {
      window.clearTimeout(timer);
      tick();
    }
  });

  for (const btn of document.querySelectorAll(".toggle button")) {
    btn.addEventListener("click", () => {
      state.period = btn.dataset.period;
      for (const b of document.querySelectorAll(".toggle button")) b.setAttribute("aria-pressed", String(b === btn));
      $(".board").replaceChildren();
      renderBoard();
    });
  }

  window.setInterval(renderUpdated, 1000);
  tick();
})();
