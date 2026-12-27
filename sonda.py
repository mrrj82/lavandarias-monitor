#!/usr/bin/env python3
"""Reconhecimento da API da Speed Queen: guarda em data/sonda.json apenas a ESTRUTURA
das respostas (nomes de campos e tipos) e alguns valores inofensivos (números de máquina,
tipo, estado). Nunca guarda a chave de sessão, o email ou dados da conta."""
import json, os, sys, urllib.request, urllib.error, urllib.parse, uuid
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://api.alliancelslabs.com"
HEAD = {"Content-Type": "application/json", "app": "CUSTOMER_APP_SPEED_QUEEN",
        "x-ref-app": "CUSTOMER_APP", "x-api-key": "4da79517795f579f1717d55b25fb1e9d"}
OK_VALORES = {"id", "description", "roomName", "locationNumber", "pin", "machineNumber", "machineName",
              "isWasher", "isDryer", "typeName", "status", "statusId", "remainingSeconds", "remainingTime",
              "price", "amount", "currency", "name", "type", "message", "error", "statusCode"}

def forma(o, chave="", prof=0):
    if prof > 6: return "..."
    if isinstance(o, dict):
        return {k: forma(v, k, prof + 1) for k, v in list(o.items())[:60]}
    if isinstance(o, list):
        return [forma(x, chave, prof + 1) for x in o[:2]] + ([f"... +{len(o) - 2}"] if len(o) > 2 else [])
    if chave in OK_VALORES and not isinstance(o, (dict, list)):
        return o
    return type(o).__name__

def pedido(metodo, caminho, corpo=None, token=None, org=None, extra=None):
    h = dict(HEAD)
    if token: h["alliancels-auth-token"] = token
    if org: h["alliancels-organization-id"] = str(org)
    q = {"raw": "true"}; q.update(extra or {})
    url = f"{BASE}{caminho}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, method=metodo, headers=h,
                                 data=json.dumps(corpo).encode() if corpo is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, dict(r.headers), (json.loads(txt) if txt else None)
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try: j = json.loads(txt)
        except Exception: j = {}
        return e.code, {}, {"message": str(j.get("message", ""))[:120] if isinstance(j, dict) else ""}

def main():
    email, senha = os.environ.get("SQ_EMAIL", "").strip(), os.environ.get("SQ_PASSWORD", "").strip()
    pin = sys.argv[1] if len(sys.argv) > 1 else "SQguia"
    out = {"quando": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pin": pin, "passos": {}}
    if not email or not senha:
        out["erro"] = "faltam os segredos SQ_EMAIL/SQ_PASSWORD"
    else:
        st, hd, corpo = pedido("POST", "/auth/login", {"email": email, "password": senha, "littleDuck": str(uuid.uuid4())})
        tok = next((v for k, v in hd.items() if k.lower() == "alliancels-auth-token"), None)
        org = ((corpo or {}).get("organization") or {}).get("id") if isinstance(corpo, dict) else None
        out["passos"]["login"] = {"http": st, "recebeu_token": bool(tok), "tem_organizacao": bool(org),
                                  "campos": sorted(corpo.keys()) if isinstance(corpo, dict) else None,
                                  "mensagem": (str(corpo.get("message", ""))[:160].replace(email, "<email>") if isinstance(corpo, dict) and st >= 400 else None)}
        if tok:
            out["passos"]["lojas_da_conta"] = {"forma": forma((corpo or {}).get("customerGeoBoundaries"))}
            g = None
            st, _, g1 = pedido("GET", "/geoBoundaries", token=tok, org=org, extra={"locationNumber": pin.upper()})
            out["passos"]["procura_pin_maiusculas"] = {"http": st, "forma": forma(g1)}
            if st == 200 and g1: g = g1
            salas = []
            def achar(n):
                if isinstance(n, list): [achar(x) for x in n]
                elif isinstance(n, dict):
                    for r in n.get("rooms") or []:
                        if isinstance(r, dict) and r.get("id"): salas.append(str(r["id"]))
                    for v in n.values():
                        if isinstance(v, (dict, list)): achar(v)
            achar(g)
            if not salas:  # alternativa: a loja já associada à conta
                for c in ((corpo or {}).get("customerGeoBoundaries") or [])[:3]:
                    gid = (c.get("geoBoundary") or {}).get("id")
                    if gid and str(c.get("pin", "")).upper() == pin.upper():
                        st, _, g2 = pedido("GET", f"/geoBoundaries/{gid}", token=tok, org=org)
                        out["passos"]["loja_da_conta"] = {"http": st, "forma": forma(g2)}
                        achar(g2)
            out["salas_encontradas"] = len(set(salas))
            for sala in list(dict.fromkeys(salas))[:2]:
                st, _, m = pedido("GET", f"/rooms/{sala}/machines", token=tok, org=org)
                out["passos"][f"maquinas_sala_{sala}"] = {"http": st, "n": len(m) if isinstance(m, list) else None,
                                                         "forma": forma(m)}
                if isinstance(m, list) and m:
                    mid = m[0].get("id")
                    st, _, c = pedido("GET", f"/machines/{mid}/cycles", token=tok, org=org)
                    out["passos"]["ciclos_primeira_maquina"] = {"http": st, "forma": forma(c)}
    Path("data").mkdir(exist_ok=True)
    Path("data/sonda.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "passos"}, ensure_ascii=False))
    for k, v in out["passos"].items(): print(k, "-> http", v.get("http"))

main()
