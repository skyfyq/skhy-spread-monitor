(() => {
  const WS_URL =
    "wss://fstream.binance.com/market/stream?streams=skhyusdt@miniTicker/skhynixusdt@miniTicker";
  const RANGE_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "24h": 24 * 60 * 60 * 1000,
    "7d": 7 * 24 * 60 * 60 * 1000,
  };
  const LIVE_GAP_MS = {
    "15m": 2000,
    "1h": 5000,
    "4h": 15000,
    "24h": 60000,
    "7d": 5 * 60 * 1000,
  };

  const el = {
    skhy: document.getElementById("skhy"),
    tenSkhy: document.getElementById("tenSkhy"),
    skhynix: document.getElementById("skhynix"),
    premium: document.getElementById("premium"),
    spreadAbs: document.getElementById("spreadAbs"),
    statusDot: document.getElementById("statusDot"),
    statusText: document.getElementById("statusText"),
    updatedAt: document.getElementById("updatedAt"),
    alertThreshold: document.getElementById("alertThreshold"),
    alertSound: document.getElementById("alertSound"),
    alertHint: document.getElementById("alertHint"),
    chart: document.getElementById("chart"),
    tooltip: document.getElementById("chartTooltip"),
    chartMeta: document.getElementById("chartMeta"),
    emailAlertStatus: document.getElementById("emailAlertStatus"),
    emailRuleUp: document.getElementById("emailRuleUp"),
    emailRuleMid: document.getElementById("emailRuleMid"),
    emailRuleDown: document.getElementById("emailRuleDown"),
    emailRuleMidDesc: document.getElementById("emailRuleMidDesc"),
  };

  const state = {
    skhy: null,
    skhynix: null,
    history: [],
    range: "7d",
    ws: null,
    reconnectTimer: null,
    alertLatched: false,
    lastPushAt: 0,
    hoverIndex: -1,
    layout: null,
  };

  const fmt = (n, digits = 2) =>
    n == null || Number.isNaN(n)
      ? "—"
      : n.toLocaleString("en-US", {
          minimumFractionDigits: digits,
          maximumFractionDigits: digits,
        });

  const fmtPct = (n) =>
    n == null || Number.isNaN(n)
      ? "—"
      : `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;

  const fmtTime = (ts, withDate = false) => {
    const d = new Date(ts);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    if (!withDate) return `${hh}:${mm}`;
    const mo = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${mo}-${day} ${hh}:${mm}`;
  };

  function setStatus(kind, text) {
    el.statusDot.className = `dot ${kind}`;
    el.statusText.textContent = text;
  }

  function compute() {
    if (state.skhy == null || state.skhynix == null) return null;
    const ten = state.skhy * 10;
    const spread = state.skhynix - ten;
    const premium = (ten / state.skhynix - 1) * 100;
    return { ten, spread, premium };
  }

  function trimHistory(now = Date.now()) {
    const windowMs = RANGE_MS[state.range] || RANGE_MS["7d"];
    const cut = now - windowMs;
    while (state.history.length && state.history[0].t < cut) {
      state.history.shift();
    }
  }

  function pushHistory(point, force = false) {
    const now = point.t;
    const gap = LIVE_GAP_MS[state.range] || 5000;
    if (!force && now - state.lastPushAt < gap) return;
    state.lastPushAt = now;
    const last = state.history[state.history.length - 1];
    if (last && Math.abs(last.t - point.t) < 500) {
      state.history[state.history.length - 1] = point;
    } else {
      state.history.push(point);
    }
    trimHistory(now);
  }

  function renderQuotes() {
    const c = compute();
    el.skhy.textContent = fmt(state.skhy);
    el.tenSkhy.textContent = c ? fmt(c.ten) : "—";
    el.skhynix.textContent = fmt(state.skhynix);
    if (!c) return null;

    el.premium.textContent = fmtPct(c.premium);
    el.premium.classList.toggle("hot", c.premium >= 0);
    el.premium.classList.toggle("cold", c.premium < 0);
    el.spreadAbs.textContent = `差价 ${fmt(c.spread)} USDT（SKHYNIX − 10×SKHY）`;
    el.updatedAt.textContent = `更新 ${fmtTime(Date.now())}`;
    checkAlert(c.premium);
    return c;
  }

  function render() {
    const c = renderQuotes();
    if (!c) return;
    pushHistory({
      t: Date.now(),
      premium: c.premium,
      skhy: state.skhy,
      skhynix: state.skhynix,
      spread: c.spread,
    });
    drawChart();
  }

  function checkAlert(premium) {
    const threshold = Number(el.alertThreshold.value) || 0;
    const triggered = Math.abs(premium) >= threshold;
    if (triggered) {
      el.alertHint.textContent = `告警：|溢价| ${Math.abs(premium).toFixed(2)}% ≥ ${threshold}%`;
      el.alertHint.classList.add("alert");
      if (!state.alertLatched && el.alertSound.checked) beep();
      state.alertLatched = true;
    } else {
      el.alertHint.textContent = "未触发告警";
      el.alertHint.classList.remove("alert");
      state.alertLatched = false;
    }
  }

  function beep() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "square";
      osc.frequency.value = 880;
      gain.gain.value = 0.04;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      setTimeout(() => {
        osc.stop();
        ctx.close();
      }, 180);
    } catch (_) {
      /* ignore */
    }
  }

  const AXIS_FONT = "11px IBM Plex Mono, ui-monospace, monospace";
  const MINUTE_MS = 60_000;
  const HOUR_MS = 60 * MINUTE_MS;
  const DAY_MS = 24 * HOUR_MS;
  // Steps stop at a week. The previous list ended at 6h, so the 1-week view
  // still drew a label every few hours and the text collided.
  const AXIS_STEPS = [
    MINUTE_MS,
    2 * MINUTE_MS,
    5 * MINUTE_MS,
    10 * MINUTE_MS,
    15 * MINUTE_MS,
    30 * MINUTE_MS,
    HOUR_MS,
    2 * HOUR_MS,
    3 * HOUR_MS,
    4 * HOUR_MS,
    6 * HOUR_MS,
    8 * HOUR_MS,
    12 * HOUR_MS,
    DAY_MS,
    2 * DAY_MS,
    3 * DAY_MS,
    7 * DAY_MS,
  ];
  const AXIS_LABEL_GAP = 12;

  function localOffsetMs(ts) {
    return -new Date(ts).getTimezoneOffset() * MINUTE_MS;
  }

  function formatAxisTick(ts, kind) {
    const d = new Date(ts);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    if (kind === "time") return `${hh}:${mm}`;
    const mo = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    if (kind === "date") return `${mo}-${day}`;
    return `${mo}-${day} ${hh}:${mm}`;
  }

  function axisKinds(step, span) {
    if (step >= DAY_MS) return ["date"];
    if (span >= 18 * HOUR_MS) return ["datetime", "time"];
    return ["time"];
  }

  function generateTimeTicks(t0, t1, step) {
    const span = Math.max(t1 - t0, 1);
    const offset = localOffsetMs(t0 + span / 2);
    // Multi-day steps start at the next local midnight, then advance by
    // calendar days. Anchoring them to the epoch skips the ends of the week.
    const dayAligned = step >= DAY_MS && step % DAY_MS === 0;
    const alignStep = dayAligned ? DAY_MS : step;
    let t = Math.ceil((t0 + offset) / alignStep) * alignStep - offset;
    if (t < t0) t += alignStep;
    const ticks = [];
    const limit = Math.ceil(span / step) + 3;
    for (let i = 0; i < limit && t <= t1; i += 1) {
      ticks.push(t);
      if (!dayAligned) {
        t += step;
        continue;
      }
      const next = new Date(t);
      next.setDate(next.getDate() + step / DAY_MS);
      t = next.getTime();
    }
    return ticks;
  }

  function placeAxisLabels(ticks, kind, xAt, canvasW, ctx) {
    ctx.font = AXIS_FONT;
    const placed = [];
    for (const t of ticks) {
      const text = formatAxisTick(t, kind);
      const width = ctx.measureText(text).width;
      const anchor = xAt(t);
      const half = width / 2;
      const minX = half + 3;
      const maxX = canvasW - half - 3;
      if (minX > maxX) continue;
      let x = anchor;
      if (x < minX) x = minX;
      if (x > maxX) x = maxX;
      if (Math.abs(x - anchor) > Math.max(14, half * 0.75)) continue;
      const left = x - half;
      const prev = placed[placed.length - 1];
      if (prev && left < prev.right + AXIS_LABEL_GAP) continue;
      placed.push({ t, text, x, right: x + half });
    }
    return placed;
  }

  function formatRank(kind, span) {
    if (span >= 2 * DAY_MS) {
      if (kind === "date") return 0;
      if (kind === "datetime") return 1;
      return 2;
    }
    if (span >= 18 * HOUR_MS) {
      if (kind === "datetime") return 0;
      if (kind === "time") return 1;
      return 2;
    }
    return kind === "time" ? 0 : 1;
  }

  function axisScore(candidate, span) {
    const count = candidate.count;
    const inBand = count >= 3 && count <= 8;
    let score = inBand ? 1000 : 0;
    score += Math.min(count, 8) * 10;
    if (!inBand && count > 8) score -= (count - 8) * 15;
    if (count < 3) score -= (3 - count) * 30;
    // A date (or date+time) label is worth about two extra ticks, as long as
    // the axis still has at least four labels. That keeps 24h/1-week readable
    // without dropping a wide chart down to two stamps.
    if (inBand && count >= 4) score += (2 - formatRank(candidate.kind, span)) * 25;
    return score;
  }

  function axisBetter(a, b, span) {
    const scoreA = axisScore(a, span);
    const scoreB = axisScore(b, span);
    if (scoreA !== scoreB) return scoreA > scoreB;
    if (a.count !== b.count) return a.count > b.count;
    return a.step < b.step;
  }

  function chooseTimeAxis(t0, t1, canvasW, ctx, xAt) {
    const span = Math.max(t1 - t0, 1);
    if (span < MINUTE_MS) {
      const kind = "time";
      const ticks = t1 > t0 ? [t0, t1] : [t0];
      const placed = placeAxisLabels(ticks, kind, xAt, canvasW, ctx);
      return { step: span, kind, ticks, placed };
    }

    let best = null;
    for (const step of AXIS_STEPS) {
      if (step > span) continue;
      for (const kind of axisKinds(step, span)) {
        const ticks = generateTimeTicks(t0, t1, step);
        if (ticks.length < 2) continue;
        const placed = placeAxisLabels(ticks, kind, xAt, canvasW, ctx);
        if (placed.length !== ticks.length) continue;
        const candidate = { step, kind, ticks, placed, count: ticks.length };
        if (!best || axisBetter(candidate, best, span)) best = candidate;
      }
    }
    if (best) return best;

    for (let i = AXIS_STEPS.length - 1; i >= 0; i -= 1) {
      const step = AXIS_STEPS[i];
      const kind = axisKinds(Math.min(step, span), span)[0];
      const ticks = generateTimeTicks(t0, t1, step);
      if (ticks.length < 2) continue;
      const placed = placeAxisLabels(ticks, kind, xAt, canvasW, ctx);
      if (placed.length >= 2) return { step, kind, ticks, placed };
    }

    const kind = span >= 18 * HOUR_MS ? "datetime" : "time";
    const ticks = [t0, t1];
    return {
      step: span,
      kind,
      ticks,
      placed: placeAxisLabels(ticks, kind, xAt, canvasW, ctx),
    };
  }

  function drawChart() {
    const canvas = el.chart;
    const dpr = window.devicePixelRatio || 1;
    const cssW = canvas.clientWidth || 960;
    const cssH = 320;
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const w = cssW;
    const h = cssH;
    const pad = { t: 18, r: 18, b: 42, l: 54 };
    const plotW = w - pad.l - pad.r;
    const plotH = h - pad.t - pad.b;

    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#f7fafc";
    ctx.fillRect(0, 0, w, h);

    const pts = state.history;
    if (pts.length < 2) {
      state.layout = null;
      ctx.fillStyle = "#5f7385";
      ctx.font = "12px IBM Plex Mono, monospace";
      ctx.textAlign = "left";
      ctx.fillText("加载历史行情中…", pad.l, h / 2);
      return;
    }

    const t0 = pts[0].t;
    const t1 = pts[pts.length - 1].t;
    const tSpan = Math.max(t1 - t0, 1);

    let min = Math.min(...pts.map((p) => p.premium));
    let max = Math.max(...pts.map((p) => p.premium));
    if (min === max) {
      min -= 0.5;
      max += 0.5;
    }
    const padY = (max - min) * 0.12 || 0.2;
    min -= padY;
    max += padY;
    const ySpan = max - min;

    const xAt = (t) => pad.l + ((t - t0) / tSpan) * plotW;
    const yAt = (v) => pad.t + ((max - v) / ySpan) * plotH;

    state.layout = { pad, plotW, plotH, t0, t1, tSpan, min, max, ySpan, xAt, yAt, w, h };

    // Y grid + labels
    ctx.strokeStyle = "rgba(15,26,36,0.08)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const y = pad.t + (plotH * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(w - pad.r, y);
      ctx.stroke();
      const val = max - (ySpan * i) / 4;
      ctx.fillStyle = "#5f7385";
      ctx.font = "11px IBM Plex Mono, monospace";
      ctx.textAlign = "right";
      ctx.fillText(`${val.toFixed(2)}%`, pad.l - 8, y + 4);
    }

    // X time grid + labels. Step and format follow the span and the width
    // so a week of points does not stamp a timestamp on every few hours.
    const showDate =
      state.range === "24h" || state.range === "7d" || tSpan > 6 * 60 * 60 * 1000;
    const axis = chooseTimeAxis(t0, t1, w, ctx, xAt);
    ctx.textAlign = "center";
    ctx.font = AXIS_FONT;
    axis.placed.forEach((lab) => {
      const x = xAt(lab.t);
      ctx.strokeStyle = "rgba(15,26,36,0.06)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, pad.t);
      ctx.lineTo(x, pad.t + plotH);
      ctx.stroke();
      ctx.fillStyle = "#5f7385";
      ctx.fillText(lab.text, lab.x, pad.t + plotH + 22);
    });

    // Axis baseline
    ctx.strokeStyle = "rgba(15,26,36,0.22)";
    ctx.beginPath();
    ctx.moveTo(pad.l, pad.t + plotH);
    ctx.lineTo(w - pad.r, pad.t + plotH);
    ctx.stroke();

    // Area + line by time
    const grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + plotH);
    grad.addColorStop(0, "rgba(13,143,122,0.28)");
    grad.addColorStop(1, "rgba(13,143,122,0.02)");

    ctx.beginPath();
    pts.forEach((p, i) => {
      const x = xAt(p.t);
      const y = yAt(p.premium);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.lineTo(xAt(pts[pts.length - 1].t), pad.t + plotH);
    ctx.lineTo(xAt(pts[0].t), pad.t + plotH);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    pts.forEach((p, i) => {
      const x = xAt(p.t);
      const y = yAt(p.premium);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#0d8f7a";
    ctx.lineWidth = 2;
    ctx.stroke();

    const last = pts[pts.length - 1];
    ctx.beginPath();
    ctx.arc(xAt(last.t), yAt(last.premium), 3.5, 0, Math.PI * 2);
    ctx.fillStyle = "#0f1a24";
    ctx.fill();

    // Hover marker
    if (state.hoverIndex >= 0 && state.hoverIndex < pts.length) {
      const hp = pts[state.hoverIndex];
      const hx = xAt(hp.t);
      const hy = yAt(hp.premium);
      ctx.strokeStyle = "rgba(15,26,36,0.35)";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, pad.t);
      ctx.lineTo(hx, pad.t + plotH);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.beginPath();
      ctx.arc(hx, hy, 4.5, 0, Math.PI * 2);
      ctx.fillStyle = "#c45c1a";
      ctx.fill();
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }

    const firstLabel = fmtTime(t0, showDate);
    const lastLabel = fmtTime(t1, showDate);
    el.chartMeta.textContent = `X 轴：时间（${firstLabel} → ${lastLabel}） · Y 轴：ADR 溢价% · ${pts.length} 点`;
  }

  function nearestIndex(ts) {
    const pts = state.history;
    if (!pts.length) return -1;
    let best = 0;
    let bestDist = Math.abs(pts[0].t - ts);
    for (let i = 1; i < pts.length; i++) {
      const d = Math.abs(pts[i].t - ts);
      if (d < bestDist) {
        best = i;
        bestDist = d;
      }
    }
    return best;
  }

  function onChartMove(ev) {
    if (!state.layout || state.history.length < 2) return;
    const rect = el.chart.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const { pad, plotW, t0, tSpan, xAt } = state.layout;
    if (x < pad.l || x > pad.l + plotW) {
      hideTooltip();
      return;
    }
    const t = t0 + ((x - pad.l) / plotW) * tSpan;
    const idx = nearestIndex(t);
    state.hoverIndex = idx;
    const p = state.history[idx];
    const showDate = state.range === "24h" || state.range === "7d";
    el.tooltip.hidden = false;
    el.tooltip.innerHTML = `<div>${fmtTime(p.t, showDate)}</div><strong>${fmtPct(p.premium)}</strong>`;
    const tipX = Math.min(Math.max(xAt(p.t), 60), rect.width - 60);
    el.tooltip.style.left = `${tipX}px`;
    el.tooltip.style.top = `${state.layout.yAt(p.premium)}px`;
    drawChart();
  }

  function hideTooltip() {
    if (state.hoverIndex === -1 && el.tooltip.hidden) return;
    state.hoverIndex = -1;
    el.tooltip.hidden = true;
    drawChart();
  }

  function onTicker(symbol, price) {
    if (symbol === "SKHYUSDT") state.skhy = price;
    if (symbol === "SKHYNIXUSDT") state.skhynix = price;
    render();
  }

  function connect() {
    if (state.ws) {
      try {
        state.ws.close();
      } catch (_) {
        /* ignore */
      }
    }

    setStatus("", "连接中…");
    const ws = new WebSocket(WS_URL);
    state.ws = ws;

    ws.onopen = () => setStatus("live", "WebSocket 实时");
    ws.onclose = () => {
      setStatus("err", "WS 断开 · REST 兜底中");
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = setTimeout(connect, 2000);
    };
    ws.onerror = () => setStatus("err", "WS 异常 · REST 兜底中");
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        const payload = msg.data || msg;
        const symbol = payload.s;
        const price = Number(payload.c);
        if (symbol && Number.isFinite(price)) {
          onTicker(symbol, price);
          setStatus("live", "WebSocket 实时");
        }
      } catch (_) {
        /* ignore malformed */
      }
    };
  }

  async function seedFromRest() {
    try {
      const res = await fetch("/api/prices", { cache: "no-store" });
      if (!res.ok) return false;
      const data = await res.json();
      if (data.skhy != null) state.skhy = Number(data.skhy);
      if (data.skhynix != null) state.skhynix = Number(data.skhynix);
      const c = renderQuotes();
      if (c) {
        pushHistory(
          {
            t: Date.now(),
            premium: c.premium,
            skhy: state.skhy,
            skhynix: state.skhynix,
            spread: c.spread,
          },
          true
        );
        drawChart();
      }
      return state.skhy != null && state.skhynix != null;
    } catch (_) {
      return false;
    }
  }

  async function loadHistory(range) {
    state.range = range;
    document.querySelectorAll(".range-btn").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.range === range);
    });
    try {
      const res = await fetch(`/api/history?range=${encodeURIComponent(range)}`, {
        cache: "no-store",
      });
      if (!res.ok) throw new Error("history failed");
      const data = await res.json();
      state.history = (data.points || []).map((p) => ({
        t: Number(p.t),
        premium: Number(p.premium),
        skhy: Number(p.skhy),
        skhynix: Number(p.skhynix),
        spread: Number(p.spread),
      }));
      if (state.history.length) {
        state.lastPushAt = state.history[state.history.length - 1].t;
      }
      hideTooltip();
      drawChart();
      return true;
    } catch (_) {
      el.chartMeta.textContent = "历史行情加载失败，将仅显示实时点";
      return false;
    }
  }

  function alertStep(stepPercent) {
    const step = Number(stepPercent);
    return Number.isFinite(step) && step > 0 ? step : 2;
  }

  function premiumBracket(prem, stepPercent) {
    if (prem == null || Number.isNaN(prem)) return null;
    const span = alertStep(stepPercent);
    const units = prem / span;
    const nearest = Math.round(units);
    if (Math.abs(prem - nearest * span) <= 1e-6) {
      const level = nearest * span;
      return { lower: level, upper: level };
    }
    const lower = Math.floor(units) * span;
    return { lower, upper: lower + span };
  }

  function formatLevel(level) {
    return String(Math.round(level));
  }

  async function refreshEmailStatus() {
    if (!el.emailAlertStatus) return;
    try {
      const res = await fetch("/api/alert-status", { cache: "no-store" });
      if (!res.ok) throw new Error("status failed");
      const s = await res.json();
      const premNum = s.last_premium == null ? null : Number(s.last_premium);
      const prem = premNum == null ? "—" : `${premNum.toFixed(2)}%`;
      const step = alertStep(s.step_percent);
      if (el.emailRuleUp) el.emailRuleUp.textContent = `每 +${formatLevel(step)}%`;
      if (el.emailRuleDown) el.emailRuleDown.textContent = `每 −${formatLevel(step)}%`;
      const bracket = premiumBracket(premNum, step);
      let place = "—";
      if (bracket && el.emailRuleMid) {
        const lower = formatLevel(bracket.lower);
        const upper = formatLevel(bracket.upper);
        if (lower === upper) {
          el.emailRuleMid.textContent = `${lower}%`;
          place = `正位于 ${lower}%`;
        } else {
          el.emailRuleMid.textContent = `${lower}% – ${upper}%`;
          place = `${lower}% 与 ${upper}% 之间`;
        }
      }
      const hyst = Number(s.hysteresis ?? 0.2);
      if (el.emailRuleMidDesc && Number.isFinite(hyst)) {
        el.emailRuleMidDesc.textContent =
          `奇数百分比不发信，同一偶数关卡 ±${hyst}% 内抖动不连发`;
      }

      document.querySelectorAll(".email-rule").forEach((node) => {
        node.classList.remove("is-active");
      });
      if (s.last_direction === "up") {
        document.querySelector(".email-rule.up")?.classList.add("is-active");
      } else if (s.last_direction === "down") {
        document.querySelector(".email-rule.down")?.classList.add("is-active");
      } else if (premNum != null) {
        document.querySelector(".email-rule.mid")?.classList.add("is-active");
      }

      let recent = "";
      if (
        s.last_level != null &&
        (s.last_direction === "up" || s.last_direction === "down")
      ) {
        const dir = s.last_direction === "up" ? "上涨" : "下跌";
        recent = ` · 最近${dir}到达 ${Number(s.last_level)}%`;
      }
      const err = s.last_error ? ` · 最近错误：${s.last_error}` : "";

      if (!s.enabled) {
        el.emailAlertStatus.className = "email-alert-status warn";
        el.emailAlertStatus.textContent = "邮件警报已关闭";
        return;
      }
      if (!s.smtp_configured) {
        el.emailAlertStatus.className = "email-alert-status warn";
        el.emailAlertStatus.textContent =
          `规则已启用，但尚未填写 SMTP 授权码 · 当前溢价 ${prem}（${place}）${err}`;
        return;
      }
      el.emailAlertStatus.className = "email-alert-status ok";
      el.emailAlertStatus.textContent =
        `监控中 · 每到达 ${formatLevel(step)} 个百分点的偶数关卡发邮件 · 当前溢价 ${prem}（${place}）${recent}${err}`;
    } catch (_) {
      el.emailAlertStatus.className = "email-alert-status warn";
      el.emailAlertStatus.textContent = "无法读取邮件警报状态";
    }
  }

  setInterval(() => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) return;
    seedFromRest();
  }, 10000);

  // REST is only a fallback; keep it infrequent to avoid Binance IP bans.
  setInterval(seedFromRest, 60000);
  setInterval(refreshEmailStatus, 15000);

  window.addEventListener("resize", drawChart);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => {
      if (state.history.length >= 2) drawChart();
    });
  }
  el.chart.addEventListener("mousemove", onChartMove);
  el.chart.addEventListener("mouseleave", hideTooltip);

  document.querySelectorAll(".range-btn").forEach((btn) => {
    btn.addEventListener("click", () => loadHistory(btn.dataset.range));
  });

  el.alertThreshold.addEventListener("change", () => {
    state.alertLatched = false;
    const c = compute();
    if (c) checkAlert(c.premium);
  });

  Promise.all([loadHistory(state.range), seedFromRest(), refreshEmailStatus()]).then(
    ([histOk, priceOk]) => {
      if (priceOk && !(state.ws && state.ws.readyState === WebSocket.OPEN)) {
        setStatus("live", "REST 已同步");
      }
      if (!histOk) drawChart();
    }
  );
  connect();
})();
