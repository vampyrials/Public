/**
 * HEX // ORACLE Edge — Cloudflare Worker + D1
 * Невидимый 24/7 ускоритель Telegram-кнопок + облачная БД D1:
 * 1) Instant Telegram Edge Webhook (/telegram/webhook): <150ms вкладки (Холдеры/Поток/Обзор),
 *    живой MC (ref:), мут токена/кита (mute:/mt:), вкладки дайджеста (dig:) и очередь обновлений для Python.
 * 2) Cloud SQL State & Sync API (/api/sync, /api/state, /api/commands, /api/commands/ack).
 */

const BTN_ICON_REFRESH = "5845943483382110702";
const BTN_ICON_CHART = "5994378914636500516";
const BTN_ICON_HOLDERS = "5942877472163892475";
const BTN_ICON_BACK = "5875082500023258804";
const BTN_ICON_MUTE = "5890838600433536921";
const BTN_ICON_CROSS = "5778527486270770928";

// Zero-D1-write per-card cooldown cache for public `ref:` (live MC refresh) clicks.
const _REF_COOLDOWN_MS = new Map();
const REF_PUBLIC_COOLDOWN_MS = 15_000;
const _PRICE_CACHE = new Map();
const PRICE_CACHE_TTL_MS = 4_000;
const OWNER_PRICE_CACHE_TTL_MS = 2_000;
const _ACTION_COOLDOWN_MS = new Map();
function checkActionCooldown(key, windowMs, nowMs) {
  const prev = _ACTION_COOLDOWN_MS.get(key) || 0;
  if (nowMs - prev < windowMs) {
    return Math.ceil((windowMs - (nowMs - prev)) / 1000);
  }
  if (_ACTION_COOLDOWN_MS.size > 800) {
    for (const [k, ts] of _ACTION_COOLDOWN_MS) {
      if (nowMs - ts > 60_000) _ACTION_COOLDOWN_MS.delete(k);
    }
  }
  _ACTION_COOLDOWN_MS.set(key, nowMs);
  return 0;
}
function checkAndTouchRefCooldown(cardKey, nowMs) {
  const prev = _REF_COOLDOWN_MS.get(cardKey) || 0;
  if (nowMs - prev < REF_PUBLIC_COOLDOWN_MS) {
    return Math.ceil((REF_PUBLIC_COOLDOWN_MS - (nowMs - prev)) / 1000);
  }
  if (_REF_COOLDOWN_MS.size > 800) {
    for (const [k, ts] of _REF_COOLDOWN_MS) {
      if (nowMs - ts > 60_000) _REF_COOLDOWN_MS.delete(k);
    }
  }
  _REF_COOLDOWN_MS.set(cardKey, nowMs);
  return 0;
}

async function timingSafeEqualStr(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  const enc = new TextEncoder();
  const [da, db] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  return crypto.subtle.timingSafeEqual(new Uint8Array(da), new Uint8Array(db));
}

async function isApiAuthed(req, env) {
  if (!env.API_SECRET) return false;
  const xKey = req.headers.get("X-API-Key") || "";
  if (xKey && (await timingSafeEqualStr(xKey, env.API_SECRET))) return true;
  const auth = req.headers.get("Authorization") || "";
  if (auth.startsWith("Bearer ") && (await timingSafeEqualStr(auth.slice(7).trim(), env.API_SECRET))) return true;
  return false;
}

function jsonResp(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}

function escHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtUsd(val) {
  const n = Number(val || 0);
  if (!Number.isFinite(n) || n <= 0) return "$0";
  if (n >= 1e9) return `$${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e5) return `$${Math.round(n / 1e3)}K`;
  if (n >= 1e3) return `$${(n / 1e3).toFixed(1)}K`;
  return `$${Math.round(n)}`;
}

function fmtShortMc(val) {
  const n = Number(val || 0);
  if (!Number.isFinite(n) || n <= 0) return "MC";
  if (n >= 1e9) return `$${(n / 1e9).toFixed(1)}B`;
  if (n >= 1e6) return `$${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e5) return `$${Math.round(n / 1e3)}K`;
  if (n >= 1e3) return `$${(n / 1e3).toFixed(1)}K`;
  return `$${Math.round(n)}`;
}

function fmtMcDelta(curMc, entryMc) {
  const c = Number(curMc || 0), e = Number(entryMc || 0);
  if (c <= 0 || e <= 0 || !Number.isFinite(c) || !Number.isFinite(e)) return ["", ""];
  const r = c / e;
  if (r >= 1.2) return [`×${r.toFixed(1)}`, "success"];
  if (r >= 1.05) return [`+${Math.round((r - 1) * 100)}%`, "success"];
  if (r <= 0.95) return [`${Math.round((r - 1) * 100)}%`, "danger"];
  return ["", ""];
}

function buildLiveMcBtn(ca, curMc, entryMc) {
  const btn = { text: fmtShortMc(curMc), callback_data: `ref:${ca}` };
  const [delta, style] = fmtMcDelta(curMc, entryMc);
  if (delta && style) {
    btn.text = `${btn.text} ${delta}`;
    btn.style = style;
  }
  return btn;
}

function replaceMainBlockquote(htmlText, newBq) {
  if (!htmlText || !newBq) return htmlText;
  return htmlText.replace(/<blockquote>[\s\S]*?<\/blockquote>/, () => newBq);
}

function fmtAgeMs(createdMs, nowMs = Date.now()) {
  const c = Number(createdMs || 0);
  if (!Number.isFinite(c) || c <= 0) return "";
  const ageMin = Math.max(0, (Number(nowMs) - c) / 60_000);
  if (ageMin < 1) return "<1m";
  if (ageMin < 60) return `${Math.round(ageMin)}m`;
  if (ageMin < 1440) return `${(ageMin / 60).toFixed(1)}h`;
  return `${Math.round(ageMin / 1440)}d`;
}

function extractCardChain(card, msg, isSol) {
  if (isSol) return "solana";
  const mkSources = [];
  if (msg?.reply_markup) mkSources.push(msg.reply_markup);
  const parsedMk = safeJsonParse(card?.markup_json, null);
  if (parsedMk) mkSources.push(parsedMk);
  for (const mk of mkSources) {
    for (const row of (mk?.inline_keyboard || [])) {
      for (const btn of (Array.isArray(row) ? row : [])) {
        const u = String(btn?.url || "");
        const m = u.match(/gmgn\.ai\/(bsc|base|eth|sol|xlayer|ink)\/token\//i);
        if (m) {
          const slug = m[1].toLowerCase();
          if (slug === "eth") return "ethereum";
          if (slug === "sol") return "solana";
          return slug;
        }
        const gm = u.match(/geckoterminal\.com\/(x-layer|ink)\//i);
        if (gm) {
          const gs = gm[1].toLowerCase();
          return gs === "x-layer" ? "xlayer" : gs;
        }
      }
    }
  }
  const textHint = `${card?.overview_html || ""} ${msg?.caption || ""} ${msg?.text || ""}`;
  if (/<code>\s*XLAYER\b/i.test(textHint) || /<i>\s*XLAYER\b/i.test(textHint)) return "xlayer";
  if (/<code>\s*INK\b/i.test(textHint) || /<i>\s*INK\b/i.test(textHint)) return "ink";
  if (/<code>\s*BSC\b/i.test(textHint) || /<i>\s*BSC\b/i.test(textHint)) return "bsc";
  if (/<code>\s*BASE\b/i.test(textHint) || /<i>\s*BASE\b/i.test(textHint)) return "base";
  if (/<code>\s*ETH(?:EREUM)?\b/i.test(textHint) || /<i>\s*ETH(?:EREUM)?\b/i.test(textHint)) return "ethereum";
  if (/<code>\s*SOL(?:ANA)?\b/i.test(textHint) || /<i>\s*SOL(?:ANA)?\b/i.test(textHint)) return "solana";
  if (/\bBSC\b|\bBNB\b/i.test(textHint)) return "bsc";
  if (/\bBASE\b/i.test(textHint)) return "base";
  if (/\bETH(?:EREUM)?\b/i.test(textHint)) return "ethereum";
  if (/\bXLAYER\b|\bX[\s-]?LAYER\b/i.test(textHint)) return "xlayer";
  if (/\bINK\b/i.test(textHint)) return "ink";
  return "";
}

function _pairNum(obj, k) {
  const n = Number(obj?.[k] || 0);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

function _pairTxCount(p, tf) {
  const b = p?.txns?.[tf];
  if (!b || typeof b !== "object") return 0;
  return Math.max(0, Number(b.buys || 0)) + Math.max(0, Number(b.sells || 0));
}

function isOneSidedDexPair(p) {
  if (!p || typeof p !== "object") return false;
  const liqObj = p.liquidity && typeof p.liquidity === "object" ? p.liquidity : {};
  const liq = Number(liqObj.usd || 0);
  const qAmt = Number(liqObj.quote || 0);
  const bAmt = Number(liqObj.base || 0);
  const pxUsd = Number(p.priceUsd || 0);
  const pxNat = Number(p.priceNative || 0);
  if (
    !Number.isFinite(liq) || liq <= 0 ||
    !Number.isFinite(qAmt) || qAmt <= 0 ||
    !Number.isFinite(bAmt) || bAmt <= 0 ||
    !Number.isFinite(pxUsd) || pxUsd <= 0 ||
    !Number.isFinite(pxNat) || pxNat <= 0
  ) {
    return false;
  }
  const qUsd = qAmt * (pxUsd / pxNat);
  const bUsd = bAmt * pxUsd;
  const totEst = bUsd + qUsd;
  return totEst >= 0.5 * liq && totEst <= 2.0 * liq && (qUsd / Math.max(totEst, 1)) < 0.2;
}

function selectBestDexPair(pairs, allowedChains, caDb) {
  if (!Array.isArray(pairs) || !pairs.length) return null;
  const allow = Array.isArray(allowedChains) ? allowedChains.map((c) => String(c || "").toLowerCase()) : [];
  const targetCa = String(caDb || "").toLowerCase();
  const sane = pairs.filter((p) => {
    if (!p || typeof p !== "object") return false;
    const pChain = String(p.chainId || "").toLowerCase();
    if (allow.length && !allow.includes(pChain)) return false;
    if (String(p.baseToken?.address || "").toLowerCase() !== targetCa) return false;
    const mc = Number(p.marketCap || p.fdv || 0);
    const liq = Number(p.liquidity?.usd || 0);
    if (!Number.isFinite(mc) || mc <= 0) return false;
    return isSaneMcapForLiq(mc, liq);
  });
  if (!sane.length) return null;

  const cmpRank = (a, b) => {
    const dLiq = _pairNum(b.liquidity, "usd") - _pairNum(a.liquidity, "usd");
    if (dLiq !== 0) return dLiq;
    const dVol = _pairNum(b.volume, "h1") - _pairNum(a.volume, "h1");
    if (dVol !== 0) return dVol;
    return _pairTxCount(b, "h1") - _pairTxCount(a, "h1");
  };

  // Parity with Python select_best_pair: prefer balanced liquid pools (>= $5K) over one-sided DLMM pools
  const balancedLiquid = sane.filter((p) => _pairNum(p.liquidity, "usd") >= 5000 && !isOneSidedDexPair(p));
  const poolSpace = balancedLiquid.length ? balancedLiquid : sane;

  const activeLiquid = poolSpace.filter(
    (p) =>
      _pairNum(p.liquidity, "usd") >= 1000 &&
      (_pairTxCount(p, "h1") >= 1 ||
        _pairTxCount(p, "m5") >= 1 ||
        _pairNum(p.volume, "h1") >= 100 ||
        _pairNum(p.volume, "m5") >= 50)
  );
  if (activeLiquid.length) {
    activeLiquid.sort(cmpRank);
    const top = activeLiquid[0];
    const topLiq = _pairNum(top.liquidity, "usd");
    const topVolH1 = _pairNum(top.volume, "h1");
    const topVolH24 = _pairNum(top.volume, "h24");
    const topTxH1 = _pairTxCount(top, "h1");
    const topTxM5 = _pairTxCount(top, "m5");
    if (topTxM5 === 0 && (topVolH1 < 1000 || topTxH1 === 0)) {
      const overrides = activeLiquid.filter(
        (p) =>
          p !== top &&
          _pairNum(p.liquidity, "usd") >= Math.max(5000, topLiq * 0.25) &&
          _pairTxCount(p, "m5") >= 2 &&
          _pairNum(p.volume, "h1") >= Math.max(5000, topVolH1 * 5)
      );
      if (overrides.length) {
        overrides.sort((a, b) => {
          const dv = _pairNum(b.volume, "h1") - _pairNum(a.volume, "h1");
          if (dv !== 0) return dv;
          const dt = _pairTxCount(b, "m5") - _pairTxCount(a, "m5");
          if (dt !== 0) return dt;
          return _pairNum(b.liquidity, "usd") - _pairNum(a.liquidity, "usd");
        });
        return overrides[0];
      }
    }
    if (topVolH1 < 500 && topVolH24 < 5000) {
      const deadOverrides = poolSpace.filter(
        (p) =>
          p !== top &&
          !isOneSidedDexPair(p) &&
          _pairNum(p.liquidity, "usd") >= Math.max(10000, topLiq * 0.2) &&
          _pairNum(p.volume, "h24") >= Math.max(5000, topVolH24 * 5)
      );
      if (deadOverrides.length) {
        deadOverrides.sort((a, b) => {
          const d24 = _pairNum(b.volume, "h24") - _pairNum(a.volume, "h24");
          if (d24 !== 0) return d24;
          const d1 = _pairNum(b.volume, "h1") - _pairNum(a.volume, "h1");
          if (d1 !== 0) return d1;
          return _pairNum(b.liquidity, "usd") - _pairNum(a.liquidity, "usd");
        });
        return deadOverrides[0];
      }
    }
    return top;
  }

  const quietLiquid = poolSpace.filter((p) => _pairNum(p.liquidity, "usd") >= 1000);
  if (quietLiquid.length) {
    quietLiquid.sort(cmpRank);
    return quietLiquid[0];
  }
  poolSpace.sort(cmpRank);
  return poolSpace[0];
}

function applyJupPriceOverlay(bestPair, jupEntry) {
  if (!bestPair || typeof bestPair !== "object" || !jupEntry || typeof jupEntry !== "object") {
    return bestPair;
  }
  const dsMc = Number(bestPair.marketCap || bestPair.fdv || 0);
  const dsPx = Number(bestPair.priceUsd || 0);
  const dsLiq = Number(bestPair.liquidity?.usd || 0);
  const jupPx = Number(jupEntry.usdPrice || 0);
  const jupLiq = Number(jupEntry.liquidity || 0);
  if (
    !Number.isFinite(dsMc) || dsMc <= 0 ||
    !Number.isFinite(dsPx) || dsPx <= 0 ||
    !Number.isFinite(jupPx) || jupPx <= 0 ||
    !Number.isFinite(jupLiq) || jupLiq < 2000
  ) {
    return bestPair;
  }
  const jupMc = jupPx * (dsMc / dsPx);
  if (!Number.isFinite(jupMc) || jupMc <= 0) return bestPair;
  const ratio = jupMc / dsMc;
  if (ratio < 0.2 || ratio > 5.0) return bestPair;
  if (!isSaneMcapForLiq(jupMc, dsLiq)) return bestPair;
  return { ...bestPair, marketCap: Math.round(jupMc * 100) / 100, priceUsd: String(jupPx), _price_source: "jup_v3+ds" };
}

function patchMetricsBlockquote(htmlText, { curMc = 0, liqUsd = 0, entryMc = 0, pairCreatedAtMs = 0, nowMs = Date.now() } = {}) {
  if (!htmlText) return htmlText;
  const m = htmlText.match(/<blockquote>([\s\S]*?)<\/blockquote>/);
  if (!m) return htmlText;
  const fullBq = m[0];
  if (/<b>HOLDERS|HOLDERS ·|<b>ХОЛДЕРЫ|ХОЛДЕРЫ ·|ПОТОК FOMO/.test(fullBq)) return htmlText;
  const lines = String(m[1] || "").split("\n");
  const line0Old = lines[0] || "";
  const [deltaS] = fmtMcDelta(curMc, entryMc);
  const deltaHtml = deltaS ? ` (<b>${deltaS}</b>)` : "";
  let ageLbl = "";
  if (Number(pairCreatedAtMs || 0) > 0) {
    ageLbl = fmtAgeMs(pairCreatedAtMs, nowMs);
  } else {
    const mAge = line0Old.match(/<b>(?:Age|AGE|Возраст)<\/b>\s*<code>([^<]+)<\/code>/);
    if (mAge) ageLbl = mAge[1].trim();
  }
  const agePart = ageLbl && ageLbl !== "?" ? ` · <b>Age</b> <code>${escHtml(ageLbl)}</code>` : "";
  const nextLines = [`<b>MC</b> <code>${fmtUsd(curMc)}</code>${deltaHtml}${agePart} · <b>Liq</b> <code>${fmtUsd(liqUsd)}</code>`];
  for (let i = 1; i < lines.length; i++) {
    if (lines[i].includes("⚠️")) nextLines.push(lines[i]);
  }
  return replaceMainBlockquote(htmlText, `<blockquote>${nextLines.join("\n")}</blockquote>`);
}

function touchPriceCache(caDb, entry) {
  const nowMs = Date.now();
  if (_PRICE_CACHE.size > 400) {
    for (const [k, v] of _PRICE_CACHE) {
      if (nowMs - Number(v?.ts || 0) > 30_000) _PRICE_CACHE.delete(k);
    }
    if (_PRICE_CACHE.size > 400) {
      const oldest = _PRICE_CACHE.keys().next().value;
      if (oldest) _PRICE_CACHE.delete(oldest);
    }
  }
  _PRICE_CACHE.set(caDb, { ...entry, ts: nowMs });
}

function normCa(caRaw) {
  const s = String(caRaw || "").trim();
  return s.startsWith("0x") || s.startsWith("0X") ? s.toLowerCase() : s;
}

function gmgnTokenUrl(chain, caRaw) {
  const c = String(chain || "").trim().toLowerCase();
  const slug = c === "solana" || c === "sol"
    ? "sol"
    : (c === "ethereum" || c === "eth" ? "eth"
      : (c === "bsc" || c === "bnb" ? "bsc"
        : (c === "xlayer" || c === "x-layer" ? "xlayer"
          : (c === "ink" ? "ink" : "base"))));
  return `https://gmgn.ai/${slug}/token/${encodeURIComponent(normCa(caRaw))}`;
}

function extractCardSymbol(card, msg, fallback = "TOKEN") {
  const sources = [
    String(card?.overview_html || ""),
    String(msg?.caption || ""),
    String(msg?.text || ""),
  ];
  for (const raw of sources) {
    if (!raw) continue;
    const plain = stripHtmlPlain(raw);
    const m = plain.match(/\$([A-Za-z0-9_.\-]{1,18})/);
    if (m && m[1] && !/^\d/.test(m[1]) && !/^(?:USD|MC|LIQ|VOL)$/i.test(m[1])) {
      return m[1].toUpperCase();
    }
  }
  const fb = String(fallback || "TOKEN").trim().replace(/^\$/, "");
  return fb ? fb.slice(0, 18) : "TOKEN";
}

function _isValidTokenCa(caRaw) {
  return /^(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})$/.test(String(caRaw || ""));
}

function _chainTagOf(chain) {
  const c = String(chain || "").trim().toLowerCase();
  if (c === "solana" || c === "sol") return "SOL";
  if (c === "ethereum" || c === "eth") return "ETH";
  if (c === "bsc" || c === "bnb") return "BSC";
  if (c === "xlayer" || c === "x-layer") return "XLAYER";
  if (c === "ink") return "INK";
  return "BASE";
}

const USER_POSITIONS_KEY = "user_positions_v1";
const USER_POS_MAX_OPEN_PER_USER = 20;
const USER_POS_MAX_OPEN_TOTAL = 300;
const USER_POS_MAX_AGE_SEC = 7 * 86400;
const USER_POS_CLOSED_MAX_AGE_SEC = 14 * 86400;
const USER_POS_ALLOWED_UPDATE_FIELDS = new Set([
  "peak_mcap",
  "peak_liq",
  "peak_liq_mcap",
  "alerted_2x",
  "alerted_fading",
  "alerted_lp",
  "alerted_exit",
  "alerted_dev",
  "_lp_drain_ticks",
]);

function _pruneUserPositions(store, nowSec = Math.floor(Date.now() / 1000)) {
  const openRaw = store && typeof store.open === "object" && store.open ? store.open : {};
  const closedRaw = store && Array.isArray(store.closed) ? store.closed : [];
  const openEntries = Object.entries(openRaw).filter(([, p]) => {
    if (!p || typeof p !== "object") return false;
    const opened = Number(p.opened_at || 0);
    return opened <= 0 || (nowSec - opened) <= USER_POS_MAX_AGE_SEC;
  });
  openEntries.sort((a, b) => Number(b[1]?.opened_at || 0) - Number(a[1]?.opened_at || 0));
  const open = {};
  for (const [k, v] of openEntries.slice(0, USER_POS_MAX_OPEN_TOTAL)) {
    open[k] = v;
  }
  const closed = closedRaw
    .filter((c) => c && typeof c === "object" && (Number(c.closed_at || 0) <= 0 || (nowSec - Number(c.closed_at || 0)) <= USER_POS_CLOSED_MAX_AGE_SEC))
    .slice(-100);
  return { open, closed, updated_at: Number(store?.updated_at || nowSec) };
}

async function getUserPositions(env) {
  const raw = await getKvJson(env, USER_POSITIONS_KEY, null);
  return _pruneUserPositions(raw);
}

async function saveUserPositions(env, store, nowSec = Math.floor(Date.now() / 1000)) {
  const clean = _pruneUserPositions({ ...store, updated_at: nowSec }, nowSec);
  const kvOk = await putHotKv(env, USER_POSITIONS_KEY, clean, 604800);
  try {
    await env.DB.prepare(
      "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
    ).bind(USER_POSITIONS_KEY, JSON.stringify(clean), nowSec).run();
    return true;
  } catch (err) {
    if (!isD1QuotaErr(err) || !kvOk) {
      console.error(JSON.stringify({ event: "user_positions_write_error", err: String(err) }));
    }
    return kvOk;
  }
}

function parseGeckoTokenWithPools(gtJson, exactNet) {
  const attrs = gtJson?.data?.attributes || {};
  const included = Array.isArray(gtJson?.included) ? gtJson.included : [];
  let bestPool = null;
  let bestLiq = -1;
  for (const inc of included) {
    if (!inc || inc.type !== "pool") continue;
    const pa = inc.attributes || {};
    const pLiq = Number(pa.reserve_in_usd || 0);
    const pMc = Number(pa.market_cap_usd || pa.fdv_usd || 0);
    if (pMc > 0 && pLiq > bestLiq && isSaneMcapForLiq(pMc, pLiq)) {
      bestLiq = pLiq;
      bestPool = pa;
    }
  }
  const mc = Number(bestPool?.market_cap_usd || bestPool?.fdv_usd || attrs.market_cap_usd || attrs.fdv_usd || 0);
  const liq = Number(bestPool?.reserve_in_usd || attrs.total_reserve_in_usd || 0);
  if (!(mc > 0) || !isSaneMcapForLiq(mc, liq)) return null;
  let volH1 = 0;
  let buysPct = null;
  let pairCreatedAtMs = 0;
  if (bestPool) {
    volH1 = Number(bestPool.volume_usd?.h1 || 0);
    const tb = bestPool.transactions?.h1 || bestPool.transactions?.m5;
    if (tb && typeof tb === "object") {
      const bCnt = Math.max(0, Number(tb.buys || 0));
      const sCnt = Math.max(0, Number(tb.sells || 0));
      if (bCnt + sCnt > 0) buysPct = Math.round((bCnt / (bCnt + sCnt)) * 100);
    }
    if (bestPool.pool_created_at) {
      const parsedMs = Date.parse(String(bestPool.pool_created_at));
      if (Number.isFinite(parsedMs) && parsedMs > 0) pairCreatedAtMs = parsedMs;
    }
  }
  const resolvedChain = exactNet === "x-layer" ? "xlayer" : (exactNet === "eth" ? "ethereum" : exactNet);
  return {
    curMc: mc,
    liqUsd: Number.isFinite(liq) && liq > 0 ? liq : 0,
    volH1: Number.isFinite(volH1) && volH1 > 0 ? volH1 : 0,
    buysPct,
    pairCreatedAtMs,
    resolvedChain,
    symbol: String(attrs.symbol || "").trim().replace(/^\$/, "").slice(0, 18),
  };
}

async function fetchGeckoTokenMetrics(exactNet, caRaw) {
  try {
    const gtRes = await fetch(`https://api.geckoterminal.com/api/v2/networks/${exactNet}/tokens/${caRaw}?include=top_pools`, {
      headers: { "Accept": "application/json", "User-Agent": "hex-oracle-edge/3.0" },
      signal: AbortSignal.timeout(2000),
    });
    if (gtRes.ok) {
      return parseGeckoTokenWithPools(await gtRes.json(), exactNet);
    }
    console.error(JSON.stringify({ event: "ref_fetch_status", provider: `geckoterminal:${exactNet}`, status: gtRes.status }));
  } catch (err) {
    console.error(JSON.stringify({ event: "ref_fetch_status", provider: `geckoterminal:${exactNet}`, err: String(err) }));
  }
  return null;
}

async function fetchLiveTokenQuote(env, caRaw, { card = null, msg = null, isOwner = false } = {}) {
  const caDb = normCa(caRaw).toLowerCase();
  const isSol = !caDb.startsWith("0x");
  const nowMs = Date.now();
  const cachedPrice = _PRICE_CACHE.get(caDb);
  const cacheTtlMs = isOwner ? OWNER_PRICE_CACHE_TTL_MS : PRICE_CACHE_TTL_MS;
  const cacheHit = Boolean(cachedPrice && (nowMs - Number(cachedPrice.ts || 0)) < cacheTtlMs && Number(cachedPrice.curMc || 0) > 0);

  const lockedChain = extractCardChain(card, msg, isSol);
  const allowedChains = lockedChain ? [lockedChain] : (isSol ? ["solana"] : ["base", "ethereum", "bsc", "xlayer", "ink"]);
  let curMc = 0, liqUsd = 0, volH1 = 0, buysPct = null, pairCreatedAtMs = 0;
  let resolvedChain = lockedChain || (isSol ? "solana" : "");
  let symbol = "";
  let pairFound = false;

  if (cacheHit && (!lockedChain || !cachedPrice.chainId || cachedPrice.chainId === lockedChain)) {
    curMc = Number(cachedPrice.curMc || 0);
    liqUsd = Number(cachedPrice.liqUsd || 0);
    volH1 = Number(cachedPrice.volH1 || 0);
    buysPct = cachedPrice.buysPct === null || cachedPrice.buysPct === undefined ? null : Number(cachedPrice.buysPct);
    pairCreatedAtMs = Number(cachedPrice.pairCreatedAtMs || 0);
    resolvedChain = String(cachedPrice.chainId || resolvedChain);
    symbol = String(cachedPrice.symbol || "");
    pairFound = curMc > 0;
  }

  if (!pairFound && lockedChain === "xlayer") {
    const xlData = await fetchGeckoTokenMetrics("x-layer", caRaw);
    if (xlData) {
      ({ curMc, liqUsd, volH1, buysPct, pairCreatedAtMs, resolvedChain, symbol } = xlData);
      pairFound = true;
    }
  }

  if (!pairFound && lockedChain !== "xlayer") {
    const dsProm = fetch(`https://api.dexscreener.com/latest/dex/tokens/${caRaw}`, {
      headers: { "Accept": "application/json", "User-Agent": "hex-oracle-edge/3.0" },
      signal: AbortSignal.timeout(1800),
    })
      .then(async (r) => {
        if (!r.ok) {
          console.error(JSON.stringify({ event: "ref_fetch_status", provider: "dexscreener", status: r.status }));
          return null;
        }
        return await r.json();
      })
      .catch((err) => {
        console.error(JSON.stringify({ event: "ref_fetch_status", provider: "dexscreener", err: String(err) }));
        return null;
      });
    const jupProm = !isSol
      ? Promise.resolve(null)
      : fetch(`https://lite-api.jup.ag/price/v3?ids=${caRaw}`, {
          headers: { "Accept": "application/json", "User-Agent": "hex-oracle-edge/3.0" },
          signal: AbortSignal.timeout(1200),
        })
          .then(async (r) => (r.ok ? await r.json() : null))
          .catch(() => null);
    const [dsJson, jupJson] = await Promise.all([dsProm, jupProm]);
    if (dsJson && Array.isArray(dsJson.pairs)) {
      let bestPair = selectBestDexPair(dsJson.pairs, allowedChains, caDb);
      if (bestPair && isSol && jupJson && typeof jupJson === "object") {
        const jupEntry = jupJson[caRaw] || jupJson[caDb] || null;
        if (jupEntry && typeof jupEntry === "object") {
          bestPair = applyJupPriceOverlay(bestPair, jupEntry);
        }
      }
      if (bestPair) {
        curMc = Number(bestPair.marketCap || bestPair.fdv || 0);
        liqUsd = Number(bestPair.liquidity?.usd || 0);
        volH1 = _pairNum(bestPair.volume, "h1");
        const txBucket = bestPair.txns?.h1 && (_pairTxCount(bestPair, "h1") > 0) ? bestPair.txns.h1 : bestPair.txns?.m5;
        if (txBucket && typeof txBucket === "object") {
          const bCnt = Math.max(0, Number(txBucket.buys || 0));
          const sCnt = Math.max(0, Number(txBucket.sells || 0));
          if (bCnt + sCnt > 0) buysPct = Math.round((bCnt / (bCnt + sCnt)) * 100);
        }
        pairCreatedAtMs = Number(bestPair.pairCreatedAt || 0);
        resolvedChain = String(bestPair.chainId || resolvedChain).toLowerCase();
        symbol = String(bestPair.baseToken?.symbol || "").trim().replace(/^\$/, "").slice(0, 18);
        pairFound = curMc > 0;
      }
    }
  }

  if (!pairFound) {
    const hint = `${card?.overview_html || ""} ${msg?.caption || msg?.text || ""}`;
    const exactNet = isSol ? "solana" : guessGeckoNetwork(false, hint);
    const gtData = await fetchGeckoTokenMetrics(exactNet, caRaw);
    if (gtData) {
      ({ curMc, liqUsd, volH1, buysPct, pairCreatedAtMs, resolvedChain, symbol } = gtData);
      pairFound = true;
    }
    if (!pairFound && !isSol && !lockedChain && exactNet !== "x-layer") {
      const xlFb = await fetchGeckoTokenMetrics("x-layer", caRaw);
      if (xlFb) {
        ({ curMc, liqUsd, volH1, buysPct, pairCreatedAtMs, resolvedChain, symbol } = xlFb);
        pairFound = true;
      }
    }
  }

  if (pairFound && !cacheHit) {
    touchPriceCache(caDb, { curMc, liqUsd, volH1, buysPct, pairCreatedAtMs, chainId: resolvedChain, symbol });
  }
  return { pairFound, cacheHit, curMc, liqUsd, volH1, buysPct, pairCreatedAtMs, resolvedChain, symbol, nowMs };
}

function truncUtf8Bytes(str, maxBytes = 56) {
  const enc = new TextEncoder();
  let out = "";
  let used = 0;
  for (const ch of String(str || "").trim().toLowerCase().replace(/^@/, "")) {
    const len = enc.encode(ch).length;
    if (used + len > maxBytes) break;
    out += ch;
    used += len;
  }
  return out;
}

function extractDossierHandle(card, msg) {
  const sources = [];
  if (msg?.reply_markup) sources.push(msg.reply_markup);
  try {
    if (card?.markup_json) sources.push(JSON.parse(card.markup_json));
  } catch {}
  for (const mk of sources) {
    for (const row of (mk?.inline_keyboard || [])) {
      for (const b of row) {
        const bcb = String(b?.callback_data || "");
        if (bcb.toLowerCase().startsWith("dos:")) {
          const h = truncUtf8Bytes(bcb.slice(4), 56);
          if (h) return h;
        }
      }
    }
  }
  return "";
}

function patchActionRow(markup, ca, { newMcBtn = null, tab = null, dossierHandle = null } = {}) {
  if (!markup || !Array.isArray(markup.inline_keyboard)) return null;
  const caRaw = normCa(ca);
  const caLow = caRaw.toLowerCase();
  const nextKb = markup.inline_keyboard.map((row) => {
    const mcIdx = Array.isArray(row)
      ? row.findIndex((btn) => String(btn?.callback_data || "").toLowerCase() === `ref:${caLow}`)
      : -1;
    if (mcIdx < 0) return row.map((btn) => ({ ...btn }));
    const copyRow = row.map((btn) => ({ ...btn }));
    if (newMcBtn) copyRow[mcIdx] = { ...newMcBtn };
    if (mcIdx === 0 && tab && copyRow.length >= 2) {
      let existingDosH = "";
      for (const b of copyRow) {
        const bcb = String(b?.callback_data || "");
        if (bcb.toLowerCase().startsWith("dos:")) {
          existingDosH = truncUtf8Bytes(bcb.slice(4), 56);
          break;
        }
      }
      const effDosH = truncUtf8Bytes(existingDosH || dossierHandle || "", 56);
      if (copyRow.length >= 3) {
        copyRow[1] = tab === "holders"
          ? { text: "Overview", callback_data: `ref:${caRaw}`, style: "primary" }
          : { text: "Holders", callback_data: `hld:${caRaw}` };
        if (tab === "dossier") {
          copyRow[2] = { text: "Overview", callback_data: `ref:${caRaw}`, style: "primary" };
        } else if (effDosH) {
          copyRow[2] = { text: "Dossier", callback_data: `dos:${effDosH}` };
        }
      } else {
        const cb1Low = String(copyRow[1]?.callback_data || "").toLowerCase();
        const isDossierSlot = Boolean(effDosH) && (
          cb1Low.startsWith("dos:")
          || (cb1Low === `ref:${caLow}` && Boolean(dossierHandle))
          || (!cb1Low.startsWith("hld:") && cb1Low !== `flw:${caLow}` && Boolean(effDosH))
        );
        const isTabBtn = cb1Low === `hld:${caLow}` || cb1Low === `flw:${caLow}` || cb1Low.startsWith("dos:") || cb1Low === `ref:${caLow}`;
        if (isTabBtn) {
          if (tab === "overview") {
            if (isDossierSlot) {
              copyRow[1] = { text: "Dossier", callback_data: `dos:${effDosH}` };
            } else if (!cb1Low.startsWith("dos:")) {
              copyRow[1] = { text: "Holders", callback_data: `hld:${caRaw}` };
            }
          } else {
            copyRow[1] = { text: "Overview", callback_data: `ref:${caRaw}`, style: "primary" };
          }
        }
      }
    }
    return copyRow;
  });
  return { inline_keyboard: nextKb };
}

function patchHlLivePnlMarkup(curMk, coin, data, nextBtn) {
  const rawC = String(coin || "");
  const cSep = rawC.indexOf(":");
  const symPart = (cSep > 0 ? rawC.slice(cSep + 1) : rawC).toUpperCase();
  const tradePath = encodeURIComponent(rawC).replace(/%3A/gi, ":");
  const row0 = Array.isArray(curMk?.inline_keyboard?.[0]) && curMk.inline_keyboard[0].length > 0
    ? curMk.inline_keyboard[0]
    : [{ text: `HL · ${symPart}`, url: `https://app.hyperliquid.xyz/trade/${tradePath}` }];
  const pnlInRow0 = row0.some((b) => String(b?.callback_data || "").startsWith("hlpnl:"));
  const isLong = String(nextBtn?.text || "").length > 14;
  if (pnlInRow0) {
    const others = row0.filter((b) => !String(b?.callback_data || "").startsWith("hlpnl:"));
    if (isLong && others.length > 0) {
      return {
        inline_keyboard: [
          others.map((b) => ({ ...b })),
          [{ ...nextBtn }],
        ],
      };
    }
    return {
      inline_keyboard: [
        row0.map((b) => (String(b?.callback_data || "").startsWith("hlpnl:") ? { ...nextBtn } : { ...b })),
      ],
    };
  }
  return { inline_keyboard: [row0.map((b) => ({ ...b })), [{ ...nextBtn }]] };
}

function decodePmTokenIdB64u(b64u) {
  if (typeof b64u !== "string" || !/^[A-Za-z0-9_-]{1,46}$/.test(b64u)) return "";
  try {
    let b64 = b64u.replace(/-/g, "+").replace(/_/g, "/");
    while (b64.length % 4) b64 += "=";
    const bin = atob(b64);
    if (!bin.length || bin.length > 32) return "";
    let hex = "";
    for (let i = 0; i < bin.length; i++) {
      hex += bin.charCodeAt(i).toString(16).padStart(2, "0");
    }
    return BigInt("0x" + hex).toString(10);
  } catch {
    return "";
  }
}

function patchPmLiveOddsMarkup(curMk, data, nextBtn) {
  const rows = Array.isArray(curMk?.inline_keyboard) ? curMk.inline_keyboard : [];
  const row0 = Array.isArray(rows[0]) ? rows[0] : [];
  const isLong = String(nextBtn?.text || "").length > 14;
  const cleanRest = rows
    .slice(1)
    .map((r) => (Array.isArray(r) ? r.filter((b) => !String(b?.callback_data || "").startsWith("pmo:")).map((b) => ({ ...b })) : []))
    .filter((r) => r.length > 0);
  const others0 = row0.filter((b) => !String(b?.callback_data || "").startsWith("pmo:"));
  if (isLong && others0.length > 0) {
    return { inline_keyboard: [others0.map((b) => ({ ...b })), [{ ...nextBtn }], ...cleanRest] };
  }
  let replaced = false;
  const nextRow0 = row0.map((b) => {
    if (String(b?.callback_data || "").startsWith("pmo:")) {
      replaced = true;
      return { ...nextBtn };
    }
    return { ...b };
  });
  if (!replaced) nextRow0.push({ ...nextBtn });
  return { inline_keyboard: [nextRow0, ...cleanRest] };
}

function safeJsonParse(raw, fallback = null) {
  if (!raw || typeof raw !== "string") return fallback;
  try {
    return JSON.parse(raw);
  } catch {
    return fallback;
  }
}

async function tgCall(env, method, body) {
  const botTok = String(env.TELEGRAM_BOT_TOKEN || "").trim();
  if (!botTok) return null;
  try {
    const r = await fetch(`https://api.telegram.org/bot${botTok}/${method}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(6000),
    });
    const data = await r.json();
    if (!data || !data.ok) {
      const safeDesc = String(data?.description || "").replace(/bot[^/\s]+/gi, "bot<REDACTED>").slice(0, 160);
      console.error(JSON.stringify({ event: "tg_api_not_ok", method, status: r.status, desc: safeDesc }));
    }
    return data;
  } catch (err) {
    const safeErr = String(err || "").replace(/bot[^/\s]+/gi, "bot<REDACTED>");
    console.error(JSON.stringify({ event: "tg_api_error", method, err: safeErr }));
    return null;
  }
}

const HOT_KV_EXACT = new Set([
  "digest_latest",
  "live_traders_board",
  "trader_dossiers",
  "pinned_vips",
  "muted_tokens",
  "muted_traders",
  "dedup_state",
  "private_insiders_v1",
  "co_buy_graph_v1",
  "dev_insider_graph_v1",
  "pre_dexpaid_graph_v1",
  "funding_hops_v1",
  "trader_rep_summary_v1",
  "bot_heartbeat",
  "user_positions_v1",
]);
function isHotKvKey(key) {
  const k = String(key || "");
  return HOT_KV_EXACT.has(k) || k.startsWith("digest_msg:");
}
function isSaneMcapForLiq(mcRaw, liqRaw) {
  const mc = Number(mcRaw || 0);
  const liq = Number(liqRaw || 0);
  if (!Number.isFinite(mc) || mc <= 0 || mc > 5e9) return false;
  if (!Number.isFinite(liq)) return false;
  if (liq > 0) {
    if (liq < 100000 && (mc / liq) > 100) return false;
    if ((mc / liq) > 250) return false;
  }
  return true;
}

function mergeLearningLedger(existingLedger, incomingLedger) {
  const out = {};
  const take = (src) => {
    if (!src || typeof src !== "object") return;
    for (const [k, v] of Object.entries(src)) {
      if (!v || typeof v !== "object") continue;
      const key = String(k);
      const cur = out[key];
      if (!cur) {
        out[key] = Object.assign({}, v);
        continue;
      }
      const merged = Object.assign({}, cur, v);
      const em = Number(merged.entry_mcap || cur.entry_mcap || v.entry_mcap || 0);
      // Item #16: NEVER validate historical peak against current drained liq_usd — use max peak_liq/entry_liq/liq_usd
      const peakLiq = Math.max(Number(cur.peak_liq || 0), Number(v.peak_liq || 0));
      const entryLiq = Math.max(Number(cur.entry_liq || 0), Number(v.entry_liq || 0));
      const curLiq = Math.max(Number(v.liq_usd || 0), Number(cur.liq_usd || 0));
      const effLiq = Math.max(peakLiq, entryLiq, curLiq);
      if (peakLiq > 0) merged.peak_liq = peakLiq;
      const curPk = Number(cur.peak_mcap || 0);
      const inPk = Number(v.peak_mcap || 0);
      let peak = em > 0 ? em : 0;
      if (v.sanitized_peak && inPk > 0 && (effLiq <= 0 || isSaneMcapForLiq(inPk, effLiq))) {
        peak = inPk;
      } else {
        for (const cand of [curPk, inPk]) {
          if (cand > peak && (effLiq <= 0 || isSaneMcapForLiq(cand, effLiq))) {
            peak = cand;
          }
        }
      }
      merged.peak_mcap = peak;
      const cMin = Number(cur.min_mcap || 0);
      const vMin = Number(v.min_mcap || 0);
      if (cMin > 0 && vMin > 0) merged.min_mcap = Math.min(cMin, vMin);
      else if (cMin > 0 || vMin > 0) merged.min_mcap = Math.max(cMin, vMin);
      if (Number(cur.mc_5m || 0) > 0 && Number(v.mc_5m || 0) <= 0) merged.mc_5m = Number(cur.mc_5m);
      if (Number(cur.mc_15m || 0) > 0 && Number(v.mc_15m || 0) <= 0) merged.mc_15m = Number(cur.mc_15m);
      if (Number(cur.entry_liq || 0) > 0 && Number(v.entry_liq || 0) <= 0) merged.entry_liq = Number(cur.entry_liq);
      if (Number(cur.msg_id || 0) > 0 && Number(v.msg_id || 0) <= 0) merged.msg_id = Number(cur.msg_id);
      if (Number(merged.msg_id || 0) > 0) merged.shadow_only = false;
      if (Number(cur.thread_id || 0) > 0 && Number(v.thread_id || 0) <= 0) merged.thread_id = Number(cur.thread_id);
      if (cur.lead_exited || v.lead_exited) merged.lead_exited = true;
      const multFromPeak = em > 0 ? Math.round((peak / em) * 100) / 100 : 0;
      merged.max_mult = multFromPeak;
      out[key] = merged;
    }
  };
  take(existingLedger);
  take(incomingLedger);
  const entries = Object.entries(out);
  if (entries.length <= 800) return out;
  entries.sort((a, b) => {
    const tb = Number((b[1] && b[1].ts) || 0);
    const ta = Number((a[1] && a[1].ts) || 0);
    return (Number.isFinite(tb) ? tb : 0) - (Number.isFinite(ta) ? ta : 0);
  });
  const capped = {};
  for (let i = 0; i < 800; i++) {
    capped[entries[i][0]] = entries[i][1];
  }
  return capped;
}

function mergeApexSeen(existingMap, incomingMap, nowSec = Math.floor(Date.now() / 1000)) {
  const out = {};
  const cutoff = Number(nowSec || 0) - 12 * 3600;
  const take = (src) => {
    if (!src || typeof src !== "object") return;
    for (const [k, v] of Object.entries(src)) {
      const ts = Number(v || 0);
      if (!Number.isFinite(ts) || ts <= 0 || ts < cutoff) continue;
      const ks = String(k);
      if (!out[ks] || ts > out[ks]) out[ks] = ts;
    }
  };
  take(existingMap);
  take(incomingMap);
  const entries = Object.entries(out);
  if (entries.length <= 250) return out;
  entries.sort((a, b) => b[1] - a[1]);
  const capped = {};
  for (let i = 0; i < 250; i++) capped[entries[i][0]] = entries[i][1];
  return capped;
}

function mergePaperTraderState(existingPt, incomingPt) {
  const exOk = Boolean(existingPt && typeof existingPt === "object" && existingPt.portfolios && typeof existingPt.portfolios === "object");
  const inOk = Boolean(incomingPt && typeof incomingPt === "object" && incomingPt.portfolios && typeof incomingPt.portfolios === "object");
  if (!exOk && !inOk) return undefined;
  if (exOk && !inOk) return existingPt;
  if (inOk && !exOk) return incomingPt;
  const exVer = Number(existingPt.state_ver || 0);
  const inVer = Number(incomingPt.state_ver || 0);
  const exTs = Number(existingPt.updated_ts || 0);
  const inTs = Number(incomingPt.updated_ts || 0);
  let pick = inVer > exVer ? incomingPt : (exVer > inVer ? existingPt : (inTs >= exTs ? incomingPt : existingPt));
  const other = pick === incomingPt ? existingPt : incomingPt;
  if (!pick.arena && other && other.arena && typeof other.arena === "object" && inVer === exVer) {
    pick = Object.assign({}, pick, { arena: other.arena });
  }
  if (!pick.pending_dip_entries && other && other.pending_dip_entries && typeof other.pending_dip_entries === "object" && inVer === exVer) {
    return Object.assign({}, pick, { pending_dip_entries: other.pending_dip_entries });
  }
  return pick;
}

function _ppSignedUsd(v) {
  const n = Number(v || 0);
  return (n >= 0 ? "+" : "-") + "$" + Math.abs(n).toFixed(2);
}

function _ppPositionValue(p) {
  if (!p || typeof p !== "object") return 0;
  const rem = Number(p.remaining_stake_usd || 0);
  if (rem <= 0) return 0;
  if (p.market === "memes") {
    const ent = Number(p.entry_fill_mcap || p.entry_mcap || 0);
    const cur = Number(p.cur_mcap || ent);
    return ent > 0 && cur > 0 ? Math.max(0, rem * (cur / ent)) : rem;
  }
  if (p.market === "hyperliquid") {
    const ent = Number(p.entry_fill_px || p.entry_px || 0);
    const cur = Number(p.cur_px || ent);
    const lev = Number(p.lev || 2);
    const sgn = String(p.side || "LONG").toUpperCase() === "LONG" ? 1 : -1;
    return ent > 0 && cur > 0 ? Math.max(0, rem * (1 + ((cur - ent) / ent) * sgn * lev)) : rem;
  }
  if (p.market === "polymarket") {
    const sh = Number(p.remaining_shares || 0);
    const px = Math.max(0, Math.min(1, Number(p.cur_px || p.entry_fill_px || 0)));
    return Math.max(0, sh * px);
  }
  return rem;
}

function formatPaperDashboardHtml(pt) {
  if (!pt || typeof pt !== "object" || !pt.portfolios || typeof pt.portfolios !== "object") {
    return (
      "📊 <b>PAPER AUTO-TRADER</b> · <code>$50 × 3</code>\n" +
      "<blockquote>Waiting for first sync from the scanner (usually &lt;1 min after boot).</blockquote>"
    );
  }
  const initDef = Number(pt.initial_usd || 50);
  const statusLbl = pt.paused ? "⏸ PAUSED" : "🟢 ACTIVE";
  const lines = [`📊 <b>PAPER AUTO-TRADER</b> · <code>$${initDef.toFixed(0)} × 3</code> · ${statusLbl}`];
  const labels = { memes: "MEMES", hyperliquid: "HL", polymarket: "PM" };
  const openMap = pt.open_positions && typeof pt.open_positions === "object" ? pt.open_positions : {};
  const openVals = Object.values(openMap).filter((p) => p && typeof p === "object");
  let totInit = 0;
  let totEq = 0;
  for (const m of ["memes", "hyperliquid", "polymarket"]) {
    const pf = pt.portfolios[m] && typeof pt.portfolios[m] === "object" ? pt.portfolios[m] : {};
    const initU = Number(pf.initial_usd || initDef);
    const cashU = Number(pf.cash_usd || 0);
    const mOpen = openVals.filter((p) => p.market === m);
    const openVal = mOpen.reduce((acc, p) => acc + _ppPositionValue(p), 0);
    const eqU = Math.max(0, cashU + openVal);
    const pnlU = eqU - initU;
    const pnlPct = (pnlU / Math.max(1, initU)) * 100;
    const wins = Number(pf.wins || 0);
    const losses = Number(pf.losses || 0);
    const nTr = wins + losses;
    const wr = nTr > 0 ? (wins / nTr) * 100 : 0;
    const gw = Number(pf.gross_win_usd || 0);
    const gl = Number(pf.gross_loss_usd || 0);
    const pfStr = gl > 0 ? (gw / gl).toFixed(2) : (gw > 0 ? "∞" : "—");
    const fees = Number(pf.fees_paid_usd || 0);
    const lockS = pf.daily_locked ? " · 🛑 DAY LOCK" : "";
    totInit += initU;
    totEq += eqU;
    lines.push(
      `<blockquote><b>${labels[m]}</b> · <code>$${eqU.toFixed(2)}</code> (<b>${_ppSignedUsd(pnlU)}</b> / <code>${pnlPct >= 0 ? "+" : ""}${pnlPct.toFixed(1)}%</code>)${lockS}\n` +
      `<code>${wins}W/${losses}L</code> (<code>${wr.toFixed(0)}%</code> WR) · PF <code>${pfStr}</code> · Fees <code>$${fees.toFixed(2)}</code> · Open <code>${mOpen.length}</code></blockquote>`
    );
  }
  const totPnl = totEq - totInit;
  const totPct = (totPnl / Math.max(1, totInit)) * 100;
  lines.push(`<b>TOTAL</b> <code>$${totInit.toFixed(0)} → $${totEq.toFixed(2)}</code> (<b>${_ppSignedUsd(totPnl)}</b> / <code>${totPct >= 0 ? "+" : ""}${totPct.toFixed(1)}%</code>)`);
  if (openVals.length > 0) {
    const opLines = openVals.slice(0, 6).map((p) => {
      const mkt = labels[p.market] || "?";
      const sym = escHtml(String(p.symbol || "TOKEN").slice(0, 16));
      const val = _ppPositionValue(p);
      const bas = Math.max(0.01, Number(p.remaining_stake_usd || p.initial_stake_usd || 1));
      const upct = ((val - bas) / bas) * 100;
      return `• <code>${mkt}</code> <b>${sym}</b> <code>$${val.toFixed(2)}</code> (${upct >= 0 ? "+" : ""}${upct.toFixed(1)}%)`;
    });
    lines.push("<b>Open</b>\n" + opLines.join("\n"));
  }
  const manMap = pt.manual_positions && typeof pt.manual_positions === "object" ? pt.manual_positions : {};
  const manVals = Object.values(manMap).filter((p) => p && typeof p === "object");
  if (manVals.length > 0) {
    const chTags = { solana: "SOL", base: "BASE", bsc: "BSC", ethereum: "ETH", xlayer: "XLAYER", ink: "INK" };
    const mpLines = manVals.slice(0, 4).map((p) => {
      const chTag = chTags[String(p.chain || "").toLowerCase()] || String(p.chain || "?").toUpperCase().slice(0, 6);
      const sym = escHtml(String(p.symbol || "TOKEN").slice(0, 16));
      const val = _ppPositionValue(p);
      const bas = Math.max(0.01, Number(p.remaining_stake_usd || p.initial_stake_usd || 1));
      const upct = ((val - bas) / bas) * 100;
      return `• <code>${escHtml(chTag)}</code> <b>${sym}</b> <code>$${val.toFixed(2)}</code> (${upct >= 0 ? "+" : ""}${upct.toFixed(1)}%)`;
    });
    lines.push("<b>Manual Sandbox</b>\n" + mpLines.join("\n"));
  }
  const dipMap = pt.pending_dip_entries && typeof pt.pending_dip_entries === "object" ? pt.pending_dip_entries : {};
  const dipVals = Object.values(dipMap).filter((p) => p && typeof p === "object");
  if (dipVals.length > 0) {
    const dwNames = dipVals.slice(0, 4).map((p) => `$${escHtml(String(p.symbol || "TOKEN").slice(0, 12))}`);
    lines.push("⏳ <b>Watching dips:</b> " + dwNames.join(", "));
  }
  if (pt.arena && typeof pt.arena === "object") {
    const entries = Object.entries(pt.arena).filter(([, v]) => v && typeof v === "object" && v.portfolios);
    if (entries.length > 0) {
      const _totRow = (obj, name) => {
        const iDef = Number(obj.initial_usd || initDef);
        const oMap = obj.open_positions && typeof obj.open_positions === "object" ? obj.open_positions : {};
        const oVals = Object.values(oMap).filter((p) => p && typeof p === "object");
        let ti = 0; let te = 0; let ww = 0; let ll = 0;
        for (const mk of ["memes", "hyperliquid", "polymarket"]) {
          const pfx = obj.portfolios && typeof obj.portfolios[mk] === "object" ? obj.portfolios[mk] : {};
          ti += Number(pfx.initial_usd || iDef);
          const ov = oVals.filter((p) => p.market === mk).reduce((a, p) => a + _ppPositionValue(p), 0);
          te += Math.max(0, Number(pfx.cash_usd || 0) + ov);
          ww += Number(pfx.wins || 0);
          ll += Number(pfx.losses || 0);
        }
        const tp = te - ti;
        return `• <b>${escHtml(String(name).slice(0, 14))}</b> <code>$${te.toFixed(2)}</code> (${_ppSignedUsd(tp)}) · <code>${ww}W/${ll}L</code> · Open <code>${oVals.length}</code>`;
      };
      const aLines = [_totRow(pt, "Champ")];
      for (const [cid, cObj] of entries) {
        aLines.push(_totRow(cObj, String(cObj.label || cid)));
      }
      lines.push("⚔️ <b>ARENA</b>\n" + aLines.join("\n"));
    }
  }
  lines.push("<i>DM tip: type <code>portfolio</code> or <code>status</code> anytime (0 KV writes).</i>");
  return lines.join("\n");
}

function formatPaperTradesHtml(pt, limit = 12) {
  const lines = [`📜 <b>RECENT PAPER TRADES</b> · <code>last ${limit}</code>`];
  const rawAuto = pt && Array.isArray(pt.closed_trades) ? pt.closed_trades : [];
  const rawMan = pt && Array.isArray(pt.manual_closed_trades) ? pt.manual_closed_trades : [];
  const combined = rawAuto.concat(rawMan).filter((t) => t && typeof t === "object");
  combined.sort((a, b) => Number(a.closed_at || 0) - Number(b.closed_at || 0));
  const items = combined.slice(-limit).reverse();
  if (items.length === 0) {
    lines.push("<blockquote>No closed paper trades yet — waiting for live signals.</blockquote>");
    return lines.join("\n");
  }
  const labels = { memes: "MEMES", hyperliquid: "HL", polymarket: "PM" };
  const rows = items.map((tr) => {
    const dt = new Date(Number(tr.closed_at || 0) * 1000);
    const ts = `${String(dt.getUTCMonth() + 1).padStart(2, "0")}-${String(dt.getUTCDate()).padStart(2, "0")} ${String(dt.getUTCHours()).padStart(2, "0")}:${String(dt.getUTCMinutes()).padStart(2, "0")}`;
    const mkt = labels[tr.market] || "?";
    const sym = escHtml(String(tr.symbol || "TOKEN").slice(0, 14));
    const pnl = Number(tr.pnl_usd || 0);
    const roi = Number(tr.roi_pct || 0);
    const rsn = escHtml(String(tr.reason || "CLOSE").slice(0, 14));
    const ico = pnl >= 0 ? "🟢" : "🔴";
    const manTag = String(tr.setup || "").toLowerCase() === "manual_dm" ? " <code>[M]</code>" : "";
    const jupN = tr.jup_rt_pct !== null && tr.jup_rt_pct !== undefined && tr.jup_rt_pct !== "" ? Number(tr.jup_rt_pct) : NaN;
    const jupS = Number.isFinite(jupN) ? ` · Jup ${jupN.toFixed(1)}%` : "";
    return `${ico} <code>${ts}</code> <code>${mkt}</code> <b>${sym}</b>${manTag} · <code>${_ppSignedUsd(pnl)}</code> (<code>${roi >= 0 ? "+" : ""}${roi.toFixed(0)}%</code>) · <i>${rsn}</i>${jupS}`;
  });
  lines.push("<blockquote>" + rows.join("\n") + "</blockquote>");
  return lines.join("\n");
}

function formatPaperArenaHtml(pt, minTarget = 30) {
  if (!pt || typeof pt !== "object" || !pt.portfolios) {
    return "⚔️ <b>SHADOW ARENA</b>\n<blockquote>Waiting for first sync from the scanner.</blockquote>";
  }
  const initDef = Number(pt.initial_usd || 50);
  const profiles = [[String(pt.label || "Champion"), pt]];
  const dipMap = pt.pending_dip_entries && typeof pt.pending_dip_entries === "object" ? pt.pending_dip_entries : {};
  const dipVals = Object.values(dipMap).filter((p) => p && typeof p === "object");
  if (dipVals.length > 0) {
    const dwNames = dipVals.slice(0, 4).map((p) => `$${escHtml(String(p.symbol || "TOKEN").slice(0, 12))}`);
    lines.push("⏳ <b>Watching dips:</b> " + dwNames.join(", "));
  }
  if (pt.arena && typeof pt.arena === "object") {
    for (const [cid, cObj] of Object.entries(pt.arena)) {
      if (cObj && typeof cObj === "object" && cObj.portfolios) {
        profiles.push([String(cObj.label || cid), cObj]);
      }
    }
  }
  const lines = [`⚔️ <b>SHADOW ARENA</b> · <code>${initDef.toFixed(0)} × 3</code>`];
  const autoCounts = [];
  for (const [lbl, obj] of profiles) {
    const oMap = obj.open_positions && typeof obj.open_positions === "object" ? obj.open_positions : {};
    const oVals = Object.values(oMap).filter((p) => p && typeof p === "object");
    const eqMap = {};
    let ti = 0; let te = 0; let ww = 0; let ll = 0;
    for (const mk of ["memes", "hyperliquid", "polymarket"]) {
      const pfx = obj.portfolios && typeof obj.portfolios[mk] === "object" ? obj.portfolios[mk] : {};
      ti += Number(pfx.initial_usd || initDef);
      const ov = oVals.filter((p) => p.market === mk).reduce((a, p) => a + _ppPositionValue(p), 0);
      const eqM = Math.max(0, Number(pfx.cash_usd || 0) + ov);
      eqMap[mk] = eqM;
      te += eqM;
      ww += Number(pfx.wins || 0);
      ll += Number(pfx.losses || 0);
    }
    const cList = Array.isArray(obj.closed_trades) ? obj.closed_trades : [];
    const autoN = cList.filter((t) => t && String(t.setup || "").toLowerCase() !== "manual_dm").length;
    autoCounts.push(autoN);
    lines.push(
      `<blockquote><b>${escHtml(lbl.slice(0, 20))}</b> · <code>$${te.toFixed(2)}</code> (<b>${_ppSignedUsd(te - ti)}</b>)\n` +
      `M $${eqMap.memes.toFixed(1)} · HL $${eqMap.hyperliquid.toFixed(1)} · PM $${eqMap.polymarket.toFixed(1)}\n` +
      `<code>${ww}W/${ll}L</code> · auto <code>${autoN}</code> · Open <code>${oVals.length}</code></blockquote>`
    );
  }
  const prog = autoCounts.length > 0 ? Math.min(...autoCounts) : 0;
  lines.push(`<b>Tribunal Progress:</b> <code>${prog}/${minTarget}</code> auto-trades per profile`);
  return lines.join("\n");
}

function buildPaperDashboardMarkup(pt, confirmReset = false, activeTab = "overview") {
  if (confirmReset) {
    return {
      inline_keyboard: [[
        { text: "⚠️ Confirm Reset $50", callback_data: "pp:reset_yes" },
        { text: "↩️ Cancel", callback_data: "pp:reset_cancel" },
      ]],
    };
  }
  const tab = (activeTab === "trades" || activeTab === "arena") ? activeTab : "overview";
  const paused = Boolean(pt && pt.paused);
  return {
    inline_keyboard: [
      [
        { text: (tab === "overview" ? "• " : "") + "📊 Overview", callback_data: "pp:tab:overview" },
        { text: (tab === "trades" ? "• " : "") + "📜 Trades", callback_data: "pp:tab:trades" },
        { text: (tab === "arena" ? "• " : "") + "⚔️ Arena", callback_data: "pp:tab:arena" },
      ],
      [
        { text: "🔄 Refresh", callback_data: `pp:refresh:${tab}` },
        { text: paused ? "▶️ Resume" : "⏸ Pause", callback_data: "pp:toggle" },
        { text: "🗑 Reset $50", callback_data: "pp:reset" },
      ],
    ],
  };
}

function formatOpsStatusHtml(hb, ds, env, nowSec = Math.floor(Date.now() / 1000)) {
  const hbTs = hb && typeof hb === "object" ? Number(hb.ts || 0) : 0;
  const ageSec = hbTs > 0 ? Math.max(0, nowSec - hbTs) : -1;
  const hbIco = ageSec < 0 ? "⚪" : (ageSec < 720 ? "🟢" : (ageSec < 1500 ? "🟡" : "🔴"));
  const ageLbl = ageSec < 0 ? "none" : (ageSec >= 60 ? `${Math.round(ageSec / 60)}m ago` : `${Math.round(ageSec)}s ago`);
  const dsObj = ds && typeof ds === "object" ? ds : {};
  let dsKb = "0.0";
  try { dsKb = (JSON.stringify(dsObj).length / 1024).toFixed(1); } catch {}
  const ledgerCnt = dsObj.learning_ledger && typeof dsObj.learning_ledger === "object" ? Object.keys(dsObj.learning_ledger).length : 0;
  const macroObj = dsObj.macro && typeof dsObj.macro === "object" ? dsObj.macro : {};
  const hlCnt = macroObj.hl_tracked_alerts ? Object.keys(macroObj.hl_tracked_alerts).length : 0;
  const pmCnt = macroObj.pm_tracked_bets ? Object.keys(macroObj.pm_tracked_bets).length : 0;
  const pt = dsObj.paper_trader && typeof dsObj.paper_trader === "object" ? dsObj.paper_trader : {};
  const ptOpen = pt.open_positions ? Object.keys(pt.open_positions).length : 0;
  const ptClosed = Array.isArray(pt.closed_trades) ? pt.closed_trades.length : 0;
  const streams = dsObj.telemetry && dsObj.telemetry.streams && typeof dsObj.telemetry.streams === "object" ? dsObj.telemetry.streams : {};
  const stLines = Object.entries(streams).filter(([k]) => k !== "fomo_ws").map(([name, rec]) => {
    const ok = Boolean(rec && rec.ok);
    const qm = Math.round(Number(rec?.quiet_s || 0) / 60);
    const err = rec?.err ? ` · ${escHtml(String(rec.err).slice(0, 28))}` : "";
    return `${ok ? "🟢" : "🔴"} <code>${escHtml(name.replace("evm_wss:", "").toUpperCase())}</code> quiet <code>${qm}m</code>${err}`;
  });
  const wdArmed = Boolean(env && env.GH_PAT);
  const lines = [
    `🩺 <b>HEX // OPS STATUS</b> · ${hbIco} <code>${ageLbl}</code>`,
    `<blockquote>` +
    `<b>Cycles</b> <code>${Number(hb?.cycles || 0)}</code> · <b>Alerts</b> <code>${Number(hb?.alerts_sent || 0)}</code> · <b>DB</b> <code>${Number(hb?.fomo_db_count || 0)}</code>\n` +
    `<b>State</b> <code>${dsKb} KB / 1024 KB</code> · <b>Ledger</b> <code>${ledgerCnt}</code>\n` +
    `<b>Macro</b> HL <code>${hlCnt}</code> / PM <code>${pmCnt}</code> · <b>Paper</b> v<code>${Number(pt.state_ver || 0)}</code> (${ptOpen} open / ${ptClosed} closed)\n` +
    `<b>Watchdog</b> ${wdArmed ? "🟢 Auto-Restart ARMED (GH_PAT)" : "🟡 DM-Only (add GH_PAT)"}` +
    `</blockquote>`,
  ];
  if (stLines.length > 0) {
    lines.push("<b>Streams</b>\n" + stLines.join("\n"));
  }
  return lines.join("\n");
}

function buildOpsStatusMarkup(env) {
  const row = [
    { text: "🔄 Refresh", callback_data: "wd:status" },
    { text: "📊 Portfolio", callback_data: "pp:dash" },
  ];
  if (env && env.GH_PAT) {
    row.push({ text: "⚡ Restart Bot", callback_data: "wd:restart" });
  }
  return { inline_keyboard: [row] };
}

function mergeMacroState(existingMacro, incomingMacro, nowSec = Math.floor(Date.now() / 1000)) {
  const ex = existingMacro && typeof existingMacro === "object" ? existingMacro : {};
  const inc = incomingMacro && typeof incomingMacro === "object" ? incomingMacro : {};
  if (!Object.keys(ex).length) return Object.assign({}, inc);
  if (!Object.keys(inc).length) return Object.assign({}, ex);
  const out = Object.assign({}, ex, inc);

  // 1. cooldowns (union Math.max, prune > 48h, cap 400)
  const cds = {};
  for (const src of [ex.cooldowns, inc.cooldowns]) {
    if (!src || typeof src !== "object") continue;
    for (const [k, v] of Object.entries(src)) {
      const ts = Number(v || 0);
      if (Number.isFinite(ts) && ts > 0 && (nowSec - ts) <= 48 * 3600) {
        if (!cds[k] || ts > cds[k]) cds[k] = ts;
      }
    }
  }
  const cdEnt = Object.entries(cds).sort((a, b) => b[1] - a[1]).slice(0, 400);
  out.cooldowns = Object.fromEntries(cdEnt);

  // 2. pm_resolved_keys (union Math.max, prune > 14d, cap 300)
  const rks = {};
  for (const src of [ex.pm_resolved_keys, inc.pm_resolved_keys]) {
    if (!src || typeof src !== "object") continue;
    for (const [k, v] of Object.entries(src)) {
      const ts = Number(v || 0);
      if (Number.isFinite(ts) && ts > 0 && (nowSec - ts) <= 14 * 86400) {
        if (!rks[k] || ts > rks[k]) rks[k] = ts;
      }
    }
  }
  const rkEnt = Object.entries(rks).sort((a, b) => b[1] - a[1]).slice(0, 300);
  out.pm_resolved_keys = Object.fromEntries(rkEnt);

  // 3. pm_shock_count_24h (union timestamps <= 24h, dedup <= 60s, cap 6)
  const shocks = {};
  for (const src of [ex.pm_shock_count_24h, inc.pm_shock_count_24h]) {
    if (!src || typeof src !== "object") continue;
    for (const [k, arr] of Object.entries(src)) {
      if (!Array.isArray(arr)) continue;
      if (!shocks[k]) shocks[k] = [];
      for (const tv of arr) {
        const ts = Number(tv || 0);
        if (!Number.isFinite(ts) || ts <= 0 || (nowSec - ts) > 86400) continue;
        if (!shocks[k].some((x) => Math.abs(x - ts) <= 60)) shocks[k].push(ts);
      }
    }
  }
  for (const k of Object.keys(shocks)) {
    shocks[k].sort((a, b) => a - b);
    shocks[k] = shocks[k].slice(-6);
    if (!shocks[k].length) delete shocks[k];
  }
  out.pm_shock_count_24h = shocks;

  // 4. pm_last_alert_prob (merge preserving existing when incoming missing)
  const probs = Object.assign({}, (ex.pm_last_alert_prob && typeof ex.pm_last_alert_prob === "object") ? ex.pm_last_alert_prob : {});
  if (inc.pm_last_alert_prob && typeof inc.pm_last_alert_prob === "object") {
    for (const [k, v] of Object.entries(inc.pm_last_alert_prob)) {
      const p = Number(v);
      if (Number.isFinite(p) && p > 0) probs[k] = p;
    }
  }
  out.pm_last_alert_prob = probs;

  // 5. pm_seen_txs (union, last 150) & pm_last_trade_ts (max) & pulse slot/msg_id
  const txSeen = new Set();
  const txList = [];
  for (const src of [ex.pm_seen_txs, inc.pm_seen_txs]) {
    if (!Array.isArray(src)) continue;
    for (const t of src) {
      const s = String(t || "");
      if (s && !txSeen.has(s)) {
        txSeen.add(s);
        txList.push(s);
      }
    }
  }
  out.pm_seen_txs = txList.slice(-150);
  out.pm_last_trade_ts = Math.max(Number(ex.pm_last_trade_ts || 0), Number(inc.pm_last_trade_ts || 0));
  const exSlot = String(ex.last_market_pulse_slot || "");
  const incSlot = String(inc.last_market_pulse_slot || "");
  out.last_market_pulse_slot = incSlot > exSlot ? incSlot : exSlot;
  out.last_market_pulse_msg_id = Math.max(Number(ex.last_market_pulse_msg_id || 0), Number(inc.last_market_pulse_msg_id || 0));

  // 6. pm_tracked_bets (union excluding resolved, OR sticky flags, union milestones_sent)
  const bets = {};
  const exBets = ex.pm_tracked_bets && typeof ex.pm_tracked_bets === "object" ? ex.pm_tracked_bets : {};
  const incBets = inc.pm_tracked_bets && typeof inc.pm_tracked_bets === "object" ? inc.pm_tracked_bets : {};
  for (const src of [exBets, incBets]) {
    for (const [k, bv] of Object.entries(src)) {
      if (!bv || typeof bv !== "object" || out.pm_resolved_keys[k]) continue;
      if (!bets[k]) {
        bets[k] = Object.assign({}, bv);
      } else {
        const cur = bets[k];
        if (bv.odds_shift_12c_sent) cur.odds_shift_12c_sent = true;
        if (bv.player_exited) cur.player_exited = true;
        const msSet = new Set();
        for (const m of (Array.isArray(cur.milestones_sent) ? cur.milestones_sent : [])) msSet.add(Number(m));
        for (const m of (Array.isArray(bv.milestones_sent) ? bv.milestones_sent : [])) msSet.add(Number(m));
        if (msSet.size > 0) cur.milestones_sent = Array.from(msSet).filter(Number.isFinite).sort((a, b) => a - b);
      }
    }
  }
  const sortedBets = Object.entries(bets)
    .sort((a, b) => Number(b[1]?.entry_ts || b[1]?.ts || 0) - Number(a[1]?.entry_ts || a[1]?.ts || 0))
    .slice(0, 60);
  out.pm_tracked_bets = Object.fromEntries(sortedBets);

  // 7. hl_closed_keys (14d tombstone) & hl_tracked_alerts (union excluding closed, newest 50)
  const hlClosed = {};
  for (const src of [ex.hl_closed_keys, inc.hl_closed_keys]) {
    if (!src || typeof src !== "object") continue;
    for (const [k, v] of Object.entries(src)) {
      const ts = Number(v || 0);
      if (Number.isFinite(ts) && ts > 0 && (nowSec - ts) <= 14 * 86400) {
        if (!hlClosed[k] || ts > hlClosed[k]) hlClosed[k] = ts;
      }
    }
  }
  const hlTr = {};
  for (const src of [ex.hl_tracked_alerts, inc.hl_tracked_alerts]) {
    if (!src || typeof src !== "object") continue;
    for (const [k, hv] of Object.entries(src)) {
      if (!hv || typeof hv !== "object" || Number(hv.msg_id || 0) <= 0) continue;
      const hvTs = Number(hv.entry_ts || 0);
      const clTs = Number(hlClosed[k] || 0);
      if (clTs > 0 && hvTs <= clTs) continue;
      if (clTs > 0 && hvTs > clTs) delete hlClosed[k];
      if (!hlTr[k]) hlTr[k] = Object.assign({}, hv);
      else {
        const curH = hlTr[k];
        const msSet = new Set();
        for (const m of (Array.isArray(curH.milestones_sent) ? curH.milestones_sent : [])) msSet.add(Number(m));
        for (const m of (Array.isArray(hv.milestones_sent) ? hv.milestones_sent : [])) msSet.add(Number(m));
        if (msSet.size > 0) curH.milestones_sent = Array.from(msSet).filter(Number.isFinite).sort((a, b) => a - b);
      }
    }
  }
  out.hl_closed_keys = Object.fromEntries(Object.entries(hlClosed).sort((a, b) => b[1] - a[1]).slice(0, 200));
  out.hl_tracked_alerts = Object.fromEntries(
    Object.entries(hlTr).sort((a, b) => Number(b[1]?.entry_ts || 0) - Number(a[1]?.entry_ts || 0)).slice(0, 50)
  );
  return out;
}

function mergeDedupStateForKv(existingState, incomingState, nowSec = Math.floor(Date.now() / 1000)) {
  if (!incomingState || typeof incomingState !== "object") return incomingState;
  const merged = Object.assign({}, incomingState);
  const existingLedger = existingState && typeof existingState === "object" ? existingState.learning_ledger : null;
  merged.learning_ledger = mergeLearningLedger(existingLedger, incomingState.learning_ledger);
  const existingApex = existingState && typeof existingState === "object" ? existingState.apex_seen : null;
  merged.apex_seen = mergeApexSeen(existingApex, incomingState.apex_seen, nowSec);
  const existingPt = existingState && typeof existingState === "object" ? existingState.paper_trader : null;
  const mergedPt = mergePaperTraderState(existingPt, incomingState.paper_trader);
  if (mergedPt) merged.paper_trader = mergedPt;
  const existingMacro = existingState && typeof existingState === "object" ? existingState.macro : null;
  if (existingMacro || incomingState.macro) {
    merged.macro = mergeMacroState(existingMacro, incomingState.macro, nowSec);
  }
  const exDig = existingState && typeof existingState === "object" ? String(existingState.last_digest_day || "") : "";
  const inDig = String(incomingState.last_digest_day || "");
  if (exDig || inDig) merged.last_digest_day = inDig > exDig ? inDig : exDig;
  const exTs = existingState && typeof existingState === "object" ? Number(existingState.saved_ts || 0) : 0;
  const inTs = Number(incomingState.saved_ts || 0);
  merged.saved_ts = Math.max(exTs, inTs, Number(nowSec || 0));
  return merged;
}

async function getD1KvRow(env, key) {
  try {
    const row = await env.DB.prepare("SELECT value_json, updated_at FROM kv_state WHERE key = ?").bind(String(key)).first();
    if (!row || !row.value_json) return null;
    try {
      return { val: JSON.parse(row.value_json), updated_at: Number(row.updated_at || 0) };
    } catch {
      return null;
    }
  } catch (err) {
    console.error(JSON.stringify({ event: "kv_d1_row_read_error", key, err: String(err) }));
    return null;
  }
}

async function getD1FirstKvJson(env, key, fallback = null) {
  const row = await getD1KvRow(env, key);
  if (row && row.val !== null && row.val !== undefined) return row.val;
  if (env.EDGE_KV && isHotKvKey(key)) {
    try {
      const kvVal = await env.EDGE_KV.get("kv:" + String(key), "json");
      if (kvVal !== null && kvVal !== undefined) return kvVal;
    } catch (err) {
      console.error(JSON.stringify({ event: "edge_kv_read_error", key, err: String(err) }));
    }
  }
  return fallback;
}

function dedupStateTimestamp(obj, updatedAt = 0) {
  if (!obj || typeof obj !== "object") return Number(updatedAt || 0);
  const s = Number(obj.saved_ts || 0);
  if (s > 0) return s;
  const b = obj.telemetry && typeof obj.telemetry === "object" ? Number(obj.telemetry.bucket_ts || 0) : 0;
  if (b > 0) return b;
  return Number(updatedAt || 0);
}

async function getFresherDedupState(env) {
  let kvVal = null;
  const kvProm = env.EDGE_KV
    ? env.EDGE_KV.get("kv:dedup_state", "json").catch((err) => {
        console.error(JSON.stringify({ event: "edge_kv_read_error", key: "dedup_state", err: String(err) }));
        return null;
      })
    : Promise.resolve(null);
  const [kvRes, d1Row] = await Promise.all([kvProm, getD1KvRow(env, "dedup_state")]);
  kvVal = kvRes && typeof kvRes === "object" ? kvRes : null;
  const d1Val = d1Row && d1Row.val && typeof d1Row.val === "object" ? d1Row.val : null;
  if (!kvVal && !d1Val) return null;
  if (kvVal && !d1Val) return kvVal;
  if (d1Val && !kvVal) return d1Val;
  const kvTs = dedupStateTimestamp(kvVal, 0);
  const d1Ts = dedupStateTimestamp(d1Val, d1Row ? d1Row.updated_at : 0);
  const newer = d1Ts >= kvTs ? d1Val : kvVal;
  const older = d1Ts >= kvTs ? kvVal : d1Val;
  const out = Object.assign({}, newer);
  out.learning_ledger = mergeLearningLedger(older.learning_ledger, newer.learning_ledger);
  out.apex_seen = mergeApexSeen(older.apex_seen, newer.apex_seen);
  const mergedPt = mergePaperTraderState(older.paper_trader, newer.paper_trader);
  if (mergedPt) out.paper_trader = mergedPt;
  if (older.macro || newer.macro) {
    out.macro = mergeMacroState(older.macro, newer.macro, Math.floor(Date.now() / 1000));
  }
  const oDig = String(older.last_digest_day || "");
  const nDig = String(newer.last_digest_day || "");
  if (oDig || nDig) out.last_digest_day = nDig > oDig ? nDig : oDig;
  out.saved_ts = Math.max(kvTs, d1Ts);
  return out;
}

async function putHotKv(env, key, val, ttlSec = 259200) {
  if (!env.EDGE_KV || !isHotKvKey(key)) return false;
  try {
    let toStore = val;
    if (String(key) === "dedup_state") {
      let existing = null;
      try {
        existing = await env.EDGE_KV.get("kv:dedup_state", "json");
      } catch (err) {
        existing = null;
      }
      toStore = mergeDedupStateForKv(existing, val);
    }
    await env.EDGE_KV.put("kv:" + String(key), JSON.stringify(toStore), { expirationTtl: ttlSec });
    return true;
  } catch (err) {
    console.error(JSON.stringify({ event: "edge_kv_write_error", key, err: String(err) }));
    return false;
  }
}

function stripHtmlPlain(s) {
  return String(s || "")
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<\/(p|div|blockquote)>/gi, "\n")
    .replace(/<[^>]+>/g, "")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, "\"")
    .replace(/&#39;/g, "'")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function guessGeckoNetwork(isSol, textHint) {
  if (isSol) return "solana";
  const t = String(textHint || "").toUpperCase();
  if (/\bBSC\b|\bBNB\b/.test(t)) return "bsc";
  if (/\bETH(?:EREUM)?\b/.test(t)) return "eth";
  if (/\bBASE\b/.test(t)) return "base";
  if (/\bXLAYER\b|\bX[\s-]?LAYER\b/.test(t)) return "x-layer";
  if (/\bINK\b/.test(t)) return "ink";
  return "base";
}

async function getKvJson(env, key, fallback = null) {
  if (env.EDGE_KV && isHotKvKey(key)) {
    try {
      const kvVal = await env.EDGE_KV.get("kv:" + String(key), "json");
      if (kvVal !== null && kvVal !== undefined) return kvVal;
    } catch (err) {
      console.error(JSON.stringify({ event: "edge_kv_read_error", key, err: String(err) }));
    }
  }
  try {
    const row = await env.DB.prepare("SELECT value_json FROM kv_state WHERE key = ?").bind(key).first();
    if (!row || !row.value_json) return fallback;
    try { return JSON.parse(row.value_json); } catch { return fallback; }
  } catch (err) {
    console.error(JSON.stringify({ event: "kv_read_error", key, err: String(err) }));
    return fallback;
  }
}

function isD1QuotaErr(err) {
  const s = String(err || "").toLowerCase();
  return s.includes("7500") || s.includes("exceeded") || s.includes("write limit");
}

async function setKvJson(env, key, val) {
  const now = Math.floor(Date.now() / 1000);
  const kvOk = await putHotKv(env, key, val);
  try {
    await env.DB.prepare(
      "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
    ).bind(key, JSON.stringify(val), now).run();
    return true;
  } catch (err) {
    if (!isD1QuotaErr(err) || !kvOk) {
      console.error(JSON.stringify({ event: "kv_write_error", key, err: String(err) }));
    }
    return kvOk;
  }
}

async function enqueueCommand(env, kind, payload) {
  const now = Math.floor(Date.now() / 1000);
  try {
    await env.DB.prepare("INSERT INTO pending_commands (kind, payload_json, status, created_at) VALUES (?, ?, 'pending', ?)")
      .bind(kind, JSON.stringify(payload), now).run();
    return true;
  } catch (err) {
    console.error(JSON.stringify({ event: "enqueue_error", kind, err: String(err) }));
  }
  if (!env.EDGE_KV) return false;
  try {
    const cur = (await env.EDGE_KV.get("pending_cmds", "json")) || [];
    const list = Array.isArray(cur) ? cur : [];
    const id = Date.now() * 10 + Math.floor(Math.random() * 10);
    list.push({ id, kind, payload, status: "pending", created_at: now });
    const trimmed = list.slice(-40);
    await env.EDGE_KV.put("pending_cmds", JSON.stringify(trimmed), { expirationTtl: 3600 });
    return true;
  } catch (kvErr) {
    console.error(JSON.stringify({ event: "enqueue_kv_error", kind, err: String(kvErr) }));
    return false;
  }
}

async function toggleMuteTokenDb(env, caRaw) {
  const ca = caRaw.toLowerCase();
  const nowSec = Math.floor(Date.now() / 1000);
  const muted = (await getKvJson(env, "muted_tokens", {})) || {};
  for (const [k, ts] of Object.entries(muted)) {
    if (nowSec - Number(ts || 0) > 86400) delete muted[k];
  }
  let nowMuted = false;
  if (muted[ca] && nowSec - Number(muted[ca]) <= 86400) { delete muted[ca]; nowMuted = false; }
  else { muted[ca] = nowSec; nowMuted = true; }
  await setKvJson(env, "muted_tokens", muted);
  try {
    await env.DB.prepare("UPDATE signals SET is_muted = ?, updated_at = ? WHERE ca = ?").bind(nowMuted ? 1 : 0, nowSec, ca).run();
  } catch (err) {
    console.error(JSON.stringify({ event: "mute_token_update_error", err: String(err) }));
  }
  return nowMuted;
}

async function toggleMuteTraderDb(env, handleRaw) {
  const h = handleRaw.trim().toLowerCase().replace(/^@/, "");
  const nowSec = Math.floor(Date.now() / 1000);
  const muted = (await getKvJson(env, "muted_traders", {})) || {};
  let nowMuted = false;
  if (muted[h]) { delete muted[h]; nowMuted = false; }
  else { muted[h] = nowSec; nowMuted = true; }
  await setKvJson(env, "muted_traders", muted);
  try {
    await env.DB.prepare("UPDATE traders SET is_muted = ?, updated_at = ? WHERE handle_lower = ?").bind(nowMuted ? 1 : 0, nowSec, h).run();
  } catch (err) {
    console.error(JSON.stringify({ event: "mute_trader_update_error", err: String(err) }));
  }
  return nowMuted;
}

async function handleTelegramWebhook(request, env, ctx) {
  const whSec = String(env.TG_WEBHOOK_SECRET || "").trim();
  if (!whSec) {
    return jsonResp({ ok: false, error: "webhook_not_configured" }, 503);
  }
  const hdr = String(request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "").trim();
  if (!(await timingSafeEqualStr(hdr, whSec))) {
    return jsonResp({ ok: false, error: "unauthorized" }, 403);
  }
  let update;
  try { update = await request.json(); } catch { return jsonResp({ ok: false }, 400); }
  const ownerId = String(env.OWNER_CHAT_ID || "").trim();
  const groupId = String(env.GROUP_CHAT_ID || "").trim();
  if (!ownerId && !groupId) return jsonResp({ ok: false, error: "ids_not_configured" }, 503);

  if (update.callback_query) {
    const cb = update.callback_query;
    const cbId = String(cb.id || "");
    const data = String(cb.data || "");
    const fromId = String(cb.from?.id || "");
    const msg = cb.message || {};
    const chatId = String(msg.chat?.id || "");
    const msgId = Number(msg.message_id || 0);
    const isOwner = Boolean(ownerId) && fromId === ownerId;
    const isPrivateSelf = String(msg.chat?.type || "") === "private" && Boolean(fromId) && chatId === fromId;
    const isAuthorizedChat = Boolean(chatId) && (chatId === ownerId || chatId === groupId);
    const isPosCloseCb = data.startsWith("posc:");
    if (!isAuthorizedChat && !(isPrivateSelf && isPosCloseCb)) {
      console.error(JSON.stringify({
        event: "tg_webhook_drop",
        kind: "cb",
        chat_len: chatId.length,
        owner_len: ownerId.length,
        match_chat: chatId === ownerId,
        match_from: fromId === ownerId,
      }));
      return jsonResp({ ok: true });
    }

    const isPhoto = Boolean(msg.photo && msg.photo.length > 0);
    const cardKey = `${chatId}:${msgId}`;
    const nowSec = Math.floor(Date.now() / 1000);

    // 1. Mute Trader: mt:<handle>
    if (data.startsWith("mt:")) {
      if (!isOwner) { await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Owner only" }); return jsonResp({ ok: true }); }
      const handle = data.slice(3).trim().toLowerCase().replace(/^@/, "");
      if (!/^[a-z0-9_.\-]{1,56}$/i.test(handle)) { await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid handle" }); return jsonResp({ ok: true }); }
      const nowMuted = await toggleMuteTraderDb(env, handle);
      const mk = msg.reply_markup;
      if (mk && Array.isArray(mk.inline_keyboard) && msgId) {
        const newMk = {
          inline_keyboard: mk.inline_keyboard.map((row) => row.map((btn) =>
            btn.callback_data === data
              ? { ...btn, text: nowMuted ? "Muted" : "Whale" }
              : btn
          )),
        };
        ctx.waitUntil(Promise.all([
          tgCall(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: newMk }),
          env.DB.prepare("UPDATE alert_cards SET markup_json = ?, updated_at = ? WHERE card_key = ?").bind(JSON.stringify(newMk), nowSec, cardKey).run().catch(() => {}),
        ]));
      }
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: nowMuted ? `🔇 @${handle} muted from solo feed` : `🔔 @${handle} unmuted`,
      });
      return jsonResp({ ok: true });
    }

    // 2. Mute Token: mute:<ca>
    if (data.startsWith("mute:")) {
      if (!isOwner) { await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Owner only" }); return jsonResp({ ok: true }); }
      const ca = data.slice(5).trim();
      if (!/^(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})$/.test(ca)) { await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid token address" }); return jsonResp({ ok: true }); }
      const nowMuted = await toggleMuteTokenDb(env, ca.toLowerCase());
      const mk = msg.reply_markup;
      if (mk && Array.isArray(mk.inline_keyboard) && msgId) {
        const newMk = {
          inline_keyboard: mk.inline_keyboard.map((row) => row.map((btn) =>
            btn.callback_data === data
              ? { ...btn, text: nowMuted ? "Muted" : "Mute" }
              : btn
          )),
        };
        ctx.waitUntil(Promise.all([
          tgCall(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: newMk }),
          env.DB.prepare("UPDATE alert_cards SET markup_json = ?, updated_at = ? WHERE card_key = ?").bind(JSON.stringify(newMk), nowSec, cardKey).run().catch(() => {}),
        ]));
      }
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: nowMuted ? "🔕 Token muted for 24h" : "🔔 Token unmuted — alerts active",
      });
      return jsonResp({ ok: true });
    }

    // 3. Digest Tabs: dig:<coins|traders|macro>
    if (data.startsWith("dig:")) {
      const tab = data.slice(4).trim();
      if (tab !== "coins" && tab !== "traders" && tab !== "macro") {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Tab removed" });
        return jsonResp({ ok: true });
      }
      let digestState = msgId ? await getKvJson(env, `digest_msg:${msgId}`, null) : null;
      if (!digestState?.tabs?.[tab]) {
        const latest = await getKvJson(env, "digest_latest", null);
        if (latest?.tabs?.[tab] && Array.isArray(latest.msg_ids) && latest.msg_ids.includes(msgId)) {
          digestState = latest;
        }
      }
      const tabHtml = digestState?.tabs?.[tab];
      if (tabHtml && msgId) {
        const specs = [["coins", "Coins"], ["traders", "Traders"], ["macro", "Macro & PM"]];
        const kb = { inline_keyboard: [specs.map(([k, lbl]) => { const b = { text: lbl, callback_data: `dig:${k}` }; if (k === tab) b.style = "primary"; return b; })] };
        const method = isPhoto ? "editMessageCaption" : "editMessageText";
        const body = isPhoto
          ? { chat_id: chatId, message_id: msgId, caption: tabHtml, parse_mode: "HTML", reply_markup: kb }
          : { chat_id: chatId, message_id: msgId, text: tabHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: kb };
        await tgCall(env, method, body);
        const toast = tab === "coins" ? "24h Coins" : (tab === "traders" ? "Top Traders" : "Hyperliquid & Polymarket");
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toast });
        return jsonResp({ ok: true });
      }
      const enqOk = await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: enqOk ? "⏳ Loading tab..." : "⏳ Temporarily busy — retry in a moment" });
      return jsonResp({ ok: true });
    }

    // 4. Legacy flw: -> graceful toast; Instant Card Tab hld:<ca> -> Holders ↔ Overview
    if (data.startsWith("flw:")) {
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Flow tab removed — use Overview / Holders" });
      return jsonResp({ ok: true });
    }
    if (data.startsWith("hld:")) {
      if (!isOwner) {
        const waitSec = checkActionCooldown(`hld:${cardKey}:${fromId}`, 10_000, Date.now());
        if (waitSec > 0) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Holders busy · wait ${waitSec}s` });
          return jsonResp({ ok: true });
        }
      }
      const caRaw = normCa(data.slice(4));
      const caDb = caRaw.toLowerCase();
      const [card, snap] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first().catch(() => null),
        env.DB.prepare("SELECT * FROM token_snapshots WHERE ca = ?").bind(caDb).first().catch(() => null),
      ]);
      const targetBq = snap?.holders_html;
      if (card?.overview_html && targetBq && msgId) {
        const updatedHtml = replaceMainBlockquote(card.overview_html, targetBq);
        const curMk = msg.reply_markup || safeJsonParse(card.markup_json, null);
        const newMk = patchActionRow(curMk, caRaw, { tab: "holders", dossierHandle: extractDossierHandle(card, msg) }) || curMk;
        const method = isPhoto ? "editMessageCaption" : "editMessageText";
        const body = isPhoto
          ? { chat_id: chatId, message_id: msgId, caption: updatedHtml, parse_mode: "HTML", reply_markup: newMk }
          : { chat_id: chatId, message_id: msgId, text: updatedHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: newMk };
        await tgCall(env, method, body);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Holders ⚡" });
        return jsonResp({ ok: true });
      }
      const enqOk = await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: enqOk ? "⏳ Scanning holders..." : "⏳ Temporarily busy — retry in a moment" });
      return jsonResp({ ok: true });
    }

    // 5. Instant Live MC Refresh / Return to Overview: ref:<ca>
    if (data.startsWith("ref:")) {
      const caRaw = normCa(data.slice(4));
      if (!/^(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})$/.test(caRaw)) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid token address" });
        return jsonResp({ ok: true });
      }
      const clickedOverview = (() => {
        const rows = msg.reply_markup?.inline_keyboard || [];
        for (const r of rows) {
          for (const b of r) {
            if (String(b?.callback_data || "").toLowerCase() === data.toLowerCase()) {
              const t = String(b?.text || "");
              if (t === "Overview" || t === "Обзор") return true;
            }
          }
        }
        return false;
      })();
      if (!isOwner && !clickedOverview) {
        const waitSec = checkAndTouchRefCooldown(cardKey, Date.now());
        if (waitSec > 0) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Updated recently · wait ${waitSec}s` });
          return jsonResp({ ok: true });
        }
      }
      const caDb = caRaw.toLowerCase();
      const [card, sig] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first().catch(() => null),
        env.DB.prepare("SELECT entry_mcap FROM signals WHERE ca = ?").bind(caDb).first().catch(() => null),
      ]);
      const q = await fetchLiveTokenQuote(env, caRaw, { card, msg, isOwner });
      const { curMc, liqUsd, volH1, buysPct, pairCreatedAtMs, resolvedChain, pairFound, nowMs } = q;

      if (msgId && (pairFound || (clickedOverview && card?.overview_html))) {
        const entryMc = Number(card?.entry_mcap || sig?.entry_mcap || 0);
        const newMcBtn = pairFound ? buildLiveMcBtn(caRaw, curMc, entryMc) : null;
        const curMk = msg.reply_markup || safeJsonParse(card?.markup_json, null);
        const storedDossierHandle = extractDossierHandle(card, msg) || null;
        const newMk = patchActionRow(curMk, caRaw, {
          newMcBtn,
          tab: card?.overview_html ? "overview" : null,
          dossierHandle: storedDossierHandle,
        }) || curMk;
        const [deltaS] = pairFound ? fmtMcDelta(curMc, entryMc) : ["", ""];
        const volBit = volH1 >= 1000 ? ` · 1h ${fmtUsd(volH1)}` : "";
        const buyBit = buysPct !== null && Number.isFinite(buysPct) ? ` (${Math.round(buysPct)}% B)` : "";
        const toast = pairFound
          ? `⚡ MC ${fmtUsd(curMc)}${deltaS ? ` (${deltaS})` : ""} · Liq ${fmtUsd(liqUsd)}${volBit}${buyBit}`.slice(0, 120)
          : "Overview";
        const updatedOverviewHtml = (card?.overview_html && pairFound)
          ? patchMetricsBlockquote(card.overview_html, { curMc, liqUsd, entryMc, pairCreatedAtMs, nowMs })
          : (card?.overview_html || "");

        if (updatedOverviewHtml) {
          const method = isPhoto ? "editMessageCaption" : "editMessageText";
          const body = isPhoto
            ? { chat_id: chatId, message_id: msgId, caption: updatedOverviewHtml, parse_mode: "HTML", reply_markup: newMk }
            : { chat_id: chatId, message_id: msgId, text: updatedOverviewHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: newMk };
          await Promise.all([
            tgCall(env, method, body),
            tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toast }),
          ]);
        } else if (newMcBtn) {
          await Promise.all([
            tgCall(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: newMk }),
            tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toast }),
          ]);
        } else {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toast });
        }

        // Persist updated overview & markup to D1; enqueue Python chart refresh only when needed.
        const cardAgeGap = card ? (nowSec - Number(card.updated_at || 0)) : 9999;
        if (!pairFound) {
          ctx.waitUntil(
            enqueueCommand(env, "refresh_card", {
              ca: caRaw,
              chain: resolvedChain,
              chat_id: chatId,
              msg_id: msgId,
              is_photo: isPhoto,
              entry_mcap: entryMc,
            })
          );
        } else {
          const bgJobs = [];
          if (card && (isOwner || cardAgeGap >= 45)) {
            bgJobs.push(
              env.DB.prepare("UPDATE alert_cards SET active_tab = 'overview', overview_html = ?, markup_json = ?, updated_at = ? WHERE card_key = ?")
                .bind(updatedOverviewHtml || card.overview_html, JSON.stringify(newMk), nowSec, cardKey).run().catch(() => {}),
              env.DB.prepare("UPDATE signals SET cur_mcap = ?, peak_mcap = MAX(peak_mcap, ?), liq_usd = ?, updated_at = ? WHERE ca = ?")
                .bind(curMc, curMc, liqUsd, nowSec, caDb).run().catch(() => {})
            );
          }
          if (isPhoto && card && cardAgeGap >= 180) {
            bgJobs.push(
              enqueueCommand(env, "refresh_card", {
                ca: caRaw,
                chain: resolvedChain,
                chat_id: chatId,
                msg_id: msgId,
                is_photo: isPhoto,
                entry_mcap: entryMc,
              })
            );
          }
          if (bgJobs.length) ctx.waitUntil(Promise.all(bgJobs));
        }
        return jsonResp({ ok: true });
      }
      const enqOk = await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: enqOk ? "⏳ Refreshing card..." : "⏳ Temporarily busy — retry in a moment" });
      return jsonResp({ ok: true });
    }

    // 5b. Live Traders Board tabs: lt:<top|vip|fade|refresh> (legacy flippers->fade, pump->top)
    if (data.startsWith("lt:")) {
      const rawTab = data.slice(3).trim().toLowerCase();
      const tabAlias = { flippers: "fade", pump: "top" };
      const tab = tabAlias[rawTab] || rawTab;
      if (tab === "refresh") {
        const lastRefTs = Number((await getKvJson(env, "live_traders_refresh_ts", 0)) || 0);
        if (!isOwner && (nowSec - lastRefTs) < 30) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Wait ${30 - (nowSec - lastRefTs)}s before refreshing` });
          return jsonResp({ ok: true });
        }
        await setKvJson(env, "live_traders_refresh_ts", nowSec);
        const enqOk = await enqueueCommand(env, "callback_query", update);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: enqOk ? "⏳ Updating board..." : "⏳ Temporarily busy — retry in a moment" });
        return jsonResp({ ok: true });
      }
      if (tab !== "top" && tab !== "vip" && tab !== "fade") {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Unknown tab" });
        return jsonResp({ ok: true });
      }
      const labelMap = { top: "Proven", vip: "Active", fade: "Fade" };
      const board = await getKvJson(env, "live_traders_board", null);
      const tabHtml = board?.tabs?.[tab] || (tab === "vip" ? board?.tabs?.active : null);
      if (tabHtml && msgId) {
        const specs = [["top", "Proven"], ["vip", "Active"], ["fade", "Fade"]];
        const row1 = specs.map(([k, lbl]) => {
          const b = { text: lbl, callback_data: `lt:${k}` };
          if (k === tab) b.style = "primary";
          return b;
        });
        row1.push({ text: "🔄", callback_data: "lt:refresh" });
        const kb = { inline_keyboard: [row1] };
        const fileId = isPhoto ? (board?.file_ids?.[tab] || (tab === "vip" ? board?.file_ids?.active : null)) : null;
        if (isPhoto && fileId) {
          await tgCall(env, "editMessageMedia", {
            chat_id: chatId,
            message_id: msgId,
            media: { type: "photo", media: fileId, caption: tabHtml, parse_mode: "HTML" },
            reply_markup: kb,
          });
        } else {
          const method = isPhoto ? "editMessageCaption" : "editMessageText";
          const body = isPhoto
            ? { chat_id: chatId, message_id: msgId, caption: tabHtml, parse_mode: "HTML", reply_markup: kb }
            : { chat_id: chatId, message_id: msgId, text: tabHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: kb };
          await tgCall(env, method, body);
        }
        await tgCall(env, "answerCallbackQuery", {
          callback_query_id: cbId,
          text: labelMap[tab] || tab,
        });
        return jsonResp({ ok: true });
      }
      const enqOk = await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: enqOk ? `⏳ Loading ${labelMap[tab] || tab}...` : "⏳ Temporarily busy — retry in a moment",
      });
      return jsonResp({ ok: true });
    }

    // 5b-hl. Instant Hyperliquid Whale Live PnL button: hlpnl:<addr>:<coin>
    if (data.startsWith("hlpnl:")) {
      if (!isOwner) {
        const waitSec = checkActionCooldown(`hlpnl:${cardKey}:${fromId}`, 10_000, Date.now());
        if (waitSec > 0) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Updated recently · wait ${waitSec}s` });
          return jsonResp({ ok: true });
        }
      }
      const rest = data.slice(6);
      const sep = rest.indexOf(":");
      const addr = (sep >= 0 ? rest.slice(0, sep) : "").trim().toLowerCase();
      const rawCoin = (sep >= 0 ? rest.slice(sep + 1) : "").trim();
      const cSep = rawCoin.indexOf(":");
      const dex = cSep > 0 ? rawCoin.slice(0, cSep).toLowerCase() : "";
      const symPart = (cSep > 0 ? rawCoin.slice(cSep + 1) : rawCoin).toUpperCase();
      const apiCoin = dex ? `${dex}:${symPart}` : symPart;
      if (!/^0x[a-f0-9]{40}$/.test(addr) || !symPart) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid HL target" });
        return jsonResp({ ok: true });
      }
      try {
        const chBody = dex ? { type: "clearinghouseState", user: addr, dex } : { type: "clearinghouseState", user: addr };
        const midsBody = dex ? { type: "allMids", dex } : { type: "allMids" };
        const [stRes, midsRes] = await Promise.all([
          fetch("https://api.hyperliquid.xyz/info", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(chBody),
            signal: AbortSignal.timeout(5000),
          }),
          fetch("https://api.hyperliquid.xyz/info", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(midsBody),
            signal: AbortSignal.timeout(5000),
          }),
        ]);
        if (!stRes.ok) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ HL API busy — retry in a moment" });
          return jsonResp({ ok: true });
        }
        const stData = await stRes.json();
        const mids = midsRes.ok ? await midsRes.json() : {};
        const markPx = Number(mids?.[apiCoin] || mids?.[apiCoin.toUpperCase()] || 0);
        const posWrap = (stData?.assetPositions || []).find(
          (ap) => String(ap?.position?.coin || "").toLowerCase() === apiCoin.toLowerCase() && Number(ap?.position?.szi || 0) !== 0
        );
        const curMk = msg?.reply_markup;
        const fmtPxS = (p) => (p >= 1000 ? `$${Math.round(p).toLocaleString("en-US")}` : p >= 1 ? `$${p.toFixed(2)}` : `$${p.toFixed(4)}`);
        if (!posWrap) {
          let btnClosed = { text: "🏁 Closed · 🔄", callback_data: data };
          let toastClosed = markPx > 0 ? `Whale closed $${symPart} (Mark ${fmtPxS(markPx)})` : `Whale closed $${symPart} position`;
          try {
            const msgDateMs = Number(msg?.date || 0) > 1e9 ? Number(msg.date) * 1000 - 60_000 : (Date.now() - 7 * 86400_000);
            const fRes = await fetch("https://api.hyperliquid.xyz/info", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ type: "userFillsByTime", user: addr, startTime: msgDateMs }),
              signal: AbortSignal.timeout(3500),
            });
            if (fRes.ok) {
              const fills = await fRes.json();
              const cFills = (Array.isArray(fills) ? fills : []).filter((f) => {
                if (!f || String(f.coin || "").toLowerCase() !== apiCoin.toLowerCase()) return false;
                const d = String(f.dir || "");
                const cp = Number(f.closedPnl || 0);
                return d.includes("Close") || cp !== 0 || Boolean(f.liquidation);
              });
              if (cFills.length > 0) {
                const maxT = Math.max(...cFills.map((f) => Number(f.time || 0)));
                const burst = maxT > 0 ? cFills.filter((f) => maxT - Number(f.time || 0) <= 3600_000) : cFills;
                let totPnl = 0; let wNum = 0; let tSz = 0; let isLiq = false;
                for (const bf of burst) {
                  totPnl += Number(bf.closedPnl || 0);
                  const px = Number(bf.px || 0); const sz = Math.abs(Number(bf.sz || 0));
                  if (px > 0 && sz > 0) { wNum += px * sz; tSz += sz; }
                  if (bf.liquidation) isLiq = true;
                }
                const exPx = tSz > 0 ? wNum / tSz : 0;
                const sgn = totPnl >= 0 ? "+" : "-";
                const ico = isLiq ? "💀 Liq" : (totPnl >= 0 ? "💰 Closed" : "✂️ Closed");
                btnClosed = {
                  text: `${ico} ${sgn}${fmtUsd(Math.abs(totPnl))} · 🔄`,
                  callback_data: data,
                  style: totPnl >= 0 && !isLiq ? "success" : "danger",
                };
                const agoMin = maxT > 0 ? Math.max(0, Math.round((Date.now() - maxT) / 60_000)) : -1;
                const agoStr = agoMin >= 1440 ? `${Math.round(agoMin / 1440)}d ago` : (agoMin >= 60 ? `${Math.round(agoMin / 60)}h ago` : (agoMin >= 0 ? `${agoMin}m ago` : ""));
                const bits = [`Closed${agoStr ? " " + agoStr : ""}`];
                if (exPx > 0) bits.push(`@ ${fmtPxS(exPx)}`);
                bits.push(`PnL ${sgn}${fmtUsd(Math.abs(totPnl))}`);
                if (markPx > 0) bits.push(`Mark ${fmtPxS(markPx)}`);
                toastClosed = bits.join(" · ");
              }
            }
          } catch {}
          if (msgId) {
            await tgCall(env, "editMessageReplyMarkup", {
              chat_id: chatId,
              message_id: msgId,
              reply_markup: patchHlLivePnlMarkup(curMk, apiCoin, data, btnClosed),
            });
          }
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toastClosed });
          return jsonResp({ ok: true });
        }
        const p = posWrap.position;
        const sideShort = Number(p.szi || 0) > 0 ? "L" : "S";
        const ntl = Math.abs(Number(p.positionValue || 0));
        const upnl = Number(p.unrealizedPnl || 0);
        const lev = Math.max(1, Number(p?.leverage?.value || 1));
        const marginUsed = ntl / lev;
        const roe = marginUsed > 0 ? (upnl / marginUsed) * 100 : 0;
        const uSign = upnl >= 0 ? "+" : "-";
        const rSign = roe >= 0 ? "+" : "";
        const btnLive = {
          text: `${upnl >= 0 ? "🟢" : "🔴"} ${sideShort} ${uSign}${fmtUsd(Math.abs(upnl))} (${rSign}${Math.round(roe)}% ROE) · 🔄`,
          callback_data: data,
          style: upnl >= 0 ? "success" : "danger",
        };
        if (msgId) {
          await tgCall(env, "editMessageReplyMarkup", {
            chat_id: chatId,
            message_id: msgId,
            reply_markup: patchHlLivePnlMarkup(curMk, apiCoin, data, btnLive),
          });
        }
        const toastParts = [];
        if (markPx > 0) toastParts.push(`Mark ${fmtPxS(markPx)}`);
        toastParts.push(`${sideShort} ${fmtUsd(ntl)}`);
        toastParts.push(`uPnL ${uSign}${fmtUsd(Math.abs(upnl))} (${rSign}${Math.round(roe)}% ROE)`);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toastParts.join(" · ") });
        return jsonResp({ ok: true });
      } catch {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ HL API busy — retry in a moment" });
        return jsonResp({ ok: true });
      }
    }

    // 5b-pm. Instant Polymarket Live Odds button: pmo:<b64u>:<entry_c>
    if (data.startsWith("pmo:")) {
      if (!isOwner) {
        const waitSec = checkActionCooldown("pmo:" + cardKey + ":" + fromId, 10_000, Date.now());
        if (waitSec > 0) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Updated recently · wait ${waitSec}s` });
          return jsonResp({ ok: true });
        }
      }
      const rest = data.slice(4);
      const sep = rest.indexOf(":");
      const b64u = sep >= 0 ? rest.slice(0, sep).trim() : rest.trim();
      const entryC = sep >= 0 ? Number(rest.slice(sep + 1)) : 0;
      const tokenId = decodePmTokenIdB64u(b64u);
      if (!tokenId) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid PM token" });
        return jsonResp({ ok: true });
      }
      try {
        const kvDsProm = env.EDGE_KV
          ? env.EDGE_KV.get("kv:dedup_state", "json").catch(() => null)
          : Promise.resolve(null);
        const midProm = fetch(`https://clob.polymarket.com/midpoint?token_id=${encodeURIComponent(tokenId)}`, {
          headers: { "Accept": "application/json", "User-Agent": "hex-oracle-edge/3.0" },
          signal: AbortSignal.timeout(3000),
        }).catch(() => null);
        const [res, kvDs] = await Promise.all([midProm, kvDsProm]);

        // Extract tracked bet (0 KV writes) or fallback wallet from message profile link entities
        const bet = kvDs?.macro?.pm_tracked_bets?.[cardKey] || null;
        let wAddr = String(bet?.wallet || "").trim().toLowerCase();
        if (!/^0x[a-f0-9]{40}$/.test(wAddr)) {
          const ents = [].concat(Array.isArray(msg?.caption_entities) ? msg.caption_entities : [], Array.isArray(msg?.entities) ? msg.entities : []);
          for (const e of ents) {
            const m = String(e?.url || "").match(/polymarket\.com\/profile\/(0x[a-f0-9]{40})/i);
            if (m) { wAddr = m[1].toLowerCase(); break; }
          }
        }
        const bCid = String(bet?.cond_id || "").trim();
        let mid = 0;
        if (res && res.ok) {
          const j = await res.json().catch(() => null);
          mid = Number(j?.mid || 0);
        }
        // Handle resolved markets cleanly when CLOB midpoint returns 404 or 0/1
        if (!Number.isFinite(mid) || mid <= 0 || mid >= 1) {
          try {
            const gmUrl = bCid
              ? `https://gamma-api.polymarket.com/markets?condition_ids=${encodeURIComponent(bCid)}&limit=1`
              : `https://gamma-api.polymarket.com/markets?clob_token_ids=${encodeURIComponent(tokenId)}&limit=1`;
            const gmRes = await fetch(gmUrl, { signal: AbortSignal.timeout(3000) });
            if (gmRes.ok) {
              const gmRows = await gmRes.json();
              const gm = Array.isArray(gmRows) && gmRows[0] ? gmRows[0] : null;
              if (gm && gm.closed) {
                const rawP = typeof gm.outcomePrices === "string" ? safeJsonParse(gm.outcomePrices, []) : (gm.outcomePrices || []);
                const rawOuts = typeof gm.outcomes === "string" ? safeJsonParse(gm.outcomes, []) : (gm.outcomes || []);
                let winIdx = -1;
                if (Array.isArray(rawP)) {
                  for (let oi = 0; oi < rawP.length; oi++) {
                    if (Number(rawP[oi] || 0) >= 0.9) { winIdx = oi; break; }
                  }
                }
                const p0 = Number((Array.isArray(rawP) ? rawP[0] : 0) || 0);
                const rLbl = (winIdx >= 0 && Array.isArray(rawOuts) && rawOuts[winIdx])
                  ? `✅ Resolved ${String(rawOuts[winIdx]).slice(0, 12)}`
                  : (p0 >= 0.9 ? "✅ Resolved YES" : (p0 <= 0.1 ? "✖️ Resolved NO" : "🏁 Resolved"));
                if (msgId) {
                  await tgCall(env, "editMessageReplyMarkup", {
                    chat_id: chatId, message_id: msgId,
                    reply_markup: patchPmLiveOddsMarkup(msg?.reply_markup, data, { text: rLbl, callback_data: data }),
                  });
                }
                await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: rLbl });
                return jsonResp({ ok: true });
              }
            }
          } catch {}
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ PM API busy — retry in a moment" });
          return jsonResp({ ok: true });
        }

        // Check live whale position status in parallel-ready fashion (only when wallet known)
        let whaleStatus = ""; // "", "exited", "holding"
        let remValUsd = 0;
        if (/^0x[a-f0-9]{40}$/.test(wAddr)) {
          try {
            const posUrl = bCid
              ? `https://data-api.polymarket.com/v2/positions?user=${encodeURIComponent(wAddr)}&condition_id=${encodeURIComponent(bCid)}&limit=20`
              : `https://data-api.polymarket.com/v2/positions?user=${encodeURIComponent(wAddr)}&limit=200`;
            const pRes = await fetch(posUrl, { headers: { "Accept": "application/json" }, signal: AbortSignal.timeout(3000) });
            if (pRes.ok) {
              const pJson = await pRes.json();
              const rows = Array.isArray(pJson?.data) ? pJson.data : (Array.isArray(pJson) ? pJson : null);
              if (rows) {
                let remSh = 0;
                const bOut = String(bet?.outcome || "").trim().toLowerCase();
                for (const pr of rows) {
                  if (!pr || typeof pr !== "object") continue;
                  const pTid = String(pr.token_id || pr.asset || "").trim();
                  const pCid = String(pr.condition_id || pr.conditionId || "").trim().toLowerCase();
                  if (bCid && pCid && pCid !== bCid.toLowerCase()) continue;
                  const pOut = String(pr.outcome || "").trim().toLowerCase();
                  const matched = (pTid && pTid === tokenId) || (bCid && bOut && pOut === bOut);
                  if (matched) {
                    remSh += Number(pr.current_size !== undefined ? pr.current_size : (pr.size || 0));
                    remValUsd += Number(pr.current_value || 0);
                  }
                }
                const entrySh = Number(bet?.shares || 0);
                const isTrunc = rows.length >= (bCid ? 20 : 200) || Boolean(pJson?.pagination?.has_more);
                if (remSh > 0 && remValUsd <= 0) remValUsd = remSh * mid;
                if ((remSh <= 0 && !isTrunc) || (entrySh > 0 && remSh <= entrySh * 0.25) || Boolean(bet?.player_exited)) {
                  whaleStatus = "exited";
                } else if (remSh > 0) {
                  whaleStatus = "holding";
                }
              }
            }
          } catch {}
        }

        const curC = Math.round(mid * 100);
        const validEntry = Number.isFinite(entryC) && entryC > 0 && entryC < 100;
        const deltaC = validEntry ? curC - Math.round(entryC) : 0;
        const roiPct = validEntry ? Math.round(((curC - entryC) / entryC) * 100) : 0;
        const dSign = deltaC > 0 ? "+" : "";
        const rSign = roiPct > 0 ? "+" : "";
        const ico = deltaC > 0 ? "🟢" : (deltaC < 0 ? "🔴" : "⚪");
        const stStyle = whaleStatus === "exited" ? "danger" : (deltaC > 0 ? "success" : (deltaC < 0 ? "danger" : undefined));
        let btnTxt;
        if (whaleStatus === "exited") {
          btnTxt = `🚪 Exited · ${curC}¢ (${dSign}${deltaC}¢) · 🔄`;
        } else if (whaleStatus === "holding" && remValUsd > 0) {
          btnTxt = `${ico} ${curC}¢ (${dSign}${deltaC}¢) · Holds ${fmtUsd(remValUsd)} · 🔄`;
        } else {
          btnTxt = deltaC !== 0
            ? `${ico} ${curC}¢ (${dSign}${deltaC}¢ · ${rSign}${roiPct}%) · 🔄`
            : `⚪ ${curC}¢ (0¢) · 🔄`;
        }
        const nextBtn = stStyle ? { text: btnTxt, callback_data: data, style: stStyle } : { text: btnTxt, callback_data: data };
        if (msgId) {
          await tgCall(env, "editMessageReplyMarkup", {
            chat_id: chatId,
            message_id: msgId,
            reply_markup: patchPmLiveOddsMarkup(msg?.reply_markup, data, nextBtn),
          });
        }
        const toastBase = validEntry
          ? `Live ${curC}¢ (${dSign}${deltaC}¢ · ×${(1 / mid).toFixed(2)})`
          : `Live ${curC}¢ (×${(1 / mid).toFixed(2)})`;
        const toast = whaleStatus === "exited"
          ? `🚪 Whale EXITED · ${toastBase}`
          : (whaleStatus === "holding" && remValUsd > 0
              ? `⚡ ${toastBase} · Holds ${fmtUsd(remValUsd)}`
              : `⚡ ${toastBase}`);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toast });
        return jsonResp({ ok: true });
      } catch {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ PM API busy — retry in a moment" });
        return jsonResp({ ok: true });
      }
    }

    // 5c. Trader Dossier toggle inside CALLOUTS card: dos:<handle>
    if (data.startsWith("dos:")) {
      if (!isOwner) {
        const waitSec = checkActionCooldown(`dos:${cardKey}:${fromId}`, 10_000, Date.now());
        if (waitSec > 0) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Dossier busy · wait ${waitSec}s` });
          return jsonResp({ ok: true });
        }
      }
      const handleLow = data.slice(4).trim().toLowerCase().replace(/^@/, "");
      if (!/^[a-z0-9_.\-]{1,56}$/i.test(handleLow)) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid handle" });
        return jsonResp({ ok: true });
      }
      const [card, dossiers] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first().catch(() => null),
        getKvJson(env, "trader_dossiers", {}),
      ]);
      let dosHtml = dossiers && dossiers[handleLow] ? String(dossiers[handleLow]) : "";
      if (!dosHtml) {
        const tr = await env.DB.prepare("SELECT handle, tier, calls, wins_2x, avg_mult, avg_buy_usd, pnl_30d, is_muted FROM traders WHERE handle_lower = ?").bind(handleLow).first().catch(() => null);
        if (tr) {
          const wr = tr.calls > 0 ? Math.round((Number(tr.wins_2x || 0) / Number(tr.calls)) * 100) : 0;
          dosHtml = `<blockquote><b>@${escHtml(tr.handle)}</b>\nCalls: ${Number(tr.calls || 0)} · 2x+: ${Number(tr.wins_2x || 0)} (${wr}%) · avg ×${Number(tr.avg_mult || 0).toFixed(1)}\nAvg Entry: ${fmtUsd(tr.avg_buy_usd)} · 30d PnL: ${fmtUsd(tr.pnl_30d)}</blockquote>`;
        }
      }
      if (card?.overview_html && dosHtml && msgId) {
        const updatedHtml = replaceMainBlockquote(card.overview_html, dosHtml);
        const curMk = msg.reply_markup || safeJsonParse(card.markup_json, null);
        const newMk = patchActionRow(curMk, card.ca, { tab: "dossier", dossierHandle: extractDossierHandle(card, msg) || handleLow }) || curMk;
        const method = isPhoto ? "editMessageCaption" : "editMessageText";
        const body = isPhoto
          ? { chat_id: chatId, message_id: msgId, caption: updatedHtml, parse_mode: "HTML", reply_markup: newMk }
          : { chat_id: chatId, message_id: msgId, text: updatedHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: newMk };
        await tgCall(env, method, body);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Dossier @${handleLow}` });
        return jsonResp({ ok: true });
      }
      if (dosHtml) {
        const alertTxt = stripHtmlPlain(dosHtml).slice(0, 195);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: alertTxt || `@${handleLow}`, show_alert: true });
        return jsonResp({ ok: true });
      }
      const enqOk = await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: enqOk ? "⏳ Loading dossier..." : "⏳ Temporarily busy — retry in a moment" });
      return jsonResp({ ok: true });
    }

    // 5d. Owner-only Pin/Unpin VIP: pvip:<handle>
    if (data.startsWith("pvip:")) {
      if (!isOwner) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Owner only" });
        return jsonResp({ ok: true });
      }
      const handleLow = data.slice(5).trim().toLowerCase().replace(/^@/, "");
      if (!/^[a-z0-9_.\-]{1,56}$/i.test(handleLow)) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid handle" });
        return jsonResp({ ok: true });
      }
      const rawPinned = await getKvJson(env, "pinned_vips", []);
      const pinned = new Set(Array.isArray(rawPinned) ? rawPinned.map((x) => String(x || "").toLowerCase().replace(/^@/, "")).filter(Boolean) : []);
      let nowPinned = false;
      if (pinned.has(handleLow)) {
        pinned.delete(handleLow);
        nowPinned = false;
      } else {
        pinned.add(handleLow);
        nowPinned = true;
      }
      const nextList = Array.from(pinned).sort();
      await setKvJson(env, "pinned_vips", nextList);
      await enqueueCommand(env, "sync_pinned_vip", { handle: handleLow, pinned: nowPinned, pinned_vips: nextList });
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: nowPinned ? `📌 @${handleLow} pinned VIP` : `Unpinned @${handleLow}`,
      });
      return jsonResp({ ok: true });
    }

    // 5e. Personal Position Guard: 📌 Track (trk:<ca>) & ✅ Close (posc:<ca>)
    if (data.startsWith("trk:")) {
      const caRaw = normCa(data.slice(4));
      if (!_isValidTokenCa(caRaw)) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid token address" });
        return jsonResp({ ok: true });
      }
      const caDb = caRaw.toLowerCase();
      const waitSec = checkActionCooldown(`trk:${fromId}:${caDb}`, 3_000, Date.now());
      if (waitSec > 0) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Wait ${waitSec}s` });
        return jsonResp({ ok: true });
      }
      const [card, sig] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first().catch(() => null),
        env.DB.prepare("SELECT entry_mcap, symbol FROM signals WHERE ca = ?").bind(caDb).first().catch(() => null),
      ]);
      const q = await fetchLiveTokenQuote(env, caRaw, { card, msg, isOwner });
      const entryMc = q.curMc > 0 ? q.curMc : Number(card?.entry_mcap || sig?.entry_mcap || 0);
      const liqUsd = Number(q.liqUsd || 0);
      const isSol = !caDb.startsWith("0x");
      const chain = q.resolvedChain || (isSol ? "solana" : "base");
      const sym = q.symbol || extractCardSymbol(card, msg, sig?.symbol || "TOKEN");
      if (entryMc <= 0) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⚠️ Live price unavailable — retry in a moment" });
        return jsonResp({ ok: true });
      }
      const store = await getUserPositions(env);
      const posKey = `${fromId}:${caDb}`;
      const prev = store.open[posKey];
      if (prev && Number(prev.entry_mcap || 0) > 0) {
        const [dStr] = fmtMcDelta(entryMc, Number(prev.entry_mcap));
        const dBit = dStr ? ` · ${dStr}` : "";
        await tgCall(env, "answerCallbackQuery", {
          callback_query_id: cbId,
          text: `📌 Already tracking $${sym} @ ${fmtShortMc(prev.entry_mcap)} (now ${fmtShortMc(entryMc)}${dBit}) — check DM`.slice(0, 195),
        });
        return jsonResp({ ok: true });
      }
      const userOpenCount = Object.values(store.open).filter((p) => String(p?.user_id || "") === fromId).length;
      if (userOpenCount >= USER_POS_MAX_OPEN_PER_USER) {
        await tgCall(env, "answerCallbackQuery", {
          callback_query_id: cbId,
          text: "Max 20 open positions — close one in DM first",
          show_alert: true,
        });
        return jsonResp({ ok: true });
      }
      const chainTag = _chainTagOf(chain);
      const liqBit = liqUsd > 0 ? ` · Liq <code>${fmtUsd(liqUsd)}</code>` : "";
      const dmText =
        `📌 <b>TRACKING · ${escHtml(sym)}</b> · <code>${chainTag}</code>\n` +
        `↳ Entry <code>${fmtUsd(entryMc)}</code>${liqBit}\n` +
        `<i>Guard active: ×2.0 TP · Fading Peak · LP Drain · Lead/Dev Exit</i>\n` +
        `<code>${escHtml(caRaw)}</code>`;
      const dmRows = [[
        { text: "⚡ GMGN", url: gmgnTokenUrl(chain, caRaw) },
        { text: "✅ Close", callback_data: `posc:${caRaw}` },
      ]];
      if (isOwner) {
        const chShortTrk = { solana: "sol", base: "base", bsc: "bsc", xlayer: "xlayer", ink: "ink" }[String(chain || "").toLowerCase()];
        if (chShortTrk) {
          dmRows.push([{ text: "🤖 Paper Buy", callback_data: `pp:mbuy:${chShortTrk}:${caRaw}` }]);
        }
      }
      const dmMarkup = { inline_keyboard: dmRows };
      const dmRes = await tgCall(env, "sendMessage", {
        chat_id: fromId,
        text: dmText,
        parse_mode: "HTML",
        disable_web_page_preview: true,
        disable_notification: true,
        reply_markup: dmMarkup,
      });
      if (!dmRes || !dmRes.ok) {
        await tgCall(env, "answerCallbackQuery", {
          callback_query_id: cbId,
          text: "Open a DM with this bot and tap Start first, then tap 📌 Track again.",
          show_alert: true,
        });
        return jsonResp({ ok: true });
      }
      store.open[posKey] = {
        id: posKey,
        user_id: fromId,
        username: String(cb.from?.username || cb.from?.first_name || "").slice(0, 48),
        ca: caRaw,
        ca_low: caDb,
        chain,
        symbol: sym,
        entry_mcap: entryMc,
        entry_liq: liqUsd,
        peak_mcap: entryMc,
        peak_liq: liqUsd,
        peak_liq_mcap: entryMc,
        opened_at: nowSec,
        dm_msg_id: Number(dmRes.result?.message_id || 0),
        alerted_2x: false,
        alerted_fading: false,
        alerted_lp: false,
        alerted_exit: false,
        alerted_dev: false,
        _lp_drain_ticks: 0,
      };
      await saveUserPositions(env, store, nowSec);
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: `📌 Tracking $${sym} @ ${fmtShortMc(entryMc)} · alerts in DM`.slice(0, 120),
      });
      return jsonResp({ ok: true });
    }

    if (data.startsWith("posc:")) {
      const caRaw = normCa(data.slice(5));
      if (!_isValidTokenCa(caRaw)) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid token address" });
        return jsonResp({ ok: true });
      }
      const caDb = caRaw.toLowerCase();
      const posKey = `${fromId}:${caDb}`;
      const store = await getUserPositions(env);
      const pos = store.open[posKey];
      if (!pos) {
        if (msgId && isPrivateSelf) {
          const curRows = msg.reply_markup?.inline_keyboard || [];
          const cleanRows = curRows.map((row) => row.filter((b) => !String(b?.callback_data || "").startsWith("posc:"))).filter((row) => row.length > 0);
          if (cleanRows.length > 0) {
            ctx.waitUntil(tgCall(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: { inline_keyboard: cleanRows } }));
          }
        }
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Position already closed" });
        return jsonResp({ ok: true });
      }
      const q = await fetchLiveTokenQuote(env, pos.ca || caRaw, { isOwner });
      const entryMc = Number(pos.entry_mcap || 0);
      const exitMc = q.curMc > 0 ? q.curMc : Number(pos.peak_mcap || entryMc);
      const mult = entryMc > 0 && exitMc > 0 ? exitMc / entryMc : 1.0;
      const pnlPct = (mult - 1.0) * 100.0;
      const pnlSign = pnlPct >= 0 ? "+" : "";
      const pnlEmoji = pnlPct >= 0 ? "🟢" : "🔴";
      const holdMin = Math.max(1, Math.round((nowSec - Number(pos.opened_at || nowSec)) / 60));
      const holdLbl = holdMin >= 60 ? `${(holdMin / 60).toFixed(1)}h` : `${holdMin}m`;
      const sym = String(pos.symbol || "TOKEN");
      const chain = String(pos.chain || q.resolvedChain || (caDb.startsWith("0x") ? "base" : "solana"));
      delete store.open[posKey];
      store.closed.push({
        id: posKey,
        user_id: fromId,
        ca: pos.ca || caRaw,
        chain,
        symbol: sym,
        entry_mcap: entryMc,
        exit_mcap: exitMc,
        peak_mcap: Number(pos.peak_mcap || entryMc),
        mult: Number(mult.toFixed(3)),
        pnl_pct: Number(pnlPct.toFixed(1)),
        hold_min: holdMin,
        opened_at: Number(pos.opened_at || nowSec),
        closed_at: nowSec,
      });
      await saveUserPositions(env, store, nowSec);
      if (msgId) {
        const closedText =
          `🏁 <b>CLOSED · ${escHtml(sym)}</b> · <code>${_chainTagOf(chain)}</code>\n` +
          `↳ ${pnlEmoji} <b>${pnlSign}${pnlPct.toFixed(0)}%</b> (<code>×${mult.toFixed(2)}</code>) · ` +
          `<code>${fmtUsd(entryMc)} → ${fmtUsd(exitMc)}</code> · <code>${holdLbl}</code>\n` +
          `<code>${escHtml(pos.ca || caRaw)}</code>`;
        const closedMarkup = { inline_keyboard: [[{ text: "⚡ GMGN", url: gmgnTokenUrl(chain, pos.ca || caRaw) }]] };
        await tgCall(env, "editMessageText", {
          chat_id: chatId,
          message_id: msgId,
          text: closedText,
          parse_mode: "HTML",
          disable_web_page_preview: true,
          reply_markup: closedMarkup,
        });
      }
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: `🏁 Closed $${sym}: ${pnlSign}${pnlPct.toFixed(0)}% (×${mult.toFixed(2)})`.slice(0, 120),
      });
      return jsonResp({ ok: true });
    }

    // 5f. Owner DM-only Private CSV Export retired in v8
    if (data === "pcsv:now" || data.startsWith("pcsv:")) {
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: "CSV export retired — view full graph in Obsidian",
      });
      return jsonResp({ ok: true });
    }

    // 5g. Owner-only Paper Auto-Trader ($50 × 3) instant Edge Command Center (0 KV writes)
    if (data.startsWith("pp:")) {
      if (!isOwner) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Owner only" });
        return jsonResp({ ok: true });
      }
      if (data === "pp:dash" || data.startsWith("pp:tab:") || data === "pp:refresh" || data.startsWith("pp:refresh:") || data === "pp:reset" || data === "pp:reset_cancel") {
        const ds = await getFresherDedupState(env);
        const pt = ds && typeof ds === "object" ? ds.paper_trader : null;
        if (data === "pp:reset" && msgId) {
          await tgCall(env, "editMessageReplyMarkup", {
            chat_id: chatId,
            message_id: msgId,
            reply_markup: buildPaperDashboardMarkup(pt, true),
          });
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Confirm reset to $50 × 3?" });
          return jsonResp({ ok: true });
        }
        if (data === "pp:reset_cancel" && msgId) {
          const curTxt = String(msg.text || "");
          const curTab = curTxt.includes("RECENT PAPER TRADES") ? "trades" : (curTxt.includes("SHADOW ARENA") ? "arena" : "overview");
          await tgCall(env, "editMessageReplyMarkup", {
            chat_id: chatId,
            message_id: msgId,
            reply_markup: buildPaperDashboardMarkup(pt, false, curTab),
          });
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Cancelled" });
          return jsonResp({ ok: true });
        }
        let tab = "overview";
        if (data.startsWith("pp:tab:")) tab = data.slice(7).trim();
        else if (data.startsWith("pp:refresh:")) tab = data.slice(11).trim();
        if (tab !== "trades" && tab !== "arena") tab = "overview";
        const dashHtml = tab === "trades" ? formatPaperTradesHtml(pt) : (tab === "arena" ? formatPaperArenaHtml(pt) : formatPaperDashboardHtml(pt));
        const dashMk = buildPaperDashboardMarkup(pt, false, tab);
        if ((data.startsWith("pp:tab:") || data === "pp:refresh" || data.startsWith("pp:refresh:")) && msgId) {
          await tgCall(env, "editMessageText", {
            chat_id: chatId,
            message_id: msgId,
            text: dashHtml,
            parse_mode: "HTML",
            disable_web_page_preview: true,
            reply_markup: dashMk,
          });
        } else {
          await tgCall(env, "sendMessage", {
            chat_id: ownerId,
            text: dashHtml,
            parse_mode: "HTML",
            disable_web_page_preview: true,
            disable_notification: true,
            reply_markup: dashMk,
          });
        }
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `📊 ${tab.charAt(0).toUpperCase() + tab.slice(1)} updated` });
        return jsonResp({ ok: true });
      }
      if (data === "pp:toggle" || data === "pp:reset_yes" || data.startsWith("pp:close:") || data.startsWith("pp:mbuy:")) {
        await enqueueCommand(env, "callback_query", update);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: data.startsWith("pp:mbuy:") ? "⏳ Opening Paper Buy..." : "⏳ Applying..." });
        return jsonResp({ ok: true });
      }
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Unknown action" });
      return jsonResp({ ok: true });
    }

    // 5h. Owner-only Watchdog & Ops Status controls (0 KV writes on status read)
    if (data === "wd:status" || data === "wd:restart") {
      if (!isOwner) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Owner only" });
        return jsonResp({ ok: true });
      }
      if (data === "wd:restart") {
        if (!env.GH_PAT) {
          await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Set GH_PAT secret on Worker first" });
          return jsonResp({ ok: true });
        }
        const dRes = await triggerGitHubBotWorkflow(env, nowSec, { minCooldownSec: 600 });
        await tgCall(env, "answerCallbackQuery", {
          callback_query_id: cbId,
          text: dRes.dispatched ? "⚡ GitHub Actions restart dispatched!" : `⏳ Skipped (${dRes.reason})`,
        });
        return jsonResp({ ok: true });
      }
      const [hb, ds] = await Promise.all([
        getKvJson(env, "bot_heartbeat", null),
        getFresherDedupState(env),
      ]);
      const stHtml = formatOpsStatusHtml(hb, ds, env, nowSec);
      const stMk = buildOpsStatusMarkup(env);
      if (msgId && String(msg.chat?.type || "") === "private" && String(msg.text || "").includes("OPS STATUS")) {
        await tgCall(env, "editMessageText", {
          chat_id: chatId,
          message_id: msgId,
          text: stHtml,
          parse_mode: "HTML",
          disable_web_page_preview: true,
          reply_markup: stMk,
        });
      } else {
        await tgCall(env, "sendMessage", {
          chat_id: ownerId,
          text: stHtml,
          parse_mode: "HTML",
          disable_web_page_preview: true,
          disable_notification: true,
          reply_markup: stMk,
        });
      }
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "🩺 Status updated" });
      return jsonResp({ ok: true });
    }

    // Block unallowlisted callback spam to protect D1 write quota (Item #14)
    if (!isOwner) {
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Action expired" });
      return jsonResp({ ok: true });
    }
    await enqueueCommand(env, "callback_query", update);
    return jsonResp({ ok: true });
  }

  if (update.message) {
    const msg = update.message;
    const chatId = String(msg.chat?.id || "");
    const fromId = String(msg.from?.id || "");
    const txt = String(msg.text || "").trim();
    // Native Telegram DM Start button connects Position Guard for any member (zero slash-command menu)
    if (String(msg.chat?.type || "") === "private" && fromId && chatId === fromId && (txt === "/start" || txt.startsWith("/start "))) {
      await tgCall(env, "sendMessage", {
        chat_id: fromId,
        text: "🛡 <b>HEX // Position Guard</b> connected — tap <b>📌 Track</b> on any card in the group.",
        parse_mode: "HTML",
        disable_web_page_preview: true,
        disable_notification: true,
      });
      return jsonResp({ ok: true });
    }
    // В личке владельца принимаем status/portfolio как без слэша, так и с привычным / (UI остаётся без меню слэш-команд)
    if (!ownerId || chatId !== ownerId || fromId !== ownerId) {
      if (String(msg.chat?.type || "") === "private") {
        console.error(JSON.stringify({
          event: "tg_webhook_drop",
          kind: "msg",
          chat_len: chatId.length,
          owner_len: ownerId.length,
          match_chat: chatId === ownerId,
          match_from: fromId === ownerId,
        }));
      }
      return jsonResp({ ok: true });
    }
    const dmCmd = txt.replace(/^\/+/, "").split("@")[0].trim();
    if (dmCmd && /^(?:p|paper|portfolio|портфель|баланс)$/i.test(dmCmd)) {
      const ds = await getFresherDedupState(env);
      const pt = ds && typeof ds === "object" ? ds.paper_trader : null;
      await tgCall(env, "sendMessage", {
        chat_id: ownerId,
        text: formatPaperDashboardHtml(pt),
        parse_mode: "HTML",
        disable_web_page_preview: true,
        disable_notification: true,
        reply_markup: buildPaperDashboardMarkup(pt, false, "overview"),
      });
      return jsonResp({ ok: true });
    }
    if (dmCmd && /^(?:s|status|health|статус|здоровье)$/i.test(dmCmd)) {
      const [hb, ds] = await Promise.all([
        getKvJson(env, "bot_heartbeat", null),
        getFresherDedupState(env),
      ]);
      await tgCall(env, "sendMessage", {
        chat_id: ownerId,
        text: formatOpsStatusHtml(hb, ds, env, Math.floor(Date.now() / 1000)),
        parse_mode: "HTML",
        disable_web_page_preview: true,
        disable_notification: true,
        reply_markup: buildOpsStatusMarkup(env),
      });
      return jsonResp({ ok: true });
    }
    const isEvmAddr = /\b0x[0-9a-fA-F]{40}\b/.test(txt);
    const isSolMint =
      /^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(txt) ||
      /(?:gmgn\.ai\/sol\/token|dexscreener\.com\/solana|solscan\.io\/token|pump\.fun(?:\/coin)?|birdeye\.so\/token)\/([1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#\s]|$)/i.test(txt);
    if (txt && !txt.startsWith("/") && (isEvmAddr || isSolMint)) {
      await enqueueCommand(env, "message", update);
    }
    return jsonResp({ ok: true });
  }
  return jsonResp({ ok: true });
}

async function handleApiSync(request, env) {
  let body;
  try { body = await request.json(); } catch { return jsonResp({ ok: false, error: "bad_json" }, 400); }
  const nowSec = Math.floor(Date.now() / 1000);
  const stmts = [];
  let hotKvSynced = false;
  let pendingDedupD1BakTs = 0;

  if (body.heartbeat && typeof body.heartbeat === "object") {
    const hbObj = { ...body.heartbeat, ts: nowSec };
    if (await putHotKv(env, "bot_heartbeat", hbObj, 3600)) hotKvSynced = true;
    stmts.push(env.DB.prepare("INSERT INTO kv_state (key, value_json, updated_at) VALUES ('bot_heartbeat', ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at").bind(JSON.stringify(hbObj), nowSec));
  }
  if (body.kv && typeof body.kv === "object") {
    const kvWrites = [];
    for (const [k, v] of Object.entries(body.kv)) {
      if (k === "muted_tokens" || k === "muted_traders") continue;
      if (k === "dedup_state") {
        let existingKv = null;
        if (env.EDGE_KV) {
          try {
            existingKv = await env.EDGE_KV.get("kv:dedup_state", "json");
          } catch {
            existingKv = null;
          }
        }
        const mergedDedup = mergeDedupStateForKv(existingKv, v, nowSec);
        const mergedDedupJson = JSON.stringify(mergedDedup);
        let dedupKvOk = false;
        if (env.EDGE_KV) {
          try {
            await env.EDGE_KV.put("kv:dedup_state", mergedDedupJson, { expirationTtl: 259200 });
            dedupKvOk = true;
          } catch (err) {
            console.error(JSON.stringify({ event: "edge_kv_write_error", key: "dedup_state", err: String(err) }));
          }
        }
        if (dedupKvOk) {
          hotKvSynced = true;
          if (env.EDGE_KV && mergedDedupJson.length <= 900_000) {
            const lastD1Bak = Number((await env.EDGE_KV.get("kv:dedup_d1_bak_ts").catch(() => 0)) || 0);
            if (!lastD1Bak || (nowSec - lastD1Bak) >= 21600) {
              stmts.push(
                env.DB.prepare(
                  "INSERT INTO kv_state (key, value_json, updated_at) VALUES ('dedup_state', ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
                ).bind(mergedDedupJson, nowSec)
              );
              pendingDedupD1BakTs = nowSec;
            }
          }
        } else {
          const d1Existing = await getD1KvRow(env, "dedup_state");
          const mergedD1 = mergeDedupStateForKv(d1Existing ? d1Existing.val : null, v, nowSec);
          stmts.push(
            env.DB.prepare(
              "INSERT INTO kv_state (key, value_json, updated_at) VALUES ('dedup_state', ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
            ).bind(JSON.stringify(mergedD1), nowSec)
          );
        }
        continue;
      }
      if (k === "bot_heartbeat") {
        const hbObj = v && typeof v === "object" ? { ...v, ts: nowSec } : { ts: nowSec };
        if (await putHotKv(env, "bot_heartbeat", hbObj, 3600)) {
          hotKvSynced = true;
        } else {
          stmts.push(
            env.DB.prepare(
              "INSERT INTO kv_state (key, value_json, updated_at) VALUES ('bot_heartbeat', ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
            ).bind(JSON.stringify(hbObj), nowSec)
          );
        }
        continue;
      }
      if (isHotKvKey(k)) kvWrites.push(putHotKv(env, k, v));
      stmts.push(env.DB.prepare("INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at").bind(String(k), JSON.stringify(v), nowSec));
    }
    if (kvWrites.length) {
      const results = await Promise.all(kvWrites);
      if (results.some(Boolean)) hotKvSynced = true;
    }
  }
  if (Array.isArray(body.signals)) {
    for (const s of body.signals.slice(0, 120)) {
      if (!s || !s.ca) continue;
      stmts.push(env.DB.prepare(
        "INSERT INTO signals (ca, symbol, tier, topic, entry_mcap, cur_mcap, peak_mcap, liq_usd, vol_h1, buys_pct, sec_text, whales_json, buyers_count, pool_address, is_rug, is_muted, alerted_at, updated_at) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ca) DO UPDATE SET symbol=excluded.symbol, topic=COALESCE(NULLIF(excluded.topic,''), signals.topic), entry_mcap=CASE WHEN signals.entry_mcap>0 THEN signals.entry_mcap ELSE excluded.entry_mcap END, cur_mcap=CASE WHEN excluded.cur_mcap>0 THEN excluded.cur_mcap ELSE signals.cur_mcap END, peak_mcap=MAX(signals.peak_mcap, excluded.peak_mcap, excluded.cur_mcap), liq_usd=CASE WHEN excluded.liq_usd>0 THEN excluded.liq_usd ELSE signals.liq_usd END, vol_h1=CASE WHEN excluded.vol_h1>0 THEN excluded.vol_h1 ELSE signals.vol_h1 END, buys_pct=COALESCE(excluded.buys_pct, signals.buys_pct), sec_text=CASE WHEN excluded.sec_text!='' THEN excluded.sec_text ELSE signals.sec_text END, whales_json=CASE WHEN excluded.whales_json!='[]' THEN excluded.whales_json ELSE signals.whales_json END, buyers_count=MAX(signals.buyers_count, excluded.buyers_count), pool_address=CASE WHEN excluded.pool_address!='' THEN excluded.pool_address ELSE signals.pool_address END, is_rug=excluded.is_rug, updated_at=excluded.updated_at"
      ).bind(
        String(s.ca).toLowerCase(), String(s.symbol || "TOKEN"), String(s.topic || "feed"),
        Number(s.entry_mcap || 0), Number(s.cur_mcap || 0), Number(s.peak_mcap || s.cur_mcap || 0),
        Number(s.liq_usd || 0), Number(s.vol_h1 || 0), s.buys_pct == null ? null : Number(s.buys_pct),
        String(s.sec_text || ""), JSON.stringify(s.whales || []), Number(s.buyers_count || 1),
        String(s.pool_address || ""), s.is_rug ? 1 : 0, s.is_muted ? 1 : 0, Number(s.alerted_at || nowSec), nowSec
      ));
    }
  }
  if (Array.isArray(body.cards)) {
    for (const c of body.cards.slice(0, 60)) {
      if (!c || !c.card_key || !c.ca || !c.overview_html) continue;
      stmts.push(env.DB.prepare(
        "INSERT INTO alert_cards (card_key, ca, chat_id, msg_id, thread_id, is_photo, entry_mcap, overview_html, markup_json, active_tab, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(card_key) DO UPDATE SET is_photo=excluded.is_photo, entry_mcap=CASE WHEN excluded.entry_mcap>0 THEN excluded.entry_mcap ELSE alert_cards.entry_mcap END, overview_html=excluded.overview_html, markup_json=COALESCE(excluded.markup_json, alert_cards.markup_json), active_tab=excluded.active_tab, updated_at=excluded.updated_at"
      ).bind(
        String(c.card_key), String(c.ca).toLowerCase(), String(c.chat_id || ""), Number(c.msg_id || 0),
        c.thread_id == null ? null : Number(c.thread_id), c.is_photo ? 1 : 0, Number(c.entry_mcap || 0),
        String(c.overview_html), c.markup ? JSON.stringify(c.markup) : null, String(c.active_tab || "overview"), nowSec
      ));
    }
  }
  if (Array.isArray(body.snapshots)) {
    for (const sn of body.snapshots.slice(0, 60)) {
      if (!sn || !sn.ca) continue;
      stmts.push(env.DB.prepare(
        "INSERT INTO token_snapshots (ca, snap_json, holders_html, flow_html, updated_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(ca) DO UPDATE SET snap_json=CASE WHEN excluded.snap_json!='{}' THEN excluded.snap_json ELSE token_snapshots.snap_json END, holders_html=CASE WHEN excluded.holders_html!='' THEN excluded.holders_html ELSE token_snapshots.holders_html END, flow_html=CASE WHEN excluded.flow_html!='' THEN excluded.flow_html ELSE token_snapshots.flow_html END, updated_at=excluded.updated_at"
      ).bind(String(sn.ca).toLowerCase(), JSON.stringify(sn.snap || {}), String(sn.holders_html || ""), String(sn.flow_html || ""), nowSec));
    }
  }
  if (Array.isArray(body.traders)) {
    for (const t of body.traders.slice(0, 200)) {
      if (!t || !t.handle) continue;
      const h = String(t.handle).trim();
      stmts.push(env.DB.prepare(
        "INSERT INTO traders (handle, handle_lower, evm, followers, tier, calls, wins_2x, avg_mult, avg_buy_usd, pnl_30d, is_muted, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(handle) DO UPDATE SET evm=CASE WHEN excluded.evm!='' THEN excluded.evm ELSE traders.evm END, followers=MAX(traders.followers, excluded.followers), tier=excluded.tier, calls=excluded.calls, wins_2x=excluded.wins_2x, avg_mult=excluded.avg_mult, avg_buy_usd=excluded.avg_buy_usd, pnl_30d=excluded.pnl_30d, updated_at=excluded.updated_at"
      ).bind(h, h.toLowerCase(), String(t.evm || "").toLowerCase(), Number(t.followers || 0), String(t.tier || "normal"), Number(t.calls || 0), Number(t.wins_2x || 0), Number(t.avg_mult || 0), Number(t.avg_buy_usd || 0), Number(t.pnl_30d || 0), t.is_muted ? 1 : 0, nowSec));
    }
  }
  if (Array.isArray(body.alpha)) {
    for (const a of body.alpha.slice(0, 100)) {
      if (!a || !a.kind || !a.address) continue;
      stmts.push(env.DB.prepare(
        "INSERT INTO alpha_entities (kind, address, label, hits, tokens_json, peak_mcap, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(kind, address) DO UPDATE SET label=excluded.label, hits=excluded.hits, tokens_json=excluded.tokens_json, peak_mcap=MAX(alpha_entities.peak_mcap, excluded.peak_mcap), updated_at=excluded.updated_at"
      ).bind(String(a.kind), String(a.address).toLowerCase(), String(a.label || ""), Number(a.hits || 0), JSON.stringify(a.tokens || []), Number(a.peak_mcap || 0), nowSec));
    }
  }
  if (Array.isArray(body.outcomes)) {
    for (const o of body.outcomes.slice(0, 120)) {
      if (!o || !o.ca || !o.closed_at) continue;
      stmts.push(env.DB.prepare(
        "INSERT INTO trade_outcomes (ca, symbol, alerted, entry_mcap, peak_mcap, last_mcap, last_liq, peak_mult, is_rug, buyers_json, creator_wallet, bundle_pct, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(ca, closed_at, alerted) DO UPDATE SET peak_mcap=MAX(trade_outcomes.peak_mcap, excluded.peak_mcap), peak_mult=MAX(trade_outcomes.peak_mult, excluded.peak_mult), is_rug=MAX(trade_outcomes.is_rug, excluded.is_rug), creator_wallet=CASE WHEN excluded.creator_wallet!='' THEN excluded.creator_wallet ELSE trade_outcomes.creator_wallet END, bundle_pct=MAX(trade_outcomes.bundle_pct, excluded.bundle_pct)"
      ).bind(
        String(o.ca).toLowerCase(), String(o.symbol || "TOKEN"), o.alerted ? 1 : 0,
        Number(o.entry_mcap || 0), Number(o.peak_mcap || 0), Number(o.last_mcap || 0),
        Number(o.last_liq || 0), Number(o.peak_mult || 0), o.is_rug ? 1 : 0,
        JSON.stringify(Array.isArray(o.buyers) ? o.buyers : []),
        String(o.creator_wallet || "").toLowerCase(), Number(o.bundle_pct || 0), Number(o.closed_at || nowSec)
      ));
    }
  }
  try {
    for (let i = 0; i < stmts.length; i += 50) await env.DB.batch(stmts.slice(i, i + 50));
    if (pendingDedupD1BakTs > 0 && env.EDGE_KV) {
      await env.EDGE_KV.put("kv:dedup_d1_bak_ts", String(pendingDedupD1BakTs), { expirationTtl: 86400 }).catch(() => {});
    }
    return jsonResp({ ok: true, applied: stmts.length, kv_synced: hotKvSynced, ts: nowSec });
  } catch (err) {
    if (isD1QuotaErr(err)) {
      if (hotKvSynced) {
        return jsonResp({ ok: true, kv_synced: true, quota_exceeded: true, ts: nowSec });
      }
      return jsonResp({ ok: false, quota_exceeded: true, error: "d1_daily_write_limit" });
    }
    console.error(JSON.stringify({ event: "api_sync_error", err: String(err) }));
    return jsonResp({ ok: false, error: "d1_error" }, 500);
  }
}

async function handleLearningSummary(request, env) {
  const url = new URL(request.url);
  const days = Math.max(1, Math.min(30, Number(url.searchParams.get("days") || 7)));
  const since = Math.floor(Date.now() / 1000) - days * 86400;
  const rows = await env.DB.prepare(
    "SELECT entry_mcap, peak_mult, is_rug, alerted FROM trade_outcomes WHERE closed_at >= ?"
  ).bind(since).all();
  const items = rows.results || [];
  const buckets = {
    "<$50K": { n: 0, w2: 0, rugs: 0 },
    "$50K–$300K": { n: 0, w2: 0, rugs: 0 },
    "$300K+": { n: 0, w2: 0, rugs: 0 },
  };
  let total = 0, alertedTotal = 0, alerted2x = 0, totalRugs = 0;
  for (const r of items) {
    total++;
    const em = Number(r.entry_mcap || 0);
    const pm = Number(r.peak_mult || 0);
    const rug = Number(r.is_rug || 0) === 1;
    const isAl = Number(r.alerted || 0) === 1;
    if (isAl) { alertedTotal++; if (pm >= 2.0 && !rug) alerted2x++; }
    if (rug) totalRugs++;
    const bk = em < 50000 ? "<$50K" : (em < 300000 ? "$50K–$300K" : "$300K+");
    buckets[bk].n++;
    if (pm >= 2.0 && !rug) buckets[bk].w2++;
    if (rug) buckets[bk].rugs++;
  }
  let bestBucket = "", bestWr = -1, bestN = 0;
  for (const [k, v] of Object.entries(buckets)) {
    if (v.n >= 3) {
      const wr = v.w2 / v.n;
      if (wr > bestWr || (wr === bestWr && v.n > bestN)) { bestBucket = k; bestWr = wr; bestN = v.n; }
    }
  }
  const rugDevsRow = await env.DB.prepare("SELECT COUNT(*) AS cnt FROM alpha_entities WHERE kind = 'rugger_dev' AND hits >= 1").first();
  return jsonResp({
    ok: true,
    days,
    total_closed: total,
    alerted_total: alertedTotal,
    alerted_2x: alerted2x,
    rugs_total: totalRugs,
    best_bucket: bestBucket,
    best_bucket_wr: bestWr >= 0 ? Math.round(bestWr * 100) : 0,
    best_bucket_n: bestN,
    buckets,
    rugger_devs_count: Number(rugDevsRow?.cnt || 0),
  });
}

async function handleApiPrivateSync(request, env) {
  let body;
  try { body = await request.json(); } catch { return jsonResp({ ok: false, error: "bad_json" }, 400); }
  const nowSec = Math.floor(Date.now() / 1000);
  const stmts = [];
  let hotKvSynced = false;
  const kvUpsert = (k, v) =>
    env.DB.prepare(
      "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
    ).bind(k, JSON.stringify(v), nowSec);
  const kvHotWrites = [];
  const trackPrivateKv = (k, v) => {
    if (HOT_KV_EXACT.has(k)) kvHotWrites.push(putHotKv(env, k, v, 604800));
    stmts.push(kvUpsert(k, v));
  };

  const replaceInsiders = Boolean(body.replace_private_insiders);
  const replaceHops = Boolean(body.replace_funding_hops || (replaceInsiders && Array.isArray(body.funding_hops)));
  const [exInsiders, exCoBuy, exDevIns, exPreDp, exHops, exRep] = await Promise.all([
    Array.isArray(body.private_insiders) && !replaceInsiders ? getKvJson(env, "private_insiders_v1", []) : Promise.resolve(null),
    Array.isArray(body.co_buy_graph) ? getKvJson(env, "co_buy_graph_v1", []) : Promise.resolve(null),
    Array.isArray(body.dev_insider_graph) ? getKvJson(env, "dev_insider_graph_v1", []) : Promise.resolve(null),
    Array.isArray(body.pre_dexpaid_graph) ? getKvJson(env, "pre_dexpaid_graph_v1", []) : Promise.resolve(null),
    Array.isArray(body.funding_hops) && !replaceHops ? getKvJson(env, "funding_hops_v1", []) : Promise.resolve(null),
    !body.trader_rep_summary && Array.isArray(body.trader_rep_events) && body.trader_rep_events.length > 0
      ? getKvJson(env, "trader_rep_summary_v1", {})
      : Promise.resolve(null),
  ]);

  if (Array.isArray(body.private_insiders)) {
    const existing = replaceInsiders ? [] : exInsiders;
    const map = new Map();
    if (!replaceInsiders && Array.isArray(existing)) {
      for (const it of existing) {
        if (it && it.wallet) map.set(String(it.wallet), it);
      }
    }
    for (const r of body.private_insiders.slice(0, 300)) {
      if (!r || !r.wallet) continue;
      const wRaw = String(r.wallet).trim();
      const wKey = wRaw.startsWith("0x") || wRaw.startsWith("0X") ? wRaw.toLowerCase() : wRaw;
      const prev = replaceInsiders ? {} : (map.get(wKey) || {});
      const matchedDevRaw = String(r.matched_dev || prev.matched_dev || "").trim();
      const matchedDev = matchedDevRaw.startsWith("0x") || matchedDevRaw.startsWith("0X")
        ? matchedDevRaw.toLowerCase()
        : matchedDevRaw;
      const shadowWins = Array.isArray(r.shadow_alert_wins)
        ? r.shadow_alert_wins.slice(0, 15)
        : (Array.isArray(prev.shadow_alert_wins) ? prev.shadow_alert_wins.slice(0, 15) : []);
      const incomingStatus = String(r.status || prev.status || "candidate");
      const isPruned = incomingStatus.toLowerCase() === "pruned";
      map.set(wKey, {
        wallet: wKey,
        chain: String(r.chain || prev.chain || "solana").toLowerCase(),
        label: String(r.label || prev.label || ""),
        source: String(r.source || prev.source || ""),
        co_buy_whales: Array.isArray(r.co_buy_whales) ? r.co_buy_whales.slice(0, 20) : (prev.co_buy_whales || []),
        co_buy_hits: Math.max(Number(prev.co_buy_hits || 0), Number(r.co_buy_hits || 0)),
        pre_vip_hits: Math.max(Number(prev.pre_vip_hits || 0), Number(r.pre_vip_hits || 0)),
        runner_wins: Array.isArray(r.runner_wins) ? r.runner_wins.slice(0, 15) : (prev.runner_wins || []),
        funder: String(r.funder || prev.funder || ""),
        funder_kind: String(r.funder_kind || prev.funder_kind || ""),
        funder_label: String(r.funder_label || prev.funder_label || ""),
        is_cex_or_busy: Boolean(r.is_cex_or_busy ?? prev.is_cex_or_busy),
        matched_vip: String(r.matched_vip || prev.matched_vip || ""),
        matched_dev: matchedDev,
        is_dev_insider: Boolean(r.is_dev_insider || prev.is_dev_insider),
        is_dexpaid_insider: Boolean(r.is_dexpaid_insider || prev.is_dexpaid_insider),
        cluster_funder: String(r.cluster_funder || prev.cluster_funder || ""),
        cluster_promoted: isPruned ? false : Boolean(r.cluster_promoted || prev.cluster_promoted),
        shadow_alert_wins: shadowWins,
        conviction_score: Number(r.conviction_score ?? prev.conviction_score ?? 0),
        is_confirmed_alt: Boolean(r.is_confirmed_alt || prev.is_confirmed_alt),
        status: isPruned ? "pruned" : incomingStatus,
        notified_at: Math.max(Number(prev.notified_at || 0), Number(r.notified_at || 0)),
        updated_at: Number(r.updated_at || nowSec),
      });
    }
    const merged = Array.from(map.values())
      .sort((a, b) => Number(b.updated_at || 0) - Number(a.updated_at || 0))
      .slice(0, 300);
    trackPrivateKv("private_insiders_v1", merged);
  }

  if (Array.isArray(body.co_buy_graph)) {
    const existing = exCoBuy;
    const map = new Map();
    if (Array.isArray(existing)) {
      for (const it of existing) {
        if (it && it.pair_key) map.set(String(it.pair_key), it);
      }
    }
    for (const g of body.co_buy_graph.slice(0, 300)) {
      if (!g || !g.pair_key || !g.wallet || !g.vip_handle) continue;
      const pk = String(g.pair_key);
      const prev = map.get(pk) || {};
      const toks = Array.isArray(g.tokens) ? g.tokens.slice(0, 20) : (prev.tokens || []);
      map.set(pk, {
        pair_key: pk,
        wallet: String(g.wallet),
        vip_handle: String(g.vip_handle).toLowerCase().replace(/^@/, ""),
        chain: String(g.chain || prev.chain || "solana").toLowerCase(),
        tokens: toks,
        hits: Math.max(Number(prev.hits || 0), Number(g.hits || 0), toks.length),
        last_seen: Math.max(Number(prev.last_seen || 0), Number(g.last_seen || nowSec)),
      });
    }
    const merged = Array.from(map.values())
      .sort((a, b) => Number(b.hits || 0) - Number(a.hits || 0) || Number(b.last_seen || 0) - Number(a.last_seen || 0))
      .slice(0, 300);
    trackPrivateKv("co_buy_graph_v1", merged);
  }

  if (Array.isArray(body.dev_insider_graph)) {
    const existing = exDevIns;
    const map = new Map();
    if (Array.isArray(existing)) {
      for (const it of existing) {
        if (it && it.key) map.set(String(it.key), it);
      }
    }
    for (const g of body.dev_insider_graph.slice(0, 300)) {
      if (!g || !g.key || !g.wallet || !g.creator_wallet) continue;
      const k = String(g.key);
      const prev = map.get(k) || {};
      const toks = Array.isArray(g.tokens) ? g.tokens.slice(0, 15) : (prev.tokens || []);
      const cwRaw = String(g.creator_wallet).trim();
      const cwKey = cwRaw.startsWith("0x") || cwRaw.startsWith("0X") ? cwRaw.toLowerCase() : cwRaw;
      const bwRaw = String(g.wallet).trim();
      const bwKey = bwRaw.startsWith("0x") || bwRaw.startsWith("0X") ? bwRaw.toLowerCase() : bwRaw;
      map.set(k, {
        key: k,
        chain: String(g.chain || prev.chain || "solana").toLowerCase(),
        creator_wallet: cwKey,
        wallet: bwKey,
        tokens: toks,
        hits: Math.max(Number(prev.hits || 0), Number(g.hits || 0), toks.length),
        last_symbol: String(g.last_symbol || prev.last_symbol || "TOKEN").slice(0, 16),
        last_seen: Math.max(Number(prev.last_seen || 0), Number(g.last_seen || nowSec)),
      });
    }
    const merged = Array.from(map.values())
      .sort((a, b) => Number(b.hits || 0) - Number(a.hits || 0) || Number(b.last_seen || 0) - Number(a.last_seen || 0))
      .slice(0, 300);
    trackPrivateKv("dev_insider_graph_v1", merged);
  }

  if (Array.isArray(body.pre_dexpaid_graph)) {
    const existing = exPreDp;
    const map = new Map();
    if (Array.isArray(existing)) {
      for (const it of existing) {
        if (it && it.key) map.set(String(it.key), it);
      }
    }
    for (const g of body.pre_dexpaid_graph.slice(0, 300)) {
      if (!g || !g.key) continue;
      const k = String(g.key);
      const prev = map.get(k) || {};
      const toks = Array.isArray(g.tokens) ? g.tokens.slice(0, 15) : (prev.tokens || []);
      map.set(k, {
        key: k,
        chain: String(g.chain || prev.chain || "solana").toLowerCase(),
        wallet: String(g.wallet || prev.wallet || ""),
        label: String(g.label || prev.label || "").slice(0, 24),
        tokens: toks,
        hits: Math.max(Number(prev.hits || 0), Number(g.hits || 0), toks.length),
        last_symbol: String(g.last_symbol || prev.last_symbol || "TOKEN").slice(0, 16),
        last_seen: Math.max(Number(prev.last_seen || 0), Number(g.last_seen || nowSec)),
      });
    }
    const merged = Array.from(map.values())
      .sort((a, b) => Number(b.hits || 0) - Number(a.hits || 0) || Number(b.last_seen || 0) - Number(a.last_seen || 0))
      .slice(0, 300);
    trackPrivateKv("pre_dexpaid_graph_v1", merged);
  }

  if (Array.isArray(body.funding_hops)) {
    const existing = replaceHops ? [] : exHops;
    const map = new Map();
    if (!replaceHops && Array.isArray(existing)) {
      for (const it of existing) {
        const itSol = Number((it && it.sol_amount) || 0);
        if (
          it &&
          it.child &&
          it.parent &&
          Number(it.expires_at || 0) > nowSec &&
          !(itSol > 0 && (itSol < 0.25 || itSol > 25.0))
        ) {
          map.set(String(it.child), it);
        }
      }
    }
    for (const h of body.funding_hops.slice(0, 80)) {
      if (!h || !h.child || !h.parent || Number(h.expires_at || 0) <= nowSec) continue;
      const solAmt = Number(h.sol_amount || 0);
      if (solAmt > 0 && (solAmt < 0.25 || solAmt > 25.0)) continue;
      map.set(String(h.child), {
        chain: String(h.chain || "solana").toLowerCase(),
        parent: String(h.parent),
        child: String(h.child),
        parent_role: String(h.parent_role || "insider").slice(0, 24),
        parent_label: String(h.parent_label || "").slice(0, 32),
        sol_amount: solAmt,
        prev_symbol: String(h.prev_symbol || "").slice(0, 16),
        prev_token: String(h.prev_token || ""),
        prev_mult: Number(h.prev_mult || 0),
        prev_mcap: Number(h.prev_mcap || 0),
        hop_depth: Number(h.hop_depth || 1),
        created_at: Number(h.created_at || nowSec),
        expires_at: Number(h.expires_at || (nowSec + 72 * 3600)),
      });
    }
    // Enforce <= 2 active hops per parent (keep 2 newest active hops per parent, prune expired/excess)
    const sortedActive = Array.from(map.values())
      .filter((h) => h && h.child && h.parent && Number(h.expires_at || 0) > nowSec)
      .sort((a, b) => Number(b.created_at || 0) - Number(a.created_at || 0));
    const perParent = new Map();
    const merged = [];
    for (const h of sortedActive) {
      const pKey = String(h.parent).toLowerCase();
      const cnt = perParent.get(pKey) || 0;
      if (cnt >= 2) continue;
      perParent.set(pKey, cnt + 1);
      merged.push(h);
      if (merged.length >= 80) break;
    }
    trackPrivateKv("funding_hops_v1", merged);
  }

  if (body.trader_rep_summary && typeof body.trader_rep_summary === "object") {
    const entries = Object.entries(body.trader_rep_summary).slice(0, 400);
    const cleaned = {};
    for (const [k, v] of entries) {
      if (!v || typeof v !== "object") continue;
      const hk = String(k || "").trim().toLowerCase().replace(/^@/, "");
      if (!hk) continue;
      cleaned[hk] = {
        rep_sum: Number(v.rep_sum || 0),
        events_cnt: Number(v.events_cnt || 0),
        flipper_cnt: Number(v.flipper_cnt || 0),
        median_hold_min: Number(v.median_hold_min || 0),
      };
    }
    trackPrivateKv("trader_rep_summary_v1", cleaned);
  } else if (Array.isArray(body.trader_rep_events) && body.trader_rep_events.length > 0) {
    const existing = exRep || {};
    for (const e of body.trader_rep_events.slice(0, 200)) {
      if (!e || !e.handle_lower) continue;
      const hk = String(e.handle_lower).toLowerCase().replace(/^@/, "");
      const cur = existing[hk] || { rep_sum: 0, events_cnt: 0, flipper_cnt: 0, median_hold_min: 0 };
      cur.rep_sum = Number(cur.rep_sum || 0) + Number(e.delta || 0);
      cur.events_cnt = Number(cur.events_cnt || 0) + 1;
      if (e.reason === "thesis_flipper") cur.flipper_cnt = Number(cur.flipper_cnt || 0) + 1;
      existing[hk] = cur;
    }
    const trimmed = Object.fromEntries(Object.entries(existing).slice(0, 400));
    trackPrivateKv("trader_rep_summary_v1", trimmed);
  }

  if (kvHotWrites.length) {
    const kvRes = await Promise.all(kvHotWrites);
    if (kvRes.some(Boolean)) hotKvSynced = true;
  }
  if (Array.isArray(body.pinned_vips)) {
    const cleanVips = Array.from(new Set(body.pinned_vips.map((x) => String(x || "").trim().toLowerCase().replace(/^@/, "")).filter(Boolean))).sort();
    if (await putHotKv(env, "pinned_vips", cleanVips)) hotKvSynced = true;
    stmts.push(kvUpsert("pinned_vips", cleanVips));
  }

  if (body.live_traders_board && typeof body.live_traders_board === "object") {
    if (await putHotKv(env, "live_traders_board", body.live_traders_board)) hotKvSynced = true;
    stmts.push(kvUpsert("live_traders_board", body.live_traders_board));
  }

  if (body.trader_dossiers && typeof body.trader_dossiers === "object") {
    if (await putHotKv(env, "trader_dossiers", body.trader_dossiers)) hotKvSynced = true;
    stmts.push(kvUpsert("trader_dossiers", body.trader_dossiers));
  }

  if (body.last_private_csv_ts !== undefined && body.last_private_csv_ts !== null) {
    stmts.push(kvUpsert("last_private_csv_ts", Number(body.last_private_csv_ts || 0)));
  }

  if (!stmts.length) return jsonResp({ ok: true, applied: 0, ts: nowSec });
  try {
    for (let i = 0; i < stmts.length; i += 50) await env.DB.batch(stmts.slice(i, i + 50));
    return jsonResp({ ok: true, applied: stmts.length, kv_synced: hotKvSynced, ts: nowSec });
  } catch (err) {
    if (isD1QuotaErr(err)) {
      if (hotKvSynced) {
        return jsonResp({ ok: true, kv_synced: true, quota_exceeded: true, ts: nowSec });
      }
      return jsonResp({ ok: false, quota_exceeded: true, error: "d1_daily_write_limit" });
    }
    console.error(JSON.stringify({ event: "private_sync_error", err: String(err) }));
    return jsonResp({ ok: false, error: "d1_error" }, 500);
  }
}

async function handleApiPrivateState(env) {
  const [privateInsiders, coBuyGraph, devInsiderGraph, preDexPaidGraph, fundingHops, repSummary, pinnedVips, lastCsvTs] = await Promise.all([
    getD1FirstKvJson(env, "private_insiders_v1", []),
    getD1FirstKvJson(env, "co_buy_graph_v1", []),
    getD1FirstKvJson(env, "dev_insider_graph_v1", []),
    getD1FirstKvJson(env, "pre_dexpaid_graph_v1", []),
    getD1FirstKvJson(env, "funding_hops_v1", []),
    getD1FirstKvJson(env, "trader_rep_summary_v1", {}),
    getKvJson(env, "pinned_vips", null),
    getKvJson(env, "last_private_csv_ts", 0),
  ]);

  return jsonResp({
    ok: true,
    private_insiders: Array.isArray(privateInsiders) ? privateInsiders : [],
    co_buy_graph: Array.isArray(coBuyGraph) ? coBuyGraph : [],
    dev_insider_graph: Array.isArray(devInsiderGraph) ? devInsiderGraph : [],
    pre_dexpaid_graph: Array.isArray(preDexPaidGraph) ? preDexPaidGraph : [],
    funding_hops: Array.isArray(fundingHops) ? fundingHops : [],
    pinned_vips: Array.isArray(pinnedVips) ? pinnedVips : null,
    last_private_csv_ts: Number(lastCsvTs || 0),
    trader_rep_summary: repSummary && typeof repSummary === "object" ? repSummary : {},
  });
}

async function handleApiCommands(env) {
  const nowSec = Math.floor(Date.now() / 1000);
  const commands = [];
  try {
    await env.DB.prepare("UPDATE pending_commands SET status = 'pending' WHERE status = 'processing' AND created_at < ?").bind(nowSec - 330).run().catch(() => {});
    const rows = await env.DB.prepare("SELECT id, kind, payload_json, created_at FROM pending_commands WHERE status = 'pending' ORDER BY id ASC LIMIT 20").all();
    const items = rows.results || [];
    if (items.length > 0) {
      const ids = items.map((r) => r.id);
      await env.DB.prepare(`UPDATE pending_commands SET status = 'processing', created_at = ? WHERE id IN (${ids.map(() => "?").join(",")})`).bind(nowSec, ...ids).run().catch(() => {});
    }
    for (const r of items) {
      try {
        commands.push({ id: r.id, kind: r.kind, payload: JSON.parse(r.payload_json), created_at: r.created_at });
      } catch {}
    }
  } catch (err) {
    console.error(JSON.stringify({ event: "commands_d1_error", err: String(err) }));
  }
  if (env.EDGE_KV) {
    try {
      const raw = await env.EDGE_KV.get("pending_cmds", "json");
      if (Array.isArray(raw) && raw.length > 0) {
        let changed = false;
        const nextList = [];
        for (const item of raw) {
          if (!item || (nowSec - Number(item.created_at || 0)) > 21600) {
            changed = true;
            continue;
          }
          const refTs = Number(item.processing_at || item.created_at || 0);
          if (item.status === "pending" || (item.status === "processing" && (nowSec - refTs) > 330)) {
            commands.push({ id: item.id, kind: item.kind, payload: item.payload, created_at: item.created_at });
            nextList.push({ ...item, status: "processing", processing_at: nowSec });
            changed = true;
          } else {
            nextList.push(item);
          }
        }
        if (changed) {
          await env.EDGE_KV.put("pending_cmds", JSON.stringify(nextList), { expirationTtl: 3600 });
        }
      }
    } catch (kvErr) {
      console.error(JSON.stringify({ event: "commands_kv_error", err: String(kvErr) }));
    }
  }
  return jsonResp({ ok: true, commands });
}

async function handleApiCommandsAck(request, env) {
  const body = await request.json().catch(() => ({}));
  const ids = Array.isArray(body.ids) ? body.ids.map(Number).filter(Number.isFinite) : [];
  const idSet = new Set(ids);
  try {
    for (let i = 0; i < ids.length; i += 50) {
      const chunk = ids.slice(i, i + 50);
      await env.DB.prepare(`DELETE FROM pending_commands WHERE id IN (${chunk.map(() => "?").join(",")})`).bind(...chunk).run();
    }
    await env.DB.prepare("DELETE FROM pending_commands WHERE created_at < ?").bind(Math.floor(Date.now() / 1000) - 21600).run();
  } catch {}
  if (env.EDGE_KV && ids.length > 0) {
    try {
      const raw = await env.EDGE_KV.get("pending_cmds", "json");
      if (Array.isArray(raw) && raw.length > 0) {
        const cutoff = Math.floor(Date.now() / 1000) - 21600;
        const filtered = raw.filter((item) => item && !idSet.has(Number(item.id)) && Number(item.created_at || 0) >= cutoff);
        if (filtered.length !== raw.length) {
          if (filtered.length === 0) await env.EDGE_KV.delete("pending_cmds");
          else await env.EDGE_KV.put("pending_cmds", JSON.stringify(filtered), { expirationTtl: 3600 });
        }
      }
    } catch {}
  }
  return jsonResp({ ok: true, acked: ids.length });
}

async function triggerGitHubBotWorkflow(env, nowSec = Math.floor(Date.now() / 1000), { minCooldownSec = 1200 } = {}) {
  if (!env.GH_PAT) return { dispatched: false, reason: "no_gh_pat" };
  const repo = String(env.GH_REPO || "vampyrials/hex-oracle");
  if (env.EDGE_KV) {
    const lastDisp = Number((await env.EDGE_KV.get("kv:watchdog_dispatch_ts")) || 0);
    if (lastDisp && (nowSec - lastDisp) < minCooldownSec) {
      return { dispatched: false, reason: "cooldown" };
    }
  }
  try {
    const res = await fetch(`https://api.github.com/repos/${repo}/actions/workflows/bot.yml/dispatches`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GH_PAT}`,
        Accept: "application/vnd.github+json",
        "User-Agent": "hex-oracle-edge-watchdog",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ ref: "main" }),
      signal: AbortSignal.timeout(8000),
    });
    if (res.ok || res.status === 204) {
      if (env.EDGE_KV) {
        await env.EDGE_KV.put("kv:watchdog_dispatch_ts", String(nowSec), { expirationTtl: 3600 });
      }
      return { dispatched: true, reason: "ok" };
    }
    return { dispatched: false, reason: `http_${res.status}` };
  } catch (err) {
    console.error(JSON.stringify({ event: "watchdog_dispatch_error", err: String(err) }));
    return { dispatched: false, reason: "network_error" };
  }
}

async function handleScheduledWatchdog(env, nowSec = Math.floor(Date.now() / 1000)) {
  const hb = await getKvJson(env, "bot_heartbeat", null);
  if (!hb || !Number(hb.ts || 0)) {
    return { status: "no_heartbeat" };
  }
  const ageSec = nowSec - Number(hb.ts);
  if (ageSec < 720) {
    return { status: "healthy", ageSec };
  }
  const dispRes = await triggerGitHubBotWorkflow(env, nowSec, { minCooldownSec: 1200 });
  const dispatched = Boolean(dispRes.dispatched);
  let notified = false;
  // Silent owner-only DM at >=25m stale (NEVER message GROUP_CHAT_ID)
  const ownerCid = String(env.OWNER_CHAT_ID || "").trim();
  if (ageSec >= 1500 && ownerCid && env.TELEGRAM_BOT_TOKEN && env.EDGE_KV) {
    const lastDm = Number((await env.EDGE_KV.get("kv:watchdog_dm_ts")) || 0);
    if (!lastDm || (nowSec - lastDm) >= 3600) {
      const mins = Math.round(ageSec / 60);
      const dispTxt = dispatched ? "auto-restart triggered" : "check GitHub Actions";
      await tgCall(env, "sendMessage", {
        chat_id: ownerCid,
        text: `⚠️ <b>HEX // WATCHDOG</b> · scanner heartbeat stale <code>${mins}m</code> · ${dispTxt}`,
        parse_mode: "HTML",
        disable_notification: true,
      });
      notified = true;
      await env.EDGE_KV.put("kv:watchdog_dm_ts", String(nowSec), { expirationTtl: 7200 });
    }
  }
  return { status: "stale", ageSec, dispatched, notified };
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(handleScheduledWatchdog(env));
  },
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/" || path === "/health") {
      return jsonResp({ ok: true, service: "hex-oracle-edge", mode: "telegram-edge-accelerator", ts: Math.floor(Date.now() / 1000) });
    }
    if (path === "/telegram/webhook" && request.method === "POST") return handleTelegramWebhook(request, env, ctx);
    if (path === "/api/sync" && request.method === "POST") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiSync(request, env);
    }
    if (path === "/api/state" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      const nowSec = Math.floor(Date.now() / 1000);
      const cardsCutoff = nowSec - 72 * 3600;
      const cardsProm = env.DB.prepare(
        "SELECT ca, chat_id, msg_id, thread_id, entry_mcap, updated_at FROM alert_cards WHERE updated_at >= ? ORDER BY updated_at DESC LIMIT 40"
      ).bind(cardsCutoff).all().then((r) => (r && Array.isArray(r.results) ? r.results : [])).catch(() => []);
      const [mt, mtr, pv, ds, hb, rc] = await Promise.all([
        getKvJson(env, "muted_tokens", {}),
        getKvJson(env, "muted_traders", {}),
        getKvJson(env, "pinned_vips", null),
        getFresherDedupState(env),
        getKvJson(env, "bot_heartbeat", null),
        cardsProm,
      ]);
      return jsonResp({
        ok: true,
        muted_tokens: mt || {},
        muted_traders: mtr || {},
        pinned_vips: Array.isArray(pv) ? pv : null,
        dedup_state: ds && typeof ds === "object" ? ds : null,
        bot_heartbeat: hb && typeof hb === "object" ? hb : null,
        recent_cards: rc,
        edge_diag: {
          owner_last4: String(env.OWNER_CHAT_ID || "").trim().slice(-4),
          owner_len: String(env.OWNER_CHAT_ID || "").trim().length,
          owner_raw_len: String(env.OWNER_CHAT_ID || "").length,
          bot_id: String(env.TELEGRAM_BOT_TOKEN || "").trim().split(":")[0] || "",
          bot_raw_has_ws: /\s/.test(String(env.TELEGRAM_BOT_TOKEN || "")),
          group_last4: String(env.GROUP_CHAT_ID || "").trim().slice(-4),
        },
      });
    }
    if (path === "/api/private/sync" && request.method === "POST") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiPrivateSync(request, env);
    }
    if (path === "/api/private/state" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiPrivateState(env);
    }
    if (path === "/api/commands" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiCommands(env);
    }
    if (path === "/api/commands/ack" && request.method === "POST") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiCommandsAck(request, env);
    }
    if (path === "/api/card" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      const cardKey = String(url.searchParams.get("card_key") || "").trim();
      if (!cardKey) return jsonResp({ ok: false, error: "missing_card_key" }, 400);
      const row = await env.DB.prepare(
        "SELECT card_key, ca, chat_id, msg_id, thread_id, is_photo, entry_mcap, overview_html, markup_json, active_tab, updated_at FROM alert_cards WHERE card_key = ?"
      ).bind(cardKey).first().catch(() => null);
      return jsonResp({ ok: true, card: row || null });
    }
    if (path === "/api/learning/summary" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleLearningSummary(request, env);
    }
    if (path === "/api/positions" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      const store = await getUserPositions(env);
      return jsonResp({ ok: true, open: store.open, closed_count: store.closed.length, updated_at: store.updated_at });
    }
    if (path === "/api/positions/update" && request.method === "POST") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      const body = await request.json().catch(() => ({}));
      const updates = body && typeof body.updates === "object" && body.updates ? body.updates : {};
      const store = await getUserPositions(env);
      let changed = 0;
      for (const [posKey, patch] of Object.entries(updates)) {
        const cur = store.open[posKey];
        if (!cur || !patch || typeof patch !== "object") continue;
        for (const [fk, fv] of Object.entries(patch)) {
          if (!USER_POS_ALLOWED_UPDATE_FIELDS.has(fk)) continue;
          if (fk.startsWith("alerted_")) {
            const nextB = Boolean(cur[fk] || fv);
            if (Boolean(cur[fk]) !== nextB) {
              cur[fk] = nextB;
              changed += 1;
            }
          } else {
            const nextN = Number(fv);
            if (!Number.isFinite(nextN) || nextN < 0) continue;
            if (fk === "peak_mcap" || fk === "peak_liq") {
              if (nextN > Number(cur[fk] || 0)) {
                cur[fk] = nextN;
                changed += 1;
              }
            } else if (Number(cur[fk] || 0) !== nextN) {
              cur[fk] = nextN;
              changed += 1;
            }
          }
        }
      }
      if (changed > 0) {
        await saveUserPositions(env, store);
      }
      return jsonResp({ ok: true, changed, open_count: Object.keys(store.open).length });
    }
    return jsonResp({ ok: false, error: "not_found" }, 404);
  },
};
