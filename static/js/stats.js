// Stat formatting and colors, the same scales as the mod's StatFormatter (higher = more dangerous).
// Colors are minecraft chat codes, styled by the .mc-<code> classes in main.css.

const SCALE = ["7", "f", "e", "6", "c", "5"];
const PRESTIGE = ["7", "f", "6", "b", "2", "3", "4", "d", "9", "5"];
const RAINBOW = ["c", "6", "e", "a", "b", "d", "5"];

const THRESHOLDS = {
    fkdr: [1, 2, 4, 7, 12],
    wlr: [0.5, 1, 2, 4, 7],
    bblr: [0.5, 1, 2, 4, 7],
    kdr: [1, 1.5, 2.5, 4, 6],
    ws: [5, 10, 25, 50, 100],
    index: [100, 500, 1500, 5000, 15000],
    met: [1, 2, 3, 5, 10],
    // counts: lifetime, and daily / weekly
    finals: { overall: [1000, 5000, 10000, 25000, 50000], period: [10, 30, 60, 120, 250] },
    wins: { overall: [250, 1000, 3000, 7500, 15000], period: [3, 10, 20, 40, 80] },
    beds: { overall: [500, 2000, 5000, 12000, 25000], period: [5, 15, 30, 60, 120] },
    kills: { overall: [2000, 8000, 20000, 50000, 100000], period: [20, 60, 120, 250, 500] },
};
const RATIOS = new Set(["fkdr", "wlr", "bblr", "kdr"]);

function mcSpan(text, code, className = "") {
    const span = document.createElement("span");
    span.className = `mc-${code}${className ? " " + className : ""}`;
    span.textContent = text;
    return span;
}

function statCode(metric, value, period = "overall") {
    let t = THRESHOLDS[metric];
    if (t && !Array.isArray(t)) t = period === "overall" ? t.overall : t.period;
    if (!t) return "f";
    let i = 0;
    while (i < t.length && value >= t[i]) i++;
    return SCALE[i];
}

function formatCount(n) {
    return Math.round(n).toLocaleString();
}

// a colored stat value; period is "overall", "daily" or "weekly"
function statEl(metric, value, period = "overall") {
    if (value === null || value === undefined || Number.isNaN(value)) return mcSpan("-", "8", "stat");
    if (metric === "star") return period === "overall" ? starEl(value) : mcSpan(`+${Number(value).toFixed(1)}✫`, "b", "stat");
    const text = RATIOS.has(metric) ? Number(value).toFixed(2) : formatCount(value);
    return mcSpan(text, statCode(metric, value, period), "stat");
}

/**
 * A stored winstreak. When it came from Urchin (Hypixel hides theirs) it's only a guess and often wrong,
 * so it's shown like the mod does: "~12", grayed, with a note on hover.
 */
function winstreakEl(stats) {
    const value = stats ? stats.winstreak : null;
    if (value === null || value === undefined || !stats.winstreak_estimated) return statEl("ws", value);
    const span = mcSpan(`~${formatCount(value)}`, "7", "stat unsure");
    span.title = "Urchin's estimate: Hypixel hides this player's winstreak, so it may be wrong";
    return span;
}

// [312✫] in prestige colors, rainbow from 1000
function starEl(level) {
    if (level === null || level === undefined) return mcSpan("-", "8");
    level = Math.floor(level);
    const symbol = level >= 2100 ? "⚝" : level >= 1100 ? "✪" : "✫";
    const text = `[${level}${symbol}]`;
    const prestige = Math.floor(level / 100);
    if (prestige < PRESTIGE.length) return mcSpan(text, PRESTIGE[prestige], "star");
    const wrap = document.createElement("span");
    wrap.className = "star";
    [...text].forEach((ch, i) => wrap.appendChild(mcSpan(ch, RAINBOW[i % RAINBOW.length])));
    return wrap;
}

function rankEl(rank) {
    if (!rank) return null;
    const r = rank.replace(/§./g, "").trim();
    const code = r.includes("++") ? "6" : r.includes("MVP") ? "b" : r.includes("VIP") ? "a"
        : r.includes("YOUTUBE") ? "c" : r.includes("ADMIN") ? "c" : "7";
    return mcSpan(r, code, "rank");
}

// first hypixel login: newer accounts are more suspicious (red < 30 days, gold < 6 months, yellow < 1 year)
function ageEl(ms) {
    if (!ms) return mcSpan("-", "8");
    const days = (Date.now() - ms) / 864e5;
    const code = days < 30 ? "c" : days < 182 ? "6" : days < 365 ? "e" : "7";
    const age = days < 60 ? `${Math.floor(days)}d` : days < 365 ? `${Math.floor(days / 30)}mo` : `${(days / 365.25).toFixed(1)}y`;
    return mcSpan(`${new Date(ms).toISOString().slice(0, 10)} (${age})`, code);
}

function teamCode(team) {
    return { red: "c", blue: "9", green: "a", yellow: "e", aqua: "b", white: "f", pink: "d", gray: "8", grey: "8" }[
        (team || "").toLowerCase()] || "7";
}

// a percentage, "-" when unknown
function pctText(v) {
    return v === null || v === undefined ? "-" : `${Math.round(v)}%`;
}

function durationText(seconds) {
    if (seconds === null || seconds === undefined) return "-";
    const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = Math.round(seconds % 60);
    return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}:${String(s).padStart(2, "0")}`;
}

// utc "YYYY-MM-DD HH:MM:SS" from the server -> local "Dec 03, 14:05"
// a game's start time in the viewer's time zone, with when it started and ended (and the zone) on hover
function gameTime(game) {
    const span = document.createElement("span");
    span.textContent = localTime(game.started_at || game.timestamp);
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    span.title = `Started ${localTime(game.started_at || game.timestamp, true)}`
        + (game.ended_at ? `, ended ${localTime(game.ended_at, true)}` : "") + (zone ? ` (your time zone, ${zone})` : "");
    return span;
}

function localTime(sql, withYear = false) {
    if (!sql) return "-";
    const d = new Date(sql.replace(" ", "T") + "Z");
    return d.toLocaleString(undefined, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit",
                                         ...(withYear ? { year: "numeric" } : {}) });
}

// overall / daily / weekly table for a player, from /stats/query
const PERIOD_COLUMNS = [
    ["Stars", "star"], ["FKDR", "fkdr"], ["WLR", "wlr"], ["BBLR", "bblr"], ["KDR", "kdr"], ["Finals", "finals"],
    ["F. deaths", "final_deaths"], ["Wins", "wins"], ["Losses", "losses"], ["Beds", "beds"], ["Beds lost", "beds_lost"],
    ["Kills", "kills"], ["Deaths", "deaths"], ["Games", "games"],
];

function periodTable(info) {
    const table = document.createElement("table");
    table.className = "compact period-table";
    const head = document.createElement("tr");
    ["", ...PERIOD_COLUMNS.map(c => c[0]), "Index", "WS"].forEach(h => {
        const th = document.createElement("th");
        th.textContent = h;
        if (h === "Index") th.title = "Star × FKDR²";
        head.appendChild(th);
    });
    const thead = document.createElement("thead");
    thead.appendChild(head);
    const tbody = document.createElement("tbody");

    const rows = [["Overall", info.stats, "overall"], ["Today", info.daily, "daily"], ["This week", info.weekly, "weekly"]];
    rows.forEach(([label, data, period]) => {
        const tr = document.createElement("tr");
        const first = document.createElement("td");
        first.textContent = label;
        if (data && period !== "overall") first.title = `As of ${localTime(data.as_of, true)}`;
        tr.appendChild(first);
        PERIOD_COLUMNS.forEach(([, key]) => {
            const td = document.createElement("td");
            const value = data ? (period !== "overall" && key === "star" ? data.stars : data[key]) : null;
            td.appendChild(statEl(key, value, period));
            tr.appendChild(td);
        });
        const index = document.createElement("td");  // the mod's index: star x FKDR squared
        index.appendChild(period === "overall" && data && data.star !== null && data.fkdr !== null
            ? statEl("index", data.star * data.fkdr * data.fkdr) : mcSpan("-", "8"));
        tr.appendChild(index);
        const ws = document.createElement("td");
        ws.appendChild(period === "overall" && data ? winstreakEl(data) : mcSpan("-", "8"));
        tr.appendChild(ws);
        tbody.appendChild(tr);
    });
    table.append(thead, tbody);
    return table;
}

// under the stats table: when the numbers are from, and a refresh button when the server has hypixel / urchin keys.
// onRefreshed(info) gets the new /stats/query answer
function statsNote(info, onRefreshed) {
    const note = document.createElement("div");
    note.className = "stats-asof";
    const s = info.stats, periodsAt = (info.daily || info.weekly || {}).as_of;
    const parts = [];
    if (s) parts.push(`Overall as of ${localTime(s.updated_at, true)}`);
    parts.push(periodsAt
        ? `today and this week as of ${localTime(periodsAt, true)}, when they were submitted`
        : "no today / this week stats submitted yet");
    const text = parts.join("; ");
    note.appendChild(document.createTextNode(text.charAt(0).toUpperCase() + text.slice(1) + "."));

    const can = info.can_refresh || {};
    if (info.uuid && (can.overall || can.periods)) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "btn btn-gray btn-small";
        button.textContent = "Refresh";
        button.title = [can.overall && "overall from Hypixel", can.periods && "today / this week and tags from Urchin"]
            .filter(Boolean).join(", ");
        const status = document.createElement("span");
        status.className = "stats-asof-status";
        button.onclick = async () => {
            button.disabled = true;
            status.textContent = "Refreshing...";
            try {
                const next = await api("/stats/refresh", { json: { user: info.uuid } });
                onRefreshed(next);
                const failed = Object.values(next.errors || {});
                if (failed.length) alert(`Partly refreshed: ${[...new Set(failed)].join("; ")}`);
            } catch (error) {
                status.textContent = error.message;
                button.disabled = false;
            }
        };
        note.append(" ", button, " ", status);
    } else if (info.uuid) {
        const hint = document.createElement("span");
        hint.className = "stats-asof-status";
        hint.textContent = "Add your Hypixel or Urchin key in Settings to refresh.";
        note.append(" ", hint);
    }
    return note;
}

// "(MainName)" after an alt's or a denicked nick's name; null when the main isn't known
/** Everyone who sent a game: "xander, zach" when two people ran the mod in it (their Minecraft names on hover),
 *  "account (minecraft name)" when one did. */
function submittersText(game) {
    const list = game.submitters || [];
    if (list.length > 1) {
        const span = document.createElement("span");
        span.className = "multi-submitters";
        span.textContent = list.map(s => s.user || s.name || "?").join(", ");
        span.title = "Sent by " + list.map(s => whoText(s.user, s.name)).join(", ");
        return span;
    }
    return game.submitted_by ? whoText(game.submitted_by, game.submitter_name) : "-";
}

/** "website account (minecraft name)" for who added a tag or submitted a game; the name alone when they match. */
function whoText(account, mcName) {
    if (!account) return mcName || "?";
    return mcName && mcName.toLowerCase() !== account.toLowerCase() ? `${account} (${mcName})` : account;
}

// ---------------------------------------------------------------- tags

/** The mod's names for tag types (blacklist + Urchin); anything else is title-cased. */
const TAG_NAMES = {
    blatant: "Blatant", closet: "Closet", booster: "Booster", toggler: "Toggler", alt: "Alt",
    sniper: "Sniper", possible_sniper: "Possible Sniper", legit_sniper: "Legit Sniper",
    confirmed_cheater: "Confirmed Cheater", blatant_cheater: "Blatant Cheater", closet_cheater: "Closet Cheater",
    caution: "Caution", account: "Account", info: "Info", replays_needed: "Replays Needed",
};

/** "urchin:blatant_cheater" (how the mod saves a tag) or a blacklist tag ("blatant") -> "Blatant Cheater" / "Blatant". */
function tagName(tag) {
    const raw = String(tag || "").trim();
    const type = raw.slice(raw.indexOf(":") + 1).trim().toLowerCase();
    if (TAG_NAMES[type]) return TAG_NAMES[type];
    const words = type.replace(/-/g, "_").split("_").filter(Boolean);
    return words.length ? words.map(w => w[0].toUpperCase() + w.slice(1)).join(" ") : "Tagged";
}

/** Readable tag names with repeats (the same type from two lists) shown once. */
function tagNames(tags) {
    return [...new Set((tags || []).filter(Boolean).map(tagName))];
}

/** A tag badge: red, or purple when the tag is on a nick. */
function tagEl(tag, opts = {}) {
    const span = document.createElement("span");
    span.className = `tag ${opts.nick ? "tag-nick" : "tag-flagged"}${opts.small ? " tag-small" : ""}`;
    span.textContent = tagName(tag);
    if (opts.title) span.title = opts.title;
    return span;
}

/** Badges for a list of tags (repeats removed), in a wrapping row. */
function tagList(tags, opts = {}) {
    const wrap = document.createElement("span");
    wrap.className = "tag-stack";
    tagNames(tags).forEach(name => wrap.appendChild(tagEl(name, { small: true, ...opts })));
    return wrap;
}

/** The purple NICK badge. */
function nickBadge() {
    const span = document.createElement("span");
    span.className = "mini-badge nick-badge";
    span.textContent = "NICK";
    return span;
}

function mainEl(main, link = true) {
    if (!main || !main.name) return null;
    const wrap = document.createElement("span");
    wrap.className = "main-of";
    const how = main.kind === "alt" ? "Alt of" : "Nick of";
    wrap.title = `${how} ${main.name} (${mainHow(main)})`;
    wrap.append("(");
    const name = document.createElement(link ? "a" : "span");
    name.textContent = main.name;
    if (link) {
        name.className = "player-link";
        name.href = `${document.body.dataset.gamesUrl || "/games"}?player=${encodeURIComponent(main.uuid || main.name)}`;
    }
    wrap.append(name);
    if (main.confirmed === true) wrap.appendChild(Object.assign(document.createElement("span"), { className: "main-sure", textContent: " ✓" }));
    if (main.confirmed === false) wrap.appendChild(Object.assign(document.createElement("span"), { className: "main-unsure", textContent: " likely" }));
    wrap.append(")");
    return wrap;
}

/** How a main was found, in words: "denicked by the mod from their skin, confirmed by a final / bed count". */
function mainHow(main) {
    if (main.source === "tag") return "from a blacklist tag";
    const where = main.source === "game" ? "denicked in this game" : "denicked by the mod";
    const method = { skin: "from their skin", skin_match: "from a skin search" }[main.method] || "";
    const sure = main.confirmed === true ? "confirmed by a final / bed count"
        : main.confirmed === false ? "skin only, not confirmed by a count" : "";
    return [where, method, sure, main.at ? localTime(main.at, true) : ""].filter(Boolean).join(", ");
}

// ---------------------------------------------------------------- searchable dropdowns

/**
 * A suggestion list under a text box: typing filters the items, arrows + Enter or a click picks one.
 * items() returns [{value, text}]; pick(item) is called with the chosen one.
 */
function comboList(input, items, pick) {
    const wrap = document.createElement("div");
    wrap.className = "combo";
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    const list = document.createElement("div");
    list.className = "combo-list";
    list.setAttribute("role", "listbox");
    list.hidden = true;
    list.addEventListener("click", e => e.preventDefault());
    wrap.appendChild(list);
    input.setAttribute("autocomplete", "off");
    input.setAttribute("role", "combobox");

    let shown = [], active = -1;
    const highlight = i => {
        active = i;
        [...list.children].forEach((c, j) => c.classList.toggle("active", j === i));
        if (list.children[i]) list.children[i].scrollIntoView({ block: "nearest" });
    };
    const render = query => {
        const q = (query || "").trim().toLowerCase();
        const all = items();
        shown = (q ? all.filter(it => it.text.toLowerCase().includes(q)) : all).slice(0, 100);
        list.innerHTML = "";
        shown.forEach((it, i) => {
            const row = document.createElement("div");
            row.className = "combo-item";
            row.setAttribute("role", "option");
            const at = q ? it.text.toLowerCase().indexOf(q) : -1;
            if (at >= 0) {
                const b = document.createElement("b");
                b.textContent = it.text.slice(at, at + q.length);
                row.append(it.text.slice(0, at), b, it.text.slice(at + q.length));
            } else row.textContent = it.text;
            row.addEventListener("mousedown", e => e.preventDefault());  // keep focus in the box
            // preventDefault: inside a <label>, the click would also focus the box and reopen the list
            row.addEventListener("click", e => { e.preventDefault(); choose(it); });
            row.addEventListener("mousemove", () => { if (active !== i) highlight(i); });
            list.appendChild(row);
        });
        if (!shown.length) list.appendChild(Object.assign(document.createElement("div"), { className: "combo-empty", textContent: "No matches" }));
        list.hidden = false;
        highlight(q && shown.length ? 0 : -1);
    };
    const close = () => { list.hidden = true; active = -1; };
    const choose = it => { close(); pick(it); };

    input.addEventListener("focus", () => render(""));
    input.addEventListener("click", () => { if (list.hidden) render(""); });
    input.addEventListener("input", () => render(input.value));
    input.addEventListener("keydown", e => {
        if (e.key === "ArrowDown" || e.key === "ArrowUp") {
            e.preventDefault();
            if (list.hidden) return render(input.value);
            const n = shown.length;
            if (n) highlight(e.key === "ArrowDown" ? (active + 1) % n : (active <= 0 ? n - 1 : active - 1));
        } else if (e.key === "Enter") {
            if (!list.hidden && shown[active]) { e.preventDefault(); choose(shown[active]); }
            else close();
        } else if (e.key === "Escape") {
            if (!list.hidden) { e.preventDefault(); close(); input.dispatchEvent(new Event("combo-cancel")); }
        } else if (e.key === "Tab") close();
    });
    input.addEventListener("blur", () => { close(); input.dispatchEvent(new Event("combo-cancel")); });
    return { render, close };
}

const searchableSelects = [];
function syncSearchableSelects() { searchableSelects.forEach(show => show()); }

/**
 * Turns a <select> into a box you can type in to search its options. The select stays in the form
 * (hidden) and keeps the value, so FormData and code that sets select.value work as before.
 */
function searchableSelect(select) {
    const input = document.createElement("input");
    input.type = "text";
    input.className = select.className + " combo-input";
    input.setAttribute("aria-label", select.getAttribute("aria-label") || "");
    if (select.title) input.title = select.title;
    select.parentNode.insertBefore(input, select);
    select.hidden = true;
    select.tabIndex = -1;
    const combo = comboList(input, () => [...select.options].map(o => ({ value: o.value, text: o.text })), it => {
        select.value = it.value;
        input.blur();
        select.dispatchEvent(new Event("input", { bubbles: true }));
        select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    input.parentNode.appendChild(select);

    const show = () => {
        const o = select.options[select.selectedIndex];
        input.value = o && o.value ? o.text : "";
        input.placeholder = select.options[0] ? select.options[0].text : "";
    };
    // code that sets select.value (links, filters from the url) calls syncSearchableSelects() after
    searchableSelects.push(show);
    if (select.form) select.form.addEventListener("reset", () => setTimeout(show));
    // the typing is a search, not a filter change: keep it away from the form's listeners
    input.addEventListener("input", e => e.stopPropagation());
    input.addEventListener("focus", () => { input.value = ""; });
    input.addEventListener("combo-cancel", show);
    show();
    return { refresh: show, render: combo.render };
}
