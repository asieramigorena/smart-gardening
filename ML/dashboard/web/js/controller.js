'use strict';
/* Controller tab: runs the irrigation behavior tree on the server (/api/infer) for one bed and hour,
   and shows the decision, the moisture forecast it acted on, the path through the tree and its inputs. */
App.initController = async function initController() {
  const RULES = {
    'refill': 'The 10th percentile drops below θ_refill within the look-ahead and the rain forecast does not cover the dose.',
    'emergency': 'θ is near the wilting point: refill to field capacity whatever the forecast says.',
    'blind dose': 'The probes have been down longer than the outage limit and the water balance says the bed is dry.',
    'rain expected': 'The bed is heading below θ_refill, but the expected rain covers the planned dose.',
    'recently irrigated': 'The last dose is still soaking in, so the probes are not judged yet.',
    'at field capacity': 'θ is at or above field capacity.',
    'sensor fault': 'The probes are unhealthy, so the controller does not act on them.',
    'no need': 'θ stays above θ_refill over the look-ahead.',
    'threshold refill': 'θ is below θ_refill.',
  };
  const st = { opts: null, site: null, bed: null, hour: null, first: null, last: null, seq: 0, timer: 0, data: null };
  const opts = st.opts = await fetch('/api/options').then(async (r) => {
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || r.statusText);
    return body;
  }).catch((err) => { showError(err.message); return null; });
  if (!opts) return;

  const siteKeys = Object.keys(opts.sites).filter((k) => opts.sites[k].available);
  st.site = siteKeys[0];
  fillSelect($('#ctl-site'), siteKeys.map((k) => ({ value: k, label: opts.sites[k].label })), st.site);
  const fillBeds = () => {
    const beds = opts.sites[st.site].beds;
    st.bed = Object.keys(beds)[0];
    fillSelect($('#ctl-bed'), Object.entries(beds).map(([value, b]) => ({ value, label: b.label })), st.bed);
  };
  fillBeds();

  // settings sliders, built from the server's defaults and bounds
  const labels = { refill_fraction: 'Refill fraction λ', lookahead_h: 'Look-ahead, h', min_interval_h: 'Hold after a dose, h',
    emergency_margin: 'Emergency margin above θ_WP', rain_cover_fraction: 'Rain must cover this share of the dose',
    blind_after_h: 'Outage before a blind dose, h', soak_minutes: 'Soak between pulses, min' };
  const host = $('#ctl-settings');
  for (const [key, s] of Object.entries(opts.settings)) {
    const input = el('input', { type: 'range', id: 'ctl-s-' + key, min: s.min, max: s.max, step: s.step, value: s.value });
    const out = el('output', { text: String(s.value) });
    input.addEventListener('input', () => { out.textContent = input.value; schedule(); });
    host.append(el('label', {}, labels[key] || key, el('span', { class: 'row' }, input, out)));
  }
  $('#ctl-reset').addEventListener('click', () => {
    for (const [key, s] of Object.entries(opts.settings)) { const i = $('#ctl-s-' + key); i.value = s.value; i.nextSibling.textContent = String(s.value); }
    schedule();
  });

  $('#ctl-site').addEventListener('change', (e) => { st.site = e.target.value; fillBeds(); st.hour = null; schedule(); });
  $('#ctl-bed').addEventListener('change', (e) => { st.bed = e.target.value; schedule(); });
  $('#ctl-hour').addEventListener('input', (e) => { st.hour = new Date(st.first + (+e.target.value) * 3600e3).toISOString(); $('#ctl-when').textContent = fmtTime(st.hour) + ' …'; schedule(); });
  $$('#ctl-step button').forEach((b) => b.addEventListener('click', () => {
    if (b.dataset.h === 'latest' || !st.data) st.hour = null;
    else st.hour = new Date(Date.parse(st.data.time) + (+b.dataset.h) * 3600e3).toISOString();
    schedule(0);
  }));
  $('#ctl-theta-on').addEventListener('change', (e) => { $('#ctl-theta').disabled = !e.target.checked; schedule(); });
  $('#ctl-theta').addEventListener('input', (e) => { $('#ctl-theta-out').textContent = (+e.target.value).toFixed(3); schedule(); });
  $('#ctl-since').addEventListener('input', () => schedule());
  $('#ctl-fault').addEventListener('change', (e) => { $('#ctl-outage').disabled = !e.target.checked; schedule(); });
  $('#ctl-outage').addEventListener('input', () => schedule());

  function query() {
    const q = new URLSearchParams({ site: st.site, bed: st.bed, time: st.hour || 'latest' });
    if ($('#ctl-theta-on').checked) q.set('theta', $('#ctl-theta').value);
    if ($('#ctl-since').value !== '') q.set('hours_since_irrigation', $('#ctl-since').value);
    if ($('#ctl-fault').checked) { q.set('fault', '1'); q.set('outage_hours', $('#ctl-outage').value || '72'); }
    for (const key of Object.keys(opts.settings)) q.set(key, $('#ctl-s-' + key).value);
    return q;
  }
  function schedule(delay = 160) { clearTimeout(st.timer); st.timer = setTimeout(run, delay); }

  async function run() {
    const seq = ++st.seq;
    let body;
    try {
      const r = await fetch('/api/infer?' + query());
      body = await r.json();
      if (!r.ok) throw new Error(body.error || r.statusText);
    } catch (err) { if (seq === st.seq) showError(err.message); return; }
    if (seq !== st.seq) return;   // a newer request is on its way
    st.data = body;
    render(body);
  }

  function render(d) {
    st.first = Date.parse(d.range.first); st.last = Date.parse(d.range.last);
    const slider = $('#ctl-hour');
    slider.max = Math.round((st.last - st.first) / 3600e3);
    slider.value = Math.round((Date.parse(d.time) - st.first) / 3600e3);
    $('#ctl-when').textContent = `${fmtTime(d.time)}\n${d.limits.stage} stage, day ${Math.max(d.limits.day, 0).toFixed(0)} of the season`;
    const z = d.zone;
    $('#ctl-source').textContent = `θ from ${z.moisture_source}. ${z.plant} on ${z.soil.toLowerCase()}, ${z.area_m2} m², ${z.method.replace('_', ' ')} ${z.flow_l_h} L/h${z.hypothetical_valve ? ' (hypothetical: the station has no valve)' : ''}.`;
    if (!$('#ctl-theta-on').checked && ok(d.observation.measured_theta)) {
      $('#ctl-theta').value = d.observation.measured_theta; $('#ctl-theta-out').textContent = d.observation.measured_theta.toFixed(3);
    }
    verdict(d); chart(d); tree(d); inputs(d);
  }

  function verdict(d) {
    const dec = d.decision, base = d.baseline, box = $('#ctl-verdict');
    const mins = (s) => { const m = Math.round(s / 60); return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`; };
    const head = dec.irrigate ? `Irrigate ${mins(dec.valve_s)}` : 'Hold';
    const sub = dec.irrigate ? `${fmt(dec.litres, 1)} L · ${dec.pulses.length} pulse${dec.pulses.length > 1 ? 's' : ''} · sent as ${dec.commands.length} command${dec.commands.length > 1 ? 's' : ''} of ≤ 15 min` : 'valve stays closed';
    const pulses = dec.pulses.map((p, i) => el('li', { text: `pulse ${i + 1}: starts +${mins(p.start_s)}, runs ${mins(p.duration_s)}` }));
    const baseText = base.irrigate ? `would irrigate ${mins(base.valve_s)} (${base.rule})` : `would hold (${base.rule})`;
    box.replaceChildren(
      el('div', { class: 'ctl-rule ' + (dec.irrigate ? 'go' : dec.rule === 'sensor fault' ? 'bad' : 'hold'), text: dec.rule }),
      el('div', { class: 'ctl-head', text: head }),
      el('div', { class: 'muted', text: sub }),
      el('p', { class: 'ctl-why', text: RULES[dec.rule] || '' }),
      pulses.length ? el('ul', { class: 'ctl-pulses' }, ...pulses) : null,
      el('div', { class: 'ctl-base' }, el('span', { class: 'muted', text: 'Threshold baseline ' }), baseText),
      d.zone.hypothetical_valve ? el('p', { class: 'hint', text: 'Darrington is unirrigated grassland: its summer θ sits far below θ_refill, so the tree often answers emergency there.' }) : null,
    );
  }

  function chart(d) {
    const host = $('#ctl-plot'), W = host.clientWidth || 600, H = 380, m = { l: 48, r: 16, t: 34, b: 28 };
    const L = d.limits, c = d.context, t0 = Date.parse(d.time);
    const past = c.past_times.map((s, i) => ({ t: Date.parse(s), v: c.past_theta[i] }));
    const after = c.observed_theta_after.map((v, i) => ({ t: t0 + (i + 1) * 3600e3, v }));
    const now = d.observation.theta_rz;
    const preds = Object.entries(d.predictions).map(([h, p]) => ({ t: t0 + h * 3600e3, ...p })).sort((a, b) => a.t - b.t);
    const vals = [...past, ...after].map((p) => p.v).filter(ok).concat(preds.flatMap((p) => [p.q10, p.q50]), [L.theta_fc, L.floor, ok(now) ? now : L.theta_fc]);
    const x = d3.scaleTime().domain([t0 - 96 * 3600e3, t0 + 72 * 3600e3]).range([m.l, W - m.r]);
    const y = d3.scaleLinear().domain([Math.min(...vals) - 0.015, Math.max(...vals) + 0.015]).nice().range([H - m.b, m.t + 26]);
    const rainMax = Math.max(1, ...c.past_rain.filter(ok), ...c.fc_rain.filter(ok));
    const r = d3.scaleLinear().domain([0, rainMax]).range([0, 24]);
    const svg = d3.create('svg').attr('width', W).attr('height', H);
    svg.append('g').attr('class', 'axis gridline').attr('transform', `translate(${m.l},0)`).call(d3.axisLeft(y).ticks(6).tickSize(-(W - m.l - m.r)).tickFormat(d3.format('.2f')));
    svg.append('g').attr('class', 'axis').attr('transform', `translate(0,${H - m.b})`).call(d3.axisBottom(x).ticks(W < 560 ? 4 : 8));
    const band = svg.append('g');
    band.append('rect').attr('x', m.l).attr('width', W - m.l - m.r).attr('y', y(L.theta_fc)).attr('height', Math.max(0, y(L.theta_refill) - y(L.theta_fc))).attr('fill', 'rgba(79,209,197,.10)');
    const hline = (v, colour, dash, text) => {
      band.append('line').attr('x1', m.l).attr('x2', W - m.r).attr('y1', y(v)).attr('y2', y(v)).attr('stroke', colour).attr('stroke-dasharray', dash);
      band.append('text').attr('class', 'lbl').attr('x', W - m.r - 4).attr('y', y(v) - 4).attr('text-anchor', 'end').attr('fill', colour).text(text);
    };
    hline(L.theta_fc, '#4fd1c5', '2 3', 'θ_FC');
    hline(L.theta_refill, '#4fd1c5', '6 3', 'θ_refill');
    hline(L.floor, '#fc8181', '4 4', 'safety floor θ_WP + 0.02');
    // rain: observed before now, forecast as issued after, hanging from the top
    const bars = svg.append('g');
    c.past_rain.forEach((v, i) => { if (v > 0.05) bars.append('rect').attr('x', x(past[i].t) - 1).attr('width', 2).attr('y', m.t - 8).attr('height', r(v)).attr('fill', '#63b3ed'); });
    c.fc_rain.forEach((v, i) => { if (v > 0.05) bars.append('rect').attr('x', x(t0 + (i + 1) * 3600e3) - 1).attr('width', 2).attr('y', m.t - 8).attr('height', r(v)).attr('fill', 'rgba(99,179,237,.45)'); });
    bars.append('text').attr('class', 'lbl').attr('x', m.l).attr('y', m.t - 12).text(`rain, max ${fmt(rainMax, 1)} mm/h (forecast as issued after now)`);
    const line = d3.line().defined((p) => ok(p.v)).x((p) => x(p.t)).y((p) => y(p.v));
    svg.append('path').datum(after).attr('d', line).attr('fill', 'none').attr('stroke', '#a0aec0').attr('stroke-dasharray', '2 3').attr('stroke-width', 1.2);
    svg.append('path').datum(past).attr('d', line).attr('fill', 'none').attr('stroke', '#4fd1c5').attr('stroke-width', 2);
    svg.append('line').attr('x1', x(t0)).attr('x2', x(t0)).attr('y1', m.t - 8).attr('y2', H - m.b).attr('stroke', '#d9e2ec').attr('stroke-opacity', 0.5);
    svg.append('text').attr('class', 'lbl').attr('x', x(t0) + 4).attr('y', H - m.b - 6).text('decision');
    if (ok(now) && preds.length) {
      for (const [key, colour] of [['q50', '#f6ad55'], ['q10', '#fc8181']]) {
        const pts = [{ t: t0, v: now }, ...preds.map((p) => ({ t: p.t, v: p[key] }))];
        svg.append('path').datum(pts).attr('d', line).attr('fill', 'none').attr('stroke', colour).attr('stroke-width', 1.8);
        svg.append('g').selectAll('circle').data(pts.slice(1)).join('circle').attr('cx', (p) => x(p.t)).attr('cy', (p) => y(p.v)).attr('r', 3.5).attr('fill', colour);
      }
    }
    if (ok(now)) svg.append('circle').attr('cx', x(t0)).attr('cy', y(now)).attr('r', 5).attr('fill', '#4fd1c5').attr('stroke', '#0a0e13').attr('stroke-width', 2);
    host.replaceChildren(svg.node());
    $('#ctl-keys').innerHTML = [['#4fd1c5', 'θ root zone (measured)'], ['#f6ad55', 'median forecast'], ['#fc8181', '10th percentile (acts on this)'],
      ['#a0aec0', 'what θ actually did next'], ['rgba(79,209,197,.35)', 'target band']].map(([c2, t]) => `<span><i style="background:${c2}"></i>${t}</span>`).join('');
  }

  function tree(d) {
    const status = new Map(d.decision.trace.map(([name, s]) => [name, s]));
    const node = (n) => {
      const s = status.get(n.name), glyph = { selector: '?', sequence: '→' }[n.kind] || '';
      const row = el('div', { class: `nd ${n.kind}${s ? ' ' + s : ''}` }, el('em', { text: glyph }), n.name);
      return el('li', {}, row, n.children ? el('ul', {}, ...n.children.map(node)) : null);
    };
    $('#ctl-tree').replaceChildren(el('ul', {}, node(d.tree)));
  }

  function inputs(d) {
    const o = d.observation, L = d.limits;
    const rows = [
      ['θ root zone', ok(o.theta_rz) ? o.theta_rz.toFixed(3) + (o.theta_overridden ? ' (override)' : '') : 'none (probes down)'],
      ['θ_refill · θ_FC · θ_WP', `${L.theta_refill.toFixed(3)} · ${L.theta_fc.toFixed(3)} · ${L.theta_wp.toFixed(3)}`],
      ['Root depth · Kc', `${L.root_depth_m.toFixed(2)} m · ${L.kc.toFixed(2)}`],
      ['RAW · TAW', `${fmt(L.raw_mm, 1)} · ${fmt(L.taw_mm, 1)} mm`],
      ['Probe flags', Object.entries(o.probe_flags).map(([k, v]) => `${k} ${v ? 'flag ' + v : 'ok'}`).join(', ')],
      ['Δθ over the last hour', ok(o.theta_change_1h) ? (o.theta_change_1h >= 0 ? '+' : '') + o.theta_change_1h.toFixed(4) : '–'],
      ...Object.entries(d.predictions).map(([h, p]) => [`Forecast +${h} h (q10 · q50)`, `${p.q10.toFixed(3)} · ${p.q50.toFixed(3)}`]),
      ['Rain next 24 h', `${fmt(o.rain_next_24h_mm, 1)} mm${ok(o.rain_prob_max_24h) ? ` · max ${o.rain_prob_max_24h.toFixed(0)} %` : ' · no probability archived'}`],
      ['ETc next 24 h', `${fmt(o.etc_next_24h_mm, 1)} mm`],
      ['Planned dose (λ · deficit)', ok(o.planned_dose_mm) ? `${fmt(o.planned_dose_mm, 1)} mm` : '–'],
      ['Since the valve opened', o.hours_since_irrigation === null ? 'never' : `${o.hours_since_irrigation} h`],
      ['Blind deficit', ok(o.blind_deficit_mm) ? `${fmt(o.blind_deficit_mm, 1)} mm after ${o.hours_since_good_reading} h` : '–'],
    ];
    $('#ctl-inputs').replaceChildren(...rows.map(([k, v]) => el('tr', {}, el('td', { text: k }), el('td', { class: 'val', text: v }))));
  }

  function fmtTime(iso) {
    return new Date(iso).toLocaleString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC' }) + ' UTC';
  }
  function showError(message) {
    $('#ctl-verdict').replaceChildren(el('div', { class: 'ctl-rule bad', text: 'error' }), el('p', { class: 'ctl-why', text: message }));
  }

  App.hooks.controllerShown = () => { if (st.data) chart(st.data); };
  window.addEventListener('resize', () => { if (st.data && $('#tab-ctl').classList.contains('on')) chart(st.data); });
  schedule(0);
};
