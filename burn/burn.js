/* RSR burn dashboard — renders data.json into the page. No dependencies.
   Mount points and classes are all burn-* so this cannot collide with site JS. */

const NS = "http://www.w3.org/2000/svg";
const C = { acid: "#c4f545", orange: "#ff713e", blue: "#92b8ff" };

const fmt = (n, d = 0) =>
  n.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });

const compact = (n) => {
  const a = Math.abs(n);
  if (a >= 1e9) return (n / 1e9).toFixed(a >= 1e10 ? 1 : 2).replace(/\.0+$/, "") + "B";
  if (a >= 1e6) return (n / 1e6).toFixed(a >= 1e7 ? 1 : 2).replace(/\.0+$/, "") + "M";
  if (a >= 1e3) return (n / 1e3).toFixed(0) + "K";
  return String(n);
};

const el = (tag, attrs = {}, text) => {
  const n = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) n.setAttribute(k, v);
  if (text !== undefined) n.textContent = text;
  return n;
};

const short = (h) => (h ? `${h.slice(0, 8)}…${h.slice(-6)}` : "");
const etherscan = (h) => `https://etherscan.io/tx/${h}`;
const day = (s) => (s ? new Date(s + "T00:00:00Z") : null);
const $ = (id) => document.getElementById(id);

/* ------------------------------------------------------------------ KPIs */

function renderKpis(d) {
  const protocolCount = d.burns.filter((b) => b.kind === "protocol").length;
  const treasuryCount = d.burns.filter((b) => b.kind === "treasury").length;
  const cards = [
    { label: "Total RSR burned", value: compact(d.totals.all), note: `${fmt(d.totals.all)} RSR sent to 0x…dEaD`, cls: "" },
    { label: "Protocol burns", value: compact(d.totals.protocol), note: `${protocolCount} executor transfers (market + Safe)`, cls: "acid" },
    { label: "Treasury burns", value: compact(d.totals.treasury), note: `${treasuryCount} gauge settlements at ${d.gauge.multiple}x`, cls: "orange" },
    { label: "Share of total supply", value: `${d.supply.burned_pct_of_total}%`, note: `of ${compact(d.token.total_supply)} RSR, totalSupply() unchanged`, cls: "" },
  ];
  $("burn-kpis").innerHTML = cards
    .map(
      (c) => `<div class="burn-kpi">
        <div class="burn-kpi-label">${c.label}</div>
        <div class="burn-kpi-value ${c.cls}">${c.value}</div>
        <div class="burn-kpi-note">${c.note}</div>
      </div>`
    )
    .join("");
}

/* --------------------------------------------------------------- verdict */

function renderVerdict(d) {
  const p = d.policy;
  const gauge = d.gauge.vote;
  const gap = d.cadence.overdue_days;
  const missing = d.compliance.filter((r) => r.status !== "executed");

  const amountLine =
    p.shortfall <= 1
      ? `<b>Amounts match.</b> The rule required ${fmt(p.expected_treasury_since_start)} RSR in treasury burns. Actual burns total ${fmt(
          p.actual_treasury_since_start
        )} RSR, within ${p.shortfall.toFixed(2)} RSR of exact.`
      : `<b>Amounts are short.</b> The rule required ${fmt(p.expected_treasury_since_start)} RSR in treasury burns since ${d.gauge.policy_start}. Only ${fmt(
          p.actual_treasury_since_start
        )} RSR has settled.`;

  const worst = d.compliance
    .filter((r) => r.days_protocol_to_treasury !== null)
    .sort((a, b) => b.days_protocol_to_treasury - a.days_protocol_to_treasury)[0];

  const timingLine = worst
    ? `<b>Timing does not.</b> The slowest settlement took <b>${worst.days_protocol_to_treasury} days</b> from protocol burn to treasury burn, against a 28 day timelock floor.`
    : "";

  const cadenceLine =
    gap !== null && gap > 0
      ? `<b>The next trigger is overdue.</b> Protocol burns have run on a ${d.cadence.median_gap_days} day median cadence. The last settled on ${d.cadence.last_protocol_burn}, putting the next around ${d.cadence.next_expected}, ${gap} days ago. No new treasury burn is owed until that protocol transfer lands.`
      : "";

  const openLine = missing.length
    ? `<b>${missing.length} implied treasury burn${missing.length > 1 ? "s" : ""} still unsettled.</b>`
    : `<b>No treasury obligation is open.</b>`;

  $("burn-verdict").innerHTML = `
    <h2>Amounts match the gauge. Timing does not.</h2>
    <p>${amountLine} Every post-vote protocol burn has been matched at ${d.gauge.multiple}x (${p.protocol_burns_since_start} in total).</p>
    <p>${timingLine}</p>
    <p>${cadenceLine}</p>
    <p>${openLine} Active gauge: <b>${d.gauge.label}</b>${
      gauge ? `, ratified ${gauge.closed} with ${fmt(gauge.scores[gauge.winner])} RSR in first-choice votes` : ""
    }. Rule: ${d.gauge.rule}.</p>
  `;
}

/* ------------------------------------------------------ cumulative chart */

function renderCumulative(d) {
  const burns = d.burns.filter((b) => b.kind !== "other");
  if (!burns.length) return;
  const W = 1000, H = 340, P = { t: 18, r: 16, b: 34, l: 62 };
  const iw = W - P.l - P.r, ih = H - P.t - P.b;

  const byDate = {};
  burns.forEach((b) => {
    (byDate[b.date] = byDate[b.date] || { protocol: 0, treasury: 0 })[b.kind] += b.amount;
  });
  const dates = Object.keys(byDate).sort();
  let cp = 0, ct = 0;
  const series = dates.map((dt) => {
    cp += byDate[dt].protocol;
    ct += byDate[dt].treasury;
    return { dt, protocol: cp, treasury: ct, total: cp + ct };
  });

  const t0 = day(dates[0]).getTime();
  const t1 = day(dates[dates.length - 1]).getTime();
  const x = (dt) => P.l + (iw * (day(dt).getTime() - t0)) / Math.max(1, t1 - t0);
  const maxY = series[series.length - 1].total;
  const y = (v) => P.t + ih - (ih * v) / (maxY * 1.06);

  const svg = el("svg", { class: "burn-chart", viewBox: `0 0 ${W} ${H}`, role: "img" });

  const defs = el("defs", {});
  const mkGrad = (id, color) => {
    const g = el("linearGradient", { id, x1: 0, y1: 0, x2: 0, y2: 1 });
    g.appendChild(el("stop", { offset: "0%", "stop-color": color, "stop-opacity": 0.32 }));
    g.appendChild(el("stop", { offset: "100%", "stop-color": color, "stop-opacity": 0.02 }));
    return g;
  };
  defs.appendChild(mkGrad("burnGradAcid", C.acid));
  defs.appendChild(mkGrad("burnGradOrange", C.orange));
  svg.appendChild(defs);

  for (let i = 0; i <= 4; i++) {
    const v = (maxY * 1.06 * i) / 4;
    svg.appendChild(el("line", { class: "burn-grid", x1: P.l, x2: W - P.r, y1: y(v), y2: y(v) }));
    svg.appendChild(el("text", { x: P.l - 10, y: y(v) + 3, "text-anchor": "end" }, compact(v)));
  }

  const voteDate = d.gauge.policy_start;
  if (voteDate >= dates[0] && voteDate <= dates[dates.length - 1]) {
    const xv = x(voteDate);
    svg.appendChild(
      el("line", { x1: xv, x2: xv, y1: P.t, y2: P.t + ih, stroke: C.blue, "stroke-width": 1, "stroke-dasharray": "3 4", opacity: 0.75 })
    );
    svg.appendChild(el("text", { x: xv + 7, y: P.t + 12, fill: C.blue }, "High burn ratified"));
  }

  const seriesLine = (key, color, gradId) => {
    const pts = series.map((s) => `${x(s.dt)},${y(s[key])}`).join(" ");
    if (gradId) {
      svg.appendChild(
        el("polygon", {
          points: `${P.l},${y(0)} ${pts} ${x(series[series.length - 1].dt)},${y(0)}`,
          fill: `url(#${gradId})`,
        })
      );
    }
    svg.appendChild(
      el("polyline", {
        points: pts, fill: "none", stroke: color, "stroke-width": 2,
        "stroke-linejoin": "round", "stroke-linecap": "round",
      })
    );
  };
  seriesLine("protocol", C.acid, "burnGradAcid");
  seriesLine("treasury", C.orange, "burnGradOrange");

  const seen = new Set();
  series.forEach((s) => {
    if (s.dt.slice(5, 7) !== "01") return;
    const yr = s.dt.slice(0, 4);
    if (seen.has(yr)) return;
    seen.add(yr);
    svg.appendChild(el("line", { class: "burn-grid", x1: x(s.dt), x2: x(s.dt), y1: P.t, y2: P.t + ih }));
    svg.appendChild(el("text", { x: x(s.dt), y: H - 12, "text-anchor": "middle" }, yr));
  });

  svg.appendChild(el("line", { class: "burn-axis", x1: P.l, x2: W - P.r, y1: P.t + ih, y2: P.t + ih }));
  $("burn-chart-cumulative").appendChild(svg);
}

/* -------------------------------------------------------- monthly chart */

function renderMonthly(d) {
  const burns = d.burns.filter((b) => b.kind !== "other" && b.amount >= 1000);
  const months = {};
  burns.forEach((b) => {
    const m = b.date.slice(0, 7);
    (months[m] = months[m] || { protocol: 0, treasury: 0 })[b.kind] += b.amount;
  });
  const keys = Object.keys(months).sort();
  if (!keys.length) return;

  const W = 1000, H = 300, P = { t: 16, r: 14, b: 46, l: 62 };
  const iw = W - P.l - P.r, ih = H - P.t - P.b;
  const maxY = Math.max(...keys.map((k) => months[k].protocol + months[k].treasury));
  const y = (v) => P.t + ih - (ih * v) / (maxY * 1.1);
  const slot = iw / keys.length;
  const bw = Math.min(16, slot / 3.2);
  const svg = el("svg", { class: "burn-chart", viewBox: `0 0 ${W} ${H}`, role: "img" });

  for (let i = 0; i <= 4; i++) {
    const v = (maxY * 1.1 * i) / 4;
    svg.appendChild(el("line", { class: "burn-grid", x1: P.l, x2: W - P.r, y1: y(v), y2: y(v) }));
    svg.appendChild(el("text", { x: P.l - 10, y: y(v) + 3, "text-anchor": "end" }, compact(v)));
  }

  keys.forEach((k, i) => {
    const cx = P.l + slot * i + slot / 2;
    const p = months[k].protocol, t = months[k].treasury;
    if (p > 0) svg.appendChild(el("rect", { x: cx - bw - 2, y: y(p), width: bw, height: Math.max(1.5, y(0) - y(p)), fill: C.acid }));
    if (t > 0) svg.appendChild(el("rect", { x: cx + 2, y: y(t), width: bw, height: Math.max(1.5, y(0) - y(t)), fill: C.orange }));
    if (i % Math.ceil(keys.length / 12) === 0) {
      svg.appendChild(el("text", { x: cx, y: H - 26, "text-anchor": "middle", transform: `rotate(-38 ${cx} ${H - 26})` }, k.slice(2)));
    }
  });

  svg.appendChild(el("line", { class: "burn-axis", x1: P.l, x2: W - P.r, y1: P.t + ih, y2: P.t + ih }));
  $("burn-chart-monthly").appendChild(svg);
}

/* ------------------------------------------------- decomposition chart */

function renderDecomposition(d) {
  const x = d.decomposition || {};
  const rows = d.burns.filter((b) => b.kind === "protocol" && b.decomposed).sort((a, b) => (a.date < b.date ? -1 : 1));
  if (!rows.length) return;

  const W = 1000, H = 300, P = { t: 16, r: 14, b: 46, l: 62 };
  const iw = W - P.l - P.r, ih = H - P.t - P.b;
  const maxY = Math.max(...rows.map((r) => r.bought + r.safe));
  const y = (v) => P.t + ih - (ih * v) / (maxY * 1.1);
  const slot = iw / rows.length;
  const bw = Math.min(34, slot * 0.56);
  const svg = el("svg", { class: "burn-chart", viewBox: `0 0 ${W} ${H}`, role: "img" });

  for (let i = 0; i <= 4; i++) {
    const v = (maxY * 1.1 * i) / 4;
    svg.appendChild(el("line", { class: "burn-grid", x1: P.l, x2: W - P.r, y1: y(v), y2: y(v) }));
    svg.appendChild(el("text", { x: P.l - 10, y: y(v) + 3, "text-anchor": "end" }, compact(v)));
  }

  rows.forEach((r, i) => {
    const cx = P.l + slot * i + slot / 2;
    const xb = cx - bw / 2;
    const hSafe = y(r.bought) - y(r.bought + r.safe);
    const hBuy = y(0) - y(r.bought);
    if (r.bought > 0) svg.appendChild(el("rect", { x: xb, y: y(r.bought), width: bw, height: Math.max(1.5, hBuy), fill: C.acid }));
    if (r.safe > 0) svg.appendChild(el("rect", { x: xb, y: y(r.bought + r.safe), width: bw, height: Math.max(1.5, hSafe), fill: C.blue }));
    if (r.safe / (r.bought + r.safe) > 0.25) {
      svg.appendChild(el("text", { x: cx, y: y(r.bought + r.safe) - 6, "text-anchor": "middle", fill: C.blue },
        `${Math.round(100 * r.safe / (r.bought + r.safe))}%`));
    }
    svg.appendChild(el("text", { x: cx, y: H - 26, "text-anchor": "middle", transform: `rotate(-38 ${cx} ${H - 26})` }, r.date.slice(2, 7)));
  });

  svg.appendChild(el("line", { class: "burn-axis", x1: P.l, x2: W - P.r, y1: P.t + ih, y2: P.t + ih }));
  $("burn-chart-decomposition").appendChild(svg);

  if (x.safe_share_pct != null) {
    $("burn-decomp-note").textContent =
      `Protocol burns are not purely open-market buybacks. Across the ${x.reconciled_burns} burns reconciled to the wei, ${x.safe_share_pct}% (${compact(x.totals.safe)} of ${compact(x.totals.burned)} RSR) came directly from the treasury Safe rather than market purchases. The market-bought portion spent $${fmt(x.totals.usdc, 0)} in USDC at an average execution price of $${Number(x.avg_buy_price).toFixed(6)} per RSR.`;
  }

  const src = (x.usdc_sources || [])
    .map(
      (s) => `<li><a class="burn-tx" href="https://etherscan.io/address/${s.address}" target="_blank" rel="noopener">${short(s.address)}</a>
        <span class="burn-sub">$${fmt(s.usdc, 0)}</span></li>`
    )
    .join("");
  $("burn-usdc-sources").innerHTML = src ? `<ul class="burn-src-list">${src}</ul>` : "";
}

/* ------------------------------------------------------ revenue chart */

function renderRevenue(d) {
  const r = d.revenue || {};
  const rows = r.monthly || [];
  if (!rows.length) return;

  const W = 1000, H = 300, P = { t: 16, r: 14, b: 46, l: 62 };
  const iw = W - P.l - P.r, ih = H - P.t - P.b;
  const maxY = Math.max(...rows.map((m) => (m.rsr_leg_usd || 0) + (m.usdc_buys || 0)));
  const y = (v) => P.t + ih - (ih * v) / (maxY * 1.12);
  const slot = iw / rows.length;
  const bw = Math.min(13, slot / 3.1);
  const svg = el("svg", { class: "burn-chart", viewBox: `0 0 ${W} ${H}`, role: "img" });

  for (let i = 0; i <= 4; i++) {
    const v = (maxY * 1.12 * i) / 4;
    svg.appendChild(el("line", { class: "burn-grid", x1: P.l, x2: W - P.r, y1: y(v), y2: y(v) }));
    svg.appendChild(el("text", { x: P.l - 10, y: y(v) + 3, "text-anchor": "end" }, "$" + compact(v)));
  }

  rows.forEach((m, i) => {
    const cx = P.l + slot * i + slot / 2;
    const leg = m.rsr_leg_usd || 0, usdc = m.usdc_buys || 0;
    if (leg > 0) svg.appendChild(el("rect", { x: cx - bw - 2, y: y(leg), width: bw, height: Math.max(1.5, y(0) - y(leg)), fill: C.acid }));
    if (usdc > 0) svg.appendChild(el("rect", { x: cx + 2, y: y(usdc), width: bw, height: Math.max(1.5, y(0) - y(usdc)), fill: C.blue }));
    svg.appendChild(el("text", { x: cx, y: H - 26, "text-anchor": "middle", transform: `rotate(-38 ${cx} ${H - 26})` }, m.month.slice(2)));
  });

  svg.appendChild(el("line", { class: "burn-axis", x1: P.l, x2: W - P.r, y1: P.t + ih, y2: P.t + ih }));
  $("burn-chart-revenue").appendChild(svg);

  const dep = r.deprecation || {};
  if (r.leg_drop_usd && dep.monthly_fees_usd != null) {
    $("burn-revenue-note").textContent =
      `Value routed through the RSR burn leg fell from $${fmt(r.leg_avg_usd_pre, 0)} a month (March to June) to $${fmt(r.leg_avg_usd_post, 0)} a month (August to November), a drop of $${fmt(r.leg_drop_usd, 0)} a month. Winding down the four deprecated DTFs accounts for $${fmt(dep.annual_fees_usd, 0)} in annual fees, or $${fmt(dep.monthly_fees_usd, 0)} a month, explaining ${dep.share_of_drop_pct}% of the decline. The rest is unexplained by deprecation.`;
  }
}

/* ------------------------------------------------------ compliance table */

function renderCompliance(d) {
  $("burn-compliance-body").innerHTML = d.compliance
    .map((r) => {
      const status = r.status === "executed" ? "ok" : "missing";
      const label = r.status === "executed" ? "executed" : "outstanding";
      const lag = r.days_protocol_to_treasury !== null ? `${r.days_protocol_to_treasury} d` : "—";
      const delta = r.delta !== null ? (Math.abs(r.delta) < 1 ? "exact" : r.delta.toFixed(2)) : "—";
      const burned =
        r.actual_treasury !== null
          ? `<td class="num">${fmt(r.actual_treasury, 2)}<br><span class="burn-sub">${delta}</span></td>`
          : `<td class="num">—</td>`;
      return `<tr>
        <td class="burn-mono">${r.protocol_date}<br><a class="burn-tx" href="${etherscan(r.protocol_tx)}" target="_blank" rel="noopener">${short(r.protocol_tx)}</a></td>
        <td class="num">${fmt(r.protocol_amount, 2)}</td>
        <td class="num">${fmt(r.expected_treasury, 2)}</td>
        ${burned}
        <td class="num">${lag}</td>
        <td><span class="burn-pill ${status}">${label}</span>${r.treasury_date ? `<br><span class="burn-sub">${r.treasury_date}</span>` : ""}</td>
      </tr>`;
    })
    .join("");

  $("burn-compliance-note").textContent =
    `Effective ${d.gauge.policy_start}, every protocol burn creates a treasury burn obligation of ${d.gauge.multiple}x its size. Each row pairs a post-vote protocol transfer with its matching treasury settlement and measures lag in calendar days against the 28 day timelock floor.`;
}

/* ---------------------------------------------------------------- ledger */

function renderLedger(d) {
  $("burn-ledger-body").innerHTML = [...d.burns]
    .sort((a, b) => (a.ts < b.ts ? 1 : -1))
    .map((b) => {
      const cls = b.kind === "protocol" ? "ok" : b.kind === "treasury" ? "late" : "missing";
      return `<tr>
        <td class="burn-mono">${b.date}</td>
        <td><span class="burn-pill ${cls}">${b.kind}</span></td>
        <td class="num">${fmt(b.amount, 2)}</td>
        <td class="burn-mono">${b.sender_label}</td>
        <td class="burn-mono"><a class="burn-tx" href="${etherscan(b.tx)}" target="_blank" rel="noopener">${short(b.tx)}</a></td>
      </tr>`;
    })
    .join("");
  $("burn-ledger-count").textContent = `${d.burns.length} mainnet transfers to 0x…dEaD, newest first, including dust.`;
}

/* ------------------------------------------------------------------ boot */

fetch("/burn/data.json")
  .then((r) => {
    if (!r.ok) throw new Error(`data.json ${r.status}`);
    return r.json();
  })
  .then((d) => {
    $("burn-generated").textContent = d.generated_at;
    $("burn-supply").textContent = `${compact(d.token.total_supply)} RSR total supply`;
    renderKpis(d);
    renderVerdict(d);
    renderCumulative(d);
    renderMonthly(d);
    renderDecomposition(d);
    renderRevenue(d);
    renderCompliance(d);
    renderLedger(d);
    $("burn-loading").style.display = "none";
  })
  .catch((e) => {
    $("burn-loading").textContent = `Could not load the burn data (${e.message}).`;
  });
