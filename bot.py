import os
import re
import threading
from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
import time
import sys
from scraper import (
    get_best_performances, get_headlines_and_milestones,
    get_team_momentum, get_team_luck, get_close_division_races,
    get_notable_games, get_api_oddities, get_sim_analytics,
    get_streaks_and_records, get_milestone_countdowns,
    get_season_phase, get_power_rankings, get_offseason_transactions,
    get_offseason_data, get_playoff_odds, get_postseason_digest_data,
    get_regular_season_trades, evaluate_traded_players, get_injuries,
    get_sweeps_and_walkoffs, get_prospect_callups, get_rough_outings,
    refresh_statsplus_api_token, get_league_current_date
)
from ai_power_rankings import generate_power_rankings as generate_ai_power_rankings

# Load environment variables (override=True ensures /app/.env wins over stale container startup env vars)
load_dotenv(override=True)

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN")
SLACK_CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID")
LEAGUE_URL = os.getenv("LEAGUE_URL", "https://statsplus.net/xfbl")
DAYS_BACK = int(os.getenv("DAYS_BACK", "7"))
SIM_WAIT_SECONDS = int(os.getenv("SIM_WAIT_SECONDS", "300"))
_digest_lock = threading.Lock()

app = App(token=SLACK_BOT_TOKEN)

def build_sim_header_blocks(summary_text=""):
    return [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "📰 XFBL Daily Digest: Sim Complete!",
                "emoji": True
            }
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"_{summary_text}_"
                }
            ]
        },
        {
            "type": "divider"
        }
    ]

def build_performance_blocks(performance, title):
    stats_table = performance['stat_line']
    stats = performance.get('stats', [])
    opponent = performance.get('opponent', '???')
    
    # Generate a contextual blurb from the actual stats
    if performance.get('is_pitcher') and len(stats) >= 7:
        try:
            # stats mapping: 0:IP, 1:R, 2:H, 3:HR, 4:BB, 5:K, 6:GS
            ip = stats[0]
            hits = stats[2]
            ks = stats[5]
            bbs = stats[4]
            hrs = stats[3]
            gs = stats[6]
            blurb = f"Threw *{ip} innings* against {opponent}, striking out *{ks}* with only *{bbs} walks* and allowing *{hits} hits*. Game Score: *{gs}*."
        except (IndexError, ValueError):
            blurb = f"Dominated the opposition vs {opponent}."
    elif not performance.get('is_pitcher') and len(stats) >= 7:
        try:
            # stats mapping: 0:AB, 1:H, 2:RBI, 3:HR, 4:R, 5:BB, 6:GS
            h = stats[1]
            ab = stats[0]
            hrs = int(stats[3])
            rbi = stats[2]
            bbs = stats[5]
            hr_str = f" *{hrs} home run{'s' if hrs != 1 else ''}* and" if hrs > 0 else ""
            blurb = f"Went *{h}-for-{ab}* vs {opponent} with{hr_str} *{rbi} RBI*."
        except (IndexError, ValueError):
            blurb = f"Had a monster game vs {opponent}."
    else:
        blurb = f"Put on a show vs {opponent}."

    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"🔥 *{title}: {performance['name']}*\n*{performance['name']}* ({performance['team']}) {blurb}\n`{stats_table}`"
            }
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "plain_text",
                    "text": f"Game Date: {performance['date']} | Metric: {performance['metric']}",
                    "emoji": True
                }
            ]
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "View Box Score",
                        "emoji": True
                    },
                    "url": performance['box_url'],
                    "action_id": f"btn_box_{performance['name'].replace(' ', '_')}"
                }
            ]
        }
    ]
    
    if performance.get('player_id'):
        blocks[-1]['elements'].append({
            "type": "button",
            "text": {
                "type": "plain_text",
                "text": "Player Profile",
                "emoji": True
            },
            "url": f"{LEAGUE_URL}/player/{performance['player_id']}",
            "action_id": f"btn_prof_{performance['player_id']}"
        })

    blocks.append({"type": "divider"})
    return blocks

def build_headlines_blocks(headlines):
    if not headlines:
        return []
        
    headlines_text = "\n".join([f"• {h}" for h in headlines])
        
    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"🏆 *Sim Highlights & Headlines*\n{headlines_text}"
            }
        },
        {"type": "divider"}
    ]
    
    return blocks

def build_analytics_blocks(analytics_data, streak_callouts=None, milestones=None):
    """
    Builds the Sim Analytics & Trends section.
    Accepts the dict from get_sim_analytics() and renders the correct mode.
    Optionally appends streak callouts and milestone countdowns.
    """
    if not analytics_data and not streak_callouts and not milestones:
        return []

    mode = (analytics_data or {}).get("mode", "standard")
    blocks = []

    if mode == "standard" and analytics_data:
        hottest = analytics_data.get("hottest")
        coldest = analytics_data.get("coldest")
        luckiest = analytics_data.get("luckiest")
        unluckiest = analytics_data.get("unluckiest")
        if hottest and coldest:
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": "📊 *Sim Analytics & Trends*"}
            })
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"🔥 *Who's Hot*: The *{hottest['team']}* surged this sim, gaining *+{hottest['change']}* ELO points.\n🧊 *Who's Not*: The *{coldest['team']}* collapsed, dropping *{coldest['change']}* ELO points."
                }
            })
        if luckiest and unluckiest:
            if not blocks:
                blocks.append({
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "📊 *Sim Analytics & Trends*"}
                })
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"🍀 *Luckiest Team*: The *{luckiest['team']}* have *+{luckiest['luck']}* more wins than their BaseRuns predict ({luckiest['actual']} actual vs {luckiest['expected']} expected).\n🌩️ *Unluckiest Team*: The *{unluckiest['team']}* have *{unluckiest['luck']}* fewer wins than their BaseRuns predict ({unluckiest['actual']} actual vs {unluckiest['expected']} expected)."
                }
            })

    elif mode == "rankings_shakeup" and analytics_data:
        gainer = analytics_data.get("biggest_gainer")
        loser = analytics_data.get("biggest_loser")
        luckiest = analytics_data.get("luckiest")
        unluckiest = analytics_data.get("unluckiest")
        if gainer and loser:
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": "📊 *Sim Analytics & Trends: Rankings Shakeup Edition*"}
            })
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"📈 *Biggest Climber*: The *{gainer['team']}* made the biggest jump this sim, gaining *+{gainer['change']}* ELO points.\n📉 *Biggest Faller*: The *{loser['team']}* took the hardest hit, dropping *{loser['change']}* ELO points."
                }
            })
        if luckiest and unluckiest:
            if not blocks:
                blocks.append({
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "📊 *Sim Analytics & Trends: Rankings Shakeup Edition*"}
                })
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"🍀 *Running Lucky*: The *{luckiest['team']}* still have *+{luckiest['luck']}* more wins than BaseRuns predicts ({luckiest['actual']} actual vs {luckiest['expected']} expected).\n🌩️ *Still Getting Robbed*: The *{unluckiest['team']}* remain *{unluckiest['luck']}* wins below their BaseRuns expectation."
                }
            })

    elif mode == "luck_focus" and analytics_data:
        hottest = analytics_data.get("hottest")
        coldest = analytics_data.get("coldest")
        luckiest = analytics_data.get("luckiest")
        unluckiest = analytics_data.get("unluckiest")
        if luckiest and unluckiest:
            blocks = [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "📊 *Sim Analytics & Trends: Luck Report*"}
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            f"⚖️ *BaseRuns Luck Standings* — who's been blessed and who's been robbed:\n"
                            f"🍀 *{luckiest['team']}*: *+{luckiest['luck']}* wins above expectation ({luckiest['actual']} actual vs {luckiest['expected']} expected) — riding some serious fortune.\n"
                            f"🌩️ *{unluckiest['team']}*: *{unluckiest['luck']}* wins below expectation ({unluckiest['actual']} actual vs {unluckiest['expected']} expected) — the simulation engine has been brutal."
                        )
                    }
                },
            ]
        if hottest and coldest:
            if not blocks:
                blocks.append({
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "📊 *Sim Analytics & Trends: Luck Report*"}
                })
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"🔥 *Momentum Check*: {hottest['team']} (+{hottest['change']} ELO) trending up, {coldest['team']} ({coldest['change']} ELO) trending down."
                }
            })

    if not blocks and (streak_callouts or milestones):
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": "📊 *Sim Analytics & Trends*"}
        })

    # Append streak callouts
    if streak_callouts:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(streak_callouts)}
        })

    # Append milestone countdowns
    if milestones:
        milestones_text = "\n".join(milestones)
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"⏳ *Milestone Watch*\n{milestones_text}"}
        })

    if not blocks:
        return []

    blocks.append({"type": "divider"})
    return blocks


def build_trade_tracker_blocks(trades, traded_eval=None):
    if not trades and not traded_eval:
        return []

    lines = ["🤝 *Trade Tracker*"]
    if trades:
        for t in trades[:5]:
            lines.append(f"• *{t.get('date', 'Recent')}* ({t.get('team', 'Trade')}): {t.get('action', '')}")
    if traded_eval:
        if trades:
            lines.append("_How Recent Acquisitions Are Faring:_")
        for item in traded_eval[:4]:
            lines.append(f"• {item}")

    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "\n".join(lines)
            }
        },
        {"type": "divider"}
    ]

def build_injury_blocks(injuries):
    if not injuries:
        return []
    lines = ["🚑 *Notable Injury Report*"]
    for inj in injuries[:8]:
        if isinstance(inj, dict):
            date_str = inj.get("date", "")
            text_str = inj.get("text", "")
            if " : " in text_str:
                team_part, rest = text_str.split(" : ", 1)
                text_str = f"*{team_part.strip()}*: {rest.strip()}"
            if date_str:
                lines.append(f"• ({date_str}) {text_str}")
            else:
                lines.append(f"• {text_str}")
        else:
            lines.append(f"• {inj}")
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)}
        },
        {"type": "divider"}
    ]

def build_sweep_walkoff_blocks(data):
    if not data:
        return []
    sweeps = data.get("sweeps", [])
    walkoffs = data.get("walkoffs", [])
    if not sweeps and not walkoffs:
        return []
    lines = ["🧹 *Sweeps & Walk-Off Drama*"]
    for s in sweeps[:5]:
        s_text = s.get("text", "") if isinstance(s, dict) else str(s)
        lines.append(f"• {s_text}")
    for w in walkoffs[:5]:
        if isinstance(w, dict):
            w_text = w.get("text", "")
            if w.get("box_url"):
                w_text += f" (<{w['box_url']}|Box Score>)"
            lines.append(f"• {w_text}")
        else:
            lines.append(f"• {w}")
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)}
        },
        {"type": "divider"}
    ]

def build_prospect_blocks(prospects):
    if not prospects:
        return []
    lines = ["🌱 *Prospect Call-Ups & Debuts*"]
    for p in prospects[:6]:
        p_text = p.get("text", "") if isinstance(p, dict) else str(p)
        lines.append(f"• {p_text}")
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)}
        },
        {"type": "divider"}
    ]

def build_rough_outing_blocks(outings):
    if not outings:
        return []
    lines = ["💥 *Rough Outings of the Sim*"]
    for o in outings[:4]:
        o_text = o.get("text", "") if isinstance(o, dict) else str(o)
        lines.append(f"• {o_text}")
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)}
        },
        {"type": "divider"}
    ]

def build_notable_games_blocks(notable_games):
    if not notable_games:
        return []

    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "🗞️ *Weird Sim: Notable Moments*"
            }
        }
    ]

    for idx, game in enumerate(notable_games):
        block = {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": game['text']
            }
        }
        if game.get('box_url'):
            block["accessory"] = {
                "type": "button",
                "text": {"type": "plain_text", "text": "Box Score", "emoji": True},
                "url": game['box_url'],
                "action_id": f"btn_notable_{idx}"
            }
        blocks.append(block)

    blocks.append({"type": "divider"})
    return blocks

def build_api_oddities_blocks(oddities):
    if not oddities:
        return []

    lines = ["📊 *By the Numbers: League Oddities*"]
    for item in oddities:
        lines.append(item['text'])

    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "\n\n".join(lines)
            }
        },
        {"type": "divider"}
    ]


def build_division_races_blocks(races):
    if not races:
        return []

    lines = ["🏁 *Pennant Race Watch*"]
    for race in races:
        if race.get('is_tied'):
            lines.append(f"• *{race['division']}*: The *{race['second_place']}* and *{race['first_place']}* are currently tied for first place!")
        else:
            lines.append(f"• *{race['division']}*: The *{race['second_place']}* are trailing the *{race['first_place']}* by just *{race['gb']}* games!")

    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "\n".join(lines)
            }
        },
        {"type": "divider"}
    ]

def build_playoff_odds_blocks(odds_data):
    if not odds_data:
        return []

    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "🔮 *Postseason Projections & Playoff Odds*"
            }
        }
    ]

    al_lines = []
    nl_lines = []

    # 1. American League (AL)
    al_data = odds_data.get("AL", {})
    al_bubble = al_data.get("bubble", [])
    al_contenders = al_data.get("contenders", [])

    if al_bubble or al_contenders:
        al_lines.append("*🇺🇸 American League*")
        
        # Show bubble teams (up to 4)
        if al_bubble:
            al_lines.append("  _On the Bubble:_")
            for t in al_bubble[:4]:
                al_lines.append(f"  • *{t['team']}*: *{t['po_pct']:.1f}%* PO (Proj: {t['avg_w']:.1f}-{t['avg_l']:.1f})")
                
        # Show top contenders (briefly)
        if al_contenders:
            contender_names = [f"*{t['team']}* ({t['po_pct']:.0f}%)" for t in al_contenders[:3]]
            al_lines.append(f"  _Heavy Favorites:_ {', '.join(contender_names)}")

    # 2. National League (NL)
    nl_data = odds_data.get("NL", {})
    nl_bubble = nl_data.get("bubble", [])
    nl_contenders = nl_data.get("contenders", [])

    if nl_bubble or nl_contenders:
        nl_lines.append("*🇪🇺 National League*")
        
        # Show bubble teams (up to 4)
        if nl_bubble:
            nl_lines.append("  _On the Bubble:_")
            for t in nl_bubble[:4]:
                nl_lines.append(f"  • *{t['team']}*: *{t['po_pct']:.1f}%* PO (Proj: {t['avg_w']:.1f}-{t['avg_l']:.1f})")
                
        # Show top contenders (briefly)
        if nl_contenders:
            contender_names = [f"*{t['team']}* ({t['po_pct']:.0f}%)" for t in nl_contenders[:3]]
            nl_lines.append(f"  _Heavy Favorites:_ {', '.join(contender_names)}")

    # Combine text blocks
    text_content = ""
    if al_lines:
        text_content += "\n".join(al_lines)
    if nl_lines:
        if text_content:
            text_content += "\n\n"
        text_content += "\n".join(nl_lines)

    if text_content:
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": text_content
            }
        })
        blocks.append({"type": "divider"})

    return blocks

def _split_long_section_blocks(blocks, max_chars=2850):
    """
    Ensures every Slack 'section' block stays safely under Slack's 3,000-character
    text limit by splitting long blocks on newline boundaries.
    """
    safe_blocks = []
    for block in blocks:
        if block.get("type") != "section" or block.get("accessory"):
            safe_blocks.append(block)
            continue
        text_obj = block.get("text")
        if not isinstance(text_obj, dict) or text_obj.get("type") != "mrkdwn":
            safe_blocks.append(block)
            continue
        text = text_obj.get("text", "")
        if len(text) <= max_chars:
            safe_blocks.append(block)
            continue

        current_lines = []
        current_len = 0
        for line in text.split("\n"):
            if len(line) > max_chars:
                # Truncate single pathological line safely
                line = line[:max_chars - 3] + "..."
            add_len = len(line) + (1 if current_lines else 0)
            if current_lines and (current_len + add_len > max_chars):
                safe_blocks.append({
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "\n".join(current_lines)}
                })
                current_lines = [line]
                current_len = len(line)
            else:
                current_lines.append(line)
                current_len += add_len
        if current_lines:
            safe_blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(current_lines)}
            })
    return safe_blocks

def post_daily_digest(blocks):
    if not SLACK_BOT_TOKEN or not SLACK_CHANNEL_ID:
        print("Missing Slack configuration. Cannot post to Slack.")
        return

    client = WebClient(token=SLACK_BOT_TOKEN)
    blocks = _split_long_section_blocks(blocks)

    try:
        # Slack enforces a 50-block maximum per message; chunk if needed
        chunk_size = 48
        for idx in range(0, len(blocks), chunk_size):
            chunk = blocks[idx:idx + chunk_size]
            if chunk and chunk[-1].get("type") == "divider" and idx + chunk_size >= len(blocks):
                chunk = chunk[:-1]
            client.chat_postMessage(
                channel=SLACK_CHANNEL_ID,
                blocks=chunk,
                text="📰 XFBL Daily Digest: Sim Complete!" if idx == 0 else "📰 XFBL Daily Digest (continued)"
            )
        print("Successfully posted daily digest to Slack!")
    except SlackApiError as e:
        print(f"Error posting daily digest to Slack: {e.response['error']}")

def build_power_rankings_blocks(rankings):
    """
    Builds a Slack block for the OOTP weekly power rankings.
    Shows the top 5 and bottom 5, highlighting big movers (++ or --).
    """
    if not rankings:
        return []

    trend_emoji = {"++": "🔥", "+": "📈", "o": "➡️", "-": "📉", "--": "❄️"}

    # Top 5 risers/fallers first
    big_movers = [r for r in rankings if r["trend"] in ("++", "--")]
    top5 = rankings[:5]
    bottom5 = rankings[-5:]

    def fmt(r):
        emoji = trend_emoji.get(r["trend"], "")
        return f"{emoji} *{r['rank']}.* {r['team']} ({r['points']:.1f} pts)"

    lines = ["*📊 Weekly Power Rankings*", ""]
    lines.append("_Top of the league:_")
    lines += [fmt(r) for r in top5]
    lines.append("")
    lines.append("_Struggling:_")
    lines += [fmt(r) for r in bottom5]

    if big_movers:
        lines.append("")
        lines.append("_Big movers this sim:_")
        for r in big_movers:
            direction = "🔥 rising" if r["trend"] == "++" else "❄️ falling"
            lines.append(f"• *{r['team']}* is {direction} (#{r['rank']})")

    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)}
        },
        {"type": "divider"}
    ]


def build_postseason_blocks(best_pitcher, best_batter, headlines, notable_games, playoff_data=None):
    """
    Builds a postseason-specific digest featuring sim results, series scoreboard,
    active/upcoming series previews (regular-season H2H, previous playoff matchups,
    Pythagorean + Log5 predictions, and players to watch), top performers, and drama.
    """
    window_note = ""
    if playoff_data and playoff_data.get("window_str"):
        window_note = f"\n_Sim window: *{playoff_data['window_str']}*_"

    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "🏆 XFBL Postseason: October Baseball!",
                "emoji": True
            }
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"_The regular season is over. Every game now is win-or-go-home. Let's see who's stepping up._{window_note}"
            }
        },
        {"type": "divider"}
    ]

    # 1. Playoff Results & Series Scoreboard from this sim
    sim_results = playoff_data.get("sim_results", []) if playoff_data else []
    if sim_results:
        res_lines = ["🏟️ *Postseason Results & Series Scoreboard*"]
        for g in sim_results:
            pitch_parts = []
            if g.get("wp"):
                pitch_parts.append(f"W: {g['wp']}")
            if g.get("lp"):
                pitch_parts.append(f"L: {g['lp']}")
            if g.get("sp"):
                pitch_parts.append(f"S: {g['sp']}")
            pitch_str = f" — {', '.join(pitch_parts)}" if pitch_parts else ""
            series_str = f" (_{g['series_note']}_)" if g.get("series_note") else ""
            box_str = f" (<{g['box_url']}|Box Score>)" if g.get("box_url") else ""
            res_lines.append(
                f"• *({g['date']})* *{g['winner_name']}* def. {g['loser_name']} *{g['score_str']}*{series_str}{pitch_str}{box_str}"
            )
        chunk_lines = []
        chunk_len = 0
        for line in res_lines:
            add_len = len(line) + (1 if chunk_lines else 0)
            if chunk_lines and (chunk_len + add_len > 2700):
                blocks.append({
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "\n".join(chunk_lines)}
                })
                chunk_lines = [line]
                chunk_len = len(line)
            else:
                chunk_lines.append(line)
                chunk_len += add_len
        if chunk_lines:
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(chunk_lines)}
            })
        blocks.append({"type": "divider"})

    # 2. Top Playoff Performers of the Sim
    if best_pitcher:
        blocks.extend(build_performance_blocks(best_pitcher, "Playoff Pitcher of the Sim"))
    if best_batter:
        blocks.extend(build_performance_blocks(best_batter, "Playoff Batter of the Sim"))

    # 3. Active & Upcoming Playoff Series Previews, History & Predictions
    active_matchups = playoff_data.get("active_matchups", []) if playoff_data else []
    if active_matchups:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": "⚔️ *Playoff Series Previews, History & Predictions*"}
        })
        for m in active_matchups:
            t1, t2 = m["team_a"], m["team_b"]
            rec_1 = f" ({t1['w']}-{t1['l']})" if (t1.get("w") or t1.get("l")) else ""
            rec_2 = f" ({t2['w']}-{t2['l']})" if (t2.get("w") or t2.get("l")) else ""
            lines = [
                f"*{m['series_title']}: {t2['name']}{rec_2} vs {t1['name']}{rec_1}* — _{m['status_str']}_",
                f"⚔️ *Season Series:* {m['h2h_str']}",
                f"📜 *Postseason History:* {m['playoff_hist_str']}",
                f"🔮 *Prediction:* {m['prediction_str']}",
            ]
            if m.get("watch_str"):
                lines.append(f"👀 *Players to Watch:* {m['watch_str']}")
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(lines)}
            })
        blocks.append({"type": "divider"})

    if headlines:
        headlines_text = "\n".join([f"• {h}" for h in headlines])
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"📋 *Playoff Highlights*\n{headlines_text}"
            }
        })
        blocks.append({"type": "divider"})
    if notable_games:
        blocks.extend(build_notable_games_blocks(notable_games))

    if blocks and blocks[-1].get("type") == "divider":
        blocks.pop()
    return blocks


def build_offseason_blocks(offseason_data, is_spring_training=False):
    """
    Builds a detailed offseason digest from categorized offseason data.
    """
    import random
    if is_spring_training:
        flavor_lines = [
            "Hope springs eternal! Players are stretching their legs and pitchers are getting their work in.",
            "The crack of the bat is back! Spring Training games are in full swing.",
            "Position battles are heating up under the warm spring sun.",
            "Veterans are knocking off the rust while prospects try to make a name for themselves."
        ]
        header_text = "🌴 XFBL Spring Training Update"
    else:
        flavor_lines = [
            "The hot stove is heating up. GMs are wheeling and dealing.",
            "No games today — just front office moves, contract talks, and roster shuffling.",
            "Players are working out, agents are calling, and rosters are taking shape.",
            "It's quiet on the diamond, but busy in the front office.",
            "The offseason grind continues. Every move matters for next year.",
        ]
        header_text = "💤 XFBL Offseason Sim Complete"
    
    cutoff_date = offseason_data.get("cutoff_date")
    current_date = offseason_data.get("current_date")
    
    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": header_text,
                "emoji": True
            }
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"_{random.choice(flavor_lines)}_\n_Sim window: *{cutoff_date.strftime('%B %d, %Y')}* to *{current_date.strftime('%B %d, %Y')}*_"
            }
        },
        {"type": "divider"}
    ]

    def split_lines_to_blocks(lines, title, emoji):
        sec_blocks = []
        current_block_lines = []
        current_length = 0
        block_num = 1
        
        for line in lines:
            formatted_line = f"{emoji} {line}"
            if current_length + len(formatted_line) + 2 > 2800:
                section_title = f"*{title} (Part {block_num})*" if block_num > 1 else f"*{title}*"
                sec_blocks.append({
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"{section_title}\n" + "\n".join(current_block_lines)
                    }
                })
                sec_blocks.append({"type": "divider"})
                current_block_lines = [formatted_line]
                current_length = len(formatted_line)
                block_num += 1
            else:
                current_block_lines.append(formatted_line)
                current_length += len(formatted_line) + 1
                
        if current_block_lines:
            section_title = f"*{title} (Part {block_num})*" if block_num > 1 else f"*{title}*"
            sec_blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"{section_title}\n" + "\n".join(current_block_lines)
                }
            })
            sec_blocks.append({"type": "divider"})
            
        return sec_blocks

    # 1. Awards
    awards = offseason_data.get("awards", [])
    if awards:
        blocks.extend(split_lines_to_blocks(awards, "Major League Awards", "🏆"))

    # 2. Trades
    trades = offseason_data.get("trades", [])
    if trades:
        blocks.extend(split_lines_to_blocks(trades, "Offseason Trades", "🤝"))

    # 3. Major Signings
    major_signings = offseason_data.get("major_signings", [])
    if major_signings:
        blocks.extend(split_lines_to_blocks(major_signings, "Major Free Agent Signings", "⭐"))

    # 4. Retirements & HOF
    retirements_hof = offseason_data.get("retirements_hof", [])
    if retirements_hof:
        blocks.extend(split_lines_to_blocks(retirements_hof, "Retirements & Hall of Fame", "🎓"))

    # 5. Financials
    financials = offseason_data.get("financials", [])
    if financials:
        blocks.extend(split_lines_to_blocks(financials, "Owner Decisions & Financials", "💰"))

    # 6. Minor Moves & Roster moves
    minor_moves = offseason_data.get("minor_moves", [])
    if minor_moves:
        cap = 15
        minor_display = minor_moves[:cap]
        minor_text = "\n".join([f"• {m}" for m in minor_display])
        if len(minor_moves) > cap:
            minor_text += f"\n_...and {len(minor_moves) - cap} other minor moves._"
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*📋 Roster Moves & Minor Signings*\n{minor_text}"
            }
        })
    else:
        # Fallback if there is absolutely nothing else
        if not awards and not trades and not major_signings and not retirements_hof and not financials:
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "No transactions or news logged this sim. The stove is currently cold."
                }
            })

    # Clean trailing divider if it exists
    if blocks and blocks[-1].get("type") == "divider":
        blocks.pop()

    return blocks


def trigger_daily_digest(days_back=None, start_date=None, end_date=None):
    import json
    import os
    from datetime import datetime

    # ── CHECK & AUTO-REFRESH STATSPLUS API TOKEN ──────────────────────────────
    print("Checking StatsPlus API token status...")
    token_status = refresh_statsplus_api_token(LEAGUE_URL)
    print(f"Token status: {token_status['status']} - {token_status['message']}")

    if token_status["status"] == "expired":
        warning_msg = (
            "⚠️ *Warning: StatsPlus API Token Expired!*\n"
            "The bot could not query the StatsPlus API because the token has expired.\n"
            f"Please visit <{LEAGUE_URL.rstrip('/')}/mysettings/|StatsPlus Settings> to retrieve a fresh token and update `.env`."
        )
        print(warning_msg)
        try:
            client = WebClient(token=SLACK_BOT_TOKEN)
            client.chat_postMessage(channel=SLACK_CHANNEL_ID, text=warning_msg)
        except Exception as e:
            print(f"Failed to post token expiration warning to Slack: {e}")

    # Load persistent state (used by oddity rotation, analytics mode, streaks, trivia)
    state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
    try:
        with open(state_path, "r") as f:
            state = json.load(f)
    except Exception:
        state = {}

    # Record the current in-game date so handle_sim_complete can verify when the next sim's CSVs finish uploading
    current_sim_dt = get_league_current_date(LEAGUE_URL)
    current_sim_date_str = current_sim_dt.strftime("%Y-%m-%d")

    # Resolve effective lookback window (explicit CLI args > auto-detected from last_sim_date > DAYS_BACK)
    end_dt = datetime.strptime(end_date, "%Y-%m-%d") if end_date else current_sim_dt
    if start_date:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        effective_days_back = max(1, (end_dt - start_dt).days)
        print(f"Using explicit date window: {start_date} to {end_dt.strftime('%Y-%m-%d')} ({effective_days_back} days)")
    elif days_back is not None:
        effective_days_back = max(1, int(days_back))
        print(f"Using explicit days_back override: {effective_days_back} days")
    else:
        effective_days_back = DAYS_BACK
        last_sim_str = state.get("last_sim_date")
        if last_sim_str:
            try:
                last_sim_dt = datetime.strptime(last_sim_str, "%Y-%m-%d")
                diff_days = (current_sim_dt - last_sim_dt).days
                if 0 < diff_days <= 14:
                    effective_days_back = diff_days
                    print(f"Auto-detected sim window of {effective_days_back} days from last_sim_date ({last_sim_str}).")
            except Exception:
                pass

    def _save_state():
        if not end_date:
            state["last_sim_date"] = current_sim_date_str
        try:
            with open(state_path, "w") as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            print(f"Warning: Could not save state: {e}")

    print(f"Fetching best performances from StatsPlus ({effective_days_back} days back)...")
    best_pitcher, best_batter = get_best_performances(LEAGUE_URL, effective_days_back, start_date=start_date, end_date=end_date)


    print(f"Detecting season phase...")
    season_phase = get_season_phase(LEAGUE_URL, best_pitcher, best_batter)
    print(f"Season phase: {season_phase}")

    # ── OFFSEASON ─────────────────────────────────────────────────────────────
    if season_phase == "offseason":
        print("Offseason sim detected — posting detailed update, skipping rotation state.")
        print("Fetching offseason transactions & news...")
        offseason_data = get_offseason_data(LEAGUE_URL, effective_days_back)
        _save_state()
        all_blocks = build_offseason_blocks(offseason_data, is_spring_training=False)
        post_daily_digest(all_blocks)
        return

    # ── SPRING TRAINING ───────────────────────────────────────────────────────
    if season_phase == "spring_training":
        print("Spring Training sim detected — posting spring update.")
        print("Fetching transactions & news...")
        offseason_data = get_offseason_data(LEAGUE_URL, effective_days_back)
        _save_state()
        all_blocks = build_offseason_blocks(offseason_data, is_spring_training=True)
        post_daily_digest(all_blocks)
        return

    # ── POSTSEASON ────────────────────────────────────────────────────────────
    if season_phase == "postseason":
        print("Postseason sim detected — posting playoff digest.")
        best_pitcher, best_batter = get_best_performances(
            LEAGUE_URL, effective_days_back, start_date=start_date, end_date=end_date, postseason_only=True
        )
        playoff_data = get_postseason_digest_data(
            LEAGUE_URL, effective_days_back, start_date=start_date, end_date=end_date
        )
        headlines = get_headlines_and_milestones(
            LEAGUE_URL, effective_days_back, start_date=start_date, end_date=end_date
        )
        notable_games = get_notable_games(
            LEAGUE_URL, effective_days_back, start_date=start_date, end_date=end_date, postseason_only=True
        )
        all_blocks = build_postseason_blocks(
            best_pitcher, best_batter, headlines, notable_games, playoff_data=playoff_data
        )
        # Save state but skip burning rotation state (oddities/trivia/analytics)
        _save_state()
        post_daily_digest(all_blocks)
        return

    # ── REGULAR SEASON ────────────────────────────────────────────────────────
    print(f"Fetching power rankings...")
    power_rankings = get_power_rankings(LEAGUE_URL, effective_days_back)

    print(f"Fetching headlines from StatsPlus recap...")
    headlines = get_headlines_and_milestones(LEAGUE_URL, effective_days_back, start_date=start_date, end_date=end_date)

    print(f"Fetching rotating sim analytics...")
    analytics_data = get_sim_analytics(LEAGUE_URL)

    print(f"Fetching streaks and season records...")
    streak_callouts = get_streaks_and_records(LEAGUE_URL, state, effective_days_back)

    print(f"Fetching milestone countdowns...")
    milestones = get_milestone_countdowns(LEAGUE_URL)

    print(f"Fetching API oddities...")
    api_oddities = get_api_oddities(LEAGUE_URL)

    print(f"Fetching notable/weird games...")
    notable_games = get_notable_games(LEAGUE_URL, effective_days_back, start_date=start_date, end_date=end_date)

    print(f"Fetching close division races...")
    races = get_close_division_races(LEAGUE_URL)

    print(f"Fetching playoff odds...")
    playoff_odds = get_playoff_odds(LEAGUE_URL)

    print(f"Fetching regular season trades...")
    trades = get_regular_season_trades(LEAGUE_URL, state, effective_days_back)
    traded_eval = evaluate_traded_players(LEAGUE_URL, state)
    
    print(f"Fetching injuries...")
    injuries = get_injuries(LEAGUE_URL, effective_days_back)
    
    print(f"Fetching sweeps and walkoffs...")
    sweeps_and_walkoffs = get_sweeps_and_walkoffs(LEAGUE_URL, effective_days_back)
    
    print(f"Fetching prospect callups...")
    prospects = get_prospect_callups(LEAGUE_URL, effective_days_back)
    
    print(f"Fetching rough outings...")
    rough_outings = get_rough_outings(LEAGUE_URL, effective_days_back)

    # Save updated state (all functions above may have mutated state)
    _save_state()

    print("Building Daily Digest blocks...")
    performance_blocks = []
    if best_pitcher:
        performance_blocks.extend(build_performance_blocks(best_pitcher, "Pitcher of the Sim"))
    if best_batter:
        performance_blocks.extend(build_performance_blocks(best_batter, "Batter of the Sim"))

    headlines_blocks = build_headlines_blocks(headlines) if headlines else []
    analytics_blocks = build_analytics_blocks(analytics_data, streak_callouts, milestones) if (analytics_data or streak_callouts or milestones) else []
    oddities_blocks = build_api_oddities_blocks(api_oddities) if api_oddities else []
    notable_blocks = build_notable_games_blocks(notable_games) if notable_games else []
    races_blocks = build_division_races_blocks(races) if races else []
    playoff_blocks = build_playoff_odds_blocks(playoff_odds) if playoff_odds else []
    power_blocks = build_power_rankings_blocks(power_rankings) if power_rankings else []
    trade_blocks = build_trade_tracker_blocks(trades, traded_eval) if (trades or traded_eval) else []
    injury_blocks = build_injury_blocks(injuries) if injuries else []
    sweep_blocks = build_sweep_walkoff_blocks(sweeps_and_walkoffs) if (sweeps_and_walkoffs.get("sweeps") or sweeps_and_walkoffs.get("walkoffs")) else []
    prospect_blocks = build_prospect_blocks(prospects) if prospects else []
    rough_blocks = build_rough_outing_blocks(rough_outings) if rough_outings else []

    # Build summary text ONLY from sections that actually produced blocks!
    summary_parts = []
    if performance_blocks:
        summary_parts.append("Play of the Week")
    if headlines_blocks:
        summary_parts.append(f"{len(headlines)} Headlines")
    if analytics_blocks:
        summary_parts.append("Team Analytics")
    if races_blocks:
        summary_parts.append(f"{len(races)} Pennant Races")
    if playoff_blocks:
        summary_parts.append("Playoff Projections")
    if notable_blocks:
        summary_parts.append(f"{len(notable_games)} Weird Moments")
    if oddities_blocks:
        summary_parts.append(f"{len(api_oddities)} League Stats")
    if power_blocks:
        summary_parts.append("Power Rankings")
    if trade_blocks:
        summary_parts.append("Trade Tracker")
    if injury_blocks:
        summary_parts.append("Injury Report")
    if sweep_blocks:
        summary_parts.append("Sweeps/Walk-offs")
    if prospect_blocks:
        summary_parts.append("Prospects")
    if rough_blocks:
        summary_parts.append("Rough Outings")
    summary_text = "Includes: " + ", ".join(summary_parts) if summary_parts else "No notable updates this sim."

    all_blocks = []
    all_blocks.extend(build_sim_header_blocks(summary_text))
    all_blocks.extend(performance_blocks)
    all_blocks.extend(headlines_blocks)
    all_blocks.extend(analytics_blocks)
    all_blocks.extend(oddities_blocks)
    all_blocks.extend(notable_blocks)
    all_blocks.extend(races_blocks)
    all_blocks.extend(playoff_blocks)
    all_blocks.extend(power_blocks)
    all_blocks.extend(trade_blocks)
    all_blocks.extend(injury_blocks)
    all_blocks.extend(sweep_blocks)
    all_blocks.extend(prospect_blocks)
    all_blocks.extend(rough_blocks)

    # Remove the very last divider if it exists
    if all_blocks and all_blocks[-1].get("type") == "divider":
        all_blocks.pop()

    print(f"Posting Daily Digest to Slack ({len(all_blocks)} blocks)...")
    post_daily_digest(all_blocks)

@app.command("/power-rankings")
def handle_power_rankings(ack, respond, command):
    ack()
    respond(text="Generating Power Rankings... this might take a minute! 🤖⚾")
    
    def generate_and_post():
        try:
            rankings = generate_ai_power_rankings(LEAGUE_URL)
            # Slack limits respond() after 30 mins, but this should be quick enough.
            # We'll use the WebClient to post the large response directly to the channel
            # to make sure it's visible to everyone, not just the user who requested it.
            client = WebClient(token=SLACK_BOT_TOKEN)
            # Chunk long rankings cleanly on newline boundaries so Slack doesn't split mid-sentence
            chunks = []
            cur_lines = []
            cur_len = 0
            for line in rankings.split("\n"):
                add_len = len(line) + (1 if cur_lines else 0)
                if cur_lines and cur_len + add_len > 3500:
                    chunks.append("\n".join(cur_lines))
                    cur_lines = [line]
                    cur_len = len(line)
                else:
                    cur_lines.append(line)
                    cur_len += add_len
            if cur_lines:
                chunks.append("\n".join(cur_lines))

            for chunk in chunks:
                client.chat_postMessage(
                    channel=command['channel_id'],
                    text=chunk,
                    mrkdwn=True
                )
        except Exception as e:
            print(f"Error generating AI power rankings: {e}")
            respond(text=f"Sorry, an error occurred: {e}")
            
    thread = threading.Thread(target=generate_and_post)
    thread.start()

@app.message(re.compile(r"League File.*has been updated", re.IGNORECASE))
def handle_sim_complete(message, say):
    if message.get("subtype") == "message_changed":
        print("Ignoring message_changed event to prevent duplicate triggers.")
        return

    # Ensure it's actually from the File Watcher bot if a bot sent it
    bot_name = message.get("username") or message.get("bot_profile", {}).get("name")
    if bot_name and "file watcher" not in bot_name.lower():
        print(f"Ignoring message from non-File Watcher bot: {bot_name}")
        return

    if not _digest_lock.acquire(blocking=False):
        print("⏳ A Daily Digest job is already waiting or running; ignoring duplicate trigger.")
        return

    print(f"✅ MATCH FOUND: {message.get('text')}")
    print(f"🚀 Detected League File update message! Waiting {SIM_WAIT_SECONDS} seconds before checking StatsPlus API...")

    def run_delayed_digest():
        import json
        try:
            state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
            last_sim_date = None
            try:
                with open(state_path, "r") as f:
                    last_sim_date = json.load(f).get("last_sim_date")
            except Exception:
                pass

            time.sleep(SIM_WAIT_SECONDS)

            # Verify that the StatsPlus CSV upload has actually advanced the in-game date
            if last_sim_date:
                max_retries = 15
                retry_interval = 60
                for attempt in range(1, max_retries + 1):
                    api_date = get_league_current_date(LEAGUE_URL).strftime("%Y-%m-%d")
                    if api_date != last_sim_date:
                        if attempt > 1:
                            print(f"✅ StatsPlus API date advanced from {last_sim_date} to {api_date}! Waiting 60s for CSV import to finish settling...")
                            time.sleep(60)
                        break
                    print(
                        f"⏳ StatsPlus API date is still {api_date} (same as last sim). "
                        f"CSVs may still be uploading/processing — waiting {retry_interval}s "
                        f"(attempt {attempt}/{max_retries})..."
                    )
                    time.sleep(retry_interval)
                else:
                    print(f"⚠️ StatsPlus API date remained {last_sim_date} after {max_retries} retries. Proceeding with digest anyway.")

            trigger_daily_digest()
        finally:
            _digest_lock.release()

    thread = threading.Thread(target=run_delayed_digest)
    thread.start()

@app.event("message")
def handle_message_events(body, logger):
    # This captures all messages for debugging purposes
    event = body.get("event", {})
    text = event.get("text")
    subtype = event.get("subtype")
    
    if subtype == "channel_join" or subtype == "channel_leave":
        return # Quietly ignore join/leave messages
        
    if text:
        print(f"📩 Message received: {text}")
    elif event.get("blocks"):
        print(f"📦 Block message received (Subtype: {subtype})")

def start_token_refresh_scheduler():
    def loop():
        while True:
            # Check and refresh token every 12 hours (43200 seconds)
            time.sleep(43200)
            try:
                print("Running scheduled StatsPlus API token check...", flush=True)
                res = refresh_statsplus_api_token(LEAGUE_URL)
                print(f"Scheduled token status: {res.get('status')} - {res.get('message')}", flush=True)
            except Exception as e:
                print(f"Scheduled token refresh error: {e}", flush=True)

    t = threading.Thread(target=loop, daemon=True)
    t.start()

def main():
    if not SLACK_APP_TOKEN or not SLACK_BOT_TOKEN:
        print("Missing SLACK_APP_TOKEN or SLACK_BOT_TOKEN. Cannot start Socket Mode.")
        return

    # Check token on startup and launch background refresh scheduler
    print("Checking StatsPlus API token status on startup...", flush=True)
    token_status = refresh_statsplus_api_token(LEAGUE_URL)
    print(f"Token status: {token_status['status']} - {token_status['message']}", flush=True)
    start_token_refresh_scheduler()

    print("Starting Slack bot in Socket Mode...")
    handler = SocketModeHandler(app, SLACK_APP_TOKEN)
    handler.start()

if __name__ == "__main__":
    import argparse
    import sys
    # Force unbuffered UTF-8 output so print statements appear immediately in docker exec and Windows consoles
    sys.stdout.reconfigure(line_buffering=True, encoding="utf-8")

    parser = argparse.ArgumentParser(description="XFBL OOTP Slack Bot")
    parser.add_argument("--manual", action="store_true", help="Run Daily Digest immediately and exit")
    parser.add_argument("--days", type=int, default=None, help="Lookback window in days (e.g., --days 2)")
    parser.add_argument("--start", type=str, default=None, help="Explicit start date (YYYY-MM-DD)")
    parser.add_argument("--end", type=str, default=None, help="Explicit end date (YYYY-MM-DD, defaults to current game date)")
    args, _ = parser.parse_known_args()

    if args.manual:
        print("🚀 Manual override detected. Running Daily Digest immediately...", flush=True)
        try:
            trigger_daily_digest(days_back=args.days, start_date=args.start, end_date=args.end)
        except Exception as e:
            import traceback
            print(f"❌ ERROR during manual digest: {e}", flush=True)
            traceback.print_exc()
    else:
        main()
