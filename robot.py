"""Robot de la Machine à tendances. Tourne chaque matin sur GitHub, sans clé et sans Claude.
1. Compte combien la presse parle de chaque piste (GDELT, base ouverte).
2. Cherche dans les Substacks de niche les pièces dont la grande presse ne parle pas encore.
3. Relève les annonces d'occasion sur eBay, si les clés EBAY_ID et EBAY_SECRET sont dans les secrets du dépôt.
Écrit tout dans donnees.json, que le site lit."""
import base64, collections, datetime as dt, html, json, os, re, statistics, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

ICI = os.path.dirname(os.path.abspath(__file__))
SORTIE = os.path.join(ICI, 'donnees.json')
BUDGET = 30 * 60     # secondes de questions à la presse par passage ; le reste attend le lendemain
VALIDE = 6           # une mesure est refaite au bout de 6 jours
PAUSE = 6            # GDELT demande au plus une question toutes les 5 secondes
MAX_CANDIDATS = 30   # pièces nouvelles vérifiées dans la presse à chaque passage
JOURS_NICHE = 120

GRANDS = set('''vogue.com vogue.co.uk elle.com elle.fr marieclaire.com marieclaire.co.uk whowhatwear.com whowhatwear.co.uk
harpersbazaar.com instyle.com cosmopolitan.com glamour.com glamourmagazine.co.uk refinery29.com thezoereport.com wmagazine.com
graziadaily.co.uk grazia.co.uk bustle.com theguardian.com nytimes.com hellomagazine.com stylist.co.uk nylon.com thecut.com people.com
independent.co.uk telegraph.co.uk popsugar.com byrdie.com today.com footwearnews.com wwd.com fashionista.com coveteur.com
purewow.com'''.split())

# Noms de pièces : une découverte finit toujours par l'un d'eux
PIECES = set('''shoe boot sneaker loafer flat pump heel sandal mule clog slipper derby oxford moccasin wedge flip-flop
bag tote clutch backpack purse satchel pouch belt scarf hat beanie cap bonnet glove mitten sock tight stocking brooch necklace earring
ring bracelet anklet tie bowtie headband sunglasses watch charm
skirt dress top blouse shirt sweater cardigan knit vest jacket coat trench blazer parka cape pant trouser jean short legging bloomer
jumpsuit bodysuit corset camisole polo hoodie tee gown shawl collar sleeve hem ruffle
print stripe plaid tartan check polka-dot lace velvet satin suede leather denim taffeta organza tweed fringe sequin embroidery crochet'''.split())
VIDES = set('''a an the and or of in on for to with my your our his her their its this that these those some any no every each all both
i you we they it he she is are was were be been am as at by from into over under more most less least very so too just also even still
new old best better good great perfect favorite favourite cute pretty nice cool amazing beautiful gorgeous big small little long short tall
black white red blue brown grey gray beige navy cream simple basic classic regular other another same different only own such many few several
one two three four five first second last next right left real pair pairs vintage designer luxury cheap expensive affordable
women womens woman men mens man girls kids love want need wear wearing buy shop find like get got make made have has had do does can will would
not than then when where what which who how if but because while about out up off down fall winter spring summer season year day today week
matching full high low heavy light warm cozy comfy everyday casual oversized gift sale ebay amazon etsy zara cos nike adidas'''.split())

def page(url, delai=60):
    r = urllib.request.Request(url, headers={'User-Agent': 'machine-a-tendances/1.0 (projet personnel)'})
    with urllib.request.urlopen(r, timeout=delai) as h: return h.read()

# ---------- PRESSE ----------
class Presse:
    def __init__(self): self.echecs = 0; self.dernier = 0; self.debut = time.time()
    def demander(self, termes):
        """Articles des 90 derniers jours, ou None si GDELT ne répond pas."""
        if self.echecs >= 4 or time.time() - self.debut > BUDGET: return None      # panne ou temps écoulé : on n'insiste pas
        q = ' OR '.join(f'"{t}"' for t in termes)
        q = (f'({q})' if len(termes) > 1 else q) + ' (fashion OR style OR trend OR outfit) sourcelang:english'
        url = 'https://api.gdeltproject.org/api/v2/doc/doc?' + urllib.parse.urlencode(
            dict(query=q, mode='artlist', maxrecords=250, timespan='3m', sort='datedesc', format='json'))
        for attente in (0, 30, 90):
            time.sleep(max(attente, PAUSE - (time.time() - self.dernier), 0))
            try:
                brut = page(url).decode('utf-8', 'replace').strip()
                if not brut or brut == '{}': art = []
                elif brut.startswith('{'): art = json.loads(brut, strict=False).get('articles', [])
                else: raise ValueError(brut[:120])     # GDELT répond en texte quand il refuse
                self.echecs = 0; return art
            except Exception as e: print('  presse :', termes[0], '->', str(e)[:120], file=sys.stderr)
            finally: self.dernier = time.time()
        self.echecs += 1; return None

def mesurer(articles, maintenant):
    vus, dates, grands = set(), [], set()
    for a in articles:
        try: d = dt.datetime.strptime(a['seendate'], '%Y%m%dT%H%M%SZ').replace(tzinfo=dt.timezone.utc)
        except (KeyError, ValueError, TypeError): continue
        titre = re.sub(r'\W+', '', str(a.get('title', '')).lower())
        if titre and titre in vus: continue            # même dépêche reprise ailleurs
        vus.add(titre); dates.append((maintenant - d).days)
        dom = re.sub(r'^www\.', '', str(a.get('domain', '')).lower())
        g = next((x for x in GRANDS if dom == x or dom.endswith('.' + x)), None)
        if g: grands.add(g)
    n, avant = sum(j < 30 for j in dates), sum(30 <= j < 60 for j in dates)
    plein = len(articles) >= 250 and dates and max(dates) < 60   # liste coupée : le mois d'avant est incomplet
    if plein: sens, avant = 'partout', None
    elif n + avant < 5: sens = 'silence'
    elif n >= 5 and n >= 1.5 * avant: sens = 'monte'
    elif avant >= 5 and n <= .6 * avant: sens = 'baisse'
    else: sens = 'stable'
    return {'n': n, 'avant': avant, 'grands': len(grands), 'sens': sens}

# ---------- EBAY (accès officiel, Browse API) ----------
def ebay(pistes, suivi, jour):
    ident, secret = os.environ.get('EBAY_ID', '').strip(), os.environ.get('EBAY_SECRET', '').strip()
    if not ident or not secret: return 'pas branché'
    def demander(url, entetes, donnees=None):
        with urllib.request.urlopen(urllib.request.Request(url, data=donnees, headers=entetes), timeout=60) as h: return json.loads(h.read())
    try:
        cle = demander('https://api.ebay.com/identity/v1/oauth2/token',
                       {'Authorization': 'Basic ' + base64.b64encode(f'{ident}:{secret}'.encode()).decode(), 'Content-Type': 'application/x-www-form-urlencoded'},
                       urllib.parse.urlencode({'grant_type': 'client_credentials', 'scope': 'https://api.ebay.com/oauth/api_scope'}).encode())['access_token']
    except Exception as e: print('  ebay : connexion refusée,', type(e).__name__, getattr(e, 'code', ''), file=sys.stderr); return 'connexion refusée'
    ok = 0
    for p in pistes:
        total, prix = 0, []
        try:
            for t in p['termes']:
                # catégorie 11450 : vêtements, chaussures et accessoires
                d = demander('https://api.ebay.com/buy/browse/v1/item_summary/search?' + urllib.parse.urlencode(
                    {'q': t, 'category_ids': '11450', 'filter': 'conditions:{USED}', 'limit': 200}),
                    {'Authorization': 'Bearer ' + cle, 'X-EBAY-C-MARKETPLACE-ID': 'EBAY_US'})
                total += int(d.get('total', 0))
                prix += [float(i['price']['value']) for i in d.get('itemSummaries', []) if i.get('price', {}).get('currency') == 'USD']
                time.sleep(.3)
        except Exception as e: print('  ebay :', p['id'], '->', str(e)[:100], file=sys.stderr); continue
        s = suivi.setdefault(p['id'], {}); h = [x for x in s.get('ebay', {}).get('histo', []) if x[0] != jour]
        s['ebay'] = {'histo': (h + [[jour, total, round(statistics.median(prix)) if prix else None]])[-120:]}; ok += 1
    return f'{ok} pistes relevées'

# ---------- NICHE ----------
def texte(x): return html.unescape(re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' . ', re.sub(r'(?s)<(script|style).*?</\1>', ' ', x or ''))))
def lire_niche(sources, maintenant):
    posts, etat = [], []
    for s in sources:
        try:
            racine = ET.fromstring(page(s)); n = 0
            nom = (racine.findtext('channel/title') or s).strip()
            for i in racine.iter('item'):
                try: d = parsedate_to_datetime(i.findtext('pubDate'))
                except (TypeError, ValueError): continue
                if d.tzinfo is None: d = d.replace(tzinfo=dt.timezone.utc)
                if (maintenant - d).days > JOURS_NICHE: continue
                corps = i.findtext('{http://purl.org/rss/1.0/modules/content/}encoded') or i.findtext('description')
                posts.append({'source': nom, 'titre': texte(i.findtext('title')).strip(' .'), 'lien': (i.findtext('link') or '').strip(),
                              'date': d.date().isoformat(), 'texte': (texte(i.findtext('title')) + ' . ' + texte(corps)).lower()}); n += 1
            etat.append({'source': nom, 'articles': n})
        except Exception as e: etat.append({'source': s, 'erreur': type(e).__name__})
        time.sleep(2)
    return posts, etat

def singulier(m):
    if m in PIECES: return m
    for fin, par in (('ies', 'y'), ('ves', 'f'), ('es', ''), ('s', '')):
        if m.endswith(fin) and m[:-len(fin)] + par in PIECES: return m[:-len(fin)] + par
    return None
def decouvrir(posts, connus):
    trouves = collections.defaultdict(lambda: {'formes': collections.Counter(), 'posts': {}})
    for k, p in enumerate(posts):
        for phrase in re.split(r'[^a-z0-9\'’ \-]+', p['texte'].replace('-', ' ').replace('flip flop', 'flip-flop').replace('polka dot', 'polka-dot')):
            mots = [m.strip("'’-") for m in phrase.split()]
            i = 0
            while i < len(mots):
                if not singulier(mots[i]): i += 1; continue
                j = i                                   # on prend la dernière pièce de la suite : « lace trim socks » → socks
                while j + 1 < len(mots) and singulier(mots[j + 1]): j += 1
                mod = []
                for m in reversed(mots[max(0, j - 2):j]):
                    if len(m) < 3 or m in VIDES or not re.fullmatch(r"[a-z][a-z\-]+", m): break
                    mod.insert(0, m)
                if mod:
                    cle = ' '.join(mod + [singulier(mots[j])])
                    t = trouves[cle]; t['formes'][' '.join(mod + [mots[j]])] += 1; t['posts'][k] = 1
                i = j + 1
    out = []
    for cle, t in trouves.items():
        if any(c in cle or cle in c for c in connus): continue
        ps = [posts[k] for k in t['posts']]; src = {p['source'] for p in ps}
        if len(ps) < 2: continue
        out.append({'cle': cle, 'terme': t['formes'].most_common(1)[0][0].replace('flip-flop', 'flip flop').replace('polka-dot', 'polka dot'),
                    'sources': len(src), 'posts': len(ps),
                    'liens': [{'titre': p['titre'][:120], 'lien': p['lien'], 'source': p['source']} for p in sorted(ps, key=lambda p: p['date'], reverse=True)[:3] if p['lien'].startswith('https://')]})
    # « velvet slipper » disparaît si « crushed velvet slipper » est cité aussi souvent
    out = [a for a in out if not any(a is not b and a['cle'] in b['cle'] and b['posts'] >= a['posts'] for b in out)]
    return sorted(out, key=lambda a: (-a['sources'], -a['posts'], a['cle']))

# ---------- PASSAGE ----------
def passage(maintenant=None):
    maintenant = maintenant or dt.datetime.now(dt.timezone.utc); jour = maintenant.date().isoformat()
    reg = json.load(open(os.path.join(ICI, 'reglages.json'), encoding='utf-8'))
    try: ancien = json.load(open(SORTIE, encoding='utf-8'))
    except (OSError, ValueError): ancien = {}
    suivi, presse = dict(ancien.get('suivi', {})), Presse()
    recent = (maintenant.date() - dt.timedelta(VALIDE)).isoformat()
    def suivre(cle, termes):
        if suivi.get(cle, {}).get('date', '') > recent: return suivi[cle]      # déjà mesurée cette semaine
        art = presse.demander(termes)
        if art is None: return suivi.get(cle) if 'n' in suivi.get(cle, {}) else None          # panne : on garde la dernière mesure, avec sa date
        m = mesurer(art, maintenant); h = [x for x in suivi.get(cle, {}).get('histo', []) if x[0] != jour]
        suivi[cle] = {**({'ebay': suivi[cle]['ebay']} if 'ebay' in suivi.get(cle, {}) else {}), **m, 'date': jour, 'histo': (h + [[jour, m['n'], m['grands']]])[-60:]}
        return suivi[cle]
    etat_ebay = ebay(reg['pistes'], suivi, jour); print('ebay :', etat_ebay)
    posts, etat = lire_niche(reg['sources'], maintenant)
    connus = set()
    for p in sorted(reg['pistes'], key=lambda p: suivi.get(p['id'], {}).get('date', '')):      # les plus anciennes d'abord
        suivre(p['id'], p['termes'])
        for t in p['termes']:
            mots = t.lower().replace('flip flop', 'flip-flop').split(); connus.add(' '.join(mots[:-1] + [singulier(mots[-1]) or mots[-1]]))
        if p['id'] in suivi: suivi[p['id']]['niche'] = sum(any(t.lower() in x['texte'] for t in p['termes']) for x in posts)
    premieres = {d['cle']: d for d in ancien.get('decouvertes', [])}
    if posts:
        dec = []
        for c in decouvrir(posts, connus)[:MAX_CANDIDATS]:
            m = suivre('d:' + c['cle'], [c['terme']])
            c['vu_le'] = premieres.get(c['cle'], {}).get('vu_le', jour); c['presse'] = {k: m[k] for k in ('n', 'avant', 'grands', 'sens', 'date')} if m else None
            if m and m['grands'] >= 5: continue         # la grande presse en parle déjà
            dec.append(c)
        dec.sort(key=lambda c: (-(c['sources'] * 2 + c['posts']) + (c['presse']['grands'] * 2 if c['presse'] else 0), c['cle']))
    else: dec = ancien.get('decouvertes', [])           # aucune source lisible : on garde l'ancienne liste
    frais = sum(s.get('date', '') > recent for s in suivi.values())      # mesures de moins d'une semaine
    garde = {p['id'] for p in reg['pistes']} | {'d:' + c['cle'] for c in dec}
    limite = (maintenant.date() - dt.timedelta(180)).isoformat()
    suivi = {k: v for k, v in suivi.items() if k in garde or v.get('date', '') >= limite}
    with open(SORTIE + '.tmp', 'w', encoding='utf-8') as f:
        json.dump({'passage': jour, 'presse_ok': frais, 'ebay': etat_ebay, 'sources': etat, 'suivi': suivi, 'decouvertes': dec}, f, ensure_ascii=False, indent=1)
    os.replace(SORTIE + '.tmp', SORTIE)
    print(f"{jour} : {frais} mesures de presse, {len(posts)} articles de niche, {len(dec)} découvertes")
    if not frais and not posts: print('Aucune source n\'a répondu : nouvel essai demain.')

if __name__ == '__main__': passage()
