// ==UserScript==
// @name         Parcel Master: DPD
// @namespace    parcel-master
// @version      10
// @description  Passes what DPD's parcel page shows you on to your Parcel Master and adds a button that takes the parcel.
// @match        https://my.dpd.de/*
// @grant        GM_xmlhttpRequest
// @connect      __HOST__
// @run-at       document-idle
// ==/UserScript==

// DPD shows a parcel's steps with their days on this page and, to who entered
// the postal code, its scans with time and place once the history is opened,
// the postal code, its state and the van on a map. This script reads from what
// the page displays and hands it to your own server: the parcel number, the
// steps, the sender's name, the state in DPD's words, when it was delivered,
// and, on the delivery day, the delivery window (from the driver's message or
// the live view), the stops left, and where the van and the destination are. The page renews
// that view by itself, and each change is passed on. By itself the script
// asks DPD nothing. Only with "Look again by itself" switched on in Parcel
// Master's settings does it load the page of a parcel you follow again every
// few minutes, in your own session, to keep state, window and van up to date;
// it never goes past a captcha and stops where DPD asks for one. It leaves the
// recipient's name and address out and sends nothing anywhere else.
(function () {
  "use strict";
  const SERVER = "__SERVER__";
  const PREFIX = "ContentPlaceHolder1_";
  const LIVE = "modLiveTracking_"; // the live view keeps its parts under this name
  const german = (document.documentElement.lang || navigator.language || "").startsWith("de");
  const TEXT = german
    ? { take: "In Parcel Master importieren", taken: "In Parcel Master ✓", wait: "Vorgeschlagen in Parcel Master · jetzt importieren", going: "In Zustellung" }
    : { take: "Import into Parcel Master", taken: "In Parcel Master ✓", wait: "Suggested in Parcel Master · import now", going: "Out for delivery" };
  let parcel = null; // what the page shows right now
  let others = []; // the other parcels in the page's list
  let known = ""; // "tracked" | "suggested" | "unknown"
  let last = "";
  let root = document; // where the parts are read from: the page, or a copy just loaded
  let follow = false; // the server's word that this parcel is to be looked after
  let fresh = null; // the parcel as its page showed it when loaded last
  let freshAt = 0; // when that was
  let screen = ""; // what the page itself showed last
  let screenAt = 0; // since when it shows that
  let loadedAt = 0;
  let loading = false;
  let halted = false; // DPD wanted something from a person: no more loading
  let failures = 0;

  // A part of the page by its name; the live view has its own of some.
  function part(name) {
    return root.getElementById(PREFIX + name) || root.getElementById(PREFIX + LIVE + name);
  }

  function text(node) {
    return node ? node.textContent.replace(/\s+/g, " ").trim() : "";
  }

  // A place the page keeps in two hidden fields; "0" stands for "none".
  function spot(name) {
    const lat = Number((part("hidPos" + name + "Lat") || {}).value);
    const lng = Number((part("hidPos" + name + "Lng") || {}).value);
    return Number.isFinite(lat) && Number.isFinite(lng) && (lat !== 0 || lng !== 0) ? [lat, lng] : null;
  }

  function pad(value) {
    return String(value).padStart(2, "0");
  }

  // A delivery window in the page's words, as two local times: "Heute,
  // 13:54-14:54" in the live view, "heute zwischen 14:08 und 14:38 Uhr" in
  // the driver's message.
  function hours(words) {
    const found = /(\d{1,2}):(\d{2})\s*(?:Uhr\s*)?(?:[-–]|und|and|bis|to)\s*(\d{1,2}):(\d{2})/i.exec(words);
    if (!found) return null;
    const day = new Date();
    // The day named last before the hours is theirs: "heute verpasst, komme
    // morgen zwischen 10:00 und 12:00" means tomorrow. "Guten Morgen" names none.
    const named = /(?<![a-zäöü])(heute|today)(?![a-zäöü])|(?<![a-zäöü])(?<!guten\s)(morgen|tomorrow)(?![a-zäöü])|(\d{1,2})\.(\d{1,2})\./gi;
    let on = null;
    for (const hit of words.slice(0, found.index).matchAll(named)) on = hit;
    if (!on) for (const hit of words.matchAll(named)) on = on || hit;
    if (!on) return null; // a day the script cannot name
    if (on[2]) {
      day.setDate(day.getDate() + 1);
    } else if (on[3]) {
      day.setMonth(Number(on[4]) - 1, Number(on[3]));
      if (day.getTime() < Date.now() - 60 * 86400000) day.setFullYear(day.getFullYear() + 1);
    }
    const date = day.getFullYear() + "-" + pad(day.getMonth() + 1) + "-" + pad(day.getDate()) + "T";
    return { from: date + pad(found[1]) + ":" + found[2], to: date + pad(found[3]) + ":" + found[4] };
  }

  // The driver's message names the closest window, then the live view, then
  // the line below the parcel's name.
  function span() {
    for (const name of ["labParcelMessage", "labParcelDeliveryDateTxt", "labDeliveryDate"]) {
      const found = hours(text(part(name)));
      if (found) return found;
    }
    return null;
  }

  // The parcel as the page shows it, or null where it shows none.
  function read() {
    const asked = new URLSearchParams(location.search).get("parcelno") || "";
    const picked = root.querySelector('a.btnSelectParcel.active input[id*="hidParcelNo"]');
    const number = ((part("hidParcelNo") || {}).value || text(part("labParcelNo")) || (picked || {}).value || asked).replace(/\s/g, "");
    if (!/^\d{14}$/.test(number)) return null;
    // Before the postal code is entered the page lists the five steps of a
    // parcel's way; those it has taken carry their day.
    const steps = [];
    for (const name of ["Start", "OnTheRoad", "DeliveryDepot", "CarLoad", "Delivered"]) {
      const words = text(part("labStatus" + name));
      const day = text(part("labStatus" + name + "Date"));
      if (words && /^\d{1,2}\.\d{1,2}\.$/.test(day)) steps.push({ step: name, text: words, day: day });
    }
    // The scans with time and place, once the parcel's history has been opened.
    const history = [];
    const scans = "modScanHistory_repScanHistory_labScan";
    if (text(part("modScanHistory_labScanHistorySub")).replace(/\s/g, "") === number) {
      for (let index = 0; index < 40; index++) {
        const date = /(\d{1,2})\.(\d{1,2})\.(\d{4})/.exec(text(part(scans + "Date_" + index)));
        const time = /(\d{1,2}):(\d{2})/.exec(text(part(scans + "Time_" + index)));
        const words = text(part(scans + "Status_" + index));
        if (!date || !time || !words) break;
        // "More info" tells why a delivery failed. Below other scans it may name
        // who signed for the parcel, so it is read for a failed one only.
        const failed = /nicht|konnte|verweiger|not |unable|refus/i.test(words);
        const more = failed ? text(part("modScanHistory_repScanHistory_labMoreInfoDescription_" + index)) : "";
        history.push({
          when: date[3] + "-" + pad(date[2]) + "-" + pad(date[1]) + "T" + pad(time[1]) + ":" + time[2],
          text: words,
          place: text(part(scans + "Location_" + index)),
          more: more.slice(0, 300),
        });
      }
    }
    const van = spot("Car");
    const left = /\d{1,3}/.exec(text(part("labParcelStop")));
    const stops = left ? Number(left[0]) : null;
    const slot = span();
    // The state in DPD's words: below the bar, else the last step, else the
    // parcel's line in the list. A van on its round says it without words.
    let status = text(part("labDeliveryStatus")) || (steps.length ? steps[steps.length - 1].text : "");
    if (!status) {
      for (const entry of root.querySelectorAll("a.btnSelectParcel")) {
        const own = ((entry.querySelector('input[id*="hidParcelNo"]') || {}).value || "").replace(/\s/g, "");
        if (own === number) status = text(entry.querySelector(".parcelDeliveryStatus")).split(" - ")[0];
      }
    }
    if (!status && (van || stops !== null)) status = TEXT.going;
    if (!status && !slot) return null;
    // The driver's note: its first line is the news, the lines after it name
    // who took the parcel and when. Only the first line and the time are read.
    const note = part("labParcelMessageRating");
    const first = note && note.firstChild && note.firstChild.nodeType === Node.TEXT_NODE
      ? note.firstChild.textContent.replace(/\s+/g, " ").trim()
      : "";
    const when = /\b(\d{1,2})\.(\d{1,2})\.(\d{4}),?\s+(\d{1,2}):(\d{2})\b/.exec(text(note));
    // What the driver says before the parcel is handed over, such as that
    // nobody was met: again the first line only.
    const said = part("labParcelMessage");
    const message = said && said.firstChild && said.firstChild.nodeType === Node.TEXT_NODE
      ? said.firstChild.textContent.replace(/\s+/g, " ").trim().slice(0, 300)
      : "";
    const stage = /status_(\d+)\./.exec((part("imgDeliverStatus") || {}).src || "");
    // Which parts the page shows, by name only: tells what else there is to read.
    const parts = [];
    for (const box of [part("panParcelInfo") || part("panNoAuthorization"), part("panLiveTracking")]) {
      if (!box) continue;
      for (const node of box.querySelectorAll('[id^="' + PREFIX + '"]')) {
        if (parts.length < 80) parts.push(node.id.slice(PREFIX.length));
      }
    }
    return {
      number: number,
      sender: text(part("labParcelName")) || text(part("labParcelFromHead")),
      status: status,
      steps: steps,
      history: history,
      stage: stage ? Number(stage[1]) : null,
      note: first,
      message: message,
      when: when ? when[3] + "-" + when[2].padStart(2, "0") + "-" + when[1].padStart(2, "0") + "T" + when[4].padStart(2, "0") + ":" + when[5] : "",
      van: van,
      home: van ? spot("House") : null, // only of use next to the van
      window: slot,
      stops: stops,
      parts: parts,
    };
  }

  // The page's list of parcels: number and state of each, "Paket zugestellt - 26.11.2026".
  function listed(except) {
    const found = [];
    for (const entry of document.querySelectorAll("a.btnSelectParcel")) {
      const number = ((entry.querySelector('input[id*="hidParcelNo"]') || {}).value || "").replace(/\s/g, "");
      const status = text(entry.querySelector(".parcelDeliveryStatus")).split(" - ")[0];
      if (/^\d{14}$/.test(number) && number !== except && status && found.length < 9) {
        found.push({ number: number, status: status });
      }
    }
    return found;
  }

  // What could not be handed over is offered again half a minute later.
  function again() {
    setTimeout(() => (last = ""), 30000);
  }

  function send(take) {
    if (!parcel) return;
    const number = parcel.number;
    GM_xmlhttpRequest({
      method: "POST",
      url: SERVER + "/api/companion/de.dpd",
      headers: { "Content-Type": "application/json" },
      data: JSON.stringify({ payload: { parcels: [parcel, ...others] }, take: take ? [number] : [] }),
      onload: (response) => {
        try {
          const answer = JSON.parse(response.responseText);
          follow = (answer.follow || []).includes(number);
          known = (answer.tracked || []).includes(number)
            ? "tracked"
            : (answer.suggested || []).includes(number)
              ? "suggested"
              : "unknown";
          paint();
        } catch (error) {
          // Not our server's answer, such as a login page in front of it.
          again();
        }
      },
      onerror: () => {
        console.warn("Parcel Master: could not reach " + SERVER);
        again();
      },
    });
  }

  // The button sits above the parcel's box; in the corner if the page has none.
  function paint() {
    if (!known) return;
    let button = document.querySelector("button[data-parcel-master]");
    if (!button) {
      button = document.createElement("button");
      button.type = "button";
      button.dataset.parcelMaster = "1";
      button.addEventListener("click", (event) => {
        if (!event.isTrusted) return; // only a person takes a parcel
        button.disabled = true;
        send(true);
      });
    }
    const anchor = part("panParcelInfo") || part("panNoAuthorization") || part("panLiveTracking");
    const look =
      "display:block;width:fit-content;margin:12px 0;padding:10px 18px;border:0;border-radius:999px;" +
      "background:#4b45a8;color:#fff;font:inherit;font-weight:700;" +
      (anchor ? "" : "position:fixed;right:16px;bottom:16px;z-index:99999;") +
      (known === "tracked" ? "opacity:0.6;cursor:default;" : "cursor:pointer;");
    if (button.dataset.look !== look) {
      button.dataset.look = look; // no needless redraw
      button.style.cssText = look;
    }
    if (anchor) {
      if (anchor.previousElementSibling !== button) anchor.insertAdjacentElement("beforebegin", button);
    } else if (button.parentElement !== document.body) {
      document.body.appendChild(button);
    }
    button.disabled = known === "tracked";
    const label = known === "tracked" ? TEXT.taken : known === "suggested" ? TEXT.wait : TEXT.take;
    if (button.textContent !== label) button.textContent = label;
  }

  // The parcel's page, loaded again in the background: what it tells is newer
  // than a view that does not renew itself. Stops come from the live view only,
  // and the van from there while it is on screen.
  function merged(shown) {
    if (!fresh || fresh.number !== shown.number || Date.now() - freshAt > 20 * 60000) return shown;
    // The screen changed after the copy was loaded: then the screen is the newer word.
    if (screenAt > freshAt) return shown;
    // The live view keeps the van up to date by itself, with or without a count of stops.
    const live = !!document.getElementById(PREFIX + LIVE + "panLiveTracking") && shown.van;
    return Object.assign({}, shown, {
      status: fresh.status || shown.status,
      stage: fresh.stage === null ? shown.stage : fresh.stage,
      note: fresh.note || shown.note,
      message: fresh.message || shown.message,
      when: fresh.when || shown.when,
      window: fresh.window || shown.window,
      van: live ? shown.van : fresh.van,
      home: live ? shown.home : fresh.home,
      steps: fresh.steps.length ? fresh.steps : shown.steps,
      history: shown.history.length ? shown.history : fresh.history,
      sender: shown.sender || fresh.sender,
    });
  }

  // Only where the user switched it on, for a parcel they follow: every two
  // minutes while there is a van or a window, else every quarter of an hour.
  function loadAgain(shown) {
    if (!follow || halted || loading) return;
    const busy = shown.van || shown.window || shown.stops !== null || (fresh && (fresh.van || fresh.window));
    if (Date.now() - loadedAt < (busy ? 2 : 15) * 60000) return;
    loading = true;
    loadedAt = Date.now();
    fetch("/myparcel.aspx?parcelNo=" + shown.number, { credentials: "same-origin" })
      .then((response) => {
        // Sent on to a captcha, a login or an error page: that is for a person.
        if (!response.ok || new URL(response.url).pathname.toLowerCase() !== "/myparcel.aspx") {
          halted = true;
          return "";
        }
        return response.text();
      })
      .then((page) => {
        if (!page) return;
        failures = 0;
        root = new DOMParser().parseFromString(page, "text/html");
        try {
          const got = read();
          if (got && got.number === shown.number) {
            fresh = got;
            freshAt = Date.now();
          }
        } finally {
          root = document;
        }
      })
      .catch(() => {
        // No answer, or sent on to another site's login: after three in a row, leave it.
        failures += 1;
        if (failures >= 3) halted = true;
      })
      .then(() => {
        loading = false;
      });
  }

  function look() {
    const shown = read();
    if (shown) {
      if (parcel && shown.number !== parcel.number) {
        // Another parcel is on the page: what was allowed and loaded for the last one is not its.
        follow = false;
        fresh = null;
        screen = "";
      }
      // Only the page's word on the state counts here: the van and the stops move
      // all the time, and the window of the live view is the wider of the two.
      const now = JSON.stringify([shown.status, shown.note, shown.message, shown.when, shown.steps]);
      if (now !== screen) {
        screen = now;
        screenAt = Date.now();
      }
    }
    const found = shown ? merged(shown) : null;
    if (shown) loadAgain(shown);
    if (found) {
      const rest = listed(found.number);
      const body = JSON.stringify([found, rest]);
      if (body !== last) {
        last = body; // only what is new is passed on
        parcel = found;
        others = rest;
        send(false);
      }
    }
    paint();
  }

  // The parcel's own view was loaded this moment; any other view is not it.
  if (root.getElementById(PREFIX + "panParcelInfo")) loadedAt = Date.now();
  look();
  setInterval(look, 5000);
})();
