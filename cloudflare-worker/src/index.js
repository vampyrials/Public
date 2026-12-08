/**
 * HEX // ORACLE Edge — Cloudflare Worker + D1
 * Невидимый 24/7 ускоритель Telegram-кнопок + облачная БД D1:
 * 1) Instant Telegram Edge Webhook (/telegram/webhook): <150ms вкладки (Холдеры/Поток/Обзор),
 *    живой MC (ref:), мут токена/кита (mute:/mt:), вкладки дайджеста (dig:), /ping и очередь команд для Python.
 * 2) Cloud SQL State & Sync API (/api/sync, /api/state, /api/commands, /api/commands/ack).
 */

const BTN_ICON_REFRESH = "5258420634785947640";
const BTN_ICON_CHART = "5258391025281408576";
const BTN_ICON_HOLDERS = "5258513401784573443";
const BTN_ICON_FLOW = "5258152182150077732";
const BTN_ICON_BACK = "5258236805890710909";
const BTN_ICON_MUTE = "5258267368877989660";
const BTN_ICON_CROSS = "5258226313285607065";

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
  const btn = { text: fmtShortMc(curMc), callback_data: `ref:${ca}`, icon_custom_emoji_id: BTN_ICON_REFRESH };
  const [delta, style] = fmtMcDelta(curMc, entryMc);
  if (delta && style) {
    btn.text = `${btn.text} ${delta}`;
    btn.icon_custom_emoji_id = BTN_ICON_CHART;
    btn.style = style;
  }
  return btn;
}

function replaceMainBlockquote(htmlText, newBq) {
  if (!htmlText || !newBq) return htmlText;
  return htmlText.replace(/<blockquote>[\s\S]*?<\/blockquote>/, newBq);
}

function patchActionRow(markup, ca, { newMcBtn = null, tab = null } = {}) {
  if (!markup || !Array.isArray(markup.inline_keyboard)) return null;
  const caLow = ca.toLowerCase();
  const nextKb = markup.inline_keyboard.map((row) =>
    row.map((btn) => {
      const copy = { ...btn };
      const cb = String(copy.callback_data || "");
      const isTabBtn = cb === `hld:${caLow}` || cb === `flw:${caLow}` || (cb === `ref:${caLow}` && copy.text === "Обзор");
      if (isTabBtn && tab) {
        if (tab === "overview") return { text: "Холдеры", callback_data: `hld:${caLow}`, icon_custom_emoji_id: BTN_ICON_HOLDERS };
        if (tab === "holders") return { text: "Поток", callback_data: `flw:${caLow}`, icon_custom_emoji_id: BTN_ICON_FLOW };
        if (tab === "flow") return { text: "Обзор", callback_data: `ref:${caLow}`, icon_custom_emoji_id: BTN_ICON_BACK };
      } else if (newMcBtn && cb === `ref:${caLow}` && copy.text !== "Обзор") {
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
  if (env.TG_WEBHOOK_SECRET) {
    const hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!(await timingSafeEqualStr(hdr, env.TG_WEBHOOK_SECRET))) return jsonResp({ ok: false, error: "unauthorized" }, 403);
  }
  let update;
  try { update = await request.json(); } catch { return jsonResp({ ok: false }, 400); }
  const ownerId = String(env.OWNER_CHAT_ID || "8057117424");
  const groupId = String(env.GROUP_CHAT_ID || "-1006018703691");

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
              ? { ...btn, text: nowMuted ? "В муте" : "Кит", icon_custom_emoji_id: nowMuted ? BTN_ICON_CROSS : BTN_ICON_MUTE }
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
              ? { ...btn, text: nowMuted ? "В муте" : "Мут", icon_custom_emoji_id: nowMuted ? BTN_ICON_CROSS : BTN_ICON_MUTE }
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

    // 3. Digest Tabs: dig:<coins|traders|alpha>
    if (data.startsWith("dig:")) {
      const tab = data.slice(4).trim();
      const digestState = await getKvJson(env, "digest_latest", null);
      const tabHtml = digestState?.tabs?.[tab];
      if (tabHtml && msgId) {
        const specs = [["coins", "Монеты", BTN_ICON_CHART], ["traders", "Трейдеры", BTN_ICON_HOLDERS], ["alpha", "Shadow", BTN_ICON_FLOW]];
        const kb = { inline_keyboard: [specs.map(([k, lbl, ico]) => { const b = { text: lbl, callback_data: `dig:${k}`, icon_custom_emoji_id: ico }; if (k === tab) b.style = "primary"; return b; })] };
        const method = isPhoto ? "editMessageCaption" : "editMessageText";
        const body = isPhoto
          ? { chat_id: chatId, message_id: msgId, caption: tabHtml, parse_mode: "HTML", reply_markup: kb }
          : { chat_id: chatId, message_id: msgId, text: tabHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: kb };
        await tgCall(env, method, body);
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: `Вкладка: ${tab}` });
        return jsonResp({ ok: true });
      }
      await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ Загружаю вкладку…" });
      return jsonResp({ ok: true });
    }

    // 4. Instant Card Tabs: hld:<ca> / flw:<ca>
    if (data.startsWith("hld:") || data.startsWith("flw:")) {
      const isHld = data.startsWith("hld:");
      const ca = data.slice(4).trim().toLowerCase();
      const [card, snap] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first(),
        env.DB.prepare("SELECT * FROM token_snapshots WHERE ca = ?").bind(ca).first(),
      ]);
      const targetBq = isHld ? snap?.holders_html : snap?.flow_html;
      if (card?.overview_html && targetBq && msgId) {
        const updatedHtml = replaceMainBlockquote(card.overview_html, targetBq);
        const curMk = msg.reply_markup || (card.markup_json ? JSON.parse(card.markup_json) : null);
        const newMk = patchActionRow(curMk, ca, { tab: isHld ? "holders" : "flow" }) || curMk;
        const method = isPhoto ? "editMessageCaption" : "editMessageText";
        const body = isPhoto
          ? { chat_id: chatId, message_id: msgId, caption: updatedHtml, parse_mode: "HTML", reply_markup: newMk }
          : { chat_id: chatId, message_id: msgId, text: updatedHtml, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: newMk };
        await tgCall(env, method, body);
        ctx.waitUntil(
          env.DB.prepare("UPDATE alert_cards SET active_tab = ?, markup_json = ?, updated_at = ? WHERE card_key = ?")
            .bind(isHld ? "holders" : "flow", JSON.stringify(newMk), nowSec, cardKey).run()
        );
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: isHld ? "Холдеры · Сапплай ⚡" : "Поток китов ⚡" });
        return jsonResp({ ok: true });
      }
      await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: isHld ? "⏳ Сканирую холдеров…" : "⏳ Загружаю поток…" });
      return jsonResp({ ok: true });
    }

    // 5. Instant Live MC Refresh / Return to Overview: ref:<ca>
    if (data.startsWith("ref:")) {
      const ca = data.slice(4).trim().toLowerCase();
      const [card, sig] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first(),
        env.DB.prepare("SELECT entry_mcap FROM signals WHERE ca = ?").bind(ca).first(),
      ]);
      let curMc = 0, liqUsd = 0, pairFound = false;
      try {
        const dsRes = await fetch(`https://api.dexscreener.com/latest/dex/tokens/${ca}`, { headers: { "User-Agent": "hex-oracle-edge/2.0" } });
        if (dsRes.ok) {
          const dsJson = await dsRes.json();
          const pairs = (dsJson?.pairs || []).filter((p) => String(p.chainId || "").toLowerCase() === "elysium" && String(p.baseToken?.address || "").toLowerCase() === ca);
          pairs.sort((a, b) => Number(b.liquidity?.usd || 0) - Number(a.liquidity?.usd || 0));
          if (pairs[0]) { curMc = Number(pairs[0].marketCap || pairs[0].fdv || 0); liqUsd = Number(pairs[0].liquidity?.usd || 0); pairFound = curMc > 0; }
        }
      } catch {}

      if (pairFound && card?.overview_html && msgId) {
        const entryMc = Number(card.entry_mcap || sig?.entry_mcap || 0);
        const newMcBtn = buildLiveMcBtn(ca, curMc, entryMc);
        const curMk = msg.reply_markup || (card.markup_json ? JSON.parse(card.markup_json) : null);
        const newMk = patchActionRow(curMk, ca, { newMcBtn, tab: "overview" }) || curMk;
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
          env.DB.prepare("UPDATE signals SET cur_mcap = ?, peak_mcap = MAX(peak_mcap, ?), liq_usd = ?, updated_at = ? WHERE ca = ?").bind(curMc, curMc, liqUsd, nowSec, ca).run(),
          enqueueCommand(env, "refresh_card", { ca, chat_id: chatId, msg_id: msgId, is_photo: isPhoto }),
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
    if ((chatId !== ownerId && chatId !== groupId) || fromId !== ownerId) return jsonResp({ ok: true });
    const txt = String(msg.text || "").trim();
    if (txt === "/ping" || txt.startsWith("/ping@")) {
      const hb = await getKvJson(env, "bot_heartbeat", {});
      const ageS = hb?.ts ? Math.max(0, Math.floor(Date.now() / 1000) - Number(hb.ts)) : null;
      const statusTxt = ageS === null ? "⚠️ Воркер ещё не отчитался" : ageS <= 90 ? `🟢 Онлайн (${ageS}с · блок ${hb.last_block || "?"})` : `🟡 Пересменка (${Math.floor(ageS / 60)}м назад)`;
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        message_thread_id: msg.message_thread_id,
        parse_mode: "HTML",
        text: `⚡ <b>HEX // ORACLE Edge</b>\n<blockquote><b>Cloudflare D1</b> <code>OK</code>\n<b>Worker</b> ${statusTxt}</blockquote>`,
      });
      return jsonResp({ ok: true });
    }
    if (txt) await enqueueCommand(env, "message", update);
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
  for (let i = 0; i < stmts.length; i += 50) await env.DB.batch(stmts.slice(i, i + 50));
  return jsonResp({ ok: true, applied: stmts.length, ts: nowSec });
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
  return jsonResp({ ok: true, commands: items.map((r) => ({ id: r.id, kind: r.kind, payload: JSON.parse(r.payload_json), created_at: r.created_at })) });
}

async function handleApiCommandsAck(request, env) {
  const body = await request.json().catch(() => ({}));
  const ids = Array.isArray(body.ids) ? body.ids.map(Number).filter(Number.isFinite) : [];
  if (ids.length > 0) await env.DB.prepare(`DELETE FROM pending_commands WHERE id IN (${ids.map(() => "?").join(",")})`).bind(...ids).run();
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
    return jsonResp({ ok: false, error: "not_found" }, 404);
  },
};
