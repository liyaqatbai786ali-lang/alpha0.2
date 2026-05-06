import os, json, logging, asyncio
from datetime import datetime, timezone, timedelta

import requests
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
from matplotlib.patches import FancyArrowPatch
import matplotlib.gridspec as gridspec
from io import BytesIO

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ── CONFIG ──
BOT_TOKEN    = os.environ.get("BOT_TOKEN", "")
CLAUDE_KEY   = os.environ.get("CLAUDE_API_KEY", "")
CHAT_ID      = os.environ.get("CHAT_ID", "")
PREMIUM_ADJ  = 4.0

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

PKT = timezone(timedelta(hours=5))

# ══════════════════════════════════════════
# 1. FETCH DATA
# ══════════════════════════════════════════
def fetch_candles(interval, period, limit):
    for host in ["query1", "query2"]:
        try:
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/GC%3DF"
            r = requests.get(url, params={"interval": interval, "range": period,
                             "includePrePost": False},
                             headers={"User-Agent": "Mozilla/5.0",
                                      "Referer": "https://finance.yahoo.com"}, timeout=15)
            data = r.json()
            res  = data["chart"]["result"][0]
            ts   = res["timestamp"]
            q    = res["indicators"]["quote"][0]
            rows = []
            for i in range(max(0, len(ts)-limit), len(ts)):
                if q["close"][i] is None: continue
                dt = datetime.fromtimestamp(ts[i], tz=PKT)
                rows.append({"time": dt,
                             "open":  round(q["open"][i]  - PREMIUM_ADJ, 2),
                             "high":  round(q["high"][i]  - PREMIUM_ADJ, 2),
                             "low":   round(q["low"][i]   - PREMIUM_ADJ, 2),
                             "close": round(q["close"][i] - PREMIUM_ADJ, 2)})
            return pd.DataFrame(rows)
        except Exception as e:
            logger.warning(f"Yahoo {host} {interval} error: {e}")
    return pd.DataFrame()

def get_live_price():
    try:
        r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/XAUUSD%3DX",
                         params={"interval":"1m","range":"1d"},
                         headers={"User-Agent":"Mozilla/5.0"}, timeout=10)
        d = r.json()
        closes = [c for c in d["chart"]["result"][0]["indicators"]["quote"][0]["close"] if c]
        return round(closes[-1], 2)
    except:
        return None

# ══════════════════════════════════════════
# 2. CLAUDE ANALYSIS
# ══════════════════════════════════════════
def get_analysis(m15: pd.DataFrame, h1: pd.DataFrame, d1: pd.DataFrame,
                 live_price, pkt_time, session):
    system = """You are ALPHA 0.2 — Institutional XAUUSD Sniper AI by Asad x Zee System.

ANALYSIS STEPS:
1. D1 → overall trend, market phase, premium/discount
2. H1 → BOS/CHoCH, liquidity swept, fresh OBs/FVGs
3. M15 → nested OBs, confirmation patterns
4. Score each zone /100: D1 align+25, H1 OB+20, FVG+15, Liq swept+15, M15 shift+15, Session+10
5. ONE SIDE FOCUS — decide primary direction

ZONE RULES: width MAX $5 | SL $5-8 beyond zone | $1=10pips | fresh only | min 75%

RESPOND IN STRICT JSON — NO OTHER TEXT:
{
  "direction": "BEARISH or BULLISH or NEUTRAL",
  "focus": "SELL SIDE or BUY SIDE or WAIT",
  "phase": "Distribution or Markup or Accumulation or Markdown",
  "smart_money": "Selling or Buying or Ranging",
  "reason": "one line D1+H1 summary",
  "bias": "one line HTF bias",
  "best_window": "PKT time range",
  "key_level": 0000.00,
  "next_target": 0000.00,
  "skip_if": "condition",
  "zones": [
    {
      "side": "SELL",
      "name": "Zone name",
      "entry_low": 0000.00,
      "entry_high": 0000.00,
      "sl": 0000.00,
      "tp1": 0000.00,
      "tp2": 0000.00,
      "tp3": 0000.00,
      "confidence": 85,
      "score": 88,
      "type": "OB/FVG/Liquidity",
      "confirm": "M15 signal",
      "invalid": "break condition",
      "why": "reason this zone is strong"
    }
  ]
}
Return exactly 4 zones: 2 SELL + 2 BUY."""

    def df_to_list(df):
        rows = []
        for _, r in df.iterrows():
            rows.append({"t": r["time"].strftime("%m-%d %H:%M"),
                         "o": r["open"], "h": r["high"],
                         "l": r["low"],  "c": r["close"]})
        return rows

    user_msg = f"""XAUUSD LIVE DATA
Price: ${live_price} | Time: {pkt_time} | Session: {session}

M15 ({len(m15)} candles): {json.dumps(df_to_list(m15))}
H1  ({len(h1)} candles): {json.dumps(df_to_list(h1))}
D1  ({len(d1)} candles): {json.dumps(df_to_list(d1))}

Apply all steps. Return strict JSON only."""

    resp = requests.post("https://api.anthropic.com/v1/messages",
        headers={"x-api-key": CLAUDE_KEY,
                 "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": "claude-opus-4-20250514", "max_tokens": 3000,
              "system": system,
              "messages": [{"role": "user", "content": user_msg}]},
        timeout=60)

    text = resp.json()["content"][0]["text"].strip()
    # Clean JSON
    if "```" in text:
        text = text.split("```")[1]
        if text.startswith("json"): text = text[4:]
    return json.loads(text.strip())

# ══════════════════════════════════════════
# 3. DRAW CHART
# ══════════════════════════════════════════
def draw_chart(h1: pd.DataFrame, analysis: dict, live_price) -> BytesIO:
    df = h1.tail(40).reset_index(drop=True)

    fig = plt.figure(figsize=(14, 9), facecolor='#0d1117')
    gs  = gridspec.GridSpec(3, 1, height_ratios=[5, 1, 2], hspace=0.05)
    ax  = fig.add_subplot(gs[0])
    ax2 = fig.add_subplot(gs[1], sharex=ax)
    ax3 = fig.add_subplot(gs[2])

    # ── Candles ──
    for i, row in df.iterrows():
        color = '#26a69a' if row['close'] >= row['open'] else '#ef5350'
        ax.plot([i, i], [row['low'], row['high']], color=color, linewidth=0.8, zorder=2)
        body_h = abs(row['close'] - row['open'])
        body_b = min(row['open'], row['close'])
        rect = plt.Rectangle((i - 0.35, body_b), 0.7, max(body_h, 0.1),
                              color=color, zorder=3)
        ax.add_patch(rect)

    # ── Price Line ──
    ax.axhline(y=live_price, color='#FFD700', linewidth=1.2,
               linestyle='--', alpha=0.9, zorder=4)
    ax.text(len(df)+0.3, live_price, f' ${live_price}',
            color='#FFD700', va='center', fontsize=8.5, fontweight='bold')

    # ── Draw Zones ──
    zone_colors = {'SELL': ('#ef5350', '#ff8a80'), 'BUY': ('#26a69a', '#80cbc4')}
    zone_labels = []

    for z in analysis.get('zones', []):
        side   = z['side']
        color  = zone_colors[side][0]
        lcolor = zone_colors[side][1]
        entry_lo = z['entry_low']
        entry_hi = z['entry_high']

        # Entry Zone Box
        rect_e = plt.Rectangle((-0.5, entry_lo), len(df)+0.5,
                                entry_hi - entry_lo,
                                color=color, alpha=0.25, zorder=1)
        ax.add_patch(rect_e)
        ax.axhline(y=entry_lo, color=color, linewidth=1.0, linestyle='-', alpha=0.7)
        ax.axhline(y=entry_hi, color=color, linewidth=1.0, linestyle='-', alpha=0.7)

        # SL Line
        ax.axhline(y=z['sl'], color='#ff1744', linewidth=1.0,
                   linestyle=':', alpha=0.8)
        ax.text(len(df)-1, z['sl'], f" SL ${z['sl']}", color='#ff1744',
                va='bottom', fontsize=7.5)

        # TP Lines
        for tp_key, tp_color, tp_label in [
            ('tp1','#69f0ae','TP1'), ('tp2','#40c4ff','TP2'), ('tp3','#ea80fc','TP3')]:
            ax.axhline(y=z[tp_key], color=tp_color, linewidth=0.9,
                       linestyle='--', alpha=0.7)
            ax.text(len(df)-1, z[tp_key], f" {tp_label} ${z[tp_key]}",
                    color=tp_color, va='bottom', fontsize=7.5)

        # Zone Label
        mid = (entry_lo + entry_hi) / 2
        emoji = '🔸' if side == 'SELL' else '🔹'
        ax.text(0.5, mid,
                f"{emoji} {side} — {z['name']} ({z['confidence']}%)",
                color=lcolor, va='center', fontsize=8, fontweight='bold',
                bbox=dict(boxstyle='round,pad=0.2', facecolor='#0d1117', alpha=0.7))

        zone_labels.append(mpatches.Patch(color=color,
                           label=f"{side}: {z['name']} | Conf:{z['confidence']}%"))

    # ── Styling ──
    ax.set_facecolor('#0d1117')
    ax.tick_params(colors='#8b949e', labelsize=7)
    ax.yaxis.tick_right()
    for spine in ax.spines.values(): spine.set_color('#30363d')
    ax.set_xlim(-1, len(df)+2)
    plt.setp(ax.get_xticklabels(), visible=False)

    # Direction badge
    dir_color = '#ef5350' if 'BEAR' in analysis['direction'] else \
                '#26a69a' if 'BULL' in analysis['direction'] else '#FFA726'
    dir_emoji  = '🔴' if 'BEAR' in analysis['direction'] else \
                 '🟢' if 'BULL' in analysis['direction'] else '🟡'

    ax.text(0.01, 0.98,
            f"{dir_emoji} {analysis['direction']} | {analysis['focus']} | {analysis['phase']}",
            transform=ax.transAxes, color=dir_color, fontsize=10, fontweight='bold',
            va='top', bbox=dict(boxstyle='round,pad=0.4', facecolor='#161b22', alpha=0.9))

    # Title
    pkt_now = datetime.now(PKT).strftime('%Y-%m-%d %H:%M PKT')
    ax.set_title(f"⚡ ALPHA 0.2 | XAUUSD H1 | ${live_price} | {pkt_now}",
                 color='#e6edf3', fontsize=11, fontweight='bold', pad=8)

    # Legend
    ax.legend(handles=zone_labels, loc='lower left', fontsize=7.5,
              facecolor='#161b22', edgecolor='#30363d', labelcolor='#e6edf3')

    # ── Volume bars (ax2) ──
    ax2.set_facecolor('#0d1117')
    ax2.set_ylabel('', color='#8b949e')
    ax2.tick_params(colors='#8b949e', labelsize=6)
    ax2.set_xlim(-1, len(df)+2)
    for spine in ax2.spines.values(): spine.set_color('#30363d')
    plt.setp(ax2.get_xticklabels(), visible=False)

    # ── Text Panel (ax3) ──
    ax3.set_facecolor('#161b22')
    ax3.axis('off')
    zones_text = ""
    for z in analysis.get('zones', []):
        e = '🔸' if z['side']=='SELL' else '🔹'
        zones_text += f"{e} {z['side']} — {z['name']} | Entry: ${z['entry_low']}-${z['entry_high']} | SL: ${z['sl']} | TP1: ${z['tp1']} | TP2: ${z['tp2']} | Conf: {z['confidence']}%\n"

    info_text = (
        f"⚡ HTF BIAS: {analysis.get('bias','N/A')}\n"
        f"🏦 SMART MONEY: {analysis.get('smart_money','N/A')}  |  "
        f"💡 KEY LEVEL: ${analysis.get('key_level','N/A')}  |  "
        f"🎯 TARGET: ${analysis.get('next_target','N/A')}\n"
        f"🕐 WINDOW: {analysis.get('best_window','N/A')}  |  "
        f"⚠️ SKIP IF: {analysis.get('skip_if','N/A')}\n\n"
        f"{zones_text}"
        f"📌 {analysis.get('reason','N/A')}"
    )

    ax3.text(0.01, 0.95, info_text, transform=ax3.transAxes,
             color='#e6edf3', fontsize=8.2, va='top', fontfamily='monospace',
             linespacing=1.6)

    plt.tight_layout(pad=0.5)
    buf = BytesIO()
    plt.savefig(buf, format='png', dpi=130, bbox_inches='tight',
                facecolor='#0d1117')
    plt.close()
    buf.seek(0)
    return buf

# ══════════════════════════════════════════
# 4. FORMAT TEXT MESSAGE
# ══════════════════════════════════════════
def format_message(analysis, live_price, pkt_time, session):
    d = analysis
    dir_emoji = '🔴' if 'BEAR' in d['direction'] else '🟢' if 'BULL' in d['direction'] else '🟡'
    foc_emoji = '🔴' if 'SELL' in d['focus'] else '🟢' if 'BUY' in d['focus'] else '🟡'

    msg = f"""🏆 *ALPHA 0.2 — XAUUSD SNIPER*
━━━━━━━━━━━━━━━━━━━━━━━━━━━
💰 Price   : *${live_price}*
🕐 Time    : {pkt_time}
📍 Session : {session}
━━━━━━━━━━━━━━━━━━━━━━━━━━━
🧭 DIRECTION    : {dir_emoji} *{d['direction']}*
🎯 FOCUS        : {foc_emoji} *{d['focus']}*
📊 PHASE        : {d['phase']}
🏦 SMART MONEY  : {d['smart_money']}
📌 WHY          : _{d['reason']}_
━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"""

    for z in d.get('zones', []):
        e = '🔸' if z['side'] == 'SELL' else '🔹'
        rr1 = round(abs(z['entry_low']-z['tp1'])/abs(z['entry_high']-z['sl']),1) if z['sl'] != z['entry_high'] else '?'
        rr2 = round(abs(z['entry_low']-z['tp2'])/abs(z['entry_high']-z['sl']),1) if z['sl'] != z['entry_high'] else '?'
        rr3 = round(abs(z['entry_low']-z['tp3'])/abs(z['entry_high']-z['sl']),1) if z['sl'] != z['entry_high'] else '?'
        msg += f"""{e} *{z['side']} — {z['name']}*
┌ Entry  : ${z['entry_low']} – ${z['entry_high']}
├ SL     : ${z['sl']}
├ TP1    : ${z['tp1']} [1:{rr1}]
├ TP2    : ${z['tp2']} [1:{rr2}]
├ TP3    : ${z['tp3']} [1:{rr3}]
├ Conf   : {z['confidence']}% | Score: {z['score']}/100
├ Type   : {z['type']}
├ Confirm: {z['confirm']}
├ Invalid: {z['invalid']}
└ Why    : _{z['why']}_\n\n"""

    msg += f"""━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚡ BIAS     : {d['bias']}
💡 KEY LVL  : ${d['key_level']}
🎯 TARGET   : ${d['next_target']}
🕐 WINDOW   : {d['best_window']}
⚠️ SKIP IF : {d['skip_if']}
━━━━━━━━━━━━━━━━━━━━━━━━━━━
_Alpha 0.2 by Asad x Zee System_ 🤖"""
    return msg

# ══════════════════════════════════════════
# 5. TELEGRAM HANDLERS
# ══════════════════════════════════════════
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 *Alpha 0.2 Sniper Bot*\n\n"
        "/analyze — Full analysis + chart\n"
        "/london  — London session focus\n"
        "/ny      — NY session focus\n"
        "/status  — Bot status\n"
        "/help    — Show commands",
        parse_mode='Markdown')

async def status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    pkt_now = datetime.now(PKT).strftime('%Y-%m-%d %H:%M PKT')
    await update.message.reply_text(
        f"✅ *Alpha 0.2 Bot — ONLINE*\n🕐 {pkt_now}", parse_mode='Markdown')

async def analyze(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Analyzing market... 30 sec wait karo!")

    try:
        # Fetch data
        m15 = fetch_candles('15m', '2d',  30)
        h1  = fetch_candles('1h',  '5d',  24)
        d1  = fetch_candles('1d',  '60d', 15)

        live = get_live_price()
        if live is None and len(m15) > 0:
            live = m15.iloc[-1]['close']

        now     = datetime.now(PKT)
        pkt_str = now.strftime('%Y-%m-%d %H:%M PKT')
        hr      = now.hour
        sess    = ('🗽 New York (5PM-10PM PKT)' if 17 <= hr < 22
                   else '🇬🇧 London (12PM-5PM PKT)' if 12 <= hr < 17
                   else '🌏 Asian (5AM-12PM PKT)'    if 5 <= hr < 12
                   else '😴 Off Hours')

        # Claude analysis
        analysis = get_analysis(m15, h1, d1, live, pkt_str, sess)

        # Draw chart
        chart_buf = draw_chart(h1, analysis, live)

        # Send chart
        await update.message.reply_photo(
            photo=chart_buf,
            caption=f"📊 XAUUSD H1 | ${live} | {sess}")

        # Send text
        text_msg = format_message(analysis, live, pkt_str, sess)
        await update.message.reply_text(text_msg, parse_mode='Markdown')

        await msg.delete()

    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        await msg.edit_text(f"❌ Error: {str(e)[:200]}")

async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await start(update, ctx)

# ══════════════════════════════════════════
# 6. MAIN
# ══════════════════════════════════════════
def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start",   start))
    app.add_handler(CommandHandler("analyze", analyze))
    app.add_handler(CommandHandler("london",  analyze))
    app.add_handler(CommandHandler("ny",      analyze))
    app.add_handler(CommandHandler("status",  status))
    app.add_handler(CommandHandler("help",    help_cmd))
    logger.info("✅ Alpha 0.2 Bot started!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
