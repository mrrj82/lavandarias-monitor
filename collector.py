#!/usr/bin/env python3
"""Recolha do estado das lavandarias Speed Queen (sem base de dados externa).

Corre de 10 em 10 minutos no GitHub Actions. Cada execução:
  1. lê as lojas de stores.csv (nome, cidade, pin);
  2. obtém o estado de cada máquina;
  3. deteta ciclos concluídos (máquina que estava "em_uso" e deixou de estar);
  4. grava data/latest.json (estado atual), acrescenta os ciclos a um CSV por mês
     e atualiza o resumo diário (dia, loja, lavagens, secagens), que é o que
     o dashboard lê.

Só usa a biblioteca padrão do Python, por isso não há nada para instalar.

Fonte dos dados: se existirem os segredos SQ_EMAIL e SQ_PASSWORD, lê as máquinas
reais da app Speed Queen (FONTE = "speedqueen"). Sem eles, usa dados inventados
mas coerentes (FONTE = "simulada"). Os ficheiros simulados têm "_simulado" no
nome, por isso não contaminam as estatísticas reais.

Uso:
  python3 collector.py                 # uma ronda de recolha
  python3 collector.py --resumo        # lavagens/secagens do mês atual
  python3 collector.py --resumo 2026-12
"""

import csv
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import urllib.error, urllib.parse, urllib.request, uuid

# Real quando existirem os segredos SQ_EMAIL e SQ_PASSWORD (GitHub Actions); caso contrário simulada.
SQ_EMAIL = os.environ.get("SQ_EMAIL", "").strip()
SQ_PASSWORD = os.environ.get("SQ_PASSWORD", "").strip()
FONTE = "speedqueen" if (SQ_EMAIL and SQ_PASSWORD) else "simulada"
INTERVALO_MIN = 10

RAIZ = Path(__file__).resolve().parent
LOJAS_CSV = RAIZ / "stores.csv"
PRECOS_CSV = RAIZ / "precos.csv"
DATA = RAIZ / "data"
LATEST = DATA / "latest.json"
SUFIXO = "_simulado" if FONTE == "simulada" else ""
RESUMO = DATA / f"resumo_diario{SUFIXO}.csv"
CAMPOS_RESUMO = ["dia", "loja", "lavagens", "secagens", "min_secagem", "receita_eur", "ciclos_sem_preco"]
CAMPOS_CICLOS = ["loja", "cidade", "maquina", "tipo", "iniciado_em", "concluido_em", "duracao_min", "minutos_pagos", "prolongamentos", "modelo", "receita_eur"]
FUSO = ZoneInfo("Europe/Lisbon")

ESTADOS = {"disponivel", "em_uso", "concluido", "fora_servico", "desconhecido"}


# ---------------------------------------------------------------- tempo

def agora_utc() -> datetime:
    # AGORA_TESTE só serve para testar a lógica com datas simuladas.
    falso = os.environ.get("AGORA_TESTE")
    if falso:
        return parse(falso)
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(texto: str) -> datetime:
    return datetime.strptime(texto, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- fonte de dados

API_BASE = "https://api.alliancelslabs.com"
API_HEADERS = {"Content-Type": "application/json", "app": "CUSTOMER_APP_SPEED_QUEEN",
               "x-ref-app": "CUSTOMER_APP", "x-api-key": "4da79517795f579f1717d55b25fb1e9d"}
_SESSAO: dict = {}


def _api(metodo: str, caminho: str, corpo=None, params=None, org=None):
    """Pedido à API da app. Devolve (cabeçalhos, JSON). Levanta RuntimeError com mensagem curta."""
    h = dict(API_HEADERS)
    if _SESSAO.get("token"):
        h["alliancels-auth-token"] = _SESSAO["token"]
    if org or _SESSAO.get("org"):
        h["alliancels-organization-id"] = str(org or _SESSAO["org"])
    q = {"raw": "true", **(params or {})}
    req = urllib.request.Request(f"{API_BASE}{caminho}?{urllib.parse.urlencode(q)}", method=metodo, headers=h,
                                 data=json.dumps(corpo).encode() if corpo is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode("utf-8", "replace")
            return dict(r.headers), (json.loads(txt) if txt else None)
    except urllib.error.HTTPError as e:
        try:
            msg = str(json.loads(e.read().decode("utf-8", "replace")).get("message", ""))
        except Exception:
            msg = ""
        raise RuntimeError(f"HTTP {e.code} em {caminho}: {msg[:100]}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"sem ligação à API ({e})") from None


def _login() -> None:
    cab, corpo = _api("POST", "/auth/login", {"email": SQ_EMAIL, "password": SQ_PASSWORD, "littleDuck": str(uuid.uuid4())})
    token = next((v for k, v in cab.items() if k.lower() == "alliancels-auth-token"), None)
    if not token:
        raise RuntimeError("login sem chave de sessão")
    _SESSAO.update(token=token, org=((corpo or {}).get("organization") or {}).get("id"), salas={})


def _salas_do_pin(pin: str) -> list[dict]:
    """Salas (id e nome) da loja com este PIN. O PIN tem de estar em maiúsculas."""
    if pin.upper() not in _SESSAO["salas"]:
        _, g = _api("GET", "/geoBoundaries", params={"locationNumber": pin.upper()})
        salas = [{"id": str(r["id"]), "nome": r.get("roomName") or "", "org": (g or {}).get("id")}
                 for loc in (g or {}).get("geoBoundaries", []) for r in loc.get("rooms", []) if r.get("id")]
        if not salas:
            raise RuntimeError(f"PIN {pin.upper()} sem salas")
        _SESSAO["salas"][pin.upper()] = salas
    return _SESSAO["salas"][pin.upper()]


ESTADO_API = {"AVAILABLE": "disponivel", "": "disponivel", "IN_USE": "em_uso", "PARTIAL_VEND": "em_uso",
              "READY_TO_START": "em_uso", "OUT_OF_ORDER": "fora_servico", "ERROR": "fora_servico",
              "UNAVAILABLE": "fora_servico", "OFFLINE": "desconhecido", "NETWORK_ERROR": "desconhecido"}


def _maquina(m: dict) -> dict:
    cs = m.get("currentStatus") or {}
    est = ESTADO_API.get(str(cs.get("statusId") or "").upper(), "desconhecido")
    if m.get("isActive") is False:
        est = "fora_servico"
    seg = cs.get("remainingSeconds")
    tipo = "lavadora" if m.get("isWasher") else "secadora"
    num = str(m.get("machineNumber") or "").lstrip("0") or str(m.get("id"))
    return {"numero": ("W" if m.get("isWasher") else "D") + num, "tipo": tipo, "estado": est,
            "modelo": (m.get("machineType") or {}).get("typeName"),
            "tempo_restante_min": -(-int(seg) // 60) if est == "em_uso" and isinstance(seg, (int, float)) else None}


def fetch_location_status(pin: str) -> list[dict]:
    """Máquinas da loja com este PIN, com o estado atual (dados reais da app Speed Queen)."""
    for tentativa in (1, 2):
        try:
            if not _SESSAO.get("token"):
                _login()
            res = []
            for sala in _salas_do_pin(pin):
                _, maqs = _api("GET", f"/rooms/{sala['id']}/machines", org=sala.get("org"))
                res += [_maquina(m) for m in (maqs or [])]
            return sorted(res, key=lambda x: (x["tipo"] != "lavadora", int(x["numero"][1:]) if x["numero"][1:].isdigit() else 0))
        except RuntimeError as e:
            if tentativa == 1 and ("HTTP 401" in str(e) or "HTTP 403" in str(e)):
                _SESSAO.clear()  # a sessão expirou: entrar de novo
                continue
            raise
    return []


def simular(loja: dict, anteriores: dict, agora: datetime) -> list[dict]:
    """Simulação coerente: o estado de cada máquina evolui a partir da leitura anterior.
    Só arrancam ciclos novos entre as 7h e as 23h (hora de Lisboa)."""
    aberta = 7 <= agora.astimezone(FUSO).hour < 23
    layout = random.Random(loja["pin"])  # mesma loja = mesmo nº de máquinas
    maquinas = []
    for tipo, prefixo, n in (
        ("lavadora", "W", layout.randint(4, 7)),
        ("secadora", "D", layout.randint(3, 6)),
    ):
        for i in range(1, n + 1):
            numero = f"{prefixo}{i}"
            ant = anteriores.get(numero)
            estado, restante = "disponivel", None
            if ant:
                e, r = ant["estado"], ant.get("tempo_restante_min")
                if e == "em_uso":
                    r = (r or 0) - INTERVALO_MIN
                    if r > 0:
                        estado, restante = "em_uso", r
                    else:
                        estado = "concluido"
                elif e == "fora_servico":
                    estado = "fora_servico" if random.random() < 0.8 else "disponivel"
            if estado == "disponivel" and aberta:
                if random.random() < 0.07:
                    estado = "em_uso"
                    restante = random.randint(25, 45) if tipo == "lavadora" else random.randint(30, 60)
                elif random.random() < 0.005:
                    estado = "fora_servico"
            maquinas.append(
                {"numero": numero, "tipo": tipo, "estado": estado, "tempo_restante_min": restante}
            )
    return maquinas


def obter_leituras(loja: dict, anteriores: dict, agora: datetime) -> list[dict]:
    if FONTE == "simulada":
        leituras = simular(loja, anteriores, agora)
    else:
        leituras = fetch_location_status(loja["pin"])
    for m in leituras:
        if m["estado"] not in ESTADOS:
            m["estado"] = "desconhecido"
        m.setdefault("tempo_restante_min", None)
    return leituras


# ---------------------------------------------------------------- ciclos

def carregar_precos() -> dict:
    """precos.csv: loja,tipo,modelo,preco_eur,minutos_base. 'modelo' vazio vale para todas as
    máquinas desse tipo. Secadora: paga-se por tempo (preço ÷ minutos_base por minuto).
    Lavadora: preço fixo por ciclo (minutos_base vazio)."""
    precos = {}
    if PRECOS_CSV.exists():
        with PRECOS_CSV.open(encoding="utf-8", newline="") as f:
            linhas = [l for l in f if l.strip() and not l.lstrip().startswith("#")]
        for r in csv.DictReader(linhas):
            try:
                precos[(r["loja"].strip(), r["tipo"].strip(), (r.get("modelo") or "").strip())] = (
                    float(r["preco_eur"].replace(",", ".")), float(r["minutos_base"]) if (r.get("minutos_base") or "").strip() else None)
            except (KeyError, ValueError):
                continue
    return precos


def receita_ciclo(precos: dict, loja: str, tipo: str, modelo: str | None, minutos_pagos: float) -> float | None:
    p = precos.get((loja, tipo, modelo or "")) or precos.get((loja, tipo, ""))
    if not p:
        return None
    preco, base = p
    if base:  # por tempo (secadoras)
        return round(preco * minutos_pagos / base, 2) if minutos_pagos else None
    return round(preco, 2)


def _ciclo_fechado(loja: dict, m: dict, ant: dict, aberto: str, fim: datetime, precos: list) -> dict:
    """Linha do ciclo que acabou em `fim`, com os minutos pagos e a receita."""
    minutos = max(round((fim - parse(aberto)).total_seconds() / 60), 0)
    pagos = (ant.get("ciclo_min_iniciais") or 0) + (ant.get("ciclo_min_extra") or 0)
    return {
        "loja": loja["nome"],
        "cidade": loja["cidade"],
        "maquina": m["numero"],
        "tipo": m["tipo"],
        "iniciado_em": aberto,
        "concluido_em": iso(fim),
        "duracao_min": minutos,
        "minutos_pagos": pagos or "",
        "prolongamentos": ant.get("ciclo_prolongamentos") or 0,
        "modelo": m.get("modelo") or "",
        "receita_eur": receita_ciclo(precos, loja["nome"], m["tipo"], m.get("modelo"), pagos) if pagos or m["tipo"] == "lavadora" else None,
    }


def processar_ciclos(loja: dict, leituras: list[dict], anteriores: dict, agora: datetime) -> list[dict]:
    """Abre/fecha ciclos comparando cada máquina com a leitura anterior.

    Enquanto a máquina está em uso, vigia os minutos que faltam: se subirem mais do
    que seria normal, o cliente acrescentou tempo (prolongamento). No fim, o ciclo
    guarda os minutos pagos = minutos iniciais + todos os acrescentos."""
    novos = []
    precos = carregar_precos()
    for m in leituras:
        ant = anteriores.get(m["numero"], {})
        aberto = ant.get("ciclo_iniciado_em")
        estado = m["estado"]
        resto = m.get("tempo_restante_min")
        if estado == "em_uso":
            if aberto:
                inicial = ant.get("ciclo_min_iniciais")
                extra = ant.get("ciclo_min_extra") or 0
                prolong = ant.get("ciclo_prolongamentos") or 0
                ultimo = ant.get("ciclo_ultimo_resto")
                antes = ant.get("ultima_leitura_em")
                if resto is not None and ultimo is not None and antes:
                    decorrido = (agora - parse(antes)).total_seconds() / 60
                    esperado = max(ultimo - decorrido, 0)
                    if resto > esperado + 1.5:  # os minutos subiram
                        if decorrido >= ultimo - 0.5:
                            # O ciclo anterior já teria acabado entre as duas leituras e arrancou outro
                            # (uma máquina a trabalhar não aceita um novo cliente): fecha o antigo e abre um novo.
                            fim = parse(antes) + timedelta(minutes=ultimo)
                            novos.append(_ciclo_fechado(loja, m, ant, aberto, fim, precos))
                            aberto, inicial, extra, prolong = iso(agora), resto, 0, 0
                        else:  # ainda havia tempo: acrescentaram tempo (prolongamento)
                            extra += round(resto - esperado)
                            prolong += 1
                if inicial is None and resto is not None:
                    inicial = resto
            else:
                inicial, extra, prolong = resto, 0, 0
            m.update(ciclo_iniciado_em=aberto or iso(agora), ciclo_min_iniciais=inicial, ciclo_min_extra=extra,
                     ciclo_prolongamentos=prolong, ciclo_ultimo_resto=resto if resto is not None else ant.get("ciclo_ultimo_resto"))
        elif estado in ("disponivel", "concluido"):
            if aberto:
                novos.append(_ciclo_fechado(loja, m, ant, aberto, agora, precos))
            m["ciclo_iniciado_em"] = None
        elif estado == "fora_servico":
            m["ciclo_iniciado_em"] = None  # ciclo interrompido: não conta
        else:  # desconhecido: mantém o que havia
            for k in ("ciclo_iniciado_em", "ciclo_min_iniciais", "ciclo_min_extra", "ciclo_prolongamentos", "ciclo_ultimo_resto"):
                if k in ant:
                    m[k] = ant[k]
        m["ultima_leitura_em"] = iso(agora)
    return novos


# ---------------------------------------------------------------- ficheiros

def ler_lojas() -> list[dict]:
    if not LOJAS_CSV.exists():
        sys.exit("Falta o ficheiro stores.csv (colunas: nome,cidade,pin).")
    with LOJAS_CSV.open(encoding="utf-8", newline="") as f:
        linhas = [l for l in f if l.strip() and not l.lstrip().startswith("#")]
    lojas = []
    for r in csv.DictReader(linhas):
        loja = {k: (r.get(k) or "").strip() for k in ("nome", "cidade", "pin")}
        if loja["pin"] and loja["nome"]:
            lojas.append(loja)
    nomes = [l["nome"] for l in lojas]
    if len(nomes) != len(set(nomes)):
        sys.exit("Há nomes de lojas repetidos em stores.csv; cada loja precisa de um nome único.")
    return lojas


def carregar_anterior() -> dict:
    if not LATEST.exists():
        return {}
    try:
        dados = json.loads(LATEST.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if dados.get("fonte") != FONTE:  # mudou a fonte: não misturar estados
        return {}
    return {l["nome"]: l for l in dados.get("lojas", [])}


def escrever_json(caminho: Path, dados: dict) -> None:
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(caminho)


def dia_local(utc_iso: str) -> str:
    return parse(utc_iso).astimezone(FUSO).strftime("%Y-%m-%d")


def acrescentar_ciclos(novos: list[dict]) -> None:
    """Um ficheiro por mês (ciclos-AAAA-MM.csv), só para consulta e auditoria."""
    por_mes: dict[str, list[dict]] = {}
    for c in novos:
        por_mes.setdefault(dia_local(c["concluido_em"])[:7], []).append(c)
    for mes, linhas in por_mes.items():
        caminho = DATA / f"ciclos{SUFIXO}-{mes}.csv"
        existe = caminho.exists() and caminho.stat().st_size > 0
        with caminho.open("a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CAMPOS_CICLOS, lineterminator="\n")
            if not existe:
                w.writeheader()
            w.writerows(linhas)


def atualizar_resumo(novos: list[dict]) -> None:
    """Resumo diário por loja: é pequeno e é o que o dashboard descarrega."""
    tabela: dict[tuple[str, str], list[int]] = {}
    if RESUMO.exists():
        with RESUMO.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                tabela[(r["dia"], r["loja"])] = [int(r["lavagens"]), int(r["secagens"]), int(r.get("min_secagem") or 0),
                                                 round(float(r.get("receita_eur") or 0) * 100), int(r.get("ciclos_sem_preco") or 0)]
    for c in novos:
        linha = tabela.setdefault((dia_local(c["concluido_em"]), c["loja"]), [0, 0, 0, 0, 0])
        linha[0 if c["tipo"] == "lavadora" else 1] += 1
        if c["tipo"] == "secadora":
            linha[2] += int(c["minutos_pagos"] or c["duracao_min"] or 0)
        if c.get("receita_eur") is None:
            linha[4] += 1
        else:
            linha[3] += round(c["receita_eur"] * 100)
    if not novos and RESUMO.exists():
        with RESUMO.open(encoding="utf-8", newline="") as f:
            if "ciclos_sem_preco" in (f.readline() or ""):
                return
    tmp = RESUMO.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(CAMPOS_RESUMO)
        for (dia, loja), (lav, sec, mins, cent, sem) in sorted(tabela.items()):
            w.writerow([dia, loja, lav, sec, mins, f"{cent / 100:.2f}", sem])
    tmp.replace(RESUMO)


# ---------------------------------------------------------------- recolha

def recolher() -> int:
    DATA.mkdir(exist_ok=True)
    agora = agora_utc()
    anterior = carregar_anterior()
    lojas_saida, ciclos_novos, falhas = [], [], 0

    for loja in ler_lojas():
        prev = anterior.get(loja["nome"], {})
        prev_maq = {m["numero"]: m for m in prev.get("maquinas", [])}
        try:
            leituras = obter_leituras(loja, prev_maq, agora)
            ciclos_novos += processar_ciclos(loja, leituras, prev_maq, agora)
            registo = {
                "nome": loja["nome"], "cidade": loja["cidade"], "ok": True, "erro": None,
                "atualizado_em": iso(agora), "maquinas": leituras,
            }
            print(f"[OK] {loja['nome']}: {len(leituras)} máquinas")
        except Exception as exc:  # uma loja a falhar não pára as outras
            falhas += 1
            registo = {
                "nome": loja["nome"], "cidade": loja["cidade"], "ok": False,
                "erro": f"{type(exc).__name__}: {exc}"[:200],
                "atualizado_em": prev.get("atualizado_em"), "maquinas": prev.get("maquinas", []),
            }
            print(f"[FALHOU] {loja['nome']}: {exc}")
        lojas_saida.append(registo)

    escrever_json(LATEST, {"gerado_em": iso(agora), "fonte": FONTE, "lojas": lojas_saida})
    acrescentar_ciclos(ciclos_novos)
    atualizar_resumo(ciclos_novos)
    print(f"{len(ciclos_novos)} ciclos novos; {falhas} loja(s) com falha.")
    return 1 if lojas_saida and falhas == len(lojas_saida) else 0


# ---------------------------------------------------------------- resumo

def resumo(mes: str | None) -> None:
    mes = mes or datetime.now(FUSO).strftime("%Y-%m")
    contagem: dict[str, list[int]] = {}
    if RESUMO.exists():
        with RESUMO.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r["dia"].startswith(mes):
                    c = contagem.setdefault(r["loja"], [0, 0])
                    c[0] += int(r["lavagens"])
                    c[1] += int(r["secagens"])
    if not contagem:
        print(f"Sem ciclos registados em {mes}.")
        return
    print(f"Atividade em {mes} ({'DADOS SIMULADOS' if FONTE == 'simulada' else 'dados reais'})")
    print(f"{'Loja':32} {'Lavagens':>9} {'Secagens':>9} {'Total':>7}")
    tl = ts = 0
    for loja in sorted(contagem):
        l, s = contagem[loja]
        tl, ts = tl + l, ts + s
        print(f"{loja:32} {l:9} {s:9} {l + s:7}")
    print(f"{'Total da rede':32} {tl:9} {ts:9} {tl + ts:7}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--resumo":
        resumo(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        sys.exit(recolher())
