// ==UserScript==
// @name         Parcel Master: DPD
// @namespace    parcel-master
// @version      5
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
// that view by itself, and each change is passed on. The script asks DPD
// nothing by itself, leaves the recipient's name and address out and sends
// nothing anywhere else.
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

  // A part of the page by its name; the live view has its own of some.
  function part(name) {
    return document.getElementById(PREFIX + name) || document.getElementById(PREFIX + LIVE + name);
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
    const dated = /(\d{1,2})\.(\d{1,2})\./.exec(words);
    if (/(^|[^a-zäöü])(heute|today)(?![a-zäöü])/i.test(words)) {
      // today, as the day stands
    } else if (dated) {
      day.setMonth(Number(dated[2]) - 1, Number(dated[1]));
      if (day.getTime() < Date.now() - 60 * 86400000) day.setFullYear(day.getFullYear() + 1);
    } else if (/(^|[^a-zäöü])(?<!guten\s)(morgen|tomorrow)(?![a-zäöü])/i.test(words)) {
      day.setDate(day.getDate() + 1); // "morgen", not the greeting
    } else {
      return null; // a day the script cannot name
    }
    const on = day.getFullYear() + "-" + pad(day.getMonth() + 1) + "-" + pad(day.getDate()) + "T";
    return { from: on + pad(found[1]) + ":" + found[2], to: on + pad(found[3]) + ":" + found[4] };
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
    const picked = document.querySelector('a.btnSelectParcel.active input[id*="hidParcelNo"]');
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
        history.push({
          when: date[3] + "-" + pad(date[2]) + "-" + pad(date[1]) + "T" + pad(time[1]) + ":" + time[2],
          text: words,
          place: text(part(scans + "Location_" + index)),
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
      for (const entry of document.querySelectorAll("a.btnSelectParcel")) {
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
          known = (answer.tracked || []).includes(number)
            ? "tracked"
            : (answer.suggested || []).includes(number)
              ? "suggested"
              : "unknown";
          paint();
        } catch (error) {
          // Not our server's answer, such as a login page in front of it.
        }
      },
      onerror: () => console.warn("Parcel Master: could not reach " + SERVER),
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

  function look() {
    const found = read();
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

  look();
  setInterval(look, 5000);
})();
