"""Small, dependency-light Flask dashboard for the local assistant.

The server lives in a daemon thread.  It only reads ``logs/status.json``; the
main assistant keeps ownership of sensors, audio, wake word and alarms.
"""

from __future__ import annotations

import threading
from pathlib import Path

from flask import Flask, jsonify

from .status import read_status


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NEXUS // PI LOCAL AI</title>
<style>
:root{
  --bg:#05070d; --panel:rgba(11,18,32,.82); --line:rgba(0,246,255,.18);
  --cyan:#00f6ff; --pink:#ff2bd6; --lime:#9dff5b; --text:#d9f7ff;
  --muted:#6d829e; --warn:#ff4d6d; --amber:#ffd166;
}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%;background:var(--bg);color:var(--text)}
body{
  font-family:"SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace;
  background:
    radial-gradient(ellipse at 12% -10%,rgba(255,43,214,.16),transparent 38%),
    radial-gradient(ellipse at 90% 8%,rgba(0,246,255,.12),transparent 34%),
    linear-gradient(rgba(0,246,255,.035) 1px,transparent 1px),
    linear-gradient(90deg,rgba(0,246,255,.035) 1px,transparent 1px),
    var(--bg);
  background-size:auto,auto,40px 40px,40px 40px,auto;
  overflow-x:hidden;
}
body:before{
  content:"";position:fixed;inset:0;pointer-events:none;z-index:9;
  background:repeating-linear-gradient(0deg,rgba(0,0,0,.16) 0 1px,transparent 1px 4px);
  mix-blend-mode:multiply;opacity:.35;
}
.wrap{width:min(1180px,94vw);margin:0 auto;padding:28px 0 42px;position:relative;z-index:2}
header{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;
  border-bottom:1px solid var(--line);padding-bottom:16px;margin-bottom:22px}
h1{margin:0;font-size:clamp(20px,3.4vw,34px);letter-spacing:.18em;font-weight:800;
  color:#fff;text-shadow:0 0 18px rgba(0,246,255,.55)}
h1 span{color:var(--cyan)}
.sub{color:var(--muted);font-size:11px;letter-spacing:.18em;margin-top:7px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--lime);
  box-shadow:0 0 12px var(--lime);margin-right:8px;vertical-align:1px}
.dot.off{background:var(--warn);box-shadow:0 0 12px var(--warn)}
.clock{font-size:12px;color:var(--muted);text-align:right;white-space:nowrap}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;
  padding:16px;position:relative;overflow:hidden;
  box-shadow:0 0 22px rgba(0,246,255,.035) inset;backdrop-filter:blur(8px)}
.card:after{content:"";position:absolute;top:0;left:0;width:42%;height:2px;
  background:linear-gradient(90deg,var(--cyan),transparent);opacity:.75}
.card .tag{font-size:10px;letter-spacing:.18em;color:var(--muted);text-transform:uppercase}
.card .value{font-size:clamp(22px,3.6vw,34px);font-weight:800;margin:10px 0 4px;
  color:#fff;text-shadow:0 0 14px rgba(0,246,255,.25)}
.card .hint{font-size:11px;color:var(--muted)}
.card.good .value{color:var(--lime);text-shadow:0 0 14px rgba(157,255,91,.3)}
.card.bad{border-color:rgba(255,77,109,.65);
  box-shadow:0 0 26px rgba(255,77,109,.12)}
.card.bad .value{color:var(--warn);text-shadow:0 0 16px rgba(255,77,109,.45)}
.card.warn .value{color:var(--amber)}
.strip{display:grid;grid-template-columns:1.1fr 1.9fr;gap:14px;margin-top:14px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px}
.panel h2{font-size:11px;letter-spacing:.2em;color:var(--cyan);margin:0 0 14px;font-weight:600}
.state{font-size:clamp(20px,3vw,28px);font-weight:800;letter-spacing:.04em;color:#fff}
.state.listening{color:var(--cyan)} .state.recording{color:var(--pink)}
.state.speaking{color:var(--amber)} .state.idle{color:var(--muted)}
.bar{height:4px;background:rgba(255,255,255,.07);border-radius:99px;margin:16px 0 10px;
  overflow:hidden}
.bar i{display:block;height:100%;width:22%;border-radius:99px;
  background:linear-gradient(90deg,var(--cyan),var(--pink));
  box-shadow:0 0 12px var(--cyan);animation:pulse 1.8s ease-in-out infinite}
body:not(.speaking) .bar i{animation-duration:3.4s;opacity:.55}
@keyframes pulse{0%,100%{transform:translateX(0)}50%{transform:translateX(280%)}}
.kv{display:flex;justify-content:space-between;gap:10px;font-size:11px;color:var(--muted);
  padding:6px 0;border-bottom:1px dashed rgba(0,246,255,.1)}
.kv b{color:var(--text);font-weight:600}
.alerts{font-size:12px;color:var(--warn);min-height:18px;margin-top:8px}
.log{max-height:300px;overflow:auto;padding-right:4px}
.turn{border-left:2px solid rgba(0,246,255,.35);padding:8px 0 10px 12px;margin-bottom:8px}
.turn .u{font-size:12px;color:var(--cyan)}
.turn .a{font-size:13px;color:#eafcff;margin-top:6px;line-height:1.55}
.empty{color:var(--muted);font-size:12px;padding:12px 0}
footer{margin-top:18px;display:flex;justify-content:space-between;gap:12px;
  color:var(--muted);font-size:10px;letter-spacing:.1em}
@media(max-width:820px){.grid{grid-template-columns:repeat(2,1fr)}.strip{grid-template-columns:1fr}}
@media(max-width:460px){.grid{grid-template-columns:1fr}.wrap{padding-top:18px}}
</style>

</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>NEXUS<span>//</span>PI</h1>
      <div class="sub">LOCAL AI · SENSOR MATRIX · LIVE TELEMETRY</div>
    </div>
    <div class="clock"><span id="dot" class="dot"></span><span id="conn">LINKING</span><br><span id="clock">--:--:--</span></div>
  </header>

  <main class="grid">
    <section class="card" id="aircard">
      <div class="tag">AIR QUALITY / GPIO22</div>
      <div class="value" id="air">--</div>
      <div class="hint" id="airhint">等待数据</div>
    </section>
    <section class="card" id="watercard">
      <div class="tag">WATER LEVEL / GPIO23</div>
      <div class="value" id="water">--</div>
      <div class="hint" id="waterhint">等待数据</div>
    </section>
    <section class="card" id="prescard">
      <div class="tag">PRESENCE / LD2410B</div>
      <div class="value" id="pres">--</div>
      <div class="hint" id="preshint">GPIO17 + UART</div>
    </section>
    <section class="card" id="distcard">
      <div class="tag">RADAR RANGE</div>
      <div class="value" id="dist">--</div>
      <div class="hint" id="disthint">探测距离</div>
    </section>
  </main>

  <div class="strip">
    <section class="panel">
      <h2>AI STATE / VOICE PIPELINE</h2>
      <div class="state idle" id="ai">待机</div>
      <div class="bar"><i></i></div>
      <div class="kv"><span>WAKE</span><b id="wake">--</b></div>
      <div class="kv"><span>WORDS</span><b id="words">--</b></div>
      <div class="kv"><span>UART</span><b id="uart">--</b></div>
      <div class="kv"><span>AUDIO</span><b id="audio">--</b></div>
      <div class="alerts" id="alerts"></div>
    </section>
    <section class="panel">
      <h2>CHAT LOG / LAST 5 TURNS</h2>
      <div class="log" id="chat"><div class="empty">等待对话…</div></div>
    </section>
  </div>
  <footer><span>PI-LOCAL-AI · LOCAL ONLY</span><span id="updated">UPDATED --</span></footer>
</div>

<script>
const $=id=>document.getElementById(id);
function cls(el, ok, bad){el.classList.remove("good","bad","warn"); if(bad)el.classList.add("bad"); else if(ok)el.classList.add("good")}
function render(s){
  document.body.classList.toggle("speaking", s.ai_state==="speaking");
  $("dot").classList.toggle("off", !s.online || !s.uart_ok);
  $("conn").textContent = s.online ? "ONLINE" : "OFFLINE";
  $("clock").textContent = new Date((s.server_time||Date.now()/1000)*1000).toLocaleTimeString();
  const air=s.air_bad===true, water=s.water_full===true;
  $("air").textContent = s.air_bad===null||s.air_bad===undefined ? "--" : (air?"差":"正常");
  $("water").textContent = s.water_full===null||s.water_full===undefined ? "--" : (water?"满":"正常");
  cls($("aircard"),!air,air); cls($("watercard"),!water,water);
  $("airhint").textContent = air ? "空气质量异常" : "空气质量正常";
  $("waterhint").textContent = water ? "水位过高" : "水位正常";
  const p=s.presence===true;
  $("pres").textContent = s.presence===null||s.presence===undefined ? "--" : (p?"有人":"无人");
  cls($("prescard"),p,false); $("preshint").textContent = p ? "目标存在" : "未检测到目标";
  const d=s.distance_cm;
  $("dist").textContent = d===null||d===undefined ? "--" : Math.round(d)+" cm";
  $("disthint").textContent = d===null||d===undefined ? "无测距" : "实时探测距离";
  const m={listening:["监听中","listening"],recording:["录音中","recording"],speaking:["播报中","speaking"],idle:["待机","idle"]};
  const a=m[s.ai_state]||["待机","idle"]; $("ai").textContent=a[0]; $("ai").className="state "+a[1];
  $("wake").textContent = s.wake_enabled ? (s.wake_state||"listening") : "未启用";
  $("words").textContent = (s.wake_words||[]).join(" / ")||"--";
  $("uart").textContent = s.uart_ok ? ("OK · "+s.uart_frames+" frames") : "NO LINK";
  $("audio").textContent = s.audio_device||"--";
  const alerts=s.alerts||[];
  $("alerts").textContent = s.alert_active ? "⚠ 告警中: "+alerts.join(" / ") : "";
  $("updated").textContent = "UPDATED "+(s.age_s===null||s.age_s===undefined?"--":s.age_s+"s ago");
  const box=$("chat"); box.textContent="";
  if(!s.chat||!s.chat.length){
    const e=document.createElement("div");e.className="empty";e.textContent="等待对话…";box.appendChild(e);return
  }
  s.chat.slice(-5).forEach(t=>{
    const row=document.createElement("div");row.className="turn";
    const u=document.createElement("div");u.className="u";u.textContent="你 · "+(t.user||"--");
    const a=document.createElement("div");a.className="a";a.textContent=t.assistant||"--";
    row.appendChild(u);row.appendChild(a);box.appendChild(row);
  });
}
async function refresh(){
  try{
    const r=await fetch("/api/status",{cache:"no-store"});
    if(!r.ok) throw new Error("HTTP "+r.status);
    render(await r.json());
  }catch(e){
    $("conn").textContent="OFFLINE"; $("dot").classList.add("off");
    $("updated").textContent="UPDATED FAILED";
  }
}
refresh(); setInterval(refresh,1000);
</script>
</body>
</html>
"""


def create_app(status_path: str | Path) -> Flask:
    app = Flask(__name__)
    app.json.ensure_ascii = False

    @app.get("/")
    def index():
        return PAGE

    @app.get("/api/status")
    def api_status():
        response = jsonify(read_status(status_path))
        response.headers["Cache-Control"] = "no-store"
        return response

    return app


def start_web(status_path: str | Path, host: str, port: int,
              log=None) -> threading.Thread:
    """Run Flask in a daemon thread; never let a bind error hurt the assistant."""
    app = create_app(status_path)
    app.logger.setLevel("WARNING")

    def run() -> None:
        try:
            app.run(host=host, port=int(port), threaded=True,
                    debug=False, use_reloader=False)
        except Exception as exc:                              # noqa: BLE001
            if log is not None:
                log.emit("web_error", error=str(exc), host=host, port=port)
            print(f"  ⚠ Web 面板启动失败: {exc}", flush=True)

    thread = threading.Thread(target=run, name="web-panel", daemon=True)
    thread.start()
    if log is not None:
        log.emit("web_start", host=host, port=int(port),
                 url=f"http://{host}:{port}/")
    return thread
