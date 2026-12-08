/**
 * HEX // ORACLE Edge — Cloudflare Worker + D1
 * 1) Personal Obsidian Web Terminal (HEX // 00): live signals, whale leaderboard, Shadow & Winner Devs, 1-click actions.
 * 2) Cloud SQL State & Sync API for the Python 24/7 Elysium bot (/api/sync, /api/state, /api/commands).
 * 3) Instant 24/7 Telegram Edge Webhook (/telegram/webhook): <150ms button taps (tabs, live MC, mute, digest) + command queue.
 */

const BTN_ICON_REFRESH = "5258420634785947640";
const BTN_ICON_CHART = "5258391025281408576";
const BTN_ICON_HOLDERS = "5258513401784573443";
const BTN_ICON_FLOW = "5258152182150077732";
const BTN_ICON_BACK = "5258236805890710909";
const BTN_ICON_MUTE = "5258267368877989660";
const BTN_ICON_CROSS = "5258226313285607065";

const COOKIE_NAME = "hex_auth";

// ── Security Helpers (Web Crypto timing-safe comparison) ─────────────────────

async function timingSafeEqualStr(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  const enc = new TextEncoder();
  const [da, db] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  return crypto.subtle.timingSafeEqual(new Uint8Array(da), new Uint8Array(db));
}

function parseCookies(request) {
  const hdr = request.headers.get("Cookie") || "";
  const out = {};
  for (const part of hdr.split(";")) {
    const idx = part.indexOf("=");
    if (idx > 0) {
      out[part.slice(0, idx).trim()] = decodeURIComponent(part.slice(idx + 1).trim());
    }
  }
  return out;
}

async function isApiAuthed(request, env) {
  if (!env.API_SECRET) return false;
  const xKey = request.headers.get("X-API-Key") || "";
  if (xKey && (await timingSafeEqualStr(xKey, env.API_SECRET))) return true;
  const auth = request.headers.get("Authorization") || "";
  if (auth.startsWith("Bearer ")) {
    const tok = auth.slice(7).trim();
    if (await timingSafeEqualStr(tok, env.API_SECRET)) return true;
  }
  return false;
}

async function isDashAuthed(request, env) {
  if (!env.API_SECRET) return false;
  if (await isApiAuthed(request, env)) return true;
  const cookies = parseCookies(request);
  const tok = cookies[COOKIE_NAME] || "";
  return Boolean(tok && (await timingSafeEqualStr(tok, env.API_SECRET)));
}

function jsonResp(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

// ── Formatting & Telegram Helpers ────────────────────────────────────────────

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
  const c = Number(curMc || 0);
  const e = Number(entryMc || 0);
  if (c <= 0 || e <= 0 || !Number.isFinite(c) || !Number.isFinite(e)) return ["", ""];
  const r = c / e;
  if (r >= 1.2) return [`×${r.toFixed(1)}`, "success"];
  if (r >= 1.05) return [`+${Math.round((r - 1) * 100)}%`, "success"];
  if (r <= 0.95) return [`${Math.round((r - 1) * 100)}%`, "danger"];
  return ["", ""];
}

function buildLiveMcBtn(ca, curMc, entryMc) {
  const mcS = fmtShortMc(curMc);
  const btn = {
    text: mcS,
    callback_data: `ref:${ca}`,
    icon_custom_emoji_id: BTN_ICON_REFRESH,
  };
  const [delta, style] = fmtMcDelta(curMc, entryMc);
  if (delta && style) {
    btn.text = `${mcS} ${delta}`;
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
      const isTabBtn =
        cb === `hld:${caLow}` ||
        cb === `flw:${caLow}` ||
        (cb === `ref:${caLow}` && copy.text === "Обзор");
      if (isTabBtn && tab) {
        if (tab === "overview") {
          return { text: "Холдеры", callback_data: `hld:${caLow}`, icon_custom_emoji_id: BTN_ICON_HOLDERS };
        }
        if (tab === "holders") {
          return { text: "Поток", callback_data: `flw:${caLow}`, icon_custom_emoji_id: BTN_ICON_FLOW };
        }
        if (tab === "flow") {
          return { text: "Обзор", callback_data: `ref:${caLow}`, icon_custom_emoji_id: BTN_ICON_BACK };
        }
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
  try {
    return JSON.parse(row.value_json);
  } catch {
    return fallback;
  }
}

async function setKvJson(env, key, val) {
  const now = Math.floor(Date.now() / 1000);
  await env.DB.prepare(
    "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
  )
    .bind(key, JSON.stringify(val), now)
    .run();
}

async function enqueueCommand(env, kind, payload) {
  const now = Math.floor(Date.now() / 1000);
  await env.DB.prepare("INSERT INTO pending_commands (kind, payload_json, status, created_at) VALUES (?, ?, 'pending', ?)")
    .bind(kind, JSON.stringify(payload), now)
    .run();
}

async function toggleMuteTokenDb(env, caRaw) {
  const ca = caRaw.toLowerCase();
  const nowSec = Math.floor(Date.now() / 1000);
  const muted = (await getKvJson(env, "muted_tokens", {})) || {};
  // Prune expired (>24h)
  for (const [k, ts] of Object.entries(muted)) {
    if (nowSec - Number(ts || 0) > 86400) delete muted[k];
  }
  let nowMuted = false;
  if (muted[ca] && nowSec - Number(muted[ca]) <= 86400) {
    delete muted[ca];
    nowMuted = false;
  } else {
    muted[ca] = nowSec;
    nowMuted = true;
  }
  await setKvJson(env, "muted_tokens", muted);
  await env.DB.prepare("UPDATE signals SET is_muted = ?, updated_at = ? WHERE ca = ?")
    .bind(nowMuted ? 1 : 0, nowSec, ca)
    .run();
  return nowMuted;
}

async function toggleMuteTraderDb(env, handleRaw) {
  const h = handleRaw.trim().toLowerCase().replace(/^@/, "");
  const nowSec = Math.floor(Date.now() / 1000);
  const muted = (await getKvJson(env, "muted_traders", {})) || {};
  let nowMuted = false;
  if (muted[h]) {
    delete muted[h];
    nowMuted = false;
  } else {
    muted[h] = nowSec;
    nowMuted = true;
  }
  await setKvJson(env, "muted_traders", muted);
  await env.DB.prepare("UPDATE traders SET is_muted = ?, updated_at = ? WHERE handle_lower = ?")
    .bind(nowMuted ? 1 : 0, nowSec, h)
    .run();
  return nowMuted;
}

// ── Telegram Webhook Handler (Instant Edge <150ms) ───────────────────────────

async function handleTelegramWebhook(request, env, ctx) {
  if (env.TG_WEBHOOK_SECRET) {
    const hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!(await timingSafeEqualStr(hdr, env.TG_WEBHOOK_SECRET))) {
      return jsonResp({ ok: false, error: "unauthorized" }, 403);
    }
  }
  let update;
  try {
    update = await request.json();
  } catch {
    return jsonResp({ ok: false }, 400);
  }

  const ownerId = String(env.OWNER_CHAT_ID || "8057117424");
  const groupId = String(env.GROUP_CHAT_ID || "-1006018703691");

  // 1. Callback Query (Inline Buttons)
  if (update.callback_query) {
    const cb = update.callback_query;
    const cbId = String(cb.id || "");
    const data = String(cb.data || "");
    const fromId = String(cb.from?.id || "");
    const msg = cb.message || {};
    const chatId = String(msg.chat?.id || "");
    const msgId = Number(msg.message_id || 0);
    const isOwner = fromId === ownerId;
    const isAllowedChat = chatId === ownerId || chatId === groupId;
    if (!isAllowedChat) return jsonResp({ ok: true });

    const isPhoto = Boolean(msg.photo && msg.photo.length > 0);
    const cardKey = `${chatId}:${msgId}`;

    // A) Mute Trader: mt:<handle>
    if (data.startsWith("mt:")) {
      if (!isOwner) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Только для владельца" });
        return jsonResp({ ok: true });
      }
      const handle = data.slice(3).trim().toLowerCase().replace(/^@/, "");
      const nowMuted = await toggleMuteTraderDb(env, handle);
      const mk = msg.reply_markup;
      if (mk && Array.isArray(mk.inline_keyboard) && msgId) {
        const newKb = mk.inline_keyboard.map((row) =>
          row.map((btn) =>
            btn.callback_data === data
              ? { ...btn, text: nowMuted ? "В муте" : "Кит", icon_custom_emoji_id: nowMuted ? BTN_ICON_CROSS : BTN_ICON_MUTE }
              : btn
          )
        );
        ctx.waitUntil(
          tgCall(env, "editMessageReplyMarkup", {
            chat_id: chatId,
            message_id: msgId,
            reply_markup: { inline_keyboard: newKb },
          })
        );
      }
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: nowMuted ? `🔇 @${handle} убран из соло-ленты` : `🔔 @${handle} возвращён в соло-ленту`,
      });
      return jsonResp({ ok: true });
    }

    // B) Mute Token: mute:<ca>
    if (data.startsWith("mute:")) {
      if (!isOwner) {
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "Только для владельца" });
        return jsonResp({ ok: true });
      }
      const ca = data.slice(5).trim().toLowerCase();
      const nowMuted = await toggleMuteTokenDb(env, ca);
      const mk = msg.reply_markup;
      if (mk && Array.isArray(mk.inline_keyboard) && msgId) {
        const newKb = mk.inline_keyboard.map((row) =>
          row.map((btn) =>
            btn.callback_data === data
              ? { ...btn, text: nowMuted ? "В муте" : "Мут", icon_custom_emoji_id: nowMuted ? BTN_ICON_CROSS : BTN_ICON_MUTE }
              : btn
          )
        );
        ctx.waitUntil(
          tgCall(env, "editMessageReplyMarkup", {
            chat_id: chatId,
            message_id: msgId,
            reply_markup: { inline_keyboard: newKb },
          })
        );
      }
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: nowMuted ? "🔕 Токен в муте на 24ч" : "🔔 Мут снят — сигналы активны",
      });
      return jsonResp({ ok: true });
    }

    // C) Daily Digest Tabs: dig:<coins|traders|alpha>
    if (data.startsWith("dig:")) {
      const tab = data.slice(4).trim();
      const digestState = await getKvJson(env, "digest_latest", null);
      const tabHtml = digestState?.tabs?.[tab];
      if (tabHtml && msgId) {
        const specs = [
          ["coins", "Монеты", BTN_ICON_CHART],
          ["traders", "Трейдеры", BTN_ICON_HOLDERS],
          ["alpha", "Shadow", BTN_ICON_FLOW],
        ];
        const kb = {
          inline_keyboard: [
            specs.map(([k, lbl, ico]) => {
              const b = { text: lbl, callback_data: `dig:${k}`, icon_custom_emoji_id: ico };
              if (k === tab) b.style = "primary";
              return b;
            }),
          ],
        };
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

    // D) Instant Tab Switch: hld:<ca> / flw:<ca>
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
          env.DB.prepare("UPDATE alert_cards SET active_tab = ?, updated_at = ? WHERE card_key = ?")
            .bind(isHld ? "holders" : "flow", Math.floor(Date.now() / 1000), cardKey)
            .run()
        );
        await tgCall(env, "answerCallbackQuery", {
          callback_query_id: cbId,
          text: isHld ? "Холдеры · Сапплай ⚡" : "Поток китов ⚡",
        });
        return jsonResp({ ok: true });
      }
      // Snapshot not cached yet in D1 -> hand off seamlessly to Python
      await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", {
        callback_query_id: cbId,
        text: isHld ? "⏳ Сканирую холдеров…" : "⏳ Загружаю поток…",
      });
      return jsonResp({ ok: true });
    }

    // E) Instant Live MC Refresh / Overview Return: ref:<ca>
    if (data.startsWith("ref:")) {
      const ca = data.slice(4).trim().toLowerCase();
      const [card, sig] = await Promise.all([
        env.DB.prepare("SELECT * FROM alert_cards WHERE card_key = ?").bind(cardKey).first(),
        env.DB.prepare("SELECT entry_mcap FROM signals WHERE ca = ?").bind(ca).first(),
      ]);
      // Fetch fresh MC directly on Edge from DexScreener (~120ms)
      let curMc = 0;
      let liqUsd = 0;
      let pairFound = false;
      try {
        const dsRes = await fetch(`https://api.dexscreener.com/latest/dex/tokens/${ca}`, {
          headers: { "User-Agent": "hex-oracle-edge/1.0" },
        });
        if (dsRes.ok) {
          const dsJson = await dsRes.json();
          const pairs = (dsJson?.pairs || []).filter(
            (p) =>
              String(p.chainId || "").toLowerCase() === "elysium" &&
              String(p.baseToken?.address || "").toLowerCase() === ca
          );
          pairs.sort((a, b) => Number(b.liquidity?.usd || 0) - Number(a.liquidity?.usd || 0));
          const bp = pairs[0];
          if (bp) {
            curMc = Number(bp.marketCap || bp.fdv || 0);
            liqUsd = Number(bp.liquidity?.usd || 0);
            pairFound = curMc > 0;
          }
        }
      } catch {
        // Fallback to Python below
      }

      if (pairFound && card?.overview_html && msgId) {
        const entryMc = Number(card.entry_mcap || sig?.entry_mcap || 0);
        const newMcBtn = buildLiveMcBtn(ca, curMc, entryMc);
        const curMk = msg.reply_markup || (card.markup_json ? JSON.parse(card.markup_json) : null);
        const newMk = patchActionRow(curMk, ca, { newMcBtn, tab: "overview" }) || curMk;
        const [deltaS] = fmtMcDelta(curMc, entryMc);
        const toast = `⚡ MC ${fmtUsd(curMc)}${deltaS ? ` (${deltaS})` : ""} · Liq ${fmtUsd(liqUsd)}`;

        // If returning from Holders/Flow to Overview, restore overview caption right away; else update button immediately
        if (card.active_tab && card.active_tab !== "overview") {
          const method = isPhoto ? "editMessageCaption" : "editMessageText";
          const body = isPhoto
            ? { chat_id: chatId, message_id: msgId, caption: card.overview_html, parse_mode: "HTML", reply_markup: newMk }
            : { chat_id: chatId, message_id: msgId, text: card.overview_html, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: newMk };
          await tgCall(env, method, body);
        } else {
          await tgCall(env, "editMessageReplyMarkup", {
            chat_id: chatId,
            message_id: msgId,
            reply_markup: newMk,
          });
        }
        await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: toast });
        // Update D1 live MC & queue full Python chart+blockquote refresh in background
        const nowSec = Math.floor(Date.now() / 1000);
        ctx.waitUntil(
          Promise.all([
            env.DB.prepare("UPDATE alert_cards SET active_tab = 'overview', markup_json = ?, updated_at = ? WHERE card_key = ?")
              .bind(JSON.stringify(newMk), nowSec, cardKey)
              .run(),
            env.DB.prepare(
              "UPDATE signals SET cur_mcap = ?, peak_mcap = MAX(peak_mcap, ?), liq_usd = ?, updated_at = ? WHERE ca = ?"
            )
              .bind(curMc, curMc, liqUsd, nowSec, ca)
              .run(),
            enqueueCommand(env, "refresh_card", { ca, chat_id: chatId, msg_id: msgId, is_photo: isPhoto }),
          ])
        );
        return jsonResp({ ok: true });
      }

      // Fallback: queue full callback to Python
      await enqueueCommand(env, "callback_query", update);
      await tgCall(env, "answerCallbackQuery", { callback_query_id: cbId, text: "⏳ Обновляю карточку…" });
      return jsonResp({ ok: true });
    }

    // Any other callback -> queue for Python
    await enqueueCommand(env, "callback_query", update);
    return jsonResp({ ok: true });
  }

  // 2. Slash Commands / Owner Messages
  if (update.message) {
    const msg = update.message;
    const chatId = String(msg.chat?.id || "");
    const fromId = String(msg.from?.id || "");
    if (chatId !== ownerId && chatId !== groupId) return jsonResp({ ok: true });
    if (fromId !== ownerId) return jsonResp({ ok: true });

    const txt = String(msg.text || "").trim();
    if (txt === "/ping" || txt.startsWith("/ping@")) {
      const hb = await getKvJson(env, "bot_heartbeat", {});
      const ageS = hb?.ts ? Math.max(0, Math.floor(Date.now() / 1000) - Number(hb.ts)) : null;
      const statusTxt =
        ageS === null
          ? "⚠️ Python-воркер ещё не отчитался"
          : ageS <= 90
            ? `🟢 Онлайн (${ageS}с назад · блок ${hb.last_block || "?"})`
            : `🟡 Пауза/пересменка (${Math.floor(ageS / 60)}м назад)`;
      await tgCall(env, "sendMessage", {
        chat_id: chatId,
        message_thread_id: msg.message_thread_id,
        parse_mode: "HTML",
        text: `⚡ <b>HEX // ORACLE Edge</b>\n<blockquote><b>Cloudflare D1</b> <code>OK</code>\n<b>Worker</b> ${statusTxt}</blockquote>`,
      });
      return jsonResp({ ok: true });
    }

    // Queue all owner commands (/check, /addfomo, /digest, /status, /top, /shadow, bare CA, etc.) to Python
    if (txt) {
      await enqueueCommand(env, "message", update);
    }
    return jsonResp({ ok: true });
  }

  return jsonResp({ ok: true });
}

// ── Cloud Bridge API (Python <-> D1) ─────────────────────────────────────────

async function handleApiSync(request, env) {
  let body;
  try {
    body = await request.json();
  } catch {
    return jsonResp({ ok: false, error: "bad_json" }, 400);
  }
  const nowSec = Math.floor(Date.now() / 1000);
  const stmts = [];

  if (body.heartbeat && typeof body.heartbeat === "object") {
    stmts.push(
      env.DB.prepare(
        "INSERT INTO kv_state (key, value_json, updated_at) VALUES ('bot_heartbeat', ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
      ).bind(JSON.stringify({ ...body.heartbeat, ts: nowSec }), nowSec)
    );
  }

  if (body.kv && typeof body.kv === "object") {
    for (const [k, v] of Object.entries(body.kv)) {
      if (k === "muted_tokens" || k === "muted_traders") continue; // merged via dedicated endpoint/state
      stmts.push(
        env.DB.prepare(
          "INSERT INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at"
        ).bind(String(k), JSON.stringify(v), nowSec)
      );
    }
  }

  if (Array.isArray(body.signals)) {
    for (const s of body.signals.slice(0, 120)) {
      if (!s || !s.ca) continue;
      stmts.push(
        env.DB.prepare(`
          INSERT INTO signals (
            ca, symbol, tier, topic, entry_mcap, cur_mcap, peak_mcap, liq_usd, vol_h1,
            buys_pct, sec_text, whales_json, buyers_count, pool_address, is_rug, is_muted, alerted_at, updated_at
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(ca) DO UPDATE SET
            symbol = excluded.symbol,
            tier = COALESCE(NULLIF(excluded.tier, ''), signals.tier),
            topic = COALESCE(NULLIF(excluded.topic, ''), signals.topic),
            entry_mcap = CASE WHEN signals.entry_mcap > 0 THEN signals.entry_mcap ELSE excluded.entry_mcap END,
            cur_mcap = CASE WHEN excluded.cur_mcap > 0 THEN excluded.cur_mcap ELSE signals.cur_mcap END,
            peak_mcap = MAX(signals.peak_mcap, excluded.peak_mcap, excluded.cur_mcap),
            liq_usd = CASE WHEN excluded.liq_usd > 0 THEN excluded.liq_usd ELSE signals.liq_usd END,
            vol_h1 = CASE WHEN excluded.vol_h1 > 0 THEN excluded.vol_h1 ELSE signals.vol_h1 END,
            buys_pct = COALESCE(excluded.buys_pct, signals.buys_pct),
            sec_text = CASE WHEN excluded.sec_text != '' THEN excluded.sec_text ELSE signals.sec_text END,
            whales_json = CASE WHEN excluded.whales_json != '[]' THEN excluded.whales_json ELSE signals.whales_json END,
            buyers_count = MAX(signals.buyers_count, excluded.buyers_count),
            pool_address = CASE WHEN excluded.pool_address != '' THEN excluded.pool_address ELSE signals.pool_address END,
            is_rug = excluded.is_rug,
            updated_at = excluded.updated_at
        `).bind(
          String(s.ca).toLowerCase(),
          String(s.symbol || "TOKEN"),
          String(s.tier || "A"),
          String(s.topic || "feed"),
          Number(s.entry_mcap || 0),
          Number(s.cur_mcap || 0),
          Number(s.peak_mcap || s.cur_mcap || 0),
          Number(s.liq_usd || 0),
          Number(s.vol_h1 || 0),
          s.buys_pct === null || s.buys_pct === undefined ? null : Number(s.buys_pct),
          String(s.sec_text || ""),
          JSON.stringify(s.whales || []),
          Number(s.buyers_count || 1),
          String(s.pool_address || ""),
          s.is_rug ? 1 : 0,
          s.is_muted ? 1 : 0,
          Number(s.alerted_at || nowSec),
          nowSec
        )
      );
    }
  }

  if (Array.isArray(body.cards)) {
    for (const c of body.cards.slice(0, 60)) {
      if (!c || !c.card_key || !c.ca || !c.overview_html) continue;
      stmts.push(
        env.DB.prepare(`
          INSERT INTO alert_cards (card_key, ca, chat_id, msg_id, thread_id, is_photo, entry_mcap, overview_html, markup_json, active_tab, updated_at)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(card_key) DO UPDATE SET
            is_photo = excluded.is_photo,
            entry_mcap = CASE WHEN excluded.entry_mcap > 0 THEN excluded.entry_mcap ELSE alert_cards.entry_mcap END,
            overview_html = excluded.overview_html,
            markup_json = COALESCE(excluded.markup_json, alert_cards.markup_json),
            active_tab = excluded.active_tab,
            updated_at = excluded.updated_at
        `).bind(
          String(c.card_key),
          String(c.ca).toLowerCase(),
          String(c.chat_id || ""),
          Number(c.msg_id || 0),
          c.thread_id === null || c.thread_id === undefined ? null : Number(c.thread_id),
          c.is_photo ? 1 : 0,
          Number(c.entry_mcap || 0),
          String(c.overview_html),
          c.markup ? JSON.stringify(c.markup) : null,
          String(c.active_tab || "overview"),
          nowSec
        )
      );
    }
  }

  if (Array.isArray(body.snapshots)) {
    for (const sn of body.snapshots.slice(0, 60)) {
      if (!sn || !sn.ca) continue;
      stmts.push(
        env.DB.prepare(`
          INSERT INTO token_snapshots (ca, snap_json, holders_html, flow_html, updated_at)
          VALUES (?, ?, ?, ?, ?)
          ON CONFLICT(ca) DO UPDATE SET
            snap_json = CASE WHEN excluded.snap_json != '{}' THEN excluded.snap_json ELSE token_snapshots.snap_json END,
            holders_html = CASE WHEN excluded.holders_html != '' THEN excluded.holders_html ELSE token_snapshots.holders_html END,
            flow_html = CASE WHEN excluded.flow_html != '' THEN excluded.flow_html ELSE token_snapshots.flow_html END,
            updated_at = excluded.updated_at
        `).bind(
          String(sn.ca).toLowerCase(),
          JSON.stringify(sn.snap || {}),
          String(sn.holders_html || ""),
          String(sn.flow_html || ""),
          nowSec
        )
      );
    }
  }

  if (Array.isArray(body.traders)) {
    for (const t of body.traders.slice(0, 200)) {
      if (!t || !t.handle) continue;
      const h = String(t.handle).trim();
      stmts.push(
        env.DB.prepare(`
          INSERT INTO traders (handle, handle_lower, evm, followers, tier, calls, wins_2x, avg_mult, avg_buy_usd, pnl_30d, is_muted, updated_at)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(handle) DO UPDATE SET
            evm = CASE WHEN excluded.evm != '' THEN excluded.evm ELSE traders.evm END,
            followers = MAX(traders.followers, excluded.followers),
            tier = excluded.tier,
            calls = excluded.calls,
            wins_2x = excluded.wins_2x,
            avg_mult = excluded.avg_mult,
            avg_buy_usd = excluded.avg_buy_usd,
            pnl_30d = excluded.pnl_30d,
            updated_at = excluded.updated_at
        `).bind(
          h,
          h.toLowerCase(),
          String(t.evm || "").toLowerCase(),
          Number(t.followers || 0),
          String(t.tier || "normal"),
          Number(t.calls || 0),
          Number(t.wins_2x || 0),
          Number(t.avg_mult || 0),
          Number(t.avg_buy_usd || 0),
          Number(t.pnl_30d || 0),
          t.is_muted ? 1 : 0,
          nowSec
        )
      );
    }
  }

  if (Array.isArray(body.alpha)) {
    for (const a of body.alpha.slice(0, 100)) {
      if (!a || !a.kind || !a.address) continue;
      stmts.push(
        env.DB.prepare(`
          INSERT INTO alpha_entities (kind, address, label, hits, tokens_json, peak_mcap, updated_at)
          VALUES (?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(kind, address) DO UPDATE SET
            label = excluded.label,
            hits = excluded.hits,
            tokens_json = excluded.tokens_json,
            peak_mcap = MAX(alpha_entities.peak_mcap, excluded.peak_mcap),
            updated_at = excluded.updated_at
        `).bind(
          String(a.kind),
          String(a.address).toLowerCase(),
          String(a.label || ""),
          Number(a.hits || 0),
          JSON.stringify(a.tokens || []),
          Number(a.peak_mcap || 0),
          nowSec
        )
      );
    }
  }

  if (stmts.length > 0) {
    // Execute in chunks of 50 statements for D1 batch limits
    for (let i = 0; i < stmts.length; i += 50) {
      await env.DB.batch(stmts.slice(i, i + 50));
    }
  }

  return jsonResp({ ok: true, applied: stmts.length, ts: nowSec });
}

async function handleApiCommands(env) {
  const nowSec = Math.floor(Date.now() / 1000);
  // Reset any stuck 'processing' command older than 90s back to 'pending'
  await env.DB.prepare("UPDATE pending_commands SET status = 'pending' WHERE status = 'processing' AND created_at < ?")
    .bind(nowSec - 90)
    .run();
  const rows = await env.DB.prepare(
    "SELECT id, kind, payload_json, created_at FROM pending_commands WHERE status = 'pending' ORDER BY id ASC LIMIT 20"
  ).all();
  const items = rows.results || [];
  if (items.length > 0) {
    const ids = items.map((r) => r.id);
    const placeholders = ids.map(() => "?").join(",");
    await env.DB.prepare(`UPDATE pending_commands SET status = 'processing' WHERE id IN (${placeholders})`)
      .bind(...ids)
      .run();
  }
  return jsonResp({
    ok: true,
    commands: items.map((r) => ({
      id: r.id,
      kind: r.kind,
      payload: JSON.parse(r.payload_json),
      created_at: r.created_at,
    })),
  });
}

async function handleApiCommandsAck(request, env) {
  const body = await request.json().catch(() => ({}));
  const ids = Array.isArray(body.ids) ? body.ids.map(Number).filter(Number.isFinite) : [];
  if (ids.length > 0) {
    const ph = ids.map(() => "?").join(",");
    await env.DB.prepare(`DELETE FROM pending_commands WHERE id IN (${ph})`).bind(...ids).run();
  }
  // Prune stale commands older than 6h
  await env.DB.prepare("DELETE FROM pending_commands WHERE created_at < ?")
    .bind(Math.floor(Date.now() / 1000) - 21600)
    .run();
  return jsonResp({ ok: true, acked: ids.length });
}

// ── Web Terminal Data API & Actions ──────────────────────────────────────────

async function handleDashboardData(env) {
  const [hb, mutedTokens, mutedTraders, sigRes, trRes, shRes, wdRes, qCnt] = await Promise.all([
    getKvJson(env, "bot_heartbeat", {}),
    getKvJson(env, "muted_tokens", {}),
    getKvJson(env, "muted_traders", {}),
    env.DB.prepare("SELECT * FROM signals ORDER BY alerted_at DESC LIMIT 80").all(),
    env.DB.prepare("SELECT * FROM traders ORDER BY calls DESC, avg_mult DESC, followers DESC LIMIT 120").all(),
    env.DB.prepare("SELECT * FROM alpha_entities WHERE kind = 'shadow' ORDER BY hits DESC, peak_mcap DESC LIMIT 50").all(),
    env.DB.prepare("SELECT * FROM alpha_entities WHERE kind = 'winner_dev' ORDER BY peak_mcap DESC LIMIT 50").all(),
    env.DB.prepare("SELECT COUNT(*) as cnt FROM pending_commands WHERE status = 'pending'").first(),
  ]);

  const nowSec = Math.floor(Date.now() / 1000);
  const signals = (sigRes.results || []).map((r) => ({
    ...r,
    whales: JSON.parse(r.whales_json || "[]"),
    is_muted: Boolean(r.is_muted || (mutedTokens && mutedTokens[r.ca] && nowSec - Number(mutedTokens[r.ca]) <= 86400)),
  }));
  const traders = (trRes.results || []).map((r) => ({
    ...r,
    is_muted: Boolean(r.is_muted || (mutedTraders && mutedTraders[r.handle_lower])),
  }));
  const shadows = (shRes.results || []).map((r) => ({ ...r, tokens: JSON.parse(r.tokens_json || "[]") }));
  const winnerDevs = (wdRes.results || []).map((r) => ({ ...r, tokens: JSON.parse(r.tokens_json || "[]") }));

  return jsonResp({
    ok: true,
    now: nowSec,
    heartbeat: hb || {},
    queue_pending: Number(qCnt?.cnt || 0),
    signals,
    traders,
    shadows,
    winner_devs: winnerDevs,
  });
}

async function handleDashboardAction(request, env) {
  const body = await request.json().catch(() => ({}));
  const action = String(body.action || "");
  if (action === "toggle_mute_token" && body.ca) {
    const nowMuted = await toggleMuteTokenDb(env, String(body.ca));
    return jsonResp({ ok: true, is_muted: nowMuted });
  }
  if (action === "toggle_mute_trader" && body.handle) {
    const nowMuted = await toggleMuteTraderDb(env, String(body.handle));
    return jsonResp({ ok: true, is_muted: nowMuted });
  }
  if (action === "check_token" && body.ca) {
    const ca = String(body.ca).trim();
    if (!/^0x[a-fA-F0-9]{40}$/.test(ca)) return jsonResp({ ok: false, error: "invalid_ca" }, 400);
    await enqueueCommand(env, "message", {
      message: {
        chat: { id: Number(env.OWNER_CHAT_ID || "8057117424") },
        from: { id: Number(env.OWNER_CHAT_ID || "8057117424") },
        text: `/check ${ca}`,
      },
    });
    return jsonResp({ ok: true, queued: true });
  }
  if (action === "trigger_command" && body.cmd) {
    const allowed = new Set(["/status", "/digest", "/top", "/shadow", "/pause", "/resume"]);
    const cmd = String(body.cmd).trim();
    if (!allowed.has(cmd)) return jsonResp({ ok: false, error: "not_allowed" }, 400);
    await enqueueCommand(env, "message", {
      message: {
        chat: { id: Number(env.OWNER_CHAT_ID || "8057117424") },
        from: { id: Number(env.OWNER_CHAT_ID || "8057117424") },
        text: cmd,
      },
    });
    return jsonResp({ ok: true, queued: true });
  }
  return jsonResp({ ok: false, error: "unknown_action" }, 400);
}

// ── Obsidian Web Terminal HTML (HEX // 00) ───────────────────────────────────

const LOGIN_HTML = `<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>HEX // 00 — Вход</title>
<style>
  :root{--bg:#0A0B0F;--card:#11141C;--border:#1E2433;--em:#00E599;--cr:#FF3B5C;--txt:#E8ECF4;--dim:#7B8599}
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,'Inter',sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
  .box{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:28px;width:100%;max-width:360px;box-shadow:0 20px 60px rgba(0,0,0,.5)}
  .logo{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-weight:800;font-size:20px;letter-spacing:.08em;color:var(--em);margin-bottom:6px}
  .sub{color:var(--dim);font-size:13px;margin-bottom:20px}
  input{width:100%;background:#0A0B0F;border:1px solid var(--border);color:var(--txt);padding:12px 14px;border-radius:10px;font-family:ui-monospace,monospace;font-size:13px;outline:none;margin-bottom:12px}
  input:focus{border-color:var(--em)}
  button{width:100%;background:var(--em);color:#04110B;font-weight:700;border:none;border-radius:10px;padding:12px;font-size:14px;cursor:pointer}
</style>
</head>
<body>
  <form class="box" method="POST" action="/login">
    <div class="logo">HEX // 00</div>
    <div class="sub">Приватный терминал Elysium · введи токен доступа</div>
    <input type="password" name="token" placeholder="API_SECRET" autocomplete="current-password" required>
    <button type="submit">Войти в терминал</button>
  </form>
</body>
</html>`;

const TERMINAL_HTML = `<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>HEX // 00 — Elysium Terminal</title>
<style>
  :root{
    --bg:#0A0B0F;--card:#11141C;--card2:#161A25;--border:#1E2433;
    --em:#00E599;--cr:#FF3B5C;--gold:#F5B731;--sky:#38BDF8;
    --txt:#E8ECF4;--dim:#7B8599;--mono:ui-monospace,SFMono-Regular,Menlo,Monaco,monospace;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,'Inter',sans-serif;font-size:14px;line-height:1.45;padding-bottom:60px}
  a{color:inherit;text-decoration:none}
  .wrap{max-width:1180px;margin:0 auto;padding:16px}
  .top{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;padding:14px 18px;background:var(--card);border:1px solid var(--border);border-radius:16px;margin-bottom:14px}
  .brand{display:flex;align-items:center;gap:12px}
  .logo{font-family:var(--mono);font-weight:800;font-size:18px;letter-spacing:.08em;color:var(--em)}
  .pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;font-size:12px;font-family:var(--mono);background:#161B26;border:1px solid var(--border);color:var(--dim)}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--dim)}
  .dot.on{background:var(--em);box-shadow:0 0 10px var(--em)}
  .dot.warn{background:var(--gold)}
  .checkbar{display:flex;gap:8px;flex:1;max-width:420px}
  .checkbar input{flex:1;background:#0A0B0F;border:1px solid var(--border);color:var(--txt);padding:8px 12px;border-radius:10px;font-family:var(--mono);font-size:12px;outline:none}
  .checkbar input:focus{border-color:var(--em)}
  .btn{background:var(--card2);border:1px solid var(--border);color:var(--txt);padding:7px 12px;border-radius:10px;font-size:12px;font-weight:600;cursor:pointer;transition:.15s;display:inline-flex;align-items:center;gap:6px}
  .btn:hover{border-color:var(--em);color:var(--em)}
  .btn.em{background:rgba(0,229,153,.14);border-color:rgba(0,229,153,.4);color:var(--em)}
  .btn.cr{background:rgba(255,59,92,.14);border-color:rgba(255,59,92,.4);color:var(--cr)}
  .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-bottom:14px}
  .kpi{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:12px 14px}
  .kpi-l{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.06em;margin-bottom:4px}
  .kpi-v{font-family:var(--mono);font-size:20px;font-weight:700}
  .tabs{display:flex;gap:8px;overflow-x:auto;margin-bottom:14px;padding-bottom:2px}
  .tab{padding:9px 16px;border-radius:12px;background:var(--card);border:1px solid var(--border);color:var(--dim);font-weight:600;cursor:pointer;white-space:nowrap}
  .tab.active{background:rgba(0,229,153,.14);border-color:var(--em);color:var(--em)}
  .filters{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px;align-items:center}
  .chip{padding:5px 11px;border-radius:999px;background:var(--card);border:1px solid var(--border);color:var(--dim);font-size:12px;cursor:pointer}
  .chip.active{background:var(--card2);border-color:var(--sky);color:var(--txt)}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px}
  .card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:14px;display:flex;flex-direction:column;gap:10px}
  .card.muted{opacity:.48}
  .card.rug{border-color:rgba(255,59,92,.45)}
  .c-head{display:flex;align-items:center;justify-content:space-between;gap:8px}
  .sym{font-size:16px;font-weight:800;display:flex;align-items:center;gap:7px}
  .tier{font-family:var(--mono);font-size:11px;font-weight:800;padding:2px 7px;border-radius:6px}
  .tier.S{background:rgba(245,183,49,.18);color:var(--gold);border:1px solid rgba(245,183,49,.45)}
  .tier.A{background:rgba(0,229,153,.15);color:var(--em);border:1px solid rgba(0,229,153,.4)}
  .tier.B{background:rgba(123,133,153,.15);color:var(--dim);border:1px solid var(--border)}
  .badge{font-family:var(--mono);font-size:11px;padding:2px 7px;border-radius:6px;background:var(--card2);color:var(--dim)}
  .badge.combo{color:var(--gold);border:1px solid rgba(245,183,49,.3)}
  .badge.vip{color:var(--sky);border:1px solid rgba(56,189,248,.3)}
  .metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;background:#0D1017;border:1px solid #181D2B;border-radius:10px;padding:9px 10px;font-family:var(--mono)}
  .m-l{font-size:10px;color:var(--dim);margin-bottom:2px}
  .m-v{font-size:13px;font-weight:700}
  .up{color:var(--em)}.dn{color:var(--cr)}.gd{color:var(--gold)}
  .bar-wrap{height:6px;border-radius:999px;background:var(--cr);overflow:hidden}
  .bar-fill{height:100%;background:var(--em)}
  .sec{font-family:var(--mono);font-size:11px;color:#AEB8CC;background:#0D1017;padding:6px 9px;border-radius:8px;border:1px solid #181D2B}
  .whales{font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:auto}
  .actions a,.actions button{flex:1;justify-content:center;text-align:center;min-width:60px;padding:6px 8px;font-size:12px}
  table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--border);border-radius:14px;overflow:hidden}
  th,td{padding:10px 12px;text-align:left;border-bottom:1px solid #181D2B;font-size:13px}
  th{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.05em;background:#0D1017}
  td.mono{font-family:var(--mono)}
  .two-col{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}
  .panel{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:14px}
  .panel h3{font-size:14px;margin-bottom:10px;display:flex;align-items:center;justify-content:space-between}
  .row-item{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:9px 0;border-bottom:1px solid #181D2B}
  .row-item:last-child{border-bottom:none}
  .toast{position:fixed;bottom:18px;right:18px;background:#161C28;border:1px solid var(--em);color:var(--txt);padding:10px 14px;border-radius:10px;font-size:13px;display:none;z-index:99}
  @media(max-width:640px){.checkbar{max-width:100%;width:100%}.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div class="brand">
      <div class="logo">HEX // 00</div>
      <div class="pill"><span id="hb-dot" class="dot"></span><span id="hb-txt">Подключение…</span></div>
    </div>
    <form class="checkbar" onsubmit="submitCheck(event)">
      <input id="ca-inp" placeholder="0x... быстрый /check в Telegram" spellcheck="false">
      <button class="btn em" type="submit">Check</button>
    </form>
  </div>

  <div class="kpis">
    <div class="kpi"><div class="kpi-l">Сигналы</div><div class="kpi-v" id="k-sig">—</div></div>
    <div class="kpi"><div class="kpi-l">2x+ Ракеты</div><div class="kpi-v up" id="k-2x">—</div></div>
    <div class="kpi"><div class="kpi-l">FOMO Киты</div><div class="kpi-v" id="k-tr">—</div></div>
    <div class="kpi"><div class="kpi-l">Shadow / Devs</div><div class="kpi-v gd" id="k-al">—</div></div>
  </div>

  <div class="tabs">
    <div class="tab active" onclick="setTab('signals',this)">Сигналы</div>
    <div class="tab" onclick="setTab('traders',this)">Киты (Лидерборд)</div>
    <div class="tab" onclick="setTab('alpha',this)">Shadow & Devs</div>
    <div class="tab" onclick="setTab('system',this)">Система</div>
  </div>

  <div id="view"></div>
</div>
<div id="toast" class="toast"></div>
<script>
let DATA = null;
let TAB = 'signals';
let SIG_FILTER = 'all';
let TR_SEARCH = '';

const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
function fmtUsd(v){
  const n = Number(v||0);
  if(!n) return '—';
  if(n>=1e9) return '$'+(n/1e9).toFixed(2)+'B';
  if(n>=1e6) return '$'+(n/1e6).toFixed(2)+'M';
  if(n>=1e5) return '$'+Math.round(n/1e3)+'K';
  if(n>=1e3) return '$'+(n/1e3).toFixed(1)+'K';
  return '$'+Math.round(n);
}
function fmtAgo(ts){
  if(!ts) return '—';
  const d = Math.max(0, Math.floor(Date.now()/1000 - Number(ts)));
  if(d<60) return d+'с';
  if(d<3600) return Math.floor(d/60)+'м';
  if(d<86400) return Math.floor(d/3600)+'ч';
  return Math.floor(d/86400)+'д';
}
function showToast(msg){
  const el = document.getElementById('toast');
  el.textContent = msg; el.style.display = 'block';
  clearTimeout(window._t); window._t = setTimeout(()=>el.style.display='none', 2800);
}
function setTab(t, el){
  TAB = t;
  document.querySelectorAll('.tab').forEach(x=>x.classList.remove('active'));
  if(el) el.classList.add('active');
  render();
}
async function loadData(){
  try{
    const r = await fetch('/api/dashboard');
    if(r.status===401){ location.href='/login'; return; }
    DATA = await r.json();
    updateHeader();
    render();
  }catch(e){ console.error(e); }
}
function updateHeader(){
  if(!DATA) return;
  const hb = DATA.heartbeat || {};
  const age = hb.ts ? Math.max(0, DATA.now - Number(hb.ts)) : null;
  const dot = document.getElementById('hb-dot');
  const txt = document.getElementById('hb-txt');
  if(age !== null && age <= 120){
    dot.className = 'dot on';
    txt.textContent = 'LIVE · блок ' + (hb.last_block || '?') + ' · ' + age + 'с';
  } else if(age !== null){
    dot.className = 'dot warn';
    txt.textContent = 'Sync ' + fmtAgo(hb.ts) + ' назад';
  } else {
    dot.className = 'dot';
    txt.textContent = 'Ожидание бота…';
  }
  const sigs = DATA.signals || [];
  const x2 = sigs.filter(s => s.entry_mcap > 0 && (Math.max(s.peak_mcap||0, s.cur_mcap||0) / s.entry_mcap) >= 2.0).length;
  document.getElementById('k-sig').textContent = sigs.length;
  document.getElementById('k-2x').textContent = x2;
  document.getElementById('k-tr').textContent = (hb.fomo_db_count || (DATA.traders||[]).length);
  document.getElementById('k-al').textContent = (DATA.shadows||[]).length + ' / ' + (DATA.winner_devs||[]).length;
}
async function postAction(payload){
  const r = await fetch('/api/action', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  return await r.json();
}
async function toggleMuteToken(ca){
  const res = await postAction({action:'toggle_mute_token', ca});
  if(res.ok){ showToast(res.is_muted ? '🔕 Токен в муте' : '🔔 Мут снят'); loadData(); }
}
async function toggleMuteTrader(handle){
  const res = await postAction({action:'toggle_mute_trader', handle});
  if(res.ok){ showToast(res.is_muted ? '🔇 @'+handle+' в муте' : '🔔 @'+handle+' возвращён'); loadData(); }
}
async function submitCheck(ev){
  ev.preventDefault();
  const inp = document.getElementById('ca-inp');
  const ca = inp.value.trim();
  if(!ca) return;
  const res = await postAction({action:'check_token', ca});
  if(res.ok){ inp.value=''; showToast('✅ /check отправлен в Telegram-бот'); }
  else showToast('❌ Нужен валидный 0x-адрес (42 символа)');
}
async function runCmd(cmd){
  const res = await postAction({action:'trigger_command', cmd});
  if(res.ok) showToast('✅ Команда ' + cmd + ' в очереди');
}
function render(){
  if(!DATA) return;
  const v = document.getElementById('view');
  if(TAB==='signals'){
    let list = DATA.signals || [];
    if(SIG_FILTER==='combo') list = list.filter(s=>s.topic==='combo');
    if(SIG_FILTER==='vip') list = list.filter(s=>s.topic==='vip');
    if(SIG_FILTER==='2x') list = list.filter(s=>s.entry_mcap>0 && (Math.max(s.peak_mcap||0, s.cur_mcap||0)/s.entry_mcap)>=2.0);
    if(SIG_FILTER==='clean') list = list.filter(s=>!s.is_muted && !s.is_rug);
    v.innerHTML = \`
      <div class="filters">
        \${[['all','Все'],['combo','COMBO'],['vip','VIP / Shadow'],['2x','2x+ Ракеты'],['clean','Без мута/рагов']].map(([k,l])=>
          \`<span class="chip \${SIG_FILTER===k?'active':''}" onclick="SIG_FILTER='\${k}';render()">\${l}</span>\`
        ).join('')}
      </div>
      <div class="grid">\${list.map(s=>{
        const mult = (s.entry_mcap>0 && s.cur_mcap>0) ? (s.cur_mcap/s.entry_mcap) : 0;
        const pMult = (s.entry_mcap>0 && s.peak_mcap>0) ? (s.peak_mcap/s.entry_mcap) : 0;
        const mCls = mult>=1.15 ? 'up' : (mult>0 && mult<=0.85 ? 'dn' : '');
        const mTxt = mult>=1.2 ? '×'+mult.toFixed(1) : (mult>0 ? ((mult>=1?'+':'')+Math.round((mult-1)*100)+'%') : '—');
        const bp = (s.buys_pct!==null && s.buys_pct!==undefined) ? Number(s.buys_pct) : null;
        const whales = (s.whales||[]).slice(0,4).map(w=>'@'+esc(w)).join(' · ');
        return \`<div class="card \${s.is_muted?'muted':''} \${s.is_rug?'rug':''}">
          <div class="c-head">
            <div class="sym"><span>$\${esc(s.symbol)}</span>\${s.is_rug?'<span class="badge dn">RUG</span>':''}</div>
            <div style="display:flex;gap:6px;align-items:center">
              <span class="badge \${esc(s.topic)}">\${esc((s.topic||'feed').toUpperCase())}</span>
              <span class="badge">\${fmtAgo(s.alerted_at)}</span>
            </div>
          </div>
          <div class="metrics">
            <div><div class="m-l">ENTRY → LIVE</div><div class="m-v \${mCls}">\${fmtUsd(s.cur_mcap||s.entry_mcap)} <span>\${mTxt}</span></div></div>
            <div><div class="m-l">PEAK</div><div class="m-v gd">\${fmtUsd(s.peak_mcap)} \${pMult>=1.3?'×'+pMult.toFixed(1):''}</div></div>
            <div><div class="m-l">LIQ</div><div class="m-v">\${fmtUsd(s.liq_usd)}</div></div>
          </div>
          \${bp!==null?\`<div><div style="display:flex;justify-content:space-between;font-size:11px;color:var(--dim);margin-bottom:4px;font-family:var(--mono)"><span>BUY \${bp}%</span><span>SELL \${100-bp}%</span></div><div class="bar-wrap"><div class="bar-fill" style="width:\${bp}%"></div></div></div>\`:''}
          \${s.sec_text?\`<div class="sec">\${esc(s.sec_text)}</div>\`:''}
          \${whales?\`<div class="whales">Киты (\${s.buyers_count||1}): \${whales}</div>\`:''}
          <div class="actions">
            <a class="btn em" target="_blank" href="https://gmgn.ai/elysium/token/\${esc(s.ca)}">GMGN</a>
            <a class="btn" target="_blank" href="https://dexscreener.com/elysium/\${esc(s.ca)}">Dex</a>
            <a class="btn" target="_blank" href="https://elysium.kinetiq.xyz/explorer/token/\${esc(s.ca)}">Expl</a>
            <button class="btn \${s.is_muted?'cr':''}" onclick="toggleMuteToken('\${esc(s.ca)}')">\${s.is_muted?'В муте':'Мут'}</button>
          </div>
        </div>\`;
      }).join('') || '<div class="panel">Пока нет синхронизированных сигналов.</div>'}</div>\`;
  } else if(TAB==='traders'){
    let list = DATA.traders || [];
    if(TR_SEARCH) list = list.filter(t => t.handle_lower.includes(TR_SEARCH.toLowerCase()));
    v.innerHTML = \`
      <div class="filters">
        <input style="background:var(--card);border:1px solid var(--border);color:var(--txt);padding:7px 12px;border-radius:10px;min-width:220px;outline:none"
          placeholder="Поиск @ника…" value="\${esc(TR_SEARCH)}" oninput="TR_SEARCH=this.value;render()">
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Кит</th><th>Статус</th><th>Сделки</th><th>2x+</th><th>Avg ×</th><th>Ср. чек</th><th>Действие</th></tr></thead>
        <tbody>\${list.map(t=>{
          const wr = t.calls>0 ? Math.round((t.wins_2x/t.calls)*100) : 0;
          return \`<tr>
            <td><a target="_blank" href="https://fomo.family/profile/\${encodeURIComponent(t.handle)}" style="font-weight:700;color:var(--sky)">@\${esc(t.handle)}</a></td>
            <td><span class="badge \${t.tier==='vip'?'vip':''}">\${esc(t.tier.toUpperCase())}</span></td>
            <td class="mono">\${t.calls}</td>
            <td class="mono \${wr>=35?'up':''}">\${t.wins_2x} (\${wr}%)</td>
            <td class="mono gd">\${t.avg_mult>0?'×'+Number(t.avg_mult).toFixed(2):'—'}</td>
            <td class="mono">\${fmtUsd(t.avg_buy_usd)}</td>
            <td><button class="btn \${t.is_muted?'cr':''}" onclick="toggleMuteTrader('\${esc(t.handle)}')">\${t.is_muted?'В муте':'Мут'}</button></td>
          </tr>\`;
        }).join('')}</tbody>
      </table></div>\`;
  } else if(TAB==='alpha'){
    const sh = DATA.shadows || [];
    const wd = DATA.winner_devs || [];
    v.innerHTML = \`<div class="two-col">
      <div class="panel">
        <h3><span>🕵️ Shadow Smart</span><span class="badge">\${sh.length}</span></h3>
        \${sh.map(w=>\`<div class="row-item">
          <div>
            <a class="mono" style="color:var(--em);font-weight:700" target="_blank" href="https://elysium.kinetiq.xyz/explorer/address/\${esc(w.address)}">\${esc(w.address.slice(0,8))}..\${esc(w.address.slice(-4))}</a>
            <div style="font-size:12px;color:var(--dim)">\${(w.tokens||[]).slice(-4).map(t=>'$'+esc(t)).join(', ')}</div>
          </div>
          <span class="badge combo">\${w.hits} хитов</span>
        </div>\`).join('') || '<div style="color:var(--dim)">Пусто</div>'}
      </div>
      <div class="panel">
        <h3><span>🎯 Winner Devs (под прицелом)</span><span class="badge">\${wd.length}</span></h3>
        \${wd.map(w=>\`<div class="row-item">
          <div>
            <a class="mono" style="color:var(--gold);font-weight:700" target="_blank" href="https://elysium.kinetiq.xyz/explorer/address/\${esc(w.address)}">\${esc(w.address.slice(0,8))}..\${esc(w.address.slice(-4))}</a>
            <div style="font-size:12px;color:var(--dim)">\${esc(w.label||'')}</div>
          </div>
          <span class="badge up">\${fmtUsd(w.peak_mcap)}</span>
        </div>\`).join('') || '<div style="color:var(--dim)">Пусто</div>'}
      </div>
    </div>\`;
  } else {
    const hb = DATA.heartbeat || {};
    v.innerHTML = \`<div class="panel" style="display:flex;flex-direction:column;gap:12px">
      <h3><span>⚙️ Управление HEX // ORACLE</span><span class="badge">Очередь: \${DATA.queue_pending||0}</span></h3>
      <div class="sec">Блок Elysium: \${hb.last_block||'—'} · Циклов: \${hb.cycles||0} · Алертов: \${hb.alerts_sent||0} · FOMO база: \${hb.fomo_db_count||'—'} · Обновлено: \${fmtAgo(hb.ts)} назад</div>
      <div style="display:flex;flex-wrap:wrap;gap:8px">
        <button class="btn em" onclick="runCmd('/status')">/status</button>
        <button class="btn" onclick="runCmd('/digest')">/digest</button>
        <button class="btn" onclick="runCmd('/top')">/top</button>
        <button class="btn" onclick="runCmd('/shadow')">/shadow</button>
        <button class="btn cr" onclick="runCmd('/pause')">/pause</button>
        <button class="btn em" onclick="runCmd('/resume')">/resume</button>
      </div>
    </div>\`;
  }
}
loadData();
setInterval(loadData, 15000);
</script>
</body>
</html>`;

// ── Worker Fetch Entrypoint ──────────────────────────────────────────────────

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (path === "/health") {
      return jsonResp({ ok: true, service: "hex-oracle-edge", ts: Math.floor(Date.now() / 1000) });
    }

    if (path === "/telegram/webhook" && request.method === "POST") {
      return handleTelegramWebhook(request, env, ctx);
    }

    // One-click private magic auth link: /auth?token=<API_SECRET>
    if (path === "/auth" && request.method === "GET") {
      const tok = url.searchParams.get("token") || "";
      if (await timingSafeEqualStr(tok, env.API_SECRET || "")) {
        return new Response(null, {
          status: 302,
          headers: {
            Location: "/",
            "Set-Cookie": `${COOKIE_NAME}=${encodeURIComponent(tok)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000`,
          },
        });
      }
      return new Response("Invalid token", { status: 403 });
    }

    if (path === "/login") {
      if (request.method === "POST") {
        const fd = await request.formData();
        const tok = String(fd.get("token") || "").trim();
        if (await timingSafeEqualStr(tok, env.API_SECRET || "")) {
          return new Response(null, {
            status: 302,
            headers: {
              Location: "/",
              "Set-Cookie": `${COOKIE_NAME}=${encodeURIComponent(tok)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000`,
            },
          });
        }
        return new Response("Неверный токен", { status: 403 });
      }
      return new Response(LOGIN_HTML, { headers: { "Content-Type": "text/html; charset=utf-8" } });
    }

    // Machine-to-machine Python bot Bridge API
    if (path === "/api/sync" && request.method === "POST") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiSync(request, env);
    }
    if (path === "/api/state" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      const [mutedTokens, mutedTraders] = await Promise.all([
        getKvJson(env, "muted_tokens", {}),
        getKvJson(env, "muted_traders", {}),
      ]);
      return jsonResp({ ok: true, muted_tokens: mutedTokens || {}, muted_traders: mutedTraders || {} });
    }
    if (path === "/api/commands" && request.method === "GET") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiCommands(env);
    }
    if (path === "/api/commands/ack" && request.method === "POST") {
      if (!(await isApiAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleApiCommandsAck(request, env);
    }

    // Authenticated Web Terminal & Dashboard API
    if (path === "/api/dashboard" && request.method === "GET") {
      if (!(await isDashAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleDashboardData(env);
    }
    if (path === "/api/action" && request.method === "POST") {
      if (!(await isDashAuthed(request, env))) return jsonResp({ ok: false, error: "unauthorized" }, 401);
      return handleDashboardAction(request, env);
    }
    if (path === "/" || path === "/index.html") {
      if (!(await isDashAuthed(request, env))) {
        return new Response(null, { status: 302, headers: { Location: "/login" } });
      }
      return new Response(TERMINAL_HTML, {
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "no-store",
        },
      });
    }

    return jsonResp({ ok: false, error: "not_found" }, 404);
  },
};
