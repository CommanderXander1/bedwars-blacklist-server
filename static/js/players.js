// The player window (like the mod's player page) and the game window, shared by the games and blacklist pages.
// Needs stats.js, and base.html's el / api / openModal (they only have to exist by the time these run).

const TZ = -new Date().getTimezoneOffset();
const GAMES_URL = document.body.dataset.gamesUrl;
const DENICK_URL = document.body.dataset.denickUrl;
const IS_ADMIN = !!document.body.dataset.isAdmin;

/**
 * What the page adds to the player window:
 * showGames(info): "Show their games on the page" (else the button links to the games page)
 * actions(info, container, rerender): more buttons next to it
 * header(info, container): more under the name
 */
const playerModalHooks = { showGames: null, actions: null, header: null };

// ---------------------------------------------------------------- small helpers

const n = v => v === null || v === undefined ? "-" : Number(v).toLocaleString();
const dec = (v, d = 2) => v === null || v === undefined ? "-" : Number(v).toFixed(d);

function cell(content, className = "") {
    const td = el("td", className);
    if (content instanceof Node) td.appendChild(content); else td.textContent = content ?? "-";
    return td;
}

function row(cells, className = "") {
    const tr = el("tr", className);
    cells.forEach(c => tr.appendChild(c instanceof HTMLTableCellElement ? c : cell(c)));
    return tr;
}

function emptyRow(body, colspan, text) {
    const td = el("td", "empty-state", text);
    td.colSpan = colspan;
    body.appendChild(row([td]));
}

function head(name, uuid, nick) {
    const img = el("img", "player-head");
    img.src = getPlayerHead(nick ? "MHF_Question" : (uuid || name));
    img.onerror = function () { this.onerror = null; this.src = defaultHead; };
    img.alt = "";
    img.loading = "lazy";
    return img;
}

// a player name that switches the page to that player
// clicking a name opens their player window (ctx: {game, entry} when clicked inside a game)
function openPlayerOn(link, name, uuid, nick, ctx) {
    link.href = `${GAMES_URL}?player=${encodeURIComponent(uuid || name)}`;
    link.onclick = e => {
        e.preventDefault();
        e.stopPropagation();
        openPlayer(name, uuid, nick, ctx);
    };
}

function playerLink(name, uuid, nick, main, ctx) {
    const wrap = el("span", "player-cell");
    const link = el("a", "player-link", name);
    openPlayerOn(link, name, uuid, nick, ctx);
    wrap.append(head(name, uuid, nick), link);
    const m = mainEl(main);
    if (m) {
        openPlayerOn(m.querySelector("a"), main.name, main.uuid, false);
        wrap.appendChild(m);
    }
    if (nick) wrap.appendChild(nickBadge());
    return wrap;
}

function resultEl(result) {
    if (result === "WIN" || result === true) return el("span", "result result-win", "Win");
    if (result === "LOSS" || result === false) return el("span", "result result-loss", "Loss");
    if (result === "UNKNOWN") return el("span", "result result-unknown", "Left early");
    return el("span", "result result-unknown", "-");
}


function localMidnight(date) {
    const d = new Date(date);
    d.setHours(0, 0, 0, 0);
    return d;
}


const COLUMN_SETS = {
    totals: [
        ["Games", s => n(s.games), s => s.games], ["W", s => n(s.wins), s => s.wins], ["L", s => n(s.losses), s => s.losses],
        ["FK", s => n(s.final_kills), s => s.final_kills], ["FD", s => n(s.final_deaths), s => s.final_deaths],
        ["K", s => n(s.kills), s => s.kills], ["D", s => n(s.deaths), s => s.deaths],
        ["Beds", s => n(s.beds_broken), s => s.beds_broken], ["Beds lost", s => n(s.beds_lost), s => s.beds_lost],
        ["Clutch", s => n(s.clutch_wins), s => s.clutch_wins],
        ["Time", s => durationText(s.played_seconds), s => s.played_seconds],
        ["Avg game", s => durationText(s.avg_seconds), s => s.avg_seconds],
    ],
    ratios: [
        ["Games", s => n(s.games), s => s.games], ["Win %", s => pctText(s.win_rate), s => s.win_rate],
        ["FKDR", s => statEl("fkdr", s.fkdr), s => s.fkdr], ["WLR", s => statEl("wlr", s.wlr), s => s.wlr],
        ["KDR", s => statEl("kdr", s.kdr), s => s.kdr], ["BBLR", s => statEl("bblr", s.bblr), s => s.bblr],
        ["Bed lost %", s => pctText(s.bed_lost_rate), s => s.bed_lost_rate],
        ["Clutch %", s => pctText(s.clutch_rate), s => s.clutch_rate],
        ["Avg game", s => durationText(s.avg_seconds), s => s.avg_seconds],
    ],
    pergame: [
        ["Games", s => n(s.games), s => s.games], ["FK/g", s => dec(s.finals_pg), s => s.finals_pg],
        ["FD/g", s => dec(s.final_deaths_pg), s => s.final_deaths_pg], ["K/g", s => dec(s.kills_pg), s => s.kills_pg],
        ["D/g", s => dec(s.deaths_pg), s => s.deaths_pg], ["Beds/g", s => dec(s.beds_pg), s => s.beds_pg],
        ["Time", s => durationText(s.played_seconds), s => s.played_seconds],
        ["Avg game", s => durationText(s.avg_seconds), s => s.avg_seconds],
    ],
    lobbies: [
        ["Games", s => n(s.games), s => s.games],
        ["Opp star", s => s.opp_star === null ? "-" : starEl(s.opp_star), s => s.opp_star],
        ["Opp FKDR", s => statEl("fkdr", s.opp_fkdr), s => s.opp_fkdr],
        ["Tagged %", s => pctText(s.tagged_rate), s => s.tagged_rate],
        ["Tagged/g", s => dec(s.tagged_pg), s => s.tagged_pg], ["Nicks/g", s => dec(s.nicks_pg), s => s.nicks_pg],
        ["Met before/g", s => dec(s.seen_pg), s => s.seen_pg],
        ["Win % tagged", s => pctText(s.wr_tagged), s => s.wr_tagged],
        ["Win % clean", s => pctText(s.wr_clean), s => s.wr_clean],
        ["Win %", s => pctText(s.win_rate), s => s.win_rate],
        ["Avg game", s => durationText(s.avg_seconds), s => s.avg_seconds],
    ],
};
const COLUMN_TIPS = {
    "Opp star": "Average star of the players outside the team. Lower = easier lobbies",
    "Opp FKDR": "Average FKDR of the players outside the team, each capped at 20 so one cheater doesn't skew it",
    "Tagged %": "Games with at least one tagged player outside the team",
    "Met before/g": "Players outside the team already played with before, per game (a lot can mean snipers)",
    "Clutch %": "Games won after the bed was broken, out of the games the bed was broken in",
    "BBLR": "Beds broken / beds lost",
    "Clutch": "Games won after the bed was broken",
    "Avg game": "Average game time (games stayed in until the end)",
};
const GROUP_NAMES = { map: "Map", mode: "Mode", time: "Time of day", day: "Day of week", lobby: "Lobby", user: "User" };

const METRICS = {
    win_rate: { label: "Win %", fmt: pctText, percent: true },
    fkdr: { label: "FKDR", fmt: v => dec(v) }, wlr: { label: "WLR", fmt: v => dec(v) },
    finals_pg: { label: "Finals per game", fmt: v => dec(v) }, beds_pg: { label: "Beds per game", fmt: v => dec(v) },
    kills_pg: { label: "Kills per game", fmt: v => dec(v) },
    bed_lost_rate: { label: "Bed lost %", fmt: pctText, percent: true },
    clutch_rate: { label: "Clutch %", fmt: pctText, percent: true },
    avg_seconds: { label: "Avg game", fmt: durationText, time: true },
};

let tooltip = null;

function showTooltip(event, lines) {
    if (!tooltip) {
        tooltip = el("div", "chart-tooltip");
        document.body.appendChild(tooltip);
    }
    tooltip.innerHTML = "";
    lines.forEach((line, i) => tooltip.appendChild(el("div", i === 0 ? "tooltip-title" : "", line)));
    tooltip.hidden = false;
    const box = tooltip.getBoundingClientRect();
    let x = event.clientX + 14, y = event.clientY + 14;
    if (x + box.width > window.innerWidth - 8) x = event.clientX - box.width - 14;
    if (y + box.height > window.innerHeight - 8) y = event.clientY - box.height - 14;
    tooltip.style.left = `${x}px`;
    tooltip.style.top = `${y}px`;
}
const hideTooltip = () => { if (tooltip) tooltip.hidden = true; };

const SVG = "http://www.w3.org/2000/svg";
function svg(tag, attrs, text) {
    const node = document.createElementNS(SVG, tag);
    Object.entries(attrs || {}).forEach(([k, v]) => node.setAttribute(k, v));
    if (text !== undefined) node.textContent = text;
    return node;
}

function niceStep(max) {
    const raw = max / 4, pow = 10 ** Math.floor(Math.log10(raw || 1));
    return [1, 2, 2.5, 5, 10].map(m => m * pow).find(s => s >= raw) || raw;
}

// points: [{x label, value, tip lines, onClick}]; one series, so one color; a dashed average line
function lineChart(container, points, { average, format, percent, time }) {
    container.innerHTML = "";
    const values = points.map(p => p.value).filter(v => v !== null && v !== undefined);
    if (!values.length) {
        container.appendChild(el("div", "empty-state", "No games with this stat in this time frame."));
        return;
    }
    const width = Math.max(container.clientWidth, 320), height = 260;
    const pad = { top: 14, right: 56, bottom: 28, left: 44 };
    const plotW = width - pad.left - pad.right, plotH = height - pad.top - pad.bottom;
    const max = percent ? 100 : Math.max(...values, average || 0) * 1.1 || 1;
    const step = percent ? 25 : time ? 60 * niceStep(max / 60) : niceStep(max);  // time: whole minutes
    const top = percent ? 100 : step * Math.ceil(max / step);
    const x = i => pad.left + (points.length === 1 ? plotW / 2 : plotW * i / (points.length - 1));
    const y = v => pad.top + plotH - (v / top) * plotH;

    const chart = svg("svg", { viewBox: `0 0 ${width} ${height}`, width: "100%", height, role: "img" });
    for (let v = 0; v <= top + 1e-9; v += step) {
        chart.appendChild(svg("line", { x1: pad.left, x2: width - pad.right, y1: y(v), y2: y(v), class: "grid-line" }));
        chart.appendChild(svg("text", { x: pad.left - 8, y: y(v) + 4, class: "axis-label", "text-anchor": "end" },
            percent ? `${v}%` : time ? durationText(v) : (step < 1 ? v.toFixed(1) : Math.round(v))));
    }
    const labelEvery = Math.max(1, Math.ceil(points.length / Math.floor(plotW / 80)));
    points.forEach((p, i) => {
        if (i % labelEvery === 0) {
            chart.appendChild(svg("text", { x: x(i), y: height - 6, class: "axis-label", "text-anchor": "middle" }, p.label));
        }
    });
    if (average !== null && average !== undefined) {
        chart.appendChild(svg("line", { x1: pad.left, x2: width - pad.right, y1: y(average), y2: y(average), class: "avg-line" }));
        chart.appendChild(svg("text", { x: width - pad.right + 6, y: y(average) + 4, class: "avg-label" }, `avg ${format(average)}`));
    }
    // the line breaks where a point has no value (e.g. clutch % with no bed lost)
    let d = "", drawing = false;
    points.forEach((p, i) => {
        if (p.value === null || p.value === undefined) { drawing = false; return; }
        d += `${drawing ? "L" : "M"}${x(i)},${y(p.value)} `;
        drawing = true;
    });
    chart.appendChild(svg("path", { d, class: "line" }));
    if (points.length <= 120) {
        points.forEach((p, i) => {
            if (p.value !== null && p.value !== undefined) chart.appendChild(svg("circle", { cx: x(i), cy: y(p.value), r: 4, class: "dot" }));
        });
    }
    // crosshair + tooltip on the nearest point; click opens it
    const cross = svg("line", { y1: pad.top, y2: pad.top + plotH, class: "crosshair", visibility: "hidden" });
    chart.appendChild(cross);
    const hit = svg("rect", { x: pad.left - 10, y: pad.top, width: plotW + 20, height: plotH, class: "hit" });
    const nearest = e => {
        const box = chart.getBoundingClientRect();
        const px = (e.clientX - box.left) * width / box.width;
        return points.length === 1 ? 0 : Math.max(0, Math.min(points.length - 1, Math.round((px - pad.left) / plotW * (points.length - 1))));
    };
    hit.addEventListener("mousemove", e => {
        const i = nearest(e);
        cross.setAttribute("x1", x(i));
        cross.setAttribute("x2", x(i));
        cross.setAttribute("visibility", "visible");
        showTooltip(e, points[i].tip);
    });
    hit.addEventListener("mouseleave", () => { cross.setAttribute("visibility", "hidden"); hideTooltip(); });
    hit.addEventListener("click", e => { const p = points[nearest(e)]; hideTooltip(); if (p.onClick) p.onClick(); });
    chart.appendChild(hit);
    container.appendChild(chart);
}

// games per bucket, plain columns
function columnChart(container, points) {
    container.innerHTML = "";
    const width = Math.max(container.clientWidth, 320), height = 120;
    const pad = { top: 8, right: 56, bottom: 20, left: 44 };
    const plotW = width - pad.left - pad.right, plotH = height - pad.top - pad.bottom;
    const max = Math.max(...points.map(p => p.value), 1);
    const step = Math.max(1, Math.ceil(niceStep(max)));
    const top = step * Math.ceil(max / step);
    const slot = plotW / points.length, barW = Math.max(2, Math.min(24, slot - 2));
    const y = v => pad.top + plotH - (v / top) * plotH;
    const chart = svg("svg", { viewBox: `0 0 ${width} ${height}`, width: "100%", height, role: "img" });
    for (let v = 0; v <= top; v += step) {
        chart.appendChild(svg("line", { x1: pad.left, x2: width - pad.right, y1: y(v), y2: y(v), class: "grid-line" }));
        chart.appendChild(svg("text", { x: pad.left - 8, y: y(v) + 4, class: "axis-label", "text-anchor": "end" }, v));
    }
    points.forEach((p, i) => {
        const cx = pad.left + slot * i + slot / 2, base = pad.top + plotH;
        if (p.value > 0) {
            const h = plotH * p.value / top, r = Math.min(4, barW / 2, h), x0 = cx - barW / 2, y0 = y(p.value);
            chart.appendChild(svg("path", { class: "bar",
                d: `M${x0},${base} V${y0 + r} Q${x0},${y0} ${x0 + r},${y0} H${x0 + barW - r} Q${x0 + barW},${y0} ${x0 + barW},${y0 + r} V${base} Z` }));
        }
        const hit = svg("rect", { x: pad.left + slot * i, y: pad.top, width: slot, height: plotH, class: "hit" });
        hit.addEventListener("mousemove", e => showTooltip(e, [p.label, `${p.value} game${p.value === 1 ? "" : "s"}`]));
        hit.addEventListener("mouseleave", hideTooltip);
        if (p.onClick) hit.addEventListener("click", () => { hideTooltip(); p.onClick(); });
        chart.appendChild(hit);
    });
    container.appendChild(chart);
}


// ---------------------------------------------------------------- game details

function renderGame(game) {
    const content = document.getElementById("gameContent");
    content.innerHTML = "";

    const top = el("div", "game-head");
    top.append(el("span", "game-head-title", `${game.mode_name || game.mode || "Bedwars"} · ${game.map || "Unknown map"}`),
               resultEl(game.result));
    if (game.winning_team) {
        const w = el("span", "hint", "Winner: ");
        w.appendChild(mcSpan(game.winning_team, teamCode(game.winning_team)));
        top.appendChild(w);
    }
    if (IS_ADMIN) {
        const tools = el("span", "game-admin-tools");
        const edit = el("button", "btn btn-gray btn-small", "Edit stats");
        edit.type = "button";
        edit.title = "Admins: fix what the mod recorded wrong";
        edit.onclick = () => renderGameEditor(game);
        const del = el("button", "btn btn-red btn-small", "Delete game");
        del.type = "button";
        del.onclick = () => deleteGame(game);
        const combine = el("button", "btn btn-gray btn-small", "Combine");
        combine.type = "button";
        combine.title = "Admins: this is the same game as one someone else sent, but they weren't combined";
        combine.onclick = () => renderCombine(game);
        tools.append(edit, combine);
        if ((game.submitters || []).length > 1) {
            const sep = el("button", "btn btn-gray btn-small", "Separate");
            sep.type = "button";
            sep.title = "Admins: this copy was combined with a different game by mistake";
            sep.onclick = () => separateGame(game);
            tools.appendChild(sep);
        }
        tools.appendChild(del);
        top.appendChild(tools);
    }
    content.appendChild(top);

    const meta = el("div", "game-meta");
    const metaItem = (label, value) => {
        if (value === null || value === undefined || value === "") return;
        const d = el("div", "", `${label}: `);
        d.appendChild(el("b", "", value));
        meta.appendChild(d);
    };
    if (game.private) {
        metaItem("Private game", "yes");
        meta.lastChild.title = "A private game: hidden from game lists and stats unless \"Private games\" is on";
    }
    metaItem("Started", localTime(game.started_at, true));
    metaItem("Length", durationText(game.duration));
    if (game.clock_shift) {
        const m = Math.abs(game.clock_shift) / 60, h = Math.floor(m / 60), r = Math.round(m % 60);
        const amount = [h ? `${h}h` : "", r ? `${r}m` : ""].filter(Boolean).join(" ") || "a little";
        metaItem("Time corrected", `the sender's PC clock was ${amount} ${game.clock_shift > 0 ? "behind" : "ahead"}`);
        meta.lastChild.title = "Their computer's clock was off (usually a wrong time zone or summer time setting), so this "
            + "copy's times were moved onto the real clock, from when it arrived or from the other copies of the game";
    }
    const senders = game.submitters || [];
    if (senders.length > 1) {
        // sent by several people: each one's side and result; click one to see the game from their side
        const d = el("div", "", "Sent by: ");
        senders.forEach((s, i) => {
            if (i) d.append(", ");
            const text = `${whoText(s.user, s.name)}${s.team ? ` · ${s.team}` : ""}${s.result ? ` · ${s.result === "WIN" ? "won" : s.result === "LOSS" ? "lost" : s.result.toLowerCase()}` : ""}`;
            if (s.game === game.id) {
                d.appendChild(el("b", "", text));
            } else {
                const a = el("a", "player-link", text);
                a.href = "#";
                a.title = "Open the game as they sent it";
                a.onclick = e => { e.preventDefault(); openGame(s.game); };
                d.appendChild(a);
            }
        });
        meta.appendChild(d);
    } else {
        metaItem("Submitted by", whoText(game.submitted_by, game.submitter_name));
    }
    if (game.filled_lines) {
        const from = (game.submitters || []).find(s => s.game === game.filled_from);
        metaItem("Filled in", `${game.filled_lines} line${game.filled_lines === 1 ? "" : "s"} from ${from ? from.user + "'s copy" : "other copies"}`);
        meta.lastChild.title = "Lines this sender's mod missed, copied from another copy of the game: the kills, finals and "
            + "beds from time they missed (left before the end or disconnected), and killers their mod didn't recognise";
    }
    if (game.not_sent_by && game.not_sent_by.length) {
        metaItem("Also on the site, didn't send it", game.not_sent_by.map(x => whoText(x.user, x.name)).join(", "));
        meta.lastChild.title = "These players send games to the site, but not this one: their mod probably isn't sharing "
            + "data (the Blacklist toggle, the API key, or Share Data with Server)";
    }
    metaItem("Their team", game.my_team);
    if (game.result_was && game.result_was !== game.result) {
        const said = { WIN: "won", LOSS: "lost", UNKNOWN: "unknown" };
        metaItem("Result", `${said[game.result] || game.result} with their team (their mod said ${said[game.result_was] || game.result_was})`);
        meta.lastChild.title = "Other people sent this game too and their copies show which team won. This sender's mod "
            + "didn't see the end (they left early or missed it), so their result follows their team's";
    }
    metaItem("Server", game.server);
    metaItem("Ended", game.end_reason === "left" ? "left early" : game.end_reason);
    metaItem("Replay", game.replay_command);
    if (game.repeats_removed) {
        metaItem("Fixed", `${game.repeats_removed} repeated chat line${game.repeats_removed === 1 ? "" : "s"} removed`);
        meta.lastChild.title = "The sender's client showed these kill / bed lines twice (usually a chat mod), "
            + "so they were taken out and the counts lowered to match";
    }
    if (game.recounted) {
        metaItem("Fixed", game.recounted === "doubled" ? "every count was doubled, recounted from the timeline"
                                                       : "impossible counts, recounted from the timeline");
        meta.lastChild.title = "The sender's mod counted this game wrong (a bug in one version counted every line twice), "
            + "so its kills, finals, deaths and beds were rebuilt from the game's timeline";
    }
    if (game.edited_by) metaItem("Edited by", `${game.edited_by} (admin), ${localTime(game.edited_at)}`);
    // the lobby is who the sender played against: not them or their team (everyone else when the team isn't known)
    const selfTeam = ((game.players.find(p => p.self) || {}).team || "").toLowerCase();
    const lobby = game.players.filter(p => !p.self && !(selfTeam && (p.team || "").toLowerCase() === selfTeam));
    const known = lobby.filter(p => !p.nick && p.fkdr !== null && p.fkdr >= 0);
    const stars = lobby.filter(p => !p.nick && p.star !== null && p.star >= 0);
    const avg = (list, f) => list.length ? list.reduce((a, p) => a + f(p), 0) / list.length : null;
    const lobbyFkdr = avg(known, p => Math.min(p.fkdr, 20)), lobbyStar = avg(stars, p => p.star);
    const tagged = lobby.filter(p => p.tag || (p.tags && p.tags.length)).length;
    const total = k => game.players.reduce((a, p) => a + (p[k] || 0), 0);
    metaItem("Lobby", `FKDR ${dec(lobbyFkdr)} · star ${lobbyStar === null ? "-" : Math.round(lobbyStar)} · `
        + `${tagged} tagged · ${lobby.filter(p => p.nick).length} nicks`);
    meta.lastChild.title = "The sender's opponents: everyone not on their team";
    metaItem("Whole game", `${total("final_kills")} finals · ${total("beds_broken")} beds · ${total("kills")} kills`);
    const compared = game.copies_compared;
    if (compared && !compared.conflicts.length) metaItem("Copies", `all ${compared.copies.length} agree`);
    content.appendChild(meta);
    const conflicts = conflictBox(game);
    if (conflicts) content.appendChild(conflicts);

    // players by team, winner first
    const teams = {};
    game.players.forEach(p => (teams[p.team || "Unknown"] ||= []).push(p));
    const order = Object.keys(teams).sort((a, b) =>
        (b === game.winning_team) - (a === game.winning_team) || a.localeCompare(b));
    const table = el("table", "compact");
    const thead = el("thead"), hr = el("tr");
    ["Player", "Star", "FKDR", "FK", "FD", "K", "D", "Beds", "W", "Tags"].forEach((h, i) =>
        hr.appendChild(el("th", i >= 3 && i <= 7 ? "num" : "", h)));
    thead.appendChild(hr);
    const body = el("tbody");
    order.forEach(team => {
        const members = teams[team];
        const teamCell = el("td");
        teamCell.colSpan = 10;
        teamCell.appendChild(mcSpan(`${team} team`, teamCode(team)));
        const bed = members.find(p => p.bed_lost);
        const notes = [];
        if (team === game.winning_team) notes.push("winner");
        if (bed) notes.push(`bed broken at ${durationText(bed.bed_lost_at)}${bed.bed_lost_by ? ` by ${bed.bed_lost_by}` : ""}`);
        else if (members.some(p => p.bed_lost === false)) notes.push("bed never broken");
        if (notes.length) teamCell.append(` · ${notes.join(" · ")}`);
        body.appendChild(row([teamCell], "team-row"));

        // everyone who sent this game, by their minecraft name in it
        const senderNames = new Set((game.submitters || []).map(x => (x.name || "").toLowerCase()).filter(Boolean));
        members.forEach(p => {
            const nameCell = playerLink(p.username, p.nick ? null : p.uuid, p.nick, p.main, { game, entry: p });
            if (p.self || senderNames.has((p.username || "").toLowerCase())) nameCell.appendChild(el("span", "mini-badge", "SUBMITTER"));
            if (p.nick && p.skin_hash) {
                const denick = el("a", "mini-badge denick-link", "DENICK");
                denick.href = `${DENICK_URL}?hash=${encodeURIComponent(p.skin_hash)}&nick=${encodeURIComponent(p.username)}`;
                denick.title = "Find who else was seen with this skin";
                nameCell.appendChild(denick);
            }
            const tags = el("div", "tag-stack");
            const shown = new Set();
            if (p.tag) {
                tags.appendChild(tagEl(p.tag, { nick: p.nick, title: `${p.notes || "no notes"} (added by ${whoText(p.tag_added_by, p.tag_added_by_name)})` }));
                shown.add(tagName(p.tag));
            }
            tagNames((p.tags || []).filter(t => !t.startsWith("blacklist:"))).filter(t => !shown.has(t))
                .forEach(t => tags.appendChild(tagEl(t, { nick: p.nick, small: true, title: "From the lists the mod checks" })));
            if (!tags.childNodes.length) tags.textContent = "-";
            body.appendChild(row([
                cell(nameCell), cell(p.nick ? "-" : starEl(p.star)), cell(statEl("fkdr", p.nick ? null : p.fkdr)),
                cell(p.final_kills, "num"), cell(p.final_deaths, "num"), cell(p.kills, "num"), cell(p.deaths, "num"),
                cell(p.beds_broken, "num"),
                cell(p.won === true ? mcSpan("✔", "a") : p.won === false ? mcSpan("✘", "c") : "-"), cell(tags),
            ]));
        });
    });
    if (!game.players.length) emptyRow(body, 10, "No players were recorded for this game.");
    table.append(thead, body);
    const wrapper = el("div", "table-wrapper game-players");
    wrapper.appendChild(table);
    content.appendChild(wrapper);

    if (game.events && game.events.length) {
        const events = el("div", "event-list hide-kills");
        const title = el("div", "event-list-title", "Timeline ");
        const toggle = el("label", "filter-check");
        const box = el("input");
        box.type = "checkbox";
        box.checked = false;  // normal kills hidden by default, like the mod
        box.onchange = () => events.classList.toggle("hide-kills", !box.checked);
        toggle.append(box, " Show kills");
        title.appendChild(toggle);
        events.appendChild(title);
        const teamOf = {};
        game.players.forEach(p => teamOf[p.username.toLowerCase()] = p.team);
        const who = name => mcSpan(name || "?", teamCode(teamOf[(name || "").toLowerCase()]));
        game.events.forEach(ev => {
            const line = el("div", (ev.type === "KILL" || ev.type === "DEATH" ? "event event-kill" : "event") + (ev.filled_from ? " event-filled" : ""));
            if (ev.filled_from) line.title = "Filled in from another copy: this sender missed this part of the game";
            else if (ev.killer_from) line.title = "The killer comes from another copy: this sender's mod didn't recognise them";
            const what = el("span");
            const add = (...parts) => parts.forEach(x => what.append(x));
            switch (ev.type) {
                case "FINAL_KILL": add(who(ev.player), " was final killed by ", who(ev.by)); break;
                case "KILL": add(who(ev.player), " was killed by ", who(ev.by)); break;
                case "DEATH": add(who(ev.player), " died"); break;
                case "BED_BROKEN": add(mcSpan(`${ev.team || "?"}'s bed`, teamCode(ev.team)), " was broken by ", who(ev.by)); break;
                case "TEAM_ELIMINATED": add(mcSpan(`${ev.team || "?"} team`, teamCode(ev.team)), " was eliminated"); break;
                case "GAME_END": add("Game over"); break;
                default: add(`${ev.type} ${ev.player || ""}`);
            }
            line.append(el("span", "event-time", durationText(ev.t)), what);
            events.appendChild(line);
        });
        content.appendChild(events);
    }
}

// ---------------------------------------------------------------- copies that disagree

// a game several people sent whose copies don't match: what differs, with each sender's value (click one to open
// their copy). null when it was sent once or the copies agree
function conflictBox(game) {
    const info = game.copies_compared;
    if (!info || !info.conflicts.length) return null;
    const box = el("div", "warning-box conflict-box");
    box.appendChild(el("p", "warning-strong",
        `The ${info.copies.length} copies of this game disagree on ${info.conflicts.length} thing${info.conflicts.length === 1 ? "" : "s"}`));
    const show = v => v === true ? "yes" : v === false ? "no" : v === null || v === undefined || v === "" ? "-" : String(v);
    const list = el("ul");
    info.conflicts.forEach(c => {
        const li = el("li");
        li.append(c.player ? `${c.player} · ${c.field}: ` : `${c.field}: `);
        c.values.forEach((v, i) => {
            if (i) li.append(" · ");
            const text = `${whoText(v.user, v.name)} ${show(v.value)}`;
            if (v.game === game.id) {
                li.appendChild(el("b", "", text));
            } else {
                const a = el("a", "player-link", text);
                a.href = "#";
                a.title = "Open the game as they sent it";
                a.onclick = e => { e.preventDefault(); openGame(v.game); };
                li.appendChild(a);
            }
        });
        list.appendChild(li);
    });
    box.appendChild(list);
    if (info.notes.length) {
        const notes = el("div", "faint small");
        notes.textContent = `Not counted: ${info.notes.join("; ")}.`;
        box.appendChild(notes);
    }
    box.appendChild(el("p", "hint", IS_ADMIN
        ? "Bold is the copy open now. Open the copy that's wrong and use Edit stats to fix it, or delete it."
        : "Bold is the copy open now. An admin can fix the copy that's wrong."));
    return box;
}

// ---------------------------------------------------------------- admins: fix or delete a game

// tells the page a game changed or went away, so it can reload its lists
const gamesChanged = () => document.dispatchEvent(new CustomEvent("games-changed"));

async function deleteGame(game) {
    const others = (game.submitters || []).filter(s => s.game !== game.id);
    const text = `Delete this game (${game.mode_name || "Bedwars"} on ${game.map || "an unknown map"}, sent by ${game.submitted_by})?\n\n`
        + (others.length
            ? `Only ${game.submitted_by}'s copy is deleted. ${others.map(s => s.user).join(", ")} sent it too; their copy stays and takes its place.`
            : "It's removed from everyone's games and stats.")
        + "\n\nThis can't be undone.";
    if (!confirm(text)) return;
    try {
        await api("/games/delete", { json: { id: game.id } });
        closeModal("gameModal");
        gamesChanged();
    } catch (error) {
        alert(`Could not delete the game: ${error.message}`);
    }
}

// admins: games that may be this one sent by someone else, to combine with it
async function renderCombine(game) {
    const content = document.getElementById("gameContent");
    content.innerHTML = "";
    const top = el("div", "game-head");
    top.append(el("span", "game-head-title", "Combine with the same game"),
               el("span", "hint", `${game.mode_name || game.mode || "Bedwars"} · ${game.map || "Unknown map"} · ${localTime(game.started_at, true)} · sent by ${(game.submitters || []).map(s => s.user).join(", ") || game.submitted_by}`));
    content.appendChild(top);
    content.appendChild(el("p", "hint", "Games started within 30 minutes of this one that share players with it, most shared first. "
        + "Pick the one that's the same game sent by someone else: they become one game with every sender."));
    const back = el("button", "btn btn-gray", "Back");
    back.type = "button";
    back.onclick = () => renderGame(game);
    const message = el("div", "message");
    const wrapper = el("div", "table-wrapper");
    content.append(wrapper, message);
    const footer = el("div", "modal-footer");
    footer.appendChild(back);
    content.appendChild(footer);
    let list;
    try {
        list = (await api("/games/similar", { json: { id: game.id } })).games;
    } catch (error) {
        message.textContent = error.message;
        message.className = "message error";
        return;
    }
    const table = el("table", "compact");
    const hr = el("tr");
    ["Started", "Mode", "Map", "Server", "Players in common", "Sent by", ""].forEach(h => hr.appendChild(el("th", "", h)));
    const thead = el("thead");
    thead.appendChild(hr);
    const body = el("tbody");
    if (!list.length) emptyRow(body, 7, "No other game started within 30 minutes shares players with this one.");
    const total = game.players.length;
    list.forEach(g => {
        const pick = el("button", "btn btn-blue btn-small", "Same game");
        pick.type = "button";
        pick.onclick = async () => {
            if (!confirm(`Combine these into one game?

${g.mode_name || g.mode || "Bedwars"} on ${g.map || "?"}, sent by `
                + `${g.submitters.map(s => s.user).join(", ")}, becomes the same game as this one. Each sender keeps their own copy, `
                + "and the copies fill in each other's missed time. Separate undoes it.")) return;
            pick.disabled = true;
            try {
                renderGame(await api("/games/combine", { json: { id: game.id, with: g.id } }));
                gamesChanged();
            } catch (error) {
                pick.disabled = false;
                message.textContent = error.message;
                message.className = "message error";
            }
        };
        body.appendChild(row([gameTime(g), el("span", "tag", g.mode_name || g.mode || "?"), g.map || "?", g.server || "-",
                              `${g.shared} of ${Math.min(total, g.player_count || total)}`, submittersText(g), cell(pick)]));
    });
    table.append(thead, body);
    wrapper.appendChild(table);
}

async function separateGame(game) {
    const others = (game.submitters || []).filter(s => s.game !== game.id).map(s => s.user);
    if (!confirm(`Separate ${game.submitted_by}'s copy from ${others.join(", ")}'s?

Only do this if it's a different game `
        + "that was combined by mistake. It becomes a game of its own, and lines the copies filled into each other are taken out.")) return;
    try {
        renderGame(await api("/games/separate", { json: { id: game.id } }));
        gamesChanged();
    } catch (error) {
        alert(`Could not separate the game: ${error.message}`);
    }
}

function renderGameEditor(game) {
    const content = document.getElementById("gameContent");
    content.innerHTML = "";
    const form = el("form", "game-edit");
    const top = el("div", "game-head");
    top.append(el("span", "game-head-title", "Edit game stats"),
               el("span", "hint", `${game.mode_name || game.mode || "Bedwars"} · ${game.map || "Unknown map"} · sent by ${game.submitted_by}`));
    form.appendChild(top);
    if ((game.submitters || []).length > 1) {
        form.appendChild(el("p", "hint", `This changes only ${game.submitted_by}'s copy of the game. `
            + "The others who sent it keep theirs; open theirs from \"Sent by\" to fix it too."));
    }
    const conflicts = conflictBox(game);
    if (conflicts) form.appendChild(conflicts);

    const input = (value, type = "text", cls = "") => {
        const i = el("input", `form-control ${cls}`);
        i.type = type;
        if (type === "number") { i.min = 0; i.max = 9999; i.step = 1; }
        i.value = value ?? "";
        return i;
    };
    const select = (value, options) => {
        const s = el("select", "form-control");
        options.forEach(([v, label]) => {
            const o = el("option", "", label);
            o.value = v;
            s.appendChild(o);
        });
        s.value = value ?? "";
        return s;
    };
    const flag = v => v === true ? "1" : v === false ? "0" : "";
    const flagOptions = [["", "-"], ["1", "yes"], ["0", "no"]];

    // the game's own fields
    const gameFields = {
        submitted_by: input(game.submitted_by),
        result: select(game.result || "UNKNOWN", [["WIN", "Win"], ["LOSS", "Loss"], ["UNKNOWN", "Unknown"]]),
        map: input(game.map), mode_name: input(game.mode_name),
        my_team: input(game.my_team), winning_team: input(game.winning_team),
        private: select(game.private ? "1" : "0", [["0", "No"], ["1", "Yes: hide it"]]),
    };
    gameFields.private.title = "A private game: hidden from game lists and stats unless "
        + "\"Private games\" is on. Changes every copy of the game";
    const grid = el("div", "game-edit-fields");
    gameFields.submitted_by.title = "The website account this copy of the game belongs to";
    [["Sent by (account)", "submitted_by"], ["Result (for the sender)", "result"], ["Map", "map"], ["Mode", "mode_name"], ["Sender's team", "my_team"],
     ["Winning team", "winning_team"], ["Private game", "private"]].forEach(([label, key]) => {
        const l = el("label", "game-edit-field", label);
        l.appendChild(gameFields[key]);
        grid.appendChild(l);
    });
    form.appendChild(grid);

    // each player's line
    const COUNTS = [["final_kills", "FK"], ["final_deaths", "FD"], ["kills", "K"], ["deaths", "D"], ["beds_broken", "Beds"]];
    const table = el("table", "compact");
    const hr = el("tr");
    ["Player", "Team", ...COUNTS.map(c => c[1]), "Won", "Bed lost", "Remove"].forEach((h, i) =>
        hr.appendChild(el("th", i >= 2 && i <= 6 ? "num" : "", h)));
    const thead = el("thead");
    thead.appendChild(hr);
    const body = el("tbody");
    const rows = [...game.players].sort((a, b) => (a.team || "").localeCompare(b.team || "") || a.username.localeCompare(b.username))
        .map(p => {
            const f = { team: input(p.team, "text", "team-input") };
            COUNTS.forEach(([k]) => f[k] = input(p[k] ?? 0, "number", "count-input"));
            f.won = select(flag(p.won), flagOptions);
            f.bed_lost = select(flag(p.bed_lost), flagOptions);
            f.remove = el("input");
            f.remove.type = "checkbox";
            f.remove.title = "Take this player out of the game (they weren't in it)";
            const tr = row([cell(mcSpan(p.username, teamCode(p.team))), cell(f.team), ...COUNTS.map(([k]) => cell(f[k], "num")),
                            cell(f.won), cell(f.bed_lost), cell(f.remove)]);
            f.remove.onchange = () => tr.classList.toggle("removed-row", f.remove.checked);
            body.appendChild(tr);
            return { p, f };
        });
    table.append(thead, body);
    const wrapper = el("div", "table-wrapper game-players");
    wrapper.appendChild(table);
    form.appendChild(wrapper);

    // live totals, next to what the timeline recorded, to see what doesn't add up
    const totals = el("div", "hint game-edit-totals");
    const timelineFinals = (game.events || []).filter(e => e.type === "FINAL_KILL").length;
    const updateTotals = () => {
        const kept = rows.filter(r => !r.f.remove.checked);
        const sum = k => kept.reduce((a, r) => a + (parseInt(r.f[k].value, 10) || 0), 0);
        const byTeam = {};
        kept.forEach(r => {
            const t = r.f.team.value.trim() || "Unknown";
            byTeam[t] = (byTeam[t] || 0) + (parseInt(r.f.final_kills.value, 10) || 0);
        });
        totals.textContent = `${kept.length} players · ${sum("final_kills")} finals (${sum("final_deaths")} final deaths) · `
            + `${sum("kills")} kills · ${sum("beds_broken")} beds · the timeline has ${timelineFinals} final kills · finals by team: `
            + Object.entries(byTeam).map(([t, v]) => `${t} ${v}`).join(", ");
    };
    form.addEventListener("input", updateTotals);
    form.addEventListener("change", updateTotals);
    updateTotals();
    form.appendChild(totals);

    const message = el("div", "message");
    const save = el("button", "btn btn-blue", "Save");
    save.type = "submit";
    const cancel = el("button", "btn btn-gray", "Cancel");
    cancel.type = "button";
    cancel.onclick = () => renderGame(game);
    const footer = el("div", "modal-footer");
    footer.append(cancel, save);
    form.append(message, footer);

    form.onsubmit = async event => {
        event.preventDefault();
        // only what changed is sent
        const gameChanges = {};
        Object.entries(gameFields).forEach(([k, i]) => {
            const was = k === "private" ? (game.private ? "1" : "0") : String(game[k] ?? (k === "result" ? "UNKNOWN" : ""));
            if (i.value.trim() !== was) gameChanges[k] = k === "private" ? i.value === "1" : i.value.trim();
        });
        const players = [];
        let bad = null;
        message.textContent = "";
        message.className = "message";
        rows.forEach(({ p, f }) => {
            if (f.remove.checked) { players.push({ username: p.username, remove: true }); return; }
            const c = {};
            if (f.team.value.trim() !== (p.team || "")) c.team = f.team.value.trim();
            for (const [k] of COUNTS) {
                const v = f[k].value.trim();
                if (!/^\d+$/.test(v) || +v > 9999) { bad ||= `${p.username}: ${k.replace("_", " ")} must be a whole number from 0 to 9999`; continue; }
                if (+v !== (p[k] ?? 0)) c[k] = +v;
            }
            ["won", "bed_lost"].forEach(k => {
                if (f[k].value !== flag(p[k])) c[k] = f[k].value === "" ? null : f[k].value === "1";
            });
            if (Object.keys(c).length) players.push({ username: p.username, ...c });
        });
        if (bad) {
            message.textContent = bad;
            message.className = "message error";
            return;
        }
        if (!Object.keys(gameChanges).length && !players.length) { renderGame(game); return; }
        const removing = players.filter(x => x.remove).map(x => x.username);
        if (removing.length && !confirm(`Remove ${removing.join(", ")} from this game? Their line in it is deleted.`)) return;
        save.disabled = true;
        try {
            renderGame(await api("/games/edit", { json: { id: game.id, game: gameChanges, players } }));
            gamesChanged();
        } catch (error) {
            message.textContent = error.message;
            message.className = "message error";
        } finally {
            save.disabled = false;
        }
    };
    content.appendChild(form);
}

async function openGame(id) {
    closeModal("playerModal");
    try {
        renderGame(await api("/games/query", { json: { id } }));
        openModal("gameModal");
    } catch (error) {
        alert(`Could not load game: ${error.message}`);
    }
}

// ---------------------------------------------------------------- player window (like the mod's player page)

const pmTitle = (title, note) => {
    const h = el("div", "pm-title", title);
    if (note) h.appendChild(el("span", "pm-note", ` ${note}`));
    return h;
};
const pmLine = (...parts) => {
    const d = el("div", "pm-line");
    parts.forEach(x => d.append(x ?? "-"));
    return d;
};
const pct0 = v => v === null || v === undefined || v < 0 ? "-" : `${Math.round(v)}%`;
const perGame = (a, games) => games ? (a / games).toFixed(2) : "-";
const ratioText = (a, b) => b ? (a / b).toFixed(2) : a ? `${a}.00` : "-";
const relationEl = rel => rel === "teammate" ? mcSpan("Teammate", "a") : rel === "opponent" ? mcSpan("Opponent", "c")
    : rel === "self" ? mcSpan("Submitter", "b") : mcSpan("Team unknown", "7");

// the mod's verdicts: their record with / against a user compared to that user's usual win rate
function mateVerdict(v) {
    if (v.teammate < 3) return mcSpan("Not enough games to judge yet", "7");
    const diff = v.usual_win_rate === null ? 0 : 100 * v.team_wins / v.teammate - v.usual_win_rate;
    return diff >= 15 ? mcSpan("Great teammate", "a", "bold") : diff >= 5 ? mcSpan("Good teammate", "a")
        : diff > -5 ? mcSpan("Average teammate", "e") : diff > -15 ? mcSpan("Below-average teammate", "6")
        : mcSpan("Bad teammate", "c", "bold");
}
function oppVerdict(v) {
    if (v.opponent < 3) return mcSpan("Not enough games to judge yet", "7");
    const diff = v.usual_win_rate === null ? 0 : 100 * v.you_won / v.opponent - v.usual_win_rate;
    return diff >= 15 ? mcSpan(`Easy opponent (${v.user} beats them more than usual)`, "a", "bold")
        : diff > -15 ? mcSpan("Average opponent", "e")
        : mcSpan(`Tough opponent (${v.user} wins less than usual against them)`, "c", "bold");
}

function thisGameSection(game, p) {
    const box = el("div", "pm-section");
    const head = pmTitle("This game", `${localTime(game.started_at, true)} · ${game.map || "?"}`);
    box.appendChild(head);
    const me = game.players.find(x => x.self);
    const rel = p.self ? "self" : relation(game, p);
    box.appendChild(pmLine("Team ", p.team ? mcSpan(p.team, teamCode(p.team)) : mcSpan("unknown", "8"), " · ",
        relationEl(rel), " · Result ", p.won === true ? mcSpan("won", "a") : p.won === false ? mcSpan("lost", "c") : "unknown"));
    box.appendChild(pmLine(`K ${p.kills} · D ${p.deaths} · FK ${p.final_kills} · Beds ${p.beds_broken} · FD ${p.final_deaths}`));
    const bits = [];
    if (p.bed_lost === true) bits.push(`Bed broken at ${durationText(p.bed_lost_at)}${p.bed_lost_by ? ` by ${p.bed_lost_by}` : ""}`);
    else if (p.bed_lost === false) bits.push("Bed never broken");
    if (p.eliminated_at !== null && p.eliminated_at !== undefined) bits.push(`Final killed at ${durationText(p.eliminated_at)}`);
    if (bits.length) box.appendChild(pmLine(bits.join(" · ")));
    if (!p.nick && (p.star !== null || p.fkdr !== null)) {
        box.appendChild(pmLine("Stats then ", starEl(p.star), " FKDR ", statEl("fkdr", p.fkdr), " WLR ", statEl("wlr", p.wlr)));
    }
    const tags = [...(p.tag ? [p.tag] : []), ...(p.tags || [])];
    if (tags.length) box.appendChild(pmLine("Tagged then: ", tagList(tags, { nick: p.nick })));
    if (p.times_met_before) box.appendChild(pmLine(`${whoText(game.submitted_by, game.submitter_name)} had played with them ${p.times_met_before} time${p.times_met_before === 1 ? "" : "s"} before`));
    if (me && !p.self) {
        const eq = (a, b) => a && b && a.toLowerCase() === b.toLowerCase();
        let mine = 0, theirs = 0, brokeTheirs = false, brokeMine = eq(me.bed_lost_by, p.username);
        (game.events || []).forEach(ev => {
            if (ev.type === "FINAL_KILL") {
                if (eq(ev.player, p.username) && eq(ev.by, me.username)) mine++;
                if (eq(ev.player, me.username) && eq(ev.by, p.username)) theirs++;
            } else if (ev.type === "BED_BROKEN") {
                if (eq(ev.by, me.username) && eq(ev.team, p.team)) brokeTheirs = true;
                if (!me.bed_lost_by && eq(ev.by, p.username) && eq(ev.team, game.my_team)) brokeMine = true;
            }
        });
        if (mine + theirs || brokeTheirs || brokeMine) {
            const line = pmLine(`Between them and ${game.submitted_by}: `);
            line.append(mcSpan(`${game.submitted_by} final killed them ${mine}`, "a"), ", ",
                        mcSpan(`they final killed ${game.submitted_by} ${theirs}`, "c"));
            if (brokeTheirs) line.append(", ", mcSpan("broke their bed", "a"));
            if (brokeMine) line.append(", ", mcSpan(`broke ${game.submitted_by}'s bed`, "c"));
            box.appendChild(line);
        }
    }
    return box;
}

function relation(game, p) {
    if (game.my_team && p.team && p.team !== "Unknown") return p.team.toLowerCase() === game.my_team.toLowerCase() ? "teammate" : "opponent";
    return (game.mode || "").toUpperCase() === "BEDWARS_EIGHT_ONE" ? "opponent" : "unknown";
}

function versusSection(v) {
    const box = el("div", "pm-versus");
    box.appendChild(pmTitle(`With ${whoText(v.user, v.name)}`, `${v.games} game${v.games === 1 ? "" : "s"} together · ${v.user} usually wins ${pct0(v.usual_win_rate)}`));
    if (v.teammate) {
        box.append(el("div", "pm-sub mc-a", `As teammate (${v.teammate} game${v.teammate === 1 ? "" : "s"})`), pmLine(mateVerdict(v)));
        box.appendChild(pmLine("Record together ", mcSpan(`${v.team_wins}W`, "a"), " ", mcSpan(`${v.team_losses}L`, "c"),
            ` · win rate ${pct0(100 * v.team_wins / v.teammate)}`));
        box.appendChild(pmLine(`Their games with ${v.user}: ${perGame(v.mate_finals, v.teammate)} finals/game · `
            + `${perGame(v.mate_beds, v.teammate)} beds/game · FKDR ${ratioText(v.mate_finals, v.mate_final_deaths)}`));
    }
    if (v.opponent) {
        box.append(el("div", "pm-sub mc-c", `As opponent (${v.opponent} game${v.opponent === 1 ? "" : "s"})`), pmLine(oppVerdict(v)));
        const lost = [v.they_won && `they won ${v.they_won}`, v.neither && `someone else won ${v.neither}`,
                      v.winner_unknown && `winner unknown ${v.winner_unknown}`].filter(Boolean);
        box.appendChild(pmLine(`${v.user} vs them `, mcSpan(`${v.you_won}W`, "a"), " ", mcSpan(`${v.you_lost}L`, "c"),
            lost.length ? ` (${lost.join(", ")})` : "", ` · win rate ${pct0(100 * v.you_won / v.opponent)}`));
        box.appendChild(pmLine("Finals ", mcSpan(`${v.user} on them ${v.your_finals_on_them}`, "a"), " | ",
            mcSpan(`them on ${v.user} ${v.their_finals_on_you}`, "c"), " · Beds ", mcSpan(`${v.user} broke ${v.you_broke_their_bed}`, "a"),
            " | ", mcSpan(`they broke ${v.they_broke_your_bed}`, "c")));
        box.appendChild(pmLine("Kills ", mcSpan(`${v.user} on them ${v.your_kills_on_them}`, "a"), " | ",
            mcSpan(`them on ${v.user} ${v.their_kills_on_you}`, "c")));
        box.appendChild(pmLine(`Their games vs ${v.user}: ${perGame(v.opp_finals, v.opponent)} finals/game · `
            + `${perGame(v.opp_beds, v.opponent)} beds/game · FKDR ${ratioText(v.opp_finals, v.opp_final_deaths)}`));
    }
    if (v.unknown) box.appendChild(pmLine(mcSpan(`${v.unknown} game${v.unknown === 1 ? "" : "s"} where their team couldn't be read`, "8")));
    return box;
}

function playerGamesTable(info) {
    const table = el("table", "compact");
    const thead = el("thead"), hr = el("tr");
    ["Time", "Mode", "Map", "User", "Side", "Result", "K", "D", "FK", "FD", "Beds", "Bed"].forEach((h, i) =>
        hr.appendChild(el("th", i >= 6 && i <= 10 ? "num" : "", h)));
    thead.appendChild(hr);
    const body = el("tbody");
    if (!info.games.length) emptyRow(body, 12, "Not seen in any submitted game.");
    info.games.forEach(g => {
        const tr = row([
            gameTime(g), el("span", "tag", g.mode_name || g.mode || "?"), g.map || "?", submittersText(g),
            cell(relationEl(g.relation)),
            cell(g.won === 1 ? mcSpan("Won", "a") : g.won === 0 ? mcSpan("Lost", "c") : mcSpan("?", "7")),
            cell(g.kills, "num"), cell(g.deaths, "num"), cell(g.final_kills, "num"), cell(g.final_deaths, "num"),
            cell(g.beds_broken, "num"),
            cell(g.bed_lost === null ? "-" : g.bed_lost ? mcSpan("lost", "c") : mcSpan("kept", "a")),
        ], "clickable");
        tr.onclick = () => openGame(g.id);
        body.appendChild(tr);
    });
    table.append(thead, body);
    const wrap = el("div", "table-wrapper");
    wrap.appendChild(table);
    return wrap;
}

// a titled grid of labeled values: [["Section", [["Label", value, tooltip?], ...]], ...]
function statSections(sections) {
    const wrap = el("div", "pm-stat-sections");
    sections.forEach(([title, items, note]) => {
        const box = el("div", "pm-stat-box");
        const head = el("div", "pm-stat-head", title);
        if (note) head.appendChild(el("span", "pm-note", ` ${note}`));
        box.appendChild(head);
        const grid = el("div", "pm-stat-grid");
        items.forEach(([label, value, tip]) => {
            const item = el("div", "pm-stat");
            if (tip) item.title = tip;
            const v = el("div", "pm-stat-value");
            if (value instanceof Node) v.appendChild(value);
            else v.textContent = value === null || value === undefined || value === "" ? "-" : value;
            item.append(el("div", "pm-stat-label", label), v);
            grid.appendChild(item);
        });
        box.appendChild(grid);
        wrap.appendChild(box);
    });
    return wrap;
}

// every Hypixel stat for one period ("overall" | "daily" | "weekly"), as the mod lists them
function hypixelItems(d, period) {
    const v = k => d ? d[k] : null;
    const overall = period === "overall";
    const items = [
        overall ? ["Star", d && d.star !== null ? starEl(d.star) : null] : ["Stars gained", statEl("star", v("stars"), period)],
        ["FKDR", statEl("fkdr", v("fkdr"), period)], ["WLR", statEl("wlr", v("wlr"), period)],
        ["BBLR", statEl("bblr", v("bblr"), period)], ["KDR", statEl("kdr", v("kdr"), period)],
        ["Final kills", statEl("finals", v("finals"), period)], ["Final deaths", statEl("final_deaths", v("final_deaths"), period)],
        ["Wins", statEl("wins", v("wins"), period)], ["Losses", statEl("losses", v("losses"), period)],
        ["Beds broken", statEl("beds", v("beds"), period)], ["Beds lost", statEl("beds_lost", v("beds_lost"), period)],
        ["Kills", statEl("kills", v("kills"), period)], ["Deaths", statEl("deaths", v("deaths"), period)],
        ["Games played", statEl("games", v("games"), period)],
        ["Experience", v("experience") === null || v("experience") === undefined ? null : n(v("experience"))],
    ];
    if (overall) {
        items.push(["Winstreak", winstreakEl(d)],
            ["Index", d && d.star !== null && d.fkdr !== null ? statEl("index", d.star * d.fkdr * d.fkdr) : null, "Star × FKDR²"],
            ["First login", d && d.first_login ? ageEl(d.first_login) : null],
            ["Rank", d && d.rank ? rankEl(d.rank) : null]);
    }
    return items;
}

// the mod's game summary, every number: totals, ratios, per game, lobbies
function gameStatSections(s) {
    const g = s.games;
    const val = x => g ? x : null;
    return [
        ["Totals", [
            ["Games", n(g)], ["Wins", mcSpan(n(s.wins), "a")], ["Losses", mcSpan(n(s.losses), "c"), "Leaving early counts as a loss"],
            ["Left early", n(s.left_early)], ["Result unknown", n(s.unknown)],
            ["Final kills", n(s.final_kills)], ["Final deaths", n(s.final_deaths)], ["Kills", n(s.kills)], ["Deaths", n(s.deaths)],
            ["Beds broken", n(s.beds_broken)], ["Beds lost", n(s.beds_lost)],
            ["Clutch wins", n(s.clutch_wins), "Games won after the bed was broken"],
            ["Time played", durationText(val(s.played_seconds))],
        ]],
        ["Ratios", [
            ["Win %", pctText(val(s.win_rate))], ["WLR", statEl("wlr", val(s.wlr))], ["FKDR", statEl("fkdr", val(s.fkdr))],
            ["KDR", statEl("kdr", val(s.kdr))], ["BBLR", statEl("bblr", val(s.bblr)), "Beds broken / beds lost"],
            ["Bed lost %", pctText(val(s.bed_lost_rate)), "Games the bed was broken in"],
            ["Clutch %", pctText(val(s.clutch_rate)), "Games won after the bed was broken, out of the games it was broken in"],
            ["Avg game", durationText(val(s.avg_seconds)), "Games stayed in until the end"],
        ]],
        ["Per game", [
            ["Finals", dec(val(s.finals_pg))], ["Final deaths", dec(val(s.final_deaths_pg))], ["Kills", dec(val(s.kills_pg))],
            ["Deaths", dec(val(s.deaths_pg))], ["Beds", dec(val(s.beds_pg))],
        ]],
        ["Lobbies", [
            ["Opp star", s.opp_star === null ? null : starEl(s.opp_star), "Average star of everyone outside the team"],
            ["Opp FKDR", statEl("fkdr", s.opp_fkdr), "Average FKDR of everyone outside the team, each capped at 20"],
            ["Tagged %", pctText(s.tagged_rate), "Games with a tagged player outside the team"],
            ["Tagged / game", dec(s.tagged_pg)], ["Nicks / game", dec(s.nicks_pg)],
            ["Met before / game", dec(s.seen_pg), "Players outside the team met in an earlier game"],
            ["Win % with tagged", pctText(s.wr_tagged)], ["Win % without", pctText(s.wr_clean)],
        ], "everyone outside their team"],
    ];
}

// the player window keeps its own time frame, group, column set, metric and bucket
const pm = { tab: "overview", frame: "all", group: "map", cols: "totals", metric: "fkdr", bucket: "game" };
const PM_TABS = [["overview", "Overview"], ["hypixel", "Hypixel stats"], ["games-stats", "Game stats"],
                 ["breakdown", "Maps & modes"], ["trend", "Trends"], ["history", "History"], ["games", "Games"]];
const PM_FRAMES = [["all", "All"], ["month", "This month"], ["week", "This week"], ["today", "Today"]];

function pmSince() {
    const d = localMidnight(new Date());
    if (pm.frame === "today") return { since: d.toISOString() };
    if (pm.frame === "week") { d.setDate(d.getDate() - (d.getDay() + 6) % 7); return { since: d.toISOString() }; }
    if (pm.frame === "month") { d.setDate(1); return { since: d.toISOString() }; }
    return {};
}

function segOf(options, current, onPick) {
    const seg = el("div", "seg");
    options.forEach(([key, label]) => {
        const b = el("button", key === current ? "active" : "", label);
        b.type = "button";
        b.onclick = () => onPick(key);
        seg.appendChild(b);
    });
    return seg;
}

let pmCurrent = null;  // {info, ctx, nick}

function renderPlayer(info, ctx, nick) {
    pmCurrent = { info, ctx, nick };
    const content = document.getElementById("playerContent");
    content.innerHTML = "";
    const s = info.stats;
    const isNick = nick || (!info.uuid && !s);

    // header
    const hero = el("div", "profile-hero");
    const img = el("img", "profile-head");
    img.src = isNick ? defaultHead : `https://api.mcheads.org/head/${encodeURIComponent(info.uuid || info.username)}/80`;
    img.onerror = function () { this.onerror = null; this.src = defaultHead; };
    img.alt = "";
    const id = el("div");
    const name = el("div", "profile-name");
    if (s && s.star !== null) name.appendChild(starEl(s.star));
    const rank = rankEl(s && s.rank);
    if (rank) name.appendChild(rank);
    name.appendChild(el("span", "", info.username));
    const main = mainEl(info.main);
    if (main) {
        openPlayerOn(main.querySelector("a"), info.main.name, info.main.uuid, false);
        name.appendChild(main);
    }
    if (isNick) name.appendChild(nickBadge());
    id.appendChild(name);
    if (info.tag) {
        const t = el("div", "pm-line");
        const added = info.tag.added_on ? new Date(info.tag.added_on).toISOString().slice(0, 19).replace("T", " ") : null;
        t.append(tagEl(info.tag.tag, { nick: info.tag.nick }), ` ${info.tag.notes || ""} `,
                 el("span", "pm-note", `added by ${whoText(info.tag.added_by, info.tag.added_by_name)} · ${localTime(added, true)}`));
        id.appendChild(t);
    }
    const urchin = info.urchin_tags;
    if (urchin) {
        const u = el("div", "pm-line");
        u.appendChild(el("span", "pm-note", "Urchin: "));
        if (urchin.tags.length) {
            urchin.tags.forEach(x => {
                const tip = [x.reason, x.added_by && `added by ${x.added_by}`,
                             x.added_on && new Date(x.added_on).toLocaleDateString(),
                             x.expires_at && `expires ${new Date(x.expires_at).toLocaleDateString()}`].filter(Boolean).join(" · ");
                u.append(tagEl(x.type, { nick: isNick, title: tip }), " ");
                if (x.reason) u.append(el("span", "", `${x.reason} `));
            });
        } else {
            u.appendChild(mcSpan("no tags", "a"));
        }
        u.appendChild(el("span", "pm-note", ` · checked ${localTime(urchin.fetched_at, true)}`));
        id.appendChild(u);
    }
    if (info.lookup_status) id.appendChild(el("div", "pm-note pm-lookup-status", info.lookup_status));
    const actions = el("div", "pm-actions");
    const filter = el("a", "btn btn-gray btn-small", playerModalHooks.showGames ? "Show their games on the page" : "Their games");
    filter.href = `${GAMES_URL}?player=${encodeURIComponent(info.uuid || info.username)}`;
    if (playerModalHooks.showGames) filter.onclick = e => {
        e.preventDefault();
        closeModal("playerModal");
        closeModal("gameModal");
        playerModalHooks.showGames(info);
    };
    actions.appendChild(filter);
    const skin = ctx && ctx.entry && ctx.entry.skin_hash || (info.skins[0] && info.skins[0].hash);
    if (isNick && skin) {
        const d = el("a", "btn btn-gray btn-small", "Denick by skin");
        d.href = `${DENICK_URL}?hash=${encodeURIComponent(skin)}&nick=${encodeURIComponent(info.username)}`;
        actions.appendChild(d);
    }
    if (playerModalHooks.actions) playerModalHooks.actions(info, actions, rerender);
    id.appendChild(actions);
    if (playerModalHooks.header) playerModalHooks.header(info, id);
    hero.append(img, id);
    content.appendChild(hero);

    const tabs = el("div", "tabs pm-tabs");
    const body = el("div", "pm-body");
    PM_TABS.forEach(([key, label]) => {
        const b = el("button", key === pm.tab ? "active" : "", label);
        b.type = "button";
        b.onclick = () => { pm.tab = key; renderPlayer(info, ctx, nick); };
        tabs.appendChild(b);
    });
    content.append(tabs, body);
    PM_RENDER[pm.tab](body, info, ctx, isNick);
}

const rerender = () => renderPlayer(pmCurrent.info, pmCurrent.ctx, pmCurrent.nick);

function frameBar(extra = []) {
    const bar = el("div", "pm-bar");
    bar.appendChild(segOf(PM_FRAMES, pm.frame, f => { pm.frame = f; rerender(); }));
    extra.forEach(x => bar.appendChild(x));
    return bar;
}

// shows "Loading..." until loader(box) has filled a fresh box, then swaps it in
async function pmLoad(body, loader) {
    const waiting = el("div", "pm-note", "Loading...");
    body.appendChild(waiting);
    const box = el("div");
    try {
        await loader(box);
        waiting.replaceWith(box);
    } catch (error) {
        waiting.textContent = `Could not load: ${error.message}`;
    }
}

const who = info => info.uuid || info.username;

const PM_RENDER = {
    overview(body, info, ctx, isNick) {
        if (ctx && ctx.game && ctx.entry) body.appendChild(thisGameSection(ctx.game, ctx.entry));
        const s = info.stats;
        const now = el("div", "pm-section");
        now.appendChild(pmTitle("Right now", s ? `Hypixel stats as of ${localTime(s.updated_at, true)}` : ""));
        if (isNick && !s) {
            now.appendChild(pmLine(mcSpan("Nicked", "5"), " - their real stats can't be looked up."));
            if (info.main) {
                const link = el("a", "player-link", info.main.name);
                openPlayerOn(link, info.main.name, info.main.uuid, false);
                now.appendChild(pmLine(info.main.confirmed === true ? mcSpan("Confirmed: ", "a") : "Likely ", link, ` (${mainHow(info.main)})`));
            } else {
                now.appendChild(pmLine(mcSpan("Not denicked yet. Try the skin search, or their final / bed count on the Denick page.", "8")));
            }
        }
        const d = info.daily, w = info.weekly;
        now.appendChild(statSections([[
            "Key stats", [
                ["Star", s && s.star !== null ? starEl(s.star) : null], ["FKDR", statEl("fkdr", s && s.fkdr)],
                ["WLR", statEl("wlr", s && s.wlr)], ["Final kills", statEl("finals", s && s.finals)],
                ["Winstreak", winstreakEl(s)], ["First login", s && s.first_login ? ageEl(s.first_login) : null],
                ["Finals today", statEl("finals", d && d.finals, "daily")], ["FKDR today", statEl("fkdr", d && d.fkdr, "daily")],
                ["Finals this week", statEl("finals", w && w.finals, "weekly")], ["FKDR this week", statEl("fkdr", w && w.fkdr, "weekly")],
            ], "all of them under Hypixel stats"]]));
        const tagged = info.games.find(g => g.tags && g.tags.length);
        if (tagged) now.appendChild(pmLine(`Tagged by the mod's lists (${localTime(tagged.timestamp)}): `, tagList(tagged.tags, { nick: isNick })));
        if (info.skins.length) {
            const skins = pmLine("Skins: ");
            info.skins.slice(0, 5).forEach((k, i) => {
                const a = el("a", "player-link", `${k.hash.slice(0, 10)}…`);
                a.href = `${DENICK_URL}?hash=${k.hash}`;
                a.title = `seen ${k.times}x, last ${localTime(k.last_seen)}`;
                if (i) skins.append(", ");
                skins.appendChild(a);
            });
            now.appendChild(skins);
        }
        body.appendChild(now);

        const t = info.game_totals || {};
        const seen = el("div", "pm-section");
        seen.appendChild(pmTitle("In submitted games", t.games ? `seen ${n(t.games)} times, last ${localTime(t.last_seen, true)}` : "never seen"));
        if (t.games) {
            pmLoad(seen, async box => {
                const data = await api("/games/summary", { json: { player: who(info), tz: TZ } });
                const s2 = data.summary;
                box.appendChild(statSections([["Their numbers", [
                    ["Games", n(s2.games)], ["Win %", pctText(s2.win_rate)], ["FKDR", statEl("fkdr", s2.games ? s2.fkdr : null)],
                    ["Finals / game", dec(s2.finals_pg)], ["Beds / game", dec(s2.beds_pg)],
                    ["Clutch %", pctText(s2.clutch_rate)], ["Bed lost %", pctText(s2.bed_lost_rate)],
                    ["Avg game", durationText(s2.avg_seconds)],
                ], "every number under Game stats"]]));
            });
        }
        body.appendChild(seen);
        if (info.versus.length) {
            const v = el("div", "pm-section");
            v.appendChild(pmTitle("Met by", info.versus.map(x => `${whoText(x.user, x.name)} ${x.games}×`).join(" · ") + " (details under History)"));
            body.appendChild(v);
        }
    },

    hypixel(body, info) {
        const as = x => x && x.as_of ? `as of ${localTime(x.as_of, true)}` : "not submitted yet";
        body.appendChild(statSections([
            ["Overall", hypixelItems(info.stats, "overall"), info.stats ? `as of ${localTime(info.stats.updated_at, true)}` : "not submitted yet"],
            ["Today", hypixelItems(info.daily, "daily"), as(info.daily)],
            ["This week", hypixelItems(info.weekly, "weekly"), as(info.weekly)],
        ]));
        body.appendChild(statsNote(info, next => renderPlayer(next, pmCurrent.ctx, pmCurrent.nick)));
        if (info.history && info.history.length > 1) {
            const h = el("div", "pm-section");
            h.appendChild(pmTitle("Recorded history", "every change the server saw (used by the denicker)"));
            const table = el("table", "compact");
            const tb = el("tbody");
            tb.appendChild(row(["When", "Star", "Finals", "Beds", "Wins", "FKDR"].map(x => el("th", "", x))));
            info.history.slice(0, 15).forEach(r => tb.appendChild(row([localTime(r.at, true), cell(starEl(r.star)),
                cell(n(r.finals), "num"), cell(n(r.beds), "num"), cell(n(r.wins), "num"), cell(statEl("fkdr", r.fkdr), "num")])));
            table.appendChild(tb);
            const wrap = el("div", "table-wrapper");
            wrap.appendChild(table);
            h.appendChild(wrap);
            body.appendChild(h);
        }
    },

    "games-stats"(body, info) {
        body.appendChild(frameBar());
        pmLoad(body, async box => {
            const data = await api("/games/summary", { json: { player: who(info), tz: TZ, ...pmSince() } });
            if (!data.summary.games) { box.textContent = "No games in this time frame."; return; }
            box.appendChild(el("div", "pm-note", `${n(data.summary.games)} games, ${localTime(data.first, true)} – ${localTime(data.last, true)}. Their own numbers in every game they were seen in, from anyone's submissions.`));
            box.appendChild(statSections(gameStatSections(data.summary)));
        });
    },

    breakdown(body, info) {
        body.appendChild(frameBar([
            segOf(Object.entries(GROUP_NAMES), pm.group, k => { pm.group = k; rerender(); }),
            segOf([["totals", "Totals"], ["ratios", "Ratios"], ["pergame", "Per game"], ["lobbies", "Lobbies"]], pm.cols,
                  k => { pm.cols = k; rerender(); }),
        ]));
        pmLoad(body, async box => {
            const data = await api("/games/breakdown", { json: { player: who(info), tz: TZ, group: pm.group, ...pmSince() } });
            const cols = COLUMN_SETS[pm.cols];
            const table = el("table", "compact");
            const thead = el("thead"), hr = el("tr");
            [[GROUP_NAMES[pm.group]], ...cols].forEach((c, i) => {
                const th = el("th", i ? "num" : "", c[0]);
                if (COLUMN_TIPS[c[0]]) th.title = COLUMN_TIPS[c[0]];
                hr.appendChild(th);
            });
            thead.appendChild(hr);
            const tb = el("tbody");
            if (!data.rows.length) emptyRow(tb, cols.length + 1, "No games in this time frame.");
            data.rows.forEach(r => tb.appendChild(row([r.key, ...cols.map(c => cell(c[1](r), "num"))])));
            if (data.rows.length) tb.appendChild(row([el("b", "", "All games"), ...cols.map(c => cell(c[1](data.all), "num"))], "total-row"));
            table.append(thead, tb);
            const wrap = el("div", "table-wrapper");
            wrap.appendChild(table);
            box.appendChild(wrap);
        });
    },

    trend(body, info) {
        body.appendChild(frameBar([
            segOf(Object.entries(METRICS).map(([k, m]) => [k, m.label]), pm.metric, k => { pm.metric = k; rerender(); }),
            segOf([["game", "Game"], ["day", "Day"], ["week", "Week"], ["month", "Month"]], pm.bucket, k => { pm.bucket = k; rerender(); }),
        ]));
        pmLoad(body, async box => {
            const data = await api("/games/trend", { json: { player: who(info), tz: TZ, bucket: pm.bucket, ...pmSince() } });
            const metric = METRICS[pm.metric];
            const chart = el("div", "pm-chart");
            box.appendChild(chart);
            body.appendChild(box);  // in the page first, so the chart can measure its width
            lineChart(chart, data.points.map(p => ({
                label: p.label, value: p[pm.metric],
                tip: [p.label, `${metric.label}: ${metric.fmt(p[pm.metric])}`, `${p.games} games · ${p.wins}W ${p.losses}L`,
                      pm.bucket === "game" ? "Click to open this game" : ""].filter(Boolean),
                onClick: pm.bucket === "game" ? () => openGame(p.game) : null,
            })), { average: data.average[pm.metric], format: metric.fmt, percent: metric.percent, time: metric.time });
            box.appendChild(el("div", "chart-caption", pm.bucket === "game"
                ? "Each dot is the average of their last 10 games. The dashed line is the average over the time frame."
                : `Each dot is every game they played that ${pm.bucket}. The dashed line is the average over the time frame.`));
        });
    },

    history(body, info) {
        if (!info.versus.length) {
            body.appendChild(pmLine("No website user has a submitted game with them."));
            return;
        }
        body.appendChild(el("div", "pm-note", "From the games each user submitted, compared to that user's usual win rate (like the mod's \"History with you\")."));
        const grid = el("div", "pm-versus-grid");
        info.versus.forEach(v => grid.appendChild(versusSection(v)));
        body.appendChild(grid);
    },

    games(body, info) {
        body.appendChild(el("div", "pm-note", info.games.length >= 100 ? "Their latest 100 games. Click one to open it." : "Click a game to open it."));
        body.appendChild(playerGamesTable(info));
    },
};

async function openPlayer(name, uuid, nick, ctx) {
    try {
        const info = await api("/stats/query", { json: { user: uuid || name } });
        pm.tab = "overview";
        renderPlayer(info, ctx, nick);
        openModal("playerModal");
        document.querySelector("#playerModal .modal-box").scrollTop = 0;
    } catch (error) {
        alert(`Could not load ${name}: ${error.message}`);
    }
}

/**
 * Look any player up by name or uuid, blacklisted or not: shows what the server has right away, then, if the
 * user added Hypixel / Urchin keys in Settings, fetches their latest stats and Urchin tags and shows those.
 */
async function lookupPlayer(name) {
    let info;
    try {
        info = await api("/stats/query", { json: { user: name } });
    } catch (error) {
        alert(`Could not look up ${name}: ${error.message}`);
        return;
    }
    if (!info.uuid && !info.tag && !info.stats && !info.games.length) {
        alert(`No Minecraft account is named ${name} (or Mojang couldn't be reached).`);
        return;
    }
    const can = info.can_refresh || {};
    const fetching = info.uuid && (can.overall || can.periods);
    info.lookup_status = fetching ? `Fetching their latest ${[can.overall && "Hypixel stats", can.tags && "Urchin tags"]
        .filter(Boolean).join(" and ")}...` : info.uuid ? "Add your Hypixel or Urchin key in Settings to fetch their latest stats and tags." : "";
    pm.tab = "overview";
    renderPlayer(info, null, false);
    openModal("playerModal");
    document.querySelector("#playerModal .modal-box").scrollTop = 0;
    if (!fetching) return;
    let next = null, status = "";
    try {
        next = await api("/stats/refresh", { json: { user: info.uuid } });
        const failed = [...new Set(Object.values(next.errors || {}))];
        status = failed.length ? `Partly updated: ${failed.join("; ")}` : "";
    } catch (error) {
        // inside the per-player cooldown the saved data is already from the last minute
        status = /less than a minute ago/.test(error.message) ? "" : `Showing saved data: ${error.message}`;
    }
    if (!pmCurrent || pmCurrent.info !== info) return;  // they opened someone else meanwhile
    const shown = next || info;
    shown.lookup_status = status;
    renderPlayer(shown, pmCurrent.ctx, pmCurrent.nick);
}

