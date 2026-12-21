(() => {
  "use strict";
  const finite = value => typeof value === "number" && Number.isFinite(value);
  const entityId = (value, domain) => typeof value === "string" &&
    new RegExp(`^${domain}\\.[a-z0-9_]+$`).test(value);
  const TEXT = {
    de: {
      name: "Raumklima", room: "Raum", band: "Komfortbereich", below: "Zu kühl",
      within: "Im Komfortbereich", above: "Zu warm", unknown: "Komfort unbekannt",
      unavailable: "Sensor nicht verfügbar", missing: "ClimatIQ-Sensor nicht gefunden.",
      belowHint: "Die Raumtemperatur liegt unter deiner Untergrenze.",
      withinHint: "Die Raumtemperatur liegt im gewählten Bereich.",
      aboveHint: "Die Raumtemperatur liegt über deiner Obergrenze.",
      unknownHint: "Eine Komfortbewertung ist derzeit nicht möglich.",
      humidity: "Außenfeuchte fehlt. Die Schätzung nimmt gesättigte Luft an.",
      target: "Gerätesollwert", separate: "Ändert nur den Sollwert am Innengerät.",
      nativeManual: "Manuelle Änderungen pausieren die Heizregelung für 30 Minuten. Du kannst sie jederzeit wieder freigeben.",
      manual: "Manuelle Änderung am Gerät.",
      blocked: "Manuelle Änderung nur in Heizen/Kühlen mit unterstütztem Einzelsollwert und gültigen Gerätewerten möglich.",
      heat: "Heizen", cool: "Kühlen", other: "Anderer Modus", off: "Aus",
      more: "Gerätedetails", less: "Gerätesollwert senken", plus: "Gerätesollwert erhöhen",
      forecast: "Abtauschätzung", defrost: "Geschätzte Abtauungen je Verdichterlaufstunde", uncertain: "Gilt für die gesamte Anlage.",
      saving: "Wird gesendet …", sent: "Gesendet. Rückmeldung des Geräts kann verzögert sein.",
      failed: "Sollwert konnte nicht gesetzt werden. Verbindung und Gerätestatus prüfen und erneut versuchen.",
      expand: "Komfort und Bedienung öffnen", collapse: "Komfort und Bedienung schließen",
      source: "Messung am Innengerät", external: "Raumfühler",
      limits: "Bereich", step: "Schritt",
      feeling: "Wie fühlt es sich an?", feedbackNote: "Deine Meldung wird lokal zur Beobachtung gespeichert.",
      feedbackHeat: "Bei „Zu kühl“ kann die Automatik das Heizen starten oder den Gerätesollwert um einen Schritt erhöhen. Die Schutzregeln gelten weiterhin.",
      heatPending: "Heizanfrage wartet auf die Regelung.",
      too_cold: "Zu kühl", too_warm: "Zu warm", comfortable: "Angenehm", too_loud: "Zu laut", draft: "Zugluft",
      feedbackSaved: "Feedback lokal gespeichert.",
      feedbackFailed: "Feedback nicht gespeichert. Bitte erneut versuchen.",
      discarded: "Letzte Meldung entfernt.",
      discardedNative: "Letzte Meldung entfernt. Bereits ausgeführte Gerätebefehle bleiben wirksam.",
      discardFailed: "Meldung konnte nicht entfernt werden.",
      automation: "Automatik", disconnected: "Nicht verbunden", paused: "Manuell pausiert",
      preview: "Heizvorschau ohne Schaltung", noPreview: "Kein Sollwertvorschlag", conflict: "Betriebsarten der Anlage prüfen",
      shadow: "Schattenregelung", shadowWaiting: "Wartet auf Messwerte", shadowBlocked: "Gesperrt",
      shadowHold: "Sollwert halten", shadowProposed: "Änderung vorgeschlagen", shadowUnavailable: "Nicht verfügbar",
      shadowTarget: "Vorschau-Sollwert", shadowNote: "Nur Vorschau. Der echte Gerätesollwert bleibt unverändert.",
      automationBlocked: "Gesperrt", holding: "Halten · warte auf Temperatur", active: "Aktiv", automationUnknown: "Unbekannt", until: "bis",
      resume: "Zurück zur Automatik", resumed: "Rückgabe an die Automatik bestätigt.",
      resumeFailed: "Rückgabe nicht bestätigt. Bitte Status prüfen und erneut versuchen."
    },
    en: {
      name: "Room climate", room: "Room", band: "Comfort band", below: "Below comfort band",
      within: "Within comfort band", above: "Above comfort band", unknown: "Comfort unknown",
      unavailable: "Sensor unavailable", missing: "ClimatIQ sensor not found.",
      belowHint: "The room is below the comfort band. Consider whether more warmth is wanted.",
      withinHint: "The room temperature is within the comfort band.",
      aboveHint: "The room is above the comfort band. Consider whether less warmth or cooling is wanted.",
      unknownHint: "A comfort assessment is currently unavailable.",
      humidity: "Outdoor humidity unavailable. Estimate assumes saturated air.",
      target: "Device setpoint", separate: "The device target temperature, separate from the room comfort band.",
      nativeManual: "Manual changes pause heating control for 30 minutes. Use Return to automation to resume sooner.",
      manual: "Manual adjustment on the device.",
      blocked: "Manual adjustment requires Heat/Cool mode, single-target support and valid device values.",
      heat: "Heating", cool: "Cooling", other: "Other mode", off: "Off",
      more: "Device details", less: "Lower device setpoint", plus: "Raise device setpoint",
      forecast: "Defrost estimate", defrost: "Defrosts per compressor running hour", uncertain: "Estimate; uncertain with short runtime or incomplete data.",
      saving: "Sending …", sent: "Sent. Device feedback may be delayed.",
      failed: "Could not set the temperature. Check the connection and device status, then try again.",
      expand: "Open comfort and controls", collapse: "Close comfort and controls",
      source: "Indoor unit reading", external: "Room sensor",
      limits: "Range", step: "Step",
      feeling: "How does it feel?", feedbackNote: "Feedback is stored locally for observation.",
      feedbackHeat: "With ‘Too cold’, automation may start heating or raise the device setpoint by one step. Heating safeguards still apply.",
      heatPending: "Heating request awaiting the controller.",
      too_cold: "Too cold", too_warm: "Too warm", comfortable: "Comfortable", too_loud: "Too loud", draft: "Draft",
      feedbackSaved: "Feedback stored locally.",
      feedbackFailed: "Feedback not saved. Please try again.",
      discarded: "Last report removed.",
      discardedNative: "Last report removed. Any device commands already issued remain in effect.",
      discardFailed: "Could not remove the report.",
      automation: "Automation", disconnected: "Not connected", paused: "Paused",
      preview: "Heating preview only", noPreview: "No proposed setpoint", conflict: "Check system operating modes",
      shadow: "Shadow control", shadowWaiting: "Waiting for readings", shadowBlocked: "Blocked",
      shadowHold: "Hold setpoint", shadowProposed: "Change proposed", shadowUnavailable: "Unavailable",
      shadowTarget: "Preview setpoint", shadowNote: "Preview only. The actual device setpoint remains unchanged.",
      automationBlocked: "Blocked", holding: "Holding · awaiting temperature", active: "Active", automationUnknown: "Unknown", until: "until",
      resume: "Return to automation", resumed: "Return to automation confirmed.",
      resumeFailed: "Return not confirmed. Check the status and try again."
    }
  };

  const languageOf = hass => hass?.locale?.language || hass?.language || "en";
  function systemsOf(states) {
    if (!states) return new Map();
    const systems = new Map();
    for (const sensor of Object.values(states)) {
      const attrs = sensor.attributes;
      if (!attrs?.climatiq_system || !entityId(sensor.entity_id, "sensor") ||
          !entityId(attrs.climate_entity, "climate")) continue;
      if (!systems.has(attrs.climatiq_system)) systems.set(attrs.climatiq_system, []);
      systems.get(attrs.climatiq_system).push(sensor);
    }
    return systems;
  }
  function isMulti(hass, id) {
    const device = hass?.entities?.[id]?.device_id;
    const system = hass?.states?.[id]?.attributes?.climatiq_system;
    return hass?.devices?.[device]?.model === "Multi-Split" ||
      systemsOf(hass?.states).get(system)?.length > 1;
  }

  class ClimatIQCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._pending = false;
      this._message = "";
      this._generation = 0;

      this.shadowRoot.innerHTML = `
        <style>
          :host { display:block; color:var(--primary-text-color); font-family:var(--ha-font-family,inherit); }
          ha-card { overflow:hidden; }
          button { font:inherit; color:inherit; cursor:pointer; touch-action:manipulation; }
          button:focus-visible { outline:2px solid var(--primary-color); outline-offset:-3px; }
          button:hover { background:var(--secondary-background-color); }
          button:disabled { cursor:default; opacity:.45; }
          button[aria-disabled="true"] { cursor:default; opacity:.55; }
          :host([details-only]) .summary { display:none }
          .summary { border:0; background:transparent; width:100%; padding:14px 16px 12px; text-align:start;
            display:grid; grid-template-columns:40px minmax(0,1fr) auto 14px; gap:4px 10px; align-items:center; }
          .climate-icon { grid-column:1; grid-row:1/3; display:grid; place-items:center;
            width:40px; height:40px; border-radius:50%; color:var(--room-accent,var(--secondary-text-color));
            background:color-mix(in srgb,currentColor 12%,transparent); }
          .climate-icon svg { width:24px; height:24px; }
          .summary[data-state="within"] { --room-accent:var(--success-color,#19a574); }
          .summary[data-state="below"] { --room-accent:var(--info-color,var(--primary-color)); }
          .summary[data-state="above"] { --room-accent:var(--warning-color,#ff8b38); }
          .name { grid-column:2; grid-row:1; font-size:.9rem; font-weight:600;
            overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
          .reading { grid-column:3; grid-row:1; text-align:end; font-size:1.5rem; line-height:1.2;
            font-weight:500; letter-spacing:-.02em; font-variant-numeric:tabular-nums; white-space:nowrap; }
          .meta { color:var(--secondary-text-color); font-size:.875rem; line-height:1.5; overflow-wrap:anywhere; }
          .status { grid-column:2; grid-row:2; color:var(--secondary-text-color); font-size:.75rem;
            line-height:1.4; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
          #band { grid-column:3; grid-row:2; text-align:end; font-size:.72rem; white-space:nowrap; font-variant-numeric:tabular-nums; }
          .open-indicator { grid-column:4; grid-row:1/3; width:14px; height:18px; color:var(--secondary-text-color); }
          :host(:dir(rtl)) .open-indicator { transform:rotate(180deg); }
          .summary:hover .open-indicator, .summary:focus-visible .open-indicator { color:var(--primary-color); }
          .scale { grid-column:1/-1; grid-row:3; height:6px; border-radius:5px;
            background:var(--divider-color); position:relative; margin:9px 0 2px; }
          .scale::before { content:""; position:absolute; inset:0 20%; background:var(--success-color, #19a574); border-radius:5px; }
          .scale::after { content:""; position:absolute; left:var(--position); top:50%; transform:translate(-50%,-50%); width:10px; height:10px; border:2px solid var(--card-background-color, white); border-radius:50%; background:var(--primary-text-color); }
          dialog { width:min(440px,calc(100vw - 24px)); max-width:none; max-height:90dvh; padding:0;
            border:0; border-radius:24px; color:inherit; font:inherit; background:var(--card-background-color,#fff);
            overscroll-behavior:contain; box-shadow:0 20px 70px #0003; }
          dialog::backdrop { background:rgba(12,21,32,.48); }
          header { display:flex; align-items:center; justify-content:space-between; gap:12px; position:sticky;
            top:0; z-index:1; padding:16px 16px 12px 20px; background:inherit; border-bottom:1px solid var(--divider-color); }
          h2 { font-size:1.2rem; margin:0 0 3px; overflow-wrap:anywhere; }
          #close { border:0; border-radius:50%; flex:none; width:44px; height:44px; display:grid;
            place-items:center; background:var(--secondary-background-color,#8881); }
          .body { padding:0 20px 12px; }
          #automation { padding-top:14px; border-top:1px solid var(--divider-color); color:inherit; }
          #resume, #confirmReason { color:var(--primary-color); font-weight:500; width:100%; }
          #feedbackNote, #separate, #manual, #limits, #source { font-size:.8rem; margin:4px 0 10px; }
          p { margin:12px 0; line-height:1.5; font-size:.875rem; overflow-wrap:anywhere; }
          h3 { font-size:1rem; margin:18px 0 4px; font-weight:600; }
          .controls { display:flex; align-items:center; gap:12px; margin:12px 0; flex-wrap:wrap; }
          .adjust { border:1px solid var(--divider-color); background:transparent; border-radius:var(--ha-card-border-radius,12px);
            width:44px; height:44px; display:grid; place-items:center; }
          .adjust svg { width:20px; height:20px; }
          output { font-size:1.35rem; font-variant-numeric:tabular-nums; min-width:5ch; text-align:center; }
          .more { background:transparent; color:var(--primary-color); border:0; padding:10px 0; min-height:44px; text-align:start; }
          summary { cursor:pointer; padding:12px 0; font-size:.875rem; border-top:1px solid var(--divider-color); }
          .error { color:var(--error-color,var(--primary-text-color)); }
          .feelings { display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:8px; margin:12px 0 16px; }
          .feelings button { grid-column:span 2; padding:8px 4px; font-size:.875rem; }
          .feelings button:nth-child(n+4) { grid-column:span 3; }
          .feelings button:first-child { background:color-mix(in srgb,var(--info-color,#1399ee) 10%,transparent); }
          .feelings button:nth-child(2) { background:color-mix(in srgb,var(--success-color,#19a574) 10%,transparent); }
          .feelings button:nth-child(3) { background:color-mix(in srgb,var(--warning-color,#ff8b38) 12%,transparent); }
          .feelings button:hover { border-color:var(--primary-color); }
          .action { min-height:44px; max-width:100%; padding:8px 12px; border:1px solid var(--divider-color);
            border-radius:12px; background:transparent; overflow-wrap:anywhere; }
          [hidden] { display:none !important; }
          @media (max-width:380px) {
            .summary { grid-template-columns:36px minmax(0,1fr) auto 12px; padding-inline:12px; column-gap:6px; }
            .climate-icon { width:36px; height:36px; }
            .reading { font-size:1.375rem; }
            .body { padding-inline:14px; }
            .feelings { gap:5px; }
            .feelings button { font-size:.8rem; padding-inline:1px; }
          }
        </style>
        <ha-card>
          <button type="button" class="summary" aria-haspopup="dialog" aria-controls="details">
            <span class="climate-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                <path d="M9 14.5V5a3 3 0 0 1 6 0v9.5a5 5 0 1 1-6 0Z"/>
                <path d="M12 8v9"/><circle cx="12" cy="18" r="1.8" fill="currentColor" stroke="none"/>
              </svg>
            </span>
            <span class="name" id="name"></span><span class="reading" id="room"></span>
            <span class="status" id="status"></span>
            <span class="meta" id="band"></span>
            <svg class="open-indicator" viewBox="0 0 16 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 7 5 5-5 5"/></svg>
            <span class="scale" id="scale" aria-hidden="true"></span>
          </button>
          <dialog id="details" aria-labelledby="roomTitle">
            <header><div><h2 id="roomTitle"></h2><div class="meta" id="comfort"></div></div>
              <button type="button" id="close" autofocus>
                <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 5l14 14M19 5L5 19" fill="none" stroke="currentColor" stroke-width="2"/></svg>
              </button>
            </header>
            <div class="body">
            <p id="hint"></p><span class="meta" id="source"></span>
            <h3 id="feeling"></h3>
            <p class="meta" id="feedbackNote"></p>
            <div class="feelings" id="feelings" role="group" aria-labelledby="feeling" aria-describedby="feedbackNote">
              <button type="button" class="action" data-kind="too_cold"></button>
              <button type="button" class="action" data-kind="comfortable"></button>
              <button type="button" class="action" data-kind="too_warm"></button>
              <button type="button" class="action" data-kind="too_loud"></button>
              <button type="button" class="action" data-kind="draft"></button>
            </div>
            <details id="insights" hidden>
              <summary id="learningLabel"></summary>
              <p class="meta" id="learning"></p>
              <p class="meta" id="thermal" hidden></p>
              <button type="button" class="action" id="discard" hidden></button>
            </details>
            <p class="meta" id="automation" role="status"></p>
            <button type="button" class="action" id="resume" hidden></button>
            <p id="feedback" role="status" aria-live="polite" aria-atomic="true" hidden></p>
            <button type="button" class="action" id="confirmReason" hidden></button>
            <p class="meta" id="preview" hidden></p>
            <h3 id="targetLabel"></h3><p class="meta" id="separate"></p>
            <div class="controls" id="controls">
              <button type="button" class="adjust" id="minus" aria-describedby="manual blocked">
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14" stroke="currentColor" stroke-width="2"/></svg>
              </button>
              <output id="target" aria-labelledby="targetLabel"></output>
              <button type="button" class="adjust" id="plus" aria-describedby="manual blocked">
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14M12 5v14" stroke="currentColor" stroke-width="2"/></svg>
              </button>
              <span class="meta" id="mode"></span>
            </div>
            <p class="meta" id="limits"></p><p class="meta" id="blocked"></p>
            <p class="meta" id="manual"></p>
            <details id="estimate" hidden><summary id="forecast"></summary>
              <p class="meta" id="defrost"></p><p class="meta" id="humidity" hidden></p>
            </details>
            <button type="button" class="more" id="more"></button>
            </div>
          </dialog>
        </ha-card>`;
      this._el = Object.fromEntries([...this.shadowRoot.querySelectorAll("[id]")].map(el => [el.id, el]));
      this._summary = this.shadowRoot.querySelector(".summary");
      const dialog = this._el.details;
      this._summary.addEventListener("click", () => {
        if (dialog.open) return;
        if (!this._pending) this._message = "";
        dialog.showModal();
        dialog.scrollTop = 0;
        this._render();
      });
      this._el.close.addEventListener("click", () => dialog.close());
      dialog.addEventListener("keydown", event => {
        if (event.key !== "Tab") return;
        const [first, last] = [this._el.close, this._el.more];
        if (this.shadowRoot.activeElement === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        }
      });
      dialog.addEventListener("click", event => {
        if (event.target !== dialog) return;
        const bounds = dialog.getBoundingClientRect();
        if (event.clientX < bounds.left || event.clientX > bounds.right ||
            event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
      });
      dialog.addEventListener("close", () => {
        if (dialog.open) return;
        this._summary.setAttribute("aria-expanded", "false");
        this._reason = null;
        if (this.isConnected && this.ownerDocument.activeElement === this.ownerDocument.body)
          this._summary.focus({preventScroll:true});
      });
      this._el.confirmReason.addEventListener("click", () => {
        if (this._reason && this._message === "sent" && !this._model().attrs.shadow_control)
          this._comfortAction("feedback", this._reason);
      });
      this._el.minus.addEventListener("click", () => this._adjust(-1));
      this._el.plus.addEventListener("click", () => this._adjust(1));
      this._el.feelings.addEventListener("click", event => {
        const kind = event.target.closest("button[data-kind]")?.dataset.kind;
        if (kind) this._comfortAction("feedback", kind, kind === "too_cold");
      });
      this._el.resume.addEventListener("click", () => this._comfortAction("resume"));
      this._el.discard.addEventListener("click", () => this._comfortAction("discard_feedback"));
      this._el.more.addEventListener("click", () => {
        const { climateId } = this._model();
        if (!climateId || !this._hass?.states?.[climateId]) return;
        dialog.close();
        this.dispatchEvent(new CustomEvent("hass-more-info", {
          detail: { entityId:climateId }, bubbles:true, composed:true
        }));
      });
    }

    setConfig(config) {
      if (!config || !entityId(config.entity, "sensor")) throw new Error("ClimatIQ: entity must be sensor.xxx");
      if (config.show_defrost !== undefined && typeof config.show_defrost !== "boolean") throw new Error("ClimatIQ: show_defrost must be boolean");
      if (this._config?.entity !== config.entity && this._el.details.open) this._el.details.close();
      this._config = { ...config };
      this._generation++;
      this._message = "";
      this._render();
    }

    set hass(value) {
      const previous = this._hass;
      this._hass = value;
      const sensor = value?.states?.[this._config?.entity];
      const attrs = sensor?.attributes;
      if (previous && sensor && previous.locale === value.locale && previous.config === value.config &&
          (!this._el.details.open || this._multi === isMulti(value, this._config.entity)) &&
          previous.language === value.language && previous.states[this._config.entity] === sensor &&
          previous.states[attrs.climate_entity] === value.states[attrs.climate_entity] &&
          previous.states[attrs.temperature_entity] === value.states[attrs.temperature_entity]) return;
      this._render();
    }
    openDetails() { this._summary.click(); }
    closeDetails() { this._el.details.close(); }
    get hass() { return this._hass; }
    getCardSize() { return 2; }
    getGridOptions() { return { columns:12, rows:"auto", min_columns:6 }; }

    static getConfigElement() { return document.createElement("climatiq-card-editor"); }
    static getStubConfig(hass) {
      const sensor = Object.values(hass?.states || {}).find(s =>
        s.attributes?.climatiq_system && entityId(s.entity_id, "sensor") && entityId(s.attributes?.climate_entity, "climate"));
      return { entity:sensor?.entity_id || "sensor.climatiq" };
    }

    _model() {
      const hass = this._hass;
      const sensor = hass?.states?.[this._config?.entity];
      const attrs = sensor?.attributes || {};
      const climateId = entityId(attrs.climate_entity, "climate") ? attrs.climate_entity : null;
      const climate = hass?.states?.[climateId];
      const device = climate?.attributes || {};

      const unit = device.temperature_unit || hass?.config?.unit_system?.temperature;
      const unitValid = unit === "°C" || unit === "°F";
      const step = finite(device.target_temp_step) && device.target_temp_step > 0
        ? device.target_temp_step : NaN;
      const canAdjust = attrs.control_requires_confirmation !== true && attrs.shadow_control !== true && !!attrs.climatiq_system && sensor?.state !== "unavailable" && !!climate && ["heat", "cool"].includes(climate.state) &&
        Number.isInteger(device.supported_features) && (device.supported_features & 1) !== 0 &&
        unitValid && finite(device.temperature) && finite(device.min_temp) && finite(device.max_temp) &&
        device.min_temp < device.max_temp && finite(step) && step > 0 &&
        device.temperature >= device.min_temp && device.temperature <= device.max_temp;
      const rawState = sensor?.state;
      const state = ["below", "within", "above", "unavailable"].includes(rawState) ? rawState : "unknown";
      const canRequestHeat = attrs.native_control === true && attrs.automation_state === "active" &&
        attrs.shadow_control !== true && attrs.control_requires_confirmation !== true &&
        state !== "unavailable" && attrs.comfort_learning?.mode === "active" &&
        attrs.comfort_learning.status !== "storage_error" &&
        (climate?.state === "heat" || (climate?.state === "off" && attrs.automatic_heat === true));
      return { sensor, attrs, climateId, climate, device, unit, step, canAdjust, canRequestHeat, state };
    }

    _next(model, direction) {
      if (!model.canAdjust) return null;
      const { device, step } = model;
      const index = (device.temperature - device.min_temp) / step;
      const nextIndex = direction > 0 ? Math.floor(index + 1e-7) + 1 : Math.ceil(index - 1e-7) - 1;
      const value = Number((device.min_temp + nextIndex * step).toFixed(8));
      return value >= device.min_temp - 1e-8 && value <= device.max_temp + 1e-8 &&
        (value - device.temperature) * direction > 1e-8 ? value : null;
    }

    _render() {
      if (!this._config) return;
      const language = languageOf(this._hass);
      const de = language.toLowerCase().startsWith("de");
      const labels = TEXT[de ? "de" : "en"];
      this.lang = de ? "de" : "en";
      const model = this._model();
      const shadow = model.attrs.shadow_control === true;
      const number = value => new Intl.NumberFormat(this.lang, { maximumFractionDigits:2 }).format(value);
      const temp = (value, unit) => finite(value) && ["°C", "°F"].includes(unit) ? `${number(value)} ${unit}` : "—";
      const displayUnit = this._hass?.config?.unit_system?.temperature === "°F" ? "°F" : "°C";
      const comfort = value => temp(finite(value) && displayUnit === "°F" ? value * 9 / 5 + 32 : value, displayUnit);
      const set = (id, value) => { if (this._el[id].textContent !== value) this._el[id].textContent = value; };
      for (const id of ["feeling", "resume"]) set(id, labels[id]);
      const canFeedback = !!model.attrs.climatiq_system && !!model.sensor &&
        typeof this._hass?.callService === "function";
      for (const button of this._el.feelings.querySelectorAll("button")) {
        button.textContent = labels[button.dataset.kind];
        button.setAttribute("aria-disabled", String(this._pending || !canFeedback));
      }
      const needsConfirmation = model.attrs.control_requires_confirmation === true;
      const automation = needsConfirmation ? "blocked" : model.attrs.native_control === true ? model.attrs.automation_state : "disconnected";
      const learning = model.attrs.comfort_learning;
      set("feedbackNote", model.canRequestHeat ? labels.feedbackHeat : labels.feedbackNote);
      this._el.insights.hidden = !learning;
      if (learning) {
        set("learningLabel", de ? "Komfortlernen und Prognose" : "Comfort learning and forecast");
        const progress = de ? `Rückmeldungen an ${learning.days} Tagen` : `Feedback on ${learning.days} days`;
        const target = finite(learning.suggested_target_c) ?
          (de ? "Vorschlag " : "Suggestion ") + comfort(learning.suggested_target_c) :
          (de ? "Noch kein Vorschlag" : "No suggestion yet");
        const preferred = learning.mode === "active" && finite(learning.effective_min_c) && finite(learning.effective_max_c)
          ? (de ? "Bevorzugter Bereich " : "Preferred range ") +
            `${comfort(learning.effective_min_c)} – ${comfort(learning.effective_max_c)}` : target;
        const original = learning.mode === "active" && learning.shift_c && finite(learning.min_limit_c) && finite(learning.max_limit_c)
          ? (de ? " · Startbereich " : " · Initial range ") +
            `${comfort(learning.min_limit_c)} – ${comfort(learning.max_limit_c)}` : "";
        const review = learning.review_limit === "upper"
          ? (de ? " · Anpassungsgrenze erreicht. Obergrenze prüfen." : " · Upper adjustment limit reached. Review that limit.")
          : learning.review_limit === "lower"
            ? (de ? " · Anpassungsgrenze erreicht. Untergrenze prüfen." : " · Lower adjustment limit reached. Review that limit.") : "";
        set("learning", learning.status === "storage_error" ?
          (de ? "Meldungen nicht lesbar" : "Reports unavailable") :
          `${learning.local_hours} · ${progress} · ${preferred}${original}${review}`);
        const forecasts = [30, 60].map(minutes => {
          const value = model.attrs[`thermal_forecast_${minutes}_c`];
          const selected = model.attrs.thermal_quality?.[minutes]?.selected_model;
          if (!finite(value) || !["baseline", "optional"].includes(selected)) return "";
          return `${minutes} min · ${comfort(value)}`;
        }).filter(Boolean);
        this._el.thermal.hidden = !forecasts.length;
        set("thermal", forecasts.join("  /  "));
        this._el.discard.hidden = !model.attrs.comfort_feedback_last_id || learning.status === "storage_error";
        this._el.discard.disabled = this._pending || !canFeedback;
        set("discard", de ? "Letzte Meldung entfernen" : "Remove last report");
      }
      this._el.preview.hidden = shadow || !model.attrs.preview_reason || model.state === "unavailable";
      const forecast = finite(model.attrs.preview_c) ? comfort(model.attrs.preview_c) :
        model.attrs.preview_reason === "mode_conflict" ? labels.conflict : labels.noPreview;
      set("preview", labels.preview + ": " + forecast);
      const stateLabel = automation === "blocked" ? labels.automationBlocked :
        (["disconnected", "paused", "active", "holding"].includes(automation)
          ? labels[automation] : labels.automationUnknown);
      const pause = model.attrs.pause_until;
      const validPause = typeof pause === "string" && /^\d{4}-\d{2}-\d{2}T/.test(pause) && Number.isFinite(Date.parse(pause));
      const roomQuality = model.attrs.room_sensor_quality;
      const carriedAge = automation === "active" && roomQuality?.status === "last_known" &&
        finite(roomQuality.age_s) && roomQuality.age_s > 300 && roomQuality.age_s <= 1800
        ? Math.floor(roomQuality.age_s / 60) : null;
      set("automation", `${labels.automation}: ${stateLabel}` +
        (automation === "paused" && model.attrs.resume_required ? (de ? " · Rückgabe erforderlich" : " · Resume required") :
          automation === "paused" && validPause ? ` · ${labels.until} ${new Intl.DateTimeFormat(this.lang,
          {dateStyle:"short", timeStyle:"short"}).format(new Date(pause))}` : "") +
        (carriedAge !== null ? (de ? ` · letzter Messwert vor ${carriedAge} min` : ` · last reading ${carriedAge} min ago`) : "") +
        (model.attrs.heat_request === "pending" ? ` · ${labels.heatPending}` : ""));
      if (shadow) {
        const shadowState = model.state !== "unavailable" &&
          ["waiting", "blocked", "hold", "proposed"].includes(model.attrs.shadow_state)
          ? model.attrs.shadow_state : "unavailable";
        const shadowLabel = shadowState === "proposed" && model.attrs.shadow_hvac_mode === "heat"
          ? (de ? "Heizstart vorgeschlagen" : "Heating start proposed") : ({waiting:labels.shadowWaiting, blocked:labels.shadowBlocked,
          hold:labels.shadowHold, proposed:labels.shadowProposed})[shadowState] || labels.shadowUnavailable;
        const target = shadowState === "unavailable" ? "—" : comfort(model.attrs.shadow_setpoint_c);
        const step = model.attrs.shadow_step_c;
        const delta = finite(step) && ["hold", "proposed"].includes(shadowState)
          ? ` (${step > 0 ? "+" : ""}${number(displayUnit === "°F" ? step * 9 / 5 : step)} ${displayUnit})` : "";
        set("automation", `${labels.shadow}: ${shadowLabel} · ${labels.shadowTarget}: ${target}${delta}`);
      }
      this._el.resume.hidden = needsConfirmation || shadow || model.attrs.native_control !== true || automation !== "paused";
      this._el.resume.setAttribute("aria-disabled", String(needsConfirmation || shadow || model.attrs.native_control !== true || this._pending || !canFeedback || !validPause));
      set("name", String(model.device.friendly_name || model.attrs.system_name || labels.name));
      set("room", comfort(model.state === "unavailable" ? null : model.attrs.room_c));
      this._el.room.setAttribute("aria-label", `${labels.room}: ${comfort(model.state === "unavailable" ? null : model.attrs.room_c)}`);
      const bandValid = finite(model.attrs.min_c) && finite(model.attrs.max_c) && model.attrs.min_c <= model.attrs.max_c;
      set("band", bandValid ? `${number(displayUnit === "°F" ? model.attrs.min_c * 9 / 5 + 32 : model.attrs.min_c)}–${comfort(model.attrs.max_c)}` : "—");
      set("status", labels[model.state]);
      this._el.status.dataset.state = model.state;
      this._summary.dataset.state = model.state;
      this._el.name.title = this._el.name.textContent;
      this._el.status.title = this._el.status.textContent;
      this._summary.setAttribute("aria-expanded", String(this._el.details.open));
      this._summary.setAttribute("aria-label", `${this._el.name.textContent}. ${labels.room}: ${this._el.room.textContent}. ${labels.band}: ${this._el.band.textContent}. ${labels[model.state]}. ${labels.expand}`);
      this._el.close.setAttribute("aria-label", labels.collapse);
      set("roomTitle", this._el.name.textContent);
      set("comfort", `${this._el.room.textContent} · ${labels.band} ${this._el.band.textContent}`);
      this._el.hint.hidden = model.state === "within";
      set("hint", !model.sensor ? labels.missing : (labels[`${model.state}Hint`] || labels.unknownHint));
      const range = model.attrs.max_c - model.attrs.min_c;
      this._el.scale.hidden = !bandValid || range <= 0 || !finite(model.attrs.room_c) || model.state === "unavailable";
      if (!this._el.scale.hidden) {
        const position = 20 + 60 * (model.attrs.room_c - model.attrs.min_c) / range;
        this._el.scale.style.setProperty("--position", Math.max(2, Math.min(98, position)) + "%");
      }
      const source = this._hass?.states?.[model.attrs.temperature_entity];
      set("source", model.attrs.temperature_entity
        ? labels.external + ": " + (source?.attributes.friendly_name || model.attrs.temperature_entity)
        : labels.source);
      this._el.source.hidden = !model.sensor || model.state === "unavailable";
      set("humidity", labels.humidity);

      for (const id of ["separate", "blocked", "more"]) set(id, labels[id]);
      if (needsConfirmation) set("blocked", de
        ? "Steuerung gesperrt. Bestätige beim Neukonfigurieren, dass andere Regler deaktiviert sind."
        : "Control blocked. Reconfigure and confirm that other controllers are disabled.");
      if (shadow) set("separate", labels.shadowNote);
      set("manual", model.attrs.native_control && model.attrs.automatic_heat ?
        (de ? "Automatischer Heizstart freigegeben. Nach manuellem Ausschalten bleibt das Gerät bis zur Rückgabe aus." :
          "Automatic heating start enabled. Switching off manually keeps this unit off until you resume control.") :
        model.attrs.native_control ? labels.nativeManual : labels.manual);
      this._el.manual.hidden = shadow || needsConfirmation;
      set("targetLabel", labels.target);
      set("target", temp(model.device.temperature, model.unit));
      set("mode", labels[model.climate?.state] || labels.other);
      set("limits", model.canAdjust ? `${labels.limits}: ${temp(model.device.min_temp, model.unit)} – ${temp(model.device.max_temp, model.unit)} · ${labels.step}: ${temp(model.step, model.unit)}` : "");
      this._el.limits.hidden = !model.canAdjust;
      this._el.blocked.hidden = shadow || model.canAdjust;
      this._el.minus.setAttribute("aria-label", labels.less);
      this._el.plus.setAttribute("aria-label", labels.plus);

      this._el.minus.setAttribute("aria-disabled", String(this._pending || this._next(model, -1) === null));
      this._el.plus.setAttribute("aria-disabled", String(this._pending || this._next(model, 1) === null));
      this._el.minus.disabled = shadow || needsConfirmation;
      this._el.plus.disabled = shadow || needsConfirmation;
      this._el.more.setAttribute("aria-disabled", String(!model.climate));
      const rate = model.attrs.defrost_per_hour;
      set("forecast", labels.forecast);
      this._multi = this._el.details.open && isMulti(this._hass, this._config.entity);
      this._el.estimate.hidden = this._config.show_defrost === false || this._multi ||
        model.state === "unavailable" || model.climate?.state !== "heat" || !finite(rate) || rate < 0;
      this._el.humidity.hidden = this._el.estimate.hidden || !model.attrs.humidity_missing;
      set("defrost", finite(rate) ? `${labels.defrost}: ${number(rate)}. ${labels.uncertain}` : "");
      set("feedback", this._message ? labels[this._message] : "");
      this._el.feedback.hidden = !this._message;
      this._el.confirmReason.hidden = shadow || !this._reason || this._message !== "sent";
      if (!this._el.confirmReason.hidden) set("confirmReason", de
        ? `„${labels[this._reason]}“ als Feedback speichern`
        : `Save “${labels[this._reason]}” as feedback`);
      this._el.feedback.classList.toggle("error", ["failed", "feedbackFailed", "resumeFailed", "discardFailed"].includes(this._message));
      this._el.controls?.setAttribute("aria-busy", String(this._pending));
      this._el.feelings.setAttribute("aria-busy", String(this._pending));
    }

    async _comfortAction(service, kind, requestHeat = false) {
      if (this._pending || typeof this._hass?.callService !== "function") return;
      const { attrs, sensor, canRequestHeat } = this._model();
      if (!sensor || !attrs.climatiq_system) return;
      const data = { entity_id:this._config.entity };
      if (service === "feedback") {
        if (!["too_cold", "too_warm", "comfortable", "too_loud", "draft"].includes(kind)) return;
        data.feedback = kind;
        if (attrs.comfort_learning) data.confirmed = true;
        if (requestHeat && canRequestHeat) data.request_heat = true;
      } else if (service === "discard_feedback") {
        if (!attrs.comfort_feedback_last_id || !attrs.comfort_learning) return;
        data.record_id = attrs.comfort_feedback_last_id;
      } else if (service === "resume") {
        if (attrs.control_requires_confirmation === true || attrs.shadow_control === true || attrs.native_control !== true || attrs.automation_state !== "paused" || typeof attrs.pause_until !== "string" ||
            !/^\d{4}-\d{2}-\d{2}T/.test(attrs.pause_until) || !Number.isFinite(Date.parse(attrs.pause_until))) return;
        data.pause_until = attrs.pause_until;
      } else return;
      const generation = this._generation;
      this._pending = true;
      this._message = "saving";
      this._render();
      try {
        await this._hass.callService("climatiq", service, data);
        if (generation === this._generation) this._message = {
          feedback:"feedbackSaved",
          discard_feedback:attrs.native_control === true ? "discardedNative" : "discarded",
          resume:"resumed"
        }[service];
      } catch (_) {
        if (generation === this._generation) this._message = {
          feedback:"feedbackFailed", discard_feedback:"discardFailed", resume:"resumeFailed"
        }[service];
      } finally {
        this._pending = false;
        this._render();
      }
    }

    async _adjust(direction) {
      if (this._pending) return;
      const model = this._model();
      if (model.attrs.shadow_control === true || model.attrs.control_requires_confirmation === true) return;
      const temperature = this._next(model, direction);
      if (temperature === null || typeof this._hass?.callService !== "function") return;
      const generation = this._generation;
      this._pending = true;
      this._message = "saving";
      this._render();
      try {
        await this._hass.callService("climate", "set_temperature", { entity_id:model.climateId, temperature });
        if (generation === this._generation) {
          this._message = "sent";
          this._reason = direction > 0 ? "too_cold" : "too_warm";
        }
      } catch (_) {
        if (generation === this._generation) this._message = "failed";
      } finally {
        this._pending = false;
        this._render();
      }
    }
  }

  class ClimatIQSystemCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({mode:"open"});
      this.shadowRoot.innerHTML = `
        <style>
          :host {display:block;color:var(--primary-text-color)}
          ha-card {display:block;padding:16px}
          h3 {font-size:1rem;font-weight:600;margin:0 0 8px;overflow-wrap:anywhere}
          .meta {font-size:.875rem;line-height:1.55;color:var(--secondary-text-color)}
          .readings {display:flex;flex-wrap:wrap;gap:12px 32px;margin-top:16px}
          strong {display:block;font-size:1.25rem;font-weight:500;line-height:1.5;color:var(--primary-text-color)}
          p {margin:14px 0 0;border-top:1px solid var(--divider-color);padding-top:12px}
          .metrics {margin-top:16px;border-top:1px solid var(--divider-color);padding-top:12px}
          .activity {margin-top:14px;border-top:1px solid var(--divider-color);padding-top:12px}
          .activity dl,.virtual-reference dl {display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 12px;margin:0 0 8px}
          .activity dt,.activity dd,.virtual-reference dt,.virtual-reference dd {margin:0;overflow-wrap:anywhere}
          .activity dd,.virtual-reference dd {text-align:end;color:var(--primary-text-color)}
          .activity .projection {font-weight:500;color:var(--primary-text-color);font-variant-numeric:tabular-nums}
          .activity summary,.virtual-reference summary {cursor:pointer;padding:8px 0;font-size:.82rem}
          .power {display:flex;justify-content:space-between;align-items:baseline;gap:12px}
          .power strong {font-variant-numeric:tabular-nums}
          table {width:100%;border-collapse:collapse;table-layout:fixed;margin-top:8px;font-size:.875rem}
          th, td {padding:8px 4px;vertical-align:top;overflow-wrap:anywhere;text-align:end}
          th:first-child {text-align:start;font-weight:400;width:30%}
          thead th {font-weight:600;color:var(--primary-text-color)}
          tbody tr + tr {border-top:1px solid var(--divider-color)}
          td {color:var(--primary-text-color);font-variant-numeric:tabular-nums}
          small {display:block;font-size:.75rem;font-weight:400;color:var(--secondary-text-color);line-height:1.4}
          [hidden] {display:none!important}
        </style>
        <ha-card>
          <h3 id="title"></h3>
          <div class="meta" id="summary"></div>
          <div class="readings meta" id="readings">
            <div><span id="outside"></span><strong id="temperature"></strong></div>
            <div><span id="rh"></span><strong id="humidity"></strong></div>
          </div>
          <p class="meta" id="estimate"></p>
          <section class="activity meta" id="activity" aria-labelledby="activityTitle" hidden>
            <h3 id="activityTitle"></h3>
            <dl>
              <dt id="compressorLabel"></dt><dd id="compressor"></dd>
              <dt id="defrostLabel"></dt><dd id="defrostState"></dd>
            </dl>
            <div class="projection" id="defrostProjection"></div>
            <small id="activityHumidity"></small>
            <details id="activityDetails">
              <summary id="activityMore"></summary>
              <small id="activityCaveat"></small>
              <small id="activityStats"></small>
            </details>
          </section>
          <section class="metrics meta" id="metrics" aria-labelledby="metricsTitle" hidden>
            <h3 id="metricsTitle"></h3>
            <div class="power" id="powerRow"><span id="powerLabel"></span><strong id="power"></strong></div>
            <table id="daily" aria-labelledby="metricsTitle">
              <thead><tr><th scope="col" id="metricLabel"></th>
                <th scope="col"><span id="today"></span><small id="partial"></small></th>
                <th scope="col"><span id="yesterday"></span><small id="complete"></small></th>
              </tr></thead>
              <tbody>
                <tr id="energyRow"><th scope="row" id="energyLabel"></th><td id="energy_today"></td><td id="energy_yesterday"></td></tr>
                <tr id="degreeRow"><th scope="row" id="degreeLabel"></th><td id="degree_days_today"></td><td id="degree_days_yesterday"></td></tr>
                <tr id="intensityRow"><th scope="row" id="intensityLabel"></th><td id="intensity_today"></td><td id="intensity_yesterday"></td></tr>
              </tbody>
            </table>
            <small id="reference" hidden></small>
          </section>
          <section class="metrics meta" id="forecastQuality" hidden><h3 id="forecastQualityTitle"></h3><div id="forecastQualityRows"></div></section>
          <section class="metrics meta" id="results" aria-labelledby="resultsTitle" hidden>
            <h3 id="resultsTitle"></h3>
            <div id="comfortResult"></div><small id="coverageResult"></small>
            <div id="modelResult"></div>
            <div id="areaResult"></div>
            <div id="comparisonResult"></div><small id="errorResult"></small>
          </section>
          <section class="metrics virtual-reference meta" id="virtualReference" aria-labelledby="virtualReferenceTitle" hidden>
            <h3 id="virtualReferenceTitle"></h3>
            <div id="virtualReferenceStatus"></div>
            <small id="virtualReferenceCoverage"></small>
            <dl id="virtualReferenceEnergy">
              <dt id="virtualReferenceActualLabel"></dt><dd id="virtualReferenceActual"></dd>
              <dt id="virtualReferenceModelLabel"></dt><dd id="virtualReferenceModel"></dd>
              <dt id="virtualReferenceSavingsLabel"></dt><dd id="virtualReferenceSavings"></dd>
              <dt id="virtualReferenceCostLabel"></dt><dd id="virtualReferenceCost"></dd>
            </dl>
            <details id="virtualReferenceDetails">
              <summary id="virtualReferenceMore"></summary>
              <small id="virtualReferenceError"></small>
              <small id="virtualReferenceCold"></small>
              <small id="virtualReferenceHot"></small>
            </details>
            <small id="virtualReferenceNote"></small>
          </section>
        </ha-card>`;
    }

    static getConfigElement() { return document.createElement("climatiq-system-card-editor"); }
    static getStubConfig(hass) { return ClimatIQCard.getStubConfig(hass); }
    getCardSize() {
      return (this.shadowRoot.getElementById("metrics").hidden ? 3 : 8) +
        (this.shadowRoot.getElementById("activity").hidden ? 0 : 3) +
        (this.shadowRoot.getElementById("virtualReference").hidden ? 0 : 3);
    }
    setConfig(config) {
      if (!entityId(config?.entity, "sensor")) throw new Error("ClimatIQ: entity must be sensor.xxx");
      this._entity = config.entity;
      this._config = { ...config };
      this._render();
    }
    set hass(value) {
      this._hass = value;
      this._render();
    }
    _render() {
      if (!this._hass || !this._entity) return;
      const {states, config} = this._hass;
      const languageCode = languageOf(this._hass);
      const de = languageCode.startsWith("de");
      const sensor = states[this._entity];
      const attrs = sensor?.attributes;
      const element = id => this.shadowRoot.getElementById(id);
      const write = (id, value) => {
        if (element(id).textContent !== value) element(id).textContent = value;
      };
      write("title", attrs?.system_name || "ClimatIQ");
      const available = !!attrs?.climatiq_system && sensor.state !== "unavailable";
      element("readings").hidden = !available;
      element("estimate").hidden = true;
      element("activity").hidden = true;
      element("metrics").hidden = true;
      element("results").hidden = true;
      element("virtualReference").hidden = true;
      if (!available) {
        write("summary", de ? "Anlagendaten nicht verfügbar" : "System data unavailable");
        return;
      }
      const rooms = systemsOf(states).get(attrs.climatiq_system) || [];
      const within = rooms.filter(item => item.state === "within").length;
      const unknown = rooms.filter(item => ["unavailable", "unknown"].includes(item.state)).length;
      const summary = de ? `${within} von ${rooms.length} im Komfortbereich` : `${within} of ${rooms.length} in comfort band`;
      write("summary", summary + (unknown ? ` · ${unknown} ${de ? "unbekannt" : "unknown"}` : ""));
      const number = (value, digits = 2) => new Intl.NumberFormat(languageCode, {maximumFractionDigits:digits}).format(value);
      const plant = Object.values(states).filter(item => entityId(item.entity_id, "sensor") &&
        item.attributes?.climatiq_plant === attrs.climatiq_system && item.attributes.scope !== "zone");
      const find = name => {
        const matches = plant.filter(item => item.attributes.climatiq_metric === name);
        return matches.length === 1 && matches[0].state !== "unavailable" ? matches[0] : null;
      };
      const fmt = (v, unit, digits = 1) => finite(v) ? number(v, digits) + " " + unit : "—";
      const text = (g, e) => de ? g : e;
      const comfort = find("comfort_24h"), quality = find("building_model_60m");
      const area = find("area_intensity_7d"), savings = find("savings_7d");
      if (this._config.show_metrics !== false && (comfort || quality || area || savings)) {
        element("results").hidden = false;
        write("resultsTitle", text("Komfort und Verbrauch", "Comfort and electricity"));
        write("comfortResult", comfort ? text("Zu Hause im Bereich (24 h) ", "In band at home (24 h) ") +
          fmt(comfort.attributes.home?.within_pct, "%") : "");
        write("coverageResult", comfort ? text("Messabdeckung ", "Coverage ") + fmt(comfort.attributes.coverage_pct, "%") : "");
        const q = quality?.attributes;
        write("modelResult", q ? text("Fehler nach 1 h ", "1 h error ") + fmt(q.mae_c, "K", 2) +
          text(" · ohne Modell ", " · unchanged ") + fmt(q.persistence_mae_c, "K", 2) : "");
        const unit = "Wh/(m²·Kd)";
        write("areaResult", area && area.attributes.unit_of_measurement === unit && area.state?.trim() && finite(Number(area.state))
          ? text("Strom (7 Tage) ", "Electricity (7 days) ") + fmt(Number(area.state), unit, 2) : "");
        const data = savings?.attributes, change = data?.savings_kwh_7d;
        let result = text("Noch kein belastbarer Wochenvergleich", "No reliable weekly comparison yet");
        if (data?.comparison_quality === "within_validation_error") {
          result = text("Unterschied innerhalb des Modellfehlers", "Difference within model error");
        } else if (data?.comparison_quality === "estimated" && finite(change)) {
          result = fmt(Math.abs(change), "kWh") + (change > 0 ? text(" weniger", " less") : text(" mehr", " more"));
        }
        write("comparisonResult", data ? text("Wettervergleich (7 Tage) · ", "Weather comparison (7 days) · ") + result : "");
        write("errorResult", data && finite(data.validation_error_kwh_7d)
          ? text("Typischer Vergleichsfehler ", "Typical comparison error ") + fmt(data.validation_error_kwh_7d, "kWh") : "");
      }
      const reference = find("reference_status");
      if (this._config.show_metrics !== false && reference) {
        const d = reference.attributes;
        const statuses = {
          no_data:text("Daten werden gesammelt", "Collecting data"),
          no_support:text("Betriebsbedingungen außerhalb des Modellbereichs", "Operating conditions outside the model's range"),
          low_coverage:text("Zu geringe Datenabdeckung", "Insufficient coverage"),
          poor_fit:text("Modell passt nicht zu den Messwerten", "Model does not fit measurements"),
          unequal_comfort:text("Komfort unterscheidet sich", "Comfort differs"),
          uncertain:text("Stromunterschied innerhalb des Modellfehlers", "Electricity difference within model error"),
          comparable:text("Vergleich verfügbar", "Comparison available"),
        };
        const tracking = {
          observing:text("Erfassung läuft", "Collecting measurements"),
          waiting:text("Wartet auf geeignete Messwerte", "Waiting for suitable readings"),
          unavailable:text("Erfassung pausiert", "Data collection paused"),
          error:text("Fehler bei der Erfassung", "Data collection error"),
        };
        const quality = Object.hasOwn(statuses, reference.state) ? statuses[reference.state] : "—";
        const sampling = Object.hasOwn(tracking, d.tracking) ? tracking[d.tracking] : "";
        element("virtualReference").hidden = false;
        write("virtualReferenceTitle", text("Virtuelle Referenz (7 Tage)", "Virtual reference (7 days)"));
        write("virtualReferenceStatus", sampling ? `${quality} · ${sampling}` : quality);
        write("virtualReferenceCoverage", finite(d.coverage_pct)
          ? text("Datenabdeckung ", "Coverage ") + fmt(d.coverage_pct, "%") : "");
        element("virtualReferenceEnergy").hidden = !finite(d.actual_kwh) || !finite(d.reference_kwh);
        write("virtualReferenceActualLabel", text("Gemessener Verbrauch", "Measured electricity"));
        write("virtualReferenceActual", fmt(d.actual_kwh, "kWh", 2));
        write("virtualReferenceModelLabel", text("Modellierter Verbrauch", "Modelled electricity"));
        write("virtualReferenceModel", fmt(d.reference_kwh, "kWh", 2));
        const hasSavings = reference.state === "comparable" && finite(d.savings_kwh);
        const hasCost = d.cost_status === "comparable" && finite(d.savings_eur);
        for (const [field, shown] of [["Savings", hasSavings], ["Cost", hasCost]]) {
          element("virtualReference" + field + "Label").hidden = !shown;
          element("virtualReference" + field).hidden = !shown;
        }
        write("virtualReferenceSavingsLabel", text("Geschätzte Stromeinsparung", "Estimated electricity savings"));
        write("virtualReferenceSavings", hasSavings ? fmt(d.savings_kwh, "kWh", 2) +
          (finite(d.savings_pct) ? ` (${fmt(d.savings_pct, "%")})` : "") : "");
        write("virtualReferenceCostLabel", text("Geschätzte Kosteneinsparung", "Estimated cost savings"));
        write("virtualReferenceCost", hasCost ? fmt(d.savings_eur, "€", 2) : "");
        element("virtualReferenceDetails").hidden = element("virtualReferenceEnergy").hidden;
        write("virtualReferenceMore", text("Modellfehler und Komfort", "Model error and comfort"));
        write("virtualReferenceError", finite(d.error_kwh) ?
          text("Mittlerer absoluter Stromfehler je Viertelstunde ", "Mean absolute electricity error per 15 min ") + fmt(d.error_kwh, "kWh", 3) : "");
        for (const [id, label, actual, model] of [
          ["Cold", text("Zu kühl", "Too cold"), d.actual_cold_kh, d.reference_cold_kh],
          ["Hot", text("Zu warm", "Too warm"), d.actual_hot_kh, d.reference_hot_kh],
        ]) {
          write("virtualReference" + id, finite(actual) && finite(model) ?
            `${label} · ${fmt(actual, "K·h", 2)} / ${fmt(model, "K·h", 2)}` : "");
        }
        write("virtualReferenceNote", text(
          "Vergleicht gemessene Zeitabschnitte mit einem simulierten konventionellen Thermostat im selben Zeitraum. Die tatsächliche Einsparung kann abweichen.",
          "Compares measured intervals with a simulated conventional thermostat over the same period. Actual savings may differ."
        ));
      }
      const metricUnits = {power:"W", energy_today:"kWh", energy_yesterday:"kWh",
        degree_days_today:"Kd", degree_days_yesterday:"Kd", intensity_today:"kWh/Kd", intensity_yesterday:"kWh/Kd"};
      const metrics = plant.filter(item => Object.hasOwn(metricUnits, item.attributes.climatiq_metric));
      element("metrics").hidden = this._config.show_metrics === false || metrics.length === 0;
      if (!element("metrics").hidden) {
        const labels = de ? {
          metricsTitle:"Strom & Wetter", powerLabel:"Leistung jetzt", metricLabel:"Kennzahl", today:"Heute", yesterday:"Gestern",
          partial:"bisher", complete:"ganzer Tag", energyLabel:"Verbrauch", intensityLabel:"Je Heizgradtag",
          degreeLabel:"Heizgradtage", reference:"Basistemperatur", missing:"Nicht verfügbar"
        } : {
          metricsTitle:"Electricity & weather", powerLabel:"Power now", metricLabel:"Metric", today:"Today", yesterday:"Yesterday",
          partial:"so far", complete:"full day", energyLabel:"Energy", intensityLabel:"Per degree day",
          degreeLabel:"Heating degree days", reference:"Base temperature", missing:"Unavailable"
        };
        for (const id of ["metricsTitle", "powerLabel", "metricLabel", "today", "yesterday", "partial", "complete", "energyLabel", "intensityLabel", "degreeLabel"]) write(id, labels[id]);
        element("powerRow").hidden = !metrics.some(item => item.attributes.climatiq_metric === "power");
        element("daily").hidden = !metrics.some(item => item.attributes.climatiq_metric !== "power");
        for (const [row, prefix] of [["degreeRow","degree_days_"], ["energyRow","energy_"], ["intensityRow","intensity_"]]) {
          element(row).hidden = !metrics.some(item => item.attributes.climatiq_metric.startsWith(prefix));
        }
        element("reference").hidden = element("degreeRow").hidden && element("intensityRow").hidden;
        const base = metrics.find(item => /^(degree_days|intensity)_/.test(item.attributes.climatiq_metric) &&
          finite(item.attributes.reference_c))?.attributes.reference_c;
        write("reference", labels.reference + " " + (finite(base) ? number(base) + " °C" : "—"));
        for (const [kind, unit] of Object.entries(metricUnits)) {
          const matches = metrics.filter(item => item.attributes.climatiq_metric === kind);
          const metric = matches.length === 1 ? matches[0] : null;
          const raw = metric?.state;
          const valid = typeof raw === "string" && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(raw.trim()) &&
            Number.isFinite(Number(raw)) && metric.attributes.unit_of_measurement === unit;
          const cell = element(kind);
          cell.textContent = valid ? `${number(Number(raw), 3)} ${unit}` : "—";
          cell.title = valid ? "" : labels.missing;
        }
      }
      const kinds = ["setpoint", "fan", "cooling", "recovery", "energy"];
      const labels = de ? ["Sollwert", "Lüfter", "Abkühlung", "Rückkehr", "Stromverbrauch"] : ["Setpoint", "Fan speed", "Cooling", "Recovery", "Electricity use"];
      const forecasts = plant.filter(item => kinds.some(kind => item.attributes.climatiq_metric === `forecast_${kind}`));
      element("forecastQuality").hidden = this._config.show_metrics === false || !forecasts.length;
      if (!element("forecastQuality").hidden) {
        write("forecastQualityTitle", text("Prognosegüte", "Forecast accuracy"));
        const rows = element("forecastQualityRows");
        rows.replaceChildren();
        kinds.forEach((kind, index) => {
          const matches = forecasts.filter(item => item.attributes.climatiq_metric === `forecast_${kind}`);
          if (!matches.length) return;
          const metric = matches.length === 1 ? matches[0] : null;
          const samples = Number(metric?.attributes.samples);
          const value = Number(metric?.state);
          const valid = metric && !["unknown", "unavailable"].includes(metric.state) && Number.isFinite(value) && Number.isFinite(samples) && samples > 0;
          const unit = kind === "recovery" ? "min" : kind === "energy" ? "kWh" : "K";
          const skill = Number(metric?.attributes.skill_pct);
          const row = document.createElement("div");
          row.textContent = `${labels[index]}: ${valid ? `${number(value, kind === "energy" ? 3 : 1)} ${unit} · ${number(samples, 0)} ${text("Messungen", "samples")}` : text("Noch keine Messungen", "No observations yet")}${valid && Number.isFinite(skill) ? ` · ${number(skill, 0)} % ${text("gegenüber Fortführung", "vs persistence")}` : ""}`;
          rows.append(row);
        });
      }
      const fahrenheit = config?.unit_system?.temperature === "°F";
      write("outside", de ? "Außentemperatur" : "Outdoor temperature");
      write("rh", de ? "Außenfeuchte" : "Outdoor humidity");
      write("temperature", !finite(attrs.outdoor_c) ? "—" : fahrenheit
        ? number(attrs.outdoor_c * 9 / 5 + 32) + " °F" : number(attrs.outdoor_c) + " °C");
      write("humidity", finite(attrs.humidity_pct) ? number(attrs.humidity_pct) + " %" : "—");
      const heating = rooms.some(item => states[item.attributes.climate_entity]?.state === "heat");
      const activities = Object.values(states).filter(item => entityId(item.entity_id, "sensor") &&
        item.attributes?.climatiq_plant === attrs.climatiq_system && item.attributes.climatiq_metric === "plant_activity");
      if (this._config.show_defrost !== false && activities.length) {
        const activity = activities.length === 1 ? activities[0] : null;
        const valid = !!activity && !["unknown", "unavailable"].includes(activity.state);
        const data = valid ? activity.attributes : {};
        const labels = de ? {
          title:"Anlagenaktivität", compressor:"Verdichter", defrost:"Abtauung",
          running:"Läuft", idle:"Ruht", uncertain:"Unklar", active:"Aktiv", inactive:"Inaktiv", possible:"Möglich",
          sensor:"gemessen", frequency:"aus Frequenz abgeleitet", power:"aus Leistung abgeleitet", unknown:"Quelle unbekannt",
          projection:"Erwartete Abtauungen nächste Stunde", caveat:"Schätzung bei unveränderten Bedingungen. Der Laufanteil bezieht sich auf die letzte Stunde. Die Zähler starten beim Neuladen.",
          observation:"Beobachtet", duty:"Laufanteil", starts:"Abgeleitete Starts", cycles:"Abgeleitete vollständige Kurzzyklen",
          humidity:"Ohne Außenfeuchte wird gesättigte Luft angenommen.", unavailable:"Anlagendaten nicht verfügbar."
        } : {
          title:"Plant activity", compressor:"Compressor", defrost:"Defrost",
          running:"Running", idle:"Idle", uncertain:"Uncertain", active:"Active", inactive:"Inactive", possible:"Possible",
          sensor:"measured", frequency:"inferred from frequency", power:"inferred from power", unknown:"unknown source",
          projection:"Expected defrost events next hour", caveat:"Projection with unchanged conditions using the past hour's duty cycle. Counters reset on reload.",
          observation:"Observed", duty:"Duty", starts:"Inferred starts", cycles:"Inferred complete short cycles",
          humidity:"Without outdoor humidity, saturated air is assumed.", unavailable:"Plant data unavailable."
        };
        const state = (key, allowed) => allowed.includes(data[key]) ? labels[data[key]] : labels.uncertain;
        const source = (key, allowed) => allowed.includes(data[key]) ? labels[data[key]] : labels.unknown;
        const nonnegative = value => finite(value) && value >= 0 ? number(value) : "—";
        const count = value => Number.isInteger(value) && value >= 0 ? number(value) : "—";
        element("activity").hidden = false;
        write("activityTitle", labels.title);
        write("compressorLabel", labels.compressor);
        write("defrostLabel", labels.defrost);
        write("compressor", `${state("compressor_state", ["running", "idle"])} · ${source("compressor_source", ["sensor", "frequency", "power"])}`);
        write("defrostState", `${state("defrost_state", ["active", "inactive", "possible"])} · ${source("defrost_source", ["sensor", "power"])}`);
        const weatherOnly = !finite(data.expected_defrost_next_hour) && heating &&
          finite(data.defrost_per_hour) && data.defrost_per_hour >= 0;
        write("defrostProjection", !valid ? labels.unavailable : weatherOnly
          ? `${TEXT[de ? "de" : "en"].defrost}: ${number(data.defrost_per_hour)}`
          : `${labels.projection}: ${nonnegative(data.expected_defrost_next_hour)}`);
        element("activityDetails").hidden = !valid;
        write("activityMore", de ? "Laufzeit und Schätzgrundlage" : "Runtime and estimate details");
        write("activityCaveat", valid ? labels.caveat : labels.unavailable);
        const duty = finite(data.duty_fraction) && data.duty_fraction >= 0 && data.duty_fraction <= 1
          ? number(data.duty_fraction * 100) + " %" : "—";
        write("activityStats", `${labels.observation}: ${nonnegative(data.observed_minutes)} min · ${labels.duty}: ${duty} · ` +
          `${labels.starts}: ${count(data.estimated_starts)} · ${labels.cycles}: ${count(data.estimated_short_cycles)}`);
        element("activityStats").hidden = !valid;
        write("activityHumidity", data.humidity_known === false ? labels.humidity : "");
        element("activityHumidity").hidden = data.humidity_known !== false || !(weatherOnly || finite(data.expected_defrost_next_hour));
      } else if (this._config.show_defrost !== false && !activities.length && heating && finite(attrs.defrost_per_hour) && attrs.defrost_per_hour >= 0) {
        const labels = TEXT[de ? "de" : "en"];
        element("estimate").hidden = false;
        write("estimate", `${labels.defrost}: ${number(attrs.defrost_per_hour)}. ` +
          (attrs.humidity_missing ? labels.humidity : labels.uncertain));
      }
    }
  }

  // Geometry is shared by all installations. Only reported HVAC actions drive
  // the directional markers. Plant electricity is never split between rooms.
  class ClimatIQFlowCard extends HTMLElement {
    static getConfigElement() { return document.createElement("climatiq-flow-card-editor"); }
    static getStubConfig(hass) { return ClimatIQCard.getStubConfig(hass); }
    getGridOptions() {
      const compact = this._nodes.size > 0 && this._nodes.size <= 3;
      return {columns:12, min_columns:6, rows:compact ? 5 : 7, min_rows:compact ? 5 : 6};
    }
    getCardSize() { return this.getGridOptions().rows + 1; }

    constructor() {
      super();
      this.attachShadow({mode:"open"});
      this._nodes = new Map();
      this.shadowRoot.innerHTML = `
        <style>
          :host {display:block;height:100%;min-width:0;color:var(--primary-text-color,#202936);font-family:var(--ha-font-family,inherit);
            --muted:var(--secondary-text-color,#59636e);--ink:var(--primary-text-color,#202936);
            --line:var(--divider-color,#d7dfe5);font-variant-numeric:tabular-nums}
          ha-card {display:flex;flex-direction:column;box-sizing:border-box;height:100%;padding:12px;
            container-type:inline-size;overflow:auto}
          [hidden] {display:none!important}
          header {display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
          h3 {font-size:1.04rem;line-height:1.35;margin:0;font-weight:600;overflow-wrap:anywhere}
          small,#empty {font-size:.81rem;line-height:1.45;color:var(--muted)}
          button {font:inherit;color:inherit;background:none;border:0;border-radius:12px;padding:0;
            cursor:pointer;touch-action:manipulation;min-height:44px}
          button:hover {background:var(--secondary-background-color,rgba(127,140,154,.12))}
          button:focus-visible {outline:2px solid var(--primary-color,#007fc1);outline-offset:1px}
          #diagram {flex:1;display:flex;flex-direction:column;padding-top:8px;min-width:var(--bank-width)}
          .bank {display:grid;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr)}
          .pipes {display:block;width:100%;height:0;min-height:24px;flex:1 0 42px;overflow:visible}
          #hub {display:grid;grid-template-columns:1fr minmax(0,34%) 1fr;align-items:center;margin-block:4px}
          #outdoor {grid-column:2;grid-row:1;display:grid;justify-items:center;gap:2px;min-width:0}
          #outdoor svg {width:clamp(68px,22cqi,96px);max-width:96%;display:block;color:var(--ink)}
          #outLabel {font-size:.77rem;line-height:1.2;color:var(--muted)}
          #status {text-align:end;flex:1;font-size:.77rem}
          path.pipe {stroke:var(--line);stroke-width:3;vector-effect:non-scaling-stroke;fill:none;stroke-linecap:round}
          path.lit {stroke:currentColor;opacity:.38}
          path.moving {stroke:currentColor;stroke-width:4;stroke-dasharray:1 17;animation:travel 1.45s linear infinite}
          path.moving[data-action=cooling] {animation-direction:reverse}
          [data-action=heating] {--activity:var(--state-climate-heat-color,#e97a21)}
          [data-action=cooling] {--activity:var(--state-climate-cool-color,#2198e0)}
          [data-action=drying],[data-action=fan] {--activity:var(--primary-color,#008c95)}
          .pipes path, .vents {color:var(--activity,var(--muted))}
          .turbine {transform-origin:38px 35px}
          .running .turbine {animation:spin 4s linear infinite}
          .indoor {display:flex;flex-direction:column;align-items:center;justify-content:center;min-width:0;gap:1px}
          .indoor svg {width:clamp(36px,12cqi,50px);display:block}
          #upper .indoor {flex-direction:column-reverse}
          .name {overflow:hidden;white-space:nowrap;text-overflow:ellipsis;font-size:.84rem;font-weight:550;line-height:1.3}
          .readout {display:grid;grid-template-columns:minmax(0,1fr);width:100%;gap:2px}
          .temperature,strong {font-size:1.02rem;font-weight:550;line-height:1.2}
          .state {display:flex;align-items:center;justify-content:center;gap:5px;line-height:1.2;font-size:.76rem}
          .state::before {content:"";height:6px;width:6px;border-radius:50%;background:var(--activity,var(--line));flex:none}
          .wind {opacity:0}
          .indoor[data-action=heating] .wind,.indoor[data-action=cooling] .wind,
          .indoor[data-action=fan] .wind,.indoor[data-action=drying] .wind {opacity:.85}
          #numbers {display:contents}
          #numbers div {grid-row:1;display:grid;justify-items:center;gap:2px;min-width:0;text-align:center;overflow-wrap:anywhere}
          #powerCell {grid-column:1}
          #energyCell {grid-column:3}
          #numbers svg {width:22px;fill:none;stroke:var(--primary-color,#087b88);stroke-width:1.8;
            stroke-linejoin:round;stroke-linecap:round;margin-bottom:2px}
          #empty {padding-block:12px}
          dialog {padding:0;margin:auto;border:0;border-radius:var(--ha-card-border-radius,16px);
            width:min(440px,calc(100vw - 24px));max-width:none;max-height:90dvh;
            color:inherit;background:var(--card-background-color,#fff);overscroll-behavior:contain}
          dialog::backdrop {background:rgba(12,21,32,.48)}
          dialog header {padding:10px 12px 0 16px}
          dialog button {font-size:24px;width:44px}
          dialog climatiq-system-card {--ha-card-border-width:0;--ha-card-box-shadow:none}
          dialog p {padding:0 16px 16px;margin:0;font-size:.82rem;color:var(--muted);line-height:1.5}
          @keyframes travel {to {stroke-dashoffset:-18}}
          @keyframes spin {to {transform:rotate(360deg)}}
          @media (prefers-reduced-motion: reduce) { .running .turbine,path.moving {animation:none} }
          @container (max-width:310px) {
            .state,.name,#outLabel {font-size:.73rem}
            .temperature,strong {font-size:.9rem}
            .indoor svg {width:34px}
          }
        </style>
        <ha-card>
          <header><h3 id="title"></h3><small id="status"></small></header>
          <div id="empty" hidden></div>
          <div id="diagram">
            <div class="bank" id="upper"></div>
            <svg class="pipes" id="up" aria-hidden="true" viewBox="0 0 100 100" preserveAspectRatio="none"></svg>
            <div id="hub">
            <button type="button" id="outdoor" aria-haspopup="dialog">
              <svg aria-hidden="true" viewBox="0 0 112 78" fill="none" stroke="currentColor" stroke-width="1.7">
                <path d="M15 66v6h13v-6m55 0v6h13v-6"/>
                <rect x="3" y="5" width="106" height="61" rx="6" fill="currentColor" fill-opacity=".045"/>
                <path d="M75 5v61M81 16h21M81 21h21M81 26h21M81 31h21M81 36h21M81 41h21M81 46h21" opacity=".52"/>
                <circle cx="38" cy="35" r="25"/><circle cx="38" cy="35" r="21" opacity=".3"/>
                <g class="turbine" fill="currentColor" stroke="none" fill-opacity=".62">
                  <path d="M38 31Q25 23 37 15Q55 13 42 32Z"/>
                  <path transform="rotate(120 38 35)" d="M38 31Q25 23 37 15Q55 13 42 32Z"/>
                  <path transform="rotate(240 38 35)" d="M38 31Q25 23 37 15Q55 13 42 32Z"/>
                  <circle cx="38" cy="35" r="4"/>
                </g>
                <rect x="85" y="55" width="12" height="3" rx="1" stroke="none" fill="var(--primary-color,#139d96)"/>
              </svg>
              <strong id="outside"></strong><span id="outLabel"></span>
            </button>
            <div id="numbers">
              <div id="powerCell">
                <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M14 2 4 14h7l-1 8 10-12h-7z"/></svg>
                <strong id="power"></strong><small id="powerLabel"></small>
              </div>
              <div id="energyCell">
                <svg aria-hidden="true" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="3"/>
                  <path d="M7 3v4m10-4v4M3 10h18M8 17v-2m4 2v-4m4 4v-3"/></svg>
                <strong id="energy"></strong><small id="energyLabel"></small>
              </div>
            </div>
            </div>
            <svg class="pipes" id="down" aria-hidden="true" viewBox="0 0 100 100" preserveAspectRatio="none"></svg>
            <div class="bank" id="lower"></div>
          </div>
        </ha-card>
        <dialog id="plantDetails" aria-labelledby="outTitle">
          <header><h3 id="outTitle"></h3><button type="button" id="closePlant">×</button></header>
          <climatiq-system-card></climatiq-system-card>
          <p id="note"></p>
        </dialog>
        <climatiq-card details-only></climatiq-card>`;
      const el = this.ui = Object.fromEntries([...this.shadowRoot.querySelectorAll("[id]")].map(e => [e.id,e]));
      this._plant = this.shadowRoot.querySelector("climatiq-system-card");
      this._room = this.shadowRoot.querySelector("climatiq-card");
      el.outdoor.onclick = () => {
        this._plant.hass = this._hass;
        el.plantDetails.showModal();
        el.plantDetails.scrollTop = 0;
      };
      el.closePlant.onclick = () => el.plantDetails.close();
      el.plantDetails.onclose = () => el.outdoor.focus({preventScroll:true});
      el.plantDetails.onclick = event => {
        if (event.target !== el.plantDetails) return;
        const b = el.plantDetails.getBoundingClientRect();
        if (event.clientX < b.left || event.clientX > b.right || event.clientY < b.top || event.clientY > b.bottom) el.plantDetails.close();
      };
    }

    setConfig(config) {
      if (!entityId(config?.entity, "sensor")) throw new Error("ClimatIQ: entity must be sensor.xxx");
      if (this._config?.entity !== config.entity) {
        this.ui.plantDetails.close();
        this._room.closeDetails();
        this._selected = null;
      }
      this._config = {...config};
      this._plant.setConfig({...config, type:"custom:climatiq-system-card"});
      this._render();
    }
    set hass(value) { this._hass = value; this._render(); }

    _makeRoom(id) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "indoor";
      button.dataset.entity = id;
      button.setAttribute("aria-haspopup","dialog");
      button.innerHTML = `
        <svg viewBox="0 0 52 48" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
          <rect x="2" y="7" width="48" height="22" rx="4" fill="currentColor" fill-opacity=".04"/>
          <path d="M7 28v-5h38v5M36 13h7" opacity=".65"/>
          <g class="vents"><path d="M10 26h32"/><path class="wind" d="M16 34q0 4-4 6M26 34v9M36 34q0 4 4 6"/></g>
        </svg>
        <span class="readout"><span class="name"></span><span class="temperature"></span><small class="state"></small></span>`;
      button.onclick = () => {
        this._selected = id;
        this._room.setConfig({entity:id, show_defrost:false});
        this._room.hass = this._hass;
        this._room.openDetails();
      };
      this._nodes.set(id,button);
      return button;
    }

    _render() {
      if (!this._hass || !this._config) return;
      const {states,config} = this._hass;
      const lang = languageOf(this._hass);
      const de = lang.toLowerCase().startsWith("de");
      const labels = de ? {
        heating:"Heizt", cooling:"Kühlt", heat:"Heizmodus", cool:"Kühlmodus", fan:"Lüftet", drying:"Entfeuchtet",
        off:"Aus", idle:"Bereit", unknown:"Unbekannt", other:"Betrieb", running:"Verdichter läuft", inferred:"Läuft vermutlich",
        defrost:"Taut ab", possible:"Abtauen möglich", unavailable:"Anlage nicht verfügbar",
        outdoor:"Außengerät", power:"Leistung", energy:"Heute", close:"Schließen",
        note:"Die Punkte zeigen gemeldetes Heizen oder Kühlen. Die Geschwindigkeit sagt nichts über die Wärmemenge aus. Der Stromverbrauch gilt für die gesamte Anlage."
      } : {
        heating:"Heating", cooling:"Cooling", heat:"Heat mode", cool:"Cool mode", fan:"Fan", drying:"Drying",
        off:"Off", idle:"Idle", unknown:"Unknown", other:"On", running:"Compressor on", inferred:"Likely running",
        defrost:"Defrosting", possible:"Possible defrost", unavailable:"System unavailable",
        outdoor:"Outdoor unit", power:"Power", energy:"Today", close:"Close",
        note:"Moving dots indicate reported heating or cooling. Speed does not represent heat output. Electricity use covers the entire system."
      };
      const el = this.ui;
      const anchor = states?.[this._config.entity];
      const system = anchor?.attributes?.climatiq_system;
      const rooms = systemsOf(states).get(system) || [];
      const available = !!rooms.length && rooms.some(s => s.entity_id === this._config.entity);
      el.title.textContent = anchor?.attributes?.system_name || "ClimatIQ";
      el.empty.textContent = labels.unavailable;
      el.empty.hidden = available;
      el.diagram.hidden = !available;
      if (!available || !rooms.some(r => r.entity_id === this._selected)) {
        this._room.closeDetails();
        this._selected = null;
      }
      if (!available) {
        el.plantDetails.close();
        el.outside.textContent = "";
        el.numbers.hidden = true;
        return;
      }
      if (this._selected) this._room.hass = this._hass;
      if (el.plantDetails.open) this._plant.hass = this._hass;
      const formatter = new Intl.NumberFormat(lang,{maximumFractionDigits:1});
      const kinds = ["setpoint", "fan", "cooling", "recovery", "energy"];
      const forecastLabels = de ? ["Sollwert", "Lüfter", "Abkühlung", "Rückkehr", "Stromverbrauch"] : ["Setpoint", "Fan speed", "Cooling", "Recovery", "Electricity use"];
      const forecasts = plant.filter(item => kinds.some(kind => item.attributes.climatiq_metric === `forecast_${kind}`));
      element("forecastQuality").hidden = this._config.show_metrics === false || !forecasts.length;
      if (!element("forecastQuality").hidden) {
        write("forecastQualityTitle", text("Prognosegüte", "Forecast accuracy"));
        const rows = element("forecastQualityRows");
        rows.replaceChildren();
        kinds.forEach((kind, index) => {
          const matches = forecasts.filter(item => item.attributes.climatiq_metric === `forecast_${kind}`);
          if (!matches.length) return;
          const metric = matches.length === 1 ? matches[0] : null;
          const samples = Number(metric?.attributes.samples);
          const value = Number(metric?.state);
          const valid = metric && !["unknown", "unavailable"].includes(metric.state) && Number.isFinite(value) && Number.isFinite(samples) && samples > 0;
          const unit = kind === "recovery" ? "min" : kind === "energy" ? "kWh" : "K";
          const skill = Number(metric?.attributes.skill_pct);
          const row = document.createElement("div");
          row.textContent = `${forecastLabels[index]}: ${valid ? `${number(value, kind === "energy" ? 3 : 1)} ${unit} · ${number(samples, 0)} ${text("Messungen", "samples")}` : text("Noch keine Messungen", "No observations yet")}${valid && Number.isFinite(skill) ? ` · ${number(skill, 0)} % ${text("gegenüber Fortführung", "vs persistence")}` : ""}`;
          rows.append(row);
        });
      }
      const fahrenheit = config?.unit_system?.temperature === "°F";
      const temperature = c => finite(c) ? formatter.format(fahrenheit ? c * 1.8 + 32 : c) + (fahrenheit ? " °F" : " °C") : "—";
      const metrics = Object.values(states).filter(s => entityId(s.entity_id,"sensor") && s.attributes?.climatiq_plant === system);
      const metric = key => {
        const matches = metrics.filter(m => m.attributes.climatiq_metric === key);
        return matches.length === 1 ? matches[0] : null;
      };
      const display = (source, unit, digits) => {
        const raw = source?.state;
        return typeof raw === "string" && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(raw.trim()) &&
          source.attributes.unit_of_measurement === unit && finite(Number(raw))
          ? new Intl.NumberFormat(lang,{maximumFractionDigits:digits}).format(Number(raw)) + " " + unit : "—";
      };
      const power = metric("power"), energy = metric("energy_today");
      el.numbers.hidden = this._config.show_metrics === false || !(power || energy);
      el.powerCell.hidden = !power;
      el.energyCell.hidden = !energy;
      el.powerLabel.textContent = labels.power;
      el.energyLabel.textContent = labels.energy;
      el.power.textContent = display(power,"W",0);
      el.energy.textContent = display(energy,"kWh",2);
      const outside = rooms.find(s => s.state !== "unavailable" && finite(s.attributes.outdoor_c));
      el.outside.textContent = temperature(outside?.attributes.outdoor_c);
      el.outLabel.textContent = el.outTitle.textContent = labels.outdoor;
      el.closePlant.setAttribute("aria-label", labels.close);
      el.note.textContent = labels.note;
      const monitor = metric("plant_activity");
      const data = monitor && !["unknown","unavailable"].includes(monitor.state) ? monitor.attributes : {};
      const defrost = data.defrost_state === "active";
      const running = data.compressor_state === "running";
      const motion = this._config.animate !== false;
      el.outdoor.classList.toggle("running", motion && running);
      el.status.textContent = defrost ? labels.defrost : this._config.show_defrost !== false && data.defrost_state === "possible" ? labels.possible
        : running ? (data.compressor_source === "sensor" ? labels.running : labels.inferred)
        : data.compressor_state === "idle" ? labels.idle : "";

      const ids = rooms.map(s => s.entity_id);
      for (const [id,node] of this._nodes) {
        if (!ids.includes(id)) { node.remove(); this._nodes.delete(id); }
      }
      const split = ids.length <= 3 ? 0 : Math.ceil(ids.length / 2);
      el.upper.hidden = el.up.hidden = !split;
      el.diagram.style.setProperty("--bank-width", Math.max(split, ids.length - split) * 78 + "px");
      const actions = rooms.map((sensor,index) => {
        const attrs = sensor.attributes;
        const unit = states[attrs.climate_entity];
        const mode = unit?.state;
        const action = unit?.attributes?.hvac_action;
        const valid = sensor.state !== "unavailable" && mode && !["unavailable","unknown"].includes(mode);
        let state = "unknown";
        if (valid) {
          if (mode === "off") state = "off";
          else if (action === "heating" && ["heat","auto","heat_cool"].includes(mode)) state = "heating";
          else if (action === "cooling" && ["cool","auto","heat_cool"].includes(mode)) state = "cooling";
          else if (["idle","fan","drying","off"].includes(action)) state = action;
          else if (["heat","cool"].includes(mode)) state = mode;
          else state = "other";
        }
        const id = sensor.entity_id;
        const button = this._nodes.get(id) || this._makeRoom(id);
        const bank = index < split ? el.upper : el.lower;
        const position = index < split ? index : index - split;
        if (bank.children[position] !== button) bank.insertBefore(button, bank.children[position] || null);
        button.dataset.action = state;
        const name = unit?.attributes?.friendly_name || attrs.friendly_name || attrs.climate_entity;
        button.title = name;
        button.querySelector(".name").textContent = name;
        button.querySelector(".temperature").textContent = temperature(sensor.state === "unavailable" ? null : attrs.room_c);
        button.querySelector(".state").textContent = labels[state];
        return state;
      });

      // Rebuild only on topology or action changes so polling cannot restart motion.
      const key = JSON.stringify([actions,defrost,motion,data.compressor_state]);
      if (this._pipesKey === key) return;
      this._pipesKey = key;
      // A normalized SVG spans each flexible gap. Its endpoints line up with
      // the centres of the equal-width columns even as a section is resized.
      for (const [svg,bank,start,end] of [[el.up,actions.slice(0,split),100,0],[el.down,actions.slice(split),0,100]]) {
        const paths = [], active = [];
        for (const [i,action] of bank.entries()) {
          const x = 100 * (i + .5) / bank.length;
          const d = `M50 ${start} C50 50 ${x} 50 ${x} ${end}`;
          paths.push(`<path class="pipe" d="${d}"/>`);
          if (["heating","cooling"].includes(action) && !defrost && data.compressor_state !== "idle") {
            active.push(`<path data-action="${action}" class="pipe lit" d="${d}"/>`);
            if (motion) active.push(`<path data-action="${action}" class="pipe moving" d="${d}"/>`);
          }
        }
        svg.innerHTML = paths.concat(active).join("");
      }
    }
  }

  class ClimatIQEditor extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({mode:"open"});
      this.shadowRoot.innerHTML = `
        <style>
          :host {display:grid;gap:14px;padding-block:8px;color:var(--primary-text-color)}
          label {display:flex;align-items:center;gap:10px;min-height:44px}
          select {display:block;width:100%;margin-top:8px;min-height:48px;padding:10px;
            border:1px solid var(--divider-color);border-radius:8px;font:inherit;color:inherit;
            background:var(--card-background-color,#fff)}
          input {width:20px;height:20px;accent-color:var(--primary-color)}
          [hidden] {display:none!important}
        </style>
        <div><label for="entity" id="label"></label><select required id="entity"></select></div>
        <label><input id="show_defrost" type="checkbox"><span></span></label>
        <label><input id="animate" type="checkbox"><span></span></label>
        <label><input id="show_metrics" type="checkbox"><span></span></label>`;
      this.shadowRoot.addEventListener("change", ({target}) => {
        const value = target.type === "checkbox" ? target.checked : target.value;
        if (value === "") return;
        this._config = {...this._config, [target.id]:value};
        this._render();
        this.dispatchEvent(new CustomEvent("config-changed", {
          detail:{config:{...this._config}}, bubbles:true, composed:true
        }));
      });
    }

    setConfig(config) { this._config = {...config}; this._render(); }
    set hass(value) { this._hass = value; this._render(); }

    _render() {
      if (!this._config || !this._hass) return;
      const {states} = this._hass;
      const selected = this._config.entity;
      const flow = this.localName === "climatiq-flow-card-editor";
      const system = flow || this.localName === "climatiq-system-card-editor";
      const de = languageOf(this._hass).startsWith("de");
      const element = id => this.shadowRoot.getElementById(id);
      element("label").textContent = system ? (de ? "Anlage" : "System") : (de ? "Raum" : "Room");
      const select = element("entity");
      const choices = new Map();
      for (const rooms of systemsOf(states).values()) {
        const title = rooms[0].attributes.system_name || "ClimatIQ";
        if (system) {
          const room = rooms.find(item => item.entity_id === selected) || rooms[0];
          choices.set(room.entity_id, title);
        } else {
          for (const room of rooms) {
            const climate = room.attributes.climate_entity;
            const name = states[climate]?.attributes.friendly_name || room.attributes.friendly_name || climate;
            choices.set(room.entity_id, `${title} · ${name}`);
          }
        }
      }
      if (selected && !choices.has(selected)) {
        choices.set(selected, selected + (de ? " (nicht verfügbar)" : " (unavailable)"));
      }
      const items = [...choices];
      if (!selected) items.unshift(["", de ? "Bitte auswählen" : "Select an option"]);
      const key = JSON.stringify(items);
      if (key !== this._options) {
        this._options = key;
        select.replaceChildren(...items.map(([id, name]) => new Option(name, id)));
      }
      select.value = selected || "";
      const defrost = element("show_defrost");
      const animate = element("animate");
      animate.parentElement.hidden = !flow;
      animate.checked = this._config.animate !== false;
      animate.nextElementSibling.textContent = de ? "Wärmefluss animieren" : "Animate heat flow";
      defrost.parentElement.hidden = !system && isMulti(this._hass, selected);
      defrost.checked = this._config.show_defrost !== false;
      defrost.nextElementSibling.textContent = de ? "Abtauschätzung anzeigen" : "Show defrost estimate";
      const metrics = element("show_metrics");
      metrics.parentElement.hidden = !system;
      metrics.checked = this._config.show_metrics !== false;
      metrics.nextElementSibling.textContent = de ? "Strom und Heizgradtage anzeigen" : "Show electricity and heating degree days";
    }
  }

  class ClimatIQDashboard extends HTMLElement {
    static async generate(config, hass) {
      const systems = new Map();
      for (const sensor of Object.values(hass.states)) {
        const { climatiq_system, system_name, climate_entity } = sensor.attributes;
        if (!climatiq_system || !entityId(sensor.entity_id, "sensor") ||
            !entityId(climate_entity, "climate")) continue;
        if (!systems.has(climatiq_system)) {
          systems.set(climatiq_system, { title: system_name, cards: [
            {type: "custom:climatiq-system-card", entity: sensor.entity_id}
          ] });
        }
        systems.get(climatiq_system).cards.push({
          type: "custom:climatiq-card", entity: sensor.entity_id, show_defrost: false
        });
      }
      const views = [...systems.values()];
      if (!views.length) {
        const de = languageOf(hass).startsWith("de");
        views.push({title:"ClimatIQ", cards:[{type:"markdown", content:de
          ? "Keine Anlage gefunden. Prüfe die ClimatIQ-Integration unter **Einstellungen → Geräte & Dienste**."
          : "No system found. Check the ClimatIQ integration in **Settings → Devices & services**."}]});
      }
      return { title:"ClimatIQ", views };
    }
  }

  if (!customElements.get("climatiq-flow-card-editor")) customElements.define("climatiq-flow-card-editor", class extends ClimatIQEditor {});
  if (!customElements.get("climatiq-card-editor")) customElements.define("climatiq-card-editor", ClimatIQEditor);
  if (!customElements.get("climatiq-system-card-editor")) customElements.define("climatiq-system-card-editor", class extends ClimatIQEditor {});
  if (!customElements.get("ll-strategy-dashboard-climatiq")) {
    customElements.define("ll-strategy-dashboard-climatiq", ClimatIQDashboard);
  }
  if (!customElements.get("climatiq-card")) customElements.define("climatiq-card", ClimatIQCard);
  if (!customElements.get("climatiq-system-card")) customElements.define("climatiq-system-card", ClimatIQSystemCard);
  if (!customElements.get("climatiq-flow-card")) customElements.define("climatiq-flow-card", ClimatIQFlowCard);
  window.customCards = window.customCards || [];
  if (!window.customCards.some(card => card.type === "climatiq-flow-card")) {
    window.customCards.push({type:"climatiq-flow-card",name:"ClimatIQ · Flow",description:"Heat flow and equipment / Wärmefluss und Geräte",preview:true});
  }
  if (!window.customCards.some(card => card.type === "climatiq-system-card")) {
    window.customCards.push({ type:"climatiq-system-card", name:"ClimatIQ · Anlage", description:"Outdoor conditions and comfort / Außenwerte und Komfort", preview:true });
  }
  if (!window.customCards.some(card => card.type === "climatiq-card")) {
    window.customCards.push({ type:"climatiq-card", name:"ClimatIQ", description:"Room comfort and manual device setpoint / Raumkomfort und manueller Gerätesollwert", preview:true });
  }
})();
