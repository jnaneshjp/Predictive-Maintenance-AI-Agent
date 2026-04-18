"""
╔══════════════════════════════════════════════════════════════════╗
║  PREDICTIVE MAINTENANCE AGENT v2  +  SMART WEB UI              ║
║  Hack Malenadu '26  |  Jnanik AI Track                         ║
╠══════════════════════════════════════════════════════════════════╣
║  CAVE FEATURES (caveman translation):                           ║
║    BOOK MAINTENANCE  → man draw on rock: problem + day         ║
║    AI HELPER CHAT   → small brain talk on right side           ║
║    SOLUTION MEMORY  → tribe remember fix → suggest again       ║
║    WEEKLY CHECKLIST → chief give task list, mark done          ║
║    PREDICT FAILURE  → smoke signal BEFORE fire come            ║
╠══════════════════════════════════════════════════════════════════╣
║  CAVE DOOR FIX (caveman fix broke thing):                       ║
║    OLD: check big hut → if no hut → KILL TRIBE (bad!)          ║
║    NEW: open cave door FIRST → check hut → warn only (good!)   ║
║    OLD: cave door close when restart (address in use cave)      ║
║    NEW: cave reuse same fire pit, no "already taken" yell       ║
║    OLD: browser ask permission → cave no answer → browser sad   ║
║    NEW: cave send Content-Length:0 → browser happy fast         ║
╠══════════════════════════════════════════════════════════════════╣
║  HOW TRIBE RUN CAVE NOW:                                        ║
║    export GEMINI_API_KEY=sk-ant-...                          ║
║    python agent_web_additional.py   ← start cave FIRST         ║
║    npm start                        ← then wake big hut         ║
║                                                                  ║
║  Cave door  → http://localhost:5001  (always open!)             ║
║  Big hut    → http://localhost:3000  (wake with npm)            ║
╚══════════════════════════════════════════════════════════════════╝
"""

import asyncio, json, math, sys, time, threading, urllib.request, urllib.error
import datetime, sqlite3, os
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

# ── CONFIG ─────────────────────────────────────────────────────────────
HACKATHON_URL  = "http://localhost:3000"
AGENT_UI_PORT  = 5001
MACHINES       = ["CNC_01", "CNC_02", "PUMP_03", "CONVEYOR_04"]
FEATURES       = ["temperature_C", "vibration_mm_s", "rpm", "current_A"]
DB_PATH        = "maintenance.db"
GEMINI_KEY  = os.environ.get("GEMINI_API_KEY", "AIzaSyAeAvIF7-POycBEXZTxfTjTJnB7dZkQRJg")

ALPHA          = 0.3

CUSUM_K        = 0.5
CUSUM_H        = 4.5
SPIKE_SIGMA    = 2.2
PERSIST_MIN    = 3
ALERT_COOLDOWN = 45

# ── SHARED STATE ────────────────────────────────────────────────────────
shared = {
    mid: {
        "machine_id": mid,
        "risk_score": 0.0, "risk_level": "NORMAL", "status": "CONNECTING",
        "last_reading": {}, "ema": {}, "anomalies": [], "ml_label": "—",
        "ml_score": 0.0, "explanation": "Connecting…", "streak": 0,
        "last_updated": "—", "cusum": {}, "baseline": {}, "alert_count": 0,
    }
    for mid in MACHINES
}
alert_log    = deque(maxlen=50)
risk_history = {mid: deque(maxlen=120) for mid in MACHINES}  # NEW: for predictions
lock         = threading.Lock()

# ── COLORS ─────────────────────────────────────────────────────────────
R="\033[91m"; Y="\033[93m"; G="\033[92m"; C="\033[96m"
DIM="\033[2m"; RST="\033[0m"; BOLD="\033[1m"

def ts(): return datetime.datetime.now().strftime("%H:%M:%S")
def log(c,t,m): print(f"{DIM}{ts()}{RST} {c}{BOLD}[{t}]{RST} {m}")

# ══════════════════════════════════════════════════════════════════════
#  DATABASE  (cave tribe memory rock)
# ══════════════════════════════════════════════════════════════════════
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS bookings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        machine_id TEXT NOT NULL,
        problem TEXT NOT NULL,
        scheduled_date TEXT NOT NULL,
        status TEXT DEFAULT 'PENDING',
        solution TEXT,
        created_at TEXT DEFAULT (datetime('now'))
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS checklist (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        machine_id TEXT NOT NULL,
        task TEXT NOT NULL,
        week_label TEXT NOT NULL,
        done INTEGER DEFAULT 0,
        done_at TEXT
    )""")
    conn.commit(); conn.close()
    log(G, "DB", f"Database ready → {DB_PATH}")

def db_week():
    now = datetime.datetime.now()
    return f"{now.year}-W{now.isocalendar()[1]:02d}"

DEFAULT_TASKS = {
    "CNC":      ["Check coolant level", "Inspect tool holders", "Clean chip tray",
                 "Check spindle bearing noise", "Lubricate guide rails",
                 "Verify cutting tool sharpness", "Check hydraulic pressure"],
    "PUMP":     ["Inspect seal condition", "Check bearing temperature",
                 "Verify flow rate", "Inspect inlet/outlet valves",
                 "Check lubrication reservoir", "Test pressure relief valve"],
    "CONVEYOR": ["Inspect belt for wear/tears", "Check belt tension",
                 "Lubricate drive chain", "Inspect all rollers",
                 "Verify belt tracking alignment", "Check motor mount bolts"],
}

def db_ensure_checklist(week):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    for mid in MACHINES:
        existing = c.execute("SELECT COUNT(*) FROM checklist WHERE machine_id=? AND week_label=?",
                             (mid, week)).fetchone()[0]
        if existing == 0:
            mtype = "CNC" if "CNC" in mid else "PUMP" if "PUMP" in mid else "CONVEYOR"
            tasks = DEFAULT_TASKS.get(mtype, DEFAULT_TASKS["CNC"])
            for task in tasks:
                c.execute("INSERT INTO checklist (machine_id, task, week_label) VALUES (?,?,?)",
                          (mid, task, week))
    conn.commit(); conn.close()

def db_get_checklist(week):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    rows = c.execute(
        "SELECT id, machine_id, task, done, done_at FROM checklist WHERE week_label=? ORDER BY machine_id, id",
        (week,)
    ).fetchall()
    conn.close()
    result = {}
    for row in rows:
        mid = row[1]
        result.setdefault(mid, []).append({"id": row[0], "task": row[2], "done": bool(row[3]), "done_at": row[4]})
    return result

def db_toggle_checklist(item_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    row = c.execute("SELECT done FROM checklist WHERE id=?", (item_id,)).fetchone()
    if row:
        new_done = 0 if row[0] else 1
        done_at = datetime.datetime.now().isoformat() if new_done else None
        c.execute("UPDATE checklist SET done=?, done_at=? WHERE id=?", (new_done, done_at, item_id))
        conn.commit()
    conn.close()

def db_add_booking(machine_id, problem, scheduled_date):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT INTO bookings (machine_id, problem, scheduled_date) VALUES (?,?,?)",
              (machine_id, problem, scheduled_date))
    new_id = c.lastrowid
    conn.commit(); conn.close()
    return new_id

def db_get_bookings():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    rows = c.execute(
        "SELECT id, machine_id, problem, scheduled_date, status, solution, created_at FROM bookings ORDER BY id DESC"
    ).fetchall()
    conn.close()
    return [{"id": r[0], "machine_id": r[1], "problem": r[2], "scheduled_date": r[3],
             "status": r[4], "solution": r[5], "created_at": r[6]} for r in rows]

def db_add_solution(booking_id, solution_text):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("UPDATE bookings SET status='FIXED', solution=? WHERE id=?", (solution_text, booking_id))
    conn.commit(); conn.close()

def db_get_solutions(limit=20):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    rows = c.execute(
        "SELECT machine_id, problem, solution, scheduled_date FROM bookings WHERE solution IS NOT NULL ORDER BY id DESC LIMIT ?",
        (limit,)
    ).fetchall()
    conn.close()
    return [{"machine_id": r[0], "problem": r[1], "solution": r[2], "date": r[3]} for r in rows]

def db_suggest_solutions(problem_text, machine_id=""):
    """Cave brain find similar old fix — word overlap scoring"""
    solutions = db_get_solutions(limit=50)
    if not solutions:
        return []
    words = set(problem_text.lower().split())
    scored = []
    for sol in solutions:
        sol_words = set(sol["problem"].lower().split())
        overlap = len(words & sol_words)
        bonus = 2 if sol["machine_id"] == machine_id else 0
        score = overlap + bonus
        if score > 0:
            scored.append({**sol, "match_score": score})
    scored.sort(key=lambda x: x["match_score"], reverse=True)
    return scored[:3]

# ══════════════════════════════════════════════════════════════════════
#  PREDICTION ENGINE  (smoke signal before fire)
# ══════════════════════════════════════════════════════════════════════
def predict_failure(mid):
    with lock:
        scores = list(risk_history[mid])
    if len(scores) < 15:
        return {"status": "INSUFFICIENT_DATA", "message": "Need more readings…"}
    arr = np.array(scores[-60:])  # last 60 readings
    x = np.arange(len(arr))
    slope, intercept = np.polyfit(x, arr, 1)
    current = float(arr[-1])
    trend = "RISING" if slope > 0.05 else "FALLING" if slope < -0.05 else "STABLE"
    if current >= 80:
        return {"status": "CRITICAL", "trend": trend, "current": round(current, 1),
                "message": "Machine already critical! Act now!", "minutes_to_critical": 0}
    if slope <= 0.05:
        return {"status": "STABLE", "trend": trend, "current": round(current, 1),
                "message": "Machine healthy, trend flat or improving.", "minutes_to_critical": None}
    readings_to_80 = (80 - current) / slope
    minutes = round(readings_to_80 / 60, 1)
    if minutes < 0:
        return {"status": "STABLE", "trend": trend, "current": round(current, 1),
                "message": "Machine stable.", "minutes_to_critical": None}
    urgency = "URGENT" if minutes < 30 else "WATCH" if minutes < 120 else "LOW"
    return {
        "status": urgency, "trend": trend, "current": round(current, 1),
        "slope": round(slope, 4),
        "minutes_to_critical": minutes,
        "message": f"⚠ Predicted critical in ~{minutes} min at current trend."
    }

def get_all_predictions():
    return {mid: predict_failure(mid) for mid in MACHINES}

# ══════════════════════════════════════════════════════════════════════
#  CLAUDE AI CHAT  (tiny brain in box, answer question)
# ══════════════════════════════════════════════════════════════════════
#  ML MODEL  (smart rock, learn machine behavior)
# ══════════════════════════════════════════════════════════════════════
class MachineModel:
    def __init__(self, mid):
        self.mid=mid; self.model=IsolationForest(contamination=0.05,n_estimators=150,random_state=42)
        self.scaler=StandardScaler(); self.trained=False; self.stats={}
    def _mat(self,rows): return np.array([[r.get(f,0.) for f in FEATURES] for r in rows],dtype=float)
    def train(self,history):
        if len(history)<20: return "SKIP"
        X_raw=self._mat(history); X=self.scaler.fit_transform(X_raw)
        self.model.fit(X); self.trained=True
        for i,f in enumerate(FEATURES):
            c=X_raw[:,i]; self.stats[f]={"mean":float(np.mean(c)),"std":float(np.std(c)) or 1.,
                           "p5":float(np.percentile(c,5)),"p95":float(np.percentile(c,95))}
        return f"OK ({len(history)} samples)"
    def predict(self,r):
        if not self.trained: return {"is_anomaly":False,"ml_label":"UNTRAINED","score":0.}
        X=self.scaler.transform(self._mat([r])); lbl=self.model.predict(X)[0]
        raw=float(self.model.score_samples(X)[0]); pct=float(np.clip(-raw*120,0,100))
        return {"is_anomaly":lbl==-1,"ml_label":"ANOMALY" if lbl==-1 else "NORMAL","score":round(pct,1),"raw":round(raw,4)}
    def sigmas(self,r):
        return {f:round(abs(r.get(f,0)-self.stats.get(f,{}).get("mean",0))/(self.stats.get(f,{}).get("std",1) or 1),2) for f in FEATURES}

# ══════════════════════════════════════════════════════════════════════
#  MACHINE STATE
# ══════════════════════════════════════════════════════════════════════
class MachineState:
    def __init__(self,mid,baseline,model):
        self.mid=mid; self.baseline=baseline; self.model=model
        self.ema={}; self.cusum={}; self.streak=0; self.risk=0.
        self.last_alert=0.; self.status="LIVE"; self.last_seen=time.time()
    def update_ema(self,r):
        for f in FEATURES:
            v=float(r.get(f,0)); self.ema[f]=ALPHA*v+(1-ALPHA)*self.ema.get(f,v)
    def update_cusum(self):
        for f in FEATURES:
            v=self.ema.get(f,0); b=self.baseline.get(f,{})
            mean=b.get("mean",0); std=b.get("std",1) or 1
            z=(v-mean)/std; c=self.cusum.setdefault(f,{"pos":0.,"neg":0.})
            c["pos"]=max(0.,c["pos"]+z-CUSUM_K); c["neg"]=max(0.,c["neg"]-z-CUSUM_K)
    def analyze(self,r):
        self.update_ema(r); self.update_cusum(); self.last_seen=time.time()
        spikes,drifts=[],[]
        for f in FEATURES:
            v=self.ema.get(f,0); b=self.baseline.get(f,{})
            mean=b.get("mean",0); std=b.get("std",1) or 1; sigma=abs(v-mean)/std
            if sigma>=SPIKE_SIGMA:
                spikes.append({"type":"SPIKE","field":f,"value":round(v,2),"mean":round(mean,2),"sigma":round(sigma,2),"band":f"{b.get('p5',0):.1f}–{b.get('p95',0):.1f}"})
        for f,c in self.cusum.items():
            if c["pos"]>CUSUM_H or c["neg"]>CUSUM_H:
                drifts.append({"type":"DRIFT","field":f,"direction":"UP" if c["pos"]>CUSUM_H else "DOWN","cusum":round(max(c["pos"],c["neg"]),2)})
        all_f={a["field"] for a in spikes+drifts}; compound=len(all_f)>=2
        ml=self.model.predict(r); fi=self.model.sigmas(r)
        score=0.
        for s in spikes: score+=s["sigma"]*10
        if drifts: score+=20.
        if compound: score*=1.5
        if ml["is_anomaly"]: score+=30.
        if time.time()-self.last_seen>20: score=85.; self.status="DATA_ABSENT"
        score=min(100.,score); self.risk=score
        if score>60: self.streak+=1
        else: self.streak=max(0,self.streak-1)
        anomalies=spikes+drifts
        if compound: anomalies.append({"type":"COMPOUND","fields":sorted(list(all_f))})
        level=risk_level(score)
        should_alert=(self.streak>=PERSIST_MIN and score>60 and (time.time()-self.last_alert)>ALERT_COOLDOWN)
        return {"machine_id":self.mid,"risk_score":round(score,1),"risk_level":level,
                "anomalies":anomalies,"ml_result":ml,"feature_importance":fi,
                "ema_values":{k:round(v,3) for k,v in self.ema.items()},
                "baseline":self.baseline,"cusum":{k:{"pos":round(v["pos"],2),"neg":round(v["neg"],2)} for k,v in self.cusum.items()},
                "status":self.status,"streak":self.streak,"should_alert":should_alert}

def risk_level(s):
    return "NORMAL" if s<=30 else "WATCH" if s<=60 else "WARNING" if s<=80 else "CRITICAL"

# ══════════════════════════════════════════════════════════════════════
#  HTTP HELPERS
# ══════════════════════════════════════════════════════════════════════
def http_get(url):
    try:
        req=urllib.request.Request(url,headers={"Accept":"application/json"})
        with urllib.request.urlopen(req,timeout=10) as r: return json.loads(r.read())
    except Exception as e:
        log(Y,"HTTP",f"GET {url.split('/')[-1]} failed: {e}"); return None

def http_post(url,body):
    try:
        data=json.dumps(body,default=str).encode()
        req=urllib.request.Request(url,data=data,headers={"Content-Type":"application/json","Accept":"application/json"},method="POST")
        with urllib.request.urlopen(req,timeout=8) as r: return json.loads(r.read())
    except Exception as e:
        log(Y,"HTTP",f"POST {url.split('/')[-1]} failed: {e}"); return None

def explain(result):
    anom=result.get("anomalies",[]); score=result.get("risk_score",0)
    mid=result.get("machine_id",""); ml=result.get("ml_result",{})
    if not anom: return f"{mid}: All sensors nominal — within baseline parameters."
    sf={a["field"] for a in anom if a.get("type")=="SPIKE"}
    df={a["field"] for a in anom if a.get("type")=="DRIFT"}
    cmp=any(a.get("type")=="COMPOUND" for a in anom)
    hdr=("⚠ CRITICAL — HALT RECOMMENDED." if score>=80 else "⚠ WARNING — Maintenance within 2h." if score>=60 else "WATCH — Monitor.")
    ht="temperature_C" in(sf|df); hv="vibration_mm_s" in(sf|df); hc="current_A" in(sf|df)
    if cmp and ht and hv and hc: det="Multi-sensor compound: temp+vibration+current → motor seizure risk."
    elif ht and hc: det="Thermal+current anomaly → cooling failure. Check coolant+motor windings."
    elif hv and ht: det="Vibration+thermal → bearing stress+friction. Lubricate+inspect bearings."
    elif hv and df: det="CUSUM drift: progressive bearing degradation. Plan inspection 6–8h."
    elif hv: det="Vibration anomaly → possible rotor imbalance or bearing wear."
    elif ht and df: det="Slow thermal drift → coolant blockage forming. Flush cooling circuit."
    elif ht: det="Elevated temp → check ventilation and coolant flow."
    elif hc: det="Current anomaly → inspect electrical connections and load."
    else: det="Sensor deviations detected. Schedule inspection."
    ml_s=f" [ML: {ml.get('score',0):.0f}% confidence]" if ml.get("is_anomaly") else ""
    return f"{hdr} {det}{ml_s}"

def fire_alert(result,expl):
    anom=result.get("anomalies",[])
    body={"machine_id":result["machine_id"],"risk_score":result["risk_score"],"risk_level":result["risk_level"],
          "message":expl,"explanation":expl,
          "anomaly_type":("COMPOUND" if any(a.get("type")=="COMPOUND" for a in anom) else "SPIKE" if any(a.get("type")=="SPIKE" for a in anom) else "DRIFT"),
          "anomalies":anom,"ml_label":result.get("ml_result",{}).get("ml_label",""),
          "ml_score":result.get("ml_result",{}).get("score",0),
          "sensors":{f:{"ema":result["ema_values"].get(f),"sigma":result["feature_importance"].get(f),"baseline":result["baseline"].get(f,{})} for f in FEATURES},
          "timestamp":datetime.datetime.now().isoformat()}
    http_post(f"{HACKATHON_URL}/alert",body)
    color=R if result["risk_level"]=="CRITICAL" else Y
    log(color,"ALERT",f"{result['machine_id']} risk={result['risk_score']} {result['risk_level']}")
    with lock:
        alert_log.appendleft({**body,"fired_at":ts()})
        shared[result["machine_id"]]["alert_count"]+=1

def fire_maintenance(mid,score,expl):
    sch=(datetime.datetime.now()+datetime.timedelta(hours=2)).isoformat()
    body={"machine_id":mid,"risk_score":score,"risk_level":risk_level(score),"reason":expl,"scheduled_for":sch,"priority":1 if score>=80 else 2}
    resp=http_post(f"{HACKATHON_URL}/schedule-maintenance",body)
    if resp: log(R,"MAINTENANCE",f"Scheduled {mid} @ {sch}")

def update_shared(mid,result,expl,reading):
    with lock:
        shared[mid].update({"machine_id":mid,"risk_score":result["risk_score"],"risk_level":result["risk_level"],
            "status":result["status"],"last_reading":reading,"ema":result["ema_values"],
            "anomalies":result["anomalies"],"ml_label":result["ml_result"]["ml_label"],
            "ml_score":result["ml_result"]["score"],"explanation":expl,
            "streak":result["streak"],"cusum":result["cusum"],"baseline":result["baseline"],"last_updated":ts()})
        risk_history[mid].append(result["risk_score"])  # NEW: track for predictions

def _stream_thread(mid,state,scheduled_set):
    url=f"{HACKATHON_URL}/stream/{mid}"; backoff=2
    while True:
        try:
            log(C,"STREAM",f"Connecting {mid} → {url}")
            req=urllib.request.Request(url,headers={"Accept":"text/event-stream","Cache-Control":"no-cache"})
            with urllib.request.urlopen(req,timeout=60) as resp:
                backoff=2
                for raw_line in resp:
                    line=raw_line.decode("utf-8",errors="replace").rstrip("\r\n")
                    if not line.startswith("data:"): continue
                    data_str=line[5:].strip()
                    if not data_str: continue
                    try: reading=json.loads(data_str)
                    except: continue
                    result=state.analyze(reading); expl=explain(result)
                    update_shared(mid,result,expl,reading)
                    score=result["risk_score"]; level=result["risk_level"]
                    col=(R if level=="CRITICAL" else Y if level in("WARNING","WATCH") else G)
                    tags=" ".join(f"[{a['type']}:{a.get('field','')}]" for a in result["anomalies"] if a.get("type")!="COMPOUND")
                    print(f"{DIM}{ts()}{RST} {C}{mid:<12}{RST} T={reading.get('temperature_C','?'):.1f} V={reading.get('vibration_mm_s','?'):.2f} RPM={reading.get('rpm','?'):4} I={reading.get('current_A','?'):.2f} │ {col}RISK={score:5.1f} {level:8}{RST} streak={result['streak']:2} ML={result['ml_result']['ml_label']}"+(f" {R}{tags}{RST}" if tags else ""))
                    if result["should_alert"]:
                        state.last_alert=time.time(); fire_alert(result,expl)
                        if level=="CRITICAL" and mid not in scheduled_set:
                            scheduled_set.add(mid); fire_maintenance(mid,score,expl)
                    elif level not in("CRITICAL","WARNING"): scheduled_set.discard(mid)
        except Exception as e:
            log(Y,"STREAM",f"{mid} error: {e}. Retry in {backoff}s")
            with lock: shared[mid]["status"]="RECONNECTING"
        time.sleep(backoff); backoff=min(backoff*2,30)

def baseline_from(history):
    bl={}
    for f in FEATURES:
        vals=[float(d[f]) for d in history if f in d]
        if vals:
            arr=np.array(vals)
            bl[f]={"mean":float(np.mean(arr)),"std":float(np.std(arr)) or 1.,"p5":float(np.percentile(arr,5)),"p95":float(np.percentile(arr,95))}
        else: bl[f]={"mean":0.,"std":1.,"p5":0.,"p95":100.}
    return bl

def get_history(mid):
    data=http_get(f"{HACKATHON_URL}/history/{mid}")
    if isinstance(data,list): return data
    if isinstance(data,dict):
        for k in("data","history","readings",mid):
            if k in data and isinstance(data[k],list): return data[k]
    return []

# ══════════════════════════════════════════════════════════════════════
#  WEB UI  (cave painting, very big, very pretty)
# ══════════════════════════════════════════════════════════════════════
HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>PredictiveMaint v2 — Smart Agent</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@400;700;900&family=Share+Tech+Mono&family=Rajdhani:wght@400;600;700&display=swap" rel="stylesheet"/>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#020408;--surface:#080e18;--card:#0b1421;--card2:#0f1d2e;
  --border:#1a3050;--bhi:#2a4570;
  --amber:#f59e0b;--amber2:#b87a0a;--amberG:#f59e0b33;
  --cyan:#00d4ff;--cyan2:#0099bb;
  --ok:#22c55e;--okG:#22c55e33;
  --watch:#eab308;--watchG:#eab30833;
  --warn:#f97316;--warnG:#f9731633;
  --crit:#ef4444;--critG:#ef444433;
  --txt:#e2eaf5;--muted:#5a7a99;--data:#94b8d4;--lbl:#3a5572;
  --hud:'Orbitron',sans-serif;--mono:'Share Tech Mono',monospace;--ui:'Rajdhani',sans-serif;
}
body{background:var(--bg);color:var(--txt);font-family:var(--ui);min-height:100vh;
background-image:linear-gradient(rgba(0,212,255,.025)1px,transparent 1px),linear-gradient(90deg,rgba(0,212,255,.025)1px,transparent 1px);
background-size:40px 40px;}

/* TOPBAR */
.top{display:flex;align-items:center;justify-content:space-between;padding:0 20px;
height:58px;background:linear-gradient(180deg,#0a141f,#060d15);
border-bottom:1px solid var(--border);position:sticky;top:0;z-index:100;gap:12px;}
.top::after{content:'';position:absolute;bottom:0;left:0;right:0;height:1px;
background:linear-gradient(90deg,transparent,var(--amber),var(--cyan),transparent);opacity:.4;}
.logo{display:flex;align-items:center;gap:10px}
.logo-text .p{font-family:var(--hud);font-size:13px;font-weight:700;color:var(--amber);letter-spacing:1px}
.logo-text .s{font-family:var(--mono);font-size:8px;color:var(--muted);letter-spacing:2px;margin-top:2px}
.clock{font-family:var(--mono);font-size:20px;color:var(--cyan);letter-spacing:3px;text-shadow:0 0 10px var(--cyan2)}
.hstats{display:flex;gap:16px;align-items:center}
.hs{display:flex;flex-direction:column;align-items:center;gap:1px}
.hs-v{font-family:var(--hud);font-size:18px;font-weight:700;color:var(--crit);line-height:1}
.hs-v.w{color:var(--warn)}.hs-v.g{color:var(--ok)}
.hs-l{font-family:var(--mono);font-size:8px;color:var(--muted);letter-spacing:1px}
.sysst{display:flex;align-items:center;gap:8px;font-family:var(--mono);font-size:10px;color:var(--data);letter-spacing:2px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted);display:block;flex-shrink:0}
.dot.live{background:var(--ok);box-shadow:0 0 8px var(--ok);animation:pulse 2s infinite}
.dot.crit{background:var(--crit);box-shadow:0 0 8px var(--crit);animation:pulse .6s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.2}}

/* ALERT BANNER */
.abanner{display:flex;align-items:center;gap:12px;padding:8px 20px;
background:linear-gradient(90deg,#3b0000,#1a0000);border-bottom:2px solid var(--crit);
color:var(--crit);font-family:var(--hud);font-size:12px;letter-spacing:2px;animation:fb 1s infinite}
.abanner.hide{display:none}
.abanner button{margin-left:auto;background:none;border:1px solid var(--crit);color:var(--crit);cursor:pointer;padding:2px 8px;border-radius:2px;font-size:11px}
@keyframes fb{0%,100%{background:linear-gradient(90deg,#3b0000,#1a0000)}50%{background:linear-gradient(90deg,#1a0000,#050000)}}

/* MAIN */
.wrap{padding:16px;max-width:1600px;margin:0 auto;display:flex;flex-direction:column;gap:16px}

/* TABS */
.tabs{display:flex;gap:4px;flex-wrap:wrap}
.tab{font-family:var(--mono);font-size:11px;letter-spacing:1.5px;padding:7px 16px;background:var(--card);
border:1px solid var(--border);color:var(--muted);cursor:pointer;border-radius:3px;transition:.2s}
.tab.active,.tab:hover{color:var(--cyan);border-color:var(--cyan2);background:#0a1a28}
.panel{display:none}.panel.active{display:block}

/* MACHINE GRID */
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}
@media(max-width:1100px){.grid{grid-template-columns:repeat(2,1fr)}}
@media(max-width:600px){.grid{grid-template-columns:1fr}}

/* MACHINE CARD */
.card{background:var(--card);border:1px solid var(--border);border-radius:4px;overflow:hidden;position:relative;transition:border-color .3s,box-shadow .3s}
.card::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;background:var(--ok);transition:background .3s}
.card.WATCH::before{background:var(--watch)}.card.WARNING::before{background:var(--warn)}
.card.CRITICAL::before{background:var(--crit);box-shadow:0 0 12px var(--crit);animation:cb .8s infinite}
.card.CRITICAL{border-color:#991b1b;box-shadow:0 0 24px var(--critG);animation:cpulse 2s infinite}
.card.WARNING{border-color:var(--warn);box-shadow:0 0 10px var(--warnG)}.card.WATCH{border-color:var(--watch)}
@keyframes cb{0%,100%{opacity:1}50%{opacity:.3}}
@keyframes cpulse{0%,100%{box-shadow:0 0 24px var(--critG)}50%{box-shadow:0 0 48px var(--critG)}}
.ch{display:flex;align-items:center;justify-content:space-between;padding:10px 12px 8px;border-bottom:1px solid var(--border);background:var(--card2)}
.ch-mid{font-family:var(--hud);font-size:13px;font-weight:700;color:var(--cyan);letter-spacing:2px}
.badge{font-family:var(--mono);font-size:8px;letter-spacing:1.5px;padding:2px 8px;border-radius:2px;border:1px solid}
.bLIVE{color:var(--ok);border-color:#16763e;background:var(--okG)}
.bRECONNECTING{color:var(--watch);border-color:var(--watch);background:var(--watchG)}
.bDATA_ABSENT{color:var(--crit);border-color:#991b1b;background:var(--critG)}
.bCONNECTING{color:var(--muted);border-color:var(--border)}
.gauge-row{display:flex;align-items:center;gap:14px;padding:12px 12px 6px}
.gauge-wrap{position:relative;width:96px;height:96px;flex-shrink:0}
.gauge-svg{transform:rotate(-135deg)}
.gauge-track{fill:none;stroke:var(--border);stroke-width:8}
.gauge-fill{fill:none;stroke-width:8;stroke-linecap:round;transition:stroke-dashoffset .6s cubic-bezier(.4,0,.2,1),stroke .4s}
.gauge-center{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);text-align:center;pointer-events:none}
.gscore{font-family:var(--hud);font-size:22px;font-weight:900;line-height:1}
.glabel{font-family:var(--mono);font-size:7px;color:var(--muted);letter-spacing:1.5px;margin-top:1px}
.glevel{font-family:var(--mono);font-size:8px;letter-spacing:1px;margin-top:1px}
.lNORMAL{color:var(--ok)}.lWATCH{color:var(--watch)}.lWARNING{color:var(--warn)}
.lCRITICAL{color:var(--crit);animation:pulse .8s infinite}
.sensors{flex:1;display:grid;grid-template-columns:1fr 1fr;gap:5px}
.sensor{background:#050c15;border:1px solid var(--border);border-radius:3px;padding:5px 7px;position:relative;overflow:hidden}
.sensor.sp{border-color:#991b1b;background:rgba(239,68,68,.07)}.sensor.dr{border-color:var(--warn);background:rgba(249,115,22,.07)}
.slbl{font-family:var(--mono);font-size:7px;color:var(--lbl);letter-spacing:2px}
.sval{font-family:var(--mono);font-size:15px;font-weight:bold;line-height:1.2}
.sunit{font-family:var(--mono);font-size:7px;color:var(--muted)}
.sbase{font-family:var(--mono);font-size:7px;color:var(--lbl);margin-top:1px}
.ssig{position:absolute;top:3px;right:5px;font-family:var(--mono);font-size:7px;color:var(--crit)}
.atags{padding:5px 12px;display:flex;flex-wrap:wrap;gap:3px;min-height:24px}
.tag{font-family:var(--mono);font-size:7px;padding:2px 7px;border-radius:2px;letter-spacing:1px;border:1px solid}
.tSPIKE{color:var(--crit);border-color:#991b1b;background:var(--critG)}
.tDRIFT{color:var(--warn);border-color:var(--warn);background:var(--warnG)}
.tCOMPOUND{color:var(--amber);border-color:var(--amber2);background:var(--amberG)}
.tML{color:var(--cyan);border-color:var(--cyan2);background:rgba(0,212,255,.1)}
.tnominal{font-family:var(--mono);font-size:8px;color:var(--ok);letter-spacing:1px}
.expl{padding:5px 12px 8px;font-family:var(--ui);font-size:10px;color:var(--data);line-height:1.5;border-top:1px solid var(--border);min-height:32px}
.mlrow{display:flex;align-items:center;gap:8px;padding:4px 12px 8px}
.ml-label{font-family:var(--mono);font-size:8px;color:var(--muted);letter-spacing:1px;min-width:48px}
.ml-bar-wrap{flex:1;height:4px;background:var(--border);border-radius:2px;overflow:hidden}
.ml-bar{height:100%;border-radius:2px;transition:width .5s,background .4s}
.ml-score-txt{font-family:var(--mono);font-size:8px;min-width:28px;text-align:right}

/* QUEUE / ALERT LOG */
.section-hdr{font-family:var(--hud);font-size:11px;color:var(--amber);letter-spacing:3px;margin-bottom:12px;padding-bottom:6px;border-bottom:1px solid var(--border)}
.qi{display:flex;align-items:center;gap:12px;padding:10px 16px;background:var(--card);border:1px solid var(--border);border-radius:3px;margin-bottom:6px}
.qrank{font-family:var(--hud);font-size:20px;font-weight:900;color:var(--border);min-width:24px}
.qmid{font-family:var(--hud);font-size:13px;font-weight:700;color:var(--cyan);flex:1}
.qscore{font-family:var(--hud);font-size:20px;font-weight:900;min-width:40px}
.qlvl{font-family:var(--mono);font-size:9px;padding:2px 8px;border:1px solid;border-radius:2px;letter-spacing:1px}
.qstreak{font-family:var(--mono);font-size:8px;color:var(--muted)}
.alog-item{background:var(--card);border:1px solid var(--border);border-radius:3px;padding:10px 14px;margin-bottom:6px}
.alog-item.CRITICAL{border-color:#991b1b;background:rgba(239,68,68,.05)}
.alog-item.WARNING{border-color:var(--warn);background:rgba(249,115,22,.04)}
.alog-top{display:flex;align-items:center;gap:10px;margin-bottom:4px}
.alog-mid{font-family:var(--hud);font-size:12px;font-weight:700;color:var(--cyan)}
.alog-risk{font-family:var(--hud);font-size:16px;font-weight:900}
.alog-lvl{font-family:var(--mono);font-size:8px;padding:2px 7px;border:1px solid;border-radius:2px}
.alog-time{font-family:var(--mono);font-size:8px;color:var(--muted);margin-left:auto}
.alog-expl{font-family:var(--ui);font-size:11px;color:var(--data);line-height:1.5}
.empty{font-family:var(--mono);font-size:11px;color:var(--muted);padding:20px;text-align:center;letter-spacing:1px}

/* ── NEW: BOOKING FORM ─────────────────────────────────────────── */
.book-layout{display:grid;grid-template-columns:1fr 1fr;gap:20px}
@media(max-width:800px){.book-layout{grid-template-columns:1fr}}
.form-card{background:var(--card);border:1px solid var(--border);border-radius:6px;padding:20px}
.form-title{font-family:var(--hud);font-size:12px;color:var(--amber);letter-spacing:3px;margin-bottom:16px;padding-bottom:8px;border-bottom:1px solid var(--border)}
.form-row{margin-bottom:14px}
.form-label{font-family:var(--mono);font-size:9px;color:var(--muted);letter-spacing:2px;display:block;margin-bottom:5px}
.form-input,.form-select,.form-textarea{width:100%;background:#050c15;border:1px solid var(--border);color:var(--txt);
  font-family:var(--mono);font-size:12px;padding:8px 10px;border-radius:3px;outline:none;transition:border .2s}
.form-input:focus,.form-select:focus,.form-textarea:focus{border-color:var(--cyan2)}
.form-textarea{resize:vertical;min-height:80px;line-height:1.5}
.form-select option{background:#080e18}
.btn-primary{background:linear-gradient(135deg,#0a2040,#0f3060);border:1px solid var(--cyan2);
  color:var(--cyan);font-family:var(--hud);font-size:10px;letter-spacing:2px;padding:9px 20px;
  border-radius:3px;cursor:pointer;transition:.2s;width:100%}
.btn-primary:hover{background:linear-gradient(135deg,#0f3060,#1a4880);border-color:var(--cyan)}
.btn-success{background:linear-gradient(135deg,#052010,#083520);border:1px solid #16763e;
  color:var(--ok);font-family:var(--hud);font-size:10px;letter-spacing:2px;padding:7px 14px;
  border-radius:3px;cursor:pointer;transition:.2s}
.btn-danger{background:#1a0505;border:1px solid #991b1b;color:var(--crit);font-family:var(--mono);
  font-size:9px;padding:5px 10px;border-radius:3px;cursor:pointer}
.suggest-box{background:#050c15;border:1px solid var(--amber2);border-radius:4px;padding:12px;margin-top:10px;display:none}
.suggest-title{font-family:var(--mono);font-size:8px;color:var(--amber);letter-spacing:2px;margin-bottom:8px}
.suggest-item{padding:6px 8px;border-bottom:1px solid var(--border);cursor:pointer;transition:.15s}
.suggest-item:hover{background:#0a1a28}.suggest-item:last-child{border-bottom:none}
.suggest-mach{font-family:var(--hud);font-size:9px;color:var(--cyan)}
.suggest-prob{font-family:var(--ui);font-size:11px;color:var(--txt);margin:2px 0}
.suggest-sol{font-family:var(--mono);font-size:9px;color:var(--ok)}

/* BOOKING LIST */
.blist-item{background:var(--card);border:1px solid var(--border);border-radius:4px;padding:12px 16px;margin-bottom:8px}
.blist-item.FIXED{border-color:#16763e;background:rgba(34,197,94,.04)}
.blist-top{display:flex;align-items:center;gap:10px;margin-bottom:6px;flex-wrap:wrap}
.blist-mid{font-family:var(--hud);font-size:11px;color:var(--cyan);letter-spacing:1px}
.blist-date{font-family:var(--mono);font-size:9px;color:var(--muted)}
.blist-status{font-family:var(--mono);font-size:8px;padding:2px 8px;border-radius:2px;border:1px solid}
.sPENDING{color:var(--watch);border-color:var(--watch);background:var(--watchG)}
.sFIXED{color:var(--ok);border-color:#16763e;background:var(--okG)}
.blist-prob{font-family:var(--ui);font-size:12px;color:var(--txt);margin-bottom:4px}
.blist-sol{font-family:var(--mono);font-size:10px;color:var(--ok);background:var(--okG);padding:4px 8px;border-radius:2px;margin-top:4px}
.sol-input-row{display:flex;gap:8px;margin-top:8px}
.sol-input{flex:1;background:#050c15;border:1px solid var(--border);color:var(--ok);font-family:var(--mono);font-size:11px;padding:5px 8px;border-radius:3px;outline:none}
.sol-input:focus{border-color:var(--ok)}

/* ── NEW: CHECKLIST ─────────────────────────────────────────────── */
.chk-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:16px}
@media(max-width:800px){.chk-grid{grid-template-columns:1fr}}
.chk-card{background:var(--card);border:1px solid var(--border);border-radius:6px;overflow:hidden}
.chk-header{display:flex;align-items:center;justify-content:space-between;padding:10px 14px;background:var(--card2);border-bottom:1px solid var(--border)}
.chk-mid{font-family:var(--hud);font-size:11px;color:var(--cyan);letter-spacing:2px}
.chk-prog{font-family:var(--mono);font-size:9px;color:var(--muted)}
.chk-bar-wrap{height:3px;background:var(--border)}
.chk-bar{height:100%;background:var(--ok);transition:width .5s}
.chk-items{padding:8px 0}
.chk-item{display:flex;align-items:center;gap:10px;padding:7px 14px;cursor:pointer;transition:.15s;border-bottom:1px solid #0a1825}
.chk-item:hover{background:#0a1a28}.chk-item:last-child{border-bottom:none}
.chk-item.done{opacity:.55}
.chk-box{width:16px;height:16px;border:1px solid var(--border);border-radius:2px;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-size:10px;transition:.2s}
.chk-item.done .chk-box{background:var(--ok);border-color:var(--ok);color:#000}
.chk-text{font-family:var(--ui);font-size:12px;color:var(--txt)}
.chk-item.done .chk-text{text-decoration:line-through;color:var(--muted)}
.chk-done-at{font-family:var(--mono);font-size:8px;color:var(--muted);margin-left:auto}
.week-badge{font-family:var(--mono);font-size:9px;color:var(--amber);background:var(--amberG);border:1px solid var(--amber2);padding:3px 10px;border-radius:2px;letter-spacing:1px}

/* ── NEW: SOLUTIONS KB ──────────────────────────────────────────── */
.sol-search-row{display:flex;gap:10px;margin-bottom:16px}
.sol-search{flex:1;background:#050c15;border:1px solid var(--border);color:var(--txt);font-family:var(--mono);font-size:12px;padding:8px 12px;border-radius:3px;outline:none}
.sol-search:focus{border-color:var(--cyan2)}
.sol-card{background:var(--card);border:1px solid var(--border);border-left:3px solid var(--ok);border-radius:4px;padding:12px 16px;margin-bottom:10px}
.sol-card-top{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.sol-card-mid{font-family:var(--hud);font-size:10px;color:var(--cyan);letter-spacing:1px}
.sol-card-date{font-family:var(--mono);font-size:8px;color:var(--muted);margin-left:auto}
.sol-card-prob{font-family:var(--ui);font-size:12px;color:var(--txt);margin-bottom:6px}
.sol-card-fix{font-family:var(--mono);font-size:11px;color:var(--ok);background:var(--okG);padding:5px 8px;border-radius:2px;line-height:1.5}
.sol-card-match{font-family:var(--mono);font-size:8px;color:var(--amber);float:right}

/* ── NEW: PREDICTIONS ───────────────────────────────────────────── */
.pred-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:16px}
@media(max-width:800px){.pred-grid{grid-template-columns:1fr}}
.pred-card{background:var(--card);border:1px solid var(--border);border-radius:6px;padding:16px}
.pred-card.URGENT{border-color:var(--crit);box-shadow:0 0 12px var(--critG)}
.pred-card.WATCH{border-color:var(--watch)}
.pred-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
.pred-mid{font-family:var(--hud);font-size:13px;color:var(--cyan);letter-spacing:2px}
.pred-status{font-family:var(--mono);font-size:9px;padding:3px 10px;border-radius:2px;border:1px solid}
.pSTABLE{color:var(--ok);border-color:#16763e;background:var(--okG)}
.pWATCH{color:var(--watch);border-color:var(--watch);background:var(--watchG)}
.pURGENT{color:var(--crit);border-color:#991b1b;background:var(--critG);animation:pulse .8s infinite}
.pCRITICAL{color:var(--crit);border-color:#991b1b;background:var(--critG)}
.pINSUFFICIENT_DATA{color:var(--muted);border-color:var(--border);background:transparent}
.pred-score{font-family:var(--hud);font-size:36px;font-weight:900;color:var(--txt);margin-bottom:4px}
.pred-label{font-family:var(--mono);font-size:8px;color:var(--muted);letter-spacing:2px;margin-bottom:10px}
.pred-bar-wrap{height:6px;background:var(--border);border-radius:3px;overflow:hidden;margin-bottom:12px}
.pred-bar{height:100%;border-radius:3px;transition:width .8s,background .4s}
.pred-msg{font-family:var(--ui);font-size:11px;color:var(--data);line-height:1.5;padding:8px;background:#050c15;border-radius:3px;margin-bottom:8px}
.pred-time{font-family:var(--hud);font-size:18px;font-weight:700;color:var(--amber);text-align:center;padding:8px;border:1px solid var(--amber2);border-radius:3px;background:var(--amberG)}
.pred-trend{font-family:var(--mono);font-size:9px;color:var(--muted);text-align:center;margin-top:6px}
.tRISING{color:var(--crit)}.tFALLING{color:var(--ok)}.tSTABLE{color:var(--watch)}

/* ── NEW: FLOATING AI CHAT ──────────────────────────────────────── */
#chat-bubble{position:fixed;bottom:28px;right:28px;width:54px;height:54px;
  background:linear-gradient(135deg,#0a2040,var(--cyan2));border:2px solid var(--cyan);
  border-radius:50%;display:flex;align-items:center;justify-content:center;
  font-size:22px;cursor:pointer;z-index:9999;box-shadow:0 0 20px rgba(0,212,255,.4);
  transition:.2s;user-select:none}
#chat-bubble:hover{transform:scale(1.1);box-shadow:0 0 30px rgba(0,212,255,.6)}
#chat-bubble.has-unread::after{content:'';position:absolute;top:0;right:0;width:12px;height:12px;
  background:var(--crit);border-radius:50%;border:2px solid var(--bg)}
#chat-panel{position:fixed;bottom:94px;right:24px;width:360px;height:480px;
  background:var(--card);border:1px solid var(--border);border-radius:8px;
  box-shadow:0 8px 40px rgba(0,0,0,.6);z-index:9998;display:none;flex-direction:column;overflow:hidden}
#chat-panel.open{display:flex}
#chat-panel-hdr{padding:12px 14px;background:var(--card2);border-bottom:1px solid var(--border);
  display:flex;align-items:center;gap:8px}
#chat-panel-hdr .cp-title{font-family:var(--hud);font-size:11px;color:var(--cyan);letter-spacing:2px;flex:1}
#chat-panel-hdr .cp-close{background:none;border:none;color:var(--muted);cursor:pointer;font-size:16px;padding:0 4px}
#chat-panel-hdr .cp-dot{width:8px;height:8px;border-radius:50%;background:var(--ok);animation:pulse 2s infinite}
#chat-msgs{flex:1;overflow-y:auto;padding:12px;display:flex;flex-direction:column;gap:10px;scroll-behavior:smooth}
#chat-msgs::-webkit-scrollbar{width:4px}
#chat-msgs::-webkit-scrollbar-track{background:transparent}
#chat-msgs::-webkit-scrollbar-thumb{background:var(--border);border-radius:2px}
.msg-user,.msg-ai{max-width:85%;padding:8px 12px;border-radius:6px;font-family:var(--ui);font-size:12px;line-height:1.5}
.msg-user{background:linear-gradient(135deg,#0a2040,#0f3060);border:1px solid var(--bhi);color:var(--txt);align-self:flex-end;border-radius:6px 6px 2px 6px}
.msg-ai{background:var(--card2);border:1px solid var(--border);color:var(--data);align-self:flex-start;border-radius:6px 6px 6px 2px;white-space:pre-wrap}
.msg-typing{display:flex;gap:4px;padding:8px 12px;background:var(--card2);border:1px solid var(--border);border-radius:6px;align-self:flex-start}
.msg-typing span{width:6px;height:6px;background:var(--muted);border-radius:50%;animation:blink 1.2s infinite}
.msg-typing span:nth-child(2){animation-delay:.2s}.msg-typing span:nth-child(3){animation-delay:.4s}
@keyframes blink{0%,80%,100%{opacity:.2}40%{opacity:1}}
#chat-footer{padding:10px;border-top:1px solid var(--border);display:flex;gap:8px}
#chat-input{flex:1;background:#050c15;border:1px solid var(--border);color:var(--txt);
  font-family:var(--mono);font-size:11px;padding:8px 10px;border-radius:3px;outline:none}
#chat-input:focus{border-color:var(--cyan2)}
#chat-send{background:linear-gradient(135deg,#0a2040,#0f3060);border:1px solid var(--cyan2);
  color:var(--cyan);font-family:var(--mono);font-size:11px;padding:8px 12px;border-radius:3px;cursor:pointer}
#chat-send:hover{border-color:var(--cyan)}
.chat-suggestions{padding:4px 10px 8px;display:flex;flex-wrap:wrap;gap:5px}
.chat-suggestion{font-family:var(--mono);font-size:9px;color:var(--cyan);border:1px solid var(--border);
  background:#050c15;padding:3px 8px;border-radius:2px;cursor:pointer;transition:.15s}
.chat-suggestion:hover{border-color:var(--cyan2);background:#0a1a28}
</style>
</head>
<body>

<!-- TOP BAR -->
<div class="top">
  <div class="logo">
    <div class="logo-text">
      <div class="p">⚙ PREDICTIVE MAINTENANCE v2</div>
      <div class="s">SMART AGENT · HACK MALENADU '26</div>
    </div>
  </div>
  <div class="hstats">
    <div class="hs"><div class="hs-v" id="hC">0</div><div class="hs-l">CRITICAL</div></div>
    <div class="hs"><div class="hs-v w" id="hW">0</div><div class="hs-l">WARNING</div></div>
    <div class="hs"><div class="hs-v g" id="hN">4</div><div class="hs-l">NORMAL</div></div>
    <div class="hs"><div class="hs-v" style="color:var(--cyan)" id="hA">0</div><div class="hs-l">ALERTS</div></div>
  </div>
  <div class="clock" id="clock">00:00:00</div>
  <div class="sysst"><span class="dot live" id="sysDot"></span><span id="sysLbl">ALL SYSTEMS LIVE · MONITORING</span></div>
</div>

<!-- ALERT BANNER -->
<div class="abanner hide" id="alertBanner">
  <span>⚡</span><span id="abText">CRITICAL ALERT</span>
  <button onclick="document.getElementById('alertBanner').classList.add('hide')">DISMISS</button>
</div>

<div class="wrap">
  <!-- TABS -->
  <div class="tabs">
    <button class="tab active" data-t="machines">⚙ MACHINES</button>
    <button class="tab" data-t="queue">📡 ALERT QUEUE</button>
    <button class="tab" data-t="alerts">🔔 ALERT LOG (<span id="alertTotal">0</span>)</button>
    <button class="tab" data-t="book">📋 BOOK MAINTENANCE</button>
    <button class="tab" data-t="checklist">✅ WEEKLY CHECKLIST</button>
    <button class="tab" data-t="solutions">🧠 SOLUTIONS KB</button>
    <button class="tab" data-t="predict">📈 PREDICT</button>
  </div>

  <!-- MACHINES TAB -->
  <div id="tab-machines" class="panel active">
    <div class="grid" id="grid"></div>
  </div>

  <!-- ALERT QUEUE TAB -->
  <div id="tab-queue" class="panel">
    <div class="section-hdr">▸ MAINTENANCE PRIORITY QUEUE</div>
    <div id="queueList"></div>
  </div>

  <!-- ALERT LOG TAB -->
  <div id="tab-alerts" class="panel">
    <div class="section-hdr">▸ FIRED ALERTS LOG</div>
    <div id="alertLog"></div>
  </div>

  <!-- BOOK MAINTENANCE TAB -->
  <div id="tab-book" class="panel">
    <div class="book-layout">
      <!-- LEFT: booking form -->
      <div>
        <div class="form-card">
          <div class="form-title">▸ BOOK NEW MAINTENANCE</div>
          <div class="form-row">
            <label class="form-label">MACHINE</label>
            <select class="form-select" id="bk-machine">
              <option value="CNC_01">CNC_01</option>
              <option value="CNC_02">CNC_02</option>
              <option value="PUMP_03">PUMP_03</option>
              <option value="CONVEYOR_04">CONVEYOR_04</option>
            </select>
          </div>
          <div class="form-row">
            <label class="form-label">PROBLEM DESCRIPTION</label>
            <textarea class="form-textarea" id="bk-problem" placeholder="Describe the issue… (e.g. high vibration, overheating, unusual noise)" oninput="fetchSuggestions()"></textarea>
          </div>
          <div class="suggest-box" id="suggest-box">
            <div class="suggest-title">💡 SIMILAR PAST FIXES FOUND:</div>
            <div id="suggest-list"></div>
          </div>
          <div class="form-row">
            <label class="form-label">SCHEDULED DATE</label>
            <input type="date" class="form-input" id="bk-date"/>
          </div>
          <button class="btn-primary" onclick="bookMaintenance()">📋 BOOK MAINTENANCE</button>
          <div id="bk-msg" style="font-family:var(--mono);font-size:10px;color:var(--ok);margin-top:8px;display:none"></div>
        </div>
      </div>
      <!-- RIGHT: bookings list -->
      <div>
        <div class="form-card">
          <div class="form-title">▸ ALL BOOKINGS</div>
          <div id="bookings-list"><div class="empty">No bookings yet.</div></div>
        </div>
      </div>
    </div>
  </div>

  <!-- WEEKLY CHECKLIST TAB -->
  <div id="tab-checklist" class="panel">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px">
      <div class="section-hdr" style="margin:0">▸ WEEKLY MACHINE HEALTH CHECKLIST</div>
      <div class="week-badge" id="week-label">WEEK —</div>
    </div>
    <div class="chk-grid" id="chk-grid"></div>
  </div>

  <!-- SOLUTIONS KB TAB -->
  <div id="tab-solutions" class="panel">
    <div class="section-hdr">▸ SOLUTIONS KNOWLEDGE BASE (tribe memory 🧠)</div>
    <div class="sol-search-row">
      <input class="sol-search" id="sol-search" placeholder="Search past fixes…" oninput="filterSolutions()"/>
    </div>
    <div id="solutions-list"><div class="empty">No solutions recorded yet. Fix a problem and save the solution!</div></div>
  </div>

  <!-- PREDICTIONS TAB -->
  <div id="tab-predict" class="panel">
    <div class="section-hdr">▸ FAILURE PREDICTION ENGINE (smoke signal before fire 🔥)</div>
    <div class="pred-grid" id="pred-grid"></div>
  </div>
</div>

<!-- FLOATING AI CHAT BUBBLE -->
<div id="chat-bubble" onclick="toggleChat()" title="AI Maintenance Assistant">🤖</div>

<!-- CHAT PANEL -->
<div id="chat-panel">
  <div id="chat-panel-hdr">
    <span class="cp-dot"></span>
    <span class="cp-title">AI MAINTENANCE ASSISTANT</span>
    <button class="cp-close" onclick="toggleChat()">✕</button>
  </div>
  <div id="chat-msgs">
    <div class="msg-ai">👋 Me AI helper! Me know all machine. Ask about problem, sensor data, or old fix. Me tell you what do!</div>
  </div>
  <div class="chat-suggestions">
    <span class="chat-suggestion" onclick="quickAsk('Why is CNC_01 showing high risk?')">CNC_01 risk?</span>
    <span class="chat-suggestion" onclick="quickAsk('What does a compound anomaly mean?')">compound anomaly?</span>
    <span class="chat-suggestion" onclick="quickAsk('Which machine needs maintenance most urgently right now?')">urgent now?</span>
    <span class="chat-suggestion" onclick="quickAsk('What are common causes of bearing failure?')">bearing failure?</span>
  </div>
  <div id="chat-footer">
    <input id="chat-input" placeholder="Ask about any machine…" onkeydown="if(event.key==='Enter')sendChat()"/>
    <button id="chat-send" onclick="sendChat()">SEND ▸</button>
  </div>
</div>

<script>
const MACHINES = ["CNC_01","CNC_02","PUMP_03","CONVEYOR_04"];
let allSolutions = [];
let chatHistory = [];
let chatOpen = false;

// ── MACHINE CARDS ────────────────────────────────────────────────────
function rColor(s){ return s>=80?"#ef4444":s>=60?"#f97316":s>=30?"#eab308":"#22c55e"; }

function buildCard(mid){
  const d=document.createElement("div");
  d.className="card";d.id="card-"+mid;
  const mtype=mid.includes("CNC")?"CNC":mid.includes("PUMP")?"PUMP":"CONVEYOR";
  d.innerHTML=`
  <div class="ch">
    <div><div class="ch-mid">${mid}</div><div style="font-family:var(--mono);font-size:8px;color:var(--muted);letter-spacing:1px;margin-top:2px">${mtype}</div></div>
    <span class="badge bCONNECTING" id="st-${mid}">CONNECTING</span>
  </div>
  <div class="gauge-row">
    <div class="gauge-wrap">
      <svg class="gauge-svg" width="96" height="96" viewBox="0 0 96 96">
        <circle class="gauge-track" cx="48" cy="48" r="36"/>
        <circle class="gauge-fill" id="gf-${mid}" cx="48" cy="48" r="36" stroke-dasharray="169" stroke-dashoffset="169" stroke="#22c55e"/>
      </svg>
      <div class="gauge-center">
        <div class="gscore" id="gs-${mid}" style="color:#22c55e">0</div>
        <div class="glabel">RISK</div>
        <div class="glevel lNORMAL" id="gl-${mid}">NORMAL</div>
      </div>
    </div>
    <div class="sensors" id="sens-${mid}">
      ${["temperature_C","vibration_mm_s","rpm","current_A"].map(f=>`
      <div class="sensor" id="s-${mid}-${f}">
        <div class="slbl">${f.replace("_C","°").replace("_mm_s","mm/s").replace("_A","A").replace("temperature","TEMP").replace("vibration","VIB").replace("rpm","RPM").replace("current","CURR")}</div>
        <div class="sval" id="sv-${mid}-${f}">—</div>
        <div class="sbase" id="sb-${mid}-${f}">—</div>
      </div>`).join("")}
    </div>
  </div>
  <div class="atags" id="tags-${mid}"></div>
  <div class="mlrow">
    <div class="ml-label">ML SCORE</div>
    <div class="ml-bar-wrap"><div class="ml-bar" id="mlbar-${mid}" style="width:0%;background:var(--ok)"></div></div>
    <div class="ml-score-txt" id="mlscore-${mid}">0%</div>
  </div>
  <div class="expl" id="ex-${mid}"></div>`;
  return d;
}

function applyData(mid,d){
  const score=d.risk_score||0,level=d.risk_level||"NORMAL";
  const card=document.getElementById("card-"+mid);
  if(!card)return;
  card.className="card "+(d.anomalies&&d.anomalies.length?level:"");
  // gauge
  const circ=Math.PI*2*36;
  const offset=circ*(1-score/100)*0.75;
  const gf=document.getElementById("gf-"+mid);
  const c=rColor(score);
  if(gf){gf.style.strokeDashoffset=circ*0.25+offset;gf.style.stroke=c}
  const gs=document.getElementById("gs-"+mid);
  if(gs){gs.textContent=score.toFixed(0);gs.style.color=c}
  const gl=document.getElementById("gl-"+mid);
  if(gl){gl.className="glevel l"+level;gl.textContent=level}
  const st=document.getElementById("st-"+mid);
  if(st){st.className="badge b"+(d.status||"CONNECTING");st.textContent=d.status||"CONNECTING"}
  // sensors
  const sf=new Set((d.anomalies||[]).filter(a=>a.type==="SPIKE").map(a=>a.field));
  const df=new Set((d.anomalies||[]).filter(a=>a.type==="DRIFT").map(a=>a.field));
  ["temperature_C","vibration_mm_s","rpm","current_A"].forEach(f=>{
    const sv=document.getElementById("sv-"+mid+"-"+f);
    const sb=document.getElementById("sb-"+mid+"-"+f);
    const sc=document.getElementById("s-"+mid+"-"+f);
    const v=(d.ema||{})[f]||(d.last_reading||{})[f];
    const bl=(d.baseline||{})[f]||{};
    if(sv)sv.textContent=v!=null?Number(v).toFixed(1):"—";
    if(sb&&bl.p5!=null)sb.textContent=`${bl.p5.toFixed(0)}–${bl.p95.toFixed(0)}`;
    if(sc){sc.classList.toggle("sp",sf.has(f));sc.classList.toggle("dr",df.has(f)&&!sf.has(f))}
  });
  // tags
  const tags=document.getElementById("tags-"+mid);
  if(tags){
    if(!(d.anomalies&&d.anomalies.length)){tags.innerHTML='<span class="tnominal">● ALL NOMINAL</span>';return}
    tags.innerHTML=(d.anomalies||[]).map(a=>{
      if(a.type==="SPIKE")return`<span class="tag tSPIKE">⬆ SPIKE:${a.field}</span>`;
      if(a.type==="DRIFT")return`<span class="tag tDRIFT">⟳ DRIFT:${a.field}</span>`;
      if(a.type==="COMPOUND")return`<span class="tag tCOMPOUND">⚡ COMPOUND</span>`;
      return"";
    }).join("")+(d.ml_label==="ANOMALY"?`<span class="tag tML">ML:ANOMALY</span>`:"");
  }
  // ML bar
  const mlb=document.getElementById("mlbar-"+mid);const mls=document.getElementById("mlscore-"+mid);
  if(mlb){const ms=d.ml_score||0;mlb.style.width=ms+"%";mlb.style.background=rColor(ms)}
  if(mls)mls.textContent=(d.ml_score||0).toFixed(0)+"%";
  document.getElementById("ex-"+mid).textContent=d.explanation||"";
}

function buildQueue(all){
  const q=Object.values(all).filter(m=>m.risk_score>60).sort((a,b)=>b.risk_score-a.risk_score);
  const div=document.getElementById("queueList");
  if(!q.length){div.innerHTML='<div class="empty">No active alerts. All machines nominal.</div>';return}
  div.innerHTML=q.map((m,i)=>`
  <div class="qi">
    <span class="qrank">${i+1}</span>
    <span class="qmid">${m.machine_id}</span>
    <span class="qscore" style="color:${rColor(m.risk_score)}">${m.risk_score.toFixed(0)}</span>
    <span class="qlvl" style="color:${rColor(m.risk_score)};border-color:${rColor(m.risk_score)}">${m.risk_level}</span>
    <span class="qstreak">streak: ${m.streak} readings</span>
  </div>`).join("");
}

function buildAlerts(alerts){
  const div=document.getElementById("alertLog");
  document.getElementById("alertTotal").textContent=alerts.length;
  if(!alerts.length){div.innerHTML='<div class="empty">No alerts fired yet. Agent is monitoring…</div>';return}
  div.innerHTML=alerts.map(a=>`
  <div class="alog-item ${a.risk_level}">
    <div class="alog-top">
      <span class="alog-mid">${a.machine_id}</span>
      <span class="alog-risk" style="color:${rColor(a.risk_score||0)}">${(a.risk_score||0).toFixed(0)}/100</span>
      <span class="alog-lvl" style="color:${rColor(a.risk_score||0)};border-color:${rColor(a.risk_score||0)}">${a.risk_level}</span>
      <span class="alog-time">${a.fired_at||""}</span>
    </div>
    <div class="alog-expl">${a.explanation||a.message||""}</div>
  </div>`).join("");
}

function updateHeader(all,totalAlerts){
  let c=0,w=0,n=0;
  Object.values(all).forEach(m=>{
    if(m.risk_level==="CRITICAL")c++;
    else if(m.risk_level==="WARNING"||m.risk_level==="WATCH")w++;
    else n++;
  });
  document.getElementById("hC").textContent=c;
  document.getElementById("hW").textContent=w;
  document.getElementById("hN").textContent=n;
  document.getElementById("hA").textContent=totalAlerts;
  const dot=document.getElementById("sysDot");const lbl=document.getElementById("sysLbl");
  if(c>0){dot.className="dot crit";lbl.textContent=`CRITICAL — ${c} MACHINE${c>1?"S":""} AT RISK`}
  else{dot.className="dot live";lbl.textContent="ALL SYSTEMS LIVE · MONITORING"}
}

function flashCritical(machines){
  const crits=Object.values(machines).filter(m=>m.risk_level==="CRITICAL");
  if(crits.length){
    document.getElementById("abText").textContent=`⚠ CRITICAL: ${crits.map(m=>m.machine_id).join(", ")}`;
    document.getElementById("alertBanner").classList.remove("hide");
  }
}

// ── BOOKING ──────────────────────────────────────────────────────────
async function fetchSuggestions(){
  const problem=document.getElementById("bk-problem").value.trim();
  const machine=document.getElementById("bk-machine").value;
  if(problem.length<6){document.getElementById("suggest-box").style.display="none";return}
  try{
    const r=await fetch("/api/suggest",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({problem,machine_id:machine})});
    const data=await r.json();
    if(data.suggestions&&data.suggestions.length){
      document.getElementById("suggest-box").style.display="block";
      document.getElementById("suggest-list").innerHTML=data.suggestions.map(s=>`
        <div class="suggest-item">
          <div class="suggest-mach">${s.machine_id}</div>
          <div class="suggest-prob">⚠ ${s.problem}</div>
          <div class="suggest-sol">✅ ${s.solution}</div>
        </div>`).join("");
    }else{document.getElementById("suggest-box").style.display="none";}
  }catch(e){}
}

async function bookMaintenance(){
  const machine=document.getElementById("bk-machine").value;
  const problem=document.getElementById("bk-problem").value.trim();
  const date=document.getElementById("bk-date").value;
  if(!problem){alert("Describe problem first!");return}
  if(!date){alert("Pick a date!");return}
  try{
    await fetch("/api/book",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({machine_id:machine,problem,scheduled_date:date})});
    const msg=document.getElementById("bk-msg");
    msg.style.display="block";msg.textContent="✅ Booked! Maintenance request saved.";
    document.getElementById("bk-problem").value="";
    document.getElementById("bk-date").value="";
    document.getElementById("suggest-box").style.display="none";
    setTimeout(()=>msg.style.display="none",3000);
    loadBookings();
  }catch(e){alert("Booking failed: "+e)}
}

async function loadBookings(){
  try{
    const r=await fetch("/api/bookings");
    const data=await r.json();
    const div=document.getElementById("bookings-list");
    if(!data.bookings||!data.bookings.length){div.innerHTML='<div class="empty">No bookings yet.</div>';return}
    div.innerHTML=data.bookings.map(b=>`
    <div class="blist-item ${b.status}">
      <div class="blist-top">
        <span class="blist-mid">${b.machine_id}</span>
        <span class="blist-date">📅 ${b.scheduled_date}</span>
        <span class="blist-status s${b.status}">${b.status}</span>
      </div>
      <div class="blist-prob">${b.problem}</div>
      ${b.solution?`<div class="blist-sol">✅ FIX: ${b.solution}</div>`:`
      ${b.status==="PENDING"?`<div class="sol-input-row">
        <input class="sol-input" id="sol-${b.id}" placeholder="Enter solution after fixing…"/>
        <button class="btn-success" onclick="saveSolution(${b.id})">✅ MARK FIXED</button>
      </div>`:""}
      `}
    </div>`).join("");
  }catch(e){}
}

async function saveSolution(bookingId){
  const sol=document.getElementById("sol-"+bookingId)?.value?.trim();
  if(!sol){alert("Enter the solution first!");return}
  try{
    await fetch("/api/solution",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({booking_id:bookingId,solution:sol})});
    loadBookings(); loadSolutions();
  }catch(e){alert("Save failed: "+e)}
}

// ── CHECKLIST ────────────────────────────────────────────────────────
async function loadChecklist(){
  try{
    const r=await fetch("/api/checklist");
    const data=await r.json();
    document.getElementById("week-label").textContent="WEEK "+data.week;
    const grid=document.getElementById("chk-grid");
    if(!data.checklist||!Object.keys(data.checklist).length){grid.innerHTML='<div class="empty">Loading checklist…</div>';return}
    grid.innerHTML=Object.entries(data.checklist).map(([mid,items])=>{
      const done=items.filter(i=>i.done).length;
      const total=items.length;
      const pct=total?Math.round(done/total*100):0;
      return`<div class="chk-card">
        <div class="chk-header">
          <span class="chk-mid">${mid}</span>
          <span class="chk-prog">${done}/${total} done (${pct}%)</span>
        </div>
        <div class="chk-bar-wrap"><div class="chk-bar" style="width:${pct}%"></div></div>
        <div class="chk-items">
          ${items.map(item=>`
          <div class="chk-item ${item.done?"done":""}" onclick="toggleCheck(${item.id})">
            <div class="chk-box">${item.done?"✓":""}</div>
            <div class="chk-text">${item.task}</div>
            ${item.done_at?`<div class="chk-done-at">${item.done_at.slice(11,16)}</div>`:""}
          </div>`).join("")}
        </div>
      </div>`;
    }).join("");
  }catch(e){}
}

async function toggleCheck(id){
  try{
    await fetch("/api/checklist/toggle",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})});
    loadChecklist();
  }catch(e){}
}

// ── SOLUTIONS KB ─────────────────────────────────────────────────────
async function loadSolutions(){
  try{
    const r=await fetch("/api/solutions");
    const data=await r.json();
    allSolutions=data.solutions||[];
    renderSolutions(allSolutions);
  }catch(e){}
}

function renderSolutions(list){
  const div=document.getElementById("solutions-list");
  if(!list.length){div.innerHTML='<div class="empty">No solutions yet. Fix a problem and record the solution!</div>';return}
  div.innerHTML=list.map(s=>`
  <div class="sol-card">
    <div class="sol-card-top">
      <span class="sol-card-mid">${s.machine_id}</span>
      <span class="sol-card-date">${s.date||""}</span>
    </div>
    <div class="sol-card-prob">⚠ Problem: ${s.problem}</div>
    <div class="sol-card-fix">✅ Fix: ${s.solution}</div>
  </div>`).join("");
}

function filterSolutions(){
  const q=document.getElementById("sol-search").value.toLowerCase();
  if(!q){renderSolutions(allSolutions);return}
  const filtered=allSolutions.filter(s=>
    s.problem.toLowerCase().includes(q)||s.solution.toLowerCase().includes(q)||s.machine_id.toLowerCase().includes(q)
  );
  renderSolutions(filtered);
}

// ── PREDICTIONS ──────────────────────────────────────────────────────
async function loadPredictions(){
  try{
    const r=await fetch("/api/predictions");
    const data=await r.json();
    const grid=document.getElementById("pred-grid");
    grid.innerHTML=Object.entries(data).map(([mid,p])=>{
      const score=p.current||0;
      const sc=rColor(score);
      const pClass="p"+(p.status||"STABLE");
      return`<div class="pred-card ${p.status}">
        <div class="pred-top">
          <span class="pred-mid">${mid}</span>
          <span class="pred-status ${pClass}">${p.status||"—"}</span>
        </div>
        <div class="pred-score" style="color:${sc}">${score.toFixed(0)}</div>
        <div class="pred-label">CURRENT RISK SCORE</div>
        <div class="pred-bar-wrap"><div class="pred-bar" style="width:${score}%;background:${sc}"></div></div>
        <div class="pred-msg">${p.message||"—"}</div>
        ${p.minutes_to_critical!=null?
          `<div class="pred-time">⏱ ~${p.minutes_to_critical} MIN TO CRITICAL</div>`
          :'<div style="font-family:var(--mono);font-size:10px;color:var(--ok);text-align:center;padding:6px">✅ No failure predicted</div>'}
        <div class="pred-trend">TREND: <span class="t${p.trend||"STABLE"}">${p.trend||"STABLE"} ${p.trend==="RISING"?"↑":p.trend==="FALLING"?"↓":"→"}</span></div>
      </div>`;
    }).join("");
  }catch(e){}
}

// ── AI CHAT ───────────────────────────────────────────────────────────
function toggleChat(){
  chatOpen=!chatOpen;
  document.getElementById("chat-panel").classList.toggle("open",chatOpen);
  document.getElementById("chat-bubble").classList.remove("has-unread");
}

function quickAsk(text){
  document.getElementById("chat-input").value=text;
  sendChat();
}

async function sendChat(){
  const input=document.getElementById("chat-input");
  const text=input.value.trim();
  if(!text)return;
  input.value="";
  appendMsg("user",text);
  chatHistory.push({role:"user",content:text});
  const typingEl=appendTyping();
  try{
    const r=await fetch("/api/chat",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({messages:chatHistory.slice(-10)})});
    const data=await r.json();
    typingEl.remove();
    const reply=data.reply||"Error getting response.";
    chatHistory.push({role:"assistant",content:reply});
    appendMsg("ai",reply);
  }catch(e){typingEl.remove();appendMsg("ai","⚠ Chat error: "+e);}
}

function appendMsg(role,text){
  const msgs=document.getElementById("chat-msgs");
  const el=document.createElement("div");
  el.className=role==="user"?"msg-user":"msg-ai";
  el.textContent=text;
  msgs.appendChild(el);
  msgs.scrollTop=msgs.scrollHeight;
  if(!chatOpen&&role==="ai")document.getElementById("chat-bubble").classList.add("has-unread");
  return el;
}

function appendTyping(){
  const msgs=document.getElementById("chat-msgs");
  const el=document.createElement("div");
  el.className="msg-typing";
  el.innerHTML="<span></span><span></span><span></span>";
  msgs.appendChild(el);msgs.scrollTop=msgs.scrollHeight;return el;
}

// ── TABS ──────────────────────────────────────────────────────────────
document.querySelectorAll(".tab").forEach(b=>b.addEventListener("click",()=>{
  document.querySelectorAll(".tab").forEach(x=>x.classList.remove("active"));
  document.querySelectorAll(".panel").forEach(x=>x.classList.remove("active"));
  b.classList.add("active");
  const t=b.dataset.t;
  document.getElementById("tab-"+t).classList.add("active");
  if(t==="book")loadBookings();
  if(t==="checklist")loadChecklist();
  if(t==="solutions")loadSolutions();
  if(t==="predict")loadPredictions();
}));

// ── CLOCK ─────────────────────────────────────────────────────────────
setInterval(()=>{document.getElementById("clock").textContent=new Date().toTimeString().split(" ")[0];},1000);

// ── BUILD CARDS ───────────────────────────────────────────────────────
const grid=document.getElementById("grid");
MACHINES.forEach(mid=>grid.appendChild(buildCard(mid)));

// Set today as default booking date
document.getElementById("bk-date").value=new Date().toISOString().slice(0,10);

// ── POLL EVERYTHING ───────────────────────────────────────────────────
let prevCrits=new Set();
async function poll(){
  try{
    const resp=await fetch("/api/status");if(!resp.ok)throw new Error(resp.status);
    const data=await resp.json();
    const machines=data.machines||{};const alerts=data.alerts||[];
    MACHINES.forEach(mid=>{if(machines[mid])applyData(mid,machines[mid])});
    buildQueue(machines);buildAlerts(alerts);updateHeader(machines,alerts.length);
    const crits=new Set(Object.values(machines).filter(m=>m.risk_level==="CRITICAL").map(m=>m.machine_id));
    const newCrits=[...crits].filter(m=>!prevCrits.has(m));
    if(newCrits.length)flashCritical(machines);
    prevCrits=crits;
  }catch(e){
    document.getElementById("sysLbl").textContent="AGENT API OFFLINE";
    document.getElementById("sysDot").className="dot";
  }
}
poll();setInterval(poll,2000);
setInterval(()=>{
  const active=document.querySelector(".tab.active");
  if(active&&active.dataset.t==="predict")loadPredictions();
},5000);
</script>
</body>
</html>"""


# ══════════════════════════════════════════════════════════════════════
#  WEB SERVER  (cave serve fire-plate to man with machine)
# ══════════════════════════════════════════════════════════════════════
class Handler(BaseHTTPRequestHandler):
    def log_message(self,fmt,*args): pass  # silence access log

    def _send_json(self, obj, status=200):
        body=json.dumps(obj,default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Content-Length",len(body))
        self.end_headers(); self.wfile.write(body)

    def _read_body(self):
        length=int(self.headers.get("Content-Length",0))
        if length==0: return {}
        return json.loads(self.rfile.read(length))

    def do_OPTIONS(self):
        # Browser ask permission before talk — cave give fast answer, no hang
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Access-Control-Allow-Methods","GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers","Content-Type")
        self.send_header("Content-Length","0")  # browser no wait forever like confused mammoth
        self.end_headers()

    def do_GET(self):
        if self.path in("/","/index.html"):
            body=HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",len(body))
            self.end_headers(); self.wfile.write(body)

        elif self.path=="/api/status":
            with lock:
                payload=json.dumps({"machines":dict(shared),"alerts":list(alert_log)},default=str).encode()
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.send_header("Access-Control-Allow-Origin","*")
            self.send_header("Content-Length",len(payload))
            self.end_headers(); self.wfile.write(payload)

        elif self.path=="/api/bookings":
            self._send_json({"bookings": db_get_bookings()})

        elif self.path=="/api/solutions":
            self._send_json({"solutions": db_get_solutions(limit=100)})

        elif self.path=="/api/checklist":
            week=db_week()
            db_ensure_checklist(week)
            self._send_json({"week": week, "checklist": db_get_checklist(week)})

        elif self.path=="/api/predictions":
            self._send_json(get_all_predictions())

        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        try:
            body=self._read_body()
        except Exception:
            self._send_json({"error":"Bad JSON"},400); return

        if self.path=="/api/book":
            mid=body.get("machine_id",""); prob=body.get("problem",""); date=body.get("scheduled_date","")
            if not mid or not prob or not date:
                self._send_json({"error":"Missing fields"},400); return
            new_id=db_add_booking(mid,prob,date)
            log(G,"BOOK",f"New booking #{new_id} for {mid}: {prob[:40]}")
            self._send_json({"ok":True,"id":new_id})

        elif self.path=="/api/solution":
            bid=body.get("booking_id"); sol=body.get("solution","").strip()
            if not bid or not sol:
                self._send_json({"error":"Missing fields"},400); return
            db_add_solution(bid,sol)
            log(G,"SOLUTION",f"Solution saved for booking #{bid}")
            self._send_json({"ok":True})

        elif self.path=="/api/suggest":
            prob=body.get("problem",""); mid=body.get("machine_id","")
            sug=db_suggest_solutions(prob,mid)
            self._send_json({"suggestions":sug})

        elif self.path=="/api/checklist/toggle":
            item_id=body.get("id")
            if item_id is None:
                self._send_json({"error":"No id"},400); return
            db_toggle_checklist(item_id)
            self._send_json({"ok":True})

        elif self.path=="/api/chat":
            messages=body.get("messages",[])
            if not messages:
                self._send_json({"reply":"Say something first!"}); return
            reply=claude_chat(messages)
            self._send_json({"reply":reply})

        else:
            self.send_response(404); self.end_headers()


def serve_ui():
    # UGH cave already taken? NO MORE — tribe reuse same fire pit on restart
    HTTPServer.allow_reuse_address = True
    srv=HTTPServer(("0.0.0.0",AGENT_UI_PORT),Handler)
    log(G,"UI SERVER",f"Cave door open → http://localhost:{AGENT_UI_PORT}")
    srv.serve_forever()


# ══════════════════════════════════════════════════════════════════════
#  MAIN  (chief start big fire)
# ══════════════════════════════════════════════════════════════════════
def banner():
    key_status = "YES BRAIN SET" if GEMINI_KEY else "NO BRAIN (set GEMINI_API_KEY)"
    print(f"""
\033[96m╔══════════════════════════════════════════════════════════════╗
║   PREDICTIVE MAINTENANCE AGENT v2  +  SMART WEB UI          ║
║   Hack Malenadu '26  |  Jnanik AI Track                     ║
╠══════════════════════════════════════════════════════════════╣
║   CAVE DOOR (always open) → http://localhost:5001  OPEN!    ║
║   BIG MACHINE HUT         → http://localhost:3000           ║
╠══════════════════════════════════════════════════════════════╣
║   CAVE STARTUP ORDER (important for tribe!):                 ║
║   1. python agent_web_additional.py  (cave open FIRST)      ║
║   2. npm start   (big hut wake up after)                     ║
║   cave stay alive even if big hut sleeping — retry auto!    ║
╠══════════════════════════════════════════════════════════════╣
║   CAVE FEATURES:                                             ║
║   Book Maintenance   Weekly Checklist                        ║
║   Solutions Memory   Failure Predictions                     ║
║   AI Chat Brain                                              ║
╠══════════════════════════════════════════════════════════════╣
║   AI BRAIN KEY: {key_status:<42}║
╚══════════════════════════════════════════════════════════════╝\033[0m
""")

def check_server():
    # Cave try find big machine hut (port 3000)
    # If hut not there — NO KILL WHOLE TRIBE, just warn and keep trying
    for ep in ["/machines","/"]:
        try:
            urllib.request.urlopen(f"{HACKATHON_URL}{ep}",timeout=5)
            log(G,"SERVER",f"Tribe found big hut at {HACKATHON_URL}"); return True
        except: pass
    log(Y,"SERVER",f"Big hut at {HACKATHON_URL} not found yet — agent wait and retry. Start npm!")
    return False  # NO sys.exit — cave UI stay alive, streams retry on own

async def async_main():
    banner()
    init_db()  # cave carve memory rock

    # FIRE PIT FIRST — tribe always can reach cave at :5001 even if big hut offline
    # Old way: check server → KILL if fail → UI never start → man very sad
    # New way: open door FIRST → check server → warn only → streams retry forever
    ui_thread=threading.Thread(target=serve_ui,daemon=True); ui_thread.start()
    time.sleep(0.3)  # tiny wait, make sure cave door actually open before moving on
    log(G,"UI SERVER",f"Cave door open → http://localhost:{AGENT_UI_PORT} (always reachable!)")

    # Now check big hut — but no kill if offline, just warn tribe
    server_up = check_server()
    if not server_up:
        log(Y,"STARTUP","Big hut offline — cave UI still live! Streams will retry when npm starts.")

    print()
    log(Y,"STARTUP","Fetching 7-day history + training ML models (skip if big hut offline)…")
    print()

    states={}; scheduled=set()
    for mid in MACHINES:
        hist=[]
        if server_up:
            hist=get_history(mid)
        log(G if hist else Y,"HISTORY",f"{mid}: {len(hist)} readings" + (" (no big hut — start with empty head)" if not hist else ""))
        bl=baseline_from(hist); m=MachineModel(mid); status=m.train(hist)
        log(G if "OK" in status else Y,"ML",f"{mid}: {status}")
        states[mid]=MachineState(mid,bl,m)
        with lock: shared[mid]["baseline"]=bl

    print()
    log(G,"AGENT","All models ready. Starting 4 machine watchers (retry until big hut wakes)…")
    print()

    loop=asyncio.get_event_loop()
    tasks=[loop.run_in_executor(None,_stream_thread,mid,states[mid],scheduled) for mid in MACHINES]
    await asyncio.gather(*tasks)

if __name__=="__main__":
    try: asyncio.run(async_main())
    except KeyboardInterrupt: print(f"\n{Y}Agent stopped.{RST}")
