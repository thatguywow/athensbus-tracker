(function(){
"use strict";

// ── state ──────────────────────────────────────────────────────────────────
let currentDate   = null;
let summaryData   = null;
let vehicleData   = null;
let schedData     = null;
let depotData     = null;
let availDates    = [];
let schedLinesMap = {};      // line_id → line_id, for the schedule search box
let schedOnLineSelect = null; // callback used when (re)building the line select

// ── utils ──────────────────────────────────────────────────────────────────
function pctClass(p){ return p==null?"neutral":p>=90?"good":p>=70?"warn":"bad"; }
function fmtPct(p){   return p==null?"—":p.toFixed(1)+"%"; }
function fmtInt(n){   return n==null?"—":new Intl.NumberFormat("el-GR").format(n); }
function fmtTime(iso){
  if(!iso) return "—";
  try{
    const d = new Date(iso);
    if(isNaN(d.getTime())) return iso.substring(11,16)||"—";
    // 24-hour clock, same style as the scheduled times (11:00, 23:00)
    return d.toLocaleTimeString("el-GR",{hour:"2-digit",minute:"2-digit",hour12:false,timeZone:"Europe/Athens"});
  }catch(e){ return "—"; }
}
function fmtDur(a,b){
  if(!a||!b) return "—";
  const m = Math.round((new Date(b)-new Date(a))/60000);
  return m>0?m+"'":"—";
}
function fmtRel(iso){
  if(!iso) return "—";
  const d = Math.round((Date.now()-new Date(iso))/60000);
  if(d<1) return "μόλις τώρα";
  if(d<60) return d+"λεπ πριν";
  const h=Math.round(d/60);
  if(h<24) return h+"ω πριν";
  return Math.round(h/24)+"μ πριν";
}
function fmtDateGr(iso){
  if(!iso) return "—";
  try{
    return new Date(iso+"T00:00:00").toLocaleDateString("el-GR",
      {day:"numeric",month:"long",year:"numeric"});
  }catch(e){return iso;}
}

// Greek-friendly normalize: case-fold + strip accents (τόνοι, διαλυτικά), so a
// search for "χ95" matches "Χ95" and "αγ" matches "Άγ.".
function grNorm(s){
  return (s==null?"":s.toString()).toLowerCase()
    .normalize("NFD").replace(/[̀-ͯ]/g,"");
}

async function loadJSON(p){
  const r = await fetch(p,{cache:"no-store"});
  if(!r.ok) throw new Error(p+" → "+r.status);
  return r.json();
}

function dataPath(file){ return `data/${currentDate}/${file}`; }

// ── tabs ───────────────────────────────────────────────────────────────────
document.querySelectorAll(".tab").forEach(t=>{
  t.addEventListener("click",()=>{
    document.querySelectorAll(".tab").forEach(x=>x.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach(x=>x.classList.remove("active"));
    t.classList.add("active");
    document.getElementById("tab-"+t.dataset.tab).classList.add("active");
  });
});

// ── date picker ────────────────────────────────────────────────────────────
async function initDatePicker(){
  const datesPayload = await loadJSON("data/available_dates.json");
  availDates = datesPayload.dates || [];
  const sel = document.getElementById("date-select");
  sel.innerHTML = "";
  availDates.forEach(d=>{
    const opt = document.createElement("option");
    opt.value = d;
    opt.textContent = fmtDateGr(d) + (d===availDates[0]?" (σήμερα)":"");
    sel.appendChild(opt);
  });
  sel.addEventListener("change", e=>{ if(e.target.value) loadDay(e.target.value); });
  if(availDates.length) loadDay(availDates[0]);
}

async function loadDay(d){
  currentDate = d;
  document.getElementById("date-select").value = d;
  document.getElementById("schedule-table-wrap").innerHTML =
    '<div class="empty-state">Επιλέξτε γραμμή.</div>';
  // Αλλιώς το πλαίσιο «εκτός προγράμματος» κρατούσε τα αδέσποτα της
  // ΠΡΟΗΓΟΥΜΕΝΗΣ ημέρας κάτω από ένα άδειο πρόγραμμα.
  document.getElementById("stray-table-wrap").innerHTML = "";
  document.getElementById("sched-route-select").style.display="none";

  try{
    const [summary, vehicles, sched, depots] = await Promise.all([
      loadJSON(dataPath("summary.json")),
      loadJSON(dataPath("vehicle_activity.json")).catch(()=>({vehicles:[]})),
      loadJSON(dataPath("schedule_distribution.json")).catch(()=>({trips:[]})),
      loadJSON(dataPath("depots.json")).catch(()=>({depots:[]})),
    ]);
    summaryData = summary;
    vehicleData = vehicles;
    schedData   = sched;
    depotData   = depots;

    renderSummary(summary);
    renderVehicles(vehicles, document.getElementById("veh-search").value);
    // Keep the line/direction the user was looking at when the day changes —
    // switching days is almost always a comparison, and re-picking both every
    // time was needless friction. Falls back silently if that route did not
    // run on the newly selected day.
    const keepLine  = document.getElementById("sched-line-select").value;
    const keepRoute = document.getElementById("sched-route-select").value;
    buildLineSelectors(sched);
    if(keepLine){
      const ls = document.getElementById("sched-line-select");
      if([...ls.options].some(o=>o.value===keepLine)){
        ls.value = keepLine;
        ls.dispatchEvent(new Event("change"));
        const rs = document.getElementById("sched-route-select");
        if(keepRoute && [...rs.options].some(o=>o.value===keepRoute)){
          rs.value = keepRoute;
          rs.dispatchEvent(new Event("change"));
        }
      }
    }
    renderDepots(depots);

    const health = await loadJSON("data/pipeline_health.json").catch(()=>({recent_runs:[]}));
    renderHealth(health);
  } catch(err){
    console.error("loadDay error:", err);
    document.getElementById("vehicle-table-wrap").innerHTML=
      '<div class="empty-state">Σφάλμα φόρτωσης: '+err.message+'</div>';
  }
}

// ── summary board ──────────────────────────────────────────────────────────
function renderSummary(d){
  document.getElementById("stat-date").textContent       = d.service_date||"—";
  document.getElementById("stat-scheduled").textContent  = fmtInt(d.system_scheduled_trips);
  document.getElementById("stat-routes").textContent     = fmtInt(d.route_count);
  document.getElementById("stat-vehicles").textContent   = fmtInt(d.total_vehicles);
  document.getElementById("last-updated").textContent    = fmtRel(d.generated_at);
  const cel = document.getElementById("stat-completion");
  cel.textContent = fmtPct(d.system_completion_pct);
  cel.className   = "stat-value mono "+pctClass(d.system_completion_pct);
}

// ── vehicles ───────────────────────────────────────────────────────────────
function exportVehiclesXlsx(){
  if(!vehicleData || !(vehicleData.vehicles||[]).length){ return; }
  // One row per vehicle: A = vehicle number, B = its lines comma-joined
  // e.g.  21115 | X96, X93   (never duplicate rows per line)
  const byVeh = {};
  (vehicleData.vehicles||[]).forEach(v=>{
    const veh = v.vehicle_no; if(!veh) return;
    const line = v.line_id || v.line_code || "";
    if(!byVeh[veh]) byVeh[veh] = new Set();
    if(line) byVeh[veh].add(line);
  });
  const rows = Object.keys(byVeh)
    .sort((a,b)=>parseInt(a)-parseInt(b))
    .map(veh=>[veh, Array.from(byVeh[veh]).sort((a,b)=>a.localeCompare(b,"el")).join(", ")]);
  const base = `oximata_${currentDate||"export"}`;

  if(typeof XLSX !== "undefined"){
    const ws = XLSX.utils.aoa_to_sheet(rows);
    ws["!cols"] = [{wch:10},{wch:24}];
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, "Οχήματα");

    // Second sheet: the Αμαξοστάσια tab exactly as shown on the page —
    // depot name with its day total, then its vehicle types by count, in the
    // same order. Same button, same file, no extra click.
    const depots = (depotData && depotData.depots) ? depotData.depots : [];
    if(depots.length){
      const drows = [];
      depots.forEach((d,i)=>{
        drows.push([d.depot+":", d.total]);
        (d.types||[]).forEach(t=>drows.push([t.count, t.type]));
        if(i < depots.length-1) drows.push([]);   // κενή γραμμή ανάμεσα
      });
      const ws2 = XLSX.utils.aoa_to_sheet(drows);
      ws2["!cols"] = [{wch:16},{wch:34}];
      XLSX.utils.book_append_sheet(wb, ws2, "Αμαξοστάσια");
    }
    XLSX.writeFile(wb, base+".xlsx");
    return;
  }
  // Fallback (CDN unavailable): CSV with UTF-8 BOM — opens directly in Excel
  const csv = "\uFEFF" + rows.map(r=>`${r[0]};"${r[1]}"`).join("\r\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([csv],{type:"text/csv;charset=utf-8"}));
  a.download = base+".csv";
  document.body.appendChild(a); a.click();
  setTimeout(()=>{URL.revokeObjectURL(a.href); a.remove();},500);
}

// Full history export: one file, ALL available days at once. Same shape as the
// per-day Οχήματα sheet (vehicle → its lines), but a column per day.
//   A1        = empty.
//   A2…       = every vehicle number (numeric order).
//   Row 1 B…  = every available date, as DD/MM/YYYY.
//   Cell      = the lines that vehicle served on that day (comma-joined).
async function exportFullXlsx(){
  const btn = document.getElementById("veh-export-full");
  const restore = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = "Φόρτωση…";
  try{
    const dates = (availDates||[]).slice().sort();      // ascending: oldest left
    const perDate = {};                                 // date → {veh → Set(line)}
    const vehSet = {};
    await Promise.all(dates.map(async d=>{
      try{
        const va = await loadJSON(`data/${d}/vehicle_activity.json`);
        const m = {};
        (va.vehicles||[]).forEach(v=>{
          const veh  = v.vehicle_no;
          const line = v.line_id || v.line_code;
          if(!veh || !line) return;
          (m[veh] = m[veh] || new Set()).add(line);
          vehSet[veh] = veh;
        });
        perDate[d] = m;
      }catch(_){ perDate[d] = {}; }
    }));
    const vehicles = Object.keys(vehSet).sort((a,b)=>parseInt(a)-parseInt(b));
    const fmtD = d=>{ const p=d.split("-"); return `${p[2]}/${p[1]}/${p[0]}`; };
    const rows = [["", ...dates.map(fmtD)]];            // A1 empty, dates across
    vehicles.forEach(veh=>{
      const row = [veh];
      dates.forEach(d=>{
        const set = (perDate[d]||{})[veh];
        row.push(set ? Array.from(set).sort((a,b)=>a.localeCompare(b,"el")).join(", ") : "");
      });
      rows.push(row);
    });
    const base = `oximata_full_${dates.length}d`;
    if(typeof XLSX !== "undefined"){
      const ws = XLSX.utils.aoa_to_sheet(rows);
      ws["!cols"] = [{wch:10}, ...dates.map(()=>({wch:22}))];
      const wb = XLSX.utils.book_new();
      XLSX.utils.book_append_sheet(wb, ws, "Ιστορικό");
      XLSX.writeFile(wb, base+".xlsx");
    } else {
      const csv = "﻿" + rows.map(r=>
        r.map(c=>`"${(c||"").toString().replace(/"/g,'""')}"`).join(";")).join("\r\n");
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([csv],{type:"text/csv;charset=utf-8"}));
      a.download = base+".csv";
      document.body.appendChild(a); a.click();
      setTimeout(()=>{URL.revokeObjectURL(a.href); a.remove();},500);
    }
  } finally {
    btn.disabled = false; btn.innerHTML = restore;
  }
}

function renderVehicles(data, filter){
  const wrap = document.getElementById("vehicle-table-wrap");
  let rows = (data&&data.vehicles)||[];
  if(filter) rows = rows.filter(v=>
    (v.vehicle_no||"").toLowerCase().includes(filter.toLowerCase())||
    (v.line_id||v.line_code||"").toLowerCase().includes(filter.toLowerCase())
  );

  // Deduplicate: one row per (vehicle_no, line_id)
  // Prefer outbound (Εξερχόμενη) route name, fall back to whatever is available
  const byKey = {};
  rows.forEach(v=>{
    const k = v.vehicle_no+"||"+(v.line_id||v.line_code||"");
    if(!byKey[k]){
      byKey[k] = v;
    } else if(v.direction==="Εξερχόμενη"){
      // Prefer outbound entry for the route name
      byKey[k] = v;
    }
  });
  const deduped = Object.values(byKey)
    .sort((a,b)=>parseInt(a.vehicle_no||0)-parseInt(b.vehicle_no||0));

  if(!deduped.length){
    wrap.innerHTML='<div class="empty-state">Δεν βρέθηκαν οχήματα.</div>'; return;
  }
  let html='<table class="data-table"><thead><tr>'+
    '<th>Αριθμός Οχήματος</th><th>Γραμμή</th><th>Διαδρομή</th>'+
    '</tr></thead><tbody>';
  deduped.forEach(v=>{
    html+='<tr>'+
      '<td><span class="veh-no">'+v.vehicle_no+'</span></td>'+
      '<td><span class="line-tag">'+(v.line_id||v.line_code||"—")+'</span></td>'+
      '<td>'+(v.route_name||"")+'</td>'+
      '</tr>';
  });
  wrap.innerHTML=html+'</tbody></table>';
}

// ── line selectors (shared logic) ──────────────────────────────────────────
function buildLineSelectors(sched){
  // Group by the public line label (line_id), not the internal line_code —
  // OASA has several internal codes per public line, which produced duplicate
  // "Γραμμή X97" entries. One entry per label; selection filters by label.
  // Prefer the full catalogue (every route of every line, even variants that
  // ran no service today) and fall back to the day's trips for older data.
  const source = (sched.routes && sched.routes.length) ? sched.routes : (sched.trips||[]);
  const schedLines={};
  source.forEach(t=>{ const id=t.line_id||t.line_code; if(id) schedLines[id]=id; });
  // Remember the full line set + the selection callback so the search box can
  // rebuild the dropdown from a filtered subset without losing behaviour.
  schedLinesMap = schedLines;
  schedOnLineSelect = id=>{
    populateRouteSelect("sched-route-select", id, source, rc=>renderScheduleTable(rc));
  };
  const term = document.getElementById("sched-search");
  filterSchedLines(term ? term.value : "");
}

// Rebuild the line dropdown from schedLinesMap, keeping only lines whose label
// matches the (accent/case-insensitive) search term. If exactly one line
// matches, select it automatically for convenience.
function filterSchedLines(term){
  const q = grNorm(term);
  const filtered = {};
  Object.keys(schedLinesMap).forEach(id=>{
    if(!q || grNorm(id).includes(q) || grNorm("Γραμμή "+id).includes(q))
      filtered[id] = id;
  });
  buildSelect("sched-line-select", filtered, schedOnLineSelect);
  const sel = document.getElementById("sched-line-select");
  const opts = [...sel.options].filter(o=>o.value);
  if(q && opts.length===1){
    sel.value = opts[0].value;
    sel.dispatchEvent(new Event("change"));
  } else if(!opts.length){
    document.getElementById("sched-route-select").style.display="none";
    document.getElementById("schedule-table-wrap").innerHTML =
      '<div class="empty-state">Καμία γραμμή δεν ταιριάζει.</div>';
    document.getElementById("stray-table-wrap").innerHTML = "";
  }
}

// Enter (incl. the phone "Go/Search" key) opens the best match immediately,
// even when several lines still match — no need to pick from the dropdown.
// Exact line match wins; otherwise the first (top of the sorted list).
function openSchedSearchMatch(term){
  const q = grNorm(term);
  if(!q) return;                       // empty (e.g. the clear ✕) opens nothing
  const sel = document.getElementById("sched-line-select");
  const opts = [...sel.options].filter(o=>o.value);
  if(!opts.length) return;
  const pick = opts.find(o=>grNorm(o.value)===q) || opts[0];
  sel.value = pick.value;
  sel.dispatchEvent(new Event("change"));
  document.getElementById("sched-search").blur();   // dismiss the phone keyboard
}

function buildSelect(id, linesMap, onLineSelect){
  const sel = document.getElementById(id);
  sel.innerHTML='<option value="">— Γραμμή —</option>';
  Object.entries(linesMap)
    // Ascending by first character then the rest (lexicographic), so numbers
    // group by leading digit (1, 10, 11, 140, 2, 21…) and letters sort
    // alphabetically. Locale-aware for Greek labels.
    .sort((a,b)=>a[1].localeCompare(b[1],"el"))
    .forEach(([code,lbl])=>{
      const o=document.createElement("option");
      o.value=code; o.textContent="Γραμμή "+lbl;
      sel.appendChild(o);
    });
  sel.onchange=e=>{ if(e.target.value) onLineSelect(e.target.value); };
}

function populateRouteSelect(id, lineId, trips, onRouteSelect){
  const sel=document.getElementById(id);
  sel.innerHTML='<option value="">— Διαδρομή —</option>';
  const routes={};
  trips.filter(t=>(t.line_id||t.line_code)===lineId).forEach(t=>{
    if(!routes[t.route_code])
      routes[t.route_code]={label:(t.route_name||t.route_code)+
                              (t.direction && t.direction!=="—" ? " ("+t.direction+")" : ""),
                            dir:t.direction};
  });
  // Εξερχόμενη (outbound) first, then Εισερχόμενη — consistent across all lines
  const ordered=Object.entries(routes).sort((a,b)=>{
    const rank=d=>d.dir==="Εξερχόμενη"?0:1;
    const r=rank(a[1])-rank(b[1]);
    return r!==0?r:a[1].label.localeCompare(b[1].label,"el");
  });
  ordered.forEach(([rc,info])=>{
    const o=document.createElement("option");
    o.value=rc; o.textContent=info.label;
    sel.appendChild(o);
  });
  sel.style.display="inline-block";
  sel.onchange=e=>{ if(e.target.value) onRouteSelect(e.target.value); };
  if(sel.options.length>1){ sel.selectedIndex=1; onRouteSelect(sel.options[1].value); }
}

// Sort key for a "HH:MM:SS" departure: night buses after midnight (00:00–03:59)
// belong at the END of the service day, so treat hours < 4 as +24h.
function depSortKey(s){
  if(!s) return 1e9;
  const p=s.split(":"); const h=+p[0]||0; const m=+p[1]||0;
  return ((h<4?h+24:h)*60+m);
}

// ── schedule distribution ──────────────────────────────────────────────────
function renderScheduleTable(routeCode){
  const wrap = document.getElementById("schedule-table-wrap");
  const all = (schedData&&schedData.trips||[]).filter(t=>t.route_code===routeCode);

  // ΔΥΟ ΞΕΧΩΡΙΣΤΑ ΠΡΑΓΜΑΤΑ, ΔΥΟ ΞΕΧΩΡΙΣΤΑ ΠΛΑΙΣΙΑ.
  //
  // Το κυρίως πρόγραμμα είναι το ΔΗΜΟΣΙΕΥΜΕΝΟ πρόγραμμα: μία σειρά ανά
  // προγραμματισμένη ώρα, εκτελεσμένη ή όχι. Τα «αδέσποτα» είναι δρομολόγια
  // που ΟΝΤΩΣ έτρεξαν χωρίς να αντιστοιχούν σε καμία ώρα — υπεράριθμα
  // δρομολόγια που ο ΟΑΣΑ έβγαλε αλλά δεν δημοσίευσε.
  //
  // Η διάκριση γίνεται ΑΠΟΚΛΕΙΣΤΙΚΑ από τη σημαία `unmatched` που βάζει η
  // γεννήτρια, ΟΧΙ από το αν λείπει η ώρα προγράμματος. Αυτό προστατεύει
  // γραμμές όπως η 500, που ξεκινούν μετά τα μεσάνυχτα: αν το ωριαίο sync
  // δεν έχει φέρει ακόμη το πρόγραμμά τους, τα δρομολόγιά τους ΔΕΝ έχουν
  // σημανθεί ως αδέσποτα και μένουν στον κύριο πίνακα εκεί που ανήκουν.
  // Επιπλέον, το `unmatched` ξαναϋπολογίζεται σε κάθε κύκλο: μόλις ο επόμενος
  // συγχρονισμός φέρει την ώρα που λείπει, το δρομολόγιο ταιριάζει και
  // επιστρέφει ΜΟΝΟ ΤΟΥ στο κυρίως πρόγραμμα.
  const trips = all.filter(t=>!t.unmatched)
    .sort((a,b)=>depSortKey(a.scheduled_dep)-depSortKey(b.scheduled_dep));
  const strays = all.filter(t=>t.unmatched)
    .sort((a,b)=>String(a.started_at||"").localeCompare(String(b.started_at||"")));

  renderStrayTable(strays);

  if(!trips.length){
    wrap.innerHTML='<div class="empty-state">Δεν υπάρχουν δεδομένα.</div>'; return;
  }

  const total=trips.length, exec=trips.filter(t=>t.vehicle_no).length;
  const pct=total?Math.round(exec/total*100):0;

  let html=`<div class="summary-bar"><span>${exec}</span> από <span>${total}</span> δρομολόγια εκτελέστηκαν (<span class="${pctClass(pct)}">${pct}%</span>)</div>`;
  html+='<table class="data-table"><thead><tr>'+
    '<th>Πρόγραμμα</th><th>Αναχώρηση</th><th>Λήξη</th><th>Διάρκεια</th><th>Όχημα</th>'+
    '</tr></thead><tbody>';

  trips.forEach(t=>{
    const missed = !t.vehicle_no;           // no bus ran this scheduled slot
    const incomplete = !missed && !t.ended_at;  // bus departed but never finished
    const dev=t.deviation;
    const devTip=dev==null?"":Math.abs(dev)<0.5?"στην ώρα":dev>0?"+"+dev.toFixed(1)+"λεπ":dev.toFixed(1)+"λεπ";
    const vehHtml = missed
      ? `<span class="veh-empty">—</span>`
      : `<span class="veh-no" title="${devTip}">${t.vehicle_no}</span>`;
    const endCell = (missed || incomplete) ? "—" : fmtTime(t.ended_at);
    const durCell = (missed || incomplete) ? "—" : fmtDur(t.started_at, t.ended_at);
    html+=`<tr class="${missed?"missed-row":""}">
      <td class="mono">${(t.scheduled_dep||"—").substring(0,5)}</td>
      <td class="mono">${missed?"—":(t.dep_observed===false
          ? `<span class="est" title="Υπολογισμένη: η αναχώρηση δεν παρατηρήθηκε (εκτίμηση από τη Λήξη)">~${fmtTime(t.started_at)}</span>`
          : fmtTime(t.started_at))}</td>
      <td class="mono">${endCell}</td>
      <td class="mono">${durCell}</td>
      <td>${vehHtml}</td>
    </tr>`;
  });
  wrap.innerHTML=html+'</tbody></table>';
}

// Υπεράριθμα δρομολόγια: εκτελέστηκαν, δεν αντιστοιχούν σε ώρα προγράμματος.
// Δικό τους πλαίσιο, κάτω από το πρόγραμμα, ΕΚΤΟΣ των ποσοστών εκτέλεσης.
function renderStrayTable(strays){
  const box = document.getElementById("stray-table-wrap");
  if(!box) return;
  if(!strays.length){ box.innerHTML=""; return; }

  let html=`<div class="stray-head">
      <div class="stray-title">Εκτός προγράμματος — ${strays.length} ${strays.length===1?"δρομολόγιο":"δρομολόγια"}</div>
      <div class="stray-note">Εκτελέστηκαν αλλά δεν αντιστοιχούν σε δημοσιευμένη ώρα:
        συνήθως υπεράριθμα δρομολόγια, ή ώρα που λείπει ακόμη από το πρόγραμμα.
        Δεν προσμετρώνται στο ποσοστό εκτέλεσης.</div>
    </div>`;
  html+='<table class="data-table"><thead><tr>'+
    '<th>Αναχώρηση</th><th>Λήξη</th><th>Διάρκεια</th><th>Διαδρομή</th><th>Όχημα</th>'+
    '</tr></thead><tbody>';

  strays.forEach(t=>{
    const incomplete = !t.ended_at;
    const cov = t.coverage==null ? "—" : Math.round(t.coverage*100)+"%";
    html+=`<tr>
      <td class="mono">${t.dep_observed===false
          ? `<span class="est" title="Υπολογισμένη: η αναχώρηση δεν παρατηρήθηκε">~${fmtTime(t.started_at)}</span>`
          : fmtTime(t.started_at)}</td>
      <td class="mono">${incomplete?"—":fmtTime(t.ended_at)}</td>
      <td class="mono">${incomplete?"—":fmtDur(t.started_at,t.ended_at)}</td>
      <td class="mono" title="Ποσοστό της διαδρομής που καταγράφηκε">${cov}</td>
      <td><span class="veh-no">${t.vehicle_no||"—"}</span></td>
    </tr>`;
  });
  box.innerHTML=html+'</tbody></table>';
}

// ── pipeline health ────────────────────────────────────────────────────────
function renderHealth(data){
  const list=document.getElementById("health-list");
  const runs=(data&&data.recent_runs)||[];
  if(!runs.length){ list.innerHTML='<div class="empty-state">Καμία εκτέλεση.</div>'; return; }
  list.innerHTML=runs.slice(0,12).map(r=>
    `<div class="health-row">
      <span class="job">${r.job_name}</span>
      <span class="htime">${fmtRel(r.started_at)}</span>
      <span class="detail" title="${(r.detail||"").replace(/"/g,"&quot;")}">${r.detail||""}</span>
      <span class="pill ${r.status||"running"}">${r.status||"?"}</span>
    </div>`
  ).join("");
}

// ── search ─────────────────────────────────────────────────────────────────
document.getElementById("veh-search").addEventListener("input",e=>{
  if(vehicleData) renderVehicles(vehicleData, e.target.value);
});
document.getElementById("veh-export").addEventListener("click", exportVehiclesXlsx);
document.getElementById("veh-export-full").addEventListener("click", exportFullXlsx);
document.getElementById("sched-search").addEventListener("input", e=>{
  filterSchedLines(e.target.value);
});
document.getElementById("sched-search").addEventListener("keydown", e=>{
  if(e.key==="Enter"){ e.preventDefault(); openSchedSearchMatch(e.target.value); }
});
// Mobile virtual keyboards fire "search" on the Go/Search key (not always Enter).
document.getElementById("sched-search").addEventListener("search", e=>{
  openSchedSearchMatch(e.target.value);
});

// ── Αμαξοστάσια / Τύπος Οχήματος ────────────────────────────────────────────
function renderDepots(data){
  const wrap = document.getElementById("depots-wrap");
  const depots = (data && data.depots) ? data.depots : [];
  if(!depots.length){
    wrap.innerHTML='<div class="empty-state">Δεν υπάρχουν δεδομένα οχημάτων για αυτή την ημέρα.</div>';
    return;
  }
  let h='<div class="depot-grid">';
  depots.forEach(d=>{
    h+=`<div class="depot-card">
      <div class="depot-head"><span class="depot-name">${d.depot}</span>
        <span class="depot-total">${d.total} οχήματα</span></div>
      <table class="depot-table">`;
    d.types.forEach(t=>{
      h+=`<tr><td class="depot-count mono">${t.count}</td><td class="depot-type">${t.type}</td></tr>`;
    });
    h+=`</table></div>`;
  });
  h+='</div>';
  wrap.innerHTML=h;
}


// ── init ───────────────────────────────────────────────────────────────────
initDatePicker().catch(err=>{
  document.getElementById("vehicle-table-wrap").innerHTML=
    '<div class="empty-state">Σφάλμα εκκίνησης: '+err.message+'</div>';
});

})();
