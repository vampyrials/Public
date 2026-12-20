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
  return htmlText.replace(/<blockquote>[\s\S]*?<\/blockquote>/, newBq);
}

function normCa(caRaw) {
  const s = String(caRaw || "").trim();
  return s.startsWith("0x") || s.startsWith("0X") ? s.toLowerCase() : s;
}

function patchActionRow(markup, ca, { newMcBtn = null, tab = null } = {}) {
  if (!markup || !Array.isArray(markup.inline_keyboard)) return null;
  const caRaw = normCa(ca);
  const caLow = caRaw.toLowerCase();
  const nextKb = markup.inline_keyboard.map((row) =>
    row.map((btn) => {
      const copy = { ...btn };
      const cb = String(copy.callback_data || "");
      const cbLow = cb.toLowerCase();
      const isTabBtn = cbLow === `hld:${caLow}` || cbLow === `flw:${caLow}` || (cbLow === `ref:${caLow}` && (copy.text === "Обзор" || copy.text === "Overview"));
      if (isTabBtn && tab) {
        if (tab === "overview") return { text: "Холдеры", callback_data: `hld:${caRaw}` };
        return { text: "Обзор", callback_data: `ref:${caRaw}` };
      } else if (newMcBtn && cbLow === `ref:${caLow}` && copy.text !== "Обзор" && copy.text !== "Overview") {
        return { ...newMcBtn };
      }
      return copy;
    })
  );
  return { inline_keyboard: nextKb };
}

async function tgCall(env, method, body) {
  if (!env.TELEGRAM_BOT_TOKEN) return null;
  try {
    const r = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return await r.json();
  } catch (err) {
    console.error(JSON.stringify({ event: "tg_api_error", method, err: String(err) }));
    return null;
  }
}

async function getKvJson(env, key, fallback = null) {
  const row = await env.DB.prepare("SELECT value_json FROM kv_state WHERE key = ?").bind(key).first();
  if (!row || !row.value_json) return fallback;
  try { return JSON.parse(row.value_json); } catch { return fallback; }
}

async function setKvJson(env, key, val) {
  const now = Math.floor(Date.now() / 1000);
  await env.DB.prepare(
    "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
  ).bind(key, JSON.stringify(val), now).run();
}

async function enqueueCommand(env, kind, payload) {
  const now = Math.floor(Date.now() / 1000);
  await env.DB.prepare("INSERT INTO pending_commands (kind, payload_json, status, created_at) VALUES (?, ?, 'pending', ?)")
    .bind(kind, JSON.stringify(payload), now).run();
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
  await env.DB.prepare("UPDATE signals SET is_muted = ?, updated_at = ? WHERE ca = ?").bind(nowMuted ? 1 : 0, nowSec, ca).run();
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
  await env.DB.prepare("UPDATE traders SET is_muted = ?, updated_at = ? WHERE handle_lower = ?").bind(nowMuted ? 1 : 0, nowSec, h).run();
  return nowMuted;
}

async function handleTelegramWebhook(request, env, ctx) {
  if (!env.TG_WEBHOOK_SECRET) {
    return jsonResp({ ok: false, error: "webhook_not_configured" }, 503);
  }
  const hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
  if (!(await timingSafeEqualStr(hdr, env.TG_WEBHOOK_SECRET))) {
    return jsonResp({ ok: false, error: "unauthorized" }, 403);
  }
  let update;
  try { update = await request.json(); } catch { return jsonResp({ ok: false }, 400); }
  const ownerId = String(env.OWNER_CHAT_ID || "");
  const groupId = String(env.GROUP_CHAT_ID || "");
  if (!ownerId && !groupId) return jsonResp({ ok: false, error: "ids_not_configured" }, 503);

  if (update.callback_query) {
    const cb = update.callback_query;
    const cbId = String(cb.id || "");
    const data = String(cb.data || "");
    const fromId = String(cb.from?.id || "");
    const msg = cb.message || {};
    const chatId = String(msg.chat?.id || "");
    const msgId = Number(msg.message_id || 0);
    const isOwner = fromId === ownerId;
    if (chatId !== ownerId && chatId !== groupId) return jsonResp({ ok: true });

    const isPhoto = Boolean(msg.photo && msg.photo.length > 0);
    const cardKey = `${chatId}:${msgId}`;
    const nowSec = Math.floor(Date.now() / 1000);

    // 1. Mute Trader: mt:<handle>
    if (data.startsWith("mt:")) {
      if (!isOwner) { await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Только для владельца" }); return jsonResp({ ok: true }); }
      const handle = data.slice(3).trim().toLowerCase().replace(/^@/, "");
      const nowMuted = await toggleMuteTraderDb(env, handle);
      const mk = msg.reply_markup;
      if (mk && Array.isArray(mk.inline_keyboard) && msgId) {
        const newMk = {
          inline_keyboard: mk.inline_keyboard.map((row) => row.map((btn) =>
            btn.callback_data === data
              ? { ...btn, text: nowMuted ? "В муте" : "Кит" }
              : btn
          )),
        };
        ctx.waitUntil(Promise.all([
          tgCall(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: newMk }),
          env.DB.prepare("UPDATE alert_cards SET markup_json = ?, updated_at = ? WHERE card_key = ?").bind(JSON.stringify(newMk), nowSec, cardKey).run(),
        ]));
      }
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: nowMuted ? `🔇 @${handle} убран из соло-ленты` : `🔔 @${handle} возвращён в соло-ленту`,
      });
      return jsonResp({ ok: true });
    }

    // 2. Mute Token: mute:<ca>
    if (data.startsWith("mute:")) {
      if (!isOwner) { await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Только для владельца" }); return jsonResp({ ok: true }); }
      const ca = data.slice(5).trim().toLowerCase();
      const nowMuted = await toggleMuteTokenDb(env, ca);
      const mk = msg.reply_markup;
      if (mk && Array.isArray(mk.inline_keyboard) && msgId) {
        const newMk = {
          inline_keyboard: mk.inline_keyboard.map((row) => row.map((btn) =>
            btn.callback_data === data
              ? { ...btn, text: nowMuted ? "В муте" : "Мут" }
              : btn
          )),
        };
        ctx.waitUntil(Promise.all([
          tgCall(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: newMk }),
          env.DB.prepare("UPDATE alert_cards SET markup_json = ?, updated_at = ? WHERE card_key = ?").bind(JSON.stringify(newMk), nowSec, cardKey).run(),
        ]));
      }
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: nowMuted ? "🔕 Токен в муте на 24ч" : "🔔 Мут снят — сигналы активны",
      });
      return jsonResp({ ok: true });
    }

    // 3. Digest Tabs: dig:<coins|traders>
    if (data.startsWith("dig:")) {
      const tab = data.slice(4).trim();
      if (tab !== "coins" && tab !== "traders") {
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
        const specs = [["coins", "Монеты"], ["traders", "Трейдеры"]];
        const kb = { inline_keyboard: [specs.map(([k, lbl]) => { const b = { text: lbl, callback_data: `dig:${k}` }; if (k === tab) b.style = "primary"; return b; })] };
        const method = isPhoto ? "editMessageCaption" : "editMessageText";
        const body = isPhoto
          ? { chat_id: chatId, message_id: msgId, caption: tabHtml, parse_mode: "HTML", reply_markup: kb }
          : { chat_id: chatId, message_id: msgId, text: tabHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: kb };
        await tgCall(env, method, body);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: tab === "coins" ? "Монеты 24ч" : "Топ трейдеров" });
        return jsonResp({ ok: true });
      }
      await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ Загружаю вкладку…" });
      return jsonResp({ ok: true });
    }

    // 4. Legacy flw: -> graceful toast; Instant Card Tab hld:<ca> -> Holders ↔ Overview
    if (data.startsWith("flw:")) {
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Flow tab removed — use Overview / Holders" });
      return jsonResp({ ok: true });
    }
    if (data.startsWith("hld:")) {
      const caRaw = normCa(data.slice(4));
      const caDb = caRaw.toLowerCase();
      const [card, snap] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first(),
        env.DB.prepare("SELECT * FROM token_snapshots WHERE ca = ?").bind(caDb).first(),
      ]);
      const targetBq = snap?.holders_html;
      if (card?.overview_html && targetBq && msgId) {
        const updatedHtml = replaceMainBlockquote(card.overview_html, targetBq);
        const curMk = msg.reply_markup || (card.markup_json ? JSON.parse(card.markup_json) : null);
        const newMk = patchActionRow(curMk, caRaw, { tab: "holders" }) || curMk;
        const method = isPhoto ? "editMessageCaption" : "editMessageText";
        const body = isPhoto
          ? { chat_id: chatId, message_id: msgId, caption: updatedHtml, parse_mode: "HTML", reply_markup: newMk }
          : { chat_id: chatId, message_id: msgId, text: updatedHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: newMk };
        await tgCall(env, method, body);
        ctx.waitUntil(
          env.DB.prepare("UPDATE alert_cards SET active_tab = 'holders', markup_json = ?, updated_at = ? WHERE card_key = ?")
            .bind(JSON.stringify(newMk), nowSec, cardKey).run()
        );
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Холдеры ⚡" });
        return jsonResp({ ok: true });
      }
      await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ Сканирую холдеров…" });
      return jsonResp({ ok: true });
    }

    // 5. Instant Live MC Refresh / Return to Overview: ref:<ca>
    if (data.startsWith("ref:")) {
      const caRaw = normCa(data.slice(4));
      if (!/^(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})$/.test(caRaw)) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Invalid token address" });
        return jsonResp({ ok: true });
      }
      const caDb = caRaw.toLowerCase();
      const isSol = !caDb.startsWith("0x");
      const allowedChains = isSol ? ["solana"] : ["elysium", "base", "ethereum", "bsc"];
      const [card, sig] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first(),
        env.DB.prepare("SELECT entry_mcap FROM signals WHERE ca = ?").bind(caDb).first(),
      ]);
      let curMc = 0, liqUsd = 0, pairFound = false;
      try {
        const dsRes = await fetch(`https://api.dexscreener.com/latest/dex/tokens/${caRaw}`, { headers: { "User-Agent": "hex-oracle-edge/2.0" } });
        if (dsRes.ok) {
          const dsJson = await dsRes.json();
          const pairs = (dsJson?.pairs || []).filter((p) => {
            const pChain = String(p.chainId || "").toLowerCase();
            if (!allowedChains.includes(pChain) || String(p.baseToken?.address || "").toLowerCase() !== caDb) return false;
            const mc = Number(p.marketCap || p.fdv || 0);
            const liq = Number(p.liquidity?.usd || 0);
            if (!Number.isFinite(mc) || mc > 5e9) return false;
            if (mc > 0 && liq > 0 && (mc / liq) > 2000) return false;
            return true;
          });
          pairs.sort((a, b) => Number(b.liquidity?.usd || 0) - Number(a.liquidity?.usd || 0));
          if (pairs[0]) { curMc = Number(pairs[0].marketCap || pairs[0].fdv || 0); liqUsd = Number(pairs[0].liquidity?.usd || 0); pairFound = curMc > 0; }
        }
      } catch {}

      if (pairFound && card?.overview_html && msgId) {
        const entryMc = Number(card.entry_mcap || sig?.entry_mcap || 0);
        const newMcBtn = buildLiveMcBtn(caRaw, curMc, entryMc);
        const curMk = msg.reply_markup || (card.markup_json ? JSON.parse(card.markup_json) : null);
        const newMk = patchActionRow(curMk, caRaw, { newMcBtn, tab: "overview" }) || curMk;
        const [deltaS] = fmtMcDelta(curMc, entryMc);
        const toast = `⚡ MC ${fmtUsd(curMc)}${deltaS ? ` (${deltaS})` : ""} · Liq ${fmtUsd(liqUsd)}`;
        if (card.active_tab && card.active_tab !== "overview") {
          const method = isPhoto ? "editMessageCaption" : "editMessageText";
          const body = isPhoto
            ? { chat_id: chatId, message_id: msgId, caption: card.overview_html, parse_mode: "HTML", reply_markup: newMk }
            : { chat_id: chatId, message_id: msgId, text: card.overview_html, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: newMk };
          await tgCall(env, method, body);
        } else {
          await tgCall(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: msgId, reply_markup: newMk });
        }
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toast });
        ctx.waitUntil(Promise.all([
          env.DB.prepare("UPDATE alert_cards SET active_tab = 'overview', markup_json = ?, updated_at = ? WHERE card_key = ?").bind(JSON.stringify(newMk), nowSec, cardKey).run(),
          env.DB.prepare("UPDATE signals SET cur_mcap = ?, peak_mcap = MAX(peak_mcap, ?), liq_usd = ?, updated_at = ? WHERE ca = ?").bind(curMc, curMc, liqUsd, nowSec, caDb).run(),
          enqueueCommand(env, "refresh_card", { ca: caRaw, chat_id: chatId, msg_id: msgId, is_photo: isPhoto }),
        ]));
        return jsonResp({ ok: true });
      }
      await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ Обновляю карточку…" });
      return jsonResp({ ok: true });
    }

    await enqueueCommand(env, "callback_query", update);
    return jsonResp({ ok: true });
  }

  if (update.message) {
    const msg = update.message;
    const chatId = String(msg.chat?.id || "");
    const fromId = String(msg.from?.id || "");
    // Все slash-команды удалены: в личке владельца пропускаем голый EVM 0x... или Solana mint для авто-чека
    if (chatId !== ownerId || fromId !== ownerId) return jsonResp({ ok: true });
    const txt = String(msg.text || "").trim();
    const isEvmAddr = /\b0x[0-9a-fA-F]{40}\b/.test(txt);
    const isSolMint = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(txt);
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

  if (body.heartbeat && typeof body.heartbeat === "object") {
    stmts.push(env.DB.prepare("INSERT INTO kv_state (key, value_json, updated_at) VALUES ('bot_heartbeat', ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at").bind(JSON.stringify({ ...body.heartbeat, ts: nowSec }), nowSec));
  }
  if (body.kv && typeof body.kv === "object") {
    for (const [k, v] of Object.entries(body.kv)) {
      if (k === "muted_tokens" || k === "muted_traders") continue;
      stmts.push(env.DB.prepare("INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at").bind(String(k), JSON.stringify(v), nowSec));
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
  for (let i = 0; i < stmts.length; i += 50) await env.DB.batch(stmts.slice(i, i + 50));
  return jsonResp({ ok: true, applied: stmts.length, ts: nowSec });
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
  const rugDevsRow = await env.DB.prepare("SELECT COUNT(*) AS cnt FROM alpha_entities WHERE kind = 'rugger_dev' AND hits >= 2").first();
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

async function handleApiCommands(env) {
  const nowSec = Math.floor(Date.now() / 1000);
  await env.DB.prepare("UPDATE pending_commands SET status = 'pending' WHERE status = 'processing' AND created_at < ?").bind(nowSec - 90).run();
  const rows = await env.DB.prepare("SELECT id, kind, payload_json, created_at FROM pending_commands WHERE status = 'pending' ORDER BY id ASC LIMIT 20").all();
  const items = rows.results || [];
  if (items.length > 0) {
    const ids = items.map((r) => r.id);
    await env.DB.prepare(`UPDATE pending_commands SET status = 'processing' WHERE id IN (${ids.map(() => "?").join(",")})`).bind(...ids).run();
  }
  const commands = [];
  for (const r of items) {
    try {
      commands.push({ id: r.id, kind: r.kind, payload: JSON.parse(r.payload_json), created_at: r.created_at });
    } catch {}
  }
  return jsonResp({ ok: true, commands });
}

async function handleApiCommandsAck(request, env) {
  const body = await request.json().catch(() => ({}));
  const ids = Array.isArray(body.ids) ? body.ids.map(Number).filter(Number.isFinite) : [];
  for (let i = 0; i < ids.length; i += 50) {
    const chunk = ids.slice(i, i + 50);
    await env.DB.prepare(`DELETE FROM pending_commands WHERE id IN (${chunk.map(() => "?").join(",")})`).bind(...chunk).run();
  }
  await env.DB.prepare("DELETE FROM pending_commands WHERE created_at < ?").bind(Math.floor(Date.now() / 1000) - 21600).run();
  return jsonResp({ ok: true, acked: ids.length });
}

export default {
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
      const [mt, mtr] = await Promise.all([getKvJson(env, "muted_tokens", {}), getKvJson(env, "muted_traders", {})]);
      return jsonResp({ ok: true, muted_tokens: mt || {}, muted_traders: mtr || {} });
    }
    if (path === "/api/commands" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiCommands(env);
    }
    if (path === "/api/commands/ack" && request.method === "POST") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiCommandsAck(request, env);
    }
    if (path === "/api/learning/summary" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleLearningSummary(request, env);
    }
    return jsonResp({ ok: false, error: "not_found" }, 404);
  },
};
