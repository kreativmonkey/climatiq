// Read-only Lovelace view. The recorder owns observations, only the MPC owns plans.
(() => {
  const minute = 60000, hour = 60 * minute;
  const number = value => value == null || value === "" || !Number.isFinite(+value) ? null : +value;
  const languageOf = hass => hass?.locale?.language || hass?.language || "en";
  function presentation(hass) {
    const language = languageOf(hass), locale = hass.locale || {};
    const tr = (en, de) => language.toLowerCase().startsWith("de") ? de : en;
    const nf = locale.number_format;
    const numberLocale = nf === "system" ? undefined : ({
      comma_decimal:"en-US", decimal_comma:"de", space_comma:"fr", quote_decimal:"de-CH", none:"en-US"
    })[nf] || language;
    const numbers = [0,1,2,3].map(digits => new Intl.NumberFormat(numberLocale, {
      minimumFractionDigits:digits, maximumFractionDigits:digits, useGrouping:nf !== "none"
    }));
    const format = (v, digits = 1) => number(v) == null ? "–" : numbers[digits].format(+v);
    const tf = locale.time_format;
    const ampm = tf === "12" || (tf !== "24" && new Intl.DateTimeFormat(
      tf === "system" ? undefined : language, {hour:"numeric"}).resolvedOptions().hour12);
    const options = {hour:"numeric", minute:"2-digit", hourCycle:ampm ? "h12" : "h23",
      timeZone:locale.time_zone === "local" ? undefined : hass.config?.time_zone};
    const time = new Intl.DateTimeFormat(language,options).format;
    const dateTime = new Intl.DateTimeFormat(language,{...options,day:"2-digit",month:"2-digit"}).format;
    return {tr,format,time,dateTime};
  }
  const temperatureUnit = (hass,id) => {
    const a = hass.states[id]?.attributes;
    return a?.temperature_unit || a?.unit_of_measurement || hass.config?.unit_system?.temperature || "°C";
  };
  // Comfort limits and MPC temperatures are always in Celsius.
  const fromC = (v,unit) => number(v) == null ? null : unit === "°F" ? 32 + v * 1.8 : +v;
  function reading(a,state) {
    if (!state || ["unavailable","unknown"].includes(state.state)) return null;
    return number(a.temperature_entity ? state.state : state.attributes?.current_temperature);
  }
  const deviceLabel = tr => tr("Device reading","Gerätefühler");
  function roomScale(hass,a) {
    const targetUnit = temperatureUnit(hass,a.climate_entity);
    const roomUnit = a.temperature_entity ? temperatureUnit(hass,a.temperature_entity) : targetUnit;
    return {targetUnit, roomUnit, band:[fromC(a.min_c,roomUnit),fromC(a.max_c,roomUnit)]};
  }
  const escape = value => String(value).replace(/[&<>"']/g, c => ({
    "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
  })[c]);
  const timestamp = s => Date.parse(s?.last_updated || s?.last_changed);
  const modes = {
    heat:["Heating","Heizen"], cool:["Cooling","Kühlen"], dry:["Drying","Trocknen"],
    fan_only:["Fan only","Lüften"], heat_cool:["Auto","Automatik"], auto:["Auto","Automatik"], off:["Off","Aus"]
  };
  function device(s) {
    const mode = s?.state;
    if (!Object.hasOwn(modes,mode) || mode === "off") return {mode, target:null, fan:null};
    const a = s.attributes || {};
    const fan = String(a.fan_mode ?? "").trim();
    return {mode, target:number(a.temperature), fan:number(fan.replace(/%$/, "")),
            auto:/^auto(matik)?$/i.test(fan)};
  }
  function getPlan(a, now, roomUnit, targetUnit, hours) {
    const p = a.mpc_plan, at = Date.parse(p?.generated_at);
    const durations = p?.durations_minutes ?? Array(8).fill(15);
    if (!Array.isArray(durations) || ![8,30].includes(durations.length)
      || durations.some((d,i) => d !== (i < 8 ? 15 : 60))) return null;
    if (a.mpc_decision?.status !== "active" || !(now - at < 3 * minute && now - at >= -minute)
      || p.interval_minutes !== 15 || !["room_c","setpoint_c","fan_percent","mode"].every(
        k => Array.isArray(p[k]) && p[k].length === durations.length)) return null;
    const offset = i => (Math.min(i,8)*15 + Math.max(0,i-8)*60)*minute;
    return {at, rows:p.mode.slice(0,8+hours-2).map((mode, i) => ({
      start:at + offset(i), end:at + offset(i+1),
      mode, temp:fromC(p.room_c[i],roomUnit), target:mode === "heat" ? fromC(p.setpoint_c[i],targetUnit) : null,
      fan:mode === "heat" ? number(p.fan_percent[i]) : null,
      auto:mode === "heat" && p.fan_percent[i] === null
    }))};
  }
  function reason(tr,d = {}) {
    const issue = {power:tr("Power reading missing or stale","Leistungsmessung fehlt oder ist zu alt"), room:tr("Room reading missing or stale","Raumwert fehlt oder ist zu alt"),
      climate:tr("Incomplete device data","Gerätedaten unvollständig"), outdoor:tr("Outdoor reading missing or stale","Außenwert fehlt oder ist zu alt"), defrost:tr("Defrosting","Abtauung läuft")};
    return issue[d.input_issue] || ({native_priority:tr("Device protection takes priority","Geräteschutz hat Vorrang"),
      comfort_correction:tr("Comfort correction takes priority","Komfortkorrektur hat Vorrang"), planner_error:tr("Planning error","Fehler in der Planung"),
      storage:tr("Learning data not yet available","Lerndaten noch nicht verfügbar"), inputs:tr("Incomplete inputs","Eingangsdaten unvollständig")})[d.reason]
      || (d.status === "active" ? tr("Plan missing or stale","Plan fehlt oder ist zu alt") : tr("Planning inactive","Planung inaktiv"));
  }
  const styles = `
    :host {display:block;--ink:var(--primary-text-color,#202933);--muted:var(--secondary-text-color,#536471);
      --line:var(--divider-color,#d6dde1);--paper:var(--ha-card-background,var(--card-background-color,#fff));
      --accent:var(--primary-color,#007fa1);--wash:color-mix(in srgb,var(--accent) 9%,transparent);
      --teal:light-dark(#08776d,#58cbbb);--blue:light-dark(#2261ad,#74b7ff);--gold:light-dark(#a05814,#efb366);
      color:var(--ink);font:inherit;font-variant-numeric:tabular-nums; container-type:inline-size}
    * {box-sizing:border-box} main {max-width:1250px;margin:auto;padding:20px;line-height:1.45}
    ha-card {display:block;background:var(--paper);border:1px solid var(--line);border-radius:16px;box-shadow:none}
    header, .between {display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
    header {margin:0 2px 16px} h1,h2,p {margin:0} h1 {font-size:26px;font-weight:600;letter-spacing:-.6px}
    h2 {font-size:19px;font-weight:600} small,footer,.legend,#readout {font-size:13px;color:var(--muted)}
    .metrics {display:grid;grid-template-columns:repeat(4,1fr);padding:16px 0;margin-bottom:16px}
    .metrics div {padding:0 22px;border-left:1px solid var(--line)} .metrics div:first-child {border:0}
    .metrics strong {display:block;font-size:23px;font-weight:550;white-space:nowrap} .metrics span {font-size:15px}
    article {display:grid;grid-template-columns: minmax(255px,27%) minmax(0,1fr);gap:16px;align-items:start}
    nav {padding:8px} nav h2 {margin:8px 10px 12px}
    button {border:none;font:inherit;line-height:1.45;background:transparent;color:inherit;cursor:pointer}
    button:focus-visible,svg:focus-visible {outline:2px solid var(--accent);outline-offset:-2px}
    button:hover {background:var(--wash)} button[aria-pressed=true] {background:var(--wash);color:var(--ink)}
    nav button {display:block;width:100%;padding:14px 12px;text-align:left;border-radius:10px;border-left:3px solid transparent}
    nav button[aria-pressed=true] {border-left-color:var(--accent)}
    nav b,nav strong {font-weight:550} nav strong {font-size:17px}
    nav small {display:block;margin-top:3px} .alert {color:var(--gold)}
    section {padding:19px 22px 16px} section small {display:block;margin-top:2px}
    .ranges {display:flex;gap:2px} .ranges button {font-size:14px;border-radius:8px;min-height:40px;padding:0 12px}
    .ranges [aria-pressed=true] {font-weight:600}
    .legend {display:flex;flex-wrap:wrap;gap:6px 16px;margin:17px 0 6px}
    .legend span:before {display:inline-block;content:"";width:20px;border-top:2px solid currentColor;vertical-align:middle;margin-right:6px}
    .legend .plan:before {border-top-style:dashed}
    .legend .band:before {border:0;height:10px;background:var(--teal);opacity:.25}
    svg {display:block;touch-action:pan-y;width:100%;color:var(--muted);font-size:12px;cursor:crosshair}
    svg text {fill:currentColor;font-family:inherit;font-size:12px}
    svg .title {fill:var(--ink);font-size:14px;font-weight:550}
    #readout {min-height:24px;padding-top:5px;color:var(--ink)}
    footer {margin-top:8px;padding-top:10px;border-top:1px solid var(--line);overflow-wrap:anywhere}
    @container (max-width:800px) {
      main {padding:10px} article {grid-template-columns:minmax(0,1fr);gap:10px}
      nav {display:flex;gap:3px;overflow-x:auto;scrollbar-width:thin} nav h2 {display:none}
      nav button {width:auto;min-width:145px;padding:8px 10px;white-space:nowrap}
      nav .between {display:block} nav strong {display:block}
      .metrics {margin-bottom:10px} .metrics div {padding:0 12px} section {padding:14px}
    }
    @container (max-width:560px) {
      main {padding:8px} h1 {font-size:22px} header {margin:4px 2px 10px;gap:2px 12px}
      .metrics {grid-template-columns:1fr 1fr;row-gap:12px;padding:11px 0} .metrics div:nth-child(3){border:0}
      .metrics strong {font-size:19px} section {padding:12px 10px} .ranges button {padding:0 8px}
      section .between {gap:4px 6px} .legend {gap:5px 10px;margin-top:8px} .legend span:before {width:13px}
      nav {padding:5px} #readout {min-height:42px}
    }`;


  class HistoryCard extends HTMLElement {
    constructor() {
      super();
      this.root = this.attachShadow({mode:"open"});
      this.cache = new Map();
      this.resize = new ResizeObserver(() => this.draw());
    }
    getCardSize() { return 12; }
    setConfig(config) {
      if (!config.rooms?.length || !config.rooms.every(r => r.entity && r.name))
        throw Error(languageOf(this._hass).startsWith("de") ? "ClimatIQ benötigt Räume mit entity und name"
          : "ClimatIQ requires rooms with entity and name");
      this.config = config;
      this.index = 0;
      this.hours = 6;
      this.cache.clear();
      this.cursor = null;
      this.view = null;
      this.root.innerHTML = `<style>${styles}</style><main>
        <header><h1>ClimatIQ</h1><small id="status"></small></header>
        <ha-card class="metrics"></ha-card><article>
        <ha-card><nav><h2></h2>
          ${config.rooms.map((r,i) => `<button type="button" data-room="${i}"></button>`).join("")}
        </nav></ha-card>
        <ha-card><section><div class="between"><div><h2 id="room"></h2><small id="range"></small></div>
        <div class="ranges" role="group">
          ${[6,12,24].map(h => `<button type="button" data-hours="${h}">${h} h</button>`).join("")}
        </div></div>
        <div class="legend"><span></span><span class="plan"></span><span class="band"></span></div>
        <svg tabindex="0" role="img"></svg>
        <div aria-live="polite" id="readout"></div><footer></footer></section></ha-card>
        </article></main>`;
      for (const b of this.root.querySelectorAll("button")) b.onclick = () => {
        if (b.dataset.room) {
          this.index = +b.dataset.room;
          b.scrollIntoView({block:"nearest",inline:"nearest"});
        } else this.hours = +b.dataset.hours;
        this.cursor = null;
        this.update();
      };
      this.svg = this.root.querySelector("svg");
      this.svg.onpointermove = this.svg.onpointerdown = e => {
        const {left,width} = this.svg.getBoundingClientRect();
        if (width) this.inspect?.((e.clientX-left)/width);
      };
      this.svg.onpointerleave = e => { if (e.pointerType === "mouse") this.inspect?.(null); };
      this.svg.onkeydown = e => {
        if (!["ArrowLeft","ArrowRight","Escape"].includes(e.key)) return;
        e.preventDefault();
        this.inspect?.(e.key === "Escape" ? null : this.cursorPosition(e.key === "ArrowRight" ? 1 : -1));
      };
      this.update();
    }
    connectedCallback() {
      this.resize.observe(this);
      this.timer = setInterval(() => this.update(), 30000);
      this.update();
    }
    disconnectedCallback() { this.resize.disconnect(); clearInterval(this.timer); }
    set hass(hass) {
      const old = this._hass;
      const unchanged = old && old.themes?.darkMode === hass.themes?.darkMode &&
        old.config === hass.config && old.locale === hass.locale && old.language === hass.language;
      this._hass = hass;
      if (unchanged && this.watch?.every(([id, s]) => hass.states[id] === s)) return;
      this.update();
    }
    update() {
      if (!this.config || !this._hass || !this.isConnected) return;
      const {states, themes} = this._hass;
      this.style.colorScheme = themes?.darkMode ? "dark" : "light";
      const {rooms,power,today,outdoor,price} = this.config;
      const now = Date.now(), $ = selector => this.root.querySelector(selector);
      const display = presentation(this._hass);
      const {format,tr} = display;
      $("nav").setAttribute("aria-label",tr("Room","Raum"));
      $("nav h2").textContent = tr("Rooms","Räume");
      $(".ranges").setAttribute("aria-label",tr("History range","Rückblick"));
      $(".legend span").textContent = tr("History","Verlauf");
      $(".plan").textContent = tr("MPC plan","MPC-Plan");
      $(".band").textContent = tr("Comfort range","Komfortbereich");
      const ids = new Set([power,today,outdoor,price].filter(Boolean));
      let active = 0, within = 0;
      for (const [i,r] of rooms.entries()) {
        const s = states[r.entity], a = s?.attributes || {};
        for (const id of [r.entity, a.climate_entity, a.temperature_entity]) if (id) ids.add(id);
        const unit = device(states[a.climate_entity]);
        const mode = Object.hasOwn(modes,unit.mode) ? tr(...modes[unit.mode]) : tr("Unknown","Unbekannt");
        const value = reading(a,states[a.temperature_entity || a.climate_entity]);
        const {targetUnit,roomUnit,band:[low,high]} = roomScale(this._hass,a);
        const inside = value != null && low != null && high != null && value >= low && value <= high;
        if (inside) within++;
        if (a.automation_state === "active" && a.native_control) active++;
        const b = $(`[data-room="${i}"]`);
        b.setAttribute("aria-pressed", i === this.index);
        b.innerHTML = `<div class="between"><b>${escape(r.name)}</b><strong class="${inside?"":"alert"}">${format(value)} ${escape(roomUnit)}</strong></div>
          <small>${a.temperature_entity ? "" : deviceLabel(tr) + " · "}${escape(mode)}${unit.target != null ? ` · ${format(unit.target)} ${escape(targetUnit)}` : ""}
          ${unit.fan != null ? ` · ${format(unit.fan,0)} %` : unit.auto ? " · Auto" : ""}
          ${a.automation_state === "paused" ? tr(" · Paused"," · Pause") : ""}</small>`;
      }
      this.watch = [...ids].map(id => [id, states[id]]);
      $("#status").textContent = `${active}/${rooms.length} ${tr("automatic","automatisch")} · ${within}/${rooms.length} ${tr("in range","im Komfortbereich")}`;
      const metric = (label,id,digits,unit) => `<div><small>${label}</small>
        <strong>${format(states[id]?.state,digits)} <span>${escape(states[id]?.attributes?.unit_of_measurement || unit)}</span></strong></div>`;
      const powerDigits = states[power]?.attributes?.unit_of_measurement === "kW" ? 2 : 0;
      $(".metrics").innerHTML = metric(tr("Power","Leistung"),power,powerDigits,"W") + metric(tr("Today","Heute"),today,2,"kWh")
        + metric(tr("Outdoors","Außen"),outdoor,1,temperatureUnit(this._hass,outdoor)) + metric(tr("Electricity price","Strompreis"),price,3,"€/kWh");
      const r = rooms[this.index], a = states[r.entity]?.attributes || {};
      const tempLabel = a.temperature_entity ? tr("Room temperature","Raumtemperatur") : deviceLabel(tr);
      this.svg.setAttribute("aria-label",tempLabel + tr(", device setpoint and fan. Use arrow keys to inspect values.",
        ", Gerätesollwert und Lüfter. Mit Pfeiltasten Werte ablesen."));
      $("#room").textContent = r.name;
      const trip = a.occupancy_plan;
      const away = trip && ["away", "vacation"].includes(trip.mode);
      if (away) $("#status").textContent = (trip.mode === "vacation" ? tr("Vacation","Urlaub") : tr("Away","Abwesend")) + " · " + $("#status").textContent;
      const {targetUnit,roomUnit,band} = roomScale(this._hass,a);
      $("#range").textContent = `${away ? tr("Active range","Aktiver Bereich") : tr("Comfort","Komfort")} ${format(band[0])}–${format(band[1])} ${roomUnit}`;
      for (const b of this.root.querySelectorAll("[data-hours]")) b.setAttribute("aria-pressed", +b.dataset.hours === this.hours);
      const plan = getPlan(a, now, roomUnit, targetUnit, this.hours);
      $(".plan").hidden = !plan;
      const idsToLoad = [a.temperature_entity, a.climate_entity].filter(Boolean);
      const key = idsToLoad.join(",") + ":" + this.hours;
      let entry = this.cache.get(key);
      if (idsToLoad.length && (!entry || now - entry.at > 60000) && !entry?.pending) {
        entry = {at:now, pending:true, data:entry?.data};
        this.cache.set(key,entry);
        const start = new Date(now - this.hours * hour).toISOString();
        const params = new URLSearchParams({filter_entity_id:idsToLoad.join(","), significant_changes_only:"0"});
        this._hass.callApi("GET", `history/period/${start}?${params}`).then(rows => {
          entry.data = Object.fromEntries(idsToLoad.map(id =>
            [id, rows.find(group => group[0]?.entity_id === id) || []]));
        }).catch(() => {entry.error = true; entry.data = null;}).finally(() => {
          entry.pending = false;
          if (this.view?.entry === entry && this.isConnected) this.draw();
        });
      }
      this.view = {a, plan, entry, now, states, display, roomUnit, targetUnit, band, tempLabel};
      this.draw();
    }


    draw() {
      const w = Math.round(this.svg?.getBoundingClientRect().width);
      if (!w || !this.view) return;
      const {a, plan, entry, now, states, display, roomUnit, targetUnit, band, tempLabel} = this.view;
      const {format,tr,time,dateTime} = display;
      const left = 49, right = w - 9, start = now - this.hours * hour;
      const end = plan ? plan.rows.at(-1).end : now;
      const x = t => left + (t - start) / (end - start) * (right-left);
      const h = 426, top = 48, bottom = h - 28;
      this.svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
      const text = (px,py,str,anchor="start",cls="") =>
        `<text x="${px}" y="${py}" text-anchor="${anchor}" class="${cls}">${escape(str)}</text>`;
      const line = (x1,y1,x2,y2,stroke="var(--line)",extra="") =>
        `<line x1="${x1}" x2="${x2}" y1="${y1}" y2="${y2}" stroke="${stroke}" ${extra}/>`;
      const rect = (x,y,width,height,fill,opacity) =>
        `<rect x="${x}" y="${y}" width="${width}" height="${height}" fill="${fill}" opacity="${opacity}"/>`;
      // Preserve recorder gaps. Changed attributes (fan and target) use last_updated.
      function series(records, live, parse) {
        const points = (records || []).map(s => ({t:timestamp(s),...parse(s)})).filter(p => p.t <= now);
        if (live && (!points.length || timestamp(live) >= points.at(-1).t))
          points.push({t:points.length ? Math.min(now, timestamp(live) || now) : now,...parse(live)});
        if (points.length) points.push({...points.at(-1),t:now});
        return points;
      }
      const source = a.temperature_entity || a.climate_entity;
      const temps = series(entry?.data?.[source],states[source],s => ({temp:reading(a,s)}));
      const units = series(entry?.data?.[a.climate_entity],states[a.climate_entity],device);
      const rows = plan?.rows || [];
      const plannedTemps = plan ? [{t:now,temp:temps.at(-1)?.temp},...rows.map(r => ({t:r.end,temp:r.temp}))] : [];
      const moves = rows.map(r => ({...r,t:Math.max(now,r.start)}));
      if (plan) moves.push({...moves.at(-1),t:end});
      let svg = `<defs><clipPath id="window"><rect x="${left}" y="0" width="${right-left}" height="${h}"/></clipPath></defs>`;
      const current = units.at(-1);
      const renderValue = (p,k) => {
        if (k !== "temp" && p?.mode === "off") return tr("Off","Aus");
        if (k === "fan" && p?.auto) return "Auto";
        return p?.[k] == null ? "–" : k === "fan" ? `${format(p[k],0)} %` : `${format(p[k])} ${k === "temp" ? roomUnit : targetUnit}`;
      };
      function plot(k,label,color,y0,height,past,future) {
        const temp = k === "temp", fan = k === "fan";
        const values = [...past,...future].map(p => p[k]).concat(temp ? band : []).filter(Number.isFinite);
        const low = fan ? 0 : values.length ? Math.floor(Math.min(...values)*2 - .3)/2 : 16;
        const high = fan ? 100 : values.length ? Math.ceil(Math.max(...values)*2 + .3)/2 : 30;
        const y = v => y0 + height * (high - v)/(high - low);
        const ticks = fan ? [0,50,100] : [low,(low+high)/2,high];
        svg += text(0,y0-16,label,"start","title") + text(right,y0-16,renderValue(past.at(-1),k),"end","title");
        if (temp && band.every(Number.isFinite) && band[1] > band[0])
          svg += rect(left,y(band[1]),right-left,y(band[0])-y(band[1]),color,.13);
        for (const tick of new Set(ticks))
          svg += line(left,y(tick),right,y(tick)) + text(left-7,y(tick)+4,format(tick,tick%0.5 ? 2 : tick%1 ? 1 : 0),"end");
        if (plan) svg += rect(x(now),y0,right-x(now),height,"var(--accent)",.065)
          + line(x(now),y0,x(now),y0+height,"currentColor",'stroke-dasharray="2 3"');
        function path(points,dash) {
          let d = "", previous;
          for (const p of points) {
            const px = x(p.t).toFixed(2);
            if (previous != null && !temp) d += `H${px}`;
            if (p[k] != null) d += `${previous == null ? "M" : temp ? "L" : "V"}${previous == null || temp ? px+" " : ""}${y(p[k]).toFixed(2)}`;
            previous = p[k];
          }
          if (!d) return "";
          return `<path data-series="${k}" d="${d}" fill="none" stroke="${color}" stroke-width="2.2" stroke-linejoin="round" ${dash ? 'stroke-dasharray="5 3"':""}/>`;
        }
        svg += '<g clip-path="url(#window)">' + path(past,false) + path(future,true) + '</g>';
        if (!temp && !values.length && current?.mode === "off") svg += text((left+right)/2,y0+height*.35,tr("Device off","Gerät aus"),"middle");
      }
      plot("temp",tempLabel,"var(--teal)",top,100,temps,plannedTemps);
      plot("target",tr("Device setpoint","Gerätesollwert"),"var(--blue)",201,69,units,moves);
      plot("fan",tr("Fan speed","Lüfterstufe"),"var(--gold)",322,65,units,moves);
      const ticks = Math.max(2,Math.min(6,Math.floor((right-left)/75)));
      for (let i=0;i<ticks;i++) {
        const t = start + (now-start)*i/ticks;
        if (x(now)-x(t) > 46) svg += text(x(t),h-6,time(t), i===0 ? "start":"middle");
      }
      svg += text(x(now),h-6,tr("Now","Jetzt"),plan && right-x(now)>50 ? "middle":"end");
      if (plan) svg += text(right, right-x(now)>50 ? h-6:17,time(end),"end");
      const modeTrack = points => points.slice(0,-1).map((p,i) => {
        const l = Math.max(left,x(p.t)), width = x(points[i+1].t)-l;
        return width > 0 && p.mode === "off" ? rect(l,394,width,5,"currentColor",.5) : "";
      }).join("");
      svg += modeTrack(units) + modeTrack(moves);
      this.svg.innerHTML = svg + line(0,top,0,bottom,"currentColor",'id="cursor" visibility="hidden"');
      const readout = this.root.querySelector("#readout");
      this.cursorPosition = delta => x((this.cursor ?? now)+delta*15*minute)/w;
      this.inspect = position => {
        const cursor = this.svg.querySelector("#cursor");
        if (position == null) {
          cursor.setAttribute("visibility","hidden");
          this.cursor = null;
          readout.textContent = plan ? `${tr("Expected at","Erwartet um")} ${time(end)} · ${format(rows.at(-1).temp)} ${roomUnit} ${tr("in the room","im Raum")}`
            : tr("No MPC plan · ","Kein MPC-Plan · ") + reason(tr,a.mpc_decision);
          return;
        }
        const t = Math.max(start,Math.min(end,start+(position*w-left)/(right-left) * (end-start)));
        this.cursor = t;
        cursor.setAttribute("visibility","visible");
        cursor.setAttribute("transform",`translate(${x(t)} 0)`);
        const future = t > now;
        const unit = future ? moves.findLast(p=>p.t<=t) : units.findLast(p=>p.t<=t);
        const points = future ? plannedTemps : temps;
        const prev = points.findLast(p=>p.t<=t), next = points.find(p=>p.t>t);
        let temp = prev?.temp;
        if (future && next && temp != null && next.temp != null)
          temp += (next.temp-temp)*(t-prev.t)/(next.t-prev.t);
        readout.textContent = `${future?"Plan · ":""}${time(t)} · ${a.temperature_entity ? tr("Room","Raum") : tempLabel} ${renderValue({temp},"temp")} · `
          + (unit?.mode === "off" ? tr("Device off","Gerät aus") : `${tr("Target","Soll")} ${renderValue(unit,"target")} · ${tr("Fan","Lüfter")} ${renderValue(unit,"fan")}`);
      };
      this.inspect(this.cursor == null ? null : x(this.cursor)/w);
      const notes = [];
      const trip = a.occupancy_plan;
      if (trip && ["away", "vacation"].includes(trip.mode)) {
        const when = ts => dateTime(ts * 1000);
        const status = {recover_now:tr("Comfort range restored","Komfortbereich wieder aktiv"),cold_start:tr("Insufficient learning data","Noch zu wenig Lerndaten"),
          forecast_error:tr("Forecast too uncertain","Prognose zu unsicher"),limited_setback:tr("Limited setback","Begrenzte Absenkung"),scheduled_setback:tr("Scheduled setback","Geplante Absenkung"),
          unreliable_sensor:tr("Reading missing or stale","Messwert fehlt oder ist zu alt"),insufficient_heat:tr("Insufficient heating capacity","Aufheizleistung zu gering"),
          recovery_limit:tr("Reheating time limited","Aufheizzeit begrenzt"),floor_or_limits:tr("Temperature limit reached","Temperaturgrenze erreicht")};
        notes.push((status[trip.reason] || tr("Normal comfort range","Normaler Komfortbereich")) + ".");
        if (trip.resume_ts > now/1000) notes.push(tr("Reheating starts at ","Wiederaufheizen ab ") + when(trip.resume_ts) + tr("."," Uhr."));
        if (trip.return_ts) notes.push(tr("Return on ","Rückkehr am ") + when(trip.return_ts) + tr("."," Uhr."));
      }
      if (entry?.error) notes.push(tr("Could not load history.","Verlauf konnte nicht geladen werden."));
      else if (entry?.pending && !entry.data) notes.push(tr("Loading history …","Lade Verlauf …"));
      else if (!entry?.data || !Object.values(entry.data).every(group => group.length)) notes.push(tr("Incomplete history.","Verlauf unvollständig."));
      if (plan) {
        const d = a.mpc_decision;
        notes.push(`${tr("MPC at","MPC von")} ${time(plan.at)} · ${rows.length > 8 ? tr("15-minute then hourly steps","Erst 15-Minuten-, dann Stundenschritte") : tr("15-minute intervals","15-Minuten-Schritte")}.`);
        if (number(d.energy_kwh) != null) notes.push(`${d.horizon_hours === 24 ? tr("Whole system over 24 h","Gesamtanlage in 24 h") : tr("Whole system over 2 h","Gesamtanlage in 2 h")} · ${format(d.energy_kwh,2)} kWh`
          + (number(d.cost_eur) == null ? "." : ` · ${format(d.cost_eur,2)} € (${d.cost_horizon_h ?? d.horizon_hours ?? 2} h).`));
      }
      else if (a.mpc_decision?.input_entity) {
        const id = a.mpc_decision.input_entity;
        notes.push(`${tr("Source","Quelle")}: ${states[id]?.attributes?.friendly_name || id}.`);
      }
      if ([...units,...moves].some(p=>p.mode === "off")) notes.push(tr("Gray bars below the fan chart show when the device was off.","Graue Abschnitte unter dem Lüfter markieren ausgeschaltete Zeiten."));
      if (a.temperature_entity && this.config.rooms.filter(r=>states[r.entity]?.attributes.temperature_entity === a.temperature_entity).length>1)
        notes.push(tr("Shared room sensor.","Gemeinsamer Raumfühler."));
      this.root.querySelector("footer").textContent = notes.join(" ");
      this.root.querySelector("footer").hidden = !notes.length;
    }
  }
  if (!customElements.get("climatiq-history-card")) customElements.define("climatiq-history-card", HistoryCard);
})();
