"""
NS vertrektijden + posters + RSS/Media-RSS via een kleine webserver, voor de URL Launcher van de Samsung.
Ondersteunt 1 of 2 TV's (ook als videowall) die gesynchroniseerd hetzelfde tonen, en een
aan/uit-schema per TV via het netwerk (Samsung MDC, poort 1515).

Nieuw:
  * Per RSS-feed kun je naast de feed-link ook zelf XML plakken/aanpassen (tabblad "RSS-feeds").
  * Het scherm kan in vlakken worden opgedeeld (tabblad "Vlakken"), bijvoorbeeld links NS-tijden in
    portretstand, rechtsboven posters en rechtsonder RSS-nieuws.

Geen extra installaties nodig (alleen Python 3 met tkinter).
Starten met GUI:       python ns_posters_server.py
Zonder GUI (Pi/kiosk): python ns_posters_server.py --headless   (gebruikt opgeslagen instellingen)

Adressen voor de URL Launcher van de TV('s):
  http://<ip>:<poort>/                  NS + posters (+ RSS als "meeroteren" aanstaat) afwisselend
                                        (of de vlakken, als "Vlakken gebruiken" aanstaat)
  http://<ip>:<poort>/?role=zones       altijd de vlakken-indeling
  http://<ip>:<poort>/?role=ns          alleen NS-tijden
  http://<ip>:<poort>/?role=posters     alleen posters
  http://<ip>:<poort>/?role=rss         alleen RSS-items
  http://<ip>:<poort>/?role=content     posters + RSS + HTML door elkaar, zonder NS
  http://<ip>:<poort>/?role=html        alleen HTML-programma's
Schermstand per TV afwijkend van de instelling in de GUI? Voeg &orient=... toe, bijvoorbeeld
  http://<ip>:<poort>/?role=ns&orient=portrait_cw     (landscape, portrait, portrait_cw, portrait_ccw)
"""
import email.utils
import hashlib
import html
import json
import mimetypes
import re
import shutil
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SETTINGS_FILE = Path.home() / "ns_posters_server.json"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
HTML_EXT = {".html", ".htm"}
USER_AGENT = "Mozilla/5.0 (compatible; NS-Posters-Scherm/1.0)"
ROLES = ("all", "ns", "posters", "rss", "content", "html", "zones")

# Indeling per RSS-feed (alles per feed apart in te stellen)
IMAGE_POSITIONS = ("auto", "left", "right", "top", "bottom", "background", "none")
FEED_DEFAULTS = {
    "url": "",
    "xml": "",                  # eigen XML; als dit is ingevuld wordt deze XML gebruikt i.p.v. de link
    "enabled": True,
    "image_pos": "auto",        # auto = liggend links, staand boven; of left/right/top/bottom/background/none
    "image_size": 35,           # % van de breedte (links/rechts) of hoogte (boven/onder), 5-80
    "image_fit": "contain",     # contain = hele afbeelding zichtbaar, cover = bijsnijden en vullen
    "text_size": 100,           # % van de standaard tekstgrootte, 40-250
    "text_align": "left",       # left / center / right
    "show_source": True,
    "show_title": True,
    "show_text": True,
    "show_date": True,
}

# Vlakken (zones): elk vlak is een rechthoek in % van het scherm met een eigen inhoud
MAX_ZONES = 4
ZONE_CONTENT = ("ns", "posters", "rss", "content", "html", "all")
ZONE_DEFAULTS = {
    "enabled": True,
    "content": "posters",       # ns / posters / rss / content (posters+RSS) / all (NS+posters+RSS afwisselend)
    "x": 0.0, "y": 0.0,         # linkerbovenhoek in % van het scherm
    "w": 100.0, "h": 100.0,     # breedte en hoogte in % van het scherm
    "scale": 100,               # tekstschaal in dit vlak (30-300 %)
    "ns_url": "",               # eigen NS-link voor dit vlak (leeg = de gewone NS-link)
}
# Voorbeeld voor een 16:9-scherm: links een staand vlak (9:16) voor NS, rechtsboven 16:9 voor posters,
# rechtsonder de rest voor RSS. 31,6 % van 1920 px = 607 px = 9/16 van 1080 px.
PRESET_ZONES = [
    {"enabled": True, "content": "ns", "x": 0.0, "y": 0.0, "w": 31.6, "h": 100.0, "scale": 100, "ns_url": ""},
    {"enabled": True, "content": "posters", "x": 31.6, "y": 0.0, "w": 68.4, "h": 68.4, "scale": 100, "ns_url": ""},
    {"enabled": True, "content": "rss", "x": 31.6, "y": 68.4, "w": 68.4, "h": 31.6, "scale": 100, "ns_url": ""},
    {"enabled": False, "content": "posters", "x": 0.0, "y": 0.0, "w": 50.0, "h": 50.0, "scale": 100, "ns_url": ""},
]


def normalize_feed(entry):
    """Maakt van een feed-instelling (tekstregel of dict) een complete, gecontroleerde dict."""
    if isinstance(entry, str):
        url = entry.strip()
        enabled = not url.startswith("#")
        entry = {"url": url.lstrip("# ").strip(), "enabled": enabled}
    out = dict(FEED_DEFAULTS)
    if isinstance(entry, dict):
        out.update({k: entry[k] for k in entry if k in FEED_DEFAULTS})
    out["url"] = str(out["url"] or "").strip()
    out["xml"] = str(out["xml"] or "").strip()
    out["enabled"] = bool(out["enabled"])
    if out["image_pos"] not in IMAGE_POSITIONS:
        out["image_pos"] = FEED_DEFAULTS["image_pos"]
    if out["image_fit"] not in ("contain", "cover"):
        out["image_fit"] = FEED_DEFAULTS["image_fit"]
    if out["text_align"] not in ("left", "center", "right"):
        out["text_align"] = FEED_DEFAULTS["text_align"]
    for key, lo, hi in (("image_size", 5, 80), ("text_size", 40, 250)):
        try:
            out[key] = max(lo, min(hi, int(out[key])))
        except (TypeError, ValueError):
            out[key] = FEED_DEFAULTS[key]
    for key in ("show_source", "show_title", "show_text", "show_date"):
        out[key] = bool(out[key])
    return out


def normalize_zone(entry):
    """Maakt van een vlak-instelling een complete, gecontroleerde dict."""
    out = dict(ZONE_DEFAULTS)
    if isinstance(entry, dict):
        out.update({k: entry[k] for k in entry if k in ZONE_DEFAULTS})
    out["enabled"] = bool(out["enabled"])
    if out["content"] not in ZONE_CONTENT:
        out["content"] = ZONE_DEFAULTS["content"]
    for key, lo, hi in (("x", 0, 100), ("y", 0, 100), ("w", 1, 100), ("h", 1, 100), ("scale", 30, 300)):
        try:
            out[key] = round(max(lo, min(hi, float(out[key]))), 2)
        except (TypeError, ValueError):
            out[key] = ZONE_DEFAULTS[key]
    out["w"] = round(max(1.0, min(out["w"], 100 - out["x"])), 2)
    out["h"] = round(max(1.0, min(out["h"], 100 - out["y"])), 2)
    out["ns_url"] = str(out["ns_url"] or "").strip()
    return out


def feed_key(e):
    """Sleutel waaronder de items van een feed worden bewaard (verandert mee als de eigen XML verandert)."""
    if e["xml"]:
        return "xml:" + hashlib.sha1(e["xml"].encode("utf-8")).hexdigest()[:12] + "|" + e["url"]
    return e["url"]


def feed_entries():
    """Alle actieve feeds met hun indeling, in de volgorde van de instellingen."""
    entries = [normalize_feed(raw) for raw in CONFIG["rss_feeds"]]
    return [e for e in entries if e["enabled"] and (e["url"] or e["xml"])]


def zone_entries():
    """Alle actieve vlakken."""
    zones = [normalize_zone(raw) for raw in CONFIG.get("zones", [])[:MAX_ZONES]]
    return [z for z in zones if z["enabled"]]


CONFIG = {
    "mode": "iframe",           # "iframe" = NS-link tonen, "api" = eigen bord via NS API
    "ns_url": (
        "https://www.mfep-p.cla.ns.nl/avt-external-screens/nl/treinen/vertrektijden"
        "?stationId=DT&columns=2&rows=7&header=Delft&footer=&clock=true"
        "&headerLogo=true&footerLogo=false"
    ),
    "api_key": "",              # NS API subscription key (alleen voor mode "api")
    "station": "DT",
    "ns_seconds": 30,
    "poster_seconds": 10,
    "poster_folder": "",
    "html_seconds": 30,
    "html_folder": "",
    "html_in_rotation": True,   # HTML-programma's meenemen in content/all-rotaties
    "alternate": True,          # na elke poster/RSS/HTML-item terug naar NS
    "port": 8080,
    # Schermstand: "landscape", "portrait" (TV draait het beeld zelf),
    # "portrait_cw" / "portrait_ccw" (de pagina draait het beeld 90 graden rechtsom / linksom)
    "orientation": "landscape",
    # RSS / Media-RSS
    "rss_feeds": [],            # lijst met feeds (link en/of eigen XML + indeling)
    "rss_seconds": 15,          # duur per RSS-item
    "rss_max_items": 5,         # max. items per feed
    "rss_refresh_min": 10,      # feeds opnieuw ophalen na zoveel minuten
    "rss_in_rotation": True,    # RSS-items meenemen in de hoofdrotatie (adres "/")
    # Schermindeling in vlakken
    "zones_enabled": False,     # True = adres "/" toont de vlakken
    "zones": [dict(z) for z in PRESET_ZONES],
    # Aan/uit-schema voor de Samsung TV's (via MDC over het netwerk)
    "tv_enabled": False,
    "tvs": [
        {"enabled": True, "ip": "192.168.50.2", "id": 255},    # 255 = alle schermen
        {"enabled": False, "ip": "192.168.50.3", "id": 255},
    ],
    "tv_on": "08:00",
    "tv_off": "18:00",
    "tv_days": [0, 1, 2, 3, 4],  # 0 = maandag ... 6 = zondag
}

PAGE = r"""<!DOCTYPE html>
<html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scherm</title>
<style>
/* Alle maten zijn in "u" = 1% van de korte zijde van het scherm (bij vlakken: van het vlak), zodat liggend en staand hetzelfde schalen. */
html,body{margin:0;height:100%;background:#000;overflow:hidden;font-family:Arial,Helvetica,sans-serif}
#stage{position:fixed;left:0;top:0;width:100%;height:100%;--u:10.8px;overflow:hidden}
.zone{position:absolute;overflow:hidden;background:#000;box-sizing:border-box}
iframe{border:0;width:100%;height:100%;background:#fff}
img{width:100%;height:100%;object-fit:contain;background:#000}
.msg{width:100%;height:100%;display:flex;align-items:center;justify-content:center;color:#888;font-size:calc(4*var(--u));text-align:center;padding:0 5%;box-sizing:border-box}
.board{width:100%;height:100%;background:#003082;color:#fff;box-sizing:border-box;padding:calc(2*var(--u)) calc(3*var(--u));overflow:hidden}
.board .hd{display:flex;justify-content:space-between;font-size:calc(5*var(--u));font-weight:bold;color:#ffc917;margin-bottom:calc(2*var(--u))}
.board table{width:100%;border-collapse:collapse;font-size:calc(4.2*var(--u))}
.board td{padding:var(--u) calc(.5*var(--u));border-bottom:1px solid rgba(255,255,255,.25)}
.board .t{color:#ffc917;font-weight:bold;width:9%}
.board .dl{color:#ff6b6b;width:6%}
.board .ty{width:12%;opacity:.8}
.board .tr{width:8%;text-align:right;font-weight:bold}
.board tr.x td{text-decoration:line-through;opacity:.6}
.rss{--ts:1;position:relative;display:flex;flex-direction:row;width:100%;height:100%;background:#0b1b3a;color:#fff;box-sizing:border-box;overflow:hidden}
.rss .pic{flex:0 0 35%;background:#000;display:flex;min-width:0;min-height:0}
.rss .pic img{min-width:0;min-height:0}
.rss.bg .pic{position:absolute;left:0;top:0;right:0;bottom:0;flex:none}
.rss.bg .pic:after{content:"";position:absolute;left:0;top:0;right:0;bottom:0;background:linear-gradient(rgba(11,27,58,.4),rgba(11,27,58,.92))}
.rss.bg .txt{position:relative;z-index:1;text-shadow:0 0 calc(var(--u)) #000}
.rss .txt{flex:1 1 auto;min-width:0;min-height:0;padding:calc(4*var(--u));display:flex;flex-direction:column;justify-content:center;overflow:hidden;box-sizing:border-box}
.rss .src{color:#ffc917;font-size:calc(2.8*var(--u)*var(--ts));text-transform:uppercase;letter-spacing:.1em;margin-bottom:calc(1.5*var(--u))}
.rss .ttl{font-size:calc(5.5*var(--u)*var(--ts));font-weight:bold;line-height:1.15;margin-bottom:calc(2.5*var(--u))}
.rss .body{font-size:calc(3.8*var(--u)*var(--ts));line-height:1.35;opacity:.92;white-space:pre-line}
.rss .dt{font-size:calc(2.6*var(--u)*var(--ts));opacity:.6;margin-top:calc(2.5*var(--u))}
</style></head>
<body><div id="stage"></div>
<script>
var stage=document.getElementById('stage'), shown=null, lastState=null, orient='landscape';
var zoneBoxes=[], zoneIds=[], zoneKey='';
var m=location.search.match(/[?&]role=(\w+)/), role=m?m[1]:'all';
var mo=location.search.match(/[?&]orient=(\w+)/), urlOrient=mo?mo[1]:null;
var ORIENTS={landscape:1,portrait:1,portrait_cw:1,portrait_ccw:1};

// Schermstand: bij portrait_cw/ccw draait de pagina zelf het beeld (TV staat op liggend beeld).
function applyLayout(){
  var W=window.innerWidth, H=window.innerHeight, s=stage.style;
  if(orient==='portrait_cw'||orient==='portrait_ccw'){
    s.width=H+'px'; s.height=W+'px'; s.transformOrigin='0 0';
    s.transform=orient==='portrait_cw'?'translateX('+W+'px) rotate(90deg)':'translateY('+H+'px) rotate(-90deg)';
  } else { s.width=W+'px'; s.height=H+'px'; s.transform='none'; }
  var sw=stage.offsetWidth, sh=stage.offsetHeight;
  s.setProperty('--u',(Math.min(sw,sh)/100)+'px');
  stage.className=sh>sw?'portrait':'landscape';
}
function setOrient(o){
  if(!ORIENTS[o]) o='landscape';
  if(o!==orient){ orient=o; applyLayout(); if(lastState) render(lastState); }
}
window.addEventListener('resize',function(){ applyLayout(); if(lastState) render(lastState); });
applyLayout();

function j(u){return fetch(u+(u.indexOf('?')<0?'?':'&')+'t='+Date.now()).then(function(r){
  if(!r.ok) throw new Error(r.status); return r.json();});}
function esc(s){return String(s==null?'':s).replace(/[&<>]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;'}[c];});}
function pt(s){return new Date(s.replace(/([+-]\d\d)(\d\d)$/,'$1:$2'));}
function two(n){return ('0'+n).slice(-2);}
function hm(d){return two(d.getHours())+':'+two(d.getMinutes());}

function clearTimers(b){ if(b && b._timer){clearInterval(b._timer);b._timer=null;} }
function show(el,box){ box.innerHTML=''; box.appendChild(el); }
// Een vlak schaalt op de geometrische middenmaat van breedte en hoogte (zo blijft tekst in een brede strook leesbaar).
function setUnit(box,scale){
  var w=box.clientWidth, h=box.clientHeight;
  box.style.setProperty('--u',(Math.sqrt(w*h)/100*(scale||1))+'px');
}

function renderBoard(data,b){
  var deps=(data.payload&&data.payload.departures)||[];
  var h='<div class="hd"><span>Vertrek Delft</span><span class="clock"></span></div><table>';
  for(var i=0;i<Math.min(deps.length,20);i++){
    var d=deps[i], p=pt(d.plannedDateTime), a=d.actualDateTime?pt(d.actualDateTime):p;
    var delay=Math.round((a-p)/60000), track=d.actualTrack||d.plannedTrack||'';
    var type=(d.product&&d.product.shortCategoryName)||'';
    h+='<tr'+(d.cancelled?' class="x"':'')+'><td class="t">'+hm(p)+'</td><td class="dl">'+(delay>0?'+'+delay:'')+
       '</td><td>'+esc(d.direction)+'</td><td class="ty">'+esc(type)+'</td><td class="tr">'+esc(track)+'</td></tr>';
  }
  b.innerHTML=h+'</table>'; tick();
  var tb=b.getElementsByTagName('table')[0];            // zoveel rijen als er netjes op het scherm passen
  while(tb.rows.length>1 && b.scrollHeight>b.clientHeight+1) tb.deleteRow(tb.rows.length-1);
}
function tick(){
  var cs=document.getElementsByClassName('clock'), n=new Date(), t=hm(n)+':'+two(n.getSeconds());
  for(var i=0;i<cs.length;i++) cs[i].textContent=t;
}
setInterval(tick,1000);
function refreshBoard(b){
  j('departures.json').then(function(d){ renderBoard(d,b); }).catch(function(){
    if(!b.innerHTML) b.textContent='Geen verbinding met NS';});
}
function showNS(st,box){
  if(st.mode==='api'){
    var b=document.createElement('div'); b.className='board'; show(b,box); refreshBoard(b);
    box._timer=setInterval(function(){ refreshBoard(b); },20000);
  } else {
    var f=document.createElement('iframe'); f.src=st.ns_url; show(f,box);   // nieuw element = verse pagina
  }
}
function showPoster(name,box){
  var im=document.createElement('img'); im.src='poster/'+encodeURIComponent(name); show(im,box);
}
function showHtml(name,box){
  var f=document.createElement('iframe'); f.src='html/'+encodeURIComponent(name); show(f,box);
}
function showRss(st,box){
  var L=st.layout||{}, pos=L.image_pos||'auto', size=L.image_size||35, fit=L.image_fit||'contain';
  var hasImg=!!st.image && pos!=='none';
  if(pos==='auto') pos=(box.clientHeight>box.clientWidth)?'top':'left';
  var w=document.createElement('div'); w.className='rss'+(hasImg&&pos==='background'?' bg':'');
  w.style.setProperty('--ts',(L.text_size||100)/100);
  var dir={left:'row',right:'row-reverse',top:'column',bottom:'column-reverse'}[pos];
  if(dir) w.style.flexDirection=dir;
  if(hasImg){
    var p=document.createElement('div'); p.className='pic';
    if(pos!=='background') p.style.flex='0 0 '+size+'%';
    var im=document.createElement('img'); im.src=st.image; im.style.objectFit=(pos==='background')?'cover':fit;
    p.appendChild(im); w.appendChild(p);
  }
  var t=document.createElement('div'); t.className='txt'; t.style.textAlign=L.text_align||'left';
  function add(flag,cls,text){ if(flag===false||!text) return; var e=document.createElement('div'); e.className=cls; e.textContent=text; t.appendChild(e); }
  add(L.show_source,'src',st.source); add(L.show_title,'ttl',st.title); add(L.show_text,'body',st.text); add(L.show_date,'dt',st.date);
  w.appendChild(t); show(w,box);
  var body=t.querySelector('.body');                    // te lange tekst: lettertype stapsgewijs verkleinen
  if(body){ var s=1; while(t.scrollHeight>t.clientHeight+1 && s>0.45){ s-=0.07; body.style.fontSize='calc('+(3.8*s).toFixed(2)+' * var(--u) * var(--ts))'; } }
}
// Toont één "slide" in een vak (het hele scherm of een vlak).
function renderIn(st,box){
  clearTimers(box);
  if(box!==stage) setUnit(box,box._scale);
  if(st.type==='ns') showNS(st,box);
  else if(st.type==='poster') showPoster(st.name,box);
  else if(st.type==='html') showHtml(st.name,box);
  else if(st.type==='rss') showRss(st,box);
  else { var d=document.createElement('div'); d.className='msg'; d.textContent=st.msg||'Geen inhoud'; show(d,box); }
}
// Vlakken: elk vlak heeft zijn eigen inhoud en wisselt los van de andere vlakken.
function renderZones(st,force){
  var key=JSON.stringify(st.zones.map(function(z){return [z.x,z.y,z.w,z.h,z.scale];}));
  if(force||key!==zoneKey){
    clearTimers(stage); zoneBoxes.forEach(clearTimers);
    stage.innerHTML=''; zoneBoxes=[]; zoneIds=[]; zoneKey=key;
    st.zones.forEach(function(z){
      var b=document.createElement('div'); b.className='zone';
      b.style.left=z.x+'%'; b.style.top=z.y+'%'; b.style.width=z.w+'%'; b.style.height=z.h+'%';
      b._scale=(z.scale||100)/100; stage.appendChild(b); zoneBoxes.push(b);
    });
  }
  st.zones.forEach(function(z,i){
    if(zoneBoxes[i] && zoneIds[i]!==z.state.id){ zoneIds[i]=z.state.id; renderIn(z.state,zoneBoxes[i]); }
  });
}
function render(st){
  if(st.type==='zones'){ renderZones(st,true); return; }
  zoneBoxes.forEach(clearTimers); zoneBoxes=[]; zoneIds=[]; zoneKey='';
  renderIn(st,stage);
}
// De server bepaalt wat er nu getoond wordt, zodat meerdere TV's altijd precies gelijk lopen.
function poll(){
  j('state.json?role='+role).then(function(st){
    setOrient(urlOrient||st.orientation||'landscape');
    if(st.type==='zones'){ lastState=st; shown=st.id; renderZones(st,false); }
    else if(st.id!==shown){ shown=st.id; lastState=st; render(st); }
  }).catch(function(){}).then(function(){ setTimeout(poll,1000); });
}
poll();
</script></body></html>
"""

_cache = {"t": 0.0, "body": b""}


# ----------------------------------------------------------------------------
# RSS / Media-RSS
# ----------------------------------------------------------------------------
def local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def is_media(el, name):
    return isinstance(el.tag, str) and el.tag.startswith("{http://search.yahoo.com/mrss") and local(el.tag) == name


def looks_like_image(url):
    return urllib.parse.urlparse(url).path.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg"))


def strip_html(s):
    s = re.sub(r"<(script|style).*?</\1>", "", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v\xa0]+", " ", s)
    s = re.sub(r"\s*\n\s*", "\n", s)
    return s.strip()


def shorten(s, limit):
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(".,;:- ") + "…"


def fmt_date(s):
    if not s:
        return ""
    try:
        d = email.utils.parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        except Exception:
            return ""
    return d.strftime("%d-%m-%Y")


def child_text(el, names):
    for c in el:
        if local(c.tag) in names:
            t = "".join(c.itertext()).strip()
            if t:
                return t
    return ""


def find_image(el, raws):
    """Zoekt de beste afbeelding bij een item: Media-RSS, enclosure of een <img> in de tekst."""
    for c in el.iter():
        if is_media(c, "content"):
            url = c.get("url")
            medium, typ = (c.get("medium") or "").lower(), (c.get("type") or "").lower()
            if url and (medium == "image" or typ.startswith("image/")
                        or (not medium and not typ and looks_like_image(url))):
                return url
    for c in el.iter():
        if is_media(c, "thumbnail") and c.get("url"):
            return c.get("url")
    for c in el:
        name = local(c.tag)
        if name == "enclosure" or (name == "link" and c.get("rel") == "enclosure"):   # RSS / Atom
            url = c.get("url") or c.get("href")
            typ = (c.get("type") or "").lower()
            if url and (typ.startswith("image/") or (not typ and looks_like_image(url))):
                return url
    for raw in raws:
        m = re.search(r"<img[^>]+src=[\"']([^\"']+)", raw, re.I)
        if m:
            return html.unescape(m.group(1))
    return ""


def parse_feed(data, base_url=""):
    """Leest RSS 2.0, RSS 1.0 of Atom (met of zonder Media-RSS) en geeft een lijst items terug."""
    root = ET.fromstring(data)
    container = next((c for c in root if local(c.tag) == "channel"), root)
    source = ""
    for c in container:
        if local(c.tag) == "title":
            source = "".join(c.itertext()).strip()
            break
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        title = strip_html(child_text(el, ("title",)))
        raws = ["".join(c.itertext()) for name in ("description", "summary", "content", "encoded")
                for c in el if local(c.tag) == name]
        text = ""
        for raw in raws:
            text = strip_html(raw)
            if text:
                break
        if is_media_description(el) and not text:
            text = strip_html(is_media_description(el))
        image = find_image(el, raws)
        if image:
            image = urllib.parse.urljoin(base_url, image.strip())
            if not image.lower().startswith(("http://", "https://")):
                image = ""
        if not (title or text):
            continue
        items.append({
            "title": shorten(title, 160),
            "text": shorten(text, 700),
            "source": source,
            "date": fmt_date(child_text(el, ("pubDate", "published", "updated", "date"))),
            "image_src": image,
        })
    return items


def is_media_description(el):
    for c in el.iter():
        if is_media(c, "description"):
            return "".join(c.itertext())
    return ""


def parse_xml_text(text, base_url=""):
    """Leest zelf ingevoerde/geplakte XML. De XML-declaratie (met encoding) wordt genegeerd,
    omdat de tekst hier al als gewone tekst binnenkomt. De link (indien ingevuld) dient als basis
    voor afbeeldingen met een relatief adres."""
    text = text.lstrip("\ufeff \t\r\n")
    text = re.sub(r"^<\?xml[^>]*\?>", "", text).lstrip()
    return parse_feed(text.encode("utf-8"), base_url)


def decode_xml(data):
    """Zet de ruwe bytes van een feed om naar tekst, op basis van de encoding in de XML-declaratie."""
    m = re.match(rb"\s*<\?xml[^>]*encoding=[\"']([\w.-]+)", data)
    candidates = ([m.group(1).decode("ascii")] if m else []) + ["utf-8", "latin-1"]
    for enc in candidates:
        try:
            return data.decode(enc).lstrip("\ufeff")
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("latin-1")


def fetch_raw(url):
    """Haalt de feed op als tekst (om te kunnen bewerken)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = r.read(5_000_000)
    return decode_xml(data)


def fetch_feed(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = r.read(5_000_000)
    return parse_feed(data, url)


def load_feed(entry):
    """Items van één feed: uit de eigen XML als die is ingevuld, anders van de link."""
    if entry["xml"]:
        return parse_xml_text(entry["xml"], entry["url"])
    return fetch_feed(entry["url"])


class RssFetcher:
    """Haalt de feeds op de achtergrond op en bewaart items + afbeeldingen. De TV haalt afbeeldingen
    via deze server op, zodat de TV zelf geen internet nodig heeft."""

    def __init__(self):
        self.lock = threading.Lock()
        self.per_feed = {}
        self.allowed = set()
        self.images = {}
        self.img_size = 0
        self.wake = threading.Event()
        self.stop_ev = threading.Event()
        self.running = False

    def start(self):
        if self.running:
            return
        self.running = True
        self.stop_ev.clear()
        self.wake.clear()
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.running = False
        self.stop_ev.set()
        self.wake.set()

    def refresh_now(self):
        self.wake.set()

    def run(self):
        while not self.stop_ev.is_set():
            self.fetch_all()
            self.wake.wait(max(1, int(CONFIG["rss_refresh_min"])) * 60)
            self.wake.clear()

    def fetch_all(self):
        result = {}
        for e in feed_entries():
            key = feed_key(e)
            try:
                result[key] = load_feed(e)
            except Exception as ex:
                print("RSS-fout bij", e["url"] or "eigen XML", "->", ex)
                result[key] = self.per_feed.get(key, [])      # oude items blijven staan
        allowed = {it["image_src"] for items in result.values() for it in items if it["image_src"]}
        with self.lock:
            self.per_feed, self.allowed = result, allowed
        for src in allowed:                                  # alvast ophalen, zodat tonen direct gaat
            if self.stop_ev.is_set():
                break
            try:
                self.get_image(src)
            except Exception as e:
                print("Afbeelding niet opgehaald:", src, "->", e)

    def items(self):
        with self.lock:
            per_feed = dict(self.per_feed)
        n = max(1, int(CONFIG["rss_max_items"]))
        out = []
        for e in feed_entries():
            layout = {k: v for k, v in e.items() if k not in ("url", "xml", "enabled")}
            for it in per_feed.get(feed_key(e), [])[:n]:
                out.append(dict(it, layout=layout))
        return out

    def is_allowed(self, src):
        with self.lock:
            return src in self.allowed

    def get_image(self, src):
        with self.lock:
            hit = self.images.get(src)
        if hit:
            return hit
        req = urllib.request.Request(src, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as r:
            ctype = r.headers.get_content_type()
            data = r.read(8_000_001)
        if len(data) > 8_000_000:
            raise ValueError("afbeelding te groot")
        if not ctype.startswith("image/"):
            if looks_like_image(src):
                ctype = mimetypes.guess_type(urllib.parse.urlparse(src).path)[0] or "image/jpeg"
            else:
                raise ValueError("geen afbeelding")
        with self.lock:
            if self.img_size + len(data) > 80_000_000:
                self.images.clear()
                self.img_size = 0
            self.images[src] = (ctype, data)
            self.img_size += len(data)
        return ctype, data


rss = RssFetcher()


# ----------------------------------------------------------------------------
# Wat staat er nu op het scherm? (bepaald door de server, zodat alle TV's gelijk lopen)
# ----------------------------------------------------------------------------
def get_posters():
    folder = Path(CONFIG["poster_folder"])
    if not CONFIG["poster_folder"] or not folder.is_dir():
        return []
    return sorted(p.name for p in folder.iterdir() if p.suffix.lower() in IMAGE_EXT)


def get_htmls():
    folder = Path(CONFIG["html_folder"])
    if not CONFIG.get("html_folder") or not folder.is_dir():
        return []
    return sorted(p.name for p in folder.iterdir() if p.suffix.lower() in HTML_EXT)


def interleave(a, b):
    out = []
    for i in range(max(len(a), len(b))):
        if i < len(a):
            out.append(a[i])
        if i < len(b):
            out.append(b[i])
    return out


def timeline(seq, now):
    total = sum(d for _, _, d in seq)
    cycle, pos = int(now // total), now % total
    acc = 0
    for i, (kind, payload, dur) in enumerate(seq):
        if pos < acc + dur or i == len(seq) - 1:
            return cycle, i, kind, payload
        acc += dur


def slide_dict(base, sid, kind, payload):
    if kind == "ns":
        return dict(base, id=sid, type="ns")
    if kind == "poster":
        return dict(base, id=sid, type="poster", name=payload)
    if kind == "html":
        return dict(base, id=sid, type="html", name=payload)
    return {
        "id": sid, "type": "rss", "title": payload["title"], "text": payload["text"],
        "source": payload["source"], "date": payload["date"], "layout": payload.get("layout", {}),
        "image": "img?u=" + urllib.parse.quote(payload["image_src"], safe="") if payload["image_src"] else "",
    }


def _current_state(role="all", now=None, ns_url=None):
    now = time.time() if now is None else now
    base = {"mode": CONFIG["mode"], "ns_url": ns_url or CONFIG["ns_url"]}
    ns_s = max(1, int(CONFIG["ns_seconds"]))
    ps = max(1, int(CONFIG["poster_seconds"]))
    rs = max(1, int(CONFIG["rss_seconds"]))
    hs = max(1, int(CONFIG.get("html_seconds", 30)))
    posters = [("poster", n, ps) for n in get_posters()]
    rss_items = [("rss", it, rs) for it in rss.items()]
    html_items = [("html", n, hs) for n in get_htmls()]

    if role == "ns":
        return dict(base, id="ns", type="ns")

    if role == "posters":
        seq, msg = posters, "Geen posters gevonden"
    elif role == "rss":
        seq, msg = rss_items, "Geen RSS-items (feed-link of XML ingevuld en bereikbaar?)"
    elif role == "html":
        seq, msg = html_items, "Geen HTML-programma's gevonden"
    elif role == "content":
        seq, msg = interleave(interleave(posters, rss_items), html_items), "Geen posters, RSS-items of HTML-programma's gevonden"
    else:                                              # "all"
        rss_part = rss_items if CONFIG["rss_in_rotation"] else []
        html_part = html_items if CONFIG.get("html_in_rotation", True) else []
        content = interleave(interleave(posters, rss_part), html_part)
        if not content:
            seq = [("ns", None, ns_s)]
        elif CONFIG["alternate"]:
            seq = []
            for c in content:
                seq += [("ns", None, ns_s), c]
        else:
            seq = [("ns", None, ns_s)] + content
        msg = ""

    if not seq:
        return {"id": "none-" + role, "type": "none", "msg": msg}
    cycle, i, kind, payload = timeline(seq, now)
    return slide_dict(base, f"{cycle}-{i}", kind, payload)


def current_state(role="all", now=None):
    now = time.time() if now is None else now
    if role == "zones" or (role == "all" and CONFIG.get("zones_enabled")):
        zones = zone_entries()
        if zones:
            out = {"id": "zones", "type": "zones", "zones": [
                {"x": z["x"], "y": z["y"], "w": z["w"], "h": z["h"], "scale": z["scale"],
                 "state": _current_state(z["content"], now, z["ns_url"] or None)}
                for z in zones]}
        else:
            out = {"id": "none-zones", "type": "none", "msg": "Geen vlakken ingesteld"}
    else:
        out = _current_state(role, now)
    out["orientation"] = CONFIG.get("orientation", "landscape")
    return out


def get_departures():
    now = time.time()
    if now - _cache["t"] < 20 and _cache["body"]:
        return _cache["body"]
    url = ("https://gateway.apiportal.ns.nl/reisinformatie-api/api/v2/departures"
           f"?station={urllib.parse.quote(CONFIG['station'])}&maxJourneys=20")
    req = urllib.request.Request(url, headers={"Ocp-Apim-Subscription-Key": CONFIG["api_key"]})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = r.read()
        _cache.update(t=now, body=body)
        return body
    except Exception:
        if _cache["body"]:
            return _cache["body"]   # oude data is beter dan niets
        raise


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body, ctype, cache=False):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if not cache:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self.reply(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/state.json":
            role = query.get("role", ["all"])[0]
            self.reply(200, json.dumps(current_state(role if role in ROLES else "all")).encode(),
                       "application/json")
        elif path == "/departures.json":
            try:
                self.reply(200, get_departures(), "application/json")
            except Exception as e:
                self.reply(502, str(e).encode(), "text/plain")
        elif path == "/img":                                  # RSS-afbeeldingen via deze server
            src = query.get("u", [""])[0]
            if not rss.is_allowed(src):
                self.reply(404, b"niet gevonden", "text/plain")
                return
            try:
                ctype, data = rss.get_image(src)
                self.reply(200, data, ctype, cache=True)
            except Exception as e:
                self.reply(502, str(e).encode(), "text/plain")
        elif path.startswith("/poster/"):
            name = urllib.parse.unquote(path[len("/poster/"):])
            folder = Path(CONFIG["poster_folder"]).resolve()
            f = (folder / name).resolve()
            if f.parent == folder and f.is_file() and f.suffix.lower() in IMAGE_EXT:
                ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                self.reply(200, f.read_bytes(), ctype, cache=True)
            else:
                self.reply(404, b"niet gevonden", "text/plain")
        elif path.startswith("/html/"):
            if not CONFIG.get("html_folder"):
                self.reply(404, b"geen HTML-map ingesteld", "text/plain")
                return
            name = urllib.parse.unquote(path[len("/html/"):])
            folder = Path(CONFIG["html_folder"]).resolve()
            f = (folder / name).resolve()
            if f.parent == folder and f.is_file() and f.suffix.lower() in HTML_EXT:
                ctype = mimetypes.guess_type(f.name)[0] or "text/html"
                self.reply(200, f.read_bytes(), ctype, cache=False)
            else:
                self.reply(404, b"niet gevonden", "text/plain")
        else:
            self.reply(404, b"niet gevonden", "text/plain")


# ----------------------------------------------------------------------------
# Samsung MDC (aan/uit via RJ45, TCP poort 1515)
# ----------------------------------------------------------------------------
def mdc_power(tv, on):
    """Zet één Samsung aan/uit via MDC."""
    payload = bytes([0x11, int(tv["id"]), 1, 1 if on else 0])
    packet = b"\xAA" + payload + bytes([sum(payload) & 0xFF])
    with socket.create_connection((tv["ip"], 1515), timeout=3) as s:
        s.sendall(packet)
        try:
            s.recv(64)
        except socket.timeout:
            pass


def parse_hm(text):
    return datetime.strptime(text.strip(), "%H:%M").time()


def tv_should_be_on(now=None):
    now = now or datetime.now()
    on, off = parse_hm(CONFIG["tv_on"]), parse_hm(CONFIG["tv_off"])
    days = CONFIG["tv_days"]
    t = now.time()
    today = now.weekday()
    if on < off:
        return on <= t < off and today in days
    if on > off:                                  # schema over middernacht heen
        if t >= on:
            return today in days
        return t < off and (today - 1) % 7 in days
    return False


class TvScheduler:
    """Controleert elke 20 sec of de TV's aan of uit horen te staan en stuurt dat zo nodig.
    Elke TV wordt apart bijgehouden: lukt het bij één TV niet, dan wordt alleen die opnieuw geprobeerd."""

    def __init__(self):
        self.stop_ev = threading.Event()
        self.last = {}

    def start(self):
        self.stop_ev.clear()
        self.last = {}
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stop_ev.set()

    def run(self):
        while not self.stop_ev.is_set():
            if CONFIG["tv_enabled"]:
                try:
                    want = tv_should_be_on()
                    for i, tv in enumerate(CONFIG["tvs"]):
                        if not tv["enabled"]:
                            self.last.pop(i, None)
                        elif self.last.get(i) != want:
                            try:
                                mdc_power(tv, want)
                                self.last[i] = want
                                print(f"TV {i + 1} ({tv['ip']}):", "aan" if want else "uit",
                                      "gezet om", datetime.now().strftime("%H:%M:%S"))
                            except Exception as e:
                                print(f"TV {i + 1} ({tv['ip']}) niet bereikt:", e)
                except Exception as e:
                    print("Schema-fout:", e)
            else:
                self.last = {}                    # bij weer inschakelen direct opnieuw toepassen
            self.stop_ev.wait(20)


sched = TvScheduler()


class Server:
    def __init__(self):
        self.httpd = None

    @property
    def running(self):
        return self.httpd is not None

    def start(self):
        self.httpd = ThreadingHTTPServer(("0.0.0.0", int(CONFIG["port"])), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def load_settings():
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text())
        except Exception:
            return
        old_ip, old_id = saved.pop("tv_ip", None), saved.pop("tv_id", None)   # oude 1-TV-instellingen
        CONFIG.update(saved)
        if old_ip and "tvs" not in saved:
            CONFIG["tvs"][0].update(ip=old_ip, id=old_id if old_id is not None else 255, enabled=True)


def save_settings():
    SETTINGS_FILE.write_text(json.dumps(CONFIG, indent=2))


def address_help():
    base = f"http://{local_ip()}:{CONFIG['port']}"
    zones = "  (toont de vlakken)" if CONFIG.get("zones_enabled") else ""
    return (f"Voer in op de TV('s) (URL Launcher):  {base}{zones}\n"
            f"Altijd de vlakken:  /?role=zones\n"
            f"Losse rollen:  /?role=ns   /?role=posters   /?role=rss   /?role=content   /?role=html\n"
            f"Andere schermstand voor één TV:  voeg &orient=portrait_cw (of portrait_ccw / portrait / landscape) toe")


def run_gui():
    import tkinter as tk
    import webbrowser
    from tkinter import filedialog, messagebox, ttk

    server = Server()
    root = tk.Tk()
    root.title("NS + Posters + RSS webserver")
    pad = {"padx": 8, "pady": 4}

    # Onderbalk met Start-knop (altijd zichtbaar) + tabbladen die scrollen als het scherm klein is
    bottom = ttk.Frame(root)
    bottom.pack(side="bottom", fill="x")
    nb = ttk.Notebook(root)
    nb.pack(side="top", fill="both", expand=True)
    tabs = []

    def scroll_tab(title):
        outer = ttk.Frame(nb)
        nb.add(outer, text=title)
        canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))

        def wheel(e):                                   # scrollen met het muiswiel (Windows/Mac en Linux)
            if getattr(e, "num", None) == 4:
                canvas.yview_scroll(-1, "units")
            elif getattr(e, "num", None) == 5:
                canvas.yview_scroll(1, "units")
            elif e.delta:
                canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")

        def bind_wheel(_e):
            root.bind_all("<MouseWheel>", wheel)
            root.bind_all("<Button-4>", wheel)
            root.bind_all("<Button-5>", wheel)

        def unbind_wheel(_e):
            for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                root.unbind_all(ev)
        outer.bind("<Enter>", bind_wheel)
        outer.bind("<Leave>", unbind_wheel)
        tabs.append(inner)
        return inner

    tab1 = scroll_tab("Weergave")
    tab2 = scroll_tab("RSS-feeds")
    tabz = scroll_tab("Vlakken")
    tab3 = scroll_tab("TV's aan/uit")
    tab1.columnconfigure(1, weight=1)
    tabz.columnconfigure(0, weight=1)

    v = {
        "ns_seconds": tk.IntVar(value=CONFIG["ns_seconds"]),
        "poster_seconds": tk.IntVar(value=CONFIG["poster_seconds"]),
        "poster_folder": tk.StringVar(value=CONFIG["poster_folder"]),
        "html_seconds": tk.IntVar(value=CONFIG.get("html_seconds", 30)),
        "html_folder": tk.StringVar(value=CONFIG.get("html_folder", "")),
        "html_in_rotation": tk.BooleanVar(value=CONFIG.get("html_in_rotation", True)),
        "alternate": tk.BooleanVar(value=CONFIG["alternate"]),
        "mode": tk.StringVar(value=CONFIG["mode"]),
        "ns_url": tk.StringVar(value=CONFIG["ns_url"]),
        "api_key": tk.StringVar(value=CONFIG["api_key"]),
        "station": tk.StringVar(value=CONFIG["station"]),
        "port": tk.IntVar(value=CONFIG["port"]),
        "orientation": tk.StringVar(value=CONFIG["orientation"]),
        "rss_seconds": tk.IntVar(value=CONFIG["rss_seconds"]),
        "rss_max_items": tk.IntVar(value=CONFIG["rss_max_items"]),
        "rss_refresh_min": tk.IntVar(value=CONFIG["rss_refresh_min"]),
        "rss_in_rotation": tk.BooleanVar(value=CONFIG["rss_in_rotation"]),
        "zones_enabled": tk.BooleanVar(value=CONFIG.get("zones_enabled", False)),
        "tv_enabled": tk.BooleanVar(value=CONFIG["tv_enabled"]),
        "tv_on": tk.StringVar(value=CONFIG["tv_on"]),
        "tv_off": tk.StringVar(value=CONFIG["tv_off"]),
    }
    tv_vars = [{"enabled": tk.BooleanVar(value=tv["enabled"]),
                "ip": tk.StringVar(value=tv["ip"]),
                "id": tk.IntVar(value=tv["id"])} for tv in CONFIG["tvs"]]
    day_vars = [tk.BooleanVar(value=i in CONFIG["tv_days"]) for i in range(7)]

    def row(r, label, widget):
        ttk.Label(tab1, text=label).grid(row=r, column=0, sticky="w", **pad)
        widget.grid(row=r, column=1, columnspan=2, sticky="ew", **pad)

    row(0, "Duur NS-tijden (sec):", ttk.Spinbox(tab1, from_=1, to=3600, textvariable=v["ns_seconds"], width=8))
    row(1, "Duur per poster (sec):", ttk.Spinbox(tab1, from_=1, to=3600, textvariable=v["poster_seconds"], width=8))
    row(2, "", ttk.Checkbutton(tab1, text="Na elke poster/RSS-item terug naar NS-tijden", variable=v["alternate"]))

    ttk.Label(tab1, text="Map met posters:").grid(row=3, column=0, sticky="w", **pad)
    ttk.Entry(tab1, textvariable=v["poster_folder"], width=34).grid(row=3, column=1, sticky="ew", **pad)

    def browse():
        d = filedialog.askdirectory(initialdir=v["poster_folder"].get() or None)
        if d:
            v["poster_folder"].set(d)
    ttk.Button(tab1, text="Bladeren…", command=browse).grid(row=3, column=2, **pad)

    row(10, "Duur per HTML-programma (sec):", ttk.Spinbox(tab1, from_=1, to=3600, textvariable=v["html_seconds"], width=8))
    ttk.Label(tab1, text="Map met HTML-programma's:").grid(row=11, column=0, sticky="w", **pad)
    ttk.Entry(tab1, textvariable=v["html_folder"], width=34).grid(row=11, column=1, sticky="ew", **pad)

    def browse_html_folder():
        d = filedialog.askdirectory(initialdir=v["html_folder"].get() or None)
        if d:
            v["html_folder"].set(d)

    def add_html_files():
        files = filedialog.askopenfilenames(
            title="HTML-programma's toevoegen",
            filetypes=[("HTML-bestanden", "*.html *.htm"), ("Alle bestanden", "*.*")]
        )
        if not files:
            return
        folder_text = v["html_folder"].get().strip()
        if folder_text:
            folder = Path(folder_text)
        else:
            folder = Path.home() / "ns_html_programmas"
            v["html_folder"].set(str(folder))
        try:
            folder.mkdir(parents=True, exist_ok=True)
            copied = 0
            skipped = []
            for filename in files:
                src_file = Path(filename)
                if src_file.suffix.lower() not in HTML_EXT:
                    skipped.append(src_file.name)
                    continue
                shutil.copy2(src_file, folder / src_file.name)
                copied += 1
            msg = f"{copied} HTML-bestand(en) toegevoegd aan:\n{folder}"
            if skipped:
                msg += "\n\nOvergeslagen omdat het geen .html/.htm is:\n" + "\n".join(skipped)
            messagebox.showinfo("HTML toevoegen", msg)
        except Exception as e:
            messagebox.showerror("HTML toevoegen", f"Kon HTML-bestand(en) niet toevoegen:\n{e}")

    html_buttons = ttk.Frame(tab1)
    ttk.Button(html_buttons, text="Bladeren…", command=browse_html_folder).pack(side="left")
    ttk.Button(html_buttons, text="HTML-bestanden toevoegen…", command=add_html_files).pack(side="left", padx=4)
    html_buttons.grid(row=11, column=2, **pad)
    row(12, "", ttk.Checkbutton(tab1, text="HTML-programma's meeroteren in hoofdrotatie", variable=v["html_in_rotation"]))

    mode_frame = ttk.Frame(tab1)
    ttk.Radiobutton(mode_frame, text="NS-link tonen (iframe)", variable=v["mode"], value="iframe").pack(anchor="w")
    ttk.Radiobutton(mode_frame, text="Eigen bord via NS API (sleutel nodig)", variable=v["mode"], value="api").pack(anchor="w")
    row(4, "NS-weergave:", mode_frame)
    row(5, "NS-link:", ttk.Entry(tab1, textvariable=v["ns_url"]))
    row(6, "NS API-sleutel:", ttk.Entry(tab1, textvariable=v["api_key"], show="•"))
    row(7, "Stationscode (API):", ttk.Entry(tab1, textvariable=v["station"], width=8))
    row(8, "Poort:", ttk.Spinbox(tab1, from_=1024, to=65535, textvariable=v["port"], width=8))

    # --- Schermstand
    of = ttk.LabelFrame(tab1, text="Schermstand van de TV('s)")
    of.grid(row=9, column=0, columnspan=3, sticky="ew", **pad)
    for text, value in [
        ("Landschap (liggend)", "landscape"),
        ("Portret – de TV draait het beeld zelf (stel dit ook in het TV-menu in)", "portrait"),
        ("Portret – de pagina draait het beeld 90° rechtsom (TV zelf op liggend beeld)", "portrait_cw"),
        ("Portret – de pagina draait het beeld 90° linksom (TV zelf op liggend beeld)", "portrait_ccw"),
    ]:
        ttk.Radiobutton(of, text=text, variable=v["orientation"], value=value).pack(anchor="w", padx=6)

    # --- RSS (per feed een eigen indeling)
    rf = ttk.LabelFrame(tab2, text="RSS / Media-RSS (per feed een eigen indeling)")
    rf.grid(row=10, column=0, columnspan=3, sticky="ew", **pad)

    POS_LABELS = [("Automatisch (liggend links, staand boven)", "auto"), ("Links", "left"), ("Rechts", "right"),
                  ("Boven", "top"), ("Onder", "bottom"), ("Achtergrond (tekst over de afbeelding)", "background"),
                  ("Geen afbeelding", "none")]
    FIT_LABELS = [("Hele afbeelding tonen", "contain"), ("Bijsnijden en vullen", "cover")]
    ALIGN_LABELS = [("Links", "left"), ("Midden", "center"), ("Rechts", "right")]
    to_value = lambda labels, text: next((val for lab, val in labels if lab == text), labels[0][1])
    to_label = lambda labels, value: next((lab for lab, val in labels if val == value), labels[0][0])

    feeds = [normalize_feed(f) for f in CONFIG["rss_feeds"]]
    sel = {"i": None, "loading": False}

    # linkerkant: lijst met feeds
    left = ttk.Frame(rf)
    left.grid(row=0, column=0, sticky="ns", padx=6, pady=4)
    lb = tk.Listbox(left, height=7, width=28, exportselection=False)
    lb.pack(fill="both", expand=True)
    lbtn = ttk.Frame(left)
    lbtn.pack(fill="x", pady=2)

    # midden: instellingen van de gekozen feed
    fv = {
        "url": tk.StringVar(), "enabled": tk.BooleanVar(value=True),
        "image_pos": tk.StringVar(), "image_size": tk.IntVar(value=35), "image_fit": tk.StringVar(),
        "text_size": tk.IntVar(value=100), "text_align": tk.StringVar(),
        "show_source": tk.BooleanVar(value=True), "show_title": tk.BooleanVar(value=True),
        "show_text": tk.BooleanVar(value=True), "show_date": tk.BooleanVar(value=True),
    }
    ep = ttk.Frame(rf)
    ep.grid(row=0, column=1, sticky="nsew", padx=6, pady=4)
    ttk.Label(ep, text="Feed-link:").grid(row=0, column=0, sticky="w")
    url_entry = ttk.Entry(ep, textvariable=fv["url"], width=34)
    url_entry.grid(row=0, column=1, columnspan=2, sticky="ew", pady=2)
    ttk.Checkbutton(ep, text="Feed gebruiken", variable=fv["enabled"]).grid(row=1, column=1, sticky="w")
    ttk.Label(ep, text="Afbeelding:").grid(row=2, column=0, sticky="w")
    ttk.Combobox(ep, textvariable=fv["image_pos"], values=[l for l, _ in POS_LABELS], state="readonly",
                 width=30).grid(row=2, column=1, columnspan=2, sticky="w", pady=2)
    ttk.Label(ep, text="Afbeeldingsgrootte (%):").grid(row=3, column=0, sticky="w")
    ttk.Spinbox(ep, from_=5, to=80, increment=5, textvariable=fv["image_size"], width=6).grid(row=3, column=1, sticky="w")
    ttk.Label(ep, text="Passend maken:").grid(row=4, column=0, sticky="w")
    ttk.Combobox(ep, textvariable=fv["image_fit"], values=[l for l, _ in FIT_LABELS], state="readonly",
                 width=22).grid(row=4, column=1, sticky="w", pady=2)
    ttk.Label(ep, text="Tekstgrootte (%):").grid(row=5, column=0, sticky="w")
    ttk.Spinbox(ep, from_=40, to=250, increment=10, textvariable=fv["text_size"], width=6).grid(row=5, column=1, sticky="w")
    ttk.Label(ep, text="Tekst uitlijnen:").grid(row=6, column=0, sticky="w")
    ttk.Combobox(ep, textvariable=fv["text_align"], values=[l for l, _ in ALIGN_LABELS], state="readonly",
                 width=12).grid(row=6, column=1, sticky="w", pady=2)
    show_frame = ttk.Frame(ep)
    for text, key in [("Bron", "show_source"), ("Titel", "show_title"), ("Tekst", "show_text"), ("Datum", "show_date")]:
        ttk.Checkbutton(show_frame, text=text, variable=fv[key]).pack(side="left", padx=(0, 8))
    ttk.Label(ep, text="Tonen:").grid(row=7, column=0, sticky="w")
    show_frame.grid(row=7, column=1, columnspan=2, sticky="w")

    # eigen XML: als hier iets staat, wordt deze XML gebruikt in plaats van de link
    ttk.Label(ep, text="Eigen XML (ingevuld = deze XML gebruiken i.p.v. de link; leeg = link gebruiken):",
              wraplength=380, justify="left").grid(row=8, column=0, columnspan=3, sticky="w", pady=(8, 0))
    xml_frame = ttk.Frame(ep)
    xml_frame.grid(row=9, column=0, columnspan=3, sticky="nsew", pady=2)
    xml_text = tk.Text(xml_frame, height=9, width=52, wrap="none", undo=True, font="TkFixedFont")
    xml_sb = ttk.Scrollbar(xml_frame, orient="vertical", command=xml_text.yview)
    xml_text.configure(yscrollcommand=xml_sb.set)
    xml_text.pack(side="left", fill="both", expand=True)
    xml_sb.pack(side="right", fill="y")
    xml_btns = ttk.Frame(ep)
    xml_btns.grid(row=10, column=0, columnspan=3, sticky="w", pady=2)

    # rechts: schematisch voorbeeld van de indeling
    S = 200                                             # zijde van het voorbeeldvlak in pixels
    k = S / 256
    pv = tk.Canvas(rf, width=S, height=S, bg="#222222", highlightthickness=0)
    pv.grid(row=1, column=0, padx=6, pady=4)
    ttk.Label(rf, text="Voorbeeld: zo ongeveer ziet de kaart eruit\n(blauw = afbeelding, balkjes = tekst)",
              justify="left").grid(row=1, column=1, sticky="nw", padx=6, pady=8)

    def draw_preview(*_):
        pv.delete("all")
        portrait = v["orientation"].get() != "landscape"
        W, H = (S * 9 // 16, S) if portrait else (S, S * 9 // 16)
        ox, oy = (S - W) // 2, (S - H) // 2
        pv.create_rectangle(ox, oy, ox + W, oy + H, fill="#0b1b3a", outline="#888888")
        if sel["i"] is None or sel["i"] >= len(feeds):
            return
        f = feeds[sel["i"]]
        pos, frac = f["image_pos"], f["image_size"] / 100
        if pos == "auto":
            pos = "top" if portrait else "left"
        x0, y0, x1, y1 = ox, oy, ox + W, oy + H          # tekstvlak
        img = None
        if pos == "background":
            img = (ox, oy, ox + W, oy + H)
        elif pos == "left":
            img, x0 = (ox, oy, ox + W * frac, oy + H), ox + W * frac
        elif pos == "right":
            img, x1 = (ox + W * (1 - frac), oy, ox + W, oy + H), ox + W * (1 - frac)
        elif pos == "top":
            img, y0 = (ox, oy, ox + W, oy + H * frac), oy + H * frac
        elif pos == "bottom":
            img, y1 = (ox, oy + H * (1 - frac), ox + W, oy + H), oy + H * (1 - frac)
        if img:
            pv.create_rectangle(*img, fill="#1478be", outline="")
            pv.create_text((img[0] + img[2]) / 2, (img[1] + img[3]) / 2 if pos != "background" else oy + 10,
                           text="afbeelding", fill="white", font=("TkDefaultFont", 7))
        ts = f["text_size"] / 100
        rows = []
        if f["show_source"]:
            rows.append((3 * ts * k, 0.35, "#ffc917"))
        if f["show_title"]:
            rows += [(6 * ts * k, 0.9, "#ffffff"), (6 * ts * k, 0.6, "#ffffff")]
        if f["show_text"]:
            rows += [(3.5 * ts * k, 0.95, "#bbbbbb")] * 4 + [(3.5 * ts * k, 0.7, "#bbbbbb")]
        if f["show_date"]:
            rows.append((3 * ts * k, 0.25, "#888888"))
        total = sum(h + 3 * k for h, _, _ in rows)
        y = y0 + max(4, ((y1 - y0) - total) / 2)
        avail = x1 - x0 - 12
        for h, wfrac, col in rows:
            if y + h > y1 - 3:
                break
            wd = avail * wfrac
            xs = x0 + 6 + {"left": 0, "center": (avail - wd) / 2, "right": avail - wd}[f["text_align"]]
            pv.create_rectangle(xs, y, xs + wd, y + h, fill=col, outline="")
            y += h + 3 * k

    def list_text(f):
        name = f["url"] or ("(eigen XML)" if f["xml"] else "(nieuwe feed)")
        if f["xml"] and f["url"]:
            name += " [XML]"
        return ("✓ " if f["enabled"] else "✗ ") + name

    def refresh_list():
        lb.delete(0, "end")
        for f in feeds:
            lb.insert("end", list_text(f))
        if sel["i"] is not None and sel["i"] < len(feeds):
            lb.selection_set(sel["i"])
            lb.see(sel["i"])

    def load_sel():
        sel["loading"] = True
        f = feeds[sel["i"]] if sel["i"] is not None and sel["i"] < len(feeds) else normalize_feed({})
        fv["url"].set(f["url"])
        fv["enabled"].set(f["enabled"])
        fv["image_pos"].set(to_label(POS_LABELS, f["image_pos"]))
        fv["image_size"].set(f["image_size"])
        fv["image_fit"].set(to_label(FIT_LABELS, f["image_fit"]))
        fv["text_size"].set(f["text_size"])
        fv["text_align"].set(to_label(ALIGN_LABELS, f["text_align"]))
        for key in ("show_source", "show_title", "show_text", "show_date"):
            fv[key].set(f[key])
        xml_text.delete("1.0", "end")
        xml_text.insert("1.0", f["xml"])
        sel["loading"] = False
        draw_preview()

    def on_select(_event=None):
        picked = lb.curselection()
        if picked:
            sel["i"] = picked[0]
            load_sel()

    def on_change(*_):
        if sel["loading"] or sel["i"] is None or sel["i"] >= len(feeds):
            return
        try:                                            # tijdens het typen kan een getalveld even leeg zijn
            raw = {"url": fv["url"].get(), "enabled": fv["enabled"].get(),
                   "xml": xml_text.get("1.0", "end-1c"),
                   "image_pos": to_value(POS_LABELS, fv["image_pos"].get()), "image_size": fv["image_size"].get(),
                   "image_fit": to_value(FIT_LABELS, fv["image_fit"].get()), "text_size": fv["text_size"].get(),
                   "text_align": to_value(ALIGN_LABELS, fv["text_align"].get()),
                   **{key: fv[key].get() for key in ("show_source", "show_title", "show_text", "show_date")}}
        except tk.TclError:
            return
        feeds[sel["i"]] = normalize_feed(raw)
        refresh_list()
        draw_preview()

    for var in fv.values():
        var.trace_add("write", on_change)
    lb.bind("<<ListboxSelect>>", on_select)
    v["orientation"].trace_add("write", draw_preview)

    # wijzigingen in het XML-vak (na een korte pauze, zodat een plak-actie eerst is verwerkt)
    def xml_changed(_event=None):
        root.after(60, on_change)
    for ev in ("<KeyRelease>", "<FocusOut>", "<<Paste>>", "<<Cut>>"):
        xml_text.bind(ev, xml_changed)

    def xml_from_link():
        if sel["i"] is None or sel["i"] >= len(feeds):
            messagebox.showinfo("XML ophalen", "Voeg eerst een feed toe (knop Toevoegen) en vul de feed-link in.")
            return
        url = fv["url"].get().strip()
        if not url:
            messagebox.showinfo("XML ophalen", "Vul eerst de feed-link in.")
            return
        try:
            text = fetch_raw(url)
        except Exception as e:
            messagebox.showerror("XML ophalen", f"Kon de feed niet ophalen:\n{e}")
            return
        xml_text.delete("1.0", "end")
        xml_text.insert("1.0", text)
        on_change()

    def xml_clear():
        xml_text.delete("1.0", "end")
        on_change()

    ttk.Button(xml_btns, text="XML ophalen van de link", command=lambda: xml_from_link()).pack(side="left")
    ttk.Button(xml_btns, text="XML wissen", command=lambda: xml_clear()).pack(side="left", padx=4)

    def add_feed():
        feeds.append(normalize_feed({}))
        sel["i"] = len(feeds) - 1
        refresh_list()
        load_sel()
        url_entry.focus_set()

    def remove_feed():
        if sel["i"] is None or sel["i"] >= len(feeds):
            return
        del feeds[sel["i"]]
        sel["i"] = min(sel["i"], len(feeds) - 1) if feeds else None
        refresh_list()
        load_sel()

    def move_feed(step):
        i = sel["i"]
        if i is None or not 0 <= i + step < len(feeds):
            return
        feeds[i], feeds[i + step] = feeds[i + step], feeds[i]
        sel["i"] = i + step
        refresh_list()

    ttk.Button(lbtn, text="Toevoegen", command=add_feed).pack(side="left")
    ttk.Button(lbtn, text="Verwijderen", command=remove_feed).pack(side="left", padx=2)
    ttk.Button(lbtn, text="↑", width=3, command=lambda: move_feed(-1)).pack(side="left")
    ttk.Button(lbtn, text="↓", width=3, command=lambda: move_feed(1)).pack(side="left")

    # onderaan: instellingen voor alle feeds samen
    rs = ttk.Frame(rf)
    rs.grid(row=2, column=0, columnspan=3, sticky="w", padx=6, pady=4)
    ttk.Label(rs, text="Duur per item (sec):").pack(side="left")
    ttk.Spinbox(rs, from_=1, to=3600, textvariable=v["rss_seconds"], width=5).pack(side="left", padx=(2, 10))
    ttk.Label(rs, text="Max items per feed:").pack(side="left")
    ttk.Spinbox(rs, from_=1, to=50, textvariable=v["rss_max_items"], width=5).pack(side="left", padx=(2, 10))
    ttk.Label(rs, text="Verversen (min):").pack(side="left")
    ttk.Spinbox(rs, from_=1, to=1440, textvariable=v["rss_refresh_min"], width=5).pack(side="left", padx=(2, 10))
    rs2 = ttk.Frame(rf)
    rs2.grid(row=3, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 4))
    ttk.Checkbutton(rs2, text="RSS meeroteren in hoofdrotatie (adres zonder ?role=)",
                    variable=v["rss_in_rotation"]).pack(side="left")
    rf.columnconfigure(1, weight=1)
    refresh_list()
    if feeds:
        sel["i"] = 0
        lb.selection_set(0)
    load_sel()

    # --- Vlakken (schermindeling)
    ZONE_LABELS = [("NS-vertrektijden", "ns"), ("Posters", "posters"), ("RSS-items", "rss"),
                   ("HTML-programma's", "html"), ("Posters + RSS + HTML door elkaar", "content"),
                   ("NS + posters + RSS + HTML afwisselend", "all")]
    ZONE_SHORT = {"ns": "NS", "posters": "Posters", "rss": "RSS", "html": "HTML",
                  "content": "Posters+RSS+HTML", "all": "Alles"}
    ZONE_COLORS = {"ns": "#003082", "posters": "#1478be", "rss": "#2a6f4f", "html": "#5a5a5a",
                   "content": "#8a5a00", "all": "#6a3d8f"}

    zones_cfg = [normalize_zone(z) for z in CONFIG.get("zones", [])][:MAX_ZONES]
    while len(zones_cfg) < MAX_ZONES:
        zones_cfg.append(normalize_zone(PRESET_ZONES[-1]))
    zone_vars = [{"enabled": tk.BooleanVar(value=z["enabled"]),
                  "content": tk.StringVar(value=to_label(ZONE_LABELS, z["content"])),
                  "x": tk.DoubleVar(value=z["x"]), "y": tk.DoubleVar(value=z["y"]),
                  "w": tk.DoubleVar(value=z["w"]), "h": tk.DoubleVar(value=z["h"]),
                  "scale": tk.IntVar(value=int(z["scale"])),
                  "ns_url": tk.StringVar(value=z["ns_url"])} for z in zones_cfg]

    zf = ttk.LabelFrame(tabz, text="Scherm opdelen in vlakken")
    zf.grid(row=0, column=0, sticky="ew", **pad)
    zf.columnconfigure(0, weight=1)
    ttk.Checkbutton(zf, text="Vlakken gebruiken (het adres zonder ?role= toont dan de vlakken; "
                             "los kan altijd met /?role=zones)",
                    variable=v["zones_enabled"]).grid(row=0, column=0, sticky="w", padx=6, pady=2)
    ttk.Label(zf, text="Positie en afmeting zijn percentages van het scherm, gemeten zoals je het beeld ziet "
                       "(ook bij een staande schermstand). Elk vlak wisselt zijn eigen inhoud, los van de andere vlakken.",
              wraplength=520, justify="left").grid(row=1, column=0, sticky="w", padx=6, pady=2)

    for i, zvars in enumerate(zone_vars):
        zr = ttk.LabelFrame(zf, text=f"Vlak {i + 1}")
        zr.grid(row=2 + i, column=0, sticky="ew", padx=6, pady=3)
        top = ttk.Frame(zr)
        top.pack(fill="x", padx=4, pady=2)
        ttk.Checkbutton(top, text="Gebruiken", variable=zvars["enabled"]).pack(side="left")
        ttk.Label(top, text="Inhoud:").pack(side="left", padx=(10, 2))
        ttk.Combobox(top, textvariable=zvars["content"], values=[l for l, _ in ZONE_LABELS],
                     state="readonly", width=32).pack(side="left")
        nums = ttk.Frame(zr)
        nums.pack(fill="x", padx=4, pady=2)
        for label, key, lo, hi, inc in [("Links %", "x", 0, 100, 0.5), ("Boven %", "y", 0, 100, 0.5),
                                        ("Breedte %", "w", 1, 100, 0.5), ("Hoogte %", "h", 1, 100, 0.5),
                                        ("Tekstschaal %", "scale", 30, 300, 10)]:
            ttk.Label(nums, text=label).pack(side="left", padx=(0, 2))
            ttk.Spinbox(nums, from_=lo, to=hi, increment=inc, textvariable=zvars[key],
                        width=6).pack(side="left", padx=(0, 8))
        nsr = ttk.Frame(zr)
        nsr.pack(fill="x", padx=4, pady=(0, 3))
        ttk.Label(nsr, text="Eigen NS-link voor dit vlak (leeg = gewone NS-link):").pack(side="left")
        ttk.Entry(nsr, textvariable=zvars["ns_url"]).pack(side="left", fill="x", expand=True, padx=4)

    ZP = 320                                            # zijde van het voorbeeldvlak in pixels
    zpv = tk.Canvas(zf, width=ZP, height=ZP, bg="#222222", highlightthickness=0)
    zpv.grid(row=2 + MAX_ZONES, column=0, pady=6)

    def draw_zones(*_):
        zpv.delete("all")
        portrait = v["orientation"].get() != "landscape"
        W, H = (ZP * 9 / 16, ZP) if portrait else (ZP, ZP * 9 / 16)
        ox, oy = (ZP - W) / 2, (ZP - H) / 2
        zpv.create_rectangle(ox, oy, ox + W, oy + H, fill="#000000", outline="#888888")
        for i, zvars in enumerate(zone_vars):
            try:                                        # tijdens het typen kan een getalveld even leeg zijn
                if not zvars["enabled"].get():
                    continue
                z = normalize_zone({"x": zvars["x"].get(), "y": zvars["y"].get(), "w": zvars["w"].get(),
                                    "h": zvars["h"].get(), "scale": zvars["scale"].get(),
                                    "content": to_value(ZONE_LABELS, zvars["content"].get())})
            except tk.TclError:
                continue
            x0, y0 = ox + W * z["x"] / 100, oy + H * z["y"] / 100
            x1, y1 = x0 + W * z["w"] / 100, y0 + H * z["h"] / 100
            zpv.create_rectangle(x0, y0, x1, y1, fill=ZONE_COLORS[z["content"]], outline="#ffffff")
            zpv.create_text((x0 + x1) / 2, (y0 + y1) / 2, fill="white", font=("TkDefaultFont", 8),
                            text=f"{i + 1}: {ZONE_SHORT[z['content']]}")

    for zvars in zone_vars:
        for var in zvars.values():
            var.trace_add("write", draw_zones)
    v["orientation"].trace_add("write", draw_zones)

    def zones_preset():
        for zvars, z in zip(zone_vars, PRESET_ZONES):
            z = normalize_zone(z)
            zvars["enabled"].set(z["enabled"])
            zvars["content"].set(to_label(ZONE_LABELS, z["content"]))
            for key in ("x", "y", "w", "h"):
                zvars[key].set(z[key])
            zvars["scale"].set(int(z["scale"]))
            zvars["ns_url"].set(z["ns_url"])
        v["zones_enabled"].set(True)
        draw_zones()

    ttk.Button(zf, text="Voorbeeld laden: NS links (staand), posters rechtsboven, RSS rechtsonder (16:9-scherm)",
               command=zones_preset).grid(row=3 + MAX_ZONES, column=0, pady=(0, 6))
    draw_zones()

    # --- TV's aan/uit
    tv = ttk.LabelFrame(tab3, text="Samsung TV's automatisch aan/uit (via netwerk, MDC)")
    tv.grid(row=11, column=0, columnspan=3, sticky="ew", **pad)
    ttk.Checkbutton(tv, text="Aan/uit-schema gebruiken", variable=v["tv_enabled"]).grid(
        row=0, column=0, columnspan=4, sticky="w", padx=6, pady=2)
    for i, tvv in enumerate(tv_vars):
        f = ttk.Frame(tv)
        ttk.Checkbutton(f, text=f"TV {i + 1}", variable=tvv["enabled"], width=8).pack(side="left")
        ttk.Label(f, text="IP:").pack(side="left", padx=(8, 2))
        ttk.Entry(f, textvariable=tvv["ip"], width=16).pack(side="left")
        ttk.Label(f, text="Scherm-ID:").pack(side="left", padx=(8, 2))
        ttk.Spinbox(f, from_=0, to=255, textvariable=tvv["id"], width=5).pack(side="left")
        f.grid(row=1 + i, column=0, columnspan=4, sticky="w", padx=6, pady=2)
    ttk.Label(tv, text="Aan om (UU:MM):").grid(row=3, column=0, sticky="w", padx=6, pady=2)
    ttk.Entry(tv, textvariable=v["tv_on"], width=8).grid(row=3, column=1, sticky="w")
    ttk.Label(tv, text="Uit om (UU:MM):").grid(row=3, column=2, sticky="e", padx=6)
    ttk.Entry(tv, textvariable=v["tv_off"], width=8).grid(row=3, column=3, sticky="w")
    days_frame = ttk.Frame(tv)
    for i, name in enumerate(["Ma", "Di", "Wo", "Do", "Vr", "Za", "Zo"]):
        ttk.Checkbutton(days_frame, text=name, variable=day_vars[i]).pack(side="left", padx=2)
    ttk.Label(tv, text="Dagen:").grid(row=4, column=0, sticky="w", padx=6, pady=2)
    days_frame.grid(row=4, column=1, columnspan=3, sticky="w")

    def apply():
        try:
            parse_hm(v["tv_on"].get())
            parse_hm(v["tv_off"].get())
        except ValueError:
            messagebox.showwarning("Instellingen", "Gebruik de tijdnotatie UU:MM, bijvoorbeeld 08:30.")
            return False
        try:
            CONFIG.update(
                tv_enabled=v["tv_enabled"].get(),
                tvs=[{"enabled": t["enabled"].get(), "ip": t["ip"].get().strip(), "id": t["id"].get()}
                     for t in tv_vars],
                tv_on=v["tv_on"].get().strip(), tv_off=v["tv_off"].get().strip(),
                tv_days=[i for i, b in enumerate(day_vars) if b.get()],
                ns_seconds=max(1, v["ns_seconds"].get()), poster_seconds=max(1, v["poster_seconds"].get()),
                poster_folder=v["poster_folder"].get().strip(),
                html_seconds=max(1, v["html_seconds"].get()),
                html_folder=v["html_folder"].get().strip(),
                html_in_rotation=v["html_in_rotation"].get(),
                alternate=v["alternate"].get(),
                mode=v["mode"].get(), ns_url=v["ns_url"].get().strip(), api_key=v["api_key"].get().strip(),
                station=v["station"].get().strip() or "DT", port=v["port"].get(),
                rss_feeds=[normalize_feed(f) for f in feeds if f["url"].strip() or f["xml"].strip()],
                rss_seconds=max(1, v["rss_seconds"].get()), rss_max_items=max(1, v["rss_max_items"].get()),
                rss_refresh_min=max(1, v["rss_refresh_min"].get()), rss_in_rotation=v["rss_in_rotation"].get(),
                zones_enabled=v["zones_enabled"].get(),
                zones=[normalize_zone({"enabled": z["enabled"].get(),
                                       "content": to_value(ZONE_LABELS, z["content"].get()),
                                       "x": z["x"].get(), "y": z["y"].get(), "w": z["w"].get(), "h": z["h"].get(),
                                       "scale": z["scale"].get(), "ns_url": z["ns_url"].get()})
                       for z in zone_vars],
                orientation=v["orientation"].get())
        except tk.TclError:
            messagebox.showwarning("Instellingen",
                                   "Controleer de getallen (duur, aantallen, vlak-afmetingen, scherm-ID en poort).")
            return False
        save_settings()
        if rss.running:
            rss.refresh_now()                      # nieuwe feed-links/XML direct ophalen
        return True

    def tv_test(on):
        if not apply():
            return
        lines = []
        for i, t in enumerate(CONFIG["tvs"]):
            if not t["enabled"]:
                continue
            try:
                mdc_power(t, on)
                lines.append(f"TV {i + 1} ({t['ip']}): commando verstuurd")
            except Exception as e:
                lines.append(f"TV {i + 1} ({t['ip']}): GEEN verbinding ({e})")
        messagebox.showinfo("Samsung " + ("aan" if on else "uit"),
                            "\n".join(lines) or "Geen TV aangevinkt.")

    def rss_test():
        if not apply():
            return
        lines = []
        for e in feed_entries():
            label = (e["url"] or "(eigen XML)") + (" [eigen XML]" if e["xml"] and e["url"] else "")
            try:
                items = load_feed(e)
                n_img = sum(1 for it in items if it["image_src"])
                lines.append(f"{label}\n   → {len(items)} items, {n_img} met afbeelding")
            except Exception as ex:
                lines.append(f"{label}\n   → FOUT: {ex}")
        messagebox.showinfo("RSS-test", "\n".join(lines) or "Geen feed-links of XML ingevuld.")

    ttk.Button(rs2, text="Test feeds", command=rss_test).pack(side="left", padx=12)

    test_frame = ttk.Frame(tv)
    ttk.Button(test_frame, text="Test: alle aan", command=lambda: tv_test(True)).pack(side="left", padx=4)
    ttk.Button(test_frame, text="Test: alle uit", command=lambda: tv_test(False)).pack(side="left", padx=4)
    test_frame.grid(row=5, column=0, columnspan=4, sticky="w", padx=6, pady=4)

    status = tk.StringVar(value="Server staat uit.")
    ttk.Label(bottom, textvariable=status, font=("TkDefaultFont", 10, "bold"), justify="left",
              wraplength=560).pack(side="bottom", anchor="w", **pad)

    def save_clicked():
        if apply():
            status.set("Opgeslagen (actief bij de volgende wisseling)." if server.running else "Opgeslagen.")

    def toggle():
        if server.running:
            server.stop()
            sched.stop()
            rss.stop()
            toggle_btn.config(text="▶ Start server")
            status.set("Server staat uit.")
            return
        if not apply():
            return
        try:
            server.start()
        except OSError as e:
            messagebox.showerror("Server", f"Kon de server niet starten:\n{e}")
            return
        sched.start()
        rss.start()
        toggle_btn.config(text="■ Stop server")
        status.set(address_help())

    def preview():
        if server.running:
            webbrowser.open(f"http://127.0.0.1:{CONFIG['port']}")

    btns = ttk.Frame(bottom)
    ttk.Button(btns, text="Opslaan", command=save_clicked).pack(side="left", padx=4)
    toggle_btn = ttk.Button(btns, text="▶ Start server", command=toggle)
    toggle_btn.pack(side="left", padx=4)
    ttk.Button(btns, text="Voorbeeld in browser", command=preview).pack(side="left", padx=4)
    btns.pack(side="bottom", pady=4)
    ttk.Separator(bottom).pack(side="top", fill="x")

    # Venster nooit hoger/breder dan het scherm; wat niet past, scrolt in het tabblad
    root.update_idletasks()
    need_w = max(t.winfo_reqwidth() for t in tabs) + 40
    need_h = max(t.winfo_reqheight() for t in tabs) + 40 + bottom.winfo_reqheight()
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry("%dx%d" % (min(need_w, sw - 60), min(need_h, sh - 140)))
    root.minsize(460, 320)

    def on_close():
        server.stop()
        sched.stop()
        rss.stop()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


def run_headless():
    server = Server()
    server.start()
    sched.start()
    rss.start()
    print("Server draait.\n" + address_help() + "\n(Ctrl+C om te stoppen)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.stop()
        sched.stop()
        rss.stop()


if __name__ == "__main__":
    load_settings()
    if "--headless" in sys.argv:
        run_headless()
    else:
        run_gui()