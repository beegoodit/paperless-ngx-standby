"use strict";
const $ = (id) => document.getElementById(id);
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
// Times are shown as the server recorded them, in its own time zone.
const when = (iso) => {
  const [year, month, day] = iso.slice(0, 10).split("-").map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  const name = date.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" });
  return `${name}, ${iso.slice(11, 16)}`;
};
const took = (seconds) => seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
const ago = (hours) => hours < 1 ? "less than an hour ago" : hours < 48 ? `${plural(Math.round(hours), "hour")} ago` : `${Math.round(hours / 24)} days ago`;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function load(name) {
  const response = await fetch(`data/${name}`, { cache: "no-store" });
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`Server answered ${response.status}`);
  return response.text();
}

function judge(runs, status) {
  const maxAge = Number(status.max_age_hours) || 26;
  const latest = runs[0];
  const good = runs.find((run) => run.result === "ok");
  if (status.state === "promoted") {
    return ["warn", "This is the main archive now", "Syncs are blocked, so nothing overwrites it. There is no standby copy."];
  }
  if (!latest) return ["warn", "No sync yet", "The first sync has not run."];
  if (!good) return ["bad", "No good copy", `No recorded sync has worked. Last error: ${latest.error}`];
  const finished = Date.parse(good.started) + good.seconds * 1000;
  const hours = (Date.now() - finished) / 3600000;
  const copy = `${plural(good.documents, "document")}, copied ${ago(hours)} (${when(good.started)}).`;
  if (hours > maxAge) return ["bad", "Backup is too old", `${copy} A sync is expected every ${maxAge} hours.`];
  if (latest !== good) return ["warn", "Last sync failed", `The standby still has the previous copy: ${copy}`];
  return ["ok", "Backup OK", copy];
}

function changes(run) {
  const parts = [];
  if (run.added) parts.push(`${run.added} new`);
  if (run.removed) parts.push(`${run.removed} removed`);
  return parts.join(", ") || "No changes";
}

function row(run) {
  const ok = run.result === "ok";
  const line = element("tr", undefined, ok ? "" : "failed-run");
  const result = element("td", ok ? "OK" : "Failed", ok ? "ok" : "failed");
  if (!ok) result.append(element("span", run.error.split("\n")[0], "reason"));
  const documents = element("td", ok ? run.documents : "", "num");
  if (ok) documents.dataset.unit = " documents";
  const button = element("button", "Log");
  button.setAttribute("aria-label", `Log of ${when(run.started)}`);
  button.addEventListener("click", () => showLog(run));
  const last = element("td");
  last.append(button);
  line.append(element("td", when(run.started)), result, documents,
    element("td", ok ? changes(run) : ""), element("td", took(run.seconds), "num"), last);
  return line;
}

async function showLog(run) {
  $("log-title").textContent = when(run.started);
  $("log-text").textContent = "Loading";
  $("log").showModal();
  try {
    $("log-text").textContent = (await load(`logs/${run.log}`)) ?? "This log no longer exists.";
  } catch (error) {
    $("log-text").textContent = `The log could not be loaded. ${error.message}`;
  }
}

async function refresh() {
  try {
    const [history, statusText] = await Promise.all([load("history.jsonl"), load("status.json")]);
    const runs = (history ?? "").split("\n").filter(Boolean).map((line) => JSON.parse(line)).reverse();
    const status = statusText ? JSON.parse(statusText) : {};
    const [level, headline, detail] = judge(runs, status);
    $("now").dataset.level = level;
    $("headline").textContent = headline;
    $("detail").textContent = detail;
    document.title = `${headline} · Paperless standby`;
    $("empty").hidden = runs.length > 0;
    $("runs").hidden = runs.length === 0;
    $("runs").tBodies[0].replaceChildren(...runs.map(row));
    const settings = statusText ? [
      ["Copies from", status.primary],
      ["Paperless version", status.paperless_version],
      ["Too old after", `${status.max_age_hours} hours`],
      ["Stops if documents drop by", `${status.max_shrink_percent} %`],
      ["Time zone", status.timezone],
    ] : [["Settings", "Shown after the next sync"]];
    $("settings").replaceChildren(...settings.flatMap(([name, value]) => [element("dt", name), element("dd", value || "Unknown")]));
  } catch (error) {
    $("now").dataset.level = "warn";
    $("headline").textContent = "Status unknown";
    $("detail").textContent = `The sync data could not be loaded. ${error.message}`;
  }
}

refresh();
setInterval(() => { if (!$("log").open) refresh(); }, 60000);
