"""duet_webui.py - 給油・オイル交換をスマホから記録する画面（cariot の Flask に足す Blueprint）。

webui.py に2行足すだけで使える:
    import duet_webui
    duet_webui.register(app, auth)
画面: /log  （ZTR01のWi-Fi または Tailscale 経由でスマホから開く）
"""
from flask import Blueprint, jsonify, request

import duet_store

bp = Blueprint("duet", __name__)

PAGE = """<!doctype html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>給油・オイル交換の記録</title>
<style>body{font-family:sans-serif;max-width:420px;margin:16px auto;padding:0 12px}
label{display:block;margin:10px 0 4px}input,select,button{font-size:18px;width:100%;padding:8px;box-sizing:border-box}
button{margin-top:16px}#msg{margin-top:12px}li{margin:4px 0}</style>
<h2>給油・オイル交換の記録</h2>
<label>種類</label><select id="type"><option value="refuel">給油</option><option value="oil_change">オイル交換</option><option value="note">メモ</option></select>
<div id="fuel"><label>給油量 (L)</label><input id="liters" type="number" step="0.01" inputmode="decimal">
<label>金額 (円)</label><input id="price" type="number" inputmode="numeric">
<label><input id="full" type="checkbox" checked style="width:auto"> 満タン</label></div>
<label>オドメーター (km・分かれば)</label><input id="odo" type="number" inputmode="numeric">
<label>メモ</label><input id="note">
<button onclick="send()">記録する</button><div id="msg"></div><h3>最近の記録</h3><ul id="list"></ul>
<script>
const $=id=>document.getElementById(id);
$('type').onchange=()=>$('fuel').style.display=$('type').value=='refuel'?'':'none';
async function send(){const t=$('type').value,d={note:$('note').value||undefined};
 if($('odo').value)d.odo_km=+$('odo').value;
 if(t=='refuel'){d.liters=+$('liters').value;d.price_yen=$('price').value?+$('price').value:undefined;d.full=$('full').checked;
  if(!d.liters){$('msg').textContent='給油量を入れてください';return}}
 const r=await fetch('api/duet/events',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type:t,data:d})});
 $('msg').textContent=r.ok?'記録しました':'失敗しました ('+r.status+')';if(r.ok)load()}
async function load(){const r=await fetch('api/duet/events');const a=await r.json();
 const n={refuel:'給油',oil_change:'オイル交換',note:'メモ'};
 $('list').innerHTML=a.map(e=>`<li>${new Date(e.ts*1000).toLocaleString('ja-JP')} ${n[e.type]} ${e.liters?e.liters+'L':''} ${e.odo_km?e.odo_km+'km':''}</li>`).join('')}
load();
</script></html>"""


def register(app, auth):
    @bp.route("/log")
    @auth.login_required
    def log_page():
        return PAGE

    @bp.route("/api/duet/events", methods=["GET"])
    @auth.login_required
    def events_list():
        return jsonify(duet_store.list_events(30))

    @bp.route("/api/duet/events", methods=["POST"])
    @auth.login_required
    def events_add():
        j = request.get_json(force=True) or {}
        data = {k: v for k, v in (j.get("data") or {}).items() if v is not None}
        try:
            eid = duet_store.add_event(j.get("type"), data, j.get("ts"))
        except ValueError as e:
            return jsonify(error=str(e)), 400
        return jsonify(id=eid)

    app.register_blueprint(bp)
