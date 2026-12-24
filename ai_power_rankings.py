import os
import re
import requests
import csv
import io
from collections import defaultdict
from google import genai


def _to_slack_mrkdwn(text):
    """Normalizes standard Markdown headings and bold syntax into Slack mrkdwn."""
    if not text:
        return text
    # Convert markdown headings (# Heading) to bold lines
    text = re.sub(r"(?m)^#{1,6}\s+(.+?)\s*$", r"*\1*", text)
    # Convert **bold** to *bold*
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    return text


def fetch_statsplus_data(league_url, api_token):
    """
    Fetches standings and team/player data from the StatsPlus API.
    In offseason / preseason / Opening Day (0-0 records or < 50 current-year stat rows),
    maps each active player's PRIOR-SEASON MLB stats onto their CURRENT roster so
    power rankings reflect offseason trades, free-agent signings, and retirements.
    """
    headers = {
        "User-Agent": "XFBL-SlackBot/2.0 (+https://statsplus.net/xfbl)",
        "Authorization": f"Bearer {api_token}",
    }
    lgdata_url = f"{league_url.rstrip('/')}/api/lgdata/?token={api_token}"
    response = requests.get(lgdata_url, headers=headers, timeout=15)
    response.raise_for_status()
    data = response.json()

    # Find the primary league ID (usually 100) and state
    primary_league_id = None
    state = 2  # Default to regular season
    for league in data.get("leagues", []):
        if league.get("primary_league"):
            primary_league_id = league.get("league_id") or league.get("id")
            try:
                state = int(league.get("state", 2))
            except Exception:
                state = 2
            break

    # Map team_id -> team name (primary league) and minor-league team_id -> parent MLB team_id
    teams_dict = {}
    team_league_map = {}
    parent_map = {}
    for t in data.get("teams", []):
        tid = t.get("team_id") or t.get("id")
        if tid is None:
            continue
        t_league_id = t.get("league_id")
        parent_id = t.get("parent_team_id")
        if parent_id:
            parent_map[int(tid)] = int(parent_id)
        if primary_league_id and t_league_id != primary_league_id:
            continue
        teams_dict[int(tid)] = f"{t.get('name', '')} {t.get('nickname', '')}".strip()
        sl_id = t.get("sub_league_id", 0)
        team_league_map[int(tid)] = "AL" if sl_id == 0 else "NL"

    # Check if all primary-league standings are still 0-0 (e.g. Opening Day before Game 1)
    primary_standings = [st for st in data.get("standings", []) if st.get("team_id") in teams_dict]
    total_games_played = sum((st.get("w", 0) or 0) + (st.get("l", 0) or 0) for st in primary_standings)
    is_preseason = (state in (0, 1, 4)) or (total_games_played == 0)

    def fetch_csv(url):
        try:
            resp = requests.get(url, headers=headers, timeout=20)
            if resp.status_code == 200:
                text = resp.text.strip()
                if not text or text.startswith(("Request too soon", "Invalid", "API token has expired", "Unknown API")):
                    return []
                lines = [line for line in text.splitlines() if line.strip()]
                if not lines or "," not in lines[0]:
                    return []
                return list(csv.DictReader(io.StringIO("\n".join(lines))))
        except Exception:
            pass
        return []

    def safe_int(d, key, default=0):
        try:
            return int(float(d.get(key, default) or default))
        except Exception:
            return default

    def safe_float(d, key, default=0.0):
        try:
            return float(d.get(key, default) or default)
        except Exception:
            return default

    # Fetch active players so we know each player's CURRENT roster team (post-trades / FA signings)
    players_active = fetch_csv(f"{league_url.rstrip('/')}/api/players/?token={api_token}&retired=0")
    player_names = {}
    player_curr_team = {}
    for r in players_active:
        pid = r.get("ID", "").strip()
        if not pid:
            continue
        player_names[pid] = f"{r.get('First Name', '').strip()} {r.get('Last Name', '').strip()}".strip()
        raw_tid = safe_int(r, "Team ID", 0)
        if raw_tid in teams_dict:
            player_curr_team[pid] = raw_tid
        elif raw_tid in parent_map and parent_map[raw_tid] in teams_dict:
            # Only attribute minor-leaguers if we're in offseason/preseason (e.g. spring/offseason roster shuffle)
            if is_preseason:
                player_curr_team[pid] = parent_map[raw_tid]

    # Determine current in-game year
    current_year = None
    try:
        date_resp = requests.get(f"{league_url.rstrip('/')}/api/date/?token={api_token}", headers=headers, timeout=10)
        if date_resp.status_code == 200 and "-" in date_resp.text:
            current_year = int(date_resp.text.strip().split("-")[0])
    except Exception:
        pass

    # Fetch batting & pitching stats (falling back to prior completed season in offseason/preseason)
    bat_data = []
    pitch_data = []
    stats_year = current_year
    using_prior_year_stats = False

    if not is_preseason:
        bat_data = fetch_csv(f"{league_url.rstrip('/')}/api/playerbatstatsv2/?token={api_token}&split=1")
        pitch_data = fetch_csv(f"{league_url.rstrip('/')}/api/playerpitchstatsv2/?token={api_token}&split=1")

    if len(bat_data) < 50:
        is_preseason = True
        using_prior_year_stats = True
        candidate_years = []
        if current_year:
            # In offseason before Jan 1, current_year still has the just-completed season;
            # after Jan 1 / Opening Day, current_year is empty (204) and current_year - 1 has last season.
            candidate_years = [current_year, current_year - 1, current_year - 2] if state == 4 else [current_year - 1, current_year - 2]
        for y in candidate_years:
            fb_bat = fetch_csv(f"{league_url.rstrip('/')}/api/playerbatstatsv2/?token={api_token}&split=1&year={y}")
            if len(fb_bat) >= 50:
                bat_data = fb_bat
                pitch_data = fetch_csv(f"{league_url.rstrip('/')}/api/playerpitchstatsv2/?token={api_token}&split=1&year={y}")
                stats_year = y
                break

    # Aggregate MLB batting stats by player_id (handles mid-season trades with multiple stints)
    agg_bat = defaultdict(lambda: {"ab": 0, "h": 0, "d": 0, "t": 0, "hr": 0, "rbi": 0, "r": 0, "bb": 0, "hp": 0, "sf": 0, "pa": 0, "war": 0.0, "stat_tid": 0})
    team_rs_api = defaultdict(int)
    for r in bat_data:
        if r.get("split_id") != "1" or r.get("level_id", "1") != "1":
            continue
        pid = r.get("player_id", "").strip()
        if not pid:
            continue
        tid = safe_int(r, "team_id", 0)
        if not is_preseason and tid in teams_dict:
            team_rs_api[tid] += safe_int(r, "r")
        ab = agg_bat[pid]
        ab["ab"] += safe_int(r, "ab")
        ab["h"] += safe_int(r, "h")
        ab["d"] += safe_int(r, "d")
        ab["t"] += safe_int(r, "t")
        ab["hr"] += safe_int(r, "hr")
        ab["rbi"] += safe_int(r, "rbi")
        ab["r"] += safe_int(r, "r")
        ab["bb"] += safe_int(r, "bb")
        ab["hp"] += safe_int(r, "hp")
        ab["sf"] += safe_int(r, "sf")
        ab["pa"] += safe_int(r, "pa")
        ab["war"] += safe_float(r, "war")
        if tid in teams_dict:
            ab["stat_tid"] = tid

    # Aggregate MLB pitching stats by player_id
    agg_pitch = defaultdict(lambda: {"ip": 0.0, "er": 0, "r": 0, "w": 0, "l": 0, "s": 0, "k": 0, "bb": 0, "war": 0.0, "stat_tid": 0})
    team_ra_api = defaultdict(int)
    for r in pitch_data:
        if r.get("split_id") != "1" or r.get("level_id", "1") != "1":
            continue
        pid = r.get("player_id", "").strip()
        if not pid:
            continue
        tid = safe_int(r, "team_id", 0)
        if not is_preseason and tid in teams_dict:
            team_ra_api[tid] += safe_int(r, "r")
        ap = agg_pitch[pid]
        ap["ip"] += safe_float(r, "ip")
        ap["er"] += safe_int(r, "er")
        ap["r"] += safe_int(r, "r")
        ap["w"] += safe_int(r, "w")
        ap["l"] += safe_int(r, "l")
        ap["s"] += safe_int(r, "s")
        ap["k"] += safe_int(r, "k")
        ap["bb"] += safe_int(r, "bb")
        ap["war"] += safe_float(r, "war")
        if tid in teams_dict:
            ap["stat_tid"] = tid

    team_top_hitters = defaultdict(list)
    team_roster_war = defaultdict(float)
    for pid, st in agg_bat.items():
        if st["pa"] < 50:
            continue
        # In preseason/offseason, assign player to their CURRENT active team (excluding FAs & retirees)
        tid = player_curr_team.get(pid, 0) if using_prior_year_stats else (player_curr_team.get(pid) or st["stat_tid"])
        if tid not in teams_dict:
            continue
        ab_cnt = max(st["ab"], 1)
        avg = st["h"] / ab_cnt
        obp = (st["h"] + st["bb"] + st["hp"]) / max(st["ab"] + st["bb"] + st["hp"] + st["sf"], 1)
        tb = (st["h"] - st["d"] - st["t"] - st["hr"]) + (2 * st["d"]) + (3 * st["t"]) + (4 * st["hr"])
        slg = tb / ab_cnt
        ops = obp + slg
        if st["war"] > 0:
            team_roster_war[tid] += st["war"]
        team_top_hitters[tid].append({
            "name": player_names.get(pid, f"Player {pid}"),
            "war": st["war"],
            "avg": f"{avg:.3f}".lstrip("0"),
            "ops": f"{ops:.3f}".lstrip("0"),
            "hr": st["hr"],
            "rbi": st["rbi"],
        })

    team_top_pitchers = defaultdict(list)
    for pid, st in agg_pitch.items():
        if st["ip"] < 20.0:
            continue
        tid = player_curr_team.get(pid, 0) if using_prior_year_stats else (player_curr_team.get(pid) or st["stat_tid"])
        if tid not in teams_dict:
            continue
        era = (st["er"] / st["ip"]) * 9.0 if st["ip"] > 0 else 0.0
        if st["war"] > 0:
            team_roster_war[tid] += st["war"]
        team_top_pitchers[tid].append({
            "name": player_names.get(pid, f"Player {pid}"),
            "war": st["war"],
            "era": f"{era:.2f}",
            "w": st["w"],
            "l": st["l"],
            "k": st["k"],
            "s": st["s"],
            "ip": st["ip"],
        })

    hitter_limit = 5 if is_preseason else 3
    pitcher_limit = 4 if is_preseason else 3
    for tid in list(team_top_hitters.keys()):
        team_top_hitters[tid] = sorted(team_top_hitters[tid], key=lambda x: x["war"], reverse=True)[:hitter_limit]
    for tid in list(team_top_pitchers.keys()):
        team_top_pitchers[tid] = sorted(team_top_pitchers[tid], key=lambda x: x["war"], reverse=True)[:pitcher_limit]

    # Build standings / roster summary per team
    standings_by_tid = {st.get("team_id"): st for st in primary_standings}
    standings = []
    for tid, team_name in teams_dict.items():
        st = standings_by_tid.get(tid, {})
        wins = st.get("w", 0) or 0
        losses = st.get("l", 0) or 0
        rs = st.get("rs", 0) or team_rs_api.get(tid, 0)
        ra = st.get("ra", 0) or team_ra_api.get(tid, 0)
        rd = rs - ra
        pct = st.get("pct", 0) or (wins / max(wins + losses, 1) if (wins + losses) > 0 else 0.0)
        pos = st.get("pos", 0)

        hitters_str = ", ".join([
            f"{h['name']} ({h['avg']}, {h['hr']} HR, {h['rbi']} RBI, {h['ops']} OPS, {h['war']:.1f} WAR)"
            for h in team_top_hitters.get(tid, [])
        ]) or "None"
        pitchers_str = ", ".join([
            f"{p['name']} ({p['w']}-{p['l']}, {p['era']} ERA, {p['k']} K" + (f", {p['s']} SV" if p["s"] >= 10 else "") + f", {p['war']:.1f} WAR)"
            for p in team_top_pitchers.get(tid, [])
        ]) or "None"

        standings.append({
            "team_name": team_name,
            "league": team_league_map.get(tid, ""),
            "record": f"{wins}-{losses}",
            "win_pct": pct,
            "rs": rs,
            "ra": ra,
            "run_diff": rd,
            "division_rank": pos,
            "roster_war": round(team_roster_war.get(tid, 0.0), 1),
            "top_hitters": hitters_str,
            "top_pitchers": pitchers_str,
        })

    return standings, is_preseason, stats_year


def generate_power_rankings(league_url="https://statsplus.net/xfbl"):
    """Fetches data and asks Gemini to generate power rankings."""
    from dotenv import load_dotenv
    load_dotenv(override=True)
    api_token = os.getenv("STATSPLUS_API_TOKEN", "").strip().strip("'").strip('"')
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip().strip("'").strip('"')

    if not api_token:
        return "⚠️ Error: `STATSPLUS_API_TOKEN` not set in `.env`."
    if not gemini_key:
        return "⚠️ Error: `GEMINI_API_KEY` not set in `.env`."

    try:
        standings, is_preseason, stats_year = fetch_statsplus_data(league_url, api_token)
    except Exception as e:
        return f"⚠️ Error fetching data from StatsPlus API: {e}"

    year_label = f"{stats_year}" if stats_year else "last season"

    # Build text prompt for the AI
    if is_preseason:
        prompt = (
            f"Here are the CURRENT active rosters for our fictional OOTP baseball league (XFBL) heading into the upcoming season. "
            f"Every player listed under a team is on that team's CURRENT roster (reflecting offseason trades and free-agent signings), "
            f"and the stats shown are their {year_label} MLB stats along with the team's combined returning/acquired {year_label} Roster WAR:\n\n"
        )
        for team in sorted(standings, key=lambda x: x["roster_war"], reverse=True):
            prompt += (
                f"Team: {team['team_name']} ({team['league']}) | Roster {year_label} WAR: {team['roster_war']} | "
                f"Top Hitters: {team['top_hitters']} | Top Pitchers: {team['top_pitchers']}\n"
            )
    else:
        prompt = "Here is the current state of our OOTP baseball league based on StatsPlus data:\n\n"
        for team in sorted(standings, key=lambda x: x["win_pct"], reverse=True):
            prompt += (
                f"Team: {team['team_name']} ({team['league']}) | Record: {team['record']} | Runs Scored: {team['rs']} | "
                f"Runs Allowed: {team['ra']} | Run Differential: {team['run_diff']} | "
                f"Top Hitters: {team['top_hitters']} | Top Pitchers: {team['top_pitchers']}\n"
            )

    prompt += """
Based on this data, make an IN-DEPTH set of power rankings for the entire league. 
"""

    if is_preseason:
        prompt += f"""
CRITICAL INSTRUCTION: This is an OFFSEASON / PRESEASON projection for the upcoming season of our fictional online OOTP baseball league (XFBL). No games have been played yet in the new season, so DO NOT talk about 0-0 records or 0 runs scored/allowed!
Instead, base your projections and rankings STRICTLY on each team's current roster strength (Roster {year_label} WAR, Top Hitters, and Top Pitchers listed above). DO NOT use real-world MLB history or players not listed here.

Rank every team from #1 to #{len(standings)}, and give each one a 1-100 score for:
- Overall Team (based on combined Roster WAR and star power)
- Hitting (based on Top Hitters)
- Pitching/Defense (based on Top Pitchers)
- Cap Management (make a fun, educated guess based on roster construction)

Then give each team their biggest strength and biggest weakness based on their actual players listed above. Write about two sentences each.

Then group all teams into tiers (Contending, Growing, Stuck in Purgatory, Falling Off, Tanking) with a brief 1-2 sentence season outlook predicting how their upcoming season will go.

Lastly, put together your preseason awards predictions (MVP and Cy Young for both AL and NL) using the actual players listed in the data above!

Format the output cleanly in Slack mrkdwn (use single *asterisks* for bold, bullet points with •, NO Markdown # headers and NO **double asterisks**). Do not use HTML tags. Keep the tone fun, engaging, and analytical!
"""
    else:
        prompt += """
CRITICAL INSTRUCTION: This is a fictional online OOTP baseball league (XFBL). DO NOT use real-world MLB history, real-world players (unless they happen to be listed in the data above), or historical context. You must ONLY base your analysis on the team records, run differentials, and the specific Top Hitters and Top Pitchers provided above. 

Rank every team, and give each one a 1-100 score for:
- Overall Team (based on Record and Run Diff)
- Hitting (based on Runs Scored and Top Hitters)
- Pitching/Defense (based on Runs Allowed and Top Pitchers)
- Cap Management (make a fun, educated guess based on if they are contending or tanking)

Then give each team their biggest strength and biggest weakness based on their stats and top players. Write about two to three sentences each.

Then based off your rankings, create a new list ranking each team from best to worst and go more depth on each team's season. Give them an overall summary and classify them into if they are: tanking, growing, contending, falling off or are just stuck in purgatory. 

Lastly, put together your own awards predictions for the AL and NL using the actual players listed in the data!

Format the output cleanly in Slack mrkdwn (use single *asterisks* for bold, bullet points with •, NO Markdown # headers and NO **double asterisks**). Do not use HTML tags. Keep the tone fun, engaging, and analytical!
"""

    try:
        client = genai.Client(api_key=gemini_key)
        response = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
        )
        return _to_slack_mrkdwn(response.text)
    except Exception as e:
        return f"⚠️ Error generating power rankings with Gemini: {e}"
