// Read-only Lovelace view. The recorder owns observations, only the MPC owns plans.
(() => {
  const minute = 60000, hour = 60 * minute;
  const number = value => value == null || value === "" || !Number.isFinite(+value) ? null : +value;
  const format = (v, digits = 1) => number(v) == null ? "–" : (+v).toFixed(digits).replace(".", ",");
  const time = t => new Date(t).toLocaleTimeString("de-DE", { hour:"2-digit", minute:"2-digit" });
  const escape = value => String(value).replace(/[&<>"']/g, c => ({
    "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
  })[c]);
  const timestamp = s => Date.parse(s?.last_updated || s?.last_changed);
  const modes = { heat:"Heizen", cool:"Kühlen", dry:"Trocknen", fan_only:"Lüften",
                  heat_cool:"Automatik", auto:"Automatik", off:"Aus" };
  function device(s) {
    const mode = s?.state;
    if (!Object.hasOwn(modes, mode) || mode === "off") return {mode, target:null, fan:null};
    const a = s.attributes || {};
    const fan = String(a.fan_mode ?? "").trim();
    return {mode, target:number(a.temperature), fan:number(fan.replace(/%$/, "")),
            auto:/^auto(matik)?$/i.test(fan)};
  }
  function getPlan(a, now) {
    const p = a.mpc_plan, at = Date.parse(p?.generated_at);
    if (a.mpc_decision?.status !== "active" || !(now - at < 3 * minute && now - at >= -minute)
      || p.interval_minutes !== 15 || !["room_c","setpoint_c","fan_percent","mode"].every(
        k => Array.isArray(p[k]) && p[k].length === 8)) return null;
    return {at, rows:p.mode.map((mode, i) => ({
      start:at + i * 15 * minute, end:at + (i + 1) * 15 * minute,
      mode, temp:number(p.room_c[i]), target:mode === "heat" ? number(p.setpoint_c[i]) : null,
      fan:mode === "heat" ? number(p.fan_percent[i]) : null,
      auto:mode === "heat" && p.fan_percent[i] === null
    }))};
  }
  function reason(d = {}) {
    const issue = {power:"Leistungsmessung fehlt oder ist zu alt", room:"Raumwert fehlt oder ist zu alt",
      climate:"Gerätedaten unvollständig", outdoor:"Außenwert fehlt oder ist zu alt", defrost:"Abtauung läuft"};
    return issue[d.input_issue] || ({native_priority:"Geräteschutz hat Vorrang",
      comfort_correction:"Komfortkorrektur hat Vorrang", planner_error:"Fehler in der Planung",
      storage:"Lerndaten noch nicht verfügbar", inputs:"Eingangsdaten unvollständig"})[d.reason]
      || (d.status === "active" ? "Plan fehlt oder ist zu alt" : "Planung pausiert");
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
        throw Error("ClimatIQ benötigt Räume mit entity und name");
      this.config = config;
      this.index = 0;
      this.hours = 6;
      this.cache.clear();
      this.cursor = null;
      this.view = null;
      this.root.innerHTML = `<style>${styles}</style><main>
        <header><h1>ClimatIQ</h1><small id="status"></small></header>
        <ha-card class="metrics"></ha-card><article>
        <ha-card><nav aria-label="Raum"><h2>Räume</h2>
          ${config.rooms.map((r,i) => `<button type="button" data-room="${i}"></button>`).join("")}
        </nav></ha-card>
        <ha-card><section><div class="between"><div><h2 id="room"></h2><small id="range"></small></div>
        <div class="ranges" role="group" aria-label="Rückblick">
          ${[6,12,24].map(h => `<button type="button" data-hours="${h}">${h} h</button>`).join("")}
        </div></div>
        <div class="legend"><span>Verlauf</span><span class="plan">MPC-Plan</span><span class="band">Komfortbereich</span></div>
        <svg tabindex="0" role="img" aria-label="Raumtemperatur, Gerätesollwert und Lüfter. Mit Pfeiltasten Werte ablesen."></svg>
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
      const sameTheme = this._hass?.themes?.darkMode === hass.themes?.darkMode;
      this._hass = hass;
      if (sameTheme && this.watch?.every(([id, s]) => hass.states[id] === s)) return;
      this.update();
    }
    update() {
      if (!this.config || !this._hass || !this.isConnected) return;
      const {states, themes} = this._hass;
      this.style.colorScheme = themes?.darkMode ? "dark" : "light";
      const {rooms,power,today,outdoor,price} = this.config;
      const now = Date.now(), $ = selector => this.root.querySelector(selector);
      const ids = new Set([power,today,outdoor,price].filter(Boolean));
      let active = 0, within = 0;
      for (const [i,r] of rooms.entries()) {
        const s = states[r.entity], a = s?.attributes || {};
        for (const id of [r.entity, a.climate_entity, a.temperature_entity]) if (id) ids.add(id);
        const unit = device(states[a.climate_entity]);
        const mode = modes[unit.mode] || "Unbekannt";
        const value = number(states[a.temperature_entity]?.state);
        const inside = value != null && a.min_c != null && a.max_c != null && value >= a.min_c && value <= a.max_c;
        if (inside) within++;
        if (a.automation_state === "active" && a.native_control) active++;
        const b = $(`[data-room="${i}"]`);
        b.setAttribute("aria-pressed", i === this.index);
        b.innerHTML = `<div class="between"><b>${escape(r.name)}</b><strong class="${inside?"":"alert"}">${format(value)} °C</strong></div>
          <small>${escape(mode)}${unit.target != null ? ` · ${format(unit.target)} °C` : ""}
          ${unit.fan != null ? ` · ${format(unit.fan,0)} %` : unit.auto ? " · Auto" : ""}
          ${a.automation_state === "active" ? "" : " · Pause"}</small>`;
      }
      this.watch = [...ids].map(id => [id, states[id]]);
      $("#status").textContent = `${active}/${rooms.length} automatisch · ${within}/${rooms.length} im Komfortbereich`;
      const metric = (label,id,digits,unit) => `<div><small>${label}</small>
        <strong>${format(states[id]?.state,digits)} <span>${unit}</span></strong></div>`;
      $(".metrics").innerHTML = metric("Leistung",power,0,"W") + metric("Heute",today,2,"kWh")
        + metric("Außen",outdoor,1,"°C") + metric("Strompreis",price,3,"€/kWh");
      const r = rooms[this.index], a = states[r.entity]?.attributes || {};
      $("#room").textContent = r.name;
      const trip = a.occupancy_plan;
      const away = trip && ["away", "vacation"].includes(trip.mode);
      if (away) $("#status").textContent = (trip.mode === "vacation" ? "Urlaub" : "Abwesend") + " · " + $("#status").textContent;
      $("#range").textContent = `${away ? "Aktiver Bereich" : "Komfort"} ${format(a.min_c)}–${format(a.max_c)} °C`;
      for (const b of this.root.querySelectorAll("[data-hours]")) b.setAttribute("aria-pressed", +b.dataset.hours === this.hours);
      const plan = getPlan(a, now);
      $(".plan").hidden = !plan;
      const idsToLoad = [a.temperature_entity, a.climate_entity];
      const key = idsToLoad.join(",") + ":" + this.hours;
      let entry = this.cache.get(key);
      if (idsToLoad.every(Boolean) && (!entry || now - entry.at > 60000) && !entry?.pending) {
        entry = {at:now, pending:true, data:entry?.data};
        this.cache.set(key,entry);
        const start = new Date(now - this.hours * hour).toISOString();
        const params = new URLSearchParams({filter_entity_id:idsToLoad.join(","), significant_changes_only:"0"});
        this._hass.callApi("GET", `history/period/${start}?${params}`).then(rows => {
          entry.data = idsToLoad.map(id => rows.find(group => group[0]?.entity_id === id) || []);
        }).catch(() => {entry.error = true; entry.data = null;}).finally(() => {
          entry.pending = false;
          if (this.view?.entry === entry && this.isConnected) this.draw();
        });
      }
      this.view = {a, plan, entry, now, states};
      this.draw();
    }


    draw() {
      const w = Math.round(this.svg?.getBoundingClientRect().width);
      if (!w || !this.view) return;
      const {a, plan, entry, now, states} = this.view;
      const left = 37, right = w - 9, start = now - this.hours * hour;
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
      const temps = series(entry?.data?.[0],states[a.temperature_entity],s => ({temp:number(s.state)}));
      const units = series(entry?.data?.[1],states[a.climate_entity],device);
      const rows = plan?.rows || [];
      const plannedTemps = plan ? [{t:now,temp:temps.at(-1)?.temp},...rows.map(r => ({t:r.end,temp:r.temp}))] : [];
      const moves = rows.map(r => ({...r,t:Math.max(now,r.start)}));
      if (plan) moves.push({...moves.at(-1),t:end});
      let svg = `<defs><clipPath id="window"><rect x="${left}" y="0" width="${right-left}" height="${h}"/></clipPath></defs>`;
      const band = [number(a.min_c),number(a.max_c)];
      const current = units.at(-1);
      const renderValue = (p,k) => {
        if (k !== "temp" && p?.mode === "off") return "Aus";
        if (k === "fan" && p?.auto) return "Auto";
        return p?.[k] == null ? "–" : k === "fan" ? `${format(p[k],0)} %` : `${format(p[k])} °C`;
      };
      function plot(k,label,color,y0,height,past,future) {
        const temp = k === "temp", fan = k === "fan";
        const values = [...past,...future].map(p => p[k]).concat(temp ? band : []).filter(Number.isFinite);
        const low = fan ? 0 : values.length ? Math.floor(Math.min(...values)*2 - .3)/2 : 16;
        const high = fan ? 100 : values.length ? Math.ceil(Math.max(...values)*2 + .3)/2 : 30;
        const y = v => y0 + height * (high - v)/(high - low);
        const ticks = fan ? [0,50,100] : [low,Math.round(low+high)/2,high];
        svg += text(0,y0-16,label,"start","title") + text(right,y0-16,renderValue(past.at(-1),k),"end","title");
        if (temp && band.every(Number.isFinite) && band[1] > band[0])
          svg += rect(left,y(band[1]),right-left,y(band[0])-y(band[1]),color,.13);
        for (const tick of new Set(ticks))
          svg += line(left,y(tick),right,y(tick)) + text(left-7,y(tick)+4,format(tick,tick%1 ? 1:0),"end");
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
        if (!temp && !values.length && current?.mode === "off") svg += text((left+right)/2,y0+height*.35,"Gerät aus","middle");
      }
      plot("temp","Raumtemperatur","var(--teal)",top,100,temps,plannedTemps);
      plot("target","Gerätesollwert","var(--blue)",201,69,units,moves);
      plot("fan","Lüfterstufe","var(--gold)",322,65,units,moves);
      const ticks = Math.max(2,Math.min(6,Math.floor((right-left)/75)));
      for (let i=0;i<ticks;i++) {
        const t = start + (now-start)*i/ticks;
        if (x(now)-x(t) > 46) svg += text(x(t),h-6,time(t), i===0 ? "start":"middle");
      }
      svg += text(x(now),h-6,"Jetzt",plan && right-x(now)>50 ? "middle":"end");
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
          readout.textContent = plan ? `Um ${time(end)} erwartet · ${format(rows.at(-1).temp)} °C im Raum`
            : "Kein MPC-Plan · " + reason(a.mpc_decision);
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
        readout.textContent = `${future?"Plan · ":""}${time(t)} · Raum ${renderValue({temp},"temp")} · `
          + (unit?.mode === "off" ? "Gerät aus" : `Soll ${renderValue(unit,"target")} · Lüfter ${renderValue(unit,"fan")}`);
      };
      this.inspect(this.cursor == null ? null : x(this.cursor)/w);
      const notes = [];
      const trip = a.occupancy_plan;
      if (trip && ["away", "vacation"].includes(trip.mode)) {
        const when = ts => new Date(ts * 1000).toLocaleString("de-DE", {day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
        const status = {recover_now:"Komfortbereich wieder aktiv",cold_start:"Noch zu wenig Lerndaten",
          forecast_error:"Prognose zu unsicher",limited_setback:"Begrenzte Absenkung",scheduled_setback:"Geplante Absenkung",
          unreliable_sensor:"Messwert fehlt oder ist zu alt",insufficient_heat:"Aufheizleistung zu gering",
          recovery_limit:"Aufheizzeit begrenzt",floor_or_limits:"Temperaturgrenze erreicht"};
        notes.push((status[trip.reason] || "Normaler Komfortbereich") + ".");
        if (trip.resume_ts > now/1000) notes.push("Wiederaufheizen ab " + when(trip.resume_ts) + " Uhr.");
        if (trip.return_ts) notes.push("Rückkehr am " + when(trip.return_ts) + " Uhr.");
      }
      if (entry?.error) notes.push("Verlauf konnte nicht geladen werden.");
      else if (entry?.pending && !entry.data) notes.push("Lade Verlauf …");
      else if (!entry?.data?.every(group => group.length)) notes.push("Verlauf unvollständig.");
      if (plan) {
        const d = a.mpc_decision;
        notes.push(`MPC von ${time(plan.at)} · 15-Minuten-Schritte.`);
        if (number(d.energy_kwh) != null) notes.push(`Gesamtanlage in 2 h · ${format(d.energy_kwh,2)} kWh`
          + (number(d.cost_eur) == null ? "." : ` · ${format(d.cost_eur,2)} €.`));
      }
      else if (a.mpc_decision?.input_entity) {
        const id = a.mpc_decision.input_entity;
        notes.push(`Quelle: ${states[id]?.attributes?.friendly_name || id}.`);
      }
      if ([...units,...moves].some(p=>p.mode === "off")) notes.push("Graue Abschnitte unter dem Lüfter markieren ausgeschaltete Zeiten.");
      if (this.config.rooms.filter(r=>states[r.entity]?.attributes.temperature_entity === a.temperature_entity).length>1)
        notes.push("Gemeinsamer Raumfühler.");
      this.root.querySelector("footer").textContent = notes.join(" ");
      this.root.querySelector("footer").hidden = !notes.length;
    }
  }
  if (!customElements.get("climatiq-history-card")) customElements.define("climatiq-history-card", HistoryCard);
})();
