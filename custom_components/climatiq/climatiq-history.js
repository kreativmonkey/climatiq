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

  // "Why?" card: one room's comfort sensor in plain language. Every code maps to
  // [English, German]. Unknown codes use a neutral sentence, never the raw code.
  const pick = (table,code,fallback) => typeof code === "string" && Object.hasOwn(table,code) ? table[code] : fallback;
  // Title in the list, sentence below the headline.
  const planningInputs = {
    power:[["Power meter without a current reading","Stromzähler ohne aktuellen Wert"],
      ["The heat pump's power meter has no current reading.","Der Stromzähler der Klimaanlage liefert keinen aktuellen Wert."]],
    room:[["Room sensor without a current reading","Raumfühler ohne aktuellen Wert"],
      ["A room sensor has no current reading.","Ein Raumfühler liefert keinen aktuellen Wert."]],
    outdoor:[["Outdoor temperature without a current reading","Außentemperatur ohne aktuellen Wert"],
      ["The outdoor temperature has no current reading.","Die Außentemperatur hat keinen aktuellen Wert."]],
    climate:[["Indoor unit data incomplete","Gerätedaten unvollständig"],
      ["An indoor unit does not report everything the planner needs.","Ein Innengerät meldet nicht alles, was die Planung braucht."]],
    defrost:[["Outdoor unit may be defrosting","Außengerät taut vermutlich ab"],
      ["The outdoor unit is defrosting, or probably is.","Das Außengerät taut ab oder tut es vermutlich."]]
  };
  const planningReasons = {
    storage:["The learned data is not loaded yet.","Die Lerndaten sind noch nicht geladen."],
    inputs:["The planner does not have everything it needs yet.","Der Planung fehlen noch Angaben."],
    model_reset_invalid_state:["The learned data was unusable. ClimatIQ is starting over.","Die Lerndaten waren unbrauchbar. ClimatIQ lernt neu."],
    planner_error:["Planning failed. The Home Assistant log has details.","Bei der Planung ist ein Fehler aufgetreten. Details stehen im Home-Assistant-Protokoll."],
    native_priority:["Another step has priority and is finished first.","Ein anderer Schritt hat Vorrang und wird zuerst abgeschlossen."],
    comfort_correction:["A direct correction of the room temperature has priority.","Eine direkte Korrektur der Raumtemperatur hat Vorrang."],
    emergency_correction:["The plan would not bring a room back into its comfort range soon enough.","Der Plan würde einen Raum nicht schnell genug in den Komfortbereich zurückbringen."],
    prediction_missed:["A room did not return to its comfort range as predicted.","Ein Raum kam nicht wie vorhergesagt in den Komfortbereich zurück."],
    prolonged_cold:["A room has been too cool for more than 30 minutes.","Ein Raum war länger als 30 Minuten zu kühl."]
  };
  const planningStates = {
    starting:["ClimatIQ is still starting.","ClimatIQ startet noch."],
    inactive:["Planning is not running at the moment.","Die Planung läuft gerade nicht."],
    stale:["Something changed while planning. ClimatIQ will plan again shortly.","Während der Planung hat sich etwas geändert. ClimatIQ plant gleich neu."],
    active:["There is no current plan for this room.","Für diesen Raum liegt kein aktueller Plan vor."]
  };
  const fanReasons = {
    mpc:["Part of the plan","Teil der Planung"],
    mpc_trial:["Trying a higher level","Probiert eine höhere Stufe aus"],
    explore:["Trying a higher level","Probiert eine höhere Stufe aus"],
    assist:["Supports heating for a while","Unterstützt vorübergehend das Heizen"],
    return_blocked:["Cannot return to the previous level yet","Kann noch nicht auf die vorige Stufe zurück"],
    requested_mpc:["Higher level requested","Höhere Stufe angefordert"],
    requested_assist:["Higher level requested","Höhere Stufe angefordert"],
    requested_explore:["Higher level requested as a trial","Höhere Stufe zur Probe angefordert"],
    requested_mpc_trial:["Higher level requested as a trial","Höhere Stufe zur Probe angefordert"],
    requested_quieter:["Quieter level requested","Leisere Stufe angefordert"],
    requested_return:["Previous level requested","Vorige Stufe angefordert"],
    requested_quiet_on:["Quiet mode requested","Leisebetrieb angefordert"],
    requested_quiet_off:["End of quiet mode requested","Ende des Leisebetriebs angefordert"],
    not_heating:["The unit is not heating","Das Gerät heizt nicht"],
    waiting_for_report:["Waiting for a new room reading","Wartet auf einen neuen Raumwert"],
    holding:["Unchanged until the room sensor reports again","Unverändert, bis der Raumfühler wieder meldet"],
    blocked:["Cannot be adjusted right now","Kann gerade nicht verstellt werden"],
    plant_inhibited:["Unchanged while the outdoor unit pauses or defrosts","Unverändert, solange das Außengerät pausiert oder abtaut"],
    quiet_unavailable:["Quiet mode state unknown","Zustand des Leisebetriebs unbekannt"],
    quiet_hours:["Outside the permitted fan hours","Außerhalb der erlaubten Lüfterzeiten"],
    quiet_feedback:["Stays quiet after your feedback","Bleibt nach deiner Rückmeldung leise"],
    no_adjacent_level:["No further level permitted","Keine weitere Stufe erlaubt"],
    stabilizing:["Waiting after the last change","Wartet nach der letzten Änderung ab"],
    observing:["Unchanged, effect is being observed","Unverändert, Wirkung wird beobachtet"],
    cooldown:["Waiting after the last attempt","Wartet nach dem letzten Versuch ab"],
    negative_trial:["More fan did not help here in a trial","Mehr Lüfter hat hier bei einem Versuch nicht geholfen"],
    planner_unavailable:["Fan planning unavailable","Lüfterplanung nicht erreichbar"],
    shadow:["Preview only","Nur Vorschau"]
  };
  const missingPrice = ["Not enough data to compare prices","Für einen Preisvergleich fehlen Angaben"];
  const implausiblePrice = ["Price comparison not plausible","Preisvergleich nicht plausibel"];
  const noPreheat = ["No preheating needed according to the forecast","Vorheizen laut Vorhersage nicht nötig"];
  const roughPrice = ["Rough price comparison only","Nur ein grober Preisvergleich"];
  const forPreheat = ["The estimate favours heating earlier","Die Schätzung spricht für früheres Heizen"];
  const priceReasons = {
    economic_advantage:forPreheat, economic_estimated_loss:forPreheat,
    insufficient_saving:["The estimate does not favour heating earlier","Die Schätzung spricht nicht für früheres Heizen"],
    no_forecast_need:noPreheat, need_beyond_horizon:noPreheat,
    midpoint_guard:["The room is warm enough without preheating","Der Raum ist ohne Vorheizen warm genug"],
    outside_comfort:["No preheating outside the comfort range","Kein Vorheizen außerhalb des Komfortbereichs"],
    normalized_power:roughPrice, diagnostic_need:roughPrice,
    missing_room:missingPrice, missing_need_evidence:missingPrice, missing_slots:missingPrice,
    missing_weather:missingPrice, missing_export_price:missingPrice, comparison_unavailable:missingPrice,
    implausible_comfort:implausiblePrice, implausible_forecast:implausiblePrice,
    implausible_heating_delta:implausiblePrice, implausible_load:implausiblePrice
  };
  const icons = {
    ok:'<path d="M4 9.5l3.5 3.5L14 5.5"/>', warn:'<path d="M9 3v7M9 13v2"/>', info:'<circle cx="9" cy="9" r="2"/>'
  };
  const icon = kind => `<svg class="${kind}" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">${icons[kind]}</svg>`;
  const whyStyles = `
    :host {display:block;--muted:var(--secondary-text-color,#5b6770);--border:var(--divider-color,#d6dde1);
      --paper:var(--ha-card-background,var(--card-background-color,#fff));--curve:var(--primary-color,#007fa1);
      --heat:light-dark(#a8480a,#f0935a);color:var(--primary-text-color,#171717);
      font-variant-numeric:tabular-nums;line-height:1.45;container-type:inline-size}
    * {box-sizing:border-box} [hidden] {display:none!important}
    ha-card {display:block;padding:18px;overflow-wrap:anywhere}
    .top {display:flex;justify-content:space-between;gap:12px;font-size:13px;color:var(--muted)}
    #time {white-space:nowrap}
    h2 {font-size:21px;line-height:1.25;font-weight:600;letter-spacing:-.2px;margin:8px 0 6px;text-wrap:balance}
    h3 {font-size:14px;font-weight:600;margin:18px 0 6px} p {margin:0} #why {font-size:15px}
    .alert {margin-top:10px;display:grid;grid-template-columns:18px 1fr;gap:10px;padding:10px 12px;border-radius:10px;
      background:color-mix(in srgb,var(--heat) 12%,transparent)}
    .alert svg {margin-top:2px}
    small {display:block;font-size:13px;color:var(--muted)}
    .warn {color:var(--heat)} .info {color:var(--muted)}
    #plot svg {display:block;width:100%;height:auto}
    #plot text {font-size:12px;font-family:inherit;fill:var(--muted);stroke:var(--paper);stroke-width:4px;paint-order:stroke;stroke-linejoin:round}
    #plot .v {fill:var(--primary-text-color,#171717);font-weight:600}
    ul {list-style:none;margin:0;padding:0}
    li {display:grid;grid-template-columns:18px minmax(0,1fr) auto;gap:10px;padding:8px 0;border-top:1px solid var(--border);font-size:15px}
    li:first-child {border-top:0} li svg,.alert svg {width:18px;height:18px} li svg {margin-top:2px}
    li b {font-weight:550} li > span:last-child {white-space:nowrap}
    details {margin-top:14px;border-top:1px solid var(--border);padding-top:6px;font-size:14px}
    summary {cursor:pointer;min-height:44px;display:list-item;padding:11px 0;font-weight:600}
    summary:focus-visible {outline:2px solid var(--curve);outline-offset:2px}
    @container (min-width:640px) {
      .columns {display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);gap:0 32px}
    }`;

  function planning(a,plan,heating) {
    const d = a.mpc_decision;
    if (!d || typeof d !== "object" || (d.status === "active" && (plan || !heating || d.reason === "fan_trial"))) return null;
    const input = pick(planningInputs,d.input_issue,null);
    if (input) return {title:input[0], text:input[1], entity:d.input_entity, input:true};
    // The decision covers the whole system, so a correction may concern another room.
    const brief = d.status === "fallback" && ["native_priority","comfort_correction","emergency_correction"].includes(d.reason);
    const text = pick(planningStates,d.status,null) || pick(planningReasons,d.sub_reason,null) || pick(planningReasons,d.reason,null)
      || ["This card does not know the exact reason.","Den genauen Grund kennt diese Karte nicht."];
    return {title:brief ? ["Planning ahead takes a short break","Vorausplanung setzt kurz aus"] : ["Planning ahead is paused","Vorausplanung pausiert"], text, entity:d.input_entity, brief};
  }

  // Everything the card says, derived from attributes. No DOM, no guesses.
  function explain(hass,entity,now) {
    const {tr,format,time,dateTime} = presentation(hass);
    const sensor = hass.states[entity], a = sensor?.attributes || {};
    const unit = hass.config?.unit_system?.temperature === "°F" ? "°F" : "°C";
    const say = pair => tr(...pair);
    const deg = v => `${format(v)}\u00a0${unit}`, celsius = v => deg(fromC(v,unit));
    const clock = at => tr(time(at),`${time(at)}\u00a0Uhr`);
    // Every cycle shifts the plan a little. A quarter-hour is as precise as it gets.
    const about = at => clock(Math.round(at/(15*minute))*15*minute);
    const day = at => dateTime(at).replace(time(at),"");
    const moment = at => day(at) === day(now) ? clock(at) : tr(dateTime(at),`${dateTime(at)}\u00a0Uhr`);
    const nameOf = id => hass.states[id]?.attributes?.friendly_name || id;
    const climate = hass.states[a.climate_entity], device_ = device(climate);
    const view = {name:String(climate?.attributes?.friendly_name || a.system_name || a.friendly_name || "ClimatIQ"),
      time:"", say:"", why:"", alert:false, checks:[], points:[], accuracy:[]};
    const headline = (title,why,alert = false) => Object.assign(view,{say:say(title),why:why ? say(why) : "",alert});
    if (!sensor) return headline(["ClimatIQ sensor not found.","ClimatIQ-Sensor nicht gefunden."],
      ["Choose a room in the card settings.","Wähle in den Karteneinstellungen einen Raum aus."],true);
    if (sensor.state === "unavailable" || !a.climatiq_system) return headline(
      ["No data from ClimatIQ right now.","Gerade keine Daten von ClimatIQ."],
      ["As soon as the integration reports again, the explanation appears here.","Sobald sich die Integration wieder meldet, steht hier die Erklärung."],true);
    const updated = timestamp(sensor);
    if (Number.isFinite(updated)) view.time = tr("As of ","Stand ") + (day(updated) === day(now) ? time(updated) : dateTime(updated));

    const shadow = a.shadow_control === true, native = a.native_control === true && !shadow;
    const automation = native ? a.automation_state : null;
    const target = device_.target;
    const holds = target == null ? ["Keeps the current setting.","Behält die aktuelle Einstellung."] : [`Holds ${deg(target)}.`,`Hält ${deg(target)}.`];
    const plan = native && device_.mode === "heat" ? getPlan(a,now,unit,unit,2) : null;
    const issue = native ? planning(a,plan,device_.mode === "heat") : null;
    const decision = a.mpc_decision || {};
    const change = decision.status === "active" && decision.entity === a.climate_entity && decision.change || {};
    const room = number(a.room_c), low = number(a.min_c), high = number(a.max_c);
    const quality = a.building_model?.quality?.["60"] || {};
    const samples = number(quality.samples) || 0, mae = number(quality.mae_c), base = number(quality.persistence_mae_c);
    const judged = samples >= 12 && mae != null && base != null, better = judged && mae < base;

    // Chart: the reading now, then the plan or the forecast without new steps.
    const forecast = a.building_model?.selected_forecast_c || {};
    let step = null;
    if (plan) for (let i = 1; i < plan.rows.length && !step; i++) {
      const [from,to] = [plan.rows[i-1],plan.rows[i]];
      if (from.target != null && to.target != null && from.target !== to.target)
        step = {at:to.start, up:to.target > from.target, label:`${format(from.target)} → ${deg(to.target)}`};
      else if (from.fan != null && to.fan != null && from.fan !== to.fan)
        step = {at:to.start, up:to.fan > from.fan, fan:true, label:`${tr("Fan","Lüfter")} ${format(to.fan,0)} %`};
    }
    const future = plan ? plan.rows.map(r => [(r.end-now)/minute,r.temp])
      : [15,30,60,120].map(m => [m,fromC(forecast[m],unit)]);
    if (room != null && future.some(p => p[1] != null)) view.points = [[0,fromC(room,unit)],...future.filter(p => p[1] != null)];
    view.step = step && {x:(step.at-now)/minute, label:step.label};
    view.band = low != null && high != null && low < high ? [fromC(low,unit),fromC(high,unit)] : null;
    view.caption = plan ? tr("Dashed: ClimatIQ's plan, not a measurement.","Gestrichelt: Plan von ClimatIQ, keine Messung.")
      : tr("Dashed: forecast if the units carry on as they are, not a measurement.","Gestrichelt: Vorhersage, wenn die Geräte so weiterlaufen, keine Messung.")
        + (better ? "" : judged ? tr(" Currently no better than assuming no change."," Derzeit nicht besser als die Annahme, dass es so bleibt.")
          : tr(" Its accuracy is not known yet."," Wie genau sie ist, steht noch nicht fest."));

    // Headline: control state first, then planning, then what the plan does.
    if (a.control_requires_confirmation === true) headline(["Control is locked.","Die Steuerung ist gesperrt."],
      ["Reconfigure ClimatIQ and confirm that no other controller is active.","Konfiguriere ClimatIQ neu und bestätige, dass keine andere Regelung aktiv ist."],true);
    else if (!climate || ["unavailable","unknown"].includes(climate.state)) headline(
      ["The indoor unit is not reporting.","Das Innengerät meldet sich nicht."],
      ["ClimatIQ cannot see its settings right now.","ClimatIQ sieht seine Einstellungen gerade nicht."],true);
    else if (shadow) {
      const proposal = a.shadow_hvac_mode === "heat" ? ["ClimatIQ would start heating.","ClimatIQ würde das Heizen starten."]
        : number(a.shadow_setpoint_c) == null ? ["ClimatIQ would change the setpoint.","ClimatIQ würde den Sollwert ändern."]
        : [`ClimatIQ would set ${celsius(a.shadow_setpoint_c)}.`,`ClimatIQ würde ${celsius(a.shadow_setpoint_c)} einstellen.`];
      headline(["Shadow mode: nothing is changed.","Schattenmodus: Es wird nichts verstellt."],
        pick({proposed:proposal, hold:["ClimatIQ would keep the current setting.","ClimatIQ würde die aktuelle Einstellung behalten."],
          waiting:["It is still waiting for enough readings.","Es fehlen noch Messwerte."],
          blocked:["ClimatIQ could not control the unit in its current state.","Im jetzigen Zustand könnte ClimatIQ das Gerät nicht regeln."]},
          a.shadow_state,["There is no proposal right now.","Gerade liegt kein Vorschlag vor."]));
    }
    else if (!native) headline(["ClimatIQ is only observing.","ClimatIQ beobachtet nur."],
      ["Automatic control is off. You decide what the unit does.","Die automatische Regelung ist aus. Was das Gerät tut, bestimmst du."]);
    else if (automation === "paused") {
      const until = Date.parse(a.pause_until);
      headline(["Paused after a change outside ClimatIQ.","Pausiert nach einer Änderung außerhalb von ClimatIQ."],
        a.resume_required || !Number.isFinite(until)
          ? ["ClimatIQ will not change this unit until you return it to automation.","ClimatIQ verstellt dieses Gerät erst wieder, wenn du es an die Automatik zurückgibst."]
          : [`ClimatIQ leaves this unit alone until ${moment(until)}.`,`ClimatIQ verstellt dieses Gerät bis ${moment(until)} nicht.`]);
    }
    else if (a.automation_reason === "unverified_device") headline(["Waiting for the indoor unit.","Wartet auf das Innengerät."],
      ["Its settings are not confirmed yet. Until then ClimatIQ changes nothing.","Seine Einstellungen sind noch nicht bestätigt. Bis dahin verstellt ClimatIQ nichts."],true);
    else if (automation === "disconnected") headline(["Automatic control is interrupted.","Die automatische Regelung ist unterbrochen."],
      ["ClimatIQ changes nothing until the connection and settings are in order.","ClimatIQ verstellt nichts, bis Verbindung und Einstellungen wieder stimmen."],true);
    else if (climate.state === "off") headline(["The indoor unit is off.","Das Innengerät ist aus."],
      a.auto_stopped_at ? ["ClimatIQ switched it off and may start it again when needed.","ClimatIQ hat es ausgeschaltet und darf es bei Bedarf wieder starten."]
        : a.automatic_heat ? ["ClimatIQ may start it when the room needs heat.","ClimatIQ darf es starten, wenn der Raum Wärme braucht."]
        : ["ClimatIQ does not switch it on by itself.","ClimatIQ schaltet es nicht von selbst ein."]);
    else if (climate.state !== "heat") headline(["ClimatIQ is not controlling this mode.","In dieser Betriebsart regelt ClimatIQ nicht."],
      ["It only controls units in heating mode.","ClimatIQ regelt nur Geräte im Heizbetrieb."]);
    else if (automation === "holding") headline(holds,
      ["The room sensor has not sent a new temperature. Until it does, ClimatIQ keeps the setting.","Der Raumfühler hat keine neue Temperatur geschickt. Bis dahin lässt ClimatIQ die Einstellung stehen."],true);
    else if (automation !== "active") headline(["ClimatIQ is waiting.","ClimatIQ wartet gerade."],
      ["The unit cannot be adjusted right now, for example while a command is awaiting confirmation.","Das Gerät lässt sich gerade nicht verstellen, zum Beispiel solange ein Befehl auf Bestätigung wartet."]);
    else if (issue?.brief) headline([`${holds[0]} The plan takes a short break.`,`${holds[1]} Die Planung setzt kurz aus.`],issue.text);
    else if (issue) headline([`${holds[0]} Planning ahead is paused.`,`${holds[1]} Vorausplanen geht gerade nicht.`],
      decision.input_issue === "room" ? [`${issue.text[0]} Meanwhile, ClimatIQ does not plan ahead.`,`${issue.text[1]} Solange plant ClimatIQ nicht voraus.`]
        : [`${issue.text[0]} Meanwhile, ClimatIQ only goes by the room temperature.`,`${issue.text[1]} Solange regelt ClimatIQ nur nach der Raumtemperatur.`],true);
    else {
      const temps = plan ? plan.rows.map(r => r.temp).filter(v => v != null) : [];
      const [min,max] = [Math.min(...temps),Math.max(...temps)];
      const soon = better && low != null ? [30,60,120].find(m => number(forecast[m]) != null && forecast[m] < low) : null;
      const inside = temps.length && view.band && min >= view.band[0] && max <= view.band[1];
      const expected = !temps.length ? ["",""] : inside
        ? ["The plan keeps the room in its comfort range for the next two hours.","Laut Plan bleibt der Raum in den nächsten zwei Stunden im Komfortbereich."]
        : [`The plan expects ${format(min)} to ${deg(max)} in the room over the next two hours.`,`Der Plan erwartet in den nächsten zwei Stunden ${format(min)} bis ${deg(max)} im Raum.`];
      const otherwise = soon ? [`Without a change, the forecast puts the room below ${celsius(low)} in ${soon} minutes. `,
        `Ohne Änderung läge der Raum laut Vorhersage in ${soon} Minuten unter ${celsius(low)}. `] : ["",""];
      const both = [otherwise[0] + expected[0],otherwise[1] + expected[1]];
      const setpoint = number(change.setpoint_c), fan = number(change.fan);
      if (decision.reason === "fan_trial" && decision.status === "active") headline(
        fan != null ? ["Trying out a fan level.","Probiert eine Lüfterstufe aus."] : holds,
        fan != null ? ["This is how ClimatIQ learns what the fan does in this room.","So lernt ClimatIQ, was der Lüfter in diesem Raum bewirkt."]
          : ["ClimatIQ is running a fan trial on another unit. The plan pauses briefly.","ClimatIQ probiert gerade den Lüfter an einem anderen Gerät aus. Der Plan setzt kurz aus."]);
      else if (setpoint != null) headline([`Sets the unit to ${celsius(setpoint)}.`,`Stellt das Gerät auf ${celsius(setpoint)}.`],
        pick({more_heat:both},decision.reason,expected));
      else if (fan != null || typeof change.quiet === "boolean") headline(
        pick({more_heat:["Lets the fan run stronger.","Lässt den Lüfter stärker laufen."],quieter:["Makes the fan quieter.","Stellt den Lüfter leiser."]},
          decision.reason,["Adjusts the fan.","Passt den Lüfter an."]),expected);
      else if (step) headline(step.fan
        ? step.up ? [`Plans a stronger fan at about ${about(step.at)}.`,`Will gegen ${about(step.at)} den Lüfter stärker stellen.`]
          : [`Plans a quieter fan at about ${about(step.at)}.`,`Will gegen ${about(step.at)} den Lüfter leiser stellen.`]
        : step.up ? [`Plans to heat more at about ${about(step.at)}.`,`Will gegen ${about(step.at)} stärker heizen.`]
          : [`Plans to heat less at about ${about(step.at)}.`,`Will gegen ${about(step.at)} schwächer heizen.`],
        step.up && !step.fan ? both : expected);
      else headline(holds,plan ? expected : ["ClimatIQ goes by the measured room temperature.","ClimatIQ regelt nach der gemessenen Raumtemperatur."]);
    }

    const check = (kind,title,detail = "",value = "") => view.checks.push({kind,title,detail,value});
    const comfort = pick({within:["ok",["Room in its comfort range","Raum im Komfortbereich"]],below:["warn",["Room too cool","Raum zu kühl"]],
      above:["warn",["Room too warm","Raum zu warm"]]},sensor.state,["info",["Comfort cannot be assessed","Komfort nicht bewertbar"]]);
    const age = a.room_sensor_quality?.status === "last_known" && number(a.room_sensor_quality.age_s);
    check(comfort[0],say(comfort[1]),[view.band && tr(`${format(view.band[0])} to ${deg(view.band[1])}`,`${format(view.band[0])} bis ${deg(view.band[1])}`),
      age && tr(`Reading ${format(age/60,0)} min old`,`Messwert ${format(age/60,0)} min alt`)].filter(Boolean).join(" · "),room == null ? "" : celsius(room));
    if (issue && (issue.input || automation === "active")) check(issue.brief ? "info" : "warn",say(issue.title),
      issue.entity ? String(nameOf(issue.entity)) : issue.input ? tr("Planning ahead is waiting","Vorausplanung wartet") : say(issue.text));
    // Learned from past observations. It says nothing about this moment.
    const cycling = a.short_cycling?.status;
    if (cycling != null && cycling !== "collecting") {
      const learned = pick({detected:[["Learned: frequent switching at some settings","Gelernt: häufiges An und Aus bei manchen Einstellungen"],
        ["Observed on this unit in the past","Bei diesem Gerät früher beobachtet"]]},cycling,
        [["Switching on and off","An- und Ausgehen des Geräts"],["Nothing to report at the moment","Zurzeit keine Aussage möglich"]]);
      check("info",say(learned[0]),say(learned[1]));
    }
    if (a.fan_decision && device_.mode && device_.mode !== "off") {
      const mode = String(climate.attributes?.fan_mode ?? "");
      check("info",tr("Fan","Lüfter"),say(pick(fanReasons,a.fan_decision.reason,["ClimatIQ takes the fan into account","ClimatIQ berücksichtigt den Lüfter"])),
        device_.fan != null ? `${format(device_.fan,0)} %` : device_.auto ? "Auto" : mode);
    }
    const economy = a.economic_decision;
    if (economy) check("info",tr("Electricity price","Strompreis"),
      ["preheating","requested_advance"].includes(economy.relay) ? tr("Heating a little earlier because of the price","Heizt wegen des Preises etwas früher")
        : say(pick(priceReasons,economy.reason,["No price comparison available","Kein Preisvergleich verfügbar"]))
          + (economy.control_enabled === true ? "" : tr(" · for information only"," · nur zur Information")));
    const echo = a.last_readback;
    if (native && echo) {
      const at = Date.parse(echo.at), off = echo.requested_mode === "off";
      const result = pick({confirmed:["ok",off ? ["Unit confirmed switching off","Gerät hat das Ausschalten bestätigt"] : ["Unit confirmed the setpoint","Gerät hat Sollwert bestätigt"]],
        timeout:["warn",["Unit did not confirm the last command","Gerät hat den letzten Befehl nicht bestätigt"]],
        changed:["warn",["Unit reported a different setting","Gerät meldete eine andere Einstellung"]]},
        echo.result,["info",["Last reply from the unit unclear","Letzte Rückmeldung des Geräts unklar"]]);
      const value = echo.result === "changed" ? echo.observed_c : echo.requested_c;
      check(result[0],say(result[1]),Number.isFinite(at) ? moment(at) : "",off || number(value) == null ? "" : celsius(value));
    }
    if (issue && automation === "active") check("ok",tr("Not paused by a manual change","Keine Pause durch Handbedienung"));

    const difference = v => `${format(unit === "°F" ? v*1.8 : v,2)} ${unit}`;
    view.accuracy = judged ? [tr(`One hour ahead, the forecast for this room was off by ${difference(mae)} on average. Assuming “stays as it is” was off by ${difference(base)}. Based on ${format(samples,0)} comparisons.`,
        `Eine Stunde im Voraus lag die Vorhersage für diesen Raum im Mittel ${difference(mae)} daneben. Die Annahme „bleibt wie jetzt“ lag ${difference(base)} daneben. Grundlage: ${format(samples,0)} Vergleiche.`),
      better ? "" : tr("So the forecast is currently no better than assuming no change.","Die Vorhersage ist also derzeit nicht besser als die Annahme, dass sich nichts ändert.")]
      : [tr(`Not known yet: ${format(samples,0)} of at least 12 comparisons with measurements.`,`Das steht noch nicht fest: bisher ${format(samples,0)} von mindestens 12 Vergleichen mit Messwerten.`)];
    if (plan) view.accuracy.push(tr("The plan in the chart uses a separate model. These figures do not apply to it.","Der Plan im Diagramm nutzt ein eigenes Modell. Für ihn gelten diese Zahlen nicht."));
    return view;
  }

  class WhyCard extends HTMLElement {
    constructor() {
      super();
      this.root = this.attachShadow({mode:"open"});
      this.root.innerHTML = `<style>${whyStyles}</style><ha-card>
        <div class="top"><span id="name"></span><span id="time"></span></div>
        <div class="columns"><div>
          <h2 id="say" aria-live="polite"></h2><div id="why"></div>
          <div id="chart" hidden><h3 id="chartTitle"></h3><div id="plot"></div><small id="caption"></small></div>
        </div><div id="facts"><h3 id="checksTitle"></h3><ul id="checks"></ul>
          <details><summary id="accuracyTitle"></summary><p id="accuracy"></p></details>
        </div></div></ha-card>`;
      this.resize = new ResizeObserver(() => this.draw());
      this.html = {};
    }
    static getConfigElement() { return document.createElement("climatiq-why-card-editor"); }
    static getStubConfig(hass) {
      const sensor = Object.values(hass?.states || {}).find(s => s.attributes?.climatiq_system && s.attributes.climate_entity);
      return {entity:sensor?.entity_id || "sensor.climatiq"};
    }
    getCardSize() { return 8; }
    getGridOptions() { return {columns:12, rows:"auto", min_columns:6}; }
    setConfig(config) {
      if (typeof config?.entity !== "string" || !/^sensor\.[a-z0-9_]+$/.test(config.entity)) throw Error("ClimatIQ: entity must be sensor.xxx");
      this.config = {...config};
      this.update();
    }
    connectedCallback() {
      this.resize.observe(this.root.querySelector("#plot"));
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
    // Untouched nodes keep focus and open details, and are not announced again.
    put(id,html) {
      if (this.html[id] === html) return;
      this.html[id] = html;
      this.root.querySelector(`#${id}`).innerHTML = html;
    }
    update() {
      if (!this.config || !this._hass || !this.isConnected) return;
      const hass = this._hass, {tr} = presentation(hass), a = hass.states[this.config.entity]?.attributes;
      this.style.colorScheme = hass.themes?.darkMode ? "dark" : "light";
      this.lang = tr("en","de");
      this.watch = [this.config.entity,a?.climate_entity,a?.mpc_decision?.input_entity].filter(Boolean).map(id => [id,hass.states[id]]);
      const view = this.view = explain(hass,this.config.entity,Date.now());
      for (const id of ["name","time","say"]) this.put(id,escape(view[id]));
      this.put("why",view.why && `<p${view.alert ? ` class="alert">${icon("warn")}<span>${escape(view.why)}</span>` : `>${escape(view.why)}`}</p>`);
      this.root.querySelector("#facts").hidden = !view.checks.length;
      this.put("checksTitle",tr("What matters right now","Was gerade zählt"));
      const status = {ok:tr("OK","In Ordnung"),warn:tr("Attention","Achtung"),info:""};
      this.put("checks",view.checks.map(c => `<li>${icon(c.kind).replace('aria-hidden="true"',status[c.kind] ? `role="img" aria-label="${status[c.kind]}"` : 'aria-hidden="true"')}
        <span><b>${escape(c.title)}</b>${c.detail ? `<small>${escape(c.detail)}</small>` : ""}</span><span>${escape(c.value)}</span></li>`).join(""));
      this.put("accuracyTitle",tr("How good is the forecast?","Wie gut ist die Vorhersage?"));
      this.put("accuracy",escape(view.accuracy.filter(Boolean).join(" ")));
      this.root.querySelector("#chart").hidden = !view.points.length;
      this.put("chartTitle",tr("Expected room temperature","Erwartete Raumtemperatur"));
      this.put("caption",escape(view.caption || ""));
      this.draw();
    }
    draw() {
      const w = Math.round(this.root.querySelector("#plot").getBoundingClientRect().width);
      if (!w || !this.view?.points.length) return;
      const {points,band,step} = this.view, {tr,format} = presentation(this._hass);
      const unit = this._hass.config?.unit_system?.temperature === "°F" ? "°F" : "°C";
      const h = 178, left = 34, right = w - 14, top = 26, bottom = h - 26;
      const values = [...points.map(p => p[1]),...(band || [])];
      const low = Math.min(...values) - .4, high = Math.max(...values) + .4;
      const x = m => left + Math.max(0,Math.min(120,m))/120*(right-left), y = v => top + (high-v)/(high-low)*(bottom-top);
      const text = (px,py,value,anchor = "start",cls = "") => `<text x="${px.toFixed(1)}" y="${py.toFixed(1)}" text-anchor="${anchor}" class="${cls}">${escape(value)}</text>`;
      const range = band ? tr(`Comfort range ${format(band[0])} to ${format(band[1])} ${unit}.`,`Komfortbereich ${format(band[0])} bis ${format(band[1])} ${unit}.`) : "";
      const label = tr(`Now ${format(points[0][1])} ${unit}, expected at the end ${format(points.at(-1)[1])} ${unit}. `,`Jetzt ${format(points[0][1])} ${unit}, am Ende erwartet ${format(points.at(-1)[1])} ${unit}. `) + range;
      const mark = step && x(step.x), edge = 45;
      this.put("plot",`<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="${escape(label)}">
        ${band ? `<rect x="${left}" y="${y(band[1])}" width="${right-left}" height="${y(band[0])-y(band[1])}" rx="4" fill="var(--curve)" opacity=".12"/>` : ""}
        ${step ? `<line x1="${mark}" x2="${mark}" y1="${top-6}" y2="${bottom}" stroke="var(--heat)" stroke-width="1.5"/>` : ""}
        <path d="${points.map(([m,v],i) => `${i ? "L" : "M"}${x(m).toFixed(1)} ${y(v).toFixed(1)}`).join("")}" fill="none" stroke="var(--curve)" stroke-width="2.5" stroke-dasharray="2 6" stroke-linecap="round" stroke-linejoin="round"/>
        <circle cx="${x(0)}" cy="${y(points[0][1])}" r="5" fill="var(--curve)" stroke="var(--paper)" stroke-width="2"/>
        ${band ? text(right-8,y(band[0])-7,tr("Comfort range","Komfortbereich"),"end") + band.map(v => text(left-8,y(v)+4,format(v),"end")).join("") : ""}
        ${step ? text(Math.max(left+edge,Math.min(right-edge,mark)),14,step.label,"middle","v") : ""}
        ${text(x(0)+8,y(points[0][1])-10,`${format(points[0][1])} ${unit}`,"start","v")}
        ${text(left,h-6,tr("now","jetzt"))}${text(x(60),h-6,tr("in 1 h","in 1 h"),"middle")}${text(right,h-6,tr("in 2 h","in 2 h"),"end")}</svg>`);
    }
  }
  if (!customElements.get("climatiq-why-card")) customElements.define("climatiq-why-card", WhyCard);
  window.customCards = window.customCards || [];
  if (!window.customCards.some(card => card.type === "climatiq-why-card"))
    window.customCards.push({type:"climatiq-why-card",name:"ClimatIQ · Warum?",description:"Why ClimatIQ does what it does in a room / Warum ClimatIQ in einem Raum so handelt",preview:true});
})();
