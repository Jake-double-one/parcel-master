<script lang="ts">
  import { onMount, tick } from "svelte";
  import Login from "./components/Login.svelte";
  import SettingsDialog from "./components/SettingsDialog.svelte";
  import ShipmentCard from "./components/ShipmentCard.svelte";
  import ShipmentDialog from "./components/ShipmentDialog.svelte";
  import { api, ApiError } from "./lib/api";
  import { browserLanguage, i18n, t, tOr } from "./lib/i18n.svelte";
  import { groupOf, groupShipments, matches } from "./lib/time";
  import { cameraAvailable, recognise } from "./lib/scanner";
  import Scanner from "./components/Scanner.svelte";
  import type { Carrier, Meta, Shipment } from "./lib/types";

  const REFRESH_MS = 30_000;
  const PENDING_REFRESH_MS = 4_000;
  // How soon the start is tried again while the server does not answer.
  const RETRY_MS = 5_000;

  let meta = $state<Meta | null>(null);
  let shipments = $state<Shipment[]>([]);
  let carriers = $state<Carrier[]>([]);
  let loaded = $state(false);
  let view = $state<"open" | "archive" | "trash">("open");
  /** Anything but the overview: the archive or the bin. */
  const showArchive = $derived(view !== "open");
  let confirmEmpty = $state(false);
  let query = $state("");
  let now = $state(new Date());
  let editing = $state<{ shipment: Shipment | null; prefill: string } | null>(null);
  let settingsOpen = $state(false);
  let busy = $state<number[]>([]);
  let refreshing = $state<number[]>([]);
  let scanning = $state(false);
  const canScan = cameraAvailable();
  const REFRESH_REST_MS = 10_000;
  let toast = $state<{ text: string; action?: { label: string; run: () => void } } | null>(null);
  let toastTimer: ReturnType<typeof setTimeout> | undefined;
  let pollTimer: ReturnType<typeof setTimeout> | undefined;

  const visible = $derived(shipments.filter((s) => matches(s, query)));
  const groups = $derived(groupShipments(visible, now));
  const open = $derived(
    shipments.filter((s) => !["done", "found"].includes(groupOf(s, now))),
  );
  const figures = $derived({
    today: open.filter((s) => groupOf(s, now) === "today").length,
    pickup: open.filter((s) => s.status === "ready_for_pickup").length,
    problem: open.filter((s) => s.status === "problem").length,
    arrived: shipments.filter((s) => groupOf(s, now) === "done").length,
  });
  /** The first shipment each key figure counts; clicking the figure scrolls there. */
  const tiles = $derived([
    { label: t("group.today"), count: figures.today, alert: false,
      target: open.find((s) => groupOf(s, now) === "today") },
    { label: t("status.ready_for_pickup"), count: figures.pickup, alert: false,
      target: open.find((s) => s.status === "ready_for_pickup") },
    { label: t("status.problem"), count: figures.problem, alert: true,
      target: open.find((s) => s.status === "problem") },
    { label: t("group.done"), count: figures.arrived, alert: false,
      target: shipments.find((s) => groupOf(s, now) === "done") },
  ]);
  let scrolled = $state(false);

  function smooth(): ScrollBehavior {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
  }

  /** A code scanned from the overview: lead to the parcel if it is known, else offer to add it. */
  async function scanned(text: string): Promise<boolean> {
    const found = await recognise(text);
    if (!found) return false;
    const known = shipments.find((shipment) =>
      shipment.parcels.some((parcel) => parcel.tracking_number === found.tracking_number),
    );
    if (known) jumpTo(known, true);
    else editing = { shipment: null, prefill: found.tracking_number };
    return true;
  }

  function jumpTo(target: Shipment | undefined, mark = false) {
    if (!target) return;
    query = ""; // a filter could be hiding the card
    requestAnimationFrame(() => {
      const card = document.getElementById(`shipment-${target.id}`);
      if (mark && card) {
        card.classList.add("found");
        setTimeout(() => card.classList.remove("found"), 4000);
      }
      // Show the group heading above the card as well.
      (card?.closest(".group") ?? card)?.scrollIntoView({ behavior: smooth(), block: "start" });
    });
  }

  // A parcel that was just added has no answer from its carrier yet.
  // A suggestion is not asked about until it is taken, so it is not waited for.
  const pending = $derived(
    shipments.some(
      (s) =>
        !s.suggested &&
        s.parcels.some((p) => p.asks && !p.last_checked_at && !p.last_error),
    ),
  );

  function notify(text: string, action?: { label: string; run: () => void }) {
    clearTimeout(toastTimer);
    toast = { text, action };
    toastTimer = setTimeout(() => (toast = null), action ? 8000 : 4000);
  }

  /**
   * A proxy in front of the app wants the user to sign in again. Only a page
   * load can lead there, so the page is loaded anew, but not over and over.
   */
  function signIn() {
    const last = Number(sessionStorage.getItem("pm-signin") ?? 0);
    if (Date.now() - last > 60_000) {
      sessionStorage.setItem("pm-signin", String(Date.now()));
      location.reload();
    } else {
      notify(tOr("error.signed_out", "Signed out. Load the page again."));
    }
  }

  function report(caught: unknown) {
    const failure = caught instanceof ApiError ? caught : new ApiError(0, "generic");
    if (failure.code === "signed_out") {
      signIn();
      return;
    }
    if (failure.status === 401) {
      boot(); // the session ended; show the login again
      return;
    }
    notify(tOr(`error.${failure.code}`, t("error.generic")));
  }

  // Counts the loads, so that an answer that comes late, for a view left
  // meanwhile, is not put over what a newer one brought.
  let loads = 0;

  async function load() {
    const mine = ++loads;
    try {
      const [listed, known] = await Promise.all([api.shipments(view), api.carriers()]);
      if (mine !== loads) return;
      [shipments, carriers] = [listed, known];
      loaded = true;
      // Shipments that left the overview on their own are mentioned once.
      const { auto_archived } = await api.takeNotices();
      if (auto_archived > 0) {
        notify(
          auto_archived === 1
            ? t("overview.auto_archived_one")
            : t("overview.auto_archived", { count: auto_archived }),
          showArchive ? undefined : { label: t("overview.archive"), run: toggleArchive },
        );
      }
    } catch (caught) {
      report(caught);
    }
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(
      async () => {
        now = new Date();
        if (!meta) {
          await boot(); // the server was not there at the start: try again
          return;
        }
        if (!meta.login_required && document.visibilityState === "visible") await load();
        schedulePoll();
      },
      !meta ? RETRY_MS : pending ? PENDING_REFRESH_MS : REFRESH_MS,
    );
  }

  let unreachable = false;

  async function boot() {
    loaded = false;
    try {
      const told = await api.meta();
      const codes = told.languages.map((language) => language.code);
      await i18n.load(told.language ?? browserLanguage(codes));
      meta = told; // only now: without its texts the app is not there yet
      if (!meta.login_required) await load();
      unreachable = false;
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === "signed_out") {
        signIn();
        return;
      }
      // The language files could not be fetched either; say it in plain English,
      // and once: the start is tried again every few seconds.
      if (!unreachable) {
        notify(caught instanceof ApiError && caught.code === "offline" ? "No connection to the server." : "Something went wrong.");
      }
      unreachable = true;
    }
    schedulePoll();
  }

  /** Text shared into the app from another one (Android share sheet). */
  function sharedText(): string {
    const params = new URLSearchParams(location.search);
    const shared = [params.get("url"), params.get("text"), params.get("title")]
      .filter(Boolean)
      .join(" ");
    if (shared) history.replaceState(null, "", location.pathname);
    return shared;
  }

  /** The app icon's "Add shipment" shortcut opens the dialog right away. */
  function wantsAdd(): boolean {
    const wanted = new URLSearchParams(location.search).has("add");
    if (wanted) history.replaceState(null, "", location.pathname);
    return wanted;
  }

  function replace(updated: Shipment) {
    const index = shipments.findIndex((s) => s.id === updated.id);
    if (index >= 0) shipments[index] = updated;
    else shipments.unshift(updated);
  }

  async function refresh(shipment: Shipment) {
    const open = shipment.parcels.filter((p) => !["delivered", "returned"].includes(p.status));
    if (open.length && open.every((p) => !p.asks)) {
      // Nobody can be asked about these; saying "checked" would not be true.
      notify(t("shipment.refresh_nobody"));
      return;
    }
    busy.push(shipment.id);
    refreshing.push(shipment.id);
    // What would look different on the card if the carrier had news.
    const picture = (item: Shipment) =>
      JSON.stringify(item.parcels.map((p) => [p.status, p.description, p.eta_from, p.last_error?.code]));
    const asked = view;
    try {
      const updated = await api.refresh(shipment.id);
      notify(picture(updated) === picture(shipment) ? t("shipment.refresh_same") : t("shipment.refresh_new"));
      if (view === asked) replace(updated); // not into a view opened meanwhile
    } catch (caught) {
      report(caught);
    } finally {
      // The button rests a little: nothing changes within seconds, and the carrier is spared.
      setTimeout(() => (busy = busy.filter((id) => id !== shipment.id)), REFRESH_REST_MS);
      refreshing = refreshing.filter((id) => id !== shipment.id);
    }
  }

  async function archive(shipment: Shipment, archived: boolean) {
    try {
      await api.archive(shipment.id, archived);
      shipments = shipments.filter((s) => s.id !== shipment.id);
      notify(archived ? t("shipment.archived_toast") : t("shipment.unarchive"), {
        label: t("shipment.undo"),
        run: async () => {
          await api.archive(shipment.id, !archived).catch(report);
          toast = null;
          await load();
        },
      });
    } catch (caught) {
      report(caught);
    }
  }

  /** Into the bin; from the bin it is gone for good. */
  async function remove(shipment: Shipment) {
    try {
      await api.remove(shipment.id);
      shipments = shipments.filter((s) => s.id !== shipment.id);
      if (shipment.deleted_at) {
        notify(t("shipment.deleted_toast"));
        return;
      }
      notify(t("shipment.binned_toast"), {
        label: t("shipment.undo"),
        run: async () => {
          // The whole card went into the bin, so all of it comes back.
          for (const id of [shipment.id, ...shipment.together.map((o) => o.id)]) {
            await api.restore(id).catch(report);
          }
          toast = null;
          await load();
        },
      });
    } catch (caught) {
      report(caught);
    }
  }

  async function restore(shipment: Shipment) {
    try {
      await api.restore(shipment.id);
      shipments = shipments.filter((s) => s.id !== shipment.id);
      notify(t("shipment.restored_toast"));
    } catch (caught) {
      report(caught);
    }
  }

  async function accept(shipment: Shipment) {
    try {
      replace(await api.accept(shipment.id));
      schedulePoll();
    } catch (caught) {
      report(caught);
    }
  }

  async function emptyTrash() {
    if (!confirmEmpty) {
      confirmEmpty = true;
      setTimeout(() => (confirmEmpty = false), 4000);
      return;
    }
    confirmEmpty = false;
    try {
      await api.emptyTrash();
      shipments = [];
    } catch (caught) {
      report(caught);
    }
  }

  async function show(wanted: "archive" | "trash") {
    view = view === wanted ? "open" : wanted;
    query = "";
    loaded = false;
    shipments = []; // the cards of the view left do not stand under the new heading
    await load();
  }

  const toggleArchive = () => show("archive");

  async function leave() {
    await api.logout().catch(() => undefined);
    settingsOpen = false;
    shipments = [];
    await boot();
  }

  // What the app was opened for, kept until the user is in: a sign-in in between
  // does not lose the text shared into it or the wish to add a shipment.
  let errand: { add: boolean; shared: string; shipment: number } | null = null;

  function takeUp() {
    if (!errand || !meta || meta.login_required) return;
    const { add, shared, shipment } = errand;
    errand = null;
    if (shared || add) editing = { shipment: null, prefill: shared };
    else if (shipment) point(shipment);
  }

  async function enter() {
    await boot();
    takeUp();
  }

  /** The shipment a notification was about: brought into view, in the archive if it is there. */
  async function point(id: number) {
    const find = () => document.getElementById(`shipment-${id}`);
    if (!find() && view !== "archive") {
      // Not among the open ones, so it has arrived and been filed.
      const filed = await api.shipments("archive").catch(() => []);
      if (filed.some((s) => s.id === id)) await show("archive");
    }
    await tick();
    const card = find();
    if (!card) return;
    card.scrollIntoView({ block: "center", behavior: "smooth" });
    card.classList.add("pointed");
    setTimeout(() => card.classList.remove("pointed"), 3000);
  }

  onMount(() => {
    const params = new URLSearchParams(location.search);
    const shipment = Number(params.get("shipment")) || 0;
    errand = { add: wantsAdd(), shared: sharedText(), shipment };
    if (shipment) history.replaceState(null, "", location.pathname);
    boot().then(takeUp);
    // A notification tapped while the app is open: its service worker says which shipment.
    const onMessage = (event: MessageEvent) => {
      if (event.data?.type === "show-shipment" && Number(event.data.id)) {
        errand = { add: false, shared: "", shipment: Number(event.data.id) };
        load().then(takeUp);
      }
    };
    navigator.serviceWorker?.addEventListener("message", onMessage);
    const onVisible = () => {
      if (document.visibilityState !== "visible") return;
      now = new Date();
      if (!meta) boot();
      else if (!meta.login_required) load();
    };
    document.addEventListener("visibilitychange", onVisible);
    const onScroll = () => (scrolled = window.scrollY > 400);
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      window.removeEventListener("scroll", onScroll);
      navigator.serviceWorker?.removeEventListener("message", onMessage);
      document.removeEventListener("visibilitychange", onVisible);
      clearTimeout(pollTimer);
    };
  });
</script>

<div class="wrap">
  <header class="top">
    <div class="brand">Parcel<span>Master</span></div>
    {#if meta && !meta.login_required}
      <button
        type="button"
        class="chip"
        aria-pressed={view === "archive"}
        onclick={() => show("archive")}
      >
        {t("overview.archive")}
      </button>
      <button
        type="button"
        class="chip"
        aria-pressed={view === "trash"}
        onclick={() => show("trash")}
      >
        {t("overview.trash")}
      </button>
      <button type="button" class="chip" onclick={() => (settingsOpen = true)}>
        {t("settings.title")}
      </button>
    {/if}
  </header>

  {#if meta?.demo}
    <p class="hint demo">
      <span>{t("demo.banner")}</span>
      <button type="button" class="chip" onclick={leave}>{t("demo.leave")}</button>
    </p>
  {/if}

  {#if !meta}
    <!-- Nothing to show until the server answered. -->
  {:else if meta.login_required}
    <div class="login-area">
      <div class="lede">
        <h1>{t("app.name")}</h1>
        <p class="muted">{t("app.tagline")}</p>
      </div>
      <Login demoAvailable={meta.demo_available} ondone={enter} />
    </div>
  {:else}
    {#if !showArchive}
      <section class="lede">
        <p class="eyebrow">{t("overview.open")}</p>
        <p class="hero mono">{open.length}</p>
      </section>

      <div class="stats jump">
        {#each tiles as tile}
          <button
            type="button"
            class="stat"
            disabled={tile.count === 0}
            onclick={() => jumpTo(tile.target)}
          >
            <span class="label">{tile.label}</span>
            <span class="value" class:alert={tile.alert && tile.count > 0}>{tile.count}</span>
          </button>
        {/each}
      </div>
    {:else}
      <section class="lede">
        <p class="eyebrow">{t(view === "trash" ? "overview.trash" : "overview.archive")}</p>
        <p class="hero mono">{shipments.length}</p>
        {#if view === "trash"}
          <p class="note">{t("overview.trash_note")}</p>
        {/if}
      </section>
    {/if}

    <div class="row tools">
      <span class="with-scan search">
        <input
          type="search"
          placeholder={t("overview.search")}
          aria-label={t("overview.search")}
          bind:value={query}
        />
        {#if canScan && !showArchive}
          <button
            type="button"
            class="scan"
            aria-label={t("scanner.open")}
            title={t("scanner.open")}
            onclick={() => (scanning = true)}
          >
            <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true">
              <path
                d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h2v2h-2zM18 14h2v2h-2zM16 16h2v2h-2zM14 18h2v2h-2zM18 18h2v2h-2z"
                fill="none"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linejoin="round"
              />
            </svg>
          </button>
        {/if}
      </span>
      {#if view === "trash" && shipments.length}
        <button type="button" class="chip danger" onclick={emptyTrash}>
          {confirmEmpty ? t("overview.empty_trash_confirm") : t("overview.empty_trash_now")}
        </button>
      {/if}
      {#if !showArchive}
        <button
          type="button"
          class="chip primary"
          onclick={() => {
            // Whoever typed a number into the search most likely wants to add it.
            editing = { shipment: null, prefill: query.trim() };
            query = "";
          }}
        >
          + {t("overview.add")}
        </button>
      {/if}
    </div>

    {#if loaded && shipments.length === 0}
      <section class="card empty">
        {#if view === "trash"}
          <p class="note">{t("overview.empty_trash")}</p>
        {:else if showArchive}
          <p class="note">{t("overview.empty_archive")}</p>
        {:else}
          <h2>{t("overview.empty_title")}</h2>
          <p class="note">{t("overview.empty_text")}</p>
        {/if}
      </section>
    {:else if loaded && visible.length === 0}
      <p class="note">{t("overview.no_match", { query })}</p>
    {/if}

    {#snippet card(shipment: Shipment)}
      <ShipmentCard
        {shipment}
        {now}
        busy={busy.includes(shipment.id)}
        refreshing={refreshing.includes(shipment.id)}
        onedit={() => (editing = { shipment, prefill: "" })}
        onrefresh={() => refresh(shipment)}
        onarchive={(archived) => archive(shipment, archived)}
        ondelete={() => remove(shipment)}
        onrestore={() => restore(shipment)}
        onaccept={() => accept(shipment)}
      />
    {/snippet}

    {#if showArchive}
      <div class="cards">
        {#each visible as shipment (shipment.id)}
          {@render card(shipment)}
        {/each}
      </div>
    {:else}
      {#each groups as { group, items } (group)}
        <section class="group">
          <h2 class="eyebrow">
            {t(`group.${group}`)} <span class="count">{items.length}</span>
          </h2>
          {#if group === "found"}
            <p class="note">{t("overview.found_note")}</p>
          {/if}
          <div class="cards">
            {#each items as shipment (shipment.id)}
              {@render card(shipment)}
            {/each}
          </div>
        </section>
      {/each}
    {/if}
  {/if}
</div>

{#if editing && meta}
  <ShipmentDialog
    shipment={editing.shipment}
    prefill={editing.prefill}
    {carriers}
    notifyDefault={meta.notify_default}
    onsaved={(saved) => {
      replace(saved);
      editing = null;
      schedulePoll();
    }}
    onclose={() => (editing = null)}
  />
{/if}

{#if settingsOpen && meta}
  <SettingsDialog
    {meta}
    {now}
    onclose={() => (settingsOpen = false)}
    onchanged={async () => {
      // New shipments start with what was just chosen.
      meta = await api.meta().catch(() => meta);
      await load();
    }}
    onlogout={leave}
  />
{/if}

{#if scrolled}
  <button
    type="button"
    class="to-top"
    aria-label={t("overview.to_top")}
    title={t("overview.to_top")}
    onclick={() => window.scrollTo({ top: 0, behavior: smooth() })}
  >
    <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M8 13V3M3.5 7.5L8 3l4.5 4.5" fill="none" stroke="currentColor" stroke-width="1.8" />
    </svg>
  </button>
{/if}

{#if scanning}
  <Scanner onread={scanned} onclose={() => (scanning = false)} />
{/if}

{#if toast}
  <div class="toast" role="status">
    <span>{toast.text}</span>
    {#if toast.action}
      <button
        type="button"
        class="chip"
        onclick={() => {
          const run = toast?.action?.run;
          toast = null;
          run?.();
        }}
      >
        {toast.action.label}
      </button>
    {/if}
  </div>
{/if}

<style>
  .top {
    display: flex;
    align-items: center;
    gap: 10px;
    margin-bottom: clamp(18px, 4vw, 28px);
  }

  .brand {
    font-family: var(--mono);
    font-weight: 600;
    font-size: 0.78rem;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    margin-right: auto;
  }

  /* On a phone the name gets a line of its own and the menu sits below it. */
  @media (max-width: 520px) {
    .top {
      flex-wrap: wrap;
    }

    .brand {
      flex-basis: 100%;
    }
  }

  .brand span {
    color: var(--sun);
  }

  .lede {
    margin-bottom: 20px;
  }

  .lede h1 {
    font-family: var(--mono);
    font-weight: 600;
    font-size: clamp(2rem, 7vw, 3rem);
    line-height: 1.05;
    letter-spacing: -0.02em;
    margin-bottom: 10px;
  }

  /* The one big number on the screen. */
  .hero {
    font-weight: 600;
    font-size: clamp(3.4rem, 14vw, 5.4rem);
    line-height: 0.95;
    letter-spacing: -0.02em;
  }

  /* The key figures double as shortcuts to the shipments they count. */
  .jump .stat {
    display: block;
    width: 100%;
    border: 0;
    text-align: left;
    cursor: pointer;
    transition: background-color 0.15s ease;
  }

  .jump .stat:hover:not(:disabled),
  .jump .stat:focus-visible {
    background: var(--surface-2);
  }

  .jump .stat:disabled {
    cursor: default;
  }

  .jump .label {
    display: block;
    font-family: var(--mono);
    font-size: 0.65rem;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--muted);
    margin-bottom: 5px;
  }

  .jump .value {
    display: block;
    font-family: var(--mono);
    font-variant-numeric: tabular-nums;
    font-size: 1.32rem;
    font-weight: 500;
    color: var(--ink);
  }

  .jump .value.alert {
    color: var(--alert);
  }

  .to-top {
    position: fixed;
    right: max(20px, env(safe-area-inset-right));
    bottom: max(20px, env(safe-area-inset-bottom));
    display: grid;
    place-items: center;
    width: 44px;
    height: 44px;
    color: var(--ink);
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: 999px;
    box-shadow: var(--shadow);
    cursor: pointer;
    z-index: 9;
  }

  .to-top:hover {
    border-color: var(--dusk);
  }

  .tools {
    margin-bottom: 28px;
    flex-wrap: nowrap;
  }

  .search {
    flex: 1 1 auto;
    min-width: 0;
  }

  .group {
    margin-bottom: 28px;
  }

  .group > h2 {
    margin-bottom: 10px;
    font-weight: 400;
  }

  /* Cards sit side by side where there is room, each as tall as its own content. */
  .cards {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(min(100%, 460px), 1fr));
    gap: 16px;
    align-items: start;
  }

  .cards :global(.card) {
    margin-bottom: 0;
  }

  .login-area {
    max-width: 720px;
    margin: 0 auto;
  }

  .count {
    margin-left: 6px;
    color: var(--ink);
  }

  .empty h2 {
    font-size: 1.25rem;
    font-weight: 600;
    margin-bottom: 4px;
  }

  .demo {
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
  }

  .toast {
    position: fixed;
    left: 50%;
    bottom: max(20px, env(safe-area-inset-bottom));
    transform: translateX(-50%);
    display: flex;
    align-items: center;
    gap: 12px;
    max-width: calc(100vw - 28px);
    padding: 10px 14px;
    background: var(--surface);
    border: 1px solid var(--line);
    border-left: 3px solid var(--sun);
    border-radius: var(--r-hint);
    box-shadow: var(--shadow);
    font-size: 0.88rem;
    z-index: 10;
  }

  @media (max-width: 560px) {
    .tools {
      flex-wrap: wrap;
    }

    .search {
      flex-basis: 100%;
    }
  }
</style>
