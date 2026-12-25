<script lang="ts">
  import { api } from "../lib/api";
  import { ago, dayLabel, etaLabel, eventTime, pickupLabel } from "../lib/format";
  import { t, tOr } from "../lib/i18n.svelte";
  import { dayDistance } from "../lib/time";
  import type { Parcel } from "../lib/types";
  import LiveMap from "./LiveMap.svelte";
  import Rail from "./Rail.svelte";
  import StatusTag from "./StatusTag.svelte";

  let {
    parcel,
    now,
    origin = "",
  }: { parcel: Parcel; now: Date; origin?: string } = $props();

  let copied = $state(false);
  // One panel at a time, so opening one never pushes the other button around.
  let panel = $state<"contents" | "history" | null>(null);

  // The bell answers at once. What the server says next counts again, so a bell
  // set elsewhere, or one the server did not take, shows as it really is.
  let bell = $state<boolean | null>(null);
  let answered = true; // no request for the bell is on its way
  const remind = $derived(bell ?? parcel.remind);
  const ongoing = $derived(!["delivered", "returned", "ready_for_pickup"].includes(parcel.status));

  $effect(() => {
    void parcel; // fresh from the server
    if (answered) bell = null;
    chose = false;
    failed = false;
  });

  async function toggleBell() {
    const wanted = !remind;
    bell = wanted;
    answered = false;
    try {
      await api.remind(parcel.id, wanted);
    } catch {
      bell = null;
    } finally {
      answered = true;
    }
  }

  function toggle(name: "contents" | "history") {
    panel = panel === name ? null : name;
  }

  async function copyNumber() {
    try {
      await navigator.clipboard.writeText(parcel.tracking_number);
      copied = true;
      setTimeout(() => (copied = false), 1800);
    } catch {
      // Without clipboard access the number stays selectable on the page.
    }
  }

  // Whose parcel it is, where the shop does not say: asked until answered.
  let choosing = $state(false);
  let chose = $state(false);
  let failed = $state(false);

  async function choose(carrier: string) {
    choosing = true;
    failed = false;
    try {
      await api.chooseCarrier(parcel.id, carrier);
      chose = true; // the next load of the list shows the parcel at its carrier
    } catch {
      failed = true; // the question stays, to be answered again
    } finally {
      choosing = false;
    }
  }

  const finished = $derived(parcel.status === "delivered" || parcel.status === "returned");
  const errorText = $derived(
    parcel.last_error
      ? tOr(`carrier_error.${parcel.last_error.code}`, t("carrier_error.unavailable"))
      : "",
  );
</script>

<div class="parcel">
  <div class="top">
    <div class="who">
      {#if origin && origin !== parcel.carrier_name}
        <span class="eyebrow">{t("shipment.through", { source: origin })}</span>
      {/if}
      <button
        type="button"
        class="number mono"
        onclick={copyNumber}
        title={t("shipment.copy")}
        aria-label="{t('shipment.copy')}: {parcel.tracking_number}"
      >
        {copied ? t("shipment.copied") : parcel.tracking_number}
      </button>
    </div>
    <div class="tags"><StatusTag status={parcel.status} /></div>
  </div>

  <Rail status={parcel.status} />

  <p class="facts mono">
    {#if parcel.pickup_deadline}
      <span
        class:alert={new Date(parcel.pickup_deadline) < now}
        class:warn={new Date(parcel.pickup_deadline) >= now &&
          dayDistance(new Date(parcel.pickup_deadline), now) <= 2}
      >
        {t("shipment.pickup_until", { date: dayLabel(new Date(parcel.pickup_deadline), now) })}
        · {pickupLabel(parcel.pickup_deadline, now)}
      </span>
    {:else if parcel.eta_from && !finished}
      <span>{t("shipment.eta", { date: etaLabel(parcel.eta_from, parcel.eta_to, now) })}</span>
    {/if}
    {#if parcel.live_lost && !parcel.stops && !finished}
      <span class="warn">{t("shipment.live_lost")}</span>
    {/if}
    {#if parcel.near && !finished}
      <span>{t("shipment.near")}</span>
    {:else if parcel.stops && !finished}
      <span>
        {parcel.stops.left <= 0
          ? t("shipment.stops_next")
          : parcel.stops.left === 1
            ? t("shipment.stops_one")
          : t(parcel.stops.about ? "shipment.stops_about" : "shipment.stops", {
              count: parcel.stops.left,
            })}
      </span>
    {/if}
    <span class="muted">
      {parcel.last_checked_at
        ? t("shipment.checked", { time: ago(parcel.last_checked_at, now) })
        : t("shipment.never_checked")}
    </span>
  </p>

  {#if parcel.description}
    <p class="description">
      {#if parcel.last_event_at}
        <span class="mono since">{eventTime(parcel.last_event_at, now)}</span>
      {/if}
      {parcel.description}{#if parcel.location}<span class="muted"> · {parcel.location}</span>{/if}
    </p>
  {/if}

  {#if parcel.map && !finished}
    <LiveMap van={parcel.map.van} home={parcel.map.home} />
    {#if parcel.map.at}
      <p class="mono since map-time">{t("shipment.map_at", { time: eventTime(parcel.map.at, now) })}</p>
    {/if}
  {/if}

  {#if parcel.choose_carrier?.length && !chose}
    <div class="hint alert choose">
      <span>{t("shipment.choose_carrier")}</span>
      {#if parcel.choose_carrier.some((candidate) => candidate.url)}
        <span class="micro">{t("shipment.choose_look")}</span>
        <span class="row">
          {#each parcel.choose_carrier as candidate}
            {#if candidate.url}
              <a
                class="chip carrier"
                class:tinted={!!candidate.colour}
                style:--brand={candidate.colour}
                href={candidate.url}
                target="_blank"
                rel="noopener noreferrer"
              >
                <span class="name">{candidate.name}</span>
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                  stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M15 3h6v6" /><path d="M10 14 21 3" />
                  <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
                </svg>
              </a>
            {/if}
          {/each}
        </span>
        <span class="micro">{t("shipment.choose_assign")}</span>
      {/if}
      <span class="row">
        {#each parcel.choose_carrier as candidate}
          <button type="button" class="chip" disabled={choosing} onclick={() => choose(candidate.id)}>
            {candidate.name}
          </button>
        {/each}
        <button type="button" class="chip" disabled={choosing} onclick={() => choose("")}>
          {t("shipment.keep_with", { service: parcel.site_name })}
        </button>
      </span>
      {#if failed}
        <span class="micro" role="alert">{t("error.generic")}</span>
      {/if}
    </div>
  {/if}
  {#if errorText}
    <p class="hint alert">{errorText}</p>
  {/if}

  <!-- The buttons keep their place; what they open appears below the row. -->
  <div class="row below">
    <!-- Who delivers it; the name opens the parcel on that service's website. -->
    {#if parcel.tracking_url}
      <a
        class="chip carrier"
        class:tinted={!!parcel.site_colour}
        style:--brand={parcel.site_colour}
        href={parcel.tracking_url}
        target="_blank"
        rel="noopener noreferrer"
        title={t("shipment.open_carrier", { carrier: parcel.site_name })}
        aria-label={t("shipment.open_carrier", { carrier: parcel.site_name })}
      >
        <span class="name">{parcel.site_name}</span>
        <svg width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor"
          stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M7 1.5h3.5V5" />
          <path d="M10.5 1.5 5.5 6.5" />
          <path d="M9 7.5v2.25c0 .4-.35.75-.75.75h-6c-.4 0-.75-.35-.75-.75v-6c0-.4.35-.75.75-.75H4.5" />
        </svg>
      </a>
    {:else}
      <!-- The label names who delivers; it wears a colour only when that is the same service. -->
      {@const own = parcel.carrier_name === parcel.site_name ? parcel.site_colour : null}
      <span class="chip carrier still" class:tinted={!!own} style:--brand={own}>
        <span class="name">{parcel.carrier_name}</span>
      </span>
    {/if}
    {#if parcel.contents.length}
      <button
        type="button"
        class="chip"
        aria-pressed={panel === "contents"}
        aria-expanded={panel === "contents"}
        onclick={() => toggle("contents")}
      >
        {t("shipment.contents")}
        <span class="count">{parcel.contents.length}</span>
      </button>
    {/if}
    <button
      type="button"
      class="chip"
      aria-pressed={panel === "history"}
      aria-expanded={panel === "history"}
      onclick={() => toggle("history")}
    >
      {t("shipment.history")}
      {#if parcel.events.length}<span class="count">{parcel.events.length}</span>{/if}
    </button>
    {#if ongoing && parcel.remind !== undefined}
      <button
        type="button"
        class="chip bell"
        class:on={remind}
        aria-pressed={remind}
        title={remind ? t("shipment.remind_on") : t("shipment.remind_off")}
        aria-label={remind ? t("shipment.remind_on") : t("shipment.remind_off")}
        onclick={toggleBell}
      >
        <svg width="15" height="15" viewBox="0 0 24 24" fill={remind ? "currentColor" : "none"}
          stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
          aria-hidden="true">
          <path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9" />
          <path d="M10.3 21a1.94 1.94 0 0 0 3.4 0" />
        </svg>
      </button>
    {/if}
  </div>

  {#if panel === "contents"}
    {#if parcel.contents_by_order}
      <!-- Several orders in this box: their items, order by order. -->
      {#each parcel.contents_by_order as order}
        <p class="micro from">{t("shipment.from_order", { reference: order.reference })}</p>
        <ul class="contents grouped">
          {#each order.items as item}
            <li>{item}</li>
          {/each}
        </ul>
      {/each}
    {:else}
      <ul class="contents">
        {#each parcel.contents as item}
          <li>{item}</li>
        {/each}
      </ul>
    {/if}
  {:else if panel === "history"}
    {#if parcel.events.length}
      <ol>
        {#each parcel.events as event}
          <li>
            <span class="mono when">{eventTime(event.timestamp, now)}</span>
            <span>
              {event.description}{#if event.location}<span class="muted"> · {event.location}</span>{/if}
            </span>
          </li>
        {/each}
      </ol>
    {:else}
      <p class="note none">{t("shipment.no_events")}</p>
    {/if}
  {/if}
</div>

<style>
  .since {
    display: block;
    font-size: 0.72rem;
    color: var(--muted);
    margin-bottom: 2px;
  }

  .top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }

  .tags {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    gap: 6px;
  }

  /* Grey while off, green while on. */
  .bell.on,
  .bell.on:hover {
    color: var(--ok);
    border-color: var(--ok);
    background: color-mix(in srgb, var(--ok) 14%, transparent);
  }

  .carrier .name {
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--ink);
  }

  .carrier svg {
    opacity: 0.75;
  }

  /* A service with a brand colour wears it lightly: the border carries the colour,
     the fill and the letters are mixed with the skin so they read in every one. */
  .carrier.tinted {
    --edge: color-mix(in srgb, var(--brand) 60%, var(--ink));
    background: color-mix(in srgb, var(--brand) 16%, var(--surface));
    border-color: var(--edge);
    color: color-mix(in srgb, var(--brand) 30%, var(--ink));
  }

  .carrier.tinted .name {
    color: inherit;
  }

  .carrier.tinted:hover {
    background: color-mix(in srgb, var(--brand) 26%, var(--surface));
    border-color: var(--edge);
  }

  .carrier.tinted.still,
  .carrier.tinted.still:hover {
    background: color-mix(in srgb, var(--brand) 16%, var(--surface));
    border-color: var(--edge);
  }

  /* Without a link the name is only a label: it does not react like a button. */
  .carrier.still,
  .carrier.still:hover {
    cursor: default;
    border-color: var(--line);
  }

  .who {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 2px 12px;
    min-width: 0;
  }

  .number {
    padding: 0;
    border: 0;
    background: none;
    font-size: 0.95rem;
    font-weight: 500;
    cursor: copy;
    overflow-wrap: anywhere;
    text-align: left;
  }

  .number:hover {
    color: var(--dusk);
  }

  .facts {
    display: flex;
    flex-wrap: wrap;
    gap: 2px 16px;
    font-size: 0.78rem;
  }

  .facts .alert {
    color: var(--alert);
  }

  .facts .warn {
    color: var(--warn);
  }

  .map-time {
    margin: 4px 0 0;
  }

  .description {
    margin-top: 8px;
    font-size: 0.92rem;
  }

  .count {
    color: var(--ink);
  }

  .contents {
    list-style: none;
    margin: 12px 0 0;
    padding: 0;
    font-size: 0.88rem;
    color: var(--muted);
  }

  .from {
    margin: 14px 0 0;
    color: var(--muted);
  }

  .contents.grouped {
    margin-top: 4px;
  }

  .contents li {
    display: block;
    padding: 2px 0 2px 14px;
    border: 0;
    position: relative;
  }

  .contents li::before {
    content: "";
    position: absolute;
    left: 0;
    top: 0.75em;
    width: 6px;
    border-top: 1px solid var(--muted);
  }

  .hint {
    margin: 10px 0 0;
  }

  .below {
    margin-top: 12px;
  }

  ol {
    list-style: none;
    margin: 12px 0 0;
    padding: 0;
  }

  li {
    display: grid;
    grid-template-columns: 15ch 1fr;
    gap: 12px;
    padding: 9px 0;
    border-top: 1px solid var(--line);
    font-size: 0.88rem;
  }

  .when {
    font-size: 0.74rem;
    color: var(--muted);
    padding-top: 2px;
  }

  .none {
    margin-top: 12px;
  }

  /* On the narrowest phones the three buttons still share one line. */
  @media (max-width: 400px) {
    .below {
      gap: 6px;
    }

    .below .chip {
      padding-inline: 9px;
    }
  }

  @media (max-width: 560px) {
    li {
      grid-template-columns: 1fr;
      gap: 2px;
    }
  }

  .choose {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .choose .row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
</style>
