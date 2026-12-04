import os, asyncio, logging, re, io, time
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from dotenv import load_dotenv
import discord
from discord import app_commands
from discord.ext import commands, tasks
from playwright.async_api import async_playwright
from PIL import Image, ImageDraw, ImageFont
from roster import fetch_roster as fetch_playchl_roster, TEAM_PROFILE, last_verified_roster
from playchl_game import fetch_game_detail, game_lines as playchl_game_lines, fallback_lines as playchl_fallback_lines
from ea_club import (fetch_matches as ea_fetch_matches,
    recent_lines as ea_recent_lines, player_lines as ea_player_lines,
    endpoint as ea_endpoint, player_summary as ea_player_summary,
    summary_lines as ea_summary_lines, ranking_lines as ea_ranking_lines,
    game_report_lines as ea_game_report_lines)

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN', '')
CHANNEL_ID = int(os.getenv('CHANNEL_ID', '0'))
GUILD_ID = int(os.getenv('GUILD_ID', '0'))
BASE = 'https://playchl.com'
EASTERN = ZoneInfo('America/New_York')
SCHEDULE_HOUR_ET = 9
logging.basicConfig(level=logging.INFO)
log = logging.getLogger('playchl')

# Keep scheduled jobs and slash commands from launching Chromium simultaneously.
BROWSER_LOCK = asyncio.Lock()

async def page_tables(path, tab=None):
    """Read visible HTML tables, with only one Chromium instance at a time."""
    async with BROWSER_LOCK:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--disable-dev-shm-usage'])
            try:
                page = await browser.new_page()
                response = await page.goto(BASE + path, wait_until='domcontentloaded', timeout=45000)
                if not response or response.status >= 400:
                    raise RuntimeError(f'Website returned {response.status if response else "no response"}')
                if tab:
                    control = page.get_by_role('button', name=tab, exact=True)
                    if await control.count() == 0:
                        control = page.get_by_text(tab, exact=True)
                    await control.first.click(timeout=12000)
                try:
                    await page.locator('table tbody tr').first.wait_for(timeout=12000)
                except Exception:
                    log.warning('No table rows appeared at %s (tab=%s)', path, tab)
                return await page.locator('table').evaluate_all("""els => els.map(t => ({
                    headers: [...t.querySelectorAll('thead th')].map(e => e.innerText.trim()),
                    rows: [...t.querySelectorAll('tbody tr')].map(tr =>
                        [...tr.querySelectorAll('th,td')].map(e => e.innerText.trim()))
                }))""")
            finally:
                await browser.close()

def pick_tables(tables, required):
    found = []
    for t in tables:
        hdr = [x.upper().strip() for x in t['headers']]
        if all(any(x == term for x in hdr) for term in required):
            found.append((hdr, t['rows']))
    return found

async def standings():
    tables = pick_tables(await page_tables('/standings'), ['GP','W','PTS'])
    if not tables:
        raise RuntimeError('No standings HTML table detected. The site may use div-based grids; inspect the page and update the extractor.')
    results = []
    for headers, rows in tables:
        for cells in rows:
            if len(cells) < len(headers): continue
            d = dict(zip(headers, cells))
            team = d.get('TEAM','').strip()
            if team:
                results.append(d)
    if not results: raise RuntimeError('Standings table contained no readable teams')
    return results

# Conference assignments visible on the CHL standings page (Nov 2026).
# Update these if the league realigns its teams.
CONFERENCES = {
    'Bowman Conference': ('Buffalo Sabres', 'Anaheim Ducks', 'Seattle Kraken',
                          'Detroit Red Wings', 'Calgary Flames'),
    'Sather Conference': ('San Jose Sharks', 'Utah Mammoth', 'Minnesota Wild',
                          'Washington Capitals', 'Vegas Golden Knights'),
}
TEAM_ABBREVIATIONS = {
    'Buffalo Sabres':'BUF', 'Anaheim Ducks':'ANA', 'Seattle Kraken':'SEA',
    'Detroit Red Wings':'DET', 'Calgary Flames':'CGY', 'San Jose Sharks':'SJS',
    'Utah Mammoth':'UTAH', 'Minnesota Wild':'MIN',
    'Washington Capitals':'WSH', 'Vegas Golden Knights':'VGK',
}

def conference_for(team):
    clean = re.sub(r'\s+', ' ', team).strip().casefold()
    for conf, teams in CONFERENCES.items():
        for full in teams:
            if clean in (full.casefold(), TEAM_ABBREVIATIONS[full].casefold()):
                return conf
    return None

def stat_int(row, key):
    try:
        return int(re.sub(r'[^0-9-]', '', str(value(row, key))) or '0')
    except ValueError:
        return 0

def grouped_standings(rows):
    grouped = {name: [] for name in CONFERENCES}
    unknown = []
    for row in rows:
        conf = conference_for(value(row, 'TEAM'))
        if conf:
            grouped[conf].append(row)
        else:
            unknown.append(value(row, 'TEAM'))
    if unknown:
        raise RuntimeError('Unknown CHL teams; update conference mapping: ' + ', '.join(unknown))
    for teams in grouped.values():
        teams.sort(key=lambda r: (stat_int(r, 'PTS'), stat_int(r, 'W'),
                                  stat_int(r, 'DIFF')), reverse=True)
    return grouped

def standing_lines(rows):
    output = []
    for conf, teams in grouped_standings(rows).items():
        output.append('=== ' + conf.upper() + ' ===')
        output.append('RK TEAM                 GP  W  L OTL PTS DIFF')
        for rank, r in enumerate(teams, 1):
            team = value(r, 'TEAM')[:20]
            output.append(f"{rank:>2} {team:<20} {value(r,'GP'):>2} {value(r,'W'):>2} {value(r,'L'):>2} {value(r,'OTL'):>3} {value(r,'PTS'):>3} {value(r,'DIFF'):>4}")
        output.append('')
    return output

async def skaters():
    tables = pick_tables(await page_tables('/statistics', 'Skaters'), ['GP','G','A'])
    if not tables: raise RuntimeError('No skater statistics table detected; page layout may have changed.')
    results=[]
    for headers, rows in tables:
        for cells in rows:
            if len(cells) < len(headers): continue
            d=dict(zip(headers,cells))
            if d.get('PLAYER'): results.append(d)
    if not results: raise RuntimeError('No readable player statistics')
    return results

def value(d, *keys):
    for k in keys:
        if d.get(k) is not None: return d[k]
    return '-'

async def optional_ea_history():
    """EA can be unavailable; never fail a PlayCHL league command because of it."""
    try:
        return await asyncio.wait_for(ea_fetch_matches(), timeout=18)
    except Exception as exc:
        log.warning('Supplementary EA match data not available: %s', exc)
        return None

def ea_for_record(record, matches):
    """Associate by exact gamertag only, and only for Washington players.

    A partial-name or across-team match could attach another person's private
    stats to a PlayCHL profile, so those comparisons are intentionally refused.
    """
    if matches is None:
        return None
    team = str(value(record, 'TEAM'))
    if not match_team(team, 'WSH'):
        return None
    gamertag = str(value(record, 'PLAYER', 'NAME', 'GAMERTAG'))
    return ea_player_summary(matches, gamertag)

def chunks(lines, limit=1700):
    out=[]; current=''
    for line in lines:
        if len(current)+len(line)+1 > limit and current:
            out.append(current); current=''
        current+=line+'\n'
    if current: out.append(current)
    return out[:8]

class CHLBot(commands.Bot):
    async def setup_hook(self):
        if GUILD_ID:
            guild=discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        auto_update.start()
        daily_schedule.start()
        daily_awards.start()



bot=CHLBot(command_prefix='!', intents=discord.Intents.default())

def stat_report_card_bytes(title, rows, page, total):
    """Reusable black/colorful Discord report card for table and game commands."""
    W,H=900,550
    im=Image.new('RGB',(W,H),'#050608')
    draw=ImageDraw.Draw(im)
    def font(sz):
        return _chel_font(sz,True)
    def fit(value,sz,maxw):
        value=str(value)
        f=font(sz)
        while len(value)>2 and draw.textbbox((0,0),value,font=f)[2]>maxw:
            value=value[:-2]+'…'
        return value
    draw.rounded_rectangle((0,0,899,105),radius=14,fill='#10151e')
    draw.rounded_rectangle((16,12,183,46),radius=10,fill='#1769d2')
    draw.text((30,17),'PLAYCHL',font=font(24),fill='white')
    draw.text((20,51),fit(title,43,760),font=font(43),fill='white')
    colors=['#143c5b','#164c43','#3d285d','#523622','#173e51','#45304e']
    for i,row in enumerate(rows[:6]):
        y=116+i*69
        draw.rounded_rectangle((12,y,888,y+62),radius=10,fill=colors[i%len(colors)])
        # Keep complete stats accessible through subsequent cards.
        draw.text((25,y+13),fit(row,25,840),font=font(25),fill='white')
    draw.text((19,530),f'PLAYCHL STATS  •  CARD {page}/{total}',font=font(15),fill='#6ac5ff')
    output=io.BytesIO()
    im.save(output,format='PNG',optimize=True)
    output.seek(0)
    return output

async def send_stat_report_cards(interaction, lines, title=None):
    """Render all published rows as readable image attachments, six per card."""
    lines=[str(line).strip() for line in lines if str(line).strip()]
    if not lines:
        return await interaction.followup.send('No published statistics available.')
    heading=title or lines[0]
    if not title:
        lines=lines[1:] or [heading]
    total=(len(lines)+5)//6
    for page in range(total):
        image=await asyncio.to_thread(stat_report_card_bytes,heading,lines[page*6:(page+1)*6],page+1,total)
        await interaction.followup.send(
            file=discord.File(image,filename=f'playchl_stats_{page+1}.png'),
            allowed_mentions=discord.AllowedMentions.none())

async def reply(interaction, lines):
    await send_stat_report_cards(interaction,lines)

@bot.tree.command(name='standings',description='Show standings for every CHL team')
async def standings_command(interaction:discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        rows=await standings()
        await reply(interaction, standing_lines(rows))
    except Exception as e: await interaction.followup.send(f'Unable to read live standings: {e}',ephemeral=True)

@bot.tree.command(name='team',description='Show one CHL team by abbreviation, e.g. WSH')
@app_commands.describe(abbreviation='Team abbreviation such as WSH, BUF, SJS')
async def team_command(interaction:discord.Interaction,abbreviation:str):
    await interaction.response.defer(thinking=True)
    try:
        rows=await standings()
        matches=[r for r in rows if value(r,'TEAM').casefold()==abbreviation.strip().casefold()]
        if not matches: return await interaction.followup.send('Team not found in the current standings.',ephemeral=True)
        r=matches[0]
        await reply(interaction,[f'{k}: {v}' for k,v in r.items()])
    except Exception as e: await interaction.followup.send(f'Unable to read team: {e}',ephemeral=True)

async def goalies():
    tables = pick_tables(await page_tables('/statistics', 'Goalies'), ['GP', 'W', 'SV%', 'GAA'])
    if not tables:
        raise RuntimeError('Goalie table not found after switching to Goalies tab')
    results=[]
    for headers, rows in tables:
        for cells in rows:
            if len(cells) < len(headers):
                continue
            item=dict(zip(headers,cells))
            if item.get('PLAYER'):
                results.append(item)
    if not results:
        raise RuntimeError('Goalie table has no readable rows')
    return results

def number(item, field):
    try:
        return float(re.sub(r'[^0-9.\-]', '', str(value(item,field))) or '0')
    except ValueError:
        return 0.0

@app_commands.choices(category=[
    app_commands.Choice(name='All skaters',value='skaters'),
    app_commands.Choice(name='Forwards',value='forwards'),
    app_commands.Choice(name='Defensemen',value='defense'),
    app_commands.Choice(name='Goalies',value='goalies'),
    app_commands.Choice(name='All available leaders',value='all'),
])
@bot.tree.command(name='leaders',description='CHL leaders by position, including goalies')
@app_commands.describe(category='Select a position group')
async def leaders_command(interaction:discord.Interaction, category:app_commands.Choice[str]):
    await interaction.response.defer(thinking=True)
    try:
        selected=category.value
        output=[]
        if selected in ('skaters','forwards','defense','all'):
            rows=await skaters()
            if selected in ('forwards','defense'):
                # Do not invent positions if the source lacks a POS field.
                if not any(value(r,'POS','POSITION') != '-' for r in rows):
                    return await interaction.followup.send(
                        'PlayCHL skater statistics do not expose player positions in the current table. '
                        'I cannot reliably separate forwards from defensemen yet. '
                        'Use `/leaders category:All skaters` or select Goalies.',ephemeral=True)
                allowed={'C','LW','RW','F'} if selected=='forwards' else {'D','LD','RD'}
                rows=[r for r in rows if value(r,'POS','POSITION').upper() in allowed]
            rows.sort(key=lambda r:number(r,'P') if value(r,'P')!='-' else number(r,'PTS'),reverse=True)
            output.append('CHL SKATER LEADERS' if selected in ('skaters','all') else 'CHL '+selected.upper()+' LEADERS')
            output.extend(f"{value(r,'PLAYER')[:24]:24} {value(r,'TEAM'):5} G {value(r,'G'):>3} A {value(r,'A'):>3} P {value(r,'P','PTS'):>3}" for r in rows[:20])
        if selected in ('goalies','all'):
            rows=await goalies()
            rows.sort(key=lambda r:number(r,'W'),reverse=True)
            output.append('CHL GOALIE LEADERS - WINS')
            output.extend(f"{value(r,'PLAYER')[:22]:22} {value(r,'TEAM'):5} W {value(r,'W'):>3} SV% {value(r,'SV%'):>6} GAA {value(r,'GAA'):>5} SO {value(r,'SO'):>2}" for r in rows[:20])
        await reply(interaction,output)
    except Exception as e:
        log.exception('Leader command failed')
        await interaction.followup.send(f'Unable to read leaders: {e}',ephemeral=True)

@bot.tree.command(name='player',description='Search visible CHL skater stats by player name')
@app_commands.describe(name='Player name or part of name')
async def player_command(interaction:discord.Interaction,name:str):
    await interaction.response.defer(thinking=True)
    try:
        rows=await skaters()
        matches=[r for r in rows if name.casefold() in value(r,'PLAYER').casefold()]
        if not matches:
            return await interaction.followup.send('No matching player in the currently displayed skater table.',ephemeral=True)
        ea_history=await optional_ea_history()
        output=[]
        for r in matches[:25]:
            output.append(f"{value(r,'PLAYER')} ({value(r,'TEAM')}) GP {value(r,'GP')} G {value(r,'G')} A {value(r,'A')} P {value(r,'P','PTS')} • PlayCHL league")
            ea=ea_for_record(r,ea_history)
            if ea:
                output.extend('  '+line for line in ea_summary_lines(ea))
        if ea_history is None:
            output.append('EA private-match supplement unavailable; published PlayCHL values are unaffected.')
        await reply(interaction,output)
    except Exception as e:
        await interaction.followup.send(f'Unable to read player stats: {e}',ephemeral=True)

# Schedule reader: PlayCHL displays games as two-column cards, not HTML tables.
TEAM_ALIASES = {
    'BUF': ['BUF', 'Buffalo Sabres', 'Buffalo'],
    'ANA': ['ANA', 'Anaheim Ducks', 'Anaheim'],
    'SEA': ['SEA', 'Seattle Kraken', 'Seattle'],
    'DET': ['DET', 'Detroit Red Wings', 'Detroit'],
    'CGY': ['CGY', 'Calgary Flames', 'Calgary'],
    'SJS': ['SJS', 'San Jose Sharks', 'San Jose'],
    'UTAH': ['UTAH', 'Utah Mammoth', 'Utah'],
    'MIN': ['MIN', 'Minnesota Wild', 'Minnesota'],
    'WSH': ['WSH', 'Washington Capitals', 'Washington'],
    'VGK': ['VGK', 'Vegas Golden Knights', 'Vegas'],
}

def resolve_team(team):
    text = team.strip().casefold()
    for abbr, aliases in TEAM_ALIASES.items():
        if text in [a.casefold() for a in aliases]:
            return abbr
    raise ValueError('Unknown team. Use BUF, ANA, SEA, DET, CGY, SJS, UTAH, MIN, WSH, or VGK.')

def match_team(cell, team):
    text = re.sub(r'\s+', ' ', str(cell)).strip().casefold()
    aliases = TEAM_ALIASES[team]
    return any(text == alias.casefold() or text.startswith(alias.casefold() + ' ') or text.endswith(' ' + alias.casefold()) for alias in aliases)

def first_key(row, *candidates):
    for key in candidates:
        if row.get(key, '').strip():
            return row[key].strip()
    return ''

def schedule_table_rows(tables):
    output = []
    for table in tables:
        headers = [re.sub(r'\s+', ' ', h).strip().upper() for h in table['headers']]
        has_date = any(h in ('DATE', 'GAME DATE', 'DAY', 'WHEN') for h in headers)
        has_matchup = (any(h in ('HOME', 'HOME TEAM') for h in headers) and any(h in ('AWAY', 'AWAY TEAM', 'VISITOR', 'VISITING TEAM') for h in headers)) or any(h in ('MATCHUP', 'GAME', 'TEAMS') for h in headers)
        if not (has_date and has_matchup):
            continue
        for cells in table['rows']:
            if len(cells) >= len(headers):
                item = dict(zip(headers, cells))
                if any(str(v).strip() for v in item.values()):
                    output.append(item)
    if not output:
        raise RuntimeError('Could not identify a schedule table on PlayCHL. The page may use cards or a different layout. Please send a screenshot of the schedule page so the reader can be adapted.')
    return output

async def schedule_rows():
    """Extract games from the actual PlayCHL /games/ links in the schedule."""
    async with BROWSER_LOCK:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--disable-dev-shm-usage'])
            try:
                page = await browser.new_page()
                response = await page.goto(BASE + '/schedule', wait_until='domcontentloaded', timeout=45000)
                if not response or response.status >= 400:
                    raise RuntimeError('PlayCHL schedule page could not be loaded')
                selector = 'a[href^="/games/"]'
                try:
                    await page.locator(selector).first.wait_for(state='attached', timeout=25000)
                except Exception as exc:
                    log.error('Schedule links missing: url=%s title=%s', page.url, await page.title())
                    raise RuntimeError('No /games/ links loaded on the schedule page within 25 seconds') from exc
                # Every game is represented by one anchor, so this avoids
                # accidentally merging adjacent games in the two-column layout.
                cards = await page.locator(selector).evaluate_all(
                    "els => els.map(el => ({href: el.getAttribute('href'), text: el.innerText || ''}))"
                )
                log.info('Schedule reader found %d game links', len(cards))
                output = []
                now = datetime.now(timezone.utc)
                for card in cards:
                    parsed = parse_schedule_card(card['text'], now=now)
                    if parsed:
                        parsed['GAME_URL'] = BASE + card['href']
                        output.append(parsed)
                if not output:
                    log.error('Schedule parse diagnostics: count=%s samples=%r', len(cards), cards[:3])
                    raise RuntimeError('Game links loaded but none could be parsed; inspect Railway schedule diagnostics')
                log.info('Schedule reader parsed %d games', len(output))
                return output
            finally:
                await browser.close()


def parse_schedule_card(text, *, now=None):
    """Read a game link's date, time, two team codes and status."""
    lines = [re.sub(r'\s+', ' ', line).strip() for line in text.splitlines() if line.strip()]
    whole = ' '.join(lines)
    date_match = re.search(r'\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})\b(?:,?\s+(\d{4})\b)?', whole, re.I)
    if not date_match:
        return None
    time_match = re.search(r'\b(\d{1,2}:\d{2}\s*[AP]M)\b', whole, re.I)
    source_zone = None
    if time_match:
        zone_match = re.match(r'\s*(UTC|GMT|EST|EDT|ET)\b', whole[time_match.end():], re.I)
        if zone_match:
            source_zone = {
                'UTC': timezone.utc, 'GMT': timezone.utc, 'ET': EASTERN,
                'EST': timezone(timedelta(hours=-5)), 'EDT': timezone(timedelta(hours=-4)),
            }[zone_match.group(1).upper()]
    clock = None
    if time_match:
        try:
            clock = datetime.strptime(re.sub(r'\s+', '', time_match.group(1)).upper(), '%I:%M%p').time()
        except ValueError:
            pass
    now = now or datetime.now(timezone.utc)
    reference = now.astimezone(source_zone or EASTERN).date()
    raw_date = f"{date_match.group(1)} {date_match.group(2)}"
    explicit_year = date_match.group(3)
    source_date = closest_schedule_date(raw_date, reference, explicit_year)
    if source_date is None:
        return None
    start = (datetime.combine(source_date, clock, source_zone)
             if clock is not None and source_zone is not None else None)
    eastern = start.astimezone(EASTERN) if start is not None else None
    codes = r'BUF|ANA|SEA|DET|CGY|SJS|UTAH|MIN|WSH|VGK'
    # Team names can be separate DOM nodes from their AWAY/HOME labels.
    # Identify both team codes in visual order, rather than requiring adjacency.
    team_hits = list(re.finditer(r'(?<![A-Za-z])(?:' + codes + r')(?![A-Za-z])', whole, re.I))
    if len(team_hits) < 2:
        return None
    away, home = team_hits[0].group().upper(), team_hits[1].group().upper()
    if away == home:
        return None
    status_match = re.search(r'\b(Sched(?:uled)?|Final|Forfeit|Live|In Progress|Postponed|Cancelled|Canceled)\b', whole, re.I)
    return {
        'DATE': (eastern.date() if eastern else source_date).isoformat(),
        'TIME': (eastern.strftime('%I:%M %p').lstrip('0') + ' ET' if eastern
                 else 'Time zone unverified' if clock is not None else 'Time TBD'),
        'START_AT': start.astimezone(timezone.utc).isoformat() if start else '',
        'AWAY': away,
        'HOME': home,
        'STATUS': status_match.group(1) if status_match else '',
    }

def schedule_for_team(rows, team):
    selected=[]
    for row in rows:
        home=first_key(row,'HOME','HOME TEAM')
        away=first_key(row,'AWAY','AWAY TEAM','VISITOR','VISITING TEAM')
        matchup=first_key(row,'MATCHUP','GAME','TEAMS')
        if match_team(home, team) or match_team(away, team) or (matchup and any(re.search(r'(?<![A-Za-z])'+re.escape(alias)+r'(?![A-Za-z])',matchup,re.I) for alias in TEAM_ALIASES[team])):
            selected.append(row)
    return selected

def closest_schedule_date(raw, reference, explicit_year=None):
    # Infers the year only for cards that do not include it, including Jan 1
    # and leap-day cards without shifting dates at the Eastern/UTC crossover.
    years = (int(explicit_year),) if explicit_year else range(reference.year - 1, reference.year + 2)
    candidates = []
    for year in years:
        try:
            candidates.append(datetime.strptime(f'{raw} {year}', '%b %d %Y').date())
        except ValueError:
            continue
    return min(candidates, key=lambda d: abs((d - reference).days), default=None)


def game_date(row):
    raw = first_key(row, 'DATE', 'GAME DATE', 'DAY', 'WHEN')
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%m/%d/%y', '%b %d, %Y', '%B %d, %Y', '%a, %b %d, %Y'):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    return closest_schedule_date(raw, datetime.now(EASTERN).date())


def upcoming(rows, *, now=None):
    now = now or datetime.now(timezone.utc)
    future = []
    for row in rows:
        if first_key(row, 'STATUS').casefold() not in ('sched', 'scheduled', ''):
            continue
        try:
            start = datetime.fromisoformat(first_key(row, 'START_AT'))
        except ValueError:
            continue
        if start.tzinfo is not None and start >= now:
            future.append((start, row))
    future.sort(key=lambda entry: entry[0])
    return [row for _, row in future]

def schedule_lines(rows, team):
    lines=[f'CHL SCHEDULE - {team} (Eastern time where confirmed)']
    for row in rows[:20]:
        date_text=first_key(row,'DATE','GAME DATE','DAY','WHEN')
        try:
            local_day = date.fromisoformat(date_text)
            date_text = f'{local_day:%b} {local_day.day}'
        except ValueError:
            pass
        time_text=first_key(row,'TIME','START','START TIME','PUCK DROP')
        home=first_key(row,'HOME','HOME TEAM')
        away=first_key(row,'AWAY','AWAY TEAM','VISITOR','VISITING TEAM')
        matchup=first_key(row,'MATCHUP','GAME','TEAMS')
        game= f'{away} @ {home}' if (home and away) else matchup
        lines.append(f"{date_text} {time_text} | {game} | {first_key(row, 'STATUS')}".strip())
    return lines

@bot.tree.command(name='schedule', description='Show CHL team schedule (Washington by default)')
@app_commands.describe(team='Team abbreviation, e.g. WSH, BUF, SJS')
async def schedule_command(interaction:discord.Interaction, team:str='WSH'):
    await interaction.response.defer(thinking=True)
    try:
        code=resolve_team(team)
        rows=schedule_for_team(await schedule_rows(),code)
        if not rows:
            return await interaction.followup.send('No games found for '+code+' in the readable schedule.',ephemeral=True)
        future = upcoming(rows)
        lines = schedule_lines(future or rows,code)
        if not future:
            lines.insert(1, 'No future start times verified. Showing source listings.')
        await reply(interaction,lines)
    except Exception as e:
        log.exception('Schedule command failed')
        await interaction.followup.send('Unable to read CHL schedule: '+str(e),ephemeral=True)

@bot.tree.command(name='nextgame', description='Show the next Washington Capitals CHL game')
async def nextgame_command(interaction:discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        games=upcoming(schedule_for_team(await schedule_rows(),'WSH'))
        if not games:
            return await interaction.followup.send('No future Washington start time could be verified. Check the PlayCHL schedule for updates.',ephemeral=True)
        await reply(interaction,schedule_lines(games[:1],'WSH'))
    except Exception as e:
        log.exception('Next game lookup failed')
        await interaction.followup.send('Unable to read next game: '+str(e),ephemeral=True)

last_daily_date=None
@tasks.loop(minutes=30)
async def daily_schedule():
    global last_daily_date
    now=datetime.now(EASTERN)
    if now.hour < SCHEDULE_HOUR_ET or not CHANNEL_ID or last_daily_date==now.date():
        return
    try:
        rows=upcoming(schedule_for_team(await schedule_rows(),'WSH'))
        channel=bot.get_channel(CHANNEL_ID) or await bot.fetch_channel(CHANNEL_ID)
        if rows:
            for part in chunks(schedule_lines(rows[:10],'WSH')):
                await channel.send('**Daily CHL Washington Schedule**\n```\n'+part+'```\nSource: '+BASE+'/schedule',allowed_mentions=discord.AllowedMentions.none())
        else:
            log.info('No upcoming Washington games found; no daily schedule post')
        last_daily_date=now.date()
    except Exception:
        log.exception('Daily schedule read failed; will retry in 30 minutes')

@daily_schedule.before_loop
async def before_daily_schedule():
    await bot.wait_until_ready()

last_snapshot=None
@tasks.loop(minutes=30)
async def auto_update():
    global last_snapshot
    if not CHANNEL_ID: return
    channel=bot.get_channel(CHANNEL_ID)
    if channel is None:
        try: channel=await bot.fetch_channel(CHANNEL_ID)
        except Exception: log.exception('Cannot access configured channel'); return
    try:
        rows=await standings()
        lines=standing_lines(rows)
        snapshot='\n'.join(lines)
        if snapshot == last_snapshot: return  # avoid repeating unchanged standings
        for part in chunks(lines):
            await channel.send('**CHL Conference Standings — 30-minute check**\n```\n'+part+'```\nSource: '+BASE+'/standings',allowed_mentions=discord.AllowedMentions.none())
        last_snapshot=snapshot
    except Exception: log.exception('Automatic standings update failed')

@auto_update.before_loop
async def before_update(): await bot.wait_until_ready()


# Additional public-page readers: Advanced, Stats+, and Awards Race.
# These extract rendered HTML tables; the live PlayCHL markup must be verified.
_EXPANDED_STATS_TTL = 60
_EXPANDED_STATS_CACHE = {}
_EXPANDED_STATS_LOCKS = {}

async def expanded_stats(tab):
    # Share one fetch per tab across simultaneous requests. Never serve expired
    # numbers or cache a failed/empty extraction.
    lock = _EXPANDED_STATS_LOCKS.setdefault(tab, asyncio.Lock())
    async with lock:
        cached = _EXPANDED_STATS_CACHE.get(tab)
        if cached is not None and time.monotonic() - cached[0] < _EXPANDED_STATS_TTL:
            return [row.copy() for row in cached[1]]
        rows = await _read_expanded_stats(tab)
        _EXPANDED_STATS_CACHE[tab] = (time.monotonic(), rows)
        return [row.copy() for row in rows]

async def _read_expanded_stats(tab):
    tables = await page_tables('/statistics', tab)
    results = []
    for table in tables:
        headers = [re.sub(r'\s+', ' ', h).strip().upper() for h in table['headers']]
        if not any(h in ('PLAYER', 'NAME', 'GAMERTAG') for h in headers):
            continue
        for cells in table['rows']:
            if len(cells) >= len(headers):
                record = dict(zip(headers, cells))
                if value(record, 'PLAYER', 'NAME', 'GAMERTAG') != '-':
                    results.append(record)
    if not results:
        raise RuntimeError(f'No readable {tab} player table found. The PlayCHL tab may use a different layout.')
    return results

def expanded_lines(rows, heading):
    lines = [heading, 'Fields shown exactly as published by PlayCHL:']
    for r in rows[:15]:
        lines.append(' | '.join(f'{k}: {v}' for k, v in r.items() if v and k)[:400])
    return lines

# Present PlayCHL's published advanced stats in native Discord embeds.
# Unknown source columns are retained under Other / All Stats.
ADVANCED_SECTIONS = {
    'overview': ('Overview', ('GP', 'G', 'A', 'P', 'PTS', 'SH', 'S%', 'SV%', 'GAA', '+/-', 'OFF', 'DEF', 'TP')),
    'offense': ('Offense', ('GP', 'G', 'A', 'P', 'PTS', 'GWG', 'PPG', 'SHG', 'SH', 'SHA', 'S%', 'SON%', 'PASS', 'PA', 'PASS%', 'SAUC', 'FOW', 'FOL', 'FO%', 'GV', 'POSS', 'OFF')),
    'defense': ('Defense', ('TK', 'INT', 'HIT', 'BLK', 'PIM', 'PEND', 'PKZC', '+/-', 'DEF', 'TP')),
    'goalie': ('Goaltending', ('GP', 'SA', 'SV', 'SV%', 'GA', 'GAA', 'DSV', 'PCHK', 'PKZC', 'BRK SA', 'BRK SV', 'BRK SV%', 'PS SA', 'PS SV', 'PS SV%', 'SO PER', 'OFF', 'DEF', 'TP')),
}
ADVANCED_IDENTITY = {'PLAYER', 'NAME', 'GAMERTAG', 'TEAM', 'POS', 'POSITION'}


def advanced_embed(record, section='overview', ea_summary=None):
    player = str(value(record, 'PLAYER', 'NAME', 'GAMERTAG'))
    team = str(value(record, 'TEAM'))
    heading = ('EA Sports' if section=='ea' else ADVANCED_SECTIONS.get(section, ('Advanced Statistics', ()))[0])
    embed = discord.Embed(
        title=f'🏒 {player} — {heading}',
        description=f'**Team:** {team}  •  **Source:** PlayCHL Advanced',
        color=discord.Color.from_rgb(194, 32, 68),
        url=BASE + '/statistics',
    )
    if section == 'ea':
        fields = []
    elif section == 'all':
        fields = [(str(k), str(v)) for k, v in record.items()
                  if k and k.upper() not in ADVANCED_IDENTITY and str(v).strip()]
    else:
        wanted = ADVANCED_SECTIONS[section][1]
        fields = [(key, str(record[key])) for key in wanted
                  if key in record and str(record[key]).strip()]
    if not fields:
        embed.description += '\nNo published fields were found for this section.'
    else:
        # Discord permits at most 25 fields per embed. Pack all stats into
        # readable groups of 8 lines so no PlayCHL columns are discarded.
        for offset in range(0, len(fields), 8):
            group = fields[offset:offset + 8]
            text = '\n'.join(f'**{k}**  {v}' for k, v in group)
            embed.add_field(name=f'Statistics {offset // 8 + 1}' if len(fields) > 8 else 'Statistics',
                            value=text[:1024], inline=False)
    if ea_summary:
        separate='\n'.join(ea_summary_lines(ea_summary))
        embed.add_field(name='EA private club matches • separate source',
                        value=separate[:1024],inline=False)
    embed.set_footer(text='PlayCHL league values and EA private matches are never combined')
    return embed



# Original hockey-game-inspired graphic: no official NHL/CHEL artwork or
# fabricated overall ratings. Only fields present in PlayCHL are displayed.
CHEL_FONT_DIR = '/usr/share/fonts/truetype/dejavu'
CHEL_FONT_FILES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    'C:/Windows/Fonts/arialbd.ttf',
]
CHEL_REGULAR_FILES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    'C:/Windows/Fonts/arial.ttf',
]


def _chel_font(size, bold=True):
    for path in (CHEL_FONT_FILES if bold else CHEL_REGULAR_FILES):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    # Pillow 10+ ships a scalable embedded font. Preserve the requested
    # point size when system fonts are missing in Railway's slim container.
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _chel_text(draw, xy, text, font, fill, max_width=None):
    text = str(text)
    if max_width:
        while len(text) > 2 and draw.textbbox((0, 0), text, font=font)[2] > max_width:
            text = text[:-2]
        if text != str(text):
            text += '…'
    draw.text(xy, text, font=font, fill=fill)


def chel_card_bytes(record, section='overview', ea_summary=None, page=0):
    """Landscape stat card optimized for Discord mobile image preview."""
    W,H=900,550
    im=Image.new('RGB',(W,H),'#050608')
    d=ImageDraw.Draw(im)
    white='#ffffff'; muted='#ffffff'; accent='#4db8ff'
    def rect(x1,y1,x2,y2,color,r=17):
        d.rounded_rectangle((x1,y1,x2,y2),radius=r,fill=color)
    def label(x,y,value,size=26,color=white,bold=False,maxw=None):
        value=str(value); original=value; font=_chel_font(size,bold)
        if maxw:
            while len(value)>1 and d.textbbox((0,0),value,font=font)[2]>maxw:
                value=value[:-1]
            if value!=original:value=value[:-1]+'…'
        d.text((x,y),value,font=font,fill=color)
    def stat(*keys):
        # Treat placeholder values as missing so P='-' cannot mask PTS.
        for key in keys:
            v=record.get(key)
            if v is not None and str(v).strip() not in ('', '-', '—', 'N/A', 'None'):
                return str(v).strip()
        # Hockey skater points are goals plus assists. Only calculate when
        # neither published points field contains a usable value.
        if 'P' in keys or 'PTS' in keys:
            try:
                goals=stat('G'); assists=stat('A')
                if goals!='—' and assists!='—':
                    return str(int(goals.replace(',',''))+int(assists.replace(',','')))
            except (ValueError, TypeError):
                pass
        return '—'
    identity={'PLAYER','NAME','GAMERTAG','TEAM','POS','POSITION'}
    regular={'GP','G','A','P','PTS','SH','S%','+/-','PIM','HIT','HITS','BLK','GWG','PPG','SHG'}
    goalie={'SA','SV','SV%','GA','GAA','SO','DSV','BRK SA','BRK SV','BRK SV%','PS SA','PS SV','PS SV%','SO PER'}
    all_items=[(str(k),str(v)) for k,v in record.items()
               if str(k).upper() not in identity and v is not None and str(v).strip()]
    ea_items=[(str(k).replace('_',' ').upper(),str(v)) for k,v in (ea_summary or {}).items()
              if k!='name' and v is not None and not isinstance(v,(dict,list,tuple))]
    groups={
        'overview':('REGULAR STATS',[(k,v) for k,v in all_items if k in regular]),
        'offense':('OFFENSE',[(k,v) for k,v in all_items if k in ADVANCED_SECTIONS['offense'][1]]),
        'defense':('DEFENSE',[(k,v) for k,v in all_items if k in ADVANCED_SECTIONS['defense'][1]]),
        'goalie':('GOALTENDING',[(k,v) for k,v in all_items if k in goalie]),
        'all':('ADVANCED STATS',[(k,v) for k,v in all_items if k not in regular and k not in goalie]),
        'ea':('EA SPORTS',ea_items),
    }
    title,items=groups.get(section,groups['overview'])
    # Keep the regular stats grid consistent with the headline points tile.
    if section in ('overview','offense'):
        points=stat('P','PTS')
        if points!='—':
            items=[(k,points if k in ('P','PTS') else v) for k,v in items]
            if not any(k in ('P','PTS') for k,v in items):
                items.append(('P',points))
    page=max(0,int(page))
    pages=max(1,(len(items)+3)//4)
    page=min(page,pages-1)
    shown=items[page*4:(page+1)*4]
    # High-contrast black card with large, bold mobile-readable typography.
    rect(0,0,900,140,'#10151e',12)
    rect(19,18,166,52,'#1769d2',12)
    label(33,23,'PLAYCHL',23,white,True)
    label(22,59,stat('PLAYER','NAME','GAMERTAG'),54,white,True,690)
    label(25,117,stat('TEAM'),22,'#6ac5ff',True,680)
    rect(757,17,883,130,'#192d48',13)
    label(775,27,'GAMES',21,white,True)
    label(776,61,stat('GP'),54,white,True,103)
    if section=='goalie':
        featured=[('GAMES',stat('GP')),('SAVES',stat('SV')),('SAVE %',stat('SV%')),
                  ('GAA',stat('GAA')),('SHUTOUTS',stat('SO')),('GOALS AGAINST',stat('GA'))]
    elif section=='ea':
        featured=[(k,v) for k,v in ea_items[:6]]
    else:
        featured=[('GAMES',stat('GP')),('GOALS',stat('G')),('ASSISTS',stat('A')),
                  ('POINTS',stat('P','PTS')),('SHOTS',stat('SH')),('HITS',stat('HIT','HITS'))]
    tile_colors=['#143c5b','#164c43','#3d285d','#523622','#173e51','#45304e']
    for i,(k,v) in enumerate(featured[:6]):
        col=i%3; row=i//3
        x=2+col*300; y=145+row*98
        rect(x,y,x+296,y+94,tile_colors[i],11)
        label(x+13,y+7,k,24,white,True,265)
        label(x+13,y+32,v,52,white,True,265)
    rect(0,345,900,540,'#101820',12)
    rect(17,354,28,380,'#2c9dff',4)
    label(39,351,title,32,white,True,650)
    label(770,357,f'{page+1} / {pages}',24,'#66c5ff',True)
    if not shown:
        label(26,438,'No verified stats available',31,white,True)
    for i,(key,val) in enumerate(shown):
        col=i%2; row=i//2
        x=19+col*440; y=393+row*68
        rect(x,y,x+423,y+62,('#1b2c40' if col==0 else '#243044'),10)
        label(x+12,y+5,key,22,white,True,394)
        label(x+12,y+27,val,36,white,True,395)
    label(17,536,'EA PRIVATE MATCHES' if section=='ea' else 'PLAYCHL LEAGUE STATS',14,'#6ac5ff',True)
    out=io.BytesIO()
    im.save(out,format='PNG',optimize=True)
    out.seek(0)
    return out

async def chel_card_payload(record, section='overview', ea_summary=None, page=0):
    png = await asyncio.to_thread(chel_card_bytes, record, section, ea_summary, page)
    # Native file attachment: avoid the additional embed frame and preview padding.
    return None, discord.File(png, filename='chel_player_card.png')


_WSH_ROSTER_CACHE={"at":0.0,"records":None}
_WSH_ROSTER_LOCK=asyncio.Lock()

async def washington_roster():
    """Fresh team-profile roster; verified snapshot on temporary source failures."""
    async with _WSH_ROSTER_LOCK:
        now=time.monotonic()
        if _WSH_ROSTER_CACHE["records"] is not None and now-_WSH_ROSTER_CACHE["at"]<300:
            return _WSH_ROSTER_CACHE["records"]
        try:
            async with BROWSER_LOCK:
                async with async_playwright() as p:
                    browser=await p.chromium.launch(headless=True,args=['--disable-dev-shm-usage'])
                    try:
                        entries=await asyncio.wait_for(fetch_playchl_roster(browser),timeout=24)
                    finally:
                        await browser.close()
            _WSH_ROSTER_CACHE.update(at=time.monotonic(),records=entries)
            log.info("Washington LIVE roster dropdown: %d regular, %d TC",
                sum(p["status"]=="Roster" for p in entries),
                sum(p["status"]=="TC" for p in entries))
            return entries
        except Exception as exc:
            log.warning("Live Washington roster unavailable, using dated snapshot: %s",exc)
            entries=last_verified_roster()
            _WSH_ROSTER_CACHE.update(at=time.monotonic(),records=entries)
            return entries

def cached_roster_for_dropdown():
    """Menu opens without waiting for the team website; fallback is clearly dated."""
    return _WSH_ROSTER_CACHE["records"] or last_verified_roster()


def roster_player_embed(player):
    """Do not invent Advanced statistics for a TC or untracked roster player."""
    name=player["name"]
    is_tc=player["status"]=="TC"
    embed=discord.Embed(
        title=f"🏒 {name} — Washington Capitals",
        description=("**Status: Training Camp (TC)**\n"
                     "This player is listed under TC PLAYERS on PlayCHL."
                     if is_tc else "**Status: Washington Capitals roster**"),
        color=discord.Color.from_rgb(194,32,68),
        url=TEAM_PROFILE)
    if player.get("position"):
        embed.add_field(name="Position",value=player["position"])
    if player.get("stats"):
        labels={"GP":"Games","G":"Goals","A":"Assists","PTS":"Points",
                "SH":"Shots","HIT":"Hits"}
        values=[f"**{labels.get(k,k)}** {v}" for k,v in player["stats"].items()]
        embed.add_field(name="PlayCHL roster statistics",
                        value="\n".join(values)[:1024],inline=False)
    embed.add_field(name="Advanced stats",
                    value="No matching published PlayCHL Advanced row was found for this player. "
                          "Roster membership does not imply recorded advanced statistics.",
                    inline=False)
    source = "Last verified PlayCHL roster (Nov 15, 2026)" if player.get("snapshot") else "PlayCHL team profile"
    embed.set_footer(text=source + " · TC players included")
    return embed

class CapitalsRosterView(discord.ui.View):
    PAGE_SIZE=25

    def __init__(self,owner_id,players,page=0):
        super().__init__(timeout=300)
        self.owner_id=owner_id
        self.players=players
        self.max_page=max(0,(len(players)-1)//self.PAGE_SIZE)
        self.page=max(0,min(page,self.max_page))
        start=self.page*self.PAGE_SIZE
        options=[]
        for i in range(start,min(start+self.PAGE_SIZE,len(players))):
            p=players[i]
            description=("TC • Training Camp" if p["status"]=="TC"
                         else "Roster • "+("GP "+p["stats"]["GP"] if p["stats"].get("GP") else "listed"))
            options.append(discord.SelectOption(
                label=p["name"][:100],description=description[:100],value=str(i)))
        select=discord.ui.Select(placeholder="Choose a Capitals roster or TC player",
            options=options,min_values=1,max_values=1)
        select.callback=self.select_player
        self.add_item(select)
        if self.max_page:
            previous=discord.ui.Button(label="Previous 25",style=discord.ButtonStyle.secondary,
                                        disabled=self.page==0)
            upcoming=discord.ui.Button(label="Next 25",style=discord.ButtonStyle.secondary,
                                        disabled=self.page>=self.max_page)
            previous.callback=self.previous_page
            upcoming.callback=self.next_page
            self.add_item(previous)
            self.add_item(upcoming)

    @property
    def summary(self):
        regular=sum(p["status"]=="Roster" for p in self.players)
        tc=sum(p["status"]=="TC" for p in self.players)
        dated=any(p.get("snapshot") for p in self.players)
        source=("Last verified roster (Nov 15, 2026)" if dated
                else "Current PlayCHL roster")
        refresh_hint = "\nMissing someone? Tap **Refresh live roster**." if dated else ""
        return (f"**Washington Capitals Player Picker** • {regular} roster players + {tc} TC players\n"
                f"**Source:** {source}\n"
                f"Page {self.page+1}/{self.max_page+1} — select a player below to "
                "post their available statistics in this channel." + refresh_hint)

    @discord.ui.button(label="Refresh live roster",style=discord.ButtonStyle.primary,row=2)
    async def refresh_roster(self,interaction:discord.Interaction,button:discord.ui.Button):
        if not await self.check_owner(interaction):return
        await interaction.response.defer()
        _WSH_ROSTER_CACHE["at"]=0.0
        entries=await washington_roster()
        refreshed=CapitalsRosterView(self.owner_id,entries,page=0)
        await interaction.message.edit(content=refreshed.summary,view=refreshed)

    async def check_owner(self,interaction):
        if interaction.user.id!=self.owner_id:
            await interaction.response.send_message(
                "Run /advance to open your own roster menu.",ephemeral=True)
            return False
        return True

    async def previous_page(self,interaction):
        if not await self.check_owner(interaction):return
        new=CapitalsRosterView(self.owner_id,self.players,self.page-1)
        await interaction.response.edit_message(content=new.summary,view=new)

    async def next_page(self,interaction):
        if not await self.check_owner(interaction):return
        new=CapitalsRosterView(self.owner_id,self.players,self.page+1)
        await interaction.response.edit_message(content=new.summary,view=new)

    async def select_player(self,interaction):
        if not await self.check_owner(interaction):return
        selection=interaction.data["values"][0]
        idx=int(selection)
        if idx<0 or idx>=len(self.players):
            return await interaction.response.send_message("Invalid roster selection.",ephemeral=True)
        selected=self.players[idx]
        await interaction.response.defer(thinking=True)
        await send_selected_capital_player(interaction,selected)


async def send_selected_capital_player(interaction,selected):
    """Posts the selected player card, whether selected before or after /advance."""
    try:
        allrows=await expanded_stats("Advanced")
        matching=[record for record in allrows
                  if value(record,"PLAYER","NAME","GAMERTAG").casefold()==selected["name"].casefold()
                  and match_team(value(record,"TEAM"),"WSH")]
        if matching:
            # The published Advanced table can contain multiple rows for one
            # gamertag (for example position splits). Never treat this as no stats.
            # Select the most informative published row without summing overlapping
            # season totals or attaching another player's data.
            unique={}
            for candidate in matching:
                signature=tuple(sorted((str(k),str(v)) for k,v in candidate.items()))
                unique.setdefault(signature,candidate)
            candidates=list(unique.values())
            def completeness(row):
                identity={'PLAYER','NAME','GAMERTAG','TEAM','POS','POSITION'}
                populated=[(str(k).upper(),str(v).strip()) for k,v in row.items()
                           if str(k).upper() not in identity
                           and str(v).strip() not in ('','-','N/A','None')]
                gp=next((float(v.replace(',','')) for k,v in populated
                         if k=='GP' and re.fullmatch(r'\d+(?:\.\d+)?',v.replace(',',''))),0)
                return (gp,len(populated))
            record=max(candidates,key=completeness)
            if len(candidates)>1:
                log.warning("Multiple Advanced rows for %s (%d unique); displaying highest-GP, most-complete published row without summing overlapping stats",
                            selected["name"],len(candidates))
            ea_history=await optional_ea_history()
            ea=ea_for_record(record,ea_history)
            embed,graphic=await chel_card_payload(record,ea_summary=ea)
            await interaction.followup.send(
                file=graphic,
                view=AdvancedStatsView(record,interaction.user.id,ea_summary=ea),
                allowed_mentions=discord.AllowedMentions.none())
            return
    except Exception as exc:
        log.warning("Advanced lookup unavailable for Washington roster player %s: %s",
                    selected["name"],exc)
    await interaction.followup.send(embed=roster_player_embed(selected),
                                    allowed_mentions=discord.AllowedMentions.none())

class AdvancedStatsView(discord.ui.View):
    def __init__(self, record, owner_id, ea_summary=None):
        super().__init__(timeout=300)
        self.record = record
        self.owner_id = owner_id
        self.ea_summary = ea_summary
        self.section = 'overview'
        self.page = 0

    @discord.ui.select(
        placeholder='Choose a statistics category…',
        options=[
            discord.SelectOption(label='Overview', value='overview', emoji='📊'),
            discord.SelectOption(label='Offense', value='offense', emoji='🏒'),
            discord.SelectOption(label='Defense', value='defense', emoji='🛡️'),
            discord.SelectOption(label='Goaltending', value='goalie', emoji='🥅'),
            discord.SelectOption(label='Advanced Stats', value='all', emoji='📋'),
            discord.SelectOption(label='EA Sports', value='ea', emoji='🎮'),
        ],
    )
    async def category_selected(self, interaction: discord.Interaction, select: discord.ui.Select):
        if interaction.user.id != self.owner_id:
            return await interaction.response.send_message(
                'Run /advance yourself to browse statistics.', ephemeral=True)
        await interaction.response.defer()
        self.section = select.values[0]
        self.page = 0
        embed, graphic = await chel_card_payload(self.record, self.section, self.ea_summary, self.page)
        await interaction.message.edit(embed=None, attachments=[graphic], view=self)

    @discord.ui.button(label='Previous stats', style=discord.ButtonStyle.secondary, row=1)
    async def previous_stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            return await interaction.response.send_message('Run /advance to browse stats.', ephemeral=True)
        self.page = max(0, self.page-1)
        await interaction.response.defer()
        embed, graphic = await chel_card_payload(self.record, self.section, self.ea_summary, self.page)
        await interaction.message.edit(embed=None, attachments=[graphic], view=self)

    @discord.ui.button(label='Next stats', style=discord.ButtonStyle.primary, row=1)
    async def next_stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            return await interaction.response.send_message('Run /advance to browse stats.', ephemeral=True)
        self.page += 1
        await interaction.response.defer()
        embed, graphic = await chel_card_payload(self.record, self.section, self.ea_summary, self.page)
        await interaction.message.edit(embed=None, attachments=[graphic], view=self)


async def autocomplete_capital_players(interaction: discord.Interaction,current:str):
    return [
        app_commands.Choice(name=(p["name"]+(" (TC)" if p["status"]=="TC" else ""))[:100],
                            value=p["name"][:100])
        for p in cached_roster_for_dropdown()
        if current.casefold() in p["name"].casefold()
    ][:25]

# Shared handler for the single canonical /advance slash command.
# Do not register /advanced as a separate Discord command.
async def advanced_command(interaction: discord.Interaction, player: str = '', team: str = ''):
    await interaction.response.defer(thinking=True)
    if not player.strip() and team.strip().casefold() in ("","wsh","washington","washington capitals"):
        entries=cached_roster_for_dropdown()
        panel=CapitalsRosterView(interaction.user.id,entries)
        log.info("Showing /advance player selector: %d options incl. TC; snapshot=%s",
                 len(entries),any(x.get("snapshot") for x in entries))
        return await interaction.followup.send(
            panel.summary,view=panel,
            allowed_mentions=discord.AllowedMentions.none())
    if player.strip() and team.strip().casefold() in ("","wsh","washington","washington capitals"):
        listed=[p for p in cached_roster_for_dropdown()
                if p["name"].casefold()==player.strip().casefold()]
        if len(listed)==1 and listed[0]["status"]=="TC":
            return await interaction.followup.send(
                embed=roster_player_embed(listed[0]),
                allowed_mentions=discord.AllowedMentions.none())
    try:
        rows = await expanded_stats('Advanced')
        if player:
            rows = [r for r in rows if player.casefold() in value(r, 'PLAYER', 'NAME', 'GAMERTAG').casefold()]
        if team:
            code = resolve_team(team)
            rows = [r for r in rows if match_team(value(r, 'TEAM'), code)]
        if not rows:
            return await interaction.followup.send(
                'No matching advanced statistics in the readable table.', ephemeral=True)
        # Pull the EA supplement once; never let it alter league season data.
        ea_history=await optional_ea_history()
        for record in rows[:5]:
            ea=ea_for_record(record,ea_history)
            embed, graphic = await chel_card_payload(record,ea_summary=ea)
            await interaction.followup.send(
                file=graphic,
                view=AdvancedStatsView(record, interaction.user.id, ea_summary=ea),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        if len(rows) > 5:
            await interaction.followup.send(
                f'Showing 5 of {len(rows)} players. Use `/advance player:` to narrow the results.',
                ephemeral=True)
    except Exception as exc:
        log.exception('Advanced statistics failed')
        await interaction.followup.send(f'Unable to read advanced stats: {exc}', ephemeral=True)

# Use native Discord choices instead of an asynchronous autocomplete callback.
# Android sometimes continually shows the autocomplete popup in a loading state.
# The 2026-11-15 verified roster has 23 entries (18 regular + 5 TC), within
# Discord's native limit of 25. For any new roster entries beyond this
# snapshot, leave player blank and use the in-message live roster picker.
_ADVANCE_PLAYER_CHOICES=[
    app_commands.Choice(
        name=(p["name"]+(" (TC)" if p["status"]=="TC" else ""))[:100],
        value=p["name"])
    for p in last_verified_roster()
]

@bot.tree.command(name='advance',description='Choose Capitals roster or TC players and view their Advanced stats')
@app_commands.describe(player='Optional: pick from verified roster; blank opens live roster menu',
                       team='Optional team abbreviation for league Advanced stats (default WSH)')
@app_commands.choices(player=_ADVANCE_PLAYER_CHOICES)
async def advance_alias_command(interaction: discord.Interaction,
                                player: app_commands.Choice[str] | None = None,
                                team: str = ''):
    chosen=player.value if player is not None else ''
    if team.strip() and team.strip().casefold() not in ('wsh','washington','washington capitals'):
        return await advanced_command(interaction,chosen,team)
    entries=cached_roster_for_dropdown()
    if chosen:
        matching=[p for p in entries if p['name'].casefold()==chosen.casefold()]
        if len(matching)==1:
            await interaction.response.defer(thinking=True)
            await send_selected_capital_player(interaction,matching[0])
            return
        # A roster may have changed since the last verified choices were
        # deployed: report clearly instead of silently selecting another name.
        return await interaction.response.send_message(
            "That player is not on the currently loaded Washington roster. "
            "Run /advance without choosing a player to open the full live roster menu.",
            ephemeral=True)
    panel=CapitalsRosterView(interaction.user.id,entries)
    log.info("Showing /advance stable roster dropdown: %d options, %d TC",
             len(entries),sum(p['status']=='TC' for p in entries))
    await interaction.response.send_message(
        panel.summary,view=panel,
        allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name='statsplus', description='Read CHL Stats+ for all teams or a selected player/team')
@app_commands.describe(player='Optional player name', team='Optional team abbreviation, e.g. WSH')
async def statsplus_command(interaction: discord.Interaction, player: str = '', team: str = ''):
    await interaction.response.defer(thinking=True)
    try:
        rows = await expanded_stats('Stats+')
        if player:
            rows = [r for r in rows if player.casefold() in value(r, 'PLAYER', 'NAME', 'GAMERTAG').casefold()]
        if team:
            code = resolve_team(team)
            rows = [r for r in rows if match_team(value(r, 'TEAM'), code)]
        if not rows:
            return await interaction.followup.send('No matching Stats+ rows in the readable table.', ephemeral=True)
        output=expanded_lines(rows, 'CHL STATS+')
        if player:
            ea_history=await optional_ea_history()
            for record in rows[:5]:
                ea=ea_for_record(record,ea_history)
                if ea:output.extend('EA SUPPLEMENT — '+line for line in ea_summary_lines(ea))
        await reply(interaction, output)
    except Exception as exc:
        log.exception('Stats+ failed')
        await interaction.followup.send(f'Unable to read Stats+: {exc}', ephemeral=True)

async def award_tables():
    """Read the seven award ranking cards shown on the public Awards Race page."""
    async with BROWSER_LOCK:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--disable-dev-shm-usage'])
            try:
                page = await browser.new_page()
                response = await page.goto(BASE + '/awards', wait_until='domcontentloaded', timeout=45000)
                if not response or response.status >= 400:
                    raise RuntimeError('PlayCHL awards page did not load')
                await page.locator('div.divide-y.divide-zinc-800').first.wait_for(timeout=20000)
                data = await page.evaluate(r"""() => {
                  const categories = [
                    ['MOST VALUABLE PLAYER','Hart Trophy'],
                    ['TOP SCORER','Art Ross Trophy'],
                    ['TOP GOAL SCORER','Maurice Richard Trophy'],
                    ['TOP PLAYMAKER','Most Assists'],
                    ['BEST DEFENSEMAN','Norris Trophy'],
                    ['BEST DEFENSIVE FORWARD','Selke Trophy'],
                    ['BEST GOALTENDER','Vezina Trophy']
                  ];
                  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
                  const result = [];
                  const lists = [...document.querySelectorAll('div.divide-y.divide-zinc-800')];
                  for (let i = 0; i < lists.length; i++) {
                    const list = lists[i];
                    const parent = list.parentElement;
                    const heading = clean(parent?.firstElementChild?.textContent).toUpperCase();
                    let award = categories.find(c => heading.includes(c[0]));
                    // PlayCHL shows these seven cards in the same order as the page.
                    // Fall back to card order when header markup changes.
                    if (!award) award = categories[i];
                    if (!award) continue;
                    const rows = [...list.children];
                    for (let j = 0; j < rows.length; j++) {
                      const row = rows[j];
                      const detail = row.querySelector('div.min-w-0.flex-1');
                      let lines = (detail?.innerText || '').split(/\n/).map(clean).filter(Boolean);
                      // Fallback: read text nodes within the player information container.
                      if (lines.length < 2 && detail) {
                        lines = [...detail.querySelectorAll('div,span,p')]
                          .filter(el => !el.querySelector('div,span,p'))
                          .map(el => clean(el.textContent)).filter(Boolean);
                      }
                      // Final fallback: whole row text has rank, name, team, score.
                      if (lines.length < 2) {
                        const rowLines = (row.innerText || '').split(/\n/).map(clean).filter(Boolean);
                        lines = rowLines.filter(t => !/^\d+$/.test(t) && !/^\d+(?:\.\d+)?%?$/.test(t));
                      }
                      const score = clean(row.querySelector('span.tabular-nums')?.textContent) ||
                        clean(row.querySelector('[class*="tabular-nums"]')?.textContent) ||
                        clean((row.innerText || '').split(/\n/).map(clean).filter(Boolean).at(-1));
                      const rank = clean(row.querySelector('span.w-5')?.textContent) || String(j+1);
                      if (lines.length < 2 || !score) continue;
                      result.push({CATEGORY:award[0],TROPHY:award[1],RANK:rank,
                                   PLAYER:lines[0],TEAM:lines[1],SCORE:score});
                    }
                  }
                  return result;
                }""")
                if not data:
                    # Diagnostic counts help distinguish markup changes from an empty page.
                    diagnostic = await page.evaluate("""() => ({
                      lists: document.querySelectorAll('div.divide-y.divide-zinc-800').length,
                      rows: document.querySelectorAll('div.divide-y.divide-zinc-800 > div').length,
                      headings: document.body.innerText.slice(0, 350)
                    })""")
                    log.error('Awards extraction diagnostics: %s', diagnostic)
                    raise RuntimeError('Awards cards found but no ranked players extracted; check Railway logs')
                log.info('Read %s awards entries', len(data))
                return data
            finally:
                await browser.close()

def award_lines(rows, heading):
    lines = [heading]
    current = None
    for r in rows:
        key = (r['CATEGORY'], r['TROPHY'])
        if key != current:
            lines.append('')
            lines.append(f"{r['CATEGORY']} — {r['TROPHY']}")
            current = key
        lines.append(f"#{r['RANK']} {r['PLAYER']} ({r['TEAM']}) — {r['SCORE']}")
    return lines

def award_card_groups(rows):
    """One trophy per group; never mix award categories on an image."""
    grouped={}
    for row in rows:
        key=(row['CATEGORY'],row['TROPHY'])
        grouped.setdefault(key,[]).append(row)
    return grouped

async def send_award_cards(destination,rows):
    """Post each trophy as its own colorful image card, paging long lists."""
    for (category,trophy),candidates in award_card_groups(rows).items():
        title=f'{trophy} | {category}'
        lines=[f"#{r['RANK']}  {r['PLAYER']}  ({r['TEAM']})  —  {r['SCORE']}"
               for r in candidates]
        total=max(1,(len(lines)+5)//6)
        for page in range(total):
            graphic=await asyncio.to_thread(
                stat_report_card_bytes,title,lines[page*6:(page+1)*6],page+1,total)
            await destination.send(
                file=discord.File(graphic,filename=f'award_{page+1}.png'),
                allowed_mentions=discord.AllowedMentions.none())

@bot.tree.command(name='awards', description='Show published CHL awards race data')
@app_commands.describe(trophy='Choose an award from the dropdown', team='Optional team abbreviation, e.g. WSH')
@app_commands.choices(trophy=[
    app_commands.Choice(name='All awards', value='all'),
    app_commands.Choice(name='Hart Trophy - MVP', value='MOST VALUABLE PLAYER'),
    app_commands.Choice(name='Art Ross Trophy - Top Scorer', value='TOP SCORER'),
    app_commands.Choice(name='Maurice Richard - Top Goal Scorer', value='TOP GOAL SCORER'),
    app_commands.Choice(name='Most Assists - Top Playmaker', value='TOP PLAYMAKER'),
    app_commands.Choice(name='Norris Trophy - Best Defenseman', value='BEST DEFENSEMAN'),
    app_commands.Choice(name='Selke Trophy - Best Defensive Forward', value='BEST DEFENSIVE FORWARD'),
    app_commands.Choice(name='Vezina Trophy - Best Goaltender', value='BEST GOALTENDER'),
])
async def awards_command(interaction: discord.Interaction, trophy: app_commands.Choice[str] = None, team: str = ''):
    await interaction.response.defer(thinking=True)
    try:
        rows = await award_tables()
        if trophy and trophy.value != 'all':
            rows = [r for r in rows if r['CATEGORY'].casefold() == trophy.value.casefold()]
        if team:
            code = resolve_team(team)
            rows = [r for r in rows if match_team(r['TEAM'], code)]
        if not rows:
            return await interaction.followup.send('No matching award candidates found in the readable tables.', ephemeral=True)
        await send_award_cards(interaction.followup, rows)
    except Exception as exc:
        log.exception('Awards race failed')
        await interaction.followup.send(f'Unable to read awards race: {exc}', ephemeral=True)

last_awards_date = None
@tasks.loop(minutes=30)
async def daily_awards():
    global last_awards_date
    now = datetime.now(EASTERN)
    if now.hour < 9 or not CHANNEL_ID or last_awards_date == now.date():
        return
    try:
        rows = await award_tables()
        channel = bot.get_channel(CHANNEL_ID) or await bot.fetch_channel(CHANNEL_ID)
        await send_award_cards(channel, rows)
        last_awards_date = now.date()
    except Exception:
        log.exception('Daily awards unavailable; will retry in 30 minutes')

@daily_awards.before_loop
async def before_daily_awards():
    await bot.wait_until_ready()


# EA NHL club-private match API: supplemental source only. PlayCHL league
# standings and league season statistics remain authoritative for this bot.
@bot.tree.command(name='ea_recent',description='Recent EA NHL private club matches for Capitals club 1940')
@app_commands.describe(limit='Number of EA matches to display (1–10)')
async def ea_recent_command(interaction:discord.Interaction,limit:app_commands.Range[int,1,10]=5):
    await interaction.response.defer(thinking=True)
    try:
        matches=await ea_fetch_matches()
        await reply(interaction,ea_recent_lines(matches,limit))
    except Exception as exc:
        log.warning("EA supplemental private-match history unavailable: %s",exc)
        await interaction.followup.send(
            "EA private-match history is currently unavailable. "
            "Your PlayCHL league stats remain available. "
            f"Source: {ea_endpoint()}",
            ephemeral=True)

@bot.tree.command(name='ea_player',description='EA private club match player stats (separate from CHL season totals)')
@app_commands.describe(name='Player gamertag or part of it')
async def ea_player_command(interaction:discord.Interaction,name:str):
    await interaction.response.defer(thinking=True)
    try:
        matches=await ea_fetch_matches()
        await reply(interaction,ea_player_lines(matches,name))
    except ValueError as exc:
        await interaction.followup.send(str(exc),ephemeral=True)
    except Exception as exc:
        log.warning("EA player match source unavailable: %s",exc)
        await interaction.followup.send(
            "EA private-match player data is temporarily unavailable. "
            "Use /player for published PlayCHL league totals.",ephemeral=True)

@bot.tree.command(name='ea_rankings',description='Rank Capitals players in EA private matches, separately from CHL standings')
@app_commands.describe(metric='Verified EA private-match statistic to rank')
@app_commands.choices(metric=[
    app_commands.Choice(name='Points (G+A)',value='points'),
    app_commands.Choice(name='Goals',value='goals'),
    app_commands.Choice(name='Assists',value='assists'),
    app_commands.Choice(name='Shots',value='shots'),
    app_commands.Choice(name='Goalie saves',value='saves'),
])
async def ea_rankings_command(interaction:discord.Interaction,metric:app_commands.Choice[str]):
    await interaction.response.defer(thinking=True)
    try:
        matches=await ea_fetch_matches()
        await reply(interaction,ea_ranking_lines(matches,metric.value))
    except Exception as exc:
        log.warning('EA rankings unavailable: %s',exc)
        await interaction.followup.send('EA private-match rankings are unavailable; PlayCHL league rankings are unchanged.',ephemeral=True)


# Interactive source and game selection. Discord permits at most 25 choices.
# Game objects stay server-side; users select an index instead of typing IDs.
class StatMenuBase(discord.ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=300)
        self.owner_id=owner_id

    async def allowed(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Run /stats_menu yourself to choose a data source and game.",ephemeral=True)
            return False
        return True

def ea_game_choices(matches):
    choices=[]
    for index,match in enumerate(matches[:25]):
        when=(datetime.fromtimestamp(match['timestamp'],EASTERN).strftime('%b %d %Y')
              if match.get('timestamp') else 'Date unknown')
        score=(f"{match['own_goals']}-{match['opponent_goals']}"
               if match['own_goals'] is not None and match['opponent_goals'] is not None else "Score N/A")
        opponent=match.get('opponent','Unknown opponent')
        choices.append(discord.SelectOption(
            label=(f"{when} | vs {opponent}")[:100],
            description=(f"Capitals {score} | EA private | {match['id']}")[:100],
            value=str(index)))
    return choices

def playchl_game_choices(rows):
    choices=[]
    for index,row in enumerate(rows[:25]):
        date_text=first_key(row,'DATE','GAME DATE','DAY','WHEN') or "Date unknown"
        a=first_key(row,'AWAY','AWAY TEAM','VISITOR')
        h=first_key(row,'HOME','HOME TEAM')
        status=first_key(row,'STATUS') or 'Unconfirmed'
        choices.append(discord.SelectOption(
            label=(f"{date_text} | {a} vs {h}")[:100],
            description=(f"PlayCHL | {status} | {first_key(row,'TIME')}")[:100],
            value=str(index)))
    return choices

class EASelectView(StatMenuBase):
    def __init__(self,owner_id,matches):
        super().__init__(owner_id)
        self.matches=matches[:25]
        if self.matches:
            selector=discord.ui.Select(
                placeholder="Choose an EA match (no ID needed)",
                min_values=1,max_values=1,
                options=ea_game_choices(self.matches))
            selector.callback=self.select_game
            self.add_item(selector)

    async def select_game(self,interaction):
        if not await self.allowed(interaction):return
        match=self.matches[int(interaction.data["values"][0])]
        await interaction.response.defer(thinking=True)
        lines=ea_game_report_lines(self.matches,match["id"])
        await send_stat_report_cards(interaction,lines,title='EA GAME REPORT')

class PlayCHLSelectView(StatMenuBase):
    def __init__(self,owner_id,rows):
        super().__init__(owner_id)
        self.rows=rows[:25]
        if self.rows:
            selector=discord.ui.Select(
                placeholder="Choose a PlayCHL game (no ID needed)",
                min_values=1,max_values=1,
                options=playchl_game_choices(self.rows))
            selector.callback=self.select_game
            self.add_item(selector)

    async def select_game(self,interaction):
        if not await self.allowed(interaction):return
        row=self.rows[int(interaction.data["values"][0])]
        await interaction.response.defer(thinking=True)
        # Post real box-score fields to the Discord channel. No outbound
        # website navigation required and no fabricated fallback statistics.
        try:
            async with BROWSER_LOCK:
                async with async_playwright() as p:
                    browser=await p.chromium.launch(headless=True,args=['--disable-dev-shm-usage'])
                    try:
                        detail=await asyncio.wait_for(
                            fetch_game_detail(browser,row),timeout=65)
                    finally:
                        await browser.close()
            report=playchl_game_lines(row,detail)
        except Exception as exc:
            log.warning("PlayCHL game detail extraction unavailable: %s",exc)
            report=playchl_fallback_lines(row)
        await send_stat_report_cards(interaction,report,title='PLAYCHL GAME REPORT')

class StatSourceView(StatMenuBase):
    def __init__(self,owner_id):
        super().__init__(owner_id)
        selector=discord.ui.Select(
            placeholder="Step 1: Choose the statistics source",
            options=[
                discord.SelectOption(
                    label="EA Sports NHL — club-private matches",value="ea",
                    description="Club 1940: match scores and EA player statistics"),
                discord.SelectOption(
                    label="PlayCHL — league games",value="playchl",
                    description="Official PlayCHL game statistics posted here")
            ])
        selector.callback=self.select_source
        self.add_item(selector)

    async def select_source(self,interaction):
        if not await self.allowed(interaction):return
        source=interaction.data["values"][0]
        await interaction.response.defer()
        try:
            if source=="ea":
                games=await asyncio.wait_for(ea_fetch_matches(),timeout=28)
                if not games:
                    await interaction.message.edit(
                        content="**EA NHL (club 1940):** No private matches are available right now.",
                        view=StatSourceView(self.owner_id))
                else:
                    await interaction.message.edit(
                        content=(f"**Source: EA NHL private matches** • Showing {min(25,len(games))} most recent.\n"
                                 "Step 2: Select a matchup below for its verified score and player box score.\n"
                                 "Private matches are **not** PlayCHL league standings."),
                        view=EASelectView(self.owner_id,games))
            else:
                rows=await asyncio.wait_for(schedule_rows(),timeout=70)
                wsh=[r for r in rows if
                     match_team(first_key(r,'AWAY','AWAY TEAM','VISITOR'),'WSH')
                     or match_team(first_key(r,'HOME','HOME TEAM'),'WSH')]
                wsh.sort(key=lambda r:game_date(r) or date.min,reverse=True)
                if not wsh:
                    await interaction.message.edit(
                        content="No Washington games found in the published PlayCHL schedule.",
                        view=StatSourceView(self.owner_id))
                else:
                    await interaction.message.edit(
                        content=(f"**Source: PlayCHL official game listings** • {min(25,len(wsh))} recent Washington games.\n"
                                 "Step 2: Select a matchup to post its PlayCHL game statistics directly here.\n"
                                 "PlayCHL league totals remain separate from EA private matches."),
                        view=PlayCHLSelectView(self.owner_id,wsh))
        except Exception as exc:
            log.warning("Stat source selector failed for %s: %s",source,exc)
            await interaction.message.edit(
                content=(f"Unable to load {source.upper()} right now. "
                         "The other source and your existing commands are unaffected."),
                view=StatSourceView(self.owner_id))

@bot.tree.command(name='stats_menu',description='Choose PlayCHL or EA data and select a game without typing an ID')
async def stats_menu_command(interaction:discord.Interaction):
    await interaction.response.send_message(
        "**CHL Statistics & Game Browser**\n"
        "Choose a source below, then select a game from the next dropdown.\n"
        "EA club-private matches and official PlayCHL results are displayed separately.",
        view=StatSourceView(interaction.user.id),
        allowed_mentions=discord.AllowedMentions.none())

@bot.tree.command(name='ea_game',description='Detailed EA private-match game report by EA match ID')
@app_commands.describe(match_id='Optional: exact EA match ID; leave blank for a game dropdown')
async def ea_game_command(interaction:discord.Interaction,match_id:str=''):
    await interaction.response.defer(thinking=True)
    try:
        matches=await ea_fetch_matches()
        if match_id.strip():
            await reply(interaction,ea_game_report_lines(matches,match_id))
        elif matches:
            await interaction.followup.send(
                "**EA game reports** — select a game below; no ID required.",
                view=EASelectView(interaction.user.id,matches),
                allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.followup.send("EA has no private matches available for club 1940.")
    except Exception as exc:
        log.warning('EA match report unavailable: %s',exc)
        await interaction.followup.send('EA game history is unavailable; PlayCHL reports are unaffected.',ephemeral=True)

if __name__=='__main__':
    if not TOKEN: raise SystemExit('Set DISCORD_TOKEN in .env before running')
    bot.run(TOKEN)
